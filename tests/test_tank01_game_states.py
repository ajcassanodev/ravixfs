"""Unit tests for the Tank01 game-state feed (2026-12-09).

ESPN's scoreboard returns HTTP 403 from the server (IP block), so the
live feed comes from Tank01 instead: the poller stores each box score's
game state in game_states, and gamestate.fetch_states serves those rows
when ESPN comes back empty. Mapping verified against the real snapshots
stored during the Bills @ Rams trial (Oct 12, 2026).

Run with: python3 tests/test_tank01_game_states.py
"""
import json
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "poller"))
from app import gamestate  # noqa: E402
import tank01_live as tl  # noqa: E402

SEASON = 2026
WEEK = 14
GAME_ID = "20261210_MIN@NE"
NOW = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)


def _live_box(**over):
    box = {"gameStatus": "Live - In Progress", "gameStatusCode": "1",
           "currentPeriod": 2, "gameClock": "9:33", "playerStats": {}}
    box.update(over)
    return box


class TestTank01GameStateMapping(unittest.TestCase):
    def test_live_code_maps_to_in_with_quarter_and_clock(self):
        self.assertEqual(
            gamestate.tank01_game_state(_live_box()),
            ("in", "", 2, "9:33"))

    def test_completed_code_maps_to_post(self):
        self.assertEqual(
            gamestate.tank01_game_state(_live_box(
                gameStatus="Completed", gameStatusCode="2",
                currentPeriod=4, gameClock="0:00")),
            ("post", "Final", 0, ""))

    def test_scheduled_code_maps_to_pre(self):
        self.assertEqual(
            gamestate.tank01_game_state(_live_box(
                gameStatus="Scheduled", gameStatusCode="0",
                currentPeriod=0, gameClock="")),
            ("pre", "", 0, ""))

    def test_string_fallback_when_code_missing(self):
        self.assertEqual(
            gamestate.tank01_game_state(
                {"gameStatus": "Completed", "currentPeriod": 4}),
            ("post", "Final", 0, ""))
        self.assertEqual(
            gamestate.tank01_game_state(
                {"gameStatus": "Live - In Progress",
                 "currentPeriod": 3, "gameClock": "4:05"}),
            ("in", "", 3, "4:05"))
        self.assertEqual(
            gamestate.tank01_game_state({"gameStatus": "Final"}),
            ("post", "Final", 0, ""))

    def test_code_wins_over_string(self):
        # Code is the stable half; a "Completed" string with code "1"
        # (never observed) still counts as in progress.
        self.assertEqual(
            gamestate.tank01_game_state(_live_box(
                gameStatus="Completed", gameStatusCode="1")),
            ("in", "", 2, "9:33"))

    def test_halftime_clock_goes_in_detail(self):
        self.assertEqual(
            gamestate.tank01_game_state(_live_box(gameClock="Halftime")),
            ("in", "Halftime", 2, ""))

    def test_unknown_status_defaults_to_in(self):
        # The poller only fetches inside the live window, so a fetch
        # that succeeded means the game has started.
        self.assertEqual(
            gamestate.tank01_game_state(
                {"gameStatus": "Something New", "currentPeriod": 4,
                 "gameClock": "0:47"}),
            ("in", "", 4, "0:47"))
        self.assertEqual(gamestate.tank01_game_state({}),
                         ("in", "", 0, ""))

    def test_int_code_and_period(self):
        self.assertEqual(
            gamestate.tank01_game_state(
                {"gameStatusCode": 1, "currentPeriod": "2",
                 "gameClock": "9:33"}),
            ("in", "", 2, "9:33"))

    def test_live_label_quarter_clock_and_ot(self):
        self.assertEqual(
            gamestate.live_label(
                {"state": "in", "detail": "", "period": 2,
                 "clock": "9:33"}),
            "Q2 · 9:33")
        self.assertEqual(
            gamestate.live_label(
                {"state": "in", "detail": "", "period": 5,
                 "clock": "7:12"}),
            "OT · 7:12")
        self.assertEqual(
            gamestate.live_label(
                {"state": "in", "detail": "Halftime", "period": 2,
                 "clock": ""}),
            "Halftime")


class TestGameStatesUpsert(unittest.TestCase):
    def _con(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute(
            "CREATE TABLE players (player_id TEXT, name TEXT, team TEXT)")
        con.execute(
            "CREATE TABLE scoring_config (stat_key TEXT, points REAL)")
        return con

    def test_poll_games_writes_game_state(self):
        con = self._con()
        with mock.patch.object(tl, "_fetch_boxscore",
                               return_value=_live_box()):
            n_calls, n_players, n_skipped = tl._poll_games(
                con, [(SEASON, WEEK, GAME_ID)], "key", NOW)
        self.assertEqual((n_calls, n_players, n_skipped), (1, 0, 0))
        row = con.execute("SELECT * FROM game_states").fetchone()
        self.assertEqual(
            (row["season"], row["week"], row["game_id"],
             row["away_team"], row["home_team"], row["state"],
             row["detail"], row["period"], row["clock"]),
            (SEASON, WEEK, GAME_ID, "MIN", "NE", "in", "", 2, "9:33"))

    def test_second_poll_overwrites_never_duplicates(self):
        con = self._con()
        with mock.patch.object(tl, "_fetch_boxscore",
                               return_value=_live_box()):
            tl._poll_games(con, [(SEASON, WEEK, GAME_ID)], "key", NOW)
        with mock.patch.object(
                tl, "_fetch_boxscore",
                return_value=_live_box(
                    gameStatus="Completed", gameStatusCode="2",
                    currentPeriod=4, gameClock="0:00")):
            tl._poll_games(con, [(SEASON, WEEK, GAME_ID)], "key", NOW)
        rows = con.execute("SELECT * FROM game_states").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["state"], rows[0]["detail"]),
                         ("post", "Final"))

    def test_fetch_error_writes_no_state(self):
        con = self._con()
        with mock.patch.object(tl, "_fetch_boxscore",
                               return_value={"error": "Game hasn't started yet"}):
            n_calls, _, _ = tl._poll_games(
                con, [(SEASON, WEEK, GAME_ID)], "key", NOW)
        # The API call happened (so it counts), but an error payload
        # writes no game state.
        self.assertEqual(n_calls, 1)
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM game_states").fetchone()[0], 0)


class TestFetchStatesDbFallback(unittest.TestCase):
    def setUp(self):
        gamestate._cache.clear()
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        tl._ensure_tables(self.con)
        # DB stores Sleeper abbreviations (WAS/LA); ESPN keys are WSH/LAR.
        self.con.execute(
            "INSERT INTO game_states VALUES (2026, 14, '20261210_WAS@LA', "
            "'WAS', 'LA', 'in', '', 2, '9:33', 'x')")
        self.con.commit()

    def tearDown(self):
        gamestate._cache.clear()
        self.con.close()

    def test_db_states_served_when_espn_down(self):
        with mock.patch("urllib.request.urlopen",
                        side_effect=Exception("403")):
            states = gamestate.fetch_states(14, self.con)
        self.assertEqual(
            states["WSH"],
            {"state": "in", "detail": "", "period": 2, "clock": "9:33"})
        self.assertEqual(states["LAR"], states["WSH"])

    def test_no_con_and_espn_down_returns_empty(self):
        with mock.patch("urllib.request.urlopen",
                        side_effect=Exception("403")):
            self.assertEqual(gamestate.fetch_states(14), {})

    def test_empty_db_and_espn_down_returns_empty(self):
        self.con.execute("DELETE FROM game_states")
        with mock.patch("urllib.request.urlopen",
                        side_effect=Exception("403")):
            self.assertEqual(gamestate.fetch_states(14, self.con), {})

    def test_missing_table_and_espn_down_returns_empty(self):
        self.con.execute("DROP TABLE game_states")
        with mock.patch("urllib.request.urlopen",
                        side_effect=Exception("403")):
            self.assertEqual(gamestate.fetch_states(14, self.con), {})

    def test_future_kickoff_post_row_served_as_pre(self):
        # Week 15 picks showed "Final" before Thursday kickoff
        # (Dec 16, 2026): a stale "post" row for a game that has
        # not kicked off must be served as "pre".
        self.con.execute(
            "CREATE TABLE games (season INTEGER, week INTEGER, "
            "away_team TEXT, home_team TEXT, kickoff_utc TEXT)")
        self.con.execute(
            "INSERT INTO games VALUES (2026, 15, 'SF', 'LAC', "
            "'2099-12-18T01:15:00+00:00')")
        self.con.execute(
            "INSERT INTO game_states VALUES (2026, 15, '20991217_SF@LAC', "
            "'SF', 'LAC', 'post', 'Final', 0, '', 'x')")
        self.con.commit()
        with mock.patch("urllib.request.urlopen",
                        side_effect=Exception("403")):
            states = gamestate.fetch_states(15, self.con)
        self.assertEqual(states["SF"]["state"], "pre")
        self.assertEqual(states["LAC"]["state"], "pre")

    def test_espn_wins_when_it_has_data(self):
        payload = {"events": [{"competitions": [{
            "status": {"type": {"state": "in", "shortDetail": "Q3 - 1:05"},
                       "period": 3, "displayClock": "1:05"},
            "competitors": [{"team": {"abbreviation": "WSH"}},
                            {"team": {"abbreviation": "LAR"}}]}]}]}
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        with mock.patch("urllib.request.urlopen", return_value=resp):
            states = gamestate.fetch_states(14, self.con)
        # ESPN's Q3/1:05 wins over the DB row's Q2/9:33.
        self.assertEqual(
            states["WSH"],
            {"state": "in", "detail": "Q3 - 1:05", "period": 3,
             "clock": "1:05"})


class TestMarkFinalGames(unittest.TestCase):
    def _con(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute(
            "CREATE TABLE games (season INTEGER, week INTEGER, "
            "home_team TEXT, away_team TEXT, kickoff_utc TEXT)")
        tl._ensure_tables(con)
        return con

    def _add_game(self, con, away, home, kickoff):
        con.execute(
            "INSERT INTO games VALUES (?, ?, ?, ?, ?)",
            (SEASON, WEEK, home, away, kickoff.isoformat()))

    def _add_state(self, con, game_id, away, home, state):
        con.execute(
            "INSERT INTO game_states VALUES (?, ?, ?, ?, ?, ?, '', 0, '', 'x')",
            (SEASON, WEEK, game_id, away, home, state))

    def test_post_transition(self):
        con = self._con()
        now = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
        past = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
        recent = datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)
        future = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
        self._add_game(con, "MIN", "NE", past)
        self._add_game(con, "BUF", "KC", recent)
        self._add_game(con, "DAL", "PHI", past)
        self._add_game(con, "SEA", "SF", past)
        self._add_game(con, "GB", "CHI", future)
        self._add_state(con, "20261210_MIN@NE", "MIN", "NE", "in")
        self._add_state(con, "20261210_BUF@KC", "BUF", "KC", "in")
        self._add_state(con, "20261210_SEA@SF", "SEA", "SF", "pre")
        con.commit()
        n = tl._mark_final_games(con, now)
        self.assertEqual(n, 1)  # MIN@NE (was in); DAL@PHI has no row
        got = {r["game_id"]: r["state"] for r in con.execute(
            "SELECT game_id, state FROM game_states")}
        self.assertEqual(got["20261210_MIN@NE"], "post")
        self.assertEqual(got["20261210_BUF@KC"], "in")
        # No state row: stays unlabeled, dashboard shows kickoff time
        # rather than a false "Final" (guard added Dec 12, 2026).
        self.assertNotIn("20261210_DAL@PHI", got)
        self.assertEqual(got["20261210_SEA@SF"], "pre")
        self.assertNotIn("20261211_GB@CHI", got)
        # Second run is a no-op: nothing newly marked final.
        self.assertEqual(tl._mark_final_games(con, now), 0)

    def test_naive_kickoff_no_row_not_marked_final(self):
        # Regression for Thu Dec 10, 2026: if kickoff_utc is stored as
        # naive ET wall time it parses as UTC, putting kickoff 5h
        # early, so a 1:00 PM ET Sunday game looks 4.5h+ past by
        # 12:45 PM ET — before it starts. With no state row (the
        # poller never saw it live) it must not be stamped "Final".
        con = self._con()
        now = datetime(2026, 12, 13, 17, 45, tzinfo=timezone.utc)
        con.execute(
            "INSERT INTO games VALUES (?, ?, ?, ?, ?)",
            (SEASON, WEEK, "KC", "CIN", "2026-12-13T13:00:00"))
        con.commit()
        self.assertEqual(tl._mark_final_games(con, now), 0)
        got = [r["game_id"] for r in con.execute(
            "SELECT game_id FROM game_states")]
        self.assertEqual(got, [])

    def test_run_live_marks_finals_even_without_api_key(self):
        con = self._con()
        now = datetime(2026, 12, 11, 0, 0, tzinfo=timezone.utc)
        past = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
        self._add_game(con, "MIN", "NE", past)
        self._add_state(con, "20261210_MIN@NE", "MIN", "NE", "in")
        con.commit()
        env = {k: v for k, v in os.environ.items()
               if k != "TANK01_API_KEY"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("tank01_live.datetime") as mock_dt:
                mock_dt.now.return_value = now
                mock_dt.fromisoformat = datetime.fromisoformat
                result = tl.run_live(con)
        self.assertEqual(result, "tank01 live: no API key, skipping")
        row = con.execute(
            "SELECT state FROM game_states "
            "WHERE game_id = '20261210_MIN@NE'").fetchone()
        self.assertEqual(row["state"], "post")


if __name__ == "__main__":
    unittest.main()
