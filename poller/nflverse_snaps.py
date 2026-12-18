"""nflverse snap counts -> player_snaps (Adam, Dec 18, 2026).

Free CC-BY data, one small csv.gz per season, no key, no API budget.
Matched to our pool by normalized name + team. Refresh at most daily;
failures never break the poll.
"""
import csv
import gzip
import io
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

URL = ("https://github.com/nflverse/nflverse-data/releases/download/"
       "snap_counts/snap_counts_{season}.csv.gz")
REFRESH_EVERY = timedelta(hours=12)
_SUFFIX = re.compile(r"\b(jr|sr|ii|iii|iv|v)\.?$")


def ensure_tables(con):
    con.execute(
        "CREATE TABLE IF NOT EXISTS player_snaps ("
        "season INTEGER NOT NULL, week INTEGER NOT NULL, "
        "player_id TEXT NOT NULL, defense_snaps REAL, defense_pct REAL, "
        "PRIMARY KEY (season, week, player_id))")
    con.execute(
        "CREATE TABLE IF NOT EXISTS telegram_state ("
        "key TEXT PRIMARY KEY, value TEXT)")


def _norm(name):
    n = re.sub(r"[^a-z ]", "", str(name or "").lower()).strip()
    n = _SUFFIX.sub("", n).strip()
    return re.sub(r"\s+", " ", n)


def refresh_snaps(con, season, force=False):
    ensure_tables(con)
    row = con.execute(
        "SELECT value FROM telegram_state WHERE key='snaps_updated_at'"
    ).fetchone()
    now = datetime.now(timezone.utc)
    if row and not force:
        try:
            last = datetime.fromisoformat(row[0])
            if now - last < REFRESH_EVERY:
                return 0
        except ValueError:
            pass
    req = urllib.request.Request(URL.format(season=season), headers={
        "User-Agent": "ravixfs-live/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = gzip.decompress(resp.read()).decode("utf-8")
    pool = {}
    for r in con.execute("SELECT player_id, name, team FROM players"):
        pool.setdefault((_norm(r[1]), r[2]), r[0])
        pool.setdefault((_norm(r[1]), None), r[0])
    stored = matched = 0
    for rec in csv.DictReader(io.StringIO(raw)):
        if rec.get("game_type") != "REG":
            continue
        pid = pool.get((_norm(rec["player"]), rec["team"])) or \
            pool.get((_norm(rec["player"]), None))
        if not pid:
            continue
        matched += 1
        con.execute(
            "INSERT OR REPLACE INTO player_snaps VALUES (?,?,?,?,?)",
            (season, int(rec["week"]), pid,
             float(rec["defense_snaps"] or 0),
             float(rec["defense_pct"] or 0)))
        stored += 1
    con.execute(
        "INSERT OR REPLACE INTO telegram_state VALUES "
        "('snaps_updated_at', ?)", (now.isoformat(),))
    con.commit()
    return stored
