"""Unit tests for the sub liveness check (2026-12-04).

_sub_game_live: (is_live, clock_label) for a player's game. The ESPN
feed wins when it has the game; otherwise it falls back to the
kickoff window (started, less than 4 hours ago).

Regression: in Week 12 the dashboard SUB button never appeared,
because can_sub required the feed-based status == "live" while the
feed was empty all week. The button now uses this helper — the same
liveness the sub validation already uses — so an empty feed no longer
hides it mid-game. Run with: python3 tests/test_sub_game_live.py
"""
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import main as main_mod  # noqa: E402

SEASON = 2026
WEEK = 13


def _con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE players (player_id TEXT, name TEXT, "
                "team TEXT, status TEXT, position TEXT, "
                "position_group TEXT)")
    con.execute("CREATE TABLE games (season INTEGER, week INTEGER, "
                "home_team TEXT, away_team TEXT, kickoff_utc TEXT)")
    con.execute("INSERT INTO players VALUES ('P1', 'Kyler Gordon', "
                "'CHI', 'ACT', 'CB', 'DB')")
    con.execute("INSERT INTO players VALUES ('P2', 'David Bailey', "
                "'NYJ', 'ACT', 'OLB', 'LB')")
    con.commit()
    return con


def _kickoff(con, team, when):
    home, away = ("JAX", team) if team == "CHI" else (team, "KC")
    con.execute(
        "INSERT INTO games VALUES (?, ?, ?, ?, ?)",
        (SEASON, WEEK, home, away, when.isoformat()))
    con.commit()


def _prow(con, pid="P1"):
    return con.execute(
        "SELECT * FROM players WHERE player_id = ?", (pid,)).fetchone()


def _game(state, detail="", period=0, clock=""):
    return {"state": state, "detail": detail, "period": period,
            "clock": clock}


class TestSubGameLive(unittest.TestCase):
    def test_empty_feed_kickoff_one_hour_ago_is_live(self):
        # The Week 12 regression: feed empty, game underway.
        con = _con()
        _kickoff(con, "CHI", datetime.now(timezone.utc) - timedelta(hours=1))
        live, label = main_mod._sub_game_live(con, _prow(con), SEASON,
                                              WEEK, {})
        self.assertTrue(live)
        self.assertIsNone(label)

    def test_empty_feed_kickoff_five_hours_ago_is_not_live(self):
        con = _con()
        _kickoff(con, "CHI", datetime.now(timezone.utc) - timedelta(hours=5))
        live, _ = main_mod._sub_game_live(con, _prow(con), SEASON, WEEK, {})
        self.assertFalse(live)

    def test_empty_feed_future_kickoff_is_not_live(self):
        con = _con()
        _kickoff(con, "CHI", datetime.now(timezone.utc) + timedelta(hours=2))
        live, _ = main_mod._sub_game_live(con, _prow(con), SEASON, WEEK, {})
        self.assertFalse(live)

    def test_empty_feed_no_game_is_not_live(self):
        # Real bye (NYJ in Week 13): no game row at all.
        con = _con()
        live, _ = main_mod._sub_game_live(con, _prow(con, "P2"), SEASON,
                                          WEEK, {})
        self.assertFalse(live)

    def test_feed_in_progress_is_live_with_clock(self):
        con = _con()
        _kickoff(con, "CHI", datetime.now(timezone.utc) - timedelta(hours=1))
        states = {"CHI": _game("in", "Q2 9:33", period=2, clock="9:33")}
        live, label = main_mod._sub_game_live(con, _prow(con), SEASON,
                                              WEEK, states)
        self.assertTrue(live)
        self.assertEqual(label, "Q2 · 9:33")

    def test_feed_pre_game_is_not_live(self):
        con = _con()
        _kickoff(con, "CHI", datetime.now(timezone.utc) + timedelta(hours=2))
        states = {"CHI": _game("pre", "Sun 1:00 PM")}
        live, _ = main_mod._sub_game_live(con, _prow(con), SEASON, WEEK,
                                          states)
        self.assertFalse(live)

    def test_feed_final_is_not_live(self):
        con = _con()
        _kickoff(con, "CHI", datetime.now(timezone.utc) - timedelta(hours=5))
        states = {"CHI": _game("post", "Final")}
        live, _ = main_mod._sub_game_live(con, _prow(con), SEASON, WEEK,
                                          states)
        self.assertFalse(live)


if __name__ == "__main__":
    unittest.main()
