"""Live NFL game state: ESPN's public scoreboard API, with a Tank01 fallback.

ESPN is the primary source. Results are cached in memory for 60 seconds
so page loads stay fast and we don't hammer the API. Any failure returns
an empty mapping and the caller falls back to kickoff times from the DB.

The fallback: ESPN returns HTTP 403 from the Hetzner server (IP block,
confirmed Dec 9, 2026 — a browser user-agent gets 403 too). The poller
therefore also stores game states from Tank01's getNFLBoxScore responses
in the game_states table (see poller/tank01_live.py and tank01_game_state
below); when ESPN comes back empty and a DB connection is passed in,
fetch_states serves those rows instead. ESPN always wins when it has
data.
"""
import json
import re
import time
import urllib.request
from datetime import datetime, timezone

_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
_TTL = 60
_TIMEOUT = 8

# Sleeper/DB abbreviation -> ESPN abbreviation.
_TEAM_FIX = {"WAS": "WSH", "LA": "LAR"}

_cache: dict = {}  # week -> {"at": float, "states": dict}


def _espn_abbr(team: str) -> str:
    return _TEAM_FIX.get((team or "").upper(), (team or "").upper())


def _tank01_in(data: dict):
    """("in", detail, period, clock) for a game in progress."""
    try:
        period = int(data.get("currentPeriod") or 0)
    except (TypeError, ValueError):
        period = 0
    clock_raw = str(data.get("gameClock") or "").strip()
    detail, clock = "", ""
    if clock_raw:
        if re.match(r"^\d+:\d+$", clock_raw):
            clock = clock_raw
        else:
            # A non-time string such as "Halftime" — live_label renders it.
            detail = clock_raw
    return "in", detail, period, clock


def tank01_game_state(data):
    """(state, detail, period, clock) in ESPN shape from one Tank01
    getNFLBoxScore body (already unwrapped from the RapidAPI envelope).

    Field mapping verified against real snapshots stored during the
    Bills @ Rams trial (Oct 12, 2026), one every 15 minutes through
    the game:
      gameStatusCode "0" = not started, "1" = "Live - In Progress",
      "2" = "Completed". The code wins when present; the gameStatus
      string ("Scheduled" / "Live - In Progress" / "Completed" /
      "Final") is the fallback.
      currentPeriod = quarter as int (5+ = OT).
      gameClock = clock string ("12:34"), or a non-time string such
      as "Halftime" while the game is at the half — that goes in
      detail and clock stays "" so live_label renders it.

    An unknown status maps to "in": the poller only fetches box scores
    for games whose kickoff has passed and which are inside the live
    window, so a successful fetch means the game has started.
    """
    if not isinstance(data, dict):
        data = {}
    code = str(data.get("gameStatusCode") or "").strip()
    status = str(data.get("gameStatus") or "").strip().lower()
    if code in ("0", "1", "2"):
        if code == "2":
            return "post", "Final", 0, ""
        if code == "0":
            return "pre", "", 0, ""
        return _tank01_in(data)
    if status.startswith(("completed", "final")):
        return "post", "Final", 0, ""
    if status.startswith("scheduled"):
        return "pre", "", 0, ""
    return _tank01_in(data)


def _db_states(con, week):
    """{ESPN_TEAM_ABBR: {...}} from the poller's game_states table.

    The poller writes one row per game (Tank01 box-score states); this
    is the fallback when ESPN is unreachable. Keys use ESPN
    abbreviations (WAS -> WSH, LA -> LAR) so player_game finds them.
    Only the newest season's rows for the week are used. Returns {}
    when the table is missing or has no rows for the week.
    """
    try:
        rows = con.execute(
            "SELECT gs.away_team, gs.home_team, gs.state, gs.detail, "
            "gs.period, gs.clock, g.kickoff_utc "
            "FROM game_states gs LEFT JOIN games g "
            "ON g.season = gs.season AND g.week = gs.week "
            "AND g.away_team = gs.away_team "
            "AND g.home_team = gs.home_team "
            "WHERE gs.week = ? AND gs.season = ("
            "  SELECT MAX(season) FROM game_states WHERE week = ?)",
            (week, week)).fetchall()
    except Exception:
        try:
            rows = con.execute(
                "SELECT away_team, home_team, state, detail, period, "
                "clock, NULL AS kickoff_utc FROM game_states "
                "WHERE week = ? AND season = ("
                "  SELECT MAX(season) FROM game_states WHERE week = ?)",
                (week, week)).fetchall()
        except Exception:
            return {}
    now = datetime.now(timezone.utc)
    states = {}
    for r in rows:
        state, detail = r["state"], r["detail"] or ""
        period, clock = r["period"] or 0, r["clock"] or ""
        # A game that has not kicked off cannot be live or final.
        # Stale "post" rows (Week 15 picks showing "Final" on Dec 16,
        # before Thursday kickoff) are served as "pre" so labels fall
        # back to the kickoff time.
        if state != "pre" and r["kickoff_utc"]:
            try:
                ko = datetime.fromisoformat(r["kickoff_utc"])
                if ko.tzinfo is None:
                    ko = ko.replace(tzinfo=timezone.utc)
                if now < ko:
                    state, detail, period, clock = "pre", "", 0, ""
            except (TypeError, ValueError):
                pass
        game = {"state": state,
                "detail": detail,
                "period": period,
                "clock": clock}
        states[_espn_abbr(r["away_team"])] = game
        states[_espn_abbr(r["home_team"])] = game
    return states


def fetch_states(week: int | None = None, con=None) -> dict:
    """{ESPN_TEAM_ABBR: {"state": "pre"|"in"|"post", "detail": str,
    "period": int, "clock": str}} — cached 60s per week, empty dict on failure.

    The week is passed explicitly: ESPN's default scoreboard lags between
    weeks (e.g. still showing last week's finals on Tuesday), which used to
    make the /live page show stale "Final" badges for the upcoming week.

    ESPN is tried first. When it comes back empty (it returns HTTP 403
    from the server — ESPN blocks the datacenter IP) and a DB connection
    is passed in, Tank01 game states stored by the poller are served
    instead; ESPN always wins when it has data.
    """
    key = week or 0
    now = time.time()
    hit = _cache.get(key)
    if hit and now - hit["at"] < _TTL and hit["states"]:
        return hit["states"]
    states = {}
    try:
        url = _SCOREBOARD_URL
        if week:
            url += f"?seasontype=2&week={int(week)}"
        req = urllib.request.Request(
            url, headers={"User-Agent": "ravixfs-live/1.0"}
        )
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for event in data.get("events", []):
            comps = event.get("competitions") or []
            if not comps:
                continue
            comp = comps[0]
            status = comp.get("status", {})
            stype = status.get("type", {}) or {}
            state = stype.get("state", "")  # pre | in | post
            detail = stype.get("shortDetail", "") or stype.get("detail", "")
            for c in comp.get("competitors", []):
                abbr = (c.get("team", {}) or {}).get("abbreviation", "")
                if abbr:
                    states[abbr.upper()] = {
                        "state": state,
                        "detail": detail,
                        "period": status.get("period", 0) or 0,
                        "clock": status.get("displayClock", "") or "",
                    }
    except Exception:
        # ESPN down/blocked: fall through to the Tank01 DB states below.
        states = {}
    if not states and con is not None:
        states = _db_states(con, week)
    if states:
        _cache[key] = {"at": now, "states": states}
        return states
    # Serve stale cache if we have it, else empty (caller falls back).
    hit = _cache.get(key)
    return hit["states"] if hit else {}


def player_game(team: str, states: dict) -> dict | None:
    """Game state for a player's team, or None if the team isn't playing
    (bye week) or the feed is down."""
    return states.get(_espn_abbr(team))


def live_label(game: dict) -> str:
    """'Q2 · 9:33' style label for an in-progress game."""
    detail = (game.get("detail") or "").lower()
    if "halftime" in detail:
        return "Halftime"
    period = game.get("period", 0) or 0
    clock = game.get("clock", "") or ""
    q = {1: "Q1", 2: "Q2", 3: "Q3", 4: "Q4"}.get(period, "")
    if period > 4:
        q = "OT"
    if q and clock:
        return f"{q} · {clock}"
    return game.get("detail") or q or "Live"
