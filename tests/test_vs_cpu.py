"""Unit tests for the standings vs-CPU tracker (app/vs_cpu.py).

Covers: W/L/T comparison on BASE scores (incl. a tie), streak runs
with ties not breaking the run, streak reading "Tie" when the last
closed week tied, weeks before the opt-in week excluded, the opt-in
week itself included, Smart's own row having no record, a
non-opted-in member showing dashes, and an opted-in member with zero
closed weeks yet. Run with:
    python3 tests/test_vs_cpu.py
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import audit  # noqa: E402
import bonus  # noqa: E402
import db  # noqa: E402
import vs_cpu  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEASON = 2026


def _con():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    with open(ROOT / "schema.sql") as f:
        con.executescript(f.read())
    db._migrate(con)
    audit.ensure_table(con)
    bonus.ensure_tables(con)
    con.commit()
    return con


def _stats(**kw):
    d = {k: 0 for k in
         ("tackles", "sacks", "interceptions", "forced_fumbles",
          "fumble_recoveries", "safeties", "def_tds")}
    d.update(kw)
    return d


def _seed(con):
    """Members + one pick each per week, with known BASE totals.

    Adam opts in Week 8; CPU Random opts in Week 7; Chris never opts
    in. BASE (tackles x 0.1, no bonus picks anywhere):
        Week 7: Adam 5.0, Smart 6.0, Random 0.3
        Week 8: Adam 12.0, Smart 6.0, Random 17.5
        Week 9: Adam 12.0, Smart 12.0, Random 0.3
    """
    con.execute(
        "INSERT INTO members (id, name, pick_token, is_test, "
        "vs_cpu_opt_in_week) VALUES "
        "(1, 'Adam', 't-adam', 0, 8), (2, 'Chris', 't-chris', 0, NULL), "
        "(3, 'CPU Smart', 't-smart', 1, NULL), "
        "(4, 'CPU Random', 't-rand', 1, 7), "
        "(5, 'Late', 't-late', 0, 10)")
    players = [("A", "Adam Pick", "JAX"), ("S", "Smart Pick", "BAL"),
               ("R", "Random Pick", "KC"), ("C", "Chris Pick", "DEN"),
               ("L", "Late Pick", "JAX")]
    for pid, name, team in players:
        con.execute(
            "INSERT INTO players (player_id, name, team, position, "
            "position_group, status) VALUES (?, ?, ?, 'LB', 'LB', 'ACT')",
            (pid, name, team))
    # (member_id, player_id, week, tackles)
    picks = [
        (1, "A", 7, 50), (3, "S", 7, 60), (4, "R", 7, 3),
        (1, "A", 8, 120), (3, "S", 8, 60), (4, "R", 8, 175),
        (1, "A", 9, 120), (3, "S", 9, 120), (4, "R", 9, 3),
    ]
    for mid, pid, week, tkl in picks:
        con.execute(
            "INSERT INTO weekly_picks (member_id, player_id, season, week, "
            "submitted_at, source, is_bonus) "
            "VALUES (?, ?, ?, ?, '2026-11-10T12:00:00+00:00', 'manual', 0)",
            (mid, pid, SEASON, week))
        con.execute(
            "INSERT OR REPLACE INTO weekly_stats (player_id, season, week, "
            "tackles, sacks, interceptions, forced_fumbles, "
            "fumble_recoveries, safeties, def_tds) "
            "VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0, 0)",
            (pid, SEASON, week, tkl))
    con.commit()


class TestWeeklyResults(unittest.TestCase):
    def test_win_loss_tie(self):
        r = vs_cpu.weekly_results(
            {7: 5.0, 8: 12.0, 9: 12.0}, {7: 6.0, 8: 6.0, 9: 12.0}, 7, 9)
        self.assertEqual(r, {7: "L", 8: "W", 9: "T"})

    def test_not_opted_in_is_empty(self):
        self.assertEqual(
            vs_cpu.weekly_results({7: 5.0}, {7: 6.0}, None, 9), {})

    def test_weeks_before_opt_in_excluded_opt_in_week_included(self):
        r = vs_cpu.weekly_results(
            {7: 9.0, 8: 1.0, 9: 1.0}, {7: 1.0, 8: 1.0, 9: 1.0}, 8, 9)
        self.assertEqual(r, {8: "T", 9: "T"})  # Week 7 win never counts

    def test_missing_smart_week_skipped(self):
        r = vs_cpu.weekly_results(
            {7: 5.0, 8: 5.0}, {7: 6.0}, 7, 8)
        self.assertEqual(r, {7: "L"})

    def test_missing_member_week_is_zero(self):
        r = vs_cpu.weekly_results({}, {7: 6.0}, 7, 7)
        self.assertEqual(r, {7: "L"})


class TestRecordSummary(unittest.TestCase):
    def test_ties_do_not_break_a_run(self):
        s = vs_cpu.record_summary({7: "W", 8: "T", 9: "W"})
        self.assertEqual((s["w"], s["l"], s["t"]), (2, 0, 1))
        self.assertEqual(s["streak_label"], "W2")
        self.assertEqual(s["streak_kind"], "w")

    def test_last_week_tie_reads_tie(self):
        s = vs_cpu.record_summary({7: "L", 8: "L", 9: "T"})
        self.assertEqual((s["w"], s["l"], s["t"]), (0, 2, 1))
        self.assertEqual(s["streak_label"], "Tie")
        self.assertEqual(s["streak_kind"], "t")

    def test_losing_run(self):
        s = vs_cpu.record_summary({7: "W", 8: "L", 9: "L"})
        self.assertEqual(s["streak_label"], "L2")
        self.assertEqual(s["streak_kind"], "l")

    def test_no_results_yet(self):
        s = vs_cpu.record_summary({})
        self.assertEqual((s["w"], s["l"], s["t"]), (0, 0, 0))
        self.assertEqual(s["streak_label"], "—")
        self.assertIsNone(s["streak_kind"])

    def test_record_line(self):
        s = vs_cpu.record_summary({7: "W", 8: "T", 9: "W"})
        self.assertEqual(vs_cpu.record_line(s), "vs CPU Smart: 2-0-1 · W2")


class TestMemberVsCpu(unittest.TestCase):
    def setUp(self):
        self.con = _con()
        _seed(self.con)

    def test_adam_record_from_opt_in_week_only(self):
        v = vs_cpu.member_vs_cpu(self.con, 1, SEASON, 9)
        self.assertTrue(v["opted_in"])
        self.assertEqual(v["opt_in_week"], 8)
        # Week 7 (a loss) predates the opt-in and never counts.
        self.assertEqual(v["results"], {8: "W", 9: "T"})
        self.assertEqual(v["record"], "1-0")
        self.assertEqual(v["ties"], 1)
        self.assertEqual(v["streak_label"], "Tie")
        self.assertEqual(v["streak_kind"], "t")
        self.assertEqual(v["record_line"], "vs CPU Smart: 1-0-1 · Tie")

    def test_random_record_vs_smart(self):
        v = vs_cpu.member_vs_cpu(self.con, 4, SEASON, 9)
        self.assertEqual(v["results"], {7: "L", 8: "W", 9: "L"})
        self.assertEqual(v["record"], "1-2")
        self.assertEqual(v["ties"], 0)
        self.assertEqual(v["streak_label"], "L1")

    def test_non_opted_in_member_shows_dashes(self):
        v = vs_cpu.member_vs_cpu(self.con, 2, SEASON, 9)
        self.assertFalse(v["opted_in"])
        self.assertEqual(v["results"], {})
        self.assertEqual(v["record"], "—")
        self.assertEqual(v["streak_label"], "—")
        self.assertIsNone(v["record_line"])

    def test_smart_has_no_record_of_its_own(self):
        v = vs_cpu.member_vs_cpu(self.con, 3, SEASON, 9)
        self.assertTrue(v["is_smart"])
        self.assertFalse(v["opted_in"])
        self.assertEqual(v["record"], "—")
        self.assertIsNone(v["record_line"])

    def test_opted_in_with_zero_closed_weeks(self):
        # 'Late' opted in Week 10; through Week 9 nothing counts yet.
        v = vs_cpu.member_vs_cpu(self.con, 5, SEASON, 9)
        self.assertTrue(v["opted_in"])
        self.assertEqual(v["results"], {})
        self.assertEqual(v["record"], "0-0")
        self.assertEqual(v["ties"], 0)
        self.assertEqual(v["streak_label"], "—")
        self.assertEqual(v["record_line"], "vs CPU Smart: 0-0-0 · —")

    def test_migration_column_exists(self):
        cols = {r["name"] for r in
                self.con.execute("PRAGMA table_info(members)")}
        self.assertIn("vs_cpu_opt_in_week", cols)


if __name__ == "__main__":
    unittest.main()
