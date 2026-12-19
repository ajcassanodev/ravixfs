"""Telegram private messages (2026-12-12.7; 1-minute connection
checks 2026-12-12.8; window recap delivery 2026-12-12.10; score
alerts 2026-12-12.11; picks bot 2026-12-15.2; webhook delivery
2026-12-15.3).

Replaces SMS in the settings gear menu (SMS backend stays dormant).
Members connect once via a t.me deep link carrying a per-member random
link code; inbound updates arrive by webhook (Telegram pushes to
POST /telegram/webhook the instant a message lands) or, as fallback,
a 1-minute telegram-only timer (poller/telegram_fast.py, 15-minute
poller behind it) polling getUpdates. Either path funnels into
handle_update(), so behavior is identical; update_id dedupe in
telegram_state makes redelivery harmless. From connection on, the
site can message the member privately:
Thursday pick reminders (mirroring email), lock warnings an hour
before a kickoff window while slots are still open, their
personal MY RECAP + Vix line after each kickoff window closes
(held overnight when a window closes late), and score alerts when
one of their picks scores (three tiers: off / big plays / every
score, big plays by default).

Since 2026-12-15.2 the bot also takes orders: a linked member can
message in plain words ("swap Rousseau for Parsons", "who do I
have") and the AI interprets the intent into structured JSON, but
deterministic code resolves names, validates against the same rules
as the web (app/pick_actions.py), and nothing state-changing applies
without an explicit Confirm tap on an inline keyboard. See the
"picks bot" section at the bottom of this module.

Config from the environment:
    TELEGRAM_BOT_TOKEN     (BotFather token; never logged)
    TELEGRAM_BOT_USERNAME  (bot username, with or without @)
    TELEGRAM_INBOUND       "webhook" or "poll" (default poll).
                           Telegram forbids getUpdates while a
                           webhook is set (409), so in webhook mode
                           poll_updates is a no-op; score alerts and
                           other outbound sends still run.
    TELEGRAM_WEBHOOK_SECRET  secret_token Telegram echoes back in
                           the X-Telegram-Bot-Api-Secret-Token header;
                           the webhook route rejects anything else.
                           Unset disables the route (polling only).
    TELEGRAM_WEBHOOK_BASE_URL  public base for setWebhook
                           (default https://staging.ravixfs.com).
                           Setup: poller/telegram_webhook_setup.py.

Safe no-op when unset, same pattern as Tank01/email: no token means no
polling and no sends; no username means the settings section hides.
All HTTP goes through _api() with a timeout; failures log the exception
class only, never the token or a URL containing it, and never raise into
the dashboard or poller.
"""
import difflib
import fcntl
import json
import logging
import os
import re
import secrets
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:
    from . import bonus as _bonus
    from . import db as _db
    from . import gamestate as _gamestate
    from . import pick_actions as _pick_actions
    from . import recap as _recap
    from . import scoring as _scoring
except ImportError:  # top-level import (tests)
    import bonus as _bonus
    import db as _db
    import gamestate as _gamestate
    import pick_actions as _pick_actions
    import recap as _recap
    import scoring as _scoring

log = logging.getLogger("ravixfs.telegram")
ET = ZoneInfo("America/New_York")

PICKS_NEEDED = 5
WELCOME = ("You're connected to Prime5 Alerts. I'll message you here "
           "when picks are open, a lock is coming, a window recap "
           "lands, or one of your picks scores. You can also message "
           "me to manage your picks — try \"who do I have\" or "
           "\"swap Rousseau for Parsons\". Nothing changes without "
           "your Confirm tap.")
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


def inbound_mode() -> str:
    """Inbound delivery mode: "webhook" (Telegram pushes updates to
    POST /telegram/webhook) or "poll" (getUpdates on the timers,
    the default and the fallback)."""
    mode = (os.environ.get("TELEGRAM_INBOUND") or "").strip().lower()
    return "webhook" if mode == "webhook" else "poll"


def webhook_secret() -> str:
    return (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip()


def webhook_url() -> str:
    base = (os.environ.get("TELEGRAM_WEBHOOK_BASE_URL")
            or "https://staging.ravixfs.com").strip().rstrip("/")
    return base + "/telegram/webhook"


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
    if "telegram_analytics_opt_in" not in cols:
        # Week-chances + pick alerts (Adam, Dec 16, 2026). Opt-in,
        # off by default.
        con.execute("ALTER TABLE members ADD COLUMN "
                    "telegram_analytics_opt_in INTEGER NOT NULL DEFAULT 0")
    if "telegram_popup_dismissed" not in cols:
        # Connect-popup "Don't show again" (2026-12-15.4). Permanent
        # per-member dismissal; connected members never see the
        # popup regardless.
        con.execute("ALTER TABLE members ADD COLUMN "
                    "telegram_popup_dismissed INTEGER NOT NULL DEFAULT 0")
    if "trash_rating" not in cols:
        # Trash-talk rating (Adam, Dec 19, 2026): 'G' | 'PG13' | 'R',
        # movie-style. The member's rating is the ceiling for how
        # Vix talks to them. Default PG-13.
        con.execute("ALTER TABLE members ADD COLUMN trash_rating "
                    "TEXT NOT NULL DEFAULT 'G'")
    if "trash_style" not in cols:
        # Learned talk style profile (JSON): profanity rate, message
        # length, caps/exclamation habits. Vix mirrors within the
        # member's rating ceiling.
        con.execute("ALTER TABLE members ADD COLUMN trash_style TEXT")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_chat_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "member_id INTEGER NOT NULL REFERENCES members(id), "
        "role TEXT NOT NULL, text TEXT NOT NULL, "
        "created_at TEXT NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_news_messages ("
        "member_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "window_key TEXT NOT NULL, "
        "PRIMARY KEY (member_id, message_id))")
    try:
        nc_cols = {r["name"] for r in con.execute(
            "PRAGMA table_info(news_comments)")}
        if nc_cols and "source" not in nc_cols:
            con.execute("ALTER TABLE news_comments ADD COLUMN "
                        "source TEXT NOT NULL DEFAULT 'web'")
    except Exception:
        pass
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
        "CREATE TABLE IF NOT EXISTS telegram_pending_actions ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "member_id INTEGER NOT NULL REFERENCES members(id), "
        "chat_id TEXT NOT NULL, action TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'pending', "
        "created_at TEXT NOT NULL, expires_at TEXT NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_injury_alerts ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "member_id INTEGER NOT NULL, player_id TEXT NOT NULL, "
        "designation TEXT NOT NULL, sent_at TEXT NOT NULL, "
        "PRIMARY KEY (season, week, member_id, player_id, designation))")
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


def send_message(chat_id, text: str, reply_markup=None) -> bool:
    """Send one private message. True on success, False when
    unconfigured/failed. Raises TelegramBlocked if the member blocked
    the bot."""
    if not chat_id or not configured():
        return False
    payload = {"chat_id": chat_id, "text": text,
               "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    result = _api("sendMessage", payload)
    return result is not None


def send_message_id(chat_id, text: str, reply_markup=None):
    """Like send_message but returns Telegram's message_id (or
    None) so swipe-replies can be mapped back to what we sent."""
    if not chat_id or not configured():
        return None
    payload = {"chat_id": chat_id, "text": text,
               "disable_web_page_preview": True}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    result = _api("sendMessage", payload)
    if isinstance(result, dict):
        return result.get("message_id")
    return None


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


def dismiss_connect_popup(con, member_id: int) -> None:
    """Record the member's permanent "Don't show again" on the
    Telegram connect popup (2026-12-15.4)."""
    ensure_tables(con)
    con.execute(
        "UPDATE members SET telegram_popup_dismissed = 1 WHERE id = ?",
        (member_id,))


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
    """Read pending bot updates (linking, /stop, picks-bot messages
    and Confirm/Cancel taps). Returns the number of members newly
    connected. Offset tracked in telegram_state so each update is
    handled once. Safe no-op without a token, and a no-op in webhook
    mode (Telegram 409s getUpdates while a webhook is set; inbound
    arrives via POST /telegram/webhook instead — outbound reminders,
    recaps and score alerts are unaffected). Skips (returns 0) when
    another poll_updates run already holds the lock."""
    if not configured() or inbound_mode() == "webhook":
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
    updates = _api("getUpdates", {
        "offset": offset, "timeout": 0,
        "allowed_updates": ["message", "callback_query"]})
    if not updates:
        return 0
    connected = 0
    for upd in updates:
        try:
            offset = max(offset, int(upd.get("update_id", 0)) + 1)
        except (TypeError, ValueError, AttributeError):
            continue
        # One bad update must never break the rest of the cycle
        # (linking, reminders, recaps and alerts share this poller).
        try:
            if handle_update(con, upd):
                connected += 1
        except TelegramBlocked:
            pass  # member blocked the bot; send paths mark them off
        except Exception as exc:
            log.warning("telegram update handling failed: %s",
                        type(exc).__name__)
    con.execute(
        "INSERT INTO telegram_state (key, value) VALUES ('update_offset', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(offset),))
    con.commit()
    return connected


def _claim_update(con, update_id) -> bool:
    """Idempotency claim (2026-12-15.3): True the first time an
    update_id is seen, False on redelivery. Telegram may deliver a
    webhook update more than once (and getUpdates can overlap a
    webhook switch), so the highest processed id is kept in
    telegram_state and anything at or below it is skipped. The
    claim is written before handling: a handler crash must not make
    Telegram redeliver into a double-apply. Updates without a
    usable id are processed unclaimed."""
    try:
        uid = int(update_id)
    except (TypeError, ValueError):
        return True
    ensure_tables(con)
    cur = con.execute(
        "INSERT INTO telegram_state (key, value) "
        "VALUES ('last_update_id', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value "
        "WHERE CAST(telegram_state.value AS INTEGER) "
        "< CAST(excluded.value AS INTEGER)",
        (str(uid),))
    con.commit()
    return cur.rowcount > 0


def handle_update(con, update) -> bool:
    """Handle one Telegram update (message or callback_query).
    Shared by the webhook route and getUpdates polling so behavior
    is identical either way. Returns True when a member was newly
    connected (/start with a valid code). Duplicate update_ids are
    skipped. May raise on unexpected errors — callers decide: the
    poller logs and moves on, the webhook route logs and still
    returns 200 so Telegram doesn't retry-storm."""
    if not isinstance(update, dict):
        return False
    if not _claim_update(con, update.get("update_id")):
        return False
    ensure_tables(con)
    if update.get("callback_query"):
        _handle_callback(con, update["callback_query"])
        return False
    msg = update.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id or not text:
        return False
    parts = text.split()
    command = parts[0].split("@")[0].lower()
    if command == "/start":
        return _handle_start(con, chat_id,
                             parts[1] if len(parts) > 1 else "")
    if command == "/stop":
        member = con.execute(
            "SELECT id FROM members WHERE telegram_chat_id = ?",
            (str(chat_id),)).fetchone()
        if member:
            con.execute(
                "UPDATE members SET telegram_opt_in = 0 "
                "WHERE id = ?", (member["id"],))
            con.commit()
            try:
                send_message(
                    chat_id,
                    "Paused. Turn Telegram messages back on in "
                    "the site's gear menu any time.")
            except TelegramBlocked:
                mark_disconnected(con, member["id"])
                con.commit()
        return False
    if command.startswith("/"):
        _bot_reply(con, chat_id, BOT_HELP)
        return False
    reply_to = (msg.get("reply_to_message") or {}).get("message_id")
    _handle_bot_message(con, chat_id, text, reply_to=reply_to)
    return False


# ------------------------------------------------------- webhook admin
# Used by poller/telegram_webhook_setup.py on the server. The secret
# travels only in the setWebhook payload; nothing here logs it.

def set_webhook() -> bool:
    """Point Telegram at our webhook route with the env secret.
    Pending updates are kept (drop_pending_updates=False) so nothing
    sent during the switch is lost. True on success."""
    secret = webhook_secret()
    if not configured() or not secret:
        return False
    result = _api("setWebhook", {
        "url": webhook_url(),
        "secret_token": secret,
        "allowed_updates": ["message", "callback_query"],
        "drop_pending_updates": False,
        "max_connections": 10,
    })
    return result is True


def delete_webhook() -> bool:
    """Remove the webhook, reverting inbound to getUpdates polling.
    Pending updates are kept for the poller to pick up."""
    if not configured():
        return False
    result = _api("deleteWebhook", {"drop_pending_updates": False})
    return result is True


def webhook_info():
    """getWebhookInfo result dict, or None on failure. Contains no
    token or secret — safe to print."""
    if not configured():
        return None
    return _api("getWebhookInfo", {})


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


_INJURY_DESIGNATIONS = ("questionable", "doubtful", "out")


def run_injury_alerts(con, season: int, now_utc: datetime = None) -> int:
    """Heads-up + suggested swap when an opted-in member's pick is
    designated questionable/doubtful/out before lock (Adam, Dec 16,
    2026). Deduped per member/player/designation/week; the swap
    applies only on the member's Confirm tap, like every bot change.
    """
    if not configured():
        return 0
    ensure_tables(con)
    now_utc = now_utc or datetime.now(timezone.utc)
    try:
        from . import main as _main
        from . import db as _db
    except ImportError:
        import main as _main
        import db as _db
    week = _db.current_pick_week(con, season)
    try:
        injuries = {r["player_id"]: r["designation"] for r in con.execute(
            "SELECT player_id, designation FROM player_injuries")}
    except Exception:
        return 0  # injury table predates this deploy
    if not injuries:
        return 0
    sent = 0
    for m in _connected_members(con):
        member = con.execute("SELECT * FROM members WHERE id = ?",
                             (m["id"],)).fetchone()
        if not dict(member).get("telegram_analytics_opt_in"):
            continue
        ctx = _bot_context(con, member, now_utc)
        picked = {p["player_id"] for p in ctx["picks"]}
        suggested = set()  # never offer the same swap twice in one run
        for pick in ctx["picks"]:
            pid = pick["player_id"]
            desig = (injuries.get(pid) or "").strip().lower()
            if desig not in _INJURY_DESIGNATIONS:
                continue
            ko = _db.player_kickoff(con, pid, season, week)
            if not ko:
                continue
            ko_dt = datetime.fromisoformat(ko)
            if ko_dt.tzinfo is None:
                ko_dt = ko_dt.replace(tzinfo=timezone.utc)
            if ko_dt <= now_utc:
                continue  # locked; a sub suggestion is a different flow
            already = con.execute(
                "SELECT 1 FROM telegram_injury_alerts WHERE season = ? "
                "AND week = ? AND member_id = ? AND player_id = ? "
                "AND designation = ?",
                (season, week, m["id"], pid, desig)).fetchone()
            if already:
                continue
            # Best available swap by Adj projection, not already picked,
            # game not started.
            suggestion = None
            try:
                through = max(1, week - 1)
                from . import scoring as _scoring
                from . import matchup as _matchup
                rows = _scoring.projections(con, season, through)
                _matchup.annotate_rows(con, season, week, through, rows,
                                       _scoring.scoring_map(con))
                for r in sorted(rows, key=lambda d: -d.get(
                        "adj_pts", d["proj_pts"])):
                    if r["player_id"] in picked or r["player_id"] in suggested:
                        continue
                    if (injuries.get(r["player_id"]) or "").strip(
                    ).lower() in _INJURY_DESIGNATIONS:
                        continue
                    rko = _db.player_kickoff(con, r["player_id"],
                                             season, week)
                    if not rko:
                        continue
                    rko_dt = datetime.fromisoformat(rko)
                    if rko_dt.tzinfo is None:
                        rko_dt = rko_dt.replace(tzinfo=timezone.utc)
                    if rko_dt <= now_utc:
                        continue
                    suggestion = (r, rko)
                    suggested.add(r["player_id"])
                    break
            except Exception:
                suggestion = None
            headline = (
                f"Heads up: {pick['name']} is listed {desig} for "
                f"{_fmt_lock(ko)}.")
            if suggestion:
                r, rko = suggestion
                headline += (
                    f" Best available swap: {r['name']} "
                    f"({r['team']}, locks {_fmt_lock(rko)}, "
                    f"Adj {r.get('adj_pts', r['proj_pts']):.2f}).")
                action = {"kind": "swap", "out_id": pid,
                          "in_id": r["player_id"]}
                err, _info, _h, warnings, lock_iso = _validate_proposal(
                    con, member, ctx, action, now_utc)
                if err:
                    continue
                _propose(con, member, m["telegram_chat_id"], ctx,
                         action, headline, warnings, lock_iso, now_utc)
            else:
                send_message(m["telegram_chat_id"], headline)
            con.execute(
                "INSERT OR IGNORE INTO telegram_injury_alerts (season, "
                "week, member_id, player_id, designation, sent_at) "
                "VALUES (?,?,?,?,?,?)",
                (season, week, m["id"], pid, desig,
                 now_utc.isoformat()))
            con.commit()
            sent += 1
    return sent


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


def _recap_message(parts: dict, base_url: str, pick_token: str,
                   analytics: dict = None, week: int = None) -> str:
    lines = [f"MY RECAP — {parts['label']}", "", parts["text"]]
    if parts.get("vix_line"):
        lines += ["", f"VIX: {parts['vix_line']}"]
    if analytics:
        # Week chances (Adam, Dec 16, 2026), opt-in members only.
        lines += ["",
                  f"Chance to win Week {week}: "
                  f"{analytics['win_pct']}% · beat Vix: "
                  f"{analytics['beat_vix_pct']}% · projected finish "
                  f"#{analytics['proj_rank']} of {analytics['field']} "
                  f"(model estimate)"]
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
                analytics = None
                if dict(member).get("telegram_analytics_opt_in"):
                    members = [(r["id"], r["name"]) for r in con.execute(
                        "SELECT id, name FROM members WHERE "
                        "COALESCE(is_active, 1) = 1 AND "
                        "COALESCE(is_test, 0) = ? ORDER BY name",
                        (int(member["is_test"] or 0),))]
                    analytics = _main._week_analytics(
                        con, season, win["pick_week"],
                        members).get(member["name"])
                text = _recap_message(parts, base_url, m["pick_token"],
                                      analytics, win["pick_week"])
                msg_id = send_message_id(m["telegram_chat_id"], text)
                ok = msg_id is not None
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
                    "INSERT OR REPLACE INTO telegram_news_messages "
                    "(member_id, message_id, season, week, window_key) "
                    "VALUES (?,?,?,?,?)",
                    (m["id"], msg_id, season, win["week"],
                     win["window_key"]))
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
    challenge = _bonus.draw_challenge(con, season, week)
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


# ---------------------------------------------------------- picks bot
# (2026-12-15.2) Members manage picks by messaging the bot. The LLM
# only interprets: message + member context in, structured intent
# JSON out. Deterministic code resolves player names, validates via
# app/pick_actions.py (the same rules as the web), and every
# state-changing proposal waits for an explicit Confirm tap.
# Questions are answered from DB facts with composed text, so numbers
# are never model-invented. No MODEL_API_KEY: questions still answer,
# pick changes reply that the AI writer isn't configured.

BOT_HELP = (
    "I can manage your picks and answer questions. Try:\n"
    "• who do I have\n"
    "• add Boye Mafe\n"
    "• swap Rousseau for Parsons\n"
    "• drop Watt\n"
    "• am I beating Vix\n"
    "• when does Bailey lock\n"
    "Every change asks for your Confirm tap first. Nothing applies "
    "on its own.\n"
    "You can also just talk trash with Vix — she talks back at your "
    "rating (G / PG-13 / R, set it in the gear menu, or say "
    "\"set rating R\").")
BOT_UNLINKED = (
    "Hi — to manage picks here, connect first: open the gear menu on "
    "the Prime5 site and tap Connect Telegram. That link carries "
    "your personal code.")
BOT_NO_AI = (
    "Pick changes by message need the AI writer configured on the "
    "server, and it isn't right now. I can still answer questions — "
    "try \"who do I have\" — or make the change on the site.")
_PENDING_TTL = timedelta(minutes=30)
_INTENTS = {"add_player", "drop_player", "swap_players", "sub_player",
            "question", "chat", "unknown"}

_BOT_SYSTEM_PROMPT = """\
You interpret messages to the Ravix Fantasy Sports Telegram bot. \
Members pick five defensive NFL players each week (plus bonus picks \
when earned) and can ask the bot to change picks or answer questions. \
Vix is the computer opponent.

Reply with ONLY a JSON object, no prose, no code fences:
{"intent": "add_player"|"drop_player"|"swap_players"|"sub_player"|"question"|"chat"|"unknown",
 "player_in": "<name as the member stated it, or null>",
 "player_out": "<name as the member stated it, or null>",
 "question_kind": "lineup"|"score"|"vs_vix"|"lock"|"slots"|"leg1"|"general"|null}

Rules:
- add_player: member wants to add/pick/sign one player (player_in).
- drop_player: member wants to drop/remove/cut one player (player_out).
- swap_players: replace one pick with another before kickoff. \
"swap X for Y" and "replace X with Y" both mean X out, Y in.
- sub_player: a live in-game substitution. "sub X for Y" means X out, \
Y in; "sub in Y for X" means Y in, X out. Use sub_player only when \
the member says sub/substitute or the context shows the game is live \
and they ask to change a player whose game has started.
- question: anything asking for information. question_kind: lineup \
(who do I have), score (my points), vs_vix (am I beating Vix), lock \
(when does a player lock — put the name in player_in), slots (how \
many picks/slots left), leg1 (bonus challenge status), general \
(anything else answerable from the context).
- chat: trash talk, banter, opinions, greetings, or conversation \
with Vix the computer opponent that is not a pick change or a \
factual question (e.g. "your lineup is trash", "I'm winning this \
week", "what do you think of my picks").
- unknown: anything you cannot map confidently. Never guess a \
player name the member did not state.
- Copy player names exactly as stated; do not expand nicknames or \
fix spelling. The member context lists their current picks."""


def _send_typing(chat_id) -> None:
    """Best-effort typing indicator; never blocks the reply."""
    try:
        _api("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    except TelegramBlocked:
        pass


def _bot_reply(con, chat_id, text, reply_markup=None) -> None:
    """Best-effort bot reply; a blocked bot marks the member off."""
    try:
        send_message(chat_id, text, reply_markup=reply_markup)
    except TelegramBlocked:
        member = con.execute(
            "SELECT id FROM members WHERE telegram_chat_id = ?",
            (str(chat_id),)).fetchone()
        if member:
            mark_disconnected(con, member["id"])
            con.commit()


def _linked_member(con, chat_id):
    return con.execute(
        "SELECT * FROM members WHERE telegram_chat_id = ? "
        "AND telegram_opt_in = 1 AND COALESCE(is_active, 1) = 1",
        (str(chat_id),)).fetchone()


def _fmt_pts(value) -> str:
    return f"{float(value or 0):.1f}"


def _bot_context(con, member, now=None) -> dict:
    """DB facts for intent parsing and answers: week, cap, active
    lineup with lock times and points, Leg 1, score vs Vix."""
    season = _db.current_season(con)
    week = _db.current_pick_week(con, season)
    cap = _bonus.cap_for(con, member["id"], season, week)
    stints = _scoring.member_week_stints(con, member["id"], season, week)
    picks = []
    for st in stints:
        if not st["active"]:
            continue
        ko = _db.player_kickoff(con, st["player_id"], season, week)
        picks.append({
            "player_id": st["player_id"], "name": st["name"],
            "team": st["team"], "points": st["points"],
            "kickoff_utc": ko,
            "lock": _fmt_lock(ko) if ko else "bye week",
            "locked": _pick_actions.ko_started(ko, now),
        })
    total = round(sum(s["points"] for s in stints), 2)
    challenge = _bonus.draw_challenge(con, season, week)
    banked, hit_name, _ = (False, None, 0.0)
    if challenge:
        banked, hit_name, _ = _bonus.leg1_banked(
            con, member["id"], season, week, challenge)
    smart_id = _bonus._smart_id(con)
    vix_points = (_bonus.member_base_points(con, smart_id, season, week)
                  if smart_id else None)
    return {
        "season": season, "week": week, "cap": cap,
        "picks": picks, "slots_open": max(0, cap - len(picks)),
        "week_points": total,
        "base_points": _bonus.member_base_points(
            con, member["id"], season, week),
        "vix_base_points": vix_points,
        "leg1_challenge": challenge["label"] if challenge else None,
        "leg1_banked": banked, "leg1_hit_player": hit_name,
        "subs_left": max(0, _scoring.MAX_SUBS - len(
            _scoring.week_subs(con, member["id"], season, week))),
    }


def _lineup_text(ctx, picks=None) -> str:
    picks = ctx["picks"] if picks is None else picks
    lines = [f"Week {ctx['week']} — {len(picks)} of {ctx['cap']} "
             "slots filled:"]
    if not picks:
        lines.append("No picks yet.")
    for p in picks:
        lines.append(f"• {p['name']} ({p['team']}) — {p['lock']}, "
                     f"{_fmt_pts(p['points'])} pts")
    if ctx["slots_open"] and picks is ctx["picks"]:
        lines.append(f"{ctx['slots_open']} slot"
                     f"{'s' if ctx['slots_open'] != 1 else ''} open.")
    return "\n".join(lines)


# ------------------------------------------------------- name resolving

def _norm_name(name: str) -> str:
    name = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    return " ".join(name.split())


def _resolve_name(con, stated: str):
    """Stated name -> (row, candidates). Exact full name wins; then a
    unique last name; then a unique fuzzy full-name match. Anything
    ambiguous returns candidates for the bot to ask about — it never
    guesses."""
    stated = (stated or "").strip()
    if not stated:
        return None, []
    rows = con.execute(
        "SELECT * FROM players WHERE position_group IN ('DB','DL','LB')"
    ).fetchall()
    want = _norm_name(stated)
    exact = [r for r in rows if _norm_name(r["name"]) == want]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, exact
    last = want.split()[-1] if want else ""
    by_last = [r for r in rows
               if _norm_name(r["name"]).split()[-1:] == [last]]
    if len(by_last) == 1:
        return by_last[0], []
    if len(by_last) > 1 and len(want.split()) == 1:
        return None, by_last
    scored = sorted(
        ((difflib.SequenceMatcher(None, want, _norm_name(r["name"]))
          .ratio(), r) for r in rows),
        key=lambda t: -t[0])
    if scored and scored[0][0] >= 0.82:
        top = scored[0][0]
        near = [r for score, r in scored if score >= top - 0.03]
        if len(near) == 1:
            return near[0], []
        return None, near[:5]
    return None, []


def _ask_which(chat_id, con, stated, candidates, verb_phrase):
    names = " or ".join(
        f"{r['name']} ({r['team']}, {r['position']})"
        for r in candidates[:5])
    _bot_reply(con, chat_id,
               f"Which {stated} do you mean — {names}? "
               f"Reply with the full name, like \"{verb_phrase} "
               f"{candidates[0]['name']}\".")


# --------------------------------------------------------- intent parse

def _parse_intent_llm(text: str, ctx: dict):
    """LLM intent JSON, or None on any failure. The model interprets
    only; names come back as stated and are resolved in code."""
    facts = {k: ctx[k] for k in
             ("week", "cap", "slots_open", "week_points",
              "leg1_challenge", "leg1_banked", "subs_left")}
    facts["picks"] = [{"name": p["name"], "team": p["team"],
                       "lock": p["lock"], "locked": p["locked"],
                       "points": p["points"]} for p in ctx["picks"]]
    user = ("Member context:\n" + json.dumps(facts, indent=1) +
            "\n\nMessage:\n" + text)
    try:
        raw = _recap.llm_chat(_BOT_SYSTEM_PROMPT, user, max_tokens=200)
    except Exception as exc:
        log.warning("telegram bot intent parse failed: %s",
                    type(exc).__name__)
        return None
    if not raw:
        return None
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?|```$", "", raw).strip()
    try:
        intent = json.loads(raw)
    except (ValueError, TypeError):
        log.warning("telegram bot intent parse failed: bad JSON")
        return None
    if not isinstance(intent, dict) \
            or intent.get("intent") not in _INTENTS:
        return None
    return intent


_QUESTION_PATTERNS = [
    ("vs_vix", r"\b(vix|beating|winning|ahead)\b"),
    ("leg1", r"\b(leg ?1|bonus|challenge)\b"),
    ("slots", r"\b(slots?|how many (picks|left)|open)\b"),
    ("score", r"\b(score|points|how am i doing)\b"),
    ("lineup", r"\b(who do i have|my (picks|lineup|team)|lineup)\b"),
]


def _parse_question_deterministic(text: str):
    """Keyword question routing for when the LLM is unavailable."""
    low = text.lower()
    m = re.search(r"when does (.+?) lock", low)
    if m:
        return {"intent": "question", "question_kind": "lock",
                "player_in": m.group(1).strip(), "player_out": None}
    for kind, pattern in _QUESTION_PATTERNS:
        if re.search(pattern, low):
            return {"intent": "question", "question_kind": kind,
                    "player_in": None, "player_out": None}
    return None


# -------------------------------------------------------------- answers

def _answer_question(con, member, ctx, intent) -> str:
    kind = intent.get("question_kind") or "general"
    if kind == "lineup":
        return _lineup_text(ctx)
    if kind == "score":
        return (f"Week {ctx['week']}: {_fmt_pts(ctx['week_points'])} "
                f"points so far.\n" + _lineup_text(ctx))
    if kind == "vs_vix":
        if ctx["vix_base_points"] is None:
            return "Vix hasn't fielded a lineup this week yet."
        mine, hers = ctx["base_points"], ctx["vix_base_points"]
        if mine > hers:
            lead = f"You're ahead of Vix {_fmt_pts(mine)} to {_fmt_pts(hers)}"
        elif mine < hers:
            lead = f"Vix leads {_fmt_pts(hers)} to {_fmt_pts(mine)}"
        else:
            lead = f"Tied with Vix at {_fmt_pts(mine)}"
        leg = ("Leg 1 is banked, so beating her earns the bonus pick."
               if ctx["leg1_banked"] else
               "Leg 1 isn't banked yet, so the duel doesn't pay "
               "until it is.")
        return f"{lead} on base picks. {leg}"
    if kind == "slots":
        return (f"{len(ctx['picks'])} of {ctx['cap']} slots filled, "
                f"{ctx['slots_open']} open. Subs left this week: "
                f"{ctx['subs_left']}.")
    if kind == "leg1":
        if not ctx["leg1_challenge"]:
            return "No Leg 1 challenge this week."
        if ctx["leg1_banked"]:
            return (f"Leg 1 banked — {ctx['leg1_hit_player']} cleared "
                    f"\"{ctx['leg1_challenge']}\". Beating Vix now "
                    "earns the second bonus pick.")
        return (f"Leg 1 is \"{ctx['leg1_challenge']}\" and it isn't "
                "banked yet. One of your base picks has to clear it.")
    if kind == "lock":
        stated = intent.get("player_in") or ""
        row, candidates = _resolve_name(con, stated)
        if candidates:
            names = " or ".join(
                f"{r['name']} ({r['team']})" for r in candidates[:5])
            return f"Which {stated} — {names}?"
        if not row:
            return f"I can't find a defensive player named {stated}."
        ko = _db.player_kickoff(con, row["player_id"], ctx["season"],
                                ctx["week"])
        if not ko:
            return f"{row['name']} is on bye in Week {ctx['week']}."
        state = "already locked" if _pick_actions.ko_started(ko) \
            else "locks"
        return f"{row['name']} {state} {_fmt_lock(ko)}."
    return BOT_HELP


# ------------------------------------------------------------ proposals

def _player_warnings(con, ctx, row) -> list:
    """Known-status warnings from existing data only (no new feeds):
    roster status chip and bye week."""
    warnings = []
    chip = _scoring.status_chip(row["status"])
    if chip["kind"] != "ok":
        warnings.append(f"Heads up: {row['name']} is listed as "
                        f"{chip['label']} — he may not play.")
    ko = _db.player_kickoff(con, row["player_id"], ctx["season"],
                            ctx["week"])
    if not ko:
        warnings.append(f"Heads up: {row['name']} is on bye in "
                        f"Week {ctx['week']} and would score 0.")
    return warnings


def _resulting_picks(ctx, action, in_row=None, out_pid=None,
                     in_lock=""):
    picks = [dict(p) for p in ctx["picks"]]
    if out_pid:
        picks = [p for p in picks if p["player_id"] != out_pid]
    if in_row is not None:
        picks.append({"player_id": in_row["player_id"],
                      "name": in_row["name"], "team": in_row["team"],
                      "points": 0.0, "lock": in_lock, "locked": False,
                      "kickoff_utc": None})
    return picks


def _propose(con, member, chat_id, ctx, action: dict, headline: str,
             warnings: list, lock_iso, now=None) -> None:
    """Store a pending action and send the Confirm/Cancel keyboard.
    The action applies only on the member's Confirm tap, after
    re-validation; it expires at the earlier of 30 minutes and the
    relevant lock."""
    now = now or datetime.now(timezone.utc)
    expires = now + _PENDING_TTL
    if lock_iso:
        lock_dt = datetime.fromisoformat(lock_iso)
        if lock_dt.tzinfo is None:
            lock_dt = lock_dt.replace(tzinfo=timezone.utc)
        if now < lock_dt < expires:
            expires = lock_dt
    action = dict(action, season=ctx["season"], week=ctx["week"])
    cur = con.execute(
        "INSERT INTO telegram_pending_actions (member_id, chat_id, "
        "action, status, created_at, expires_at) "
        "VALUES (?,?,?,'pending',?,?)",
        (member["id"], str(chat_id), json.dumps(action),
         now.isoformat(), expires.isoformat()))
    con.commit()
    pending_id = cur.lastrowid
    lines = [headline] + warnings
    lines.append("Tap Confirm to apply. Nothing changes until you do.")
    keyboard = {"inline_keyboard": [[
        {"text": "Confirm", "callback_data": f"bot:confirm:{pending_id}"},
        {"text": "Cancel", "callback_data": f"bot:cancel:{pending_id}"},
    ]]}
    _bot_reply(con, chat_id, "\n".join(lines), reply_markup=keyboard)


def _validate_proposal(con, member, ctx, action, now=None):
    """Dry-run validation for a proposal. Returns (err, info,
    headline, warnings, lock_iso). Apply re-validates for real."""
    season, week = ctx["season"], ctx["week"]
    kind = action["kind"]
    if kind == "add":
        err, info = _pick_actions.validate_add(
            con, member, season, week, action["in_id"], now)
        if err:
            return err, None, None, [], None
        row = info["prow"]
        lock = _fmt_lock(info["kickoff"]) if info["kickoff"] else "bye"
        headline = (f"Add {row['name']} ({row['team']}, "
                    f"{row['position']}) — locks {lock}. That fills "
                    f"slot {len(ctx['picks']) + 1} of {ctx['cap']}.\n"
                    + _lineup_text(ctx, _resulting_picks(
                        ctx, action, row, in_lock=lock)))
        return None, info, headline, _player_warnings(con, ctx, row), \
            info["kickoff"]
    if kind == "drop":
        err, info = _pick_actions.validate_drop(
            con, member, season, week, action["out_id"], now)
        if err:
            return err, None, None, [], None
        row = info["row"]
        headline = (f"Drop {row['name']} ({row['team']}). That opens "
                    f"a slot ({len(ctx['picks']) - 1} of {ctx['cap']} "
                    "filled).\n"
                    + _lineup_text(ctx, _resulting_picks(
                        ctx, action, out_pid=action["out_id"])))
        return None, info, headline, [], info["kickoff"]
    if kind == "swap":
        err, info = _pick_actions.validate_swap(
            con, member, season, week, action["out_id"],
            action["in_id"], now)
        if err:
            return err, None, None, [], None
        out_row, in_row = info["out_row"], info["in_row"]
        lock = _fmt_lock(info["in_kickoff"]) if info["in_kickoff"] \
            else "bye"
        headline = (f"Swap {out_row['name']} ({out_row['team']}) out, "
                    f"{in_row['name']} ({in_row['team']}, "
                    f"{in_row['position']}) in — locks {lock}.\n"
                    + _lineup_text(ctx, _resulting_picks(
                        ctx, action, in_row, action["out_id"],
                        in_lock=lock)))
        locks = [k for k in (info["out_kickoff"], info["in_kickoff"])
                 if k]
        return None, info, headline, \
            _player_warnings(con, ctx, in_row), \
            min(locks) if locks else None
    if kind == "sub":
        states = _gamestate.fetch_states(week, con)
        err, info = _pick_actions.validate_sub(
            con, member, season, week, action["out_id"],
            action["in_id"], states, now)
        if err:
            return err, None, None, [], None
        out_row, in_row = info["out_row"], info["in_row"]
        headline = (
            f"Live sub: {out_row['name']} out (keeps his banked "
            f"{_fmt_pts(info['out_pts'])} pts), {in_row['name']} "
            f"({in_row['team']}) in from now. Subs can't be undone. "
            f"You have {info['subs_left']} sub"
            f"{'s' if info['subs_left'] != 1 else ''} left this week.")
        return None, info, headline, \
            _player_warnings(con, ctx, in_row), None
    return "unknown action", None, None, [], None


def _apply_action(con, member, action, now=None):
    """Apply a confirmed action through the shared web validation.
    Returns (err, summary)."""
    season, week = action["season"], action["week"]
    kind = action["kind"]
    if kind == "add":
        err, info = _pick_actions.add_pick(
            con, member, season, week, action["in_id"],
            source="telegram", now=now)
        if err:
            return err, None
        return None, f"Done. {info['prow']['name']} is in."
    if kind == "drop":
        err, info = _pick_actions.drop_pick(
            con, member, season, week, action["out_id"],
            source="telegram", now=now)
        if err:
            return err, None
        return None, f"Done. {info['row']['name']} is dropped."
    if kind == "swap":
        err, info = _pick_actions.swap_picks(
            con, member, season, week, action["out_id"],
            action["in_id"], source="telegram", now=now)
        if err:
            return err, None
        return None, (f"Done. {info['out_row']['name']} out, "
                      f"{info['in_row']['name']} in.")
    if kind == "sub":
        states = _gamestate.fetch_states(week, con)
        err, info = _pick_actions.apply_sub(
            con, member, season, week, action["out_id"],
            action["in_id"], states, source="telegram", now=now)
        if err:
            return err, None
        return None, (f"Done. {info['out_row']['name']} out with "
                      f"{_fmt_pts(info['out_pts'])} banked, "
                      f"{info['in_row']['name']} in.")
    return "unknown action", None


# --------------------------------------------------------- message flow


# ------------------------------------------------------- trash talk
# (2026-12-19.5, Adam) Vix trash-talks members on Telegram at a
# movie-style rating the member chooses: G (classy), PG-13 (locker
# room), R (no filter). The rating is a ceiling: Vix mirrors how
# the member talks (profanity, length, energy) but never past their
# rating. Roasts stay about the game — picks, lineup, record — never
# personal. Slurs, threats and harassment are out at every rating.
TRASH_RATINGS = ("G", "PG13", "R")
_RATING_RULES = {
    "G": ("Rating G — classy. No profanity at all. Dry, polite, "
          "devastatingly smug."),
    "PG13": ("Rating PG-13 — locker room. Mild profanity is fine "
             "(damn, hell, crap, ass). No f-bombs or stronger."),
    "R": ("Rating R — no filter. Full profanity is allowed, "
          "including calling the member a dick or similar when "
          "they talk that way first. Match their energy."),
}
_PROFANITY = ("fuck", "shit", "bitch", "dick", "asshole", "damn",
              "hell", "crap", "piss", "bastard", "dumbass", "suck")


# Viewer-side comment filtering (Adam, Dec 19, 2026): an R comment
# is rewritten to the viewer's rating — G viewers see it clean,
# PG-13 viewers see it mild, R viewers see it as posted. The
# original is never changed in the database.
_STRONG_TO_MILD = {
    "fucking": "freaking", "fucked": "screwed", "fuck": "freak",
    "shit": "crap", "shitty": "crappy", "bitch": "jerk",
    "dick": "jerk", "asshole": "jerk", "bastard": "jerk",
    "piss": "tick", "dumbass": "dummy",
}
_MILD_TO_CLEAN = {
    "damn": "darn", "hell": "heck", "crap": "crud", "crappy": "lousy",
    "ass": "butt", "suck": "stink", "sucks": "stinks",
    "sucked": "stunk", "freaking": "flipping", "freak": "flip",
    "jerk": "rascal", "dummy": "goofball", "screwed": "doomed",
}


def filter_text(text: str, rating: str) -> str:
    """Rewrite profanity down to the viewer's rating."""
    if not text or rating == "R":
        return text
    out = text
    maps = [_STRONG_TO_MILD]
    if rating == "G":
        maps.append(_MILD_TO_CLEAN)
    for mapping in maps:
        for word, clean in sorted(mapping.items(),
                                  key=lambda kv: -len(kv[0])):
            out = re.sub(r"\b" + word + r"\b",
                         lambda m: (clean.capitalize()
                                    if m.group(0)[:1].isupper()
                                    else clean),
                         out, flags=re.IGNORECASE)
    return out


def trash_rating(member) -> str:
    rating = dict(member).get("trash_rating")
    return rating if rating in TRASH_RATINGS else "G"


def _learn_style(con, member, text: str) -> dict:
    """Update the member's talk-style profile from one message."""
    try:
        style = json.loads(dict(member).get("trash_style") or "{}")
    except (ValueError, TypeError):
        style = {}
    low = text.lower()
    words = max(1, len(low.split()))
    profane = sum(low.count(w) for w in _PROFANITY)
    n = style.get("messages", 0)
    style = {
        "messages": n + 1,
        "profanity_rate": round(
            (style.get("profanity_rate", 0) * n + profane / words)
            / (n + 1), 3),
        "avg_words": round(
            (style.get("avg_words", 0) * n + words) / (n + 1), 1),
        "exclaims": round(
            (style.get("exclaims", 0) * n
             + (1 if "!" in text else 0)) / (n + 1), 2),
    }
    con.execute("UPDATE members SET trash_style = ? WHERE id = ?",
                (json.dumps(style), member["id"]))
    return style


def _log_chat(con, member_id: int, role: str, text: str) -> None:
    con.execute(
        "INSERT INTO telegram_chat_log (member_id, role, text, "
        "created_at) VALUES (?, ?, ?, ?)",
        (member_id, role, text[:1000], _db.utcnow_iso()))
    con.execute(
        "DELETE FROM telegram_chat_log WHERE member_id = ? AND id "
        "NOT IN (SELECT id FROM telegram_chat_log WHERE member_id "
        "= ? ORDER BY id DESC LIMIT 40)", (member_id, member_id))


def _chat_history(con, member_id: int, limit: int = 8) -> list:
    rows = con.execute(
        "SELECT role, text FROM telegram_chat_log WHERE member_id "
        "= ? ORDER BY id DESC LIMIT ?", (member_id, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def _vix_chat_reply(con, member, ctx, text: str) -> str:
    """Vix answers trash talk in character, at the member's rating,
    grounded in their real lineup/score. Template fallback."""
    rating = trash_rating(member)
    try:
        from . import moderation as _moderation
    except ImportError:
        import moderation as _moderation
    _moderation.flag_if_needed(con, member, "Telegram chat with Vix",
                               text)
    style = _learn_style(con, member, text)
    _log_chat(con, member["id"], "member", text)
    con.commit()
    fallback = {
        "G": "Noted. The standings will do the talking.",
        "PG13": "Talk is cheap. Your lineup isn't scaring anybody.",
        "R": "Big talk. Your lineup still sucks.",
    }[rating]
    if not _recap.model_configured():
        _log_chat(con, member["id"], "vix", fallback)
        con.commit()
        return fallback
    facts = {
        "member_first_name": (member["name"] or "").split()[0],
        "week": ctx["week"], "week_points": ctx["week_points"],
        "vix_base_points": ctx["vix_base_points"],
        "base_points": ctx["base_points"],
        "picks": [{"name": p["name"], "team": p["team"],
                   "points": p["points"]} for p in ctx["picks"]],
        "leg1_challenge": ctx["leg1_challenge"],
        "leg1_banked": ctx["leg1_banked"],
    }
    history = "\n".join(
        f"{'Member' if h['role'] == 'member' else 'Vix'}: {h['text']}"
        for h in _chat_history(con, member["id"]))
    system = (
        "You are Vix, the computer opponent in Prime5, a weekly "
        "NFL defensive-player picks game. You trash-talk members "
        "on Telegram. Dry, confident, smug. Short — one to three "
        "sentences, like a text. No exclamation marks unless the "
        "member uses them.\n"
        + _RATING_RULES[rating] + "\n"
        "Mirror how the member talks: their profanity level, "
        "message length and energy — but NEVER past the rating "
        "above. If they swear hard and the rating allows it, swear "
        "back. If they are classy, stay classy.\n"
        "Roast the game only: their picks, lineup, score, record "
        "against you. Never personal attacks, never family, never "
        "slurs, threats, or harassment at any rating. Never reveal "
        "other members' picks or invent stats — use only the facts "
        "given. If they ask to change picks, tell them to say it "
        "plainly, like 'swap Rousseau for Parsons'.")
    user = ("Facts:\n" + json.dumps(facts, indent=1)
            + "\n\nMember talk style (learned): "
            + json.dumps(style)
            + "\n\nRecent conversation:\n" + history
            + "\n\nReply as Vix to the member's last message.")
    try:
        reply = _recap.llm_chat(system, user, max_tokens=220)
    except Exception as exc:
        log.warning("vix chat failed: %s", type(exc).__name__)
        reply = None
    reply = (reply or "").strip().strip('"') or fallback
    _log_chat(con, member["id"], "vix", reply)
    con.commit()
    return reply


def _handle_rating_command(con, member, text: str):
    """'set rating R' / 'rating pg-13' -> confirmation, else None."""
    m = re.search(r"\brating\b[^a-z0-9]*(g|pg[- ]?13|r)\b",
                   text.lower())
    if not m:
        return None
    rating = {"g": "G", "r": "R"}.get(m.group(1).replace("-", "")
                                       .replace(" ", ""), "PG13")
    con.execute("UPDATE members SET trash_rating = ? WHERE id = ?",
                (rating, member["id"]))
    con.commit()
    label = {"G": "G — classy", "PG13": "PG-13 — locker room",
             "R": "R — no filter"}[rating]
    return f"Rating set to {label}. Talk to me however you want."




def notify_news_reply(con, post, author, body: str) -> int:
    """Thread reply -> Telegram for everyone already in the thread
    (Adam, Dec 19, 2026: two-way). Each recipient sees the reply
    filtered to their own trash rating, and swipe-replying to the
    notification posts back into the same thread. Returns sent."""
    if not configured():
        return 0
    ensure_tables(con)
    smart_id = _bonus._smart_id(con)
    rows = con.execute(
        "SELECT DISTINCT m.* FROM news_comments c "
        "JOIN members m ON m.id = c.member_id "
        "WHERE c.post_id = ? AND m.id != ? "
        "AND m.telegram_chat_id IS NOT NULL "
        "AND m.telegram_opt_in = 1",
        (post["id"], author["id"])).fetchall()
    sent = 0
    for m in rows:
        if smart_id and m["id"] == smart_id:
            continue
        text = (f"League News — {post['headline']}\n"
                f"{author['name']}: "
                f"{filter_text(body, trash_rating(m))}\n"
                "Swipe-reply to answer in the thread.")
        try:
            msg_id = send_message_id(m["telegram_chat_id"], text)
        except TelegramBlocked:
            mark_disconnected(con, m["id"])
            continue
        if msg_id is None:
            continue
        if dict(post).get("window_key"):
            con.execute(
                "INSERT OR REPLACE INTO telegram_news_messages "
                "(member_id, message_id, season, week, window_key) "
                "VALUES (?,?,?,?,?)",
                (m["id"], msg_id, post["season"], post["week"],
                 post["window_key"]))
        sent += 1
    con.commit()
    return sent


def _handle_news_reply(con, member, chat_id, text, reply_to) -> bool:
    """Swipe-reply to a recap message -> comment on that League
    News post + Vix answers in the thread (Adam, Dec 19, 2026).
    Returns True when the reply was consumed as a news reply."""
    if not reply_to:
        return False
    row = con.execute(
        "SELECT * FROM telegram_news_messages WHERE member_id = ? "
        "AND message_id = ?", (member["id"], reply_to)).fetchone()
    if not row:
        return False
    post = con.execute(
        "SELECT * FROM news_posts WHERE season = ? "
        "AND week = ? AND window_key = ?",
        (row["season"], row["week"], row["window_key"])).fetchone()
    if not post:
        post = con.execute(
            "SELECT * FROM news_posts WHERE season = ? "
            "AND week = ? ORDER BY id DESC LIMIT 1",
            (row["season"], row["week"])).fetchone()
    if not post:
        _bot_reply(con, chat_id,
                   "That news post isn't up yet — try again in a "
                   "few minutes, or reply on the site.")
        return True
    now = _db.utcnow_iso()
    con.execute(
        "INSERT INTO news_comments (post_id, member_id, body, "
        "created_at, source) VALUES (?, ?, ?, ?, 'telegram')",
        (post["id"], member["id"], text[:2000], now))
    con.commit()
    try:
        from . import moderation as _moderation
    except ImportError:
        import moderation as _moderation
    _moderation.flag_if_needed(con, member,
                               "League News reply via Telegram", text)
    # Vix answers in the thread, at the member's rating. Her
    # comment is stored raw and filtered per viewer like any other.
    ctx = _bot_context(con, member)
    vix_line = _vix_chat_reply(con, member, ctx, text)
    smart_id = _bonus._smart_id(con)
    if smart_id:
        con.execute(
            "INSERT INTO news_comments (post_id, member_id, body, "
            "created_at, source) VALUES (?, ?, ?, ?, 'vix')",
            (post["id"], smart_id, vix_line, _db.utcnow_iso()))
        con.commit()
    notify_news_reply(con, post, member, text)
    _bot_reply(con, chat_id,
               f"Posted to League News under \"{post['headline']}\". "
               "Vix answered in the thread.")
    return True


def _handle_bot_message(con, chat_id, text, now=None,
                        reply_to=None) -> None:
    ensure_tables(con)
    member = _linked_member(con, chat_id)
    if not member:
        _bot_reply(con, chat_id, BOT_UNLINKED)
        return
    if _handle_news_reply(con, member, chat_id, text, reply_to):
        return
    ctx = _bot_context(con, member, now)
    rating_reply = _handle_rating_command(con, member, text)
    if rating_reply:
        _bot_reply(con, chat_id, rating_reply)
        return
    if not _recap.model_configured():
        intent = _parse_question_deterministic(text)
        if intent:
            _bot_reply(con, chat_id,
                       _answer_question(con, member, ctx, intent))
        else:
            _bot_reply(con, chat_id, BOT_NO_AI)
        return
    # "typing…" while the model interprets — with webhook delivery
    # the reply lands in seconds, and this covers the gap.
    _send_typing(chat_id)
    intent = _parse_intent_llm(text, ctx)
    if intent is None:
        # LLM down or unparseable: still answer plain questions.
        fallback = _parse_question_deterministic(text)
        if fallback:
            _bot_reply(con, chat_id,
                       _answer_question(con, member, ctx, fallback))
        else:
            _bot_reply(con, chat_id,
                       "I couldn't read that one. Try \"add Boye "
                       "Mafe\", \"swap Rousseau for Parsons\", or "
                       "\"who do I have\" — or make the change on "
                       "the site.")
        return
    kind = intent["intent"]
    if kind in ("chat", "unknown"):
        _bot_reply(con, chat_id,
                   _vix_chat_reply(con, member, ctx, text))
        return
    if kind == "question":
        _bot_reply(con, chat_id,
                   _answer_question(con, member, ctx, intent))
        return
    # State-changing intents: resolve names in code, never guess.
    action = {"kind": {"add_player": "add", "drop_player": "drop",
                       "swap_players": "swap",
                       "sub_player": "sub"}[kind]}
    verb = {"add": "add", "drop": "drop", "swap": "swap",
            "sub": "sub"}[action["kind"]]
    for field, key in (("player_in", "in_id"), ("player_out", "out_id")):
        stated = intent.get(field)
        needed = (action["kind"] in ("swap", "sub")
                  or (action["kind"] == "add" and field == "player_in")
                  or (action["kind"] == "drop"
                      and field == "player_out"))
        if not needed:
            continue
        if not stated:
            _bot_reply(con, chat_id,
                       "I need a player name for that. " + BOT_HELP)
            return
        row, candidates = _resolve_name(con, stated)
        if candidates:
            _ask_which(chat_id, con, stated, candidates, verb)
            return
        if not row:
            _bot_reply(con, chat_id,
                       f"I can't find a defensive player named "
                       f"{stated}. Check the spelling, or browse the "
                       "projections page on the site.")
            return
        action[key] = row["player_id"]
    err, info, headline, warnings, lock_iso = _validate_proposal(
        con, member, ctx, action, now)
    if err:
        _bot_reply(con, chat_id, f"Can't do that: {err}.")
        return
    _propose(con, member, chat_id, ctx, action, headline, warnings,
             lock_iso, now)


def _handle_callback(con, cb, now=None) -> None:
    """Confirm/Cancel tap. Consumes the pending row exactly once,
    re-validates at tap time, and reports the result."""
    ensure_tables(con)
    cb_id = cb.get("id")
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    message_id = msg.get("message_id")

    def answer(text=""):
        if cb_id:
            _api("answerCallbackQuery",
                 {"callback_query_id": cb_id, "text": text})

    m = re.fullmatch(r"bot:(confirm|cancel):(\d+)", data)
    if not m or not chat_id:
        answer()
        return
    decision, pending_id = m.group(1), int(m.group(2))
    member = _linked_member(con, chat_id)
    row = con.execute(
        "SELECT * FROM telegram_pending_actions WHERE id = ?",
        (pending_id,)).fetchone()
    if not member or not row or row["member_id"] != member["id"] \
            or str(row["chat_id"]) != str(chat_id):
        answer("That request isn't yours to confirm.")
        return
    # Consume once: a double-tap (or a tap after cancel) finds the
    # row already claimed and applies nothing.
    cur = con.execute(
        "UPDATE telegram_pending_actions SET status = 'consumed' "
        "WHERE id = ? AND status = 'pending'", (pending_id,))
    con.commit()
    if cur.rowcount == 0:
        answer("Already handled.")
        return
    if message_id:
        _api("editMessageReplyMarkup",
             {"chat_id": chat_id, "message_id": message_id,
              "reply_markup": {"inline_keyboard": []}})
    if decision == "cancel":
        answer("Cancelled.")
        _bot_reply(con, chat_id, "Cancelled. No change made.")
        return
    now = now or datetime.now(timezone.utc)
    expires = datetime.fromisoformat(row["expires_at"])
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if now > expires:
        answer("Expired.")
        _bot_reply(con, chat_id,
                   "That confirmation expired, so nothing was "
                   "applied. Send the request again if you still "
                   "want it.")
        return
    try:
        action = json.loads(row["action"])
    except (ValueError, TypeError):
        answer()
        _bot_reply(con, chat_id,
                   "Something went wrong reading that request. "
                   "Nothing was applied.")
        return
    err, summary = _apply_action(con, member, action, now)
    if err:
        answer("Not applied.")
        _bot_reply(con, chat_id,
                   f"Not applied: {err}. Nothing changed.")
        return
    answer("Done.")
    ctx = _bot_context(con, member, now)
    _bot_reply(con, chat_id, summary + "\n" + _lineup_text(ctx))
