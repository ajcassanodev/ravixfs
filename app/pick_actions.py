"""Shared pick mutations: add / drop / swap / live sub (2026-12-15.2).

One validation + apply path for every surface that changes a lineup:
the projections page (pick/unpick), the sub pages, and the Telegram
picks bot. Extracted from app/main.py so the bot reuses the exact web
rules instead of duplicating them — cap including bonus grants,
pre-kickoff free edits, live subs (max 2/week, same kickoff window,
both games live, stint snapshots).

Every function takes an open connection and a member row (or dict with
id/name), returns (err, info) with err None on success, and commits on
success. Validation runs inside the apply functions, so a caller that
validated earlier (a web confirm page, a Telegram Confirm tap minutes
later) still gets the authoritative re-check at write time.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

try:
    from . import audit as _audit
    from . import bonus as _bonus
    from . import db as _db
    from . import gamestate as _gamestate
    from . import scoring
except ImportError:  # top-level import (tests)
    import audit as _audit
    import bonus as _bonus
    import db as _db
    import gamestate as _gamestate
    import scoring

log = logging.getLogger("ravixfs.pick_actions")

DEF_GROUPS = "('DB','DL','LB')"


def ko_started(ko_iso, now=None) -> bool:
    """True when a kickoff ISO timestamp is in the past."""
    if not ko_iso:
        return False
    ko = datetime.fromisoformat(ko_iso)
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    return ko <= (now or datetime.now(timezone.utc))


def player_row(con, player_id: str):
    return con.execute(
        f"SELECT * FROM players WHERE player_id = ? "
        f"AND position_group IN {DEF_GROUPS}", (player_id,)).fetchone()


def current_picks(con, member_id: int, season: int, week: int):
    return con.execute(
        "SELECT wp.player_id, wp.is_bonus, p.name, p.team, p.position, "
        "p.status FROM weekly_picks wp "
        "JOIN players p ON p.player_id = wp.player_id "
        "WHERE wp.member_id = ? AND wp.season = ? AND wp.week = ?",
        (member_id, season, week)).fetchall()


def validate_add(con, m, season, week, player_id, now=None):
    """(err, info) for adding a pick pre-kickoff. info: {prow, cap,
    is_bonus, kickoff}. Mirrors the projections-page pick rules."""
    prow = player_row(con, player_id)
    if not prow:
        return "player not found", None
    existing = current_picks(con, m["id"], season, week)
    have = {r["player_id"] for r in existing}
    base_count = sum(1 for r in existing if not (r["is_bonus"] or 0))
    cap = _bonus.cap_for(con, m["id"], season, week)
    if prow["player_id"] in have:
        return f"{prow['name']} is already one of your picks", None
    if len(have) >= cap:
        return (f"you already have {cap} picks (remove one first)"
                if cap > scoring.WEEKLY_PICKS else
                f"you already have {scoring.WEEKLY_PICKS} picks "
                "(remove one first)"), None
    ko = _db.player_kickoff(con, prow["player_id"], season, week)
    if ko and ko_started(ko, now):
        return f"{prow['name']}'s game already started", None
    return None, {"prow": prow, "cap": cap, "kickoff": ko,
                  "is_bonus": 1 if base_count >= scoring.WEEKLY_PICKS else 0}


def add_pick(con, m, season, week, player_id, source="manual", now=None):
    """Validate and insert a pick, spending a bonus grant when the
    pick sits beyond the 5 base slots. Commits on success."""
    err, info = validate_add(con, m, season, week, player_id, now)
    if err:
        return err, None
    prow, is_bonus = info["prow"], info["is_bonus"]
    if is_bonus and _bonus.consume_grant(
            con, m["id"], season, week) is None:
        return "no bonus slot open for this pick", None
    con.execute(
        "INSERT INTO weekly_picks (member_id, player_id, season, week, "
        "submitted_at, is_bonus) VALUES (?,?,?,?,?,?)",
        (m["id"], prow["player_id"], season, week,
         _db.utcnow_iso(), is_bonus))
    _audit.log(con, season, week, "pick_submitted", "member_pick",
               member_id=m["id"], player_id=prow["player_id"],
               source_feed="member", actor=str(m["id"]),
               detail={"source": source})
    con.commit()
    return None, info


def validate_drop(con, m, season, week, player_id, now=None):
    """(err, info) for removing a pick pre-kickoff. info: {row,
    kickoff} where row carries is_bonus + name."""
    row = con.execute(
        "SELECT wp.player_id, wp.is_bonus, p.name, p.team, p.position, "
        "p.status FROM weekly_picks wp "
        "JOIN players p ON p.player_id = wp.player_id "
        "WHERE wp.member_id = ? AND wp.season = ? AND wp.week = ? "
        "AND wp.player_id = ?",
        (m["id"], season, week, player_id)).fetchone()
    if not row:
        return "that player isn't one of your picks", None
    ko = _db.player_kickoff(con, player_id, season, week)
    if ko and ko_started(ko, now):
        return "game already started -- pick is locked in", None
    return None, {"row": row, "kickoff": ko}


def drop_pick(con, m, season, week, player_id, source="manual",
              now=None):
    """Validate and delete a pick, freeing its bonus grant when it was
    a bonus pick. Commits on success."""
    err, info = validate_drop(con, m, season, week, player_id, now)
    if err:
        return err, None
    row = info["row"]
    con.execute(
        "DELETE FROM weekly_picks WHERE member_id = ? AND season = ? "
        "AND week = ? AND player_id = ?",
        (m["id"], season, week, player_id))
    if row["is_bonus"]:
        _bonus.free_grant(con, m["id"], season, week)
    _audit.log(con, season, week, "pick_removed", "member_unpick",
               member_id=m["id"], player_id=player_id,
               source_feed="member", actor=str(m["id"]),
               detail={"name": row["name"], "source": source})
    con.commit()
    return None, info


def validate_swap(con, m, season, week, out_pid, in_pid, now=None):
    """(err, info) for a pre-kickoff swap: out must be a current pick
    whose game hasn't started, in must not already be picked and its
    game must not have started. The incoming player takes the
    outgoing slot as-is (base stays base, bonus stays bonus), so the
    cap and grant ledger don't move."""
    err, out_info = validate_drop(con, m, season, week, out_pid, now)
    if err:
        return err, None
    in_row = player_row(con, in_pid)
    if not in_row:
        return "player not found", None
    have = {r["player_id"]
            for r in current_picks(con, m["id"], season, week)}
    if in_pid in have:
        return f"{in_row['name']} is already one of your picks", None
    ko_in = _db.player_kickoff(con, in_pid, season, week)
    if ko_in and ko_started(ko_in, now):
        return f"{in_row['name']}'s game already started", None
    return None, {"out_row": out_info["row"], "in_row": in_row,
                  "out_kickoff": out_info["kickoff"], "in_kickoff": ko_in,
                  "is_bonus": out_info["row"]["is_bonus"] or 0}


def swap_picks(con, m, season, week, out_pid, in_pid, source="manual",
               now=None):
    """Validate and apply a pre-kickoff swap in one transaction."""
    err, info = validate_swap(con, m, season, week, out_pid, in_pid, now)
    if err:
        return err, None
    con.execute(
        "DELETE FROM weekly_picks WHERE member_id = ? AND season = ? "
        "AND week = ? AND player_id = ?",
        (m["id"], season, week, out_pid))
    con.execute(
        "INSERT INTO weekly_picks (member_id, player_id, season, week, "
        "submitted_at, is_bonus) VALUES (?,?,?,?,?,?)",
        (m["id"], in_pid, season, week, _db.utcnow_iso(),
         info["is_bonus"]))
    _audit.log(con, season, week, "pick_removed", "member_unpick",
               member_id=m["id"], player_id=out_pid,
               source_feed="member", actor=str(m["id"]),
               detail={"name": info["out_row"]["name"], "source": source,
                       "swap_in": in_pid})
    _audit.log(con, season, week, "pick_submitted", "member_pick",
               member_id=m["id"], player_id=in_pid,
               source_feed="member", actor=str(m["id"]),
               detail={"source": source, "swap_out": out_pid})
    con.commit()
    return None, info


# ------------------------------------------------------------ live subs

def sub_game_live(con, prow, season, week, states, now=None):
    """(is_live, clock_label) for a player's game right now.

    ESPN/Tank01 state wins when the feed has the game; otherwise fall
    back to the kickoff window (started, less than 4 hours ago).
    """
    game = _gamestate.player_game(prow["team"], states) if states else None
    if game is not None:
        if game["state"] == "in":
            return True, _gamestate.live_label(game)
        return False, None
    ko = _db.player_kickoff(con, prow["player_id"], season, week)
    if not ko:
        return False, None
    kdt = datetime.fromisoformat(ko)
    if kdt.tzinfo is None:
        kdt = kdt.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return (kdt <= now < kdt + timedelta(hours=4)), None


def validate_sub(con, m, season, week, out_pid, in_pid, states,
                 now=None):
    """Validate a proposed live sub. Returns (err, info); err is None
    on success. info: {out_row, in_row, label, out_stats, in_stats,
    out_pts, in_pts, subs_left}. Used by the web confirm page and by
    apply (authoritative re-check at write time)."""
    subs = scoring.week_subs(con, m["id"], season, week)
    if len(subs) >= scoring.MAX_SUBS:
        return "You've used both subs this week", None
    stints = scoring.member_week_stints(con, m["id"], season, week)
    active = {s["player_id"]: s for s in stints if s["active"]}
    seen = {s["player_id"] for s in stints}
    out_stint = active.get(out_pid)
    if out_stint is None:
        return "That player isn't in your active lineup", None
    if in_pid in seen:
        return ("That player is already in (or was in) your lineup "
                "this week"), None
    in_row = player_row(con, in_pid)
    if not in_row:
        return "Replacement player not found", None
    out_row = con.execute(
        "SELECT * FROM players WHERE player_id = ?", (out_pid,)).fetchone()
    ko_out = _db.player_kickoff(con, out_pid, season, week)
    ko_in = _db.player_kickoff(con, in_pid, season, week)
    if not ko_out or not ko_in or ko_out != ko_in:
        return "The replacement must come from the same kickoff window", None
    live_out, label = sub_game_live(con, out_row, season, week, states,
                                    now)
    live_in, _ = sub_game_live(con, in_row, season, week, states, now)
    if not (live_out and live_in):
        return "Subs are only allowed while the game is live", None
    _, out_stats = scoring.player_week_points(con, out_pid, season, week)
    in_pts, in_stats = scoring.player_week_points(con, in_pid, season,
                                                  week)
    return None, {
        "out_row": out_row, "in_row": in_row, "label": label,
        "out_stats": out_stats, "in_stats": in_stats,
        "out_pts": out_stint["points"], "in_pts": in_pts,
        "subs_left": scoring.MAX_SUBS - len(subs),
        "kickoff": ko_out,
    }


def apply_sub(con, m, season, week, out_pid, in_pid, states,
              source="manual", now=None):
    """Re-validate and write a live sub. Commits on success."""
    err, info = validate_sub(con, m, season, week, out_pid, in_pid,
                             states, now)
    if err:
        return err, None
    con.execute(
        "INSERT INTO weekly_subs (member_id, season, week, "
        "out_player_id, in_player_id, subbed_at, game_label, "
        "out_stats, in_stats) VALUES (?,?,?,?,?,?,?,?,?)",
        (m["id"], season, week, out_pid, in_pid, _db.utcnow_iso(),
         info["label"], json.dumps(info["out_stats"]),
         json.dumps(info["in_stats"])))
    sub_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
    try:
        con.execute(
            "INSERT INTO sub_events (member_id, season, week, event, "
            "out_player_id, in_player_id, detail, created_at) "
            "VALUES (?,?,?,'applied',?,?,?,?)",
            (m["id"], season, week, out_pid, in_pid, source,
             _db.utcnow_iso()))
    except Exception:
        pass  # engagement log must never break the sub
    _audit.log(con, season, week, "pick_subbed_out", "live_sub",
               member_id=m["id"], player_id=out_pid,
               source_feed="member", actor=str(m["id"]),
               detail={"sub_row": sub_id, "in_player_id": in_pid,
                       "game_label": info["label"], "source": source})
    _audit.log(con, season, week, "pick_subbed", "live_sub",
               member_id=m["id"], player_id=in_pid,
               source_feed="member", actor=str(m["id"]),
               detail={"sub_row": sub_id, "out_player_id": out_pid,
                       "game_label": info["label"], "source": source})
    con.commit()
    return None, info
