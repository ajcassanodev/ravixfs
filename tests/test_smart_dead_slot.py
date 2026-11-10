"""Unit tests for the Week 10 CPU Smart improvements (app/cpu_picks.py).

Covers: the recency guard (stale players never enter Smart's pool at
the Thursday fill or as re-pick candidates) and the dead-slot live sub
(a live pick still on 0 points at/after halftime is treated as having
0 projected remaining, so a same-window live replacement whose
remaining clears the 1.0 margin takes the slot). Run with:
    python3 tests/test_smart_dead_slot.py
"""
import os
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import audit  # noqa: E402
import cpu_picks  # noqa: E402
import db  # noqa: E402
import gamestate  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEASON = 2026
FUTURE_KO = "2030-11-12T20:15:00+00:00"  # far future: games never started
ET = ZoneInfo("America/New_York")
# Sunday Week 10, 3:00 PM ET: the 1:00 PM games are mid-3rd-quarter.
NOW_ET = datetime(2026, 11, 8, 15, 0, tzinfo=ET)
KO_1PM = "2026-11-08T18:00:00+00:00"    # Sunday 1:00 PM ET
KO_425PM = "2026-11-08T21:25:00+00:00"  # Sunday 4:25 PM ET


def _con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    with open(ROOT / "schema.sql") as f:
        con.executescript(f.read())
    db._migrate(con)
    audit.ensure_table(con)
    con.commit()
    return con


def _stats(**kw):
    d = {k: 0 for k in
         ("tackles", "sacks", "interceptions", "forced_fumbles",
          "fumble_recoveries", "safeties", "def_tds")}
    d.update(kw)
    return d


def _set_stats(con, pid, week, stats):
    con.execute(
        "INSERT OR REPLACE INTO weekly_stats (player_id, season, week, tackles, "
        "sacks, interceptions, forced_fumbles, fumble_recoveries, safeties, def_tds) "
        "VALUES (?,?,?, ?,?,?,?,?,?,?)",
        (pid, SEASON, week, stats["tackles"], stats["sacks"],
         stats["interceptions"], stats["forced_fumbles"],
         stats["fumble_recoveries"], stats["safeties"], stats["def_tds"]))


def _set_live_stats(con, pid, week, stats):
    con.execute(
        "INSERT OR REPLACE INTO live_stats (player_id, season, week, tackles, "
        "sacks, interceptions, forced_fumbles, fumble_recoveries, safeties, def_tds) "
        "VALUES (?,?,?, ?,?,?,?,?,?,?)",
        (pid, SEASON, week, stats["tackles"], stats["sacks"],
         stats["interceptions"], stats["forced_fumbles"],
         stats["fumble_recoveries"], stats["safeties"], stats["def_tds"]))


def _player(con, pid, name, team):
    con.execute(
        "INSERT INTO players (player_id, name, team, position, position_group, status) "
        "VALUES (?, ?, ?, 'LB', 'LB', 'ACT')", (pid, name, team))


def _pick(con, mid, pid, week):
    con.execute(
        "INSERT INTO weekly_picks (member_id, player_id, season, week, "
        "submitted_at, source, is_bonus) VALUES (?,?,?,?,'2026-11-08T12:00:00+00:00','manual',0)",
        (mid, pid, SEASON, week))


def _in_game(team, period, clock, detail=""):
    return {"state": "in", "detail": detail or f"Q{period}",
            "period": period, "clock": clock}


class SmartDeadSlotTest(unittest.TestCase):
    def setUp(self):
        # run_smart_subs is staging-gated on RAVIXFS_DB.
        self._env = mock.patch.dict(
            os.environ, {"RAVIXFS_DB": "sqlite:///tmp/staging-test.db"})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.con = _con()
        self.con.execute(
            "INSERT INTO members (id, name, pick_token, is_test) VALUES "
            "(3, 'CPU Smart', 't-smart', 1)")
        self.con.commit()

    def tearDown(self):
        self.con.close()

    # ---- Part 1: recency guard -------------------------------------

    def test_is_stale_boundaries(self):
        # No recorded game: not stale (guard fires on evidence, never
        # on missing data).
        self.assertFalse(cpu_picks._is_stale(None, 9))
        # Played last week / single bye week (2 weeks back): fine.
        self.assertFalse(cpu_picks._is_stale(8, 9))
        self.assertFalse(cpu_picks._is_stale(7, 9))
        # Three weeks back: stale.
        self.assertTrue(cpu_picks._is_stale(6, 9))
        # The Hufanga shape: last played Week 5, filling Week 9.
        self.assertTrue(cpu_picks._is_stale(5, 9))

    def _seed_recency(self):
        con = self.con
        con.execute(
            "INSERT INTO games (season, week, away_team, home_team, kickoff_utc) VALUES "
            "(2026, 9, 'JAX', 'BAL', ?), (2026, 9, 'KC', 'DEN', ?)",
            (FUTURE_KO, FUTURE_KO))
        # STALE: best projection in the pool (3.5) but last played Week 5.
        _player(con, "STALE", "Stale Star", "JAX")
        for w in range(1, 6):
            _set_stats(con, "STALE", w, _stats(tackles=15, sacks=1))
        # BYE: last played Week 7 (bye in Week 8), proj 2.0.
        _player(con, "BYE", "Bye Player", "BAL")
        for w in range(1, 8):
            _set_stats(con, "BYE", w, _stats(tackles=10, sacks=0.5))
        # R1..R5: played every week through Week 8, proj 0.6.
        for i, team in enumerate(["JAX", "BAL", "KC", "DEN", "JAX"], start=1):
            pid = f"R{i}"
            _player(con, pid, f"Recent {i}", team)
            for w in range(1, 9):
                _set_stats(con, pid, w, _stats(tackles=6))
        con.commit()

    def test_last_game_weeks_unions_live_stats(self):
        self._seed_recency()
        _set_live_stats(self.con, "LIVE1", 9, _stats(tackles=3))
        got = cpu_picks._last_game_weeks(self.con, SEASON, 9)
        self.assertEqual(got["STALE"], 5)
        self.assertEqual(got["BYE"], 7)
        self.assertEqual(got["R1"], 8)
        # A live_stats row for the current week counts as this week's game.
        self.assertEqual(got["LIVE1"], 9)

    def test_smart_picks_excludes_stale_keeps_bye(self):
        self._seed_recency()
        picks = cpu_picks.smart_picks(self.con, SEASON, 9, n=5)
        # STALE has the highest projection (3.5) and would be first
        # without the guard; BYE (2.0, single bye week) stays in.
        self.assertEqual(len(picks), 5)
        self.assertNotIn("STALE", picks)
        self.assertIn("BYE", picks)

    def test_repick_choice_skips_stale_candidate(self):
        rows = [
            {"player_id": "STAR", "name": "Star", "adj_pts": 5.0,
             "proj_pts": 5.0, "status": "ACT", "opponent": "BAL"},
            {"player_id": "ALT", "name": "Alt", "adj_pts": 2.0,
             "proj_pts": 2.0, "status": "ACT", "opponent": "BAL"},
        ]
        now_utc = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
        # Without the stale set the best candidate wins.
        pid, edge, gated = cpu_picks._repick_choice(
            "OUT", "ACT", FUTURE_KO, 1.0, rows, {"OUT"},
            {"OUT", "STAR", "ALT"}, now_utc)
        self.assertEqual((pid, edge, gated), ("STAR", 4.0, True))
        # With STAR stale, the next-best candidate wins instead.
        pid, edge, gated = cpu_picks._repick_choice(
            "OUT", "ACT", FUTURE_KO, 1.0, rows, {"OUT"},
            {"OUT", "STAR", "ALT"}, now_utc, stale={"STAR"})
        self.assertEqual((pid, edge, gated), ("ALT", 1.0, True))

    # ---- Part 2: dead-slot live sub --------------------------------

    def _seed_live(self):
        """Week 10, Sunday 3 PM ET. OUT (JAX, 1 PM, proj 2.0) is
        Smart's live pick; REPL (KC, 1 PM, proj 3.0) is the only
        same-window live replacement; LATE1-4 (4:25 PM, proj 4.0)
        fill the rest of Smart's lineup and are too good to re-pick."""
        con = self.con
        con.execute(
            "INSERT INTO games (season, week, away_team, home_team, kickoff_utc) VALUES "
            "(2026, 10, 'JAX', 'BAL', ?), (2026, 10, 'KC', 'DEN', ?), "
            "(2026, 10, 'SF', 'LAR', ?)",
            (KO_1PM, KO_1PM, KO_425PM))
        _player(con, "OUT", "Out Pick", "JAX")
        _player(con, "REPL", "Replacement", "KC")
        for i, team in enumerate(["SF", "SF", "LAR", "LAR"], start=1):
            _player(con, f"LATE{i}", f"Late {i}", team)
        for w in range(1, 10):
            _set_stats(con, "OUT", w, _stats(tackles=10, sacks=0.5))
            _set_stats(con, "REPL", w, _stats(tackles=10, sacks=1))
            for i in range(1, 5):
                _set_stats(con, f"LATE{i}", w,
                           _stats(tackles=10, sacks=1.5))
        for pid in ["OUT", "LATE1", "LATE2", "LATE3", "LATE4"]:
            _pick(con, 3, pid, 10)
        con.commit()

    def _states_q3(self):
        # 1 PM games mid-3rd quarter (progress 0.583); no 4:25 PM state.
        st = {}
        for team in ("JAX", "BAL", "KC", "DEN"):
            st[team] = _in_game(team, 3, "10:00", "3rd Quarter")
        return st

    def _subs(self):
        return self.con.execute(
            "SELECT * FROM weekly_subs WHERE member_id = 3 AND season = 2026 "
            "AND week = 10").fetchall()

    def _decisions(self):
        return self.con.execute(
            "SELECT * FROM smart_decisions WHERE member_id = 3 AND season = 2026 "
            "AND week = 10").fetchall()

    def test_dead_slot_fires_after_halftime(self):
        self._seed_live()
        with mock.patch.object(gamestate, "fetch_states",
                               return_value=self._states_q3()):
            msg = cpu_picks.run_smart_subs(self.con, SEASON, NOW_ET)
        # OUT is on 0 with progress 0.583, so its remaining is treated
        # as 0; REPL's remaining is 3.0 * (1 - 0.583) = 1.25 >= 1.0.
        subs = self._subs()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["out_player_id"], "OUT")
        self.assertEqual(subs[0]["in_player_id"], "REPL")
        self.assertIn("dead slot", msg)
        dec = self._decisions()
        self.assertEqual(len(dec), 1)
        self.assertEqual(dec[0]["kind"], "sub")
        self.assertEqual(dec[0]["gated"], 1)
        self.assertAlmostEqual(dec[0]["edge"], 1.25, places=2)

    def test_dead_slot_fires_at_halftime(self):
        self._seed_live()
        states = {t: {"state": "in", "detail": "Halftime", "period": 2,
                      "clock": "15:00"} for t in ("JAX", "BAL", "KC", "DEN")}
        with mock.patch.object(gamestate, "fetch_states",
                               return_value=states):
            msg = cpu_picks.run_smart_subs(self.con, SEASON, NOW_ET)
        # Progress exactly 0.5 counts (>= DEAD_SLOT_MIN_PROGRESS):
        # REPL's remaining is 3.0 * 0.5 = 1.5 >= 1.0.
        self.assertEqual(len(self._subs()), 1)
        self.assertIn("dead slot", msg)
        self.assertAlmostEqual(self._decisions()[0]["edge"], 1.5, places=2)

    def test_dead_slot_does_not_fire_before_halftime(self):
        self._seed_live()
        states = {t: _in_game(t, 2, "10:00", "2nd Quarter")
                  for t in ("JAX", "BAL", "KC", "DEN")}
        with mock.patch.object(gamestate, "fetch_states",
                               return_value=states):
            msg = cpu_picks.run_smart_subs(self.con, SEASON, NOW_ET)
        # Progress 0.333 < 0.5: the normal rule applies and the edge
        # (2.0 * 0.667 vs 3.0 * 0.667) is only 0.67 < 1.0.
        self.assertEqual(len(self._subs()), 0)
        self.assertIn("no move", msg)

    def test_dead_slot_does_not_fire_when_pick_has_points(self):
        self._seed_live()
        # OUT has banked 0.2 live points: not a dead slot, so the
        # normal edge (1.25 - 0.83 = 0.42) stays below the margin.
        _set_live_stats(self.con, "OUT", 10, _stats(tackles=2))
        with mock.patch.object(gamestate, "fetch_states",
                               return_value=self._states_q3()):
            msg = cpu_picks.run_smart_subs(self.con, SEASON, NOW_ET)
        self.assertEqual(len(self._subs()), 0)
        self.assertIn("no move", msg)

    def test_dead_slot_does_not_fire_without_same_window_replacement(self):
        self._seed_live()
        states = self._states_q3()
        # REPL's game hasn't started (feed says pre): no live
        # same-window replacement exists, so the dead slot stands.
        states["KC"] = {"state": "pre", "detail": "", "period": 0,
                        "clock": ""}
        states["DEN"] = {"state": "pre", "detail": "", "period": 0,
                         "clock": ""}
        with mock.patch.object(gamestate, "fetch_states",
                               return_value=states):
            msg = cpu_picks.run_smart_subs(self.con, SEASON, NOW_ET)
        self.assertEqual(len(self._subs()), 0)
        self.assertIn("no move", msg)


if __name__ == "__main__":
    unittest.main()
