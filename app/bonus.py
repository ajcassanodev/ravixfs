"""Bonus picks: weekly 2-leg challenge + gamble (Week 10).

Rules (see files/bonus-picks-rules-spec.md, gamble folded in 2026-11-06):

- Leg 1 — weekly randomized challenge: one challenge drawn each week from
  a starter pool, the same for every member, announced when the pick window
  opens Tuesday. A member banks it when ONE of their 5 base picks hits the
  number. Judged stint-aware: a subbed-out pick keeps only what it banked,
  a replacement counts only from the moment it entered.
- Leg 2 — beat the machine: the member's base-5 stint-aware weekly total
  strictly beats CPU Smart's. Tie = no earn.
- Gamble: after banking Leg 1, CASH OUT keeps 1 bonus pick guaranteed;
  RIDE pays 2 if they beat Smart, 0 if they don't. Cashing out means out
  (no Leg 2 payout either way). No Leg 1 banked -> beating Smart still
  pays its normal 1. Default is cash out; choices lock at the final
  window's kickoff (MNF kickoff in a normal week).
- Grants are usable the FOLLOWING week only (use-it-or-lose-it): the
  pick-page cap rises 5 -> 6 (1 earned) or 5 -> 7 (2 earned). Bonus picks
  score points for their week but NEVER count toward either leg
  (no snowball, no chaining).
- Judging runs at the Tuesday rollover into the next pick week, in the
  poller, and is idempotent (settings marker per week). The Week 10
  challenge is drawn the same way when the window opens.

No separate bonus ledger: grants/gambles/challenges live in the tables
below, and bonus_earned / bonus_used events land in the existing
append-only audit_events log (app/audit.py).

Live leg % chances (v1) are honest estimates, labelled as such on the
cards -- "just show the number", no formula working shown:
- Leg 1 %: per remaining pick, that player's game-log hit-rate for the
  challenge stat blended with the position-group average, combined as
  1 - prod(1 - p_i). Live (in-progress) picks count at half their rate.
- Leg 2 %: projected remaining points (Adj-style per-game projection
  scaled by game state) for the member vs CPU Smart, through a normal
  CDF with a rough per-lineup spread. Both are documented approximations,
  not predictions.
"""

import math
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:  # package import (app runtime) vs top-level (unit tests)
    from . import audit as _audit
    from . import scoring as _scoring
except ImportError:  # pragma: no cover - test path
    import audit as _audit
    import scoring as _scoring

FIRST_WEEK = 10
BASE_PICKS = 5
MAX_BONUS = 2
ET = ZoneInfo("America/New_York")

# (stat_key, threshold, label) — the Week 11 pool (2026-11-16). Every
# challenge clears ~60% for a 5-pick lineup from the top of the board
# (2026 nflverse Weeks 1-10): the old pool's rare draws (3+ sacks ~3%,
# 15+ tackles ~0%) are gone. turnover_play is a composite of three
# stored columns, not a DB column; solo_tackles / pass_defended are
# bonus-only weekly_stats columns (score 0 pts, finals-only -- Tank01
# live cannot supply them).
CHALLENGES = [
    ("tackles", 5, "5+ tackles by one player"),
    ("turnover_play", 1, "1+ turnover play by one player"),
    ("sacks", 1, "1+ sack by one player"),
    ("solo_tackles", 4, "4+ solo tackles by one player"),
    ("pass_defended", 1, "1+ pass defended by one player"),
    ("tackles", 4, "4+ tackles by one player"),
]

# turnover_play columns: an interception, a forced fumble, or a fumble
# recovery by the same player all count toward the one threshold.
TURNOVER_COLS = ("interceptions", "forced_fumbles", "fumble_recoveries")

CPU_NAMES = ("CPU Smart", "CPU Random")
SMART_NAME = "CPU Smart"

TABLE_SQL = """
CREATE TABLE IF NOT EXISTS bonus_challenges (
  season     INTEGER NOT NULL,
  week       INTEGER NOT NULL,
  kind       TEXT NOT NULL,
  threshold  REAL NOT NULL,
  label      TEXT NOT NULL,
  drawn_at   TEXT NOT NULL,
  PRIMARY KEY (season, week)
);
CREATE TABLE IF NOT EXISTS bonus_grants (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  member_id   INTEGER NOT NULL REFERENCES members(id),
  season      INTEGER NOT NULL,
  earned_week INTEGER NOT NULL,
  usable_week INTEGER NOT NULL,
  leg         TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'available',
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bonus_gambles (
  season     INTEGER NOT NULL,
  week       INTEGER NOT NULL,
  member_id  INTEGER NOT NULL,
  choice     TEXT NOT NULL,
  locked     INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (season, week, member_id)
);
-- Leg 1 bank events (Week 12 headlines, 2026-11-21): one row per member
-- per week, written idempotently the first time a bank is observed (live
-- during the window, or when finals land for solo-tackle / pass-defended
-- challenges). The row is the dedup key for the ticker item and the
-- Prime5 Wire announcement post (post_id); a member banks Leg 1 at most
-- once per week. id order is observation order (first banker = lowest id).
CREATE TABLE IF NOT EXISTS bonus_leg1_events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  season      INTEGER NOT NULL,
  week        INTEGER NOT NULL,
  member_id   INTEGER NOT NULL REFERENCES members(id),
  player_id   TEXT NOT NULL,
  player_name TEXT NOT NULL,
  value       REAL NOT NULL,
  window_key  TEXT NOT NULL,
  stat_key    TEXT NOT NULL DEFAULT '',
  post_id     INTEGER,
  observed_at TEXT NOT NULL,
  UNIQUE (season, week, member_id)
);
"""


def ensure_tables(con) -> None:
    con.executescript(TABLE_SQL)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- challenges

def draw_challenge(con, season: int, week: int):
    """Draw (or return) this week's challenge.

    Deterministic: seeded by week, so the draw is stable no matter how
    many times the poller or the dashboard calls it, and identical on
    every process. Idempotent via INSERT OR IGNORE. Weeks before the
    bonus era (Week 10) have no challenge.
    """
    if week < FIRST_WEEK:
        return None
    ensure_tables(con)
    rng = random.Random(f"bonus-challenge-{season}-{week}")
    kind, threshold, label = rng.choice(CHALLENGES)
    con.execute(
        "INSERT OR IGNORE INTO bonus_challenges "
        "(season, week, kind, threshold, label, drawn_at) "
        "VALUES (?,?,?,?,?,?)",
        (season, week, kind, threshold, label, _now_iso()))
    con.commit()  # the dashboard draws on read; persist it here
    row = con.execute(
        "SELECT * FROM bonus_challenges WHERE season = ? AND week = ?",
        (season, week)).fetchone()
    return dict(row) if row else None


def challenge_for(con, season: int, week: int):
    if week < FIRST_WEEK:
        return None
    ensure_tables(con)
    row = con.execute(
        "SELECT * FROM bonus_challenges WHERE season = ? AND week = ?",
        (season, week)).fetchone()
    return dict(row) if row else None


# ------------------------------------------------------- stints: base vs bonus

def _bonus_pick_ids(con, member_id: int, season: int, week: int) -> set:
    """Player ids the member picked as bonus picks this week."""
    try:
        rows = con.execute(
            "SELECT player_id FROM weekly_picks WHERE member_id = ? "
            "AND season = ? AND week = ? AND COALESCE(is_bonus, 0) = 1",
            (member_id, season, week)).fetchall()
    except sqlite3.OperationalError:
        return set()  # weekly_picks.is_bonus predates this deploy
    return {r["player_id"] for r in rows}


def stint_bonus_map(con, member_id: int, season: int, week: int) -> dict:
    """{stint player_id: is_bonus} with root attribution.

    A sub-in stint inherits the bonus-ness of the pick it replaced, so a
    bonus slot stays a bonus slot through subs, and a base slot stays base.
    """
    bonus_ids = _bonus_pick_ids(con, member_id, season, week)
    out = {}
    roots = {}  # stint player_id -> root pick player_id
    for st in _scoring.member_week_stints(con, member_id, season, week):
        pid = st["player_id"]
        if st["source"] == "pick":
            root = pid
        else:
            opened = st.get("opened_by")
            out_id = opened["out_player_id"] if opened is not None else None
            root = roots.get(out_id, out_id) if out_id else pid
        roots[pid] = root
        out[pid] = root in bonus_ids
    return out


def base_stints(con, member_id: int, season: int, week: int) -> list:
    """This week's stints rooted at base (non-bonus) picks, stint-aware."""
    bonus_map = stint_bonus_map(con, member_id, season, week)
    return [s for s in _scoring.member_week_stints(con, member_id, season, week)
            if not bonus_map.get(s["player_id"], False)]


def bonus_stints(con, member_id: int, season: int, week: int) -> list:
    bonus_map = stint_bonus_map(con, member_id, season, week)
    return [s for s in _scoring.member_week_stints(con, member_id, season, week)
            if bonus_map.get(s["player_id"], False)]


def member_base_points(con, member_id: int, season: int, week: int) -> float:
    return round(sum(s["points"] for s in base_stints(con, member_id, season, week)), 2)


def member_bonus_points(con, member_id: int, season: int, week: int) -> float:
    return round(sum(s["points"] for s in bonus_stints(con, member_id, season, week)), 2)


# ------------------------------------------------------------------- Leg 1

def _stint_challenge_value(stats: dict, kind: str) -> float:
    """One stint's counted value for a challenge kind.

    turnover_play is a composite: an interception, a forced fumble, or a
    fumble recovery by the same player all count toward the one threshold.
    Every other kind reads its own column straight out of the stint stats.
    """
    stats = stats or {}
    if kind == "turnover_play":
        return sum((stats.get(c) or 0) for c in TURNOVER_COLS)
    return (stats.get(kind) or 0)


def leg1_hit(con, member_id: int, season: int, week: int, challenge=None):
    """The hit stint for Leg 1, right now, or None.

    Single-pick: one base stint's counted stats must clear the threshold.
    A subbed-out pick keeps only its banked stint; a replacement counts
    only from entry -- both fall out of member_week_stints naturally.
    Returns {"player_id", "name", "value", "stats"} for the first stint
    (lineup order) that clears it. Live-detectable for tackles, sacks
    and turnover plays; solo_tackles / pass_defended only register once
    finals land (Tank01 live cannot supply those columns).
    """
    challenge = challenge or challenge_for(con, season, week)
    if not challenge:
        return None
    kind, threshold = challenge["kind"], challenge["threshold"]
    for st in base_stints(con, member_id, season, week):
        val = _stint_challenge_value(st["stats"], kind)
        if val >= threshold:
            return {"player_id": st["player_id"], "name": st["name"],
                    "value": val, "stats": dict(st["stats"])}
    return None


def leg1_banked(con, member_id: int, season: int, week: int, challenge=None):
    """(banked, hit_player_name, hit_value) for Leg 1, right now."""
    hit = leg1_hit(con, member_id, season, week, challenge)
    if hit is None:
        return False, None, 0.0
    return True, hit["name"], hit["value"]


def leg1_events(con, season: int, week: int) -> list:
    """Recorded Leg 1 bank events for the week, in observation order
    (first banker first). [] when the table predates this deploy."""
    try:
        rows = con.execute(
            "SELECT e.*, m.name AS member_name FROM bonus_leg1_events e "
            "JOIN members m ON m.id = e.member_id "
            "WHERE e.season = ? AND e.week = ? ORDER BY e.id",
            (season, week)).fetchall()
    except Exception:
        return []  # table predates this deploy
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ gamble

def _last_kickoff(con, season: int, week: int):
    row = con.execute(
        "SELECT MAX(kickoff_utc) AS last FROM games WHERE season = ? AND week = ?",
        (season, week)).fetchone()
    if not row or not row["last"]:
        return None
    try:
        ko = datetime.fromisoformat(row["last"])
    except ValueError:
        return None
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    return ko


def gamble_lock_info(con, season: int, week: int):
    """(lock datetime UTC or None, human label) for this week's gamble."""
    ko = _last_kickoff(con, season, week)
    if ko is None:
        return None, "final kickoff"
    label = ko.astimezone(ET).strftime("%a %I:%M %p").replace(" 0", " ")
    return ko, f"{label} ET"


def gamble_locked(con, season: int, week: int, now=None) -> bool:
    ko, _ = gamble_lock_info(con, season, week)
    if ko is None:
        return False
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now >= ko


def gamble_for(con, member_id: int, season: int, week: int):
    ensure_tables(con)
    row = con.execute(
        "SELECT * FROM bonus_gambles WHERE season = ? AND week = ? AND member_id = ?",
        (season, week, member_id)).fetchone()
    return dict(row) if row else None


def set_gamble(con, member_id: int, season: int, week: int, choice: str,
               now=None):
    """Record a cash/ride choice. Returns (ok, reason)."""
    if choice not in ("cash", "ride"):
        return False, "choice must be cash or ride"
    if week < FIRST_WEEK:
        return False, "bonus picks start Week 10"
    if gamble_locked(con, season, week, now=now):
        return False, "gamble locked at the final kickoff"
    ensure_tables(con)
    con.execute(
        "INSERT INTO bonus_gambles (season, week, member_id, choice, locked, updated_at) "
        "VALUES (?,?,?,?,0,?) "
        "ON CONFLICT(season, week, member_id) DO UPDATE SET choice = excluded.choice, "
        "updated_at = excluded.updated_at",
        (season, week, member_id, choice, _now_iso()))
    con.commit()
    return True, choice


# ------------------------------------------------------------------ grants

def available_grants(con, member_id: int, season: int, week: int) -> list:
    """Grants usable this week, still unspent, oldest first."""
    ensure_tables(con)
    rows = con.execute(
        "SELECT * FROM bonus_grants WHERE member_id = ? AND season = ? "
        "AND usable_week = ? AND status = 'available' ORDER BY id",
        (member_id, season, week)).fetchall()
    return [dict(r) for r in rows]


def grants_for_week(con, member_id: int, season: int, week: int) -> int:
    """Grants earned for this week, spent or not.

    A spent grant still occupies the slot it bought, so the cap counts
    earned grants — not grants still unspent. Counting only 'available'
    shrank the cap every time a bonus pick was made (Week 13: 2 earned,
    1 spent, cap fell 7 -> 6 and stranded the second grant).
    Expired grants never count: they were usable in an earlier week.
    """
    ensure_tables(con)
    row = con.execute(
        "SELECT COUNT(*) AS n FROM bonus_grants WHERE member_id = ? "
        "AND season = ? AND usable_week = ? "
        "AND status IN ('available', 'used')",
        (member_id, season, week)).fetchone()
    return row["n"] if row else 0


def cap_for(con, member_id: int, season: int, week: int) -> int:
    """Pick-page cap: 5 base + 1 per bonus grant earned for this week (max 7)."""
    return BASE_PICKS + min(MAX_BONUS, grants_for_week(con, member_id, season, week))


def season_bonus_earned(con, member_id: int, season: int) -> int:
    ensure_tables(con)
    row = con.execute(
        "SELECT COUNT(*) AS n FROM bonus_grants WHERE member_id = ? AND season = ?",
        (member_id, season)).fetchone()
    return row["n"] if row else 0


def consume_grant(con, member_id: int, season: int, week: int):
    """Spend the oldest available grant for this week; audit it.

    Returns the grant dict, or None when there is nothing to spend.
    Caller owns the surrounding transaction for the pick itself; the
    grant flip + audit row commit with it.
    """
    grants = available_grants(con, member_id, season, week)
    if not grants:
        return None
    g = grants[0]
    con.execute("UPDATE bonus_grants SET status = 'used' WHERE id = ?",
                (g["id"],))
    _audit.log(con, season, week, "bonus_used", "bonus_pick",
               member_id=member_id, points_delta=0,
               source_feed="member", actor=str(member_id),
               detail={"grant_id": g["id"], "leg": g["leg"],
                       "earned_week": g["earned_week"]})
    return g


def free_grant(con, member_id: int, season: int, week: int):
    """Return the most recently spent grant for this week to available
    (member unpicked a bonus pick before kickoff); audit it."""
    ensure_tables(con)
    row = con.execute(
        "SELECT * FROM bonus_grants WHERE member_id = ? AND season = ? "
        "AND usable_week = ? AND status = 'used' ORDER BY id DESC LIMIT 1",
        (member_id, season, week)).fetchone()
    if not row:
        return None
    g = dict(row)
    con.execute("UPDATE bonus_grants SET status = 'available' WHERE id = ?",
                (g["id"],))
    _audit.log(con, season, week, "bonus_used", "bonus_unpick",
               member_id=member_id, points_delta=0,
               source_feed="member", actor=str(member_id),
               detail={"grant_id": g["id"], "leg": g["leg"], "freed": True,
                       "earned_week": g["earned_week"]})
    return g


# ----------------------------------------------------------------- judging

def _smart_id(con):
    row = con.execute(
        "SELECT id FROM members WHERE name = ?", (SMART_NAME,)).fetchone()
    return row["id"] if row else None


def _judged_marker(con, season: int, week: int) -> bool:
    row = con.execute(
        "SELECT value FROM settings WHERE key = ?",
        (f"bonus_judged_{season}_{week}",)).fetchone()
    return bool(row and row["value"] == "1")


def _mark_judged(con, season: int, week: int) -> None:
    con.execute(
        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')",
        (f"bonus_judged_{season}_{week}",))


def _grant(con, member_id: int, season: int, week: int, leg: str) -> None:
    con.execute(
        "INSERT INTO bonus_grants (member_id, season, earned_week, usable_week, "
        "leg, status, created_at) VALUES (?,?,?,?,?,'available',?)",
        (member_id, season, week, week + 1, leg, _now_iso()))


def judge_week(con, season: int, week: int):
    """Judge a closed week's legs and issue grants. Idempotent.

    Runs at the Tuesday rollover. Also expires grants that were usable
    in the week just closed and never spent (use-it-or-lose-it).
    Commits its own writes (standalone poller section, like
    audit.record_locks). Returns a summary dict.
    """
    ensure_tables(con)
    if week < FIRST_WEEK:
        return {"judged": False, "reason": "bonus picks start Week 10"}
    if _judged_marker(con, season, week):
        return {"judged": False, "reason": "already judged"}
    # Expire last week's grants that were never spent in this week.
    con.execute(
        "UPDATE bonus_grants SET status = 'expired' WHERE season = ? "
        "AND usable_week = ? AND status = 'available'",
        (season, week))
    challenge = challenge_for(con, season, week)
    smart = _smart_id(con)
    smart_base = (member_base_points(con, smart, season, week)
                  if smart is not None else None)
    members = con.execute(
        "SELECT id, name FROM members WHERE COALESCE(is_active, 1) = 1 "
        "AND name NOT IN (?, ?) ORDER BY name", CPU_NAMES).fetchall()
    granted, rode_lost = 0, 0
    for m in members:
        mid = m["id"]
        leg1, _, _ = leg1_banked(con, mid, season, week, challenge)
        leg2 = smart_base is not None and member_base_points(con, mid, season, week) > smart_base
        gamble = gamble_for(con, mid, season, week)
        choice = (gamble or {}).get("choice") or "cash"  # default cash out
        earn, legs = 0, []
        # Leg 2 is gated on Leg 1 (decided 2026-11-21, effective Week 11
        # judging): beating CPU Smart pays nothing unless Leg 1 was banked
        # in the same week. The gamble only ever runs off a banked Leg 1.
        if leg1 and choice == "ride":
            if leg2:
                earn, legs = 2, ["leg1", "leg2"]
            else:
                earn, legs = 0, []  # rode and lost: the banked 1 is gone
                rode_lost += 1
        elif leg1:
            earn, legs = 1, ["leg1"]
        if earn:
            for leg in legs:
                _grant(con, mid, season, week, leg)
            granted += earn
        if leg1 or leg2:
            _audit.log(con, season, week, "bonus_earned", "week_close",
                       member_id=mid, points_delta=float(earn),
                       source_feed="system", actor="poller",
                       detail={"leg1": leg1, "leg2": leg2,
                               "gamble": choice, "grants": earn,
                               "usable_week": week + 1})
    _mark_judged(con, season, week)
    con.commit()
    return {"judged": True, "week": week, "grants": granted,
            "rode_lost": rode_lost, "members": len(members)}


def _current_pick_week(con, season: int) -> int:
    """Earliest week whose last kickoff is still in the future (+4h grace).
    Same rule as db.current_pick_week, inlined so this module stays
    importable without db (tests + poller)."""
    rows = con.execute(
        "SELECT week, MAX(kickoff_utc) AS last FROM games "
        "WHERE season = ? GROUP BY week ORDER BY week", (season,)).fetchall()
    now = datetime.now(timezone.utc)
    for r in rows:
        try:
            last = datetime.fromisoformat(r["last"])
        except (TypeError, ValueError):
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if last + timedelta(hours=4) > now:
            return r["week"]
    return rows[-1]["week"] if rows else 1


def maybe_rollover(con, season: int):
    """Poller entry: draw this week's challenge; judge any closed week.

    Safe no-op on every 15-min run except the rollover itself. Returns a
    short status string for the poller log.
    """
    ensure_tables(con)
    cur = _current_pick_week(con, season)
    parts = []
    if cur >= FIRST_WEEK:
        ch = draw_challenge(con, season, cur)
        if ch:
            parts.append(f"challenge W{cur}: {ch['label']}")
        con.commit()
    judged = []
    for w in range(FIRST_WEEK, cur):
        res = judge_week(con, season, w)
        if res.get("judged"):
            judged.append(f"W{w} ({res['grants']} grants)")
    if judged:
        parts.append("judged " + ", ".join(judged))
    return "; ".join(parts) if parts else "no-op"


# ------------------------------------------------------- live % chances (v1)

def _player_kickoff(con, player_id: str, season: int, week: int):
    row = con.execute(
        "SELECT g.kickoff_utc FROM players p JOIN games g "
        "ON g.season = ? AND g.week = ? "
        "AND (g.home_team = p.team OR g.away_team = p.team) "
        "WHERE p.player_id = ?", (season, week, player_id)).fetchone()
    return row["kickoff_utc"] if row and row["kickoff_utc"] else None


def _game_share(con, player_id: str, season: int, week: int, now=None) -> float:
    """Remaining share of a pick's game: 1.0 not started, 0.5 live, 0 final.

    Final = kickoff + 3.5h has passed (same window-close heuristic as the
    ticker). A v1 estimate -- games vary, this is a rough split.
    """
    ko_raw = _player_kickoff(con, player_id, season, week)
    if not ko_raw:
        return 0.0  # bye: nothing left to score
    try:
        ko = datetime.fromisoformat(ko_raw)
    except ValueError:
        return 0.0
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if now < ko:
        return 1.0
    if now < ko + timedelta(hours=3, minutes=30):
        return 0.5
    return 0.0


def _hit_rate(con, player_id: str, position_group: str, stat_key: str,
              threshold: float, season: int, week: int) -> float:
    """Per-pick hit probability for the challenge stat (v1 estimate).

    The player's own game-log hit-rate for the stat, blended with the
    position-group average (small samples lean on the group). No game
    logs at all -> a small base rate so a rare event never reads as
    literally impossible before kickoff. turnover_play is a composite
    (INT + FF + FR per game); solo_tackles / pass_defended are real
    weekly_stats columns, so they take the same generic path as the
    scoring stats.
    """
    if stat_key == "turnover_play":
        cols = "interceptions, forced_fumbles, fumble_recoveries"
        prow = con.execute(
            f"SELECT {cols} FROM weekly_stats WHERE player_id = ? "
            "AND season = ? AND week < ?", (player_id, season, week)).fetchall()
        gprow = con.execute(
            "SELECT ws.interceptions, ws.forced_fumbles, ws.fumble_recoveries "
            "FROM weekly_stats ws JOIN players p "
            "ON p.player_id = ws.player_id WHERE p.position_group = ? "
            "AND ws.season = ? AND ws.week < ?",
            (position_group, season, week)).fetchall()
        p_vals = [sum((v or 0) for v in r) for r in prow]
        g_vals = [sum((v or 0) for v in r) for r in gprow]
    elif stat_key in _scoring.STAT_KEYS or stat_key in _scoring.BONUS_STAT_KEYS:
        prow = con.execute(
            f"SELECT {stat_key} FROM weekly_stats WHERE player_id = ? "
            "AND season = ? AND week < ?", (player_id, season, week)).fetchall()
        gprow = con.execute(
            f"SELECT ws.{stat_key} FROM weekly_stats ws JOIN players p "
            "ON p.player_id = ws.player_id WHERE p.position_group = ? "
            "AND ws.season = ? AND ws.week < ?",
            (position_group, season, week)).fetchall()
        p_vals = [(r[0] or 0) for r in prow]
        g_vals = [(r[0] or 0) for r in gprow]
    else:
        return 0.0
    p_hits = sum(1 for v in p_vals if v >= threshold)
    g_hits = sum(1 for v in g_vals if v >= threshold)
    p_rate = p_hits / len(p_vals) if p_vals else None
    g_rate = g_hits / len(g_vals) if g_vals else None
    if p_rate is None and g_rate is None:
        return 0.02
    if p_rate is None:
        return g_rate
    if g_rate is None:
        return p_rate
    w_player = 0.6 if len(p_vals) >= 3 else 0.3
    return w_player * p_rate + (1 - w_player) * g_rate


def leg1_pct(con, member_id: int, season: int, week: int, challenge=None) -> int:
    """Live Leg 1 % (v1 estimate): 1 - prod(1 - p_i) over remaining picks."""
    challenge = challenge or challenge_for(con, season, week)
    if not challenge:
        return 0
    banked, _, _ = leg1_banked(con, member_id, season, week, challenge)
    if banked:
        return 100
    kind, threshold = challenge["kind"], challenge["threshold"]
    miss = 1.0
    any_left = False
    for st in base_stints(con, member_id, season, week):
        share = _game_share(con, st["player_id"], season, week)
        if share <= 0:
            continue
        any_left = True
        prow = con.execute(
            "SELECT position_group FROM players WHERE player_id = ?",
            (st["player_id"],)).fetchone()
        p = _hit_rate(con, st["player_id"],
                      prow["position_group"] if prow else "",
                      kind, threshold, season, week)
        miss *= (1 - p * share)
    if not any_left:
        return 0
    return max(0, min(100, round((1 - miss) * 100)))


def leg2_pct(con, member_id: int, season: int, week: int, smart_id=None) -> int | None:
    """Live Leg 2 % (v1 estimate): projected gap vs CPU Smart, normal CDF.

    Projected total = current base points + sum over base picks of the
    per-game projection scaled by game share. Spread is a rough
    per-lineup figure (documented approximation); all games final ->
    100 if strictly ahead, else 0.
    """
    smart_id = smart_id if smart_id is not None else _smart_id(con)
    if smart_id is None:
        return None
    through = week - 1
    proj = {}
    if through >= 1:
        for r in _scoring.projections(con, season, through):
            proj[r["player_id"]] = r["proj_pts"]
    # Fallback for players with no history: their position-group median
    # projection (median, not mean, so one monster game-log line can't
    # drag the whole group up).
    group_vals = {}
    for pid, val in proj.items():
        prow = con.execute(
            "SELECT position_group FROM players WHERE player_id = ?",
            (pid,)).fetchone()
        g = prow["position_group"] if prow else ""
        group_vals.setdefault(g, []).append(val)
    group_med = {}
    for g, vals in group_vals.items():
        vals = sorted(vals)
        n = len(vals)
        group_med[g] = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2

    def _projected(mid: int) -> tuple[float, bool]:
        total = member_base_points(con, mid, season, week)
        any_left = False
        for st in base_stints(con, mid, season, week):
            share = _game_share(con, st["player_id"], season, week)
            if share <= 0:
                continue
            any_left = True
            p = proj.get(st["player_id"])
            if p is None:
                prow = con.execute(
                    "SELECT position_group FROM players WHERE player_id = ?",
                    (st["player_id"],)).fetchone()
                p = group_med.get(prow["position_group"], 1.5) if prow else 1.5
            total += p * share
        return total, any_left

    mine, mine_left = _projected(member_id)
    theirs, theirs_left = _projected(smart_id)
    if not mine_left and not theirs_left:
        return 100 if member_base_points(con, member_id, season, week) > member_base_points(con, smart_id, season, week) else 0
    gap = mine - theirs
    spread = 7.9  # rough per-lineup spread, v1; see module docstring
    p = 0.5 * (1 + math.erf(gap / (spread * math.sqrt(2))))
    return max(1, min(99, round(p * 100)))


def projected_next_grants(con, member_id: int, season: int, week: int,
                          smart_id=None) -> int:
    """Bonus picks the member would bank for next week if the week ended
    now (live Leg 1 + current Leg 2 standing + their gamble choice)."""
    challenge = challenge_for(con, season, week)
    leg1, _, _ = leg1_banked(con, member_id, season, week, challenge)
    smart_id = smart_id if smart_id is not None else _smart_id(con)
    leg2 = (smart_id is not None
            and member_base_points(con, member_id, season, week)
            > member_base_points(con, smart_id, season, week))
    gamble = gamble_for(con, member_id, season, week)
    choice = (gamble or {}).get("choice") or "cash"
    if leg1 and choice == "ride":
        return 2 if leg2 else 0
    if leg1:
        return 1
    # No Leg 1 banked: Leg 2 is locked, so beating Smart pays nothing
    # (gate decided 2026-11-21, effective Week 11 judging).
    return 0


def bonus_status(con, member_id: int, season: int, week: int) -> dict | None:
    """Everything the dashboard bonus card needs for this member-week."""
    if week < FIRST_WEEK:
        return None
    challenge = draw_challenge(con, season, week)
    if not challenge:
        return None
    smart = _smart_id(con)
    leg1, hit_name, _ = leg1_banked(con, member_id, season, week, challenge)
    leg2p = leg2_pct(con, member_id, season, week, smart)
    gamble = gamble_for(con, member_id, season, week)
    locked = gamble_locked(con, season, week)
    _, lock_label = gamble_lock_info(con, season, week)
    return {
        "challenge": {"kind": challenge["kind"],
                      "threshold": challenge["threshold"],
                      "label": challenge["label"]},
        "leg1": {"pct": leg1_pct(con, member_id, season, week, challenge),
                 "banked": leg1, "hit_player": hit_name},
        "leg2": {"pct": leg2p,
                 "locked": not leg1,
                 "mine": member_base_points(con, member_id, season, week),
                 "smart": (member_base_points(con, smart, season, week)
                           if smart is not None else 0.0)},
        "gamble": {"choice": (gamble or {}).get("choice"),
                   "locked": locked, "lock_label": lock_label,
                   "can_choose": bool(leg1 and not locked)},
        "available": len(available_grants(con, member_id, season, week)),
        "projected_next": projected_next_grants(con, member_id, season, week, smart),
        "usable_week": week + 1,
    }


# ------------------------------------------------------- member popup stats

def member_bonus_stats(con, member_id: int, season: int, through_week: int) -> dict:
    """Popup data: bonus earned, points off bonuses, subs, best week,
    weekly breakdown. Bonus-ness follows the pick's root through subs."""
    earned = season_bonus_earned(con, member_id, season)
    bonus_points_total = 0.0
    weeks = []
    subs_used = 0
    success = 0
    washes = 0
    best_week, best_pts = None, 0.0
    for w in range(1, through_week + 1):
        base = member_base_points(con, member_id, season, w)
        bpts = member_bonus_points(con, member_id, season, w)
        bonus_points_total = round(bonus_points_total + bpts, 2)
        outs = _scoring.sub_outcomes(con, member_id, season, w)
        subs_used += len(outs)
        for o in outs:
            if o["net"] > 0:
                success += 1
            elif o["net"] == 0:
                washes += 1
        total = round(base + bpts, 2)
        if total > best_pts:
            best_pts, best_week = total, w
        grants_w = con.execute(
            "SELECT COUNT(*) AS n FROM bonus_grants WHERE member_id = ? "
            "AND season = ? AND earned_week = ?",
            (member_id, season, w)).fetchone()
        weeks.append({
            "week": w, "points": total, "base_points": base,
            "bonus_points": bpts, "bonus_earned": grants_w["n"] if grants_w else 0,
            "subs": len(outs),
        })
    return {
        "bonus_earned": earned,
        "bonus_points": bonus_points_total,
        "subs_used": subs_used,
        "sub_success": success,
        "sub_washes": washes,
        "sub_success_rate": (round(100 * success / subs_used)
                             if subs_used else None),
        "best_week": best_week, "best_points": best_pts,
        "weeks": weeks,
    }
