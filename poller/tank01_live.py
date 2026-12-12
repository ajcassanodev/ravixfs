"""Tank01 live scoring: in-progress game box scores -> live_stats.

Runs inside the 15-min poller. For every game currently live (kicked off,
within LIVE_WINDOW after kickoff), fetches Tank01's getNFLBoxScore, maps the
per-player defensive stats onto the app's scoring keys, and upserts rows into
live_stats.

The same fetch also writes the game's state (pre/in/post, quarter, clock)
into game_states, reusing the box score — zero extra API calls. The web app
reads game_states as its live-feed fallback (see app/gamestate.py): ESPN's
scoreboard returns HTTP 403 from the server (IP block, Dec 2026), so
without these rows the dashboard and /live page only ever see kickoff
times. Games past their live window are marked final here too, so a stale
"in" never persists after a game ends.

Precedence lives in app/scoring.py: nflverse weekly_stats wins whenever a row
exists (final numbers); live_stats only fills the gap while games are in
progress or before the batch feed publishes.

Budget: Tank01's free tier is 1,000 requests/month. Every box-score call is
counted in tank01_usage and polling stops for the month at 950 calls, so a
bug can never burn the quota. Typical week: ~16 games x ~13 polls ≈ 200.

Safe no-op without TANK01_API_KEY, with no live games, or past the budget.
Failures never break the main poll.
"""
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:
    from app import audit as _audit
    from app import gamestate as _gamestate
except ImportError:
    # tank01_fast.py runs this module with only the poller dir on path.
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
    from app import audit as _audit
    from app import gamestate as _gamestate

API_HOST = "tank01-nfl-live-in-game-real-time-statistics-nfl.p.rapidapi.com"
ET = ZoneInfo("America/New_York")
LIVE_WINDOW = timedelta(hours=4, minutes=30)  # covers OT thrillers
MONTHLY_BUDGET = 950  # free tier is 1,000 req/month; stop before the cap

# Tank01 Defense category -> ravixfs scoring key (validated 21/21 vs nflverse
# in the 2026-10-12 Bills @ Rams trial; safeties are team-level, not per-player).
FIELD_MAP = {
    "totalTackles": "tackles",
    "sacks": "sacks",
    "defensiveInterceptions": "interceptions",
    "forcedFumbles": "forced_fumbles",
    "fumblesRecovered": "fumble_recoveries",
    "defTD": "def_tds",
}

STAT_COLS = ("tackles", "sacks", "interceptions", "forced_fumbles",
             "fumble_recoveries", "safeties", "def_tds")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z ]", "", (name or "").lower()).strip()


def _unwrap(data):
    """RapidAPI wraps the payload as {statusCode, body: {...}}."""
    if isinstance(data, dict) and isinstance(data.get("body"), dict):
        return data["body"]
    return data if isinstance(data, dict) else {}


def _fetch_boxscore(game_id: str, key: str) -> dict:
    url = f"https://{API_HOST}/getNFLBoxScore?gameID={game_id}"
    req = urllib.request.Request(url, headers={
        "x-rapidapi-key": key,
        "x-rapidapi-host": API_HOST,
        "User-Agent": "ravixfs-live/1.0",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return _unwrap(json.loads(resp.read().decode("utf-8")))


def _month_key(now: datetime) -> str:
    return now.strftime("%Y-%m")


def _ensure_tables(con) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS tank01_usage ("
        "month TEXT NOT NULL PRIMARY KEY, calls INTEGER NOT NULL DEFAULT 0)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS live_stats ("
        "player_id TEXT NOT NULL, season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "tackles REAL NOT NULL DEFAULT 0, sacks REAL NOT NULL DEFAULT 0, "
        "interceptions REAL NOT NULL DEFAULT 0, forced_fumbles REAL NOT NULL DEFAULT 0, "
        "fumble_recoveries REAL NOT NULL DEFAULT 0, safeties REAL NOT NULL DEFAULT 0, "
        "def_tds REAL NOT NULL DEFAULT 0, "
        "solo_tackles REAL NOT NULL DEFAULT 0, pass_defended REAL NOT NULL DEFAULT 0, "
        "game_id TEXT NOT NULL DEFAULT '', fetched_at TEXT NOT NULL DEFAULT '', "
        "PRIMARY KEY (player_id, season, week))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS stat_corrections ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "player_id TEXT NOT NULL, season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "stat_key TEXT NOT NULL, old_total REAL NOT NULL, new_total REAL NOT NULL, "
        "points_delta REAL NOT NULL, game_id TEXT NOT NULL DEFAULT '', "
        "detected_at TEXT NOT NULL)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS game_states ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "game_id TEXT NOT NULL, away_team TEXT NOT NULL, "
        "home_team TEXT NOT NULL, state TEXT NOT NULL, "
        "detail TEXT NOT NULL DEFAULT '', period INTEGER NOT NULL DEFAULT 0, "
        "clock TEXT NOT NULL DEFAULT '', fetched_at TEXT NOT NULL, "
        "PRIMARY KEY (season, week, game_id))"
    )


def _upsert_game_state(con, season, week, game_id, away, home,
                       state, detail, period, clock, fetched_at):
    """One game_states row (the web app's live-feed fallback). Does not commit."""
    con.execute(
        "INSERT INTO game_states (season, week, game_id, away_team, "
        "home_team, state, detail, period, clock, fetched_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT (season, week, game_id) DO UPDATE SET "
        "state=excluded.state, detail=excluded.detail, "
        "period=excluded.period, clock=excluded.clock, "
        "fetched_at=excluded.fetched_at",
        (season, week, game_id, away, home, state, detail, period,
         clock, fetched_at),
    )


def _mark_final_games(con, now):
    """Mark games past their live window as final, with no API call.

    Only a game we actually saw live (a stored "in" row) is marked
    final once its window closes. A game with no row at all stays
    unlabeled, so the dashboard falls back to its kickoff time:
    the poller never seeing a game can also mean the stored kickoff
    parsed wrong (naive ET read as UTC puts kickoff 5h early), and
    stamping "Final" then is worse than a stale kickoff time — that
    is exactly what Thursday Dec 10, 2026 showed, "Final" badges
    mid-game. A stored "pre" row is likewise left alone: the game
    was delayed past its window and may still be played, and "pre"
    keeps the kickoff-window fallbacks (labels, SUB button) working.
    Returns the number of games newly marked final. Does not commit.
    """
    _ensure_tables(con)
    n = 0
    for r in con.execute(
            "SELECT season, week, away_team, home_team, kickoff_utc "
            "FROM games"):
        try:
            ko = datetime.fromisoformat(r["kickoff_utc"])
        except (TypeError, ValueError):
            continue
        if ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
        if now <= ko + LIVE_WINDOW:
            continue
        et_date = ko.astimezone(ET).strftime("%Y%m%d")
        game_id = f"{et_date}_{r['away_team']}@{r['home_team']}"
        cur = con.execute(
            "SELECT state FROM game_states WHERE season = ? AND week = ? "
            "AND game_id = ?",
            (r["season"], r["week"], game_id)).fetchone()
        if not cur or cur["state"] in ("pre", "post"):
            continue
        _upsert_game_state(con, r["season"], r["week"], game_id,
                           r["away_team"], r["home_team"], "post", "Final",
                           0, "", now.isoformat())
        n += 1
    return n


def _calls_used(con, month: str) -> int:
    _ensure_tables(con)
    row = con.execute(
        "SELECT calls FROM tank01_usage WHERE month = ?", (month,)).fetchone()
    return row["calls"] if row else 0


def _record_calls(con, month: str, n: int) -> None:
    con.execute(
        "INSERT INTO tank01_usage (month, calls) VALUES (?, ?) "
        "ON CONFLICT (month) DO UPDATE SET calls = calls + ?",
        (month, n, n),
    )


def _live_games(con, now: datetime):
    """(season, week, game_id) for games live right now, from our schedule."""
    rows = con.execute(
        "SELECT season, week, away_team, home_team, kickoff_utc FROM games"
    ).fetchall()
    out = []
    for r in rows:
        try:
            ko = datetime.fromisoformat(r["kickoff_utc"])
        except (TypeError, ValueError):
            continue
        if ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
        if ko <= now <= ko + LIVE_WINDOW:
            et_date = ko.astimezone(ET).strftime("%Y%m%d")
            game_id = f"{et_date}_{r['away_team']}@{r['home_team']}"
            out.append((r["season"], r["week"], game_id))
    return out


def _player_index(con):
    """normalized name -> [(player_id, team)]. Our players table is the
    authority; Tank01 names matched it 1:1 in the trial."""
    idx = {}
    for r in con.execute("SELECT player_id, name, team FROM players"):
        nm = _norm(r["name"])
        if nm:
            idx.setdefault(nm, []).append((r["player_id"], r["team"]))
    return idx


# Big-play stats whose drops get announced as corrections; a tackle-only
# drop moves a total by 0.1 and is not worth a correction notice.
CORRECTION_STATS = ("sacks", "interceptions", "forced_fumbles",
                    "fumble_recoveries", "safeties", "def_tds")


def _record_stat_changes(con, pid, season, week, stats, old, cfg,
                         game_id, fetched_at) -> None:
    """Scoring events for stat increases (existing behavior) plus a
    stat_corrections row for a big-play total that DROPPED — an overturn
    or stat-crew correction. Drops used to be silent: the live_stats
    upsert overwrote the total with no record, so a published window
    report kept the old numbers forever. Does not commit.

    Audit (2026-10-30): every movement also goes to audit_events with
    its feed named — increases AND re-climbs (no dedupe skip, unlike
    scoring_events) and EVERY drop including tackle-only ones (unlike
    stat_corrections). The audit write is best-effort and never affects
    the legacy writes above.
    """
    for c in STAT_COLS:
        new_v = stats.get(c, 0)
        old_v = (old[c] if old else 0) or 0
        if new_v > old_v + 1e-9:
            pts = round((new_v - old_v) * cfg.get(c, 0), 2)
            if pts > 0:
                con.execute(
                    "INSERT INTO scoring_events (player_id, season, week, stat_key, "
                    "old_total, new_total, points_delta, game_id, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT (player_id, season, week, stat_key, new_total) "
                    "DO NOTHING",
                    (pid, season, week, c, old_v, new_v, pts,
                     game_id, fetched_at),
                )
            _audit.log_stat_change(con, season, week, "stat_observed",
                                   pid, c, old_v, new_v, pts, "tank01",
                                   "feed_observation",
                                   {"game_id": game_id},
                                   created_at=fetched_at)
        elif new_v < old_v - 1e-9:
            pts = round((new_v - old_v) * cfg.get(c, 0), 2)
            if c in CORRECTION_STATS:
                con.execute(
                    "INSERT INTO stat_corrections (player_id, season, week, stat_key, "
                    "old_total, new_total, points_delta, game_id, detected_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (pid, season, week, c, old_v, new_v, pts,
                     game_id, fetched_at),
                )
            _audit.log_stat_change(con, season, week, "stat_corrected",
                                   pid, c, old_v, new_v, pts, "tank01",
                                   "stat_correction",
                                   {"game_id": game_id},
                                   created_at=fetched_at)


def _poll_games(con, games, key: str, now: datetime):
    """Fetch box scores for [(season, week, game_id)] and upsert live_stats.

    Shared by the 15-min live poller and the 1-min latency-test path.
    Returns (n_calls, n_players, n_skipped). Does not commit.
    """
    _ensure_tables(con)
    index = _player_index(con)
    cfg = {r["stat_key"]: r["points"]
           for r in con.execute("SELECT stat_key, points FROM scoring_config")}
    fetched_at = now.isoformat()
    n_calls, n_players, n_skipped = 0, 0, 0
    for season, week, game_id in games:
        try:
            data = _fetch_boxscore(game_id, key)
            n_calls += 1
        except Exception as e:
            print(f"tank01: {game_id} fetch failed: {e}")
            continue
        if data.get("error") and not data.get("playerStats"):
            print(f"tank01: {game_id}: {data['error']}")
            continue
        # Game state for the live-feed fallback (app/gamestate.py):
        # same box score, no extra API call.
        parts = game_id.split("_", 1)[1].split("@")
        teams = set(parts)
        if len(parts) == 2:
            state, detail, period, clock = _gamestate.tank01_game_state(data)
            _upsert_game_state(con, season, week, game_id, parts[0],
                               parts[1], state, detail, period, clock,
                               fetched_at)
        pstats = data.get("playerStats") or {}
        for p in pstats.values():
            if not isinstance(p, dict):
                continue
            d = p.get("Defense")
            if not d:
                continue
            nm = _norm(p.get("longName") or "")
            cands = index.get(nm, [])
            # Prefer a same-game-team match; fall back to any team on a
            # unique name (handles mid-week trades).
            pid = None
            in_game = [pid_ for pid_, tm in cands if tm in teams]
            if len(in_game) == 1:
                pid = in_game[0]
            elif not in_game and len(cands) == 1:
                pid = cands[0][0]
            if not pid:
                n_skipped += 1
                continue
            stats = {FIELD_MAP[k]: round(float(v), 2)
                     for k, v in d.items() if k in FIELD_MAP}
            # Scoring events: diff against the stored totals so each stat
            # increase becomes one "what just happened" notification. The
            # UNIQUE(new_total) constraint dedupes the rare same-second race
            # between the 1-min and 15-min pollers.
            old = con.execute(
                "SELECT * FROM live_stats WHERE player_id = ? AND season = ? AND week = ?",
                (pid, season, week),
            ).fetchone()
            _record_stat_changes(con, pid, season, week, stats, old, cfg,
                                 game_id, fetched_at)
            cols = ", ".join(STAT_COLS)
            vals = ", ".join(str(stats.get(c, 0)) for c in STAT_COLS)
            sets = ", ".join(f"{c}=excluded.{c}" for c in STAT_COLS)
            con.execute(
                f"INSERT INTO live_stats (player_id, season, week, {cols}, "
                f"game_id, fetched_at) VALUES (?, ?, ?, {vals}, ?, ?) "
                f"ON CONFLICT (player_id, season, week) DO UPDATE SET {sets}, "
                f"game_id=excluded.game_id, fetched_at=excluded.fetched_at",
                (pid, season, week, game_id, fetched_at),
            )
            n_players += 1
    return n_calls, n_players, n_skipped


def _budget_ok(con, month: str) -> bool:
    return _calls_used(con, month) < MONTHLY_BUDGET


def run_live(con) -> str:
    now = datetime.now(timezone.utc)
    # Final-state bookkeeping needs no API calls, so it runs even with
    # no key or a spent budget — a stale "in" never survives the night.
    n_post = _mark_final_games(con, now)
    if n_post:
        con.commit()
    key = os.environ.get("TANK01_API_KEY", "").strip()
    if not key:
        return "tank01 live: no API key, skipping"
    month = _month_key(now)
    if not _budget_ok(con, month):
        return f"tank01 live: monthly budget reached ({MONTHLY_BUDGET}), skipping"
    games = _live_games(con, now)
    if not games:
        return "tank01 live: no live games, skipping"
    n_calls, n_players, n_skipped = _poll_games(con, games, key, now)
    _record_calls(con, month, n_calls)
    con.commit()
    return (f"tank01 live: {n_calls} box-score call(s), {n_players} player "
            f"row(s) upserted ({n_skipped} unmatched)")
