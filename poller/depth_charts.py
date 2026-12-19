"""Tank01 depth charts -> depth_chart table (Adam, Dec 19, 2026).

One getNFLDepthCharts call per refresh, at most daily, counted
against the same Tank01 budget guard. Defensive groups only.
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

REFRESH_EVERY = timedelta(hours=24)
GROUPS = ("DL", "LB", "DB")


def ensure_tables(con):
    con.execute(
        "CREATE TABLE IF NOT EXISTS depth_chart ("
        "team TEXT NOT NULL, position_group TEXT NOT NULL, "
        "slot TEXT NOT NULL, player_name TEXT NOT NULL, "
        "tank01_id TEXT, updated_at TEXT NOT NULL, "
        "PRIMARY KEY (team, position_group, slot))")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_state ("
        "key TEXT PRIMARY KEY, value TEXT)")


def refresh_depth(con, force=False):
    ensure_tables(con)
    row = con.execute(
        "SELECT value FROM telegram_state WHERE key='depth_updated_at'"
    ).fetchone()
    now = datetime.now(timezone.utc)
    if row and not force:
        try:
            if now - datetime.fromisoformat(row[0]) < REFRESH_EVERY:
                return 0
        except ValueError:
            pass
    key = os.environ.get("TANK01_API_KEY", "").strip()
    if not key:
        return 0
    req = urllib.request.Request(
        f"https://{_tl.API_HOST}/getNFLDepthCharts",
        headers={"x-rapidapi-key": key, "x-rapidapi-host": _tl.API_HOST,
                 "User-Agent": "ravixfs-live/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    body = data.get("body", data) if isinstance(data, dict) else data
    stored = 0
    con.execute("DELETE FROM depth_chart")
    for entry in body or []:
        team = (entry.get("teamAbv") or entry.get("team") or
                entry.get("teamID") or "")
        chart = entry.get("depthChart") or {}
        for group in GROUPS:
            for item in chart.get(group) or []:
                con.execute(
                    "INSERT OR REPLACE INTO depth_chart VALUES "
                    "(?,?,?,?,?,?)",
                    (team, group, item.get("depthPosition", ""),
                     item.get("longName", ""), item.get("playerID"),
                     now.isoformat()))
                stored += 1
    con.execute(
        "INSERT OR REPLACE INTO telegram_state VALUES "
        "('depth_updated_at', ?)", (now.isoformat(),))
    con.commit()
    return stored
