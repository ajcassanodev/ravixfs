"""Telegram private-message notifications (2026-12-12.7; 1-minute
connection checks 2026-12-12.8; window recap delivery 2026-12-12.10;
score alerts 2026-12-12.11).

Replaces SMS in the settings gear menu (SMS backend stays dormant).
Members connect once via a t.me deep link carrying a per-member random
link code; a 1-minute telegram-only timer (poller/telegram_fast.py,
15-minute poller as fallback) reads /start <code> updates, stores the
chat id, and from then on the site can message the member privately:
Thursday pick reminders (mirroring email), lock warnings an hour
before a kickoff window while slots are still open, their
personal MY RECAP + Vix line after each kickoff window closes
(held overnight when a window closes late), and score alerts when
one of their picks scores (three tiers: off / big plays / every
score, big plays by default).

Config from the environment:
    TELEGRAM_BOT_TOKEN     (BotFather token; never logged)
    TELEGRAM_BOT_USERNAME  (bot username, with or without @)

Safe no-op when unset, same pattern as Tank01/email: no token means no
polling and no sends; no username means the settings section hides.
All HTTP goes through _api() with a timeout; failures log the exception
class only, never the token or a URL containing it, and never raise into
the dashboard or poller.
"""
import fcntl
import json
import logging
import os
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger("ravixfs.telegram")
ET = ZoneInfo("America/New_York")

PICKS_NEEDED = 5
WELCOME = ("You're connected to Prime5 Alerts. I'll message you here "
           "when picks are open, a lock is coming, a window recap "
           "lands, or one of your picks scores.")
TEST_MESSAGE = ("Prime5 Alerts test — you're connected. I'll message "
                "you here when picks are open, a lock is coming, a "
                "window recap lands, or one of your picks scores.")


class TelegramBlocked(Exception):
    """The member blocked the bot (HTTP 403 on send)."""


def bot_token() -> str:
    return (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()


def bot_username() -> str:
    return (os.environ.get("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@")


def configured() -> bool:
    return bool(bot_token())


def ensure_tables(con) -> None:
    cols = {r["name"] for r in con.execute("PRAGMA table_info(members)")}
    if "telegram_chat_id" not in cols:
        con.execute("ALTER TABLE members ADD COLUMN telegram_chat_id TEXT")
    if "telegram_opt_in" not in cols:
        con.execute("ALTER TABLE members ADD COLUMN telegram_opt_in "
                    "INTEGER NOT NULL DEFAULT 0")
    if "telegram_link_code" not in cols:
        con.execute("ALTER TABLE members ADD COLUMN telegram_link_code TEXT")
    if "telegram_connected_at" not in cols:
        con.execute("ALTER TABLE members ADD COLUMN telegram_connected_at TEXT")
    if "telegram_alert_level" not in cols:
        # Score-alert tier (2026-12-12.11): 'off' | 'big' | 'every'.
        # Big plays is the default for connected members.
        con.execute("ALTER TABLE members ADD COLUMN telegram_alert_level "
                    "TEXT NOT NULL DEFAULT 'big'")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_state ("
        "key TEXT PRIMARY KEY, value TEXT)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_reminders ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "member_id INTEGER NOT NULL REFERENCES members(id), "
        "sent_at TEXT NOT NULL, PRIMARY KEY (season, week, member_id))")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_lock_warnings ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "member_id INTEGER NOT NULL REFERENCES members(id), "
        "kickoff_utc TEXT NOT NULL, sent_at TEXT NOT NULL, "
        "PRIMARY KEY (season, week, member_id, kickoff_utc))")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_recaps ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "window_key TEXT NOT NULL, "
        "member_id INTEGER NOT NULL REFERENCES members(id), "
        "sent_at TEXT NOT NULL, "
        "PRIMARY KEY (season, week, window_key, member_id))")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_score_alerts ("
        "member_id INTEGER NOT NULL REFERENCES members(id), "
        "event_id INTEGER NOT NULL, sent_at TEXT NOT NULL, "
        "PRIMARY KEY (member_id, event_id))")


def _api(method: str, payload: dict):
    """One Bot API call. Returns the result, or None on any failure.

    Raises TelegramBlocked on HTTP 403 (member blocked the bot) so
    callers can mark the member disconnected. Never logs the token or
    the request URL.
    """
    token = bot_token()
    if not token:
        return None
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise TelegramBlocked(method) from None
        log.warning("telegram %s failed: HTTPError %s", method, exc.code)
        return None
    except Exception as exc:  # network, timeout, bad JSON -- class only
        log.warning("telegram %s failed: %s", method, type(exc).__name__)
        return None
    if not isinstance(data, dict) or not data.get("ok"):
        log.warning("telegram %s returned not-ok", method)
        return None
    return data.get("result")


def send_message(chat_id, text: str) -> bool:
    """Send one private message. True on success, False when
    unconfigured/failed. Raises TelegramBlocked if the member blocked
    the bot."""
    if not chat_id or not configured():
        return False
    result = _api("sendMessage", {"chat_id": chat_id, "text": text,
                                  "disable_web_page_preview": True})
    return result is not None


def link_code_for(con, member_id: int) -> str:
    """The member's stable connect code, created on first use. Random,
    never the pick token (that's a credential)."""
    ensure_tables(con)
    row = con.execute(
        "SELECT telegram_link_code FROM members WHERE id = ?",
        (member_id,)).fetchone()
    code = row["telegram_link_code"] if row else None
    if not code:
        code = secrets.token_urlsafe(18)
        con.execute("UPDATE members SET telegram_link_code = ? WHERE id = ?",
                    (code, member_id))
        con.commit()
    return code


def connect_url(con, member_id: int) -> str:
    username = bot_username()
    if not username:
        return ""
    return f"https://t.me/{username}?start={link_code_for(con, member_id)}"


def mark_disconnected(con, member_id: int) -> None:
    """Clear the chat link and rotate the code so an old connect link
    can't re-link the member to someone else's chat."""
    ensure_tables(con)
    con.execute(
        "UPDATE members SET telegram_chat_id = NULL, telegram_opt_in = 0, "
        "telegram_connected_at = NULL, telegram_link_code = ? WHERE id = ?",
        (secrets.token_urlsafe(18), member_id))


def _handle_start(con, chat_id, code: str) -> bool:
    """Link a chat to the member owning `code`. Returns True when a
    member was (re)connected."""
    member = None
    if code:
        member = con.execute(
            "SELECT id, name FROM members WHERE telegram_link_code = ? "
            "AND COALESCE(is_active, 1) = 1", (code,)).fetchone()
    if not member:
        try:
            send_message(
                chat_id,
                "Hi — to connect Prime5 Alerts, open the gear menu on "
                "the Prime5 site and tap Connect Telegram. That link "
                "carries your personal code.")
        except TelegramBlocked:
            pass
        return False
    con.execute(
        "UPDATE members SET telegram_chat_id = ?, telegram_opt_in = 1, "
        "telegram_connected_at = ?, telegram_link_code = NULL WHERE id = ?",
        (str(chat_id), datetime.now(timezone.utc).isoformat(), member["id"]))
    con.commit()
    try:
        send_message(chat_id, WELCOME)
    except TelegramBlocked:
        mark_disconnected(con, member["id"])
        con.commit()
        return False
    return True


def _acquire_poll_lock(con, suffix=".telegram.lock"):
    """Single-instance guard for poll_updates (2026-12-12.8).

    The 1-minute telegram timer and the 15-minute poller both call
    poll_updates; overlapping getUpdates calls would race the stored
    offset (and Telegram itself 409s a second concurrent getUpdates).
    Non-blocking flock on a file beside the database: the loser skips
    this cycle and the winner's offset write stands. Returns the open
    lock file (close to release), or None when another run holds it.
    """
    row = con.execute("PRAGMA database_list").fetchone()
    db_path = row["file"] if row else ""
    lock_path = (db_path + suffix) if db_path else \
        os.path.join(os.environ.get("TMPDIR", "/tmp"),
                     "ravixfs" + suffix)
    try:
        fh = open(lock_path, "a+")
    except OSError as exc:
        log.warning("telegram poll lock unavailable: %s",
                    type(exc).__name__)
        return None
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def poll_updates(con) -> int:
    """Read pending bot updates (linking, /stop). Returns the number of
    members newly connected. Offset tracked in telegram_state so each
    update is handled once. Safe no-op without a token. Skips (returns
    0) when another poll_updates run already holds the lock."""
    if not configured():
        return 0
    lock = _acquire_poll_lock(con)
    if lock is None:
        return 0
    try:
        return _poll_updates_locked(con)
    finally:
        lock.close()  # closing releases the flock


def _poll_updates_locked(con) -> int:
    ensure_tables(con)
    row = con.execute(
        "SELECT value FROM telegram_state WHERE key = 'update_offset'"
    ).fetchone()
    offset = int(row["value"]) if row and row["value"] else 0
    updates = _api("getUpdates", {"offset": offset, "timeout": 0,
                                  "allowed_updates": ["message"]})
    if not updates:
        return 0
    connected = 0
    for upd in updates:
        try:
            offset = max(offset, int(upd.get("update_id", 0)) + 1)
        except (TypeError, ValueError):
            continue
        msg = upd.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat_id = (msg.get("chat") or {}).get("id")
        if not chat_id or not text:
            continue
        parts = text.split()
        command = parts[0].split("@")[0].lower()
        if command == "/start":
            if _handle_start(con, chat_id, parts[1] if len(parts) > 1 else ""):
                connected += 1
        elif command == "/stop":
            member = con.execute(
                "SELECT id FROM members WHERE telegram_chat_id = ?",
                (str(chat_id),)).fetchone()
            if member:
                con.execute(
                    "UPDATE members SET telegram_opt_in = 0 WHERE id = ?",
                    (member["id"],))
                con.commit()
                try:
                    send_message(chat_id, "Paused. Turn Telegram messages "
                                          "back on in the site's gear menu "
                                          "any time.")
                except TelegramBlocked:
                    mark_disconnected(con, member["id"])
                    con.commit()
    con.execute(
        "INSERT INTO telegram_state (key, value) VALUES ('update_offset', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(offset),))
    con.commit()
    return connected


def _pick_count(con, member_id: int, season: int, week: int) -> int:
    return con.execute(
        "SELECT COUNT(*) AS c FROM weekly_picks "
        "WHERE member_id = ? AND season = ? AND week = ?",
        (member_id, season, week)).fetchone()["c"]


def _connected_members(con):
    return con.execute(
        "SELECT id, name, pick_token, telegram_chat_id, "
        "telegram_connected_at, "
        "COALESCE(telegram_alert_level, 'big') AS telegram_alert_level, "
        "COALESCE(is_test, 0) AS is_test FROM members "
        "WHERE telegram_opt_in = 1 AND telegram_chat_id IS NOT NULL "
        "AND telegram_chat_id != '' AND COALESCE(is_active, 1) = 1"
    ).fetchall()


def _fmt_lock(kickoff_utc: str) -> str:
    dt = datetime.fromisoformat(kickoff_utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(ET)
    return local.strftime("%a %b %-d, %-I:%M %p ET")


def _first_lock(con, season: int, week: int, now_utc: datetime):
    rows = con.execute(
        "SELECT MIN(kickoff_utc) AS ko FROM games "
        "WHERE season = ? AND week = ? AND kickoff_utc > ?",
        (season, week, now_utc.isoformat())).fetchone()
    return rows["ko"] if rows else None


def run_telegram_reminders(con, season: int, now_et: datetime,
                           base_url: str) -> int:
    """Thursday-morning pick reminders, mirroring email: same
    9:00-9:15 AM ET Thursday window, fewer than 5 picks, own dedup
    table so email and Telegram never block each other."""
    if not configured():
        return 0
    try:
        from . import emailer as _emailer
    except ImportError:  # top-level import (tests)
        import emailer as _emailer
    if not _emailer.thursday_reminder_due(now_et):
        return 0
    ensure_tables(con)
    week = _emailer.current_pick_week(con, season)
    now_utc = datetime.now(timezone.utc)
    first_lock = _first_lock(con, season, week, now_utc)
    sent = 0
    for m in _connected_members(con):
        n = _pick_count(con, m["id"], season, week)
        if n >= PICKS_NEEDED:
            continue
        already = con.execute(
            "SELECT 1 FROM telegram_reminders "
            "WHERE season = ? AND week = ? AND member_id = ?",
            (season, week, m["id"])).fetchone()
        if already:
            continue
        open_slots = PICKS_NEEDED - n
        text = (f"Prime5 Week {week}: you have {open_slots} open pick "
                f"slot{'s' if open_slots != 1 else ''} "
                f"({n} of {PICKS_NEEDED} made).")
        if first_lock:
            text += f" First lock: {_fmt_lock(first_lock)}."
        text += f"\nMake your picks: {base_url}/submit/{m['pick_token']}"
        try:
            ok = send_message(m["telegram_chat_id"], text)
        except TelegramBlocked:
            mark_disconnected(con, m["id"])
            continue
        if ok:
            con.execute(
                "INSERT INTO telegram_reminders "
                "(season, week, member_id, sent_at) VALUES (?,?,?,?)",
                (season, week, m["id"], now_utc.isoformat()))
            sent += 1
    con.commit()
    return sent


def run_lock_warnings(con, season: int, base_url: str,
                      now_utc: datetime = None) -> int:
    """Warn connected members with open slots about an hour before a
    kickoff window locks. Rides the 15-minute poller; deduped per
    member per kickoff, so a late poll still warns once, just closer
    to lock."""
    if not configured():
        return 0
    ensure_tables(con)
    now_utc = now_utc or datetime.now(timezone.utc)
    try:
        from . import emailer as _emailer
    except ImportError:
        import emailer as _emailer
    week = _emailer.current_pick_week(con, season)
    kickoffs = [r["kickoff_utc"] for r in con.execute(
        "SELECT DISTINCT kickoff_utc FROM games "
        "WHERE season = ? AND week = ? AND kickoff_utc > ? "
        "AND kickoff_utc <= ? ORDER BY kickoff_utc",
        (season, week, now_utc.isoformat(),
         (now_utc + timedelta(hours=1)).isoformat())).fetchall()]
    if not kickoffs:
        return 0
    sent = 0
    for m in _connected_members(con):
        n = _pick_count(con, m["id"], season, week)
        if n >= PICKS_NEEDED:
            continue
        for ko in kickoffs:
            already = con.execute(
                "SELECT 1 FROM telegram_lock_warnings WHERE season = ? "
                "AND week = ? AND member_id = ? AND kickoff_utc = ?",
                (season, week, m["id"], ko)).fetchone()
            if already:
                continue
            open_slots = PICKS_NEEDED - n
            text = (f"Prime5 Week {week} lock warning: games lock at "
                    f"{_fmt_lock(ko)} and you still have {open_slots} "
                    f"open pick slot{'s' if open_slots != 1 else ''} "
                    f"({n} of {PICKS_NEEDED} made).\n"
                    f"Make your picks: {base_url}/submit/{m['pick_token']}")
            try:
                ok = send_message(m["telegram_chat_id"], text)
            except TelegramBlocked:
                mark_disconnected(con, m["id"])
                break
            if ok:
                con.execute(
                    "INSERT INTO telegram_lock_warnings (season, week, "
                    "member_id, kickoff_utc, sent_at) VALUES (?,?,?,?,?)",
                    (season, week, m["id"], ko, now_utc.isoformat()))
                sent += 1
    con.commit()
    return sent


# ---- Window recap delivery (2026-12-12.10) ----
# After each kickoff window closes, connected + opted-in members get
# their personal MY RECAP paragraph and Vix's line — the same text
# the dashboard card shows, through the same writer/cache
# (app/main.py member_window_recap). Rides the 15-minute poller.
#
# No backfill: the first run stamps telegram_state.recaps_since and
# only windows closing after that stamp are ever sent, so deploying
# mid-week never blasts an already-closed window. A 12-hour grace
# after the delivery moment tolerates poller downtime (and lets a
# member who connects just after a window closes still get that
# fresh recap) without ever sending stale ones.
RECAP_GRACE = timedelta(hours=12)


def recap_deliver_at(close_utc: datetime) -> datetime:
    """When a window's recap may be sent (UTC). Windows closing
    after 11:00 PM ET (Thursday night, Sunday night, Monday night)
    are held until 8:00 AM ET the next morning; a close in the
    small hours before 8 AM waits for that same 8 AM."""
    if close_utc.tzinfo is None:
        close_utc = close_utc.replace(tzinfo=timezone.utc)
    local = close_utc.astimezone(ET)
    if local.hour >= 23:
        morning = (local + timedelta(days=1)).replace(
            hour=8, minute=0, second=0, microsecond=0)
    elif local.hour < 8:
        morning = local.replace(hour=8, minute=0, second=0,
                                microsecond=0)
    else:
        return close_utc
    return morning.astimezone(timezone.utc)


def _recap_message(parts: dict, base_url: str, pick_token: str) -> str:
    lines = [f"MY RECAP — {parts['label']}", "", parts["text"]]
    if parts.get("vix_line"):
        lines += ["", f"VIX: {parts['vix_line']}"]
    lines += ["", f"Dashboard: {base_url}/submit/{pick_token}"]
    return "\n".join(lines)


def run_recap_messages(con, season: int, base_url: str,
                       now_utc: datetime = None) -> int:
    """Send due window recaps. Returns the number sent. Deduped per
    member per (season, week, window) in telegram_recaps, committed
    after each send, so poller cycles and restarts never double-send
    and the overnight hold survives. Safe no-op without a token;
    per-member failures are logged by class and skipped."""
    if not configured():
        return 0
    ensure_tables(con)
    now_utc = now_utc or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    try:
        from . import main as _main
    except ImportError:  # top-level import (tests)
        import main as _main
    windows = _main.recap_delivery_windows(con, season, now_utc)
    row = con.execute(
        "SELECT value FROM telegram_state WHERE key = 'recaps_since'"
    ).fetchone()
    if not row or not row["value"]:
        # First run: seed the no-backfill marker. Windows already
        # closed at deploy time are never sent; the next window to
        # close is the first recap anyone gets.
        con.execute(
            "INSERT INTO telegram_state (key, value) "
            "VALUES ('recaps_since', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (now_utc.isoformat(),))
        con.commit()
        return 0
    since = datetime.fromisoformat(row["value"])
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    members = _connected_members(con)
    if not members:
        return 0
    sent = 0
    blocked = set()
    for win in windows:
        if win["close"] <= since:
            continue
        deliver_at = recap_deliver_at(win["close"])
        if now_utc < deliver_at or now_utc > deliver_at + RECAP_GRACE:
            continue
        for m in members:
            if m["id"] in blocked:
                continue
            if not win["is_final"] and not win["scored_by_test"].get(
                    int(m["is_test"] or 0)):
                continue  # scoreless window never becomes a recap
            already = con.execute(
                "SELECT 1 FROM telegram_recaps WHERE season = ? "
                "AND week = ? AND window_key = ? AND member_id = ?",
                (season, win["week"], win["window_key"],
                 m["id"])).fetchone()
            if already:
                continue
            try:
                member = con.execute(
                    "SELECT * FROM members WHERE id = ?",
                    (m["id"],)).fetchone()
                parts = _main.member_window_recap(
                    con, member, season, win["week"], win["pick_week"],
                    win["window_key"], now_utc)
                if not parts or not parts.get("text"):
                    continue
                text = _recap_message(parts, base_url, m["pick_token"])
                ok = send_message(m["telegram_chat_id"], text)
            except TelegramBlocked:
                mark_disconnected(con, m["id"])
                con.commit()
                blocked.add(m["id"])
                continue
            except Exception as exc:
                log.warning("telegram recap failed for member %s: %s",
                            m["id"], type(exc).__name__)
                continue
            if ok:
                con.execute(
                    "INSERT OR IGNORE INTO telegram_recaps (season, "
                    "week, window_key, member_id, sent_at) "
                    "VALUES (?,?,?,?,?)",
                    (season, win["week"], win["window_key"], m["id"],
                     now_utc.isoformat()))
                con.commit()
                sent += 1
    return sent


# ---- Score alerts (2026-12-12.11) ----
# A private message when one of the member's picks scores, in three
# tiers chosen in the gear menu: 'off', 'big' (sacks, turnovers,
# safeties, defensive TDs — the default), 'every' (tackles too).
# Rides the scoring_events feed the dashboard popups use, checked
# every minute by the telegram timer and on the 15-minute poller as
# fallback; a flock keeps the two from double-sending, and
# telegram_score_alerts dedupes per member per event regardless.
#
# Stint-aware like the popups: a subbed-out player's later plays
# never alert, a sub-in alerts only from entry, bonus picks alert
# (they're the member's picks) but Leg 1 judging stays base-only.
# Events from one poll fetch for one player are one play — a
# pick-six (interception + TD) is one combined message, and several
# alertable plays in one cycle batch into a single message.
#
# No backfill: a watermark in telegram_state advances past every
# processed event, the first run seeds it at the newest event, and
# events from before a member connected never alert them. Downward
# stat corrections send no retraction; recaps settle final numbers.
ALERT_LEVELS = ("off", "big", "every")
BIG_STATS = ("sacks", "interceptions", "forced_fumbles",
             "fumble_recoveries", "safeties", "def_tds")
ALERT_MAX_AGE = timedelta(hours=6)
ALERT_BATCH_LIMIT = 500


def _fmt_pts(value: float) -> str:
    text = f"{abs(value):.2f}".rstrip("0")
    if text.endswith("."):
        text += "0"
    return text


def _play_label(deltas: dict):
    """(label, is_big) for one play's {stat_key: delta}.

    A half-sack (0.5) is a big play — it's a sack, worth a full
    point. A pick-six names itself; other combined big plays join
    with ' + ' (SACK + FORCED FUMBLE). Tackle-only plays keep the
    mock's sentence case.
    """
    def n(key):
        return deltas.get(key, 0) or 0

    parts = []
    if n("def_tds") >= 1 and n("interceptions") >= 1:
        parts.append("PICK-SIX")
    else:
        if n("def_tds"):
            parts.append("DEFENSIVE TD" if n("def_tds") == 1
                         else f"DEFENSIVE TD ×{n('def_tds'):g}")
        if n("interceptions"):
            parts.append("INTERCEPTION" if n("interceptions") == 1
                         else f"INTERCEPTION ×{n('interceptions'):g}")
    if n("safeties"):
        parts.append("SAFETY" if n("safeties") == 1
                     else f"SAFETY ×{n('safeties'):g}")
    if n("forced_fumbles") and n("fumble_recoveries"):
        parts.append("FORCED FUMBLE + RECOVERY")
    elif n("forced_fumbles"):
        parts.append("FORCED FUMBLE")
    elif n("fumble_recoveries"):
        parts.append("FUMBLE RECOVERY")
    if n("sacks"):
        if n("sacks") == 0.5:
            parts.append("HALF SACK")
        elif n("sacks") == 1:
            parts.append("SACK")
        else:
            parts.append(f"SACK ×{n('sacks'):g}")
    if parts:
        return " + ".join(parts), True
    if n("tackles"):
        return ("Tackle" if n("tackles") == 1
                else f"Tackles ×{n('tackles'):g}"), False
    return None, False


def _leg1_crossing_group(con, _bonus, member_id, season, week, stints,
                         bonus_map, groups):
    """Key of the play group that banks Leg 1 in this batch, or None.

    Works backwards from current stint stats minus this batch's
    counted deltas, so a Leg 1 banked before deploy (or before the
    member connected) never re-flags on a later play. Challenges on
    bonus-only stats (solo tackles / passes defended) have no
    scoring events, so they never flag here — the recap covers them.
    """
    challenge = _bonus.challenge_for(con, season, week)
    if not challenge:
        return None
    kind, threshold = challenge["kind"], challenge["threshold"]
    if kind == "turnover_play":
        relevant = set(_bonus.TURNOVER_COLS)
    elif kind in ("tackles", "sacks"):
        relevant = {kind}
    else:
        return None
    base = [s for s in stints if not bonus_map.get(s["player_id"], False)]
    batch_delta = {}
    for g in groups:
        for e in g["events"]:
            if e["stat_key"] in relevant:
                batch_delta[g["player_id"]] = (
                    batch_delta.get(g["player_id"], 0)
                    + (e["new_total"] - e["old_total"]))
    running = {}
    for s in base:
        current = _bonus._stint_challenge_value(s["stats"], kind)
        running[s["player_id"]] = current - batch_delta.get(
            s["player_id"], 0)
    if any(v >= threshold for v in running.values()):
        return None  # already banked before this batch
    for g in groups:
        pid = g["player_id"]
        if pid not in running:
            continue  # bonus pick: alerts, but never banks Leg 1
        before = running[pid]
        for e in g["events"]:
            if e["stat_key"] in relevant:
                running[pid] += e["new_total"] - e["old_total"]
        if before < threshold <= running[pid]:
            return g["key"]
    return None


def run_score_alerts(con, season: int, now_utc: datetime = None) -> int:
    """Send score alerts for new scoring events. Returns messages
    sent. Safe no-op without a token; per-member failures log the
    exception class and hold the watermark so the next cycle
    retries (dedup rows keep already-sent members from repeating)."""
    if not configured():
        return 0
    ensure_tables(con)
    lock = _acquire_poll_lock(con, suffix=".telegram-alerts.lock")
    if lock is None:
        return 0
    try:
        return _run_score_alerts_locked(con, season, now_utc)
    finally:
        lock.close()


def _run_score_alerts_locked(con, season, now_utc) -> int:
    now_utc = now_utc or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    try:
        from . import bonus as _bonus
        from . import scoring as _scoring
        from . import vs_cpu as _vs_cpu
    except ImportError:  # top-level import (tests)
        import bonus as _bonus
        import scoring as _scoring
        import vs_cpu as _vs_cpu
    try:
        max_id = con.execute(
            "SELECT MAX(id) AS m FROM scoring_events").fetchone()["m"] or 0
    except Exception:
        return 0  # scoring_events predates this deploy
    row = con.execute(
        "SELECT value FROM telegram_state "
        "WHERE key = 'score_alerts_watermark'").fetchone()
    if not row or row["value"] is None:
        # First run: seed at the newest event; nothing old alerts.
        con.execute(
            "INSERT INTO telegram_state (key, value) "
            "VALUES ('score_alerts_watermark', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(max_id),))
        con.commit()
        return 0
    watermark = int(row["value"])
    events = con.execute(
        "SELECT * FROM scoring_events WHERE season = ? AND id > ? "
        "ORDER BY id LIMIT ?", (season, watermark, ALERT_BATCH_LIMIT)
    ).fetchall()
    if not events:
        # Watermark may sit past this season's events after a season
        # rollover; keep it at the table max so it never rewinds.
        if max_id > watermark:
            con.execute(
                "UPDATE telegram_state SET value = ? "
                "WHERE key = 'score_alerts_watermark'", (str(max_id),))
            con.commit()
        return 0
    members = [m for m in _connected_members(con)
               if (m["telegram_alert_level"] or "big") in ("big", "every")]
    sent = 0
    failed = False
    smart_id = _vs_cpu.smart_id(con)
    vix_base = {}  # week -> Vix base points
    for m in members:
        level = m["telegram_alert_level"] or "big"
        connected_at = None
        if m["telegram_connected_at"]:
            try:
                connected_at = datetime.fromisoformat(
                    m["telegram_connected_at"])
                if connected_at.tzinfo is None:
                    connected_at = connected_at.replace(
                        tzinfo=timezone.utc)
            except ValueError:
                connected_at = None
        already = {r["event_id"] for r in con.execute(
            "SELECT event_id FROM telegram_score_alerts "
            "WHERE member_id = ? AND event_id > ?",
            (m["id"], watermark))}
        by_week = {}
        for e in events:
            if e["id"] in already:
                continue
            try:
                created = datetime.fromisoformat(e["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue
            if created < now_utc - ALERT_MAX_AGE:
                continue  # stale (poller downtime); recaps settle it
            if connected_at and created <= connected_at:
                continue  # scored before they connected
            by_week.setdefault(e["week"], []).append(e)
        for week, week_events in sorted(by_week.items()):
            try:
                stints = _scoring.member_week_stints(
                    con, m["id"], season, week)
                stint_by_pid = {s["player_id"]: s for s in stints}
                groups = {}
                for e in week_events:
                    st = stint_by_pid.get(e["player_id"])
                    if st is None or not _scoring.stint_counts_event(
                            st, e["stat_key"], e["new_total"]):
                        continue
                    key = (e["player_id"], e["created_at"])
                    groups.setdefault(key, {
                        "key": key, "player_id": e["player_id"],
                        "name": st["name"], "events": []}
                    )["events"].append(e)
                if not groups:
                    continue
                ordered = sorted(groups.values(),
                                 key=lambda g: g["events"][0]["id"])
                bonus_map = _bonus.stint_bonus_map(
                    con, m["id"], season, week)
                crossing = _leg1_crossing_group(
                    con, _bonus, m["id"], season, week, stints,
                    bonus_map, ordered)
                plays = []
                for g in ordered:
                    deltas = {}
                    points = {}
                    for e in g["events"]:
                        deltas[e["stat_key"]] = (
                            deltas.get(e["stat_key"], 0)
                            + (e["new_total"] - e["old_total"]))
                        points[e["stat_key"]] = (
                            points.get(e["stat_key"], 0)
                            + (e["points_delta"] or 0))
                    label, is_big = _play_label(deltas)
                    if label is None:
                        continue
                    banks = (crossing is not None
                             and g["key"] == crossing)
                    # A Leg 1 bank is big news even when the banking
                    # play is a tackle: it alerts on the big tier too.
                    if not is_big and level != "every" and not banks:
                        continue
                    pts = sum(points.get(k, 0) for k in BIG_STATS)
                    if not is_big or level == "every":
                        pts += points.get("tackles", 0)
                    plays.append({"group": g, "label": label,
                                  "is_big": is_big, "banks": banks,
                                  "points": round(pts, 2)})
                if not plays:
                    continue
                total = round(sum(s["points"] for s in stints), 2)
                context = [f"Week {week} total {_fmt_pts(total)}"]
                if any(p["banks"] for p in plays):
                    context.append("Leg 1 banked ✓")
                margin_key = (f"vix_margin:{season}:{week}:{m['id']}")
                margin_sign = None
                if any(p["is_big"] for p in plays) \
                        and smart_id is not None and m["id"] != smart_id:
                    if week not in vix_base:
                        vix_base[week] = _bonus.member_base_points(
                            con, smart_id, season, week)
                    member_base = round(sum(
                        s["points"] for s in stints
                        if not bonus_map.get(s["player_id"], False)), 2)
                    margin = round(member_base - vix_base[week], 2)
                    margin_sign = (margin > 0) - (margin < 0)
                    prev = con.execute(
                        "SELECT value FROM telegram_state WHERE key = ?",
                        (margin_key,)).fetchone()
                    prev_sign = (int(prev["value"])
                                 if prev and prev["value"] is not None
                                 else None)
                    if margin_sign != prev_sign and not (
                            prev_sign is None and margin_sign == 0):
                        if margin > 0:
                            context.append(
                                f"You lead Vix by {_fmt_pts(margin)}")
                        elif margin < 0:
                            context.append(
                                f"Vix leads you by {_fmt_pts(margin)}")
                        else:
                            context.append("Tied with Vix")
                lines = [f"{p['label']} — {p['group']['name']} "
                         f"+{_fmt_pts(p['points'])}" for p in plays]
                if len(plays) == 1 and not plays[0]["is_big"]:
                    text = lines[0] + " · " + " · ".join(context)
                else:
                    text = "\n".join(lines + [" · ".join(context)])
                try:
                    ok = send_message(m["telegram_chat_id"], text)
                except TelegramBlocked:
                    mark_disconnected(con, m["id"])
                    con.commit()
                    break
                if not ok:
                    failed = True
                    continue
                for p in plays:
                    for e in p["group"]["events"]:
                        con.execute(
                            "INSERT OR IGNORE INTO telegram_score_alerts "
                            "(member_id, event_id, sent_at) "
                            "VALUES (?,?,?)",
                            (m["id"], e["id"], now_utc.isoformat()))
                if margin_sign is not None:
                    con.execute(
                        "INSERT INTO telegram_state (key, value) "
                        "VALUES (?, ?) ON CONFLICT(key) DO UPDATE "
                        "SET value = excluded.value",
                        (margin_key, str(margin_sign)))
                con.commit()
                sent += 1
            except TelegramBlocked:
                mark_disconnected(con, m["id"])
                con.commit()
                break
            except Exception as exc:
                log.warning("telegram score alert failed for member "
                            "%s: %s", m["id"], type(exc).__name__)
                failed = True
    if not failed:
        con.execute(
            "UPDATE telegram_state SET value = ? "
            "WHERE key = 'score_alerts_watermark'",
            (str(events[-1]["id"]),))
        con.commit()
    return sent
