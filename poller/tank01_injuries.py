"""Tank01 injury designations -> player_injuries (Adam, Dec 16, 2026).

One getNFLInjuriesByDate call per refresh, at most every 6 hours,
counted in tank01_usage against the same 950/month guard as live
scoring (December usage was 508/1,000 on Dec 16, so this is cheap).
Designations stored per player; the Telegram injury alerts read them.
Safe no-op without a key or past budget; failures never break the poll.
"""
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
try:
    from poller import tank01_live as _tl
except ImportError:
    import tank01_live as _tl

REFRESH_EVERY = timedelta(hours=6)


def ensure_tables(con):
    con.execute(
        "CREATE TABLE IF NOT EXISTS player_injuries ("
        "player_id TEXT PRIMARY KEY, designation TEXT NOT NULL, "
        "detail TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_state ("
        "key TEXT PRIMARY KEY, value TEXT)")


def _fetch_injuries(date_yyyymmdd: str, key: str):
    url = (f"https://{_tl.API_HOST}/getNFLInjuriesByDate"
           f"?date={date_yyyymmdd}")
    req = urllib.request.Request(url, headers={
        "x-rapidapi-key": key,
        "x-rapidapi-host": _tl.API_HOST,
        "User-Agent": "ravixfs-live/1.0",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return _tl._unwrap(json.loads(resp.read().decode("utf-8")))


def _canonical(desig):
    """Map Tank01 designation variants to questionable/doubtful/out.

    Returns None for statuses the badges/alerts do not act on
    (practice participation, probable, ...), so only actionable
    designations are stored. IR counts as out.
    """
    d = str(desig or "").strip().lower()
    if d in ("q", "questionable") or d.startswith("questionable"):
        return "questionable"
    if d in ("d", "doubtful") or d.startswith("doubtful"):
        return "doubtful"
    if d in ("o", "out", "ir", "injured reserve") or d.startswith("out"):
        return "out"
    return None


def _rows(payload):
    """Normalize Tank01's injury payload to (name, designation, detail).

    Shape varies by endpoint version; accept a list, or a dict whose
    values are lists/dicts. Field names seen in Tank01 docs:
    playerName/longName, injuryStatus/designation, description.
    """
    items = []
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for v in payload.values():
            if isinstance(v, list):
                items.extend(v)
            elif isinstance(v, dict):
                items.append(v)
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = (it.get("playerName") or it.get("longName")
                or it.get("name") or "")
        desig = (it.get("injuryStatus") or it.get("designation")
                 or it.get("status") or "")
        detail = (it.get("description") or it.get("injury")
                  or it.get("detail") or "")
        canon = _canonical(desig)
        if name and canon:
            out.append((str(name), canon, str(detail)))
    return out


def run_injuries(con, now=None) -> str:
    now = now or datetime.now(timezone.utc)
    ensure_tables(con)
    row = con.execute(
        "SELECT value FROM telegram_state WHERE key = 'injuries_at'"
    ).fetchone()
    if row and row["value"]:
        try:
            last = datetime.fromisoformat(row["value"])
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if now - last < REFRESH_EVERY:
                return "tank01 injuries: fresh, skipping"
        except ValueError:
            pass
    key = os.environ.get("TANK01_API_KEY", "").strip()
    if not key:
        return "tank01 injuries: no API key, skipping"
    month = _tl._month_key(now)
    if not _tl._budget_ok(con, month):
        return "tank01 injuries: monthly budget reached, skipping"
    payload = _fetch_injuries(now.strftime("%Y%m%d"), key)
    _tl._record_calls(con, month, 1)
    rows = _rows(payload)
    if rows:
        # Replace, don't accumulate: a player who comes off the report
        # must lose his badge/alert. Keep old rows only if the payload
        # parsed to nothing (bad shape), rather than wiping on a glitch.
        con.execute("DELETE FROM player_injuries")
    index = _tl._player_index(con)
    n = 0
    for name, desig, detail in rows:
        cands = index.get(_tl._norm(name)) or []
        if len(cands) != 1:
            continue
        pid = cands[0][0]
        con.execute(
            "INSERT INTO player_injuries (player_id, designation, "
            "detail, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(player_id) DO UPDATE SET "
            "designation = excluded.designation, "
            "detail = excluded.detail, "
            "updated_at = excluded.updated_at",
            (pid, desig, detail, now.isoformat()))
        n += 1
    con.execute(
        "INSERT INTO telegram_state (key, value) VALUES ('injuries_at', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (now.isoformat(),))
    con.commit()
    return f"tank01 injuries: {n} designation(s) stored"
