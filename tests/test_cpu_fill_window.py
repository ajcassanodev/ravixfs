"""Unit tests for the CPU fill window fix (app/cpu_picks.py, 2026-11-27.1).

The bug: generation_due() only fired on Thursdays from 9:00 AM ET until
the week's first kickoff. Week 12, 2026 opened with a Wednesday 8:00 PM
ET game (Thanksgiving week), so by Thursday 9 AM the window was already
closed and neither CPU member got picks.

The fix: the fill window runs from Tuesday 9:00 AM ET — when the pick
week opens — until the week's first kickoff, whatever day that game
lands. Covers: a normal Thursday-opener week, a Wednesday-opener
(Week 12 shape), a Sunday-opener week, no scheduled games, and an
end-to-end fill on a Tuesday poller run in a Wednesday-opener week.
Run with: venv/bin/python -m pytest tests/test_cpu_fill_window.py -q
"""
import os
import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import audit  # noqa: E402
import cpu_picks  # noqa: E402
import db  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEASON = 2026
ET = ZoneInfo("America/New_York")


def _con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    with open(ROOT / "schema.sql") as f:
        con.executescript(f.read())
    db._migrate(con)
    audit.ensure_table(con)
    con.commit()
    return con


def _game(con, week, away, home, kickoff_utc):
    con.execute(
        "INSERT INTO games (season, week, away_team, home_team, kickoff_utc)"
        " VALUES (?, ?, ?, ?, ?)",
        (SEASON, week, away, home, kickoff_utc))


def _et(year, month, day, hour=9, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=ET)


class FillWindowTest(unittest.TestCase):
    def setUp(self):
        # run_cpu_picks is staging-gated on RAVIXFS_DB.
        self._env = mock.patch.dict(
            os.environ, {"RAVIXFS_DB": "sqlite:///tmp/staging-test.db"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.con = _con()

    def tearDown(self):
        self.con.close()

    # ---- Normal Thursday-opener week (Week 11 shape) ---------------

    def test_thursday_opener_due_from_tuesday(self):
        # First kickoff Thu Nov 19, 2026 8:20 PM ET.
        _game(self.con, 11, "NYJ", "NE", "2026-11-20T01:20:00+00:00")
        self.con.commit()
        for when in (_et(2026, 11, 17, 9, 0),    # Tue 9:00 AM ET (window opens)
                     _et(2026, 11, 18, 12, 0),   # Wed noon
                     _et(2026, 11, 19, 9, 0),    # Thu 9:00 AM ET
                     _et(2026, 11, 19, 20, 19)):  # Thu 8:19 PM ET, pre-kickoff
            self.assertTrue(
                cpu_picks.generation_due(self.con, SEASON, 11, when),
                f"should be due at {when}")

    def test_thursday_opener_not_due_outside_window(self):
        _game(self.con, 11, "NYJ", "NE", "2026-11-20T01:20:00+00:00")
        self.con.commit()
        for when in (_et(2026, 11, 16, 9, 0),    # Mon (week not open yet)
                     _et(2026, 11, 17, 8, 59),   # Tue 8:59 AM ET (just early)
                     _et(2026, 11, 19, 20, 20),  # Thu 8:20 PM ET (kickoff)
                     _et(2026, 11, 20, 9, 0),    # Fri (games underway)
                     _et(2026, 11, 22, 13, 0)):  # Sun
            self.assertFalse(
                cpu_picks.generation_due(self.con, SEASON, 11, when),
                f"should NOT be due at {when}")

    # ---- Wednesday-opener week (Week 12 shape — the bug) -----------

    def test_wednesday_opener_due_tuesday_through_kickoff(self):
        # First kickoff Wed Nov 25, 2026 8:00 PM ET.
        _game(self.con, 12, "GB", "LAR", "2026-11-26T01:00:00+00:00")
        self.con.commit()
        for when in (_et(2026, 11, 24, 9, 0),    # Tue 9:00 AM ET
                     _et(2026, 11, 24, 12, 0),   # Tue noon
                     _et(2026, 11, 25, 12, 0),   # Wed noon
                     _et(2026, 11, 25, 19, 59)):  # Wed 7:59 PM ET
            self.assertTrue(
                cpu_picks.generation_due(self.con, SEASON, 12, when),
                f"should be due at {when}")

    def test_wednesday_opener_not_due_thursday(self):
        # The regression: under the old Thursday-9 AM rule this week
        # never filled, because Thursday 9 AM is after the kickoff.
        _game(self.con, 12, "GB", "LAR", "2026-11-26T01:00:00+00:00")
        self.con.commit()
        for when in (_et(2026, 11, 23, 9, 0),    # Mon
                     _et(2026, 11, 24, 8, 59),   # Tue 8:59 AM ET
                     _et(2026, 11, 25, 20, 0),   # Wed 8:00 PM ET (kickoff)
                     _et(2026, 11, 26, 9, 0),    # Thu 9:00 AM ET (old window)
                     _et(2026, 11, 27, 9, 0)):   # Fri
            self.assertFalse(
                cpu_picks.generation_due(self.con, SEASON, 12, when),
                f"should NOT be due at {when}")

    # ---- Sunday-opener week (Week 18 shape) ------------------------

    def test_sunday_opener_due_from_tuesday(self):
        # First kickoff Sun Jan 3, 2027 1:00 PM ET (no Thursday game).
        _game(self.con, 18, "GB", "MIN", "2027-01-03T18:00:00+00:00")
        self.con.commit()
        self.assertTrue(cpu_picks.generation_due(
            self.con, SEASON, 18, _et(2026, 12, 29, 9, 0)))
        self.assertTrue(cpu_picks.generation_due(
            self.con, SEASON, 18, _et(2027, 1, 3, 12, 59)))
        self.assertFalse(cpu_picks.generation_due(
            self.con, SEASON, 18, _et(2026, 12, 28, 9, 0)))
        self.assertFalse(cpu_picks.generation_due(
            self.con, SEASON, 18, _et(2027, 1, 3, 13, 0)))

    # ---- No scheduled games ----------------------------------------

    def test_no_games_no_window(self):
        self.assertFalse(cpu_picks.generation_due(
            self.con, SEASON, 12, _et(2026, 11, 24, 9, 0)))
        self.assertFalse(cpu_picks.generation_due(
            self.con, SEASON, 12, _et(2026, 11, 26, 9, 0)))

    # ---- End-to-end fill on a Tuesday run (Week 12 shape) ----------

    def _seed_week12(self):
        # Week 11 closes Mon Nov 23 8:15 PM ET; Week 12 opens Wed
        # Nov 25 8:00 PM ET and closes Mon Nov 30 8:15 PM ET.
        _game(self.con, 11, "BUF", "HOU", "2026-11-24T01:15:00+00:00")
        _game(self.con, 12, "GB", "LAR", "2026-11-26T01:00:00+00:00")
        _game(self.con, 12, "KC", "DAL", "2026-11-26T21:30:00+00:00")
        _game(self.con, 12, "PHI", "SF", "2026-11-29T18:00:00+00:00")
        _game(self.con, 12, "CAR", "TB", "2026-12-01T01:15:00+00:00")
        players = [("p1", "Alpha One", "GB", 8),
                   ("p2", "Bravo Two", "LAR", 7),
                   ("p3", "Charlie Three", "KC", 6),
                   ("p4", "Delta Four", "DAL", 5),
                   ("p5", "Echo Five", "PHI", 4),
                   ("p6", "Foxtrot Six", "SF", 3)]
        for pid, name, team, tkl in players:
            self.con.execute(
                "INSERT INTO players (player_id, name, team, position,"
                " position_group, status) VALUES (?, ?, ?, 'LB', 'LB', 'ACT')",
                (pid, name, team))
            self.con.execute(
                "INSERT INTO weekly_stats (player_id, season, week, tackles,"
                " sacks, interceptions, forced_fumbles, fumble_recoveries,"
                " safeties, def_tds) VALUES (?, ?, 11, ?, 0, 0, 0, 0, 0, 0)",
                (pid, SEASON, tkl))
        self.con.commit()

    def test_fill_runs_tuesday_in_wednesday_opener_week(self):
        self._seed_week12()
        # Tuesday Nov 24, 9:00 AM ET — the pick week has opened, the
        # first game (Wed 8 PM) has not kicked off.
        result = cpu_picks.run_cpu_picks(
            self.con, SEASON, _et(2026, 11, 24, 9, 0))
        self.assertIn("week 12", result)
        for name in ("CPU Random", "CPU Smart"):
            mid = self.con.execute(
                "SELECT id FROM members WHERE name = ?", (name,)).fetchone()["id"]
            have = self.con.execute(
                "SELECT COUNT(*) AS n FROM weekly_picks WHERE member_id = ?"
                " AND season = ? AND week = 12", (mid, SEASON)).fetchone()["n"]
            self.assertEqual(have, 5, f"{name} should have 5 picks")
        # Idempotent: a second run the same morning adds nothing.
        cpu_picks.run_cpu_picks(self.con, SEASON, _et(2026, 11, 24, 9, 5))
        for name in ("CPU Random", "CPU Smart"):
            mid = self.con.execute(
                "SELECT id FROM members WHERE name = ?", (name,)).fetchone()["id"]
            have = self.con.execute(
                "SELECT COUNT(*) AS n FROM weekly_picks WHERE member_id = ?"
                " AND season = ? AND week = 12", (mid, SEASON)).fetchone()["n"]
            self.assertEqual(have, 5, f"{name} should still have 5 picks")


if __name__ == "__main__":
    unittest.main()
