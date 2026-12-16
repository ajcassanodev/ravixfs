"""Standings vs-CPU tracker: weekly W/L/T vs CPU Smart (Week 10).

Decisions (commissioner, Nov 9, 2026):
- Ties get their own column — they never count as a win or a loss.
- Opt-in: a member accepts the challenge and their W/L/T gets
  recorded from the opt-in week onward. No backfill — weeks before
  the opt-in week never count.
- Records count vs CPU Smart ONLY. CPU Random is not an opponent, but
  it still appears as a member row with its own record vs Smart. CPU
  Smart's own row shows dashes — it is the CPU.
- Streak: the run of the latest non-tie result counting back through
  consecutive same results; ties are skipped, they don't break the
  run. If the latest closed week is a tie, the streak reads "Tie".

The weekly comparison is the same as the Leg 2 bonus: the member's
weekly BASE points (base-5 only, bonus-pick points excluded, sub
stints included — the same BASE the popup already shows) vs CPU
Smart's weekly BASE points. Higher = W, lower = L, equal = T.
The record covers closed weeks only: a week counts once the pick week
has rolled past it (see closed_record_week). MAX(week) from
weekly_stats is NOT a closed-week marker — the Thursday game of the
open week lands in the finals feed while the week is still open, so
judging through it would score the open week on partial totals.
"""

try:  # package import (app runtime) vs top-level (unit tests)
    from . import bonus as _bonus
except ImportError:  # pragma: no cover - test path
    import bonus as _bonus

from datetime import datetime, timedelta, timezone

SMART_NAME = "Vix"

# No opt-in (Adam, Dec 16, 2026): every member has a record vs Vix,
# counted from Week 10 — when the tracker began — for everyone alike.
RECORD_START_WEEK = 10


def closed_record_week(con, season, through_week):
    """Last week whose result counts in the vs-CPU record.

    A week only counts once it is closed — i.e. once the current pick
    week has rolled past it. The pick-week rule is inlined here, same
    as bonus._current_pick_week, so this module stays importable
    without db: earliest week whose last kickoff is still in the
    future (+4h grace), else the last week with games, else 1.
    through_week (latest week with final stats) can run ahead of the
    closed week when the open week's Thursday game has already landed
    in the finals feed, so the record week is the min of the two.
    """
    now = datetime.now(timezone.utc)
    rows = con.execute(
        "SELECT week, MAX(kickoff_utc) AS last FROM games "
        "WHERE season = ? GROUP BY week ORDER BY week", (season,)).fetchall()
    pick_week = None
    for r in rows:
        try:
            last = datetime.fromisoformat(r["last"])
        except (TypeError, ValueError):
            continue
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if last + timedelta(hours=4) > now:
            pick_week = r["week"]
            break
    if pick_week is None:
        pick_week = rows[-1]["week"] if rows else 1
    return min(through_week, pick_week - 1)


def weekly_results(member_base, smart_base, opt_in_week, through_week):
    """{week: 'W'|'L'|'T'} for closed weeks from the opt-in week on.

    member_base / smart_base: {week: base points}. A week counts only
    when Smart has a score for it — a missing Smart score means the
    week isn't settled. A missing member week defaults to 0.0: no
    picks is a 0, the same as the game scores it. Weeks before
    opt_in_week never count (no backfill). opt_in_week None -> {}.
    """
    results = {}
    if opt_in_week is None:
        return results
    for w in range(opt_in_week, through_week + 1):
        if w not in smart_base:
            continue
        mine = member_base.get(w, 0.0)
        theirs = smart_base[w]
        if mine > theirs:
            results[w] = "W"
        elif mine < theirs:
            results[w] = "L"
        else:
            results[w] = "T"
    return results


def record_summary(results):
    """{w, l, t, streak_label, streak_kind} from {week: 'W'|'L'|'T'}.

    Streak = the run of the latest non-tie result counting back
    through consecutive same results; ties are skipped, they don't
    break the run. If the latest closed week is a tie, the streak
    reads "Tie". No results yet -> streak "—", kind None.
    """
    w = sum(1 for r in results.values() if r == "W")
    l = sum(1 for r in results.values() if r == "L")
    t = sum(1 for r in results.values() if r == "T")
    if not results:
        return {"w": 0, "l": 0, "t": 0,
                "streak_label": "—", "streak_kind": None}
    latest = max(results)
    if results[latest] == "T":
        return {"w": w, "l": l, "t": t,
                "streak_label": "Tie", "streak_kind": "t"}
    kind = results[latest]
    run = 0
    for wk in sorted(results, reverse=True):
        r = results[wk]
        if r == "T":
            continue
        if r == kind:
            run += 1
        else:
            break
    return {"w": w, "l": l, "t": t,
            "streak_label": f"{kind}{run}", "streak_kind": kind.lower()}


def record_line(summary):
    """'vs CPU Smart: 2-0-1 · W2' — the popup's gold record line."""
    return (f"vs Vix: {summary['w']}-{summary['l']}-"
            f"{summary['t']} · {summary['streak_label']}")


def smart_id(con):
    """CPU Smart's member id, or None when the member doesn't exist."""
    row = con.execute("SELECT id FROM members WHERE name = ?",
                      (SMART_NAME,)).fetchone()
    return row["id"] if row else None


def base_by_week(con, member_id, season, through_week):
    """{week: base points} for weeks 1..through_week (stint-aware,
    bonus-pick points excluded — the Leg 2 comparison basis)."""
    return {w: _bonus.member_base_points(con, member_id, season, w)
            for w in range(1, through_week + 1)}


def member_vs_cpu(con, member_id, season, through_week,
                  sid=None, smart_base=None):
    """Everything the standings card, popup, and dashboard card need.

    Returns a dict: opted_in, opt_in_week, is_smart, results
    {week: 'W'|'L'|'T'}, record 'W-L', ties, streak_label,
    streak_kind, record_line ('vs CPU Smart: 2-0-1 · W2' or None).
    Not opted in -> record '—', ties 0, streak '—', record_line None.
    CPU Smart's own row -> is_smart True and no record (dashes on
    the page). sid / smart_base may be passed in so the standings
    page can compute Smart's base once for all members.
    """
    try:
        row = con.execute(
            "SELECT name, vs_cpu_opt_in_week FROM members WHERE id = ?",
            (member_id,)).fetchone()
    except Exception:
        row = None  # column predates this deploy; treat as not opted in
    if not row:
        return {"opted_in": False, "opt_in_week": None, "is_smart": False,
                "results": {}, "record": "—", "ties": 0,
                "streak_label": "—", "streak_kind": None, "record_line": None}
    is_smart = row["name"] == SMART_NAME
    opt_in_week = RECORD_START_WEEK
    if is_smart:
        return {"opted_in": False, "opt_in_week": None,
                "is_smart": is_smart, "results": {}, "record": "—",
                "ties": 0, "streak_label": "—", "streak_kind": None,
                "record_line": None}
    sid = sid if sid is not None else smart_id(con)
    if sid is None:
        return {"opted_in": True, "opt_in_week": opt_in_week,
                "is_smart": False, "results": {}, "record": "0-0",
                "ties": 0, "streak_label": "—", "streak_kind": None,
                "record_line": "vs Vix: 0-0-0 · —"}
    sbase = (smart_base if smart_base is not None
             else base_by_week(con, sid, season, through_week))
    mbase = base_by_week(con, member_id, season, through_week)
    results = weekly_results(mbase, sbase, opt_in_week, through_week)
    summary = record_summary(results)
    return {"opted_in": True, "opt_in_week": opt_in_week, "is_smart": False,
            "results": results, "record": f"{summary['w']}-{summary['l']}",
            "ties": summary["t"], "streak_label": summary["streak_label"],
            "streak_kind": summary["streak_kind"],
            "record_line": record_line(summary)}
