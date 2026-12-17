"""Recap analytics simulation + Prime5 Wire writer fallback.

Run with: python3 -m pytest tests/test_analytics.py
"""
import os
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import analytics, recap  # noqa: E402


class TestSimulate(unittest.TestCase):
    def test_stronger_lineup_wins_more_often(self):
        out = analytics.simulate([
            {"name": "Adam", "banked": 0.0,
             "remaining": [("a", 3.5), ("b", 3.0), ("c", 2.5)]},
            {"name": "Vix", "banked": 0.0,
             "remaining": [("d", 2.0), ("e", 2.0), ("f", 1.5)]},
            {"name": "Chris", "banked": 0.0,
             "remaining": [("g", 1.0), ("h", 1.0), ("i", 1.0)]},
        ], sims=2000)
        self.assertGreater(out["Adam"]["win_pct"], out["Chris"]["win_pct"])
        self.assertGreater(out["Adam"]["beat_vix_pct"], 50)
        self.assertIsNone(out["Vix"]["beat_vix_pct"])
        self.assertEqual(out["Adam"]["proj_rank"], 1)
        self.assertEqual(out["Adam"]["field"], 3)
        self.assertEqual(out["Adam"]["proj_total"], 9.0)

    def test_banked_lead_with_nothing_left_is_certain(self):
        out = analytics.simulate([
            {"name": "Adam", "banked": 12.0, "remaining": []},
            {"name": "Vix", "banked": 10.0, "remaining": []},
        ], sims=200)
        self.assertEqual(out["Adam"]["win_pct"], 100)
        self.assertEqual(out["Adam"]["beat_vix_pct"], 100)

    def test_shared_player_moves_together(self):
        # Identical lineups: win chance splits evenly.
        lineup = [("a", 3.0), ("b", 2.0)]
        out = analytics.simulate([
            {"name": "Adam", "banked": 0.0, "remaining": lineup},
            {"name": "Chris", "banked": 0.0, "remaining": lineup},
        ], sims=500)
        self.assertEqual(out["Adam"]["win_pct"], 50)
        self.assertEqual(out["Chris"]["win_pct"], 50)


class TestWriteWire(unittest.TestCase):
    def test_no_key_returns_empty(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(recap.write_wire(
                {"season_year": 2026, "week": 15,
                 "window_key": "thu"}, con), "")

    def test_model_paragraph_cached(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        facts = {"season_year": 2026, "week": 14,
                 "window_key": "final", "headline": "Chris takes it"}
        text = ("Chris Cassano took Week 14 by a hair over Vix, "
                "11.7 to 10.7, and the season lead tightened.")
        with mock.patch.dict(os.environ, {"MODEL_API_KEY": "k"}), \
                mock.patch.object(recap, "llm_chat",
                                  return_value=text) as chat:
            self.assertEqual(recap.write_wire(facts, con), text)
            self.assertEqual(recap.write_wire(facts, con), text)
            self.assertEqual(chat.call_count, 1)  # second read cached


if __name__ == "__main__":
    unittest.main()


class TestInjuryRows(unittest.TestCase):
    def test_rows_normalized(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..",
                                        "poller"))
        import tank01_injuries as inj
        rows = inj._rows({"body": [
            {"playerName": "Greg Rousseau",
             "injuryStatus": "Questionable", "description": "Knee"}]})
        self.assertEqual(rows, [("Greg Rousseau", "questionable",
                                 "Knee")])

    def test_rows_canonicalize_and_drop_non_actionable(self):
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..",
                                        "poller"))
        import tank01_injuries as inj
        rows = inj._rows([
            {"playerName": "A", "injuryStatus": "Q"},
            {"playerName": "B", "injuryStatus": "Out For Season"},
            {"playerName": "C", "injuryStatus": "Probable"},
            {"playerName": "D", "injuryStatus": "Did Not Practice"},
        ])
        self.assertEqual(rows, [("A", "questionable", ""),
                                ("B", "out", "")])

    def test_recap_message_analytics_line(self):
        from app import telegram
        text = telegram._recap_message(
            {"label": "Week 15 · Thursday", "text": "Para.",
             "vix_line": "Line."}, "https://x", "tok",
            {"win_pct": 41, "beat_vix_pct": 44, "proj_rank": 2,
             "field": 7}, 15)
        self.assertIn("Chance to win Week 15: 41%", text)
        self.assertIn("beat Vix: 44%", text)


def test_injury_chip_labels():
    from app import scoring
    assert scoring.injury_chip("questionable", "knee") == {
        "label": "Q", "kind": "warn", "title": "Questionable — knee"}
    assert scoring.injury_chip("Doubtful")["label"] == "D"
    assert scoring.injury_chip("out", "shoulder")["kind"] == "out"
    assert scoring.injury_chip("") is None
    assert scoring.injury_chip(None) is None
