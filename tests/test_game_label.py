"""Unit tests for the pick game label (2026-12-02).

_pick_game_label: (status, label) for one picked player's game. The
live feed is authoritative while games run, but a team missing from
the feed is not necessarily on a bye — the feed can come back empty
before the week's games appear. A missing feed entry therefore falls
back to the DB kickoff: a team with a kickoff shows its kickoff time,
and only a team with no kickoff at all shows Bye.

Regression: Dec 2, 2026 the dashboard showed "Bye" on all 7 Week 13
picks (e.g. Kyler Gordon, CHI vs JAX Sun 1:00 PM) because the feed
was empty for the week. Run with: python3 tests/test_game_label.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import main as main_mod  # noqa: E402

# JAX @ CHI, Sun Dec 6, 2026, 1:00 PM ET.
SUN_KICKOFF = "2026-12-06T18:00:00+00:00"


def _game(state, detail="", period=0, clock=""):
    return {"state": state, "detail": detail, "period": period,
            "clock": clock}


class TestPickGameLabel(unittest.TestCase):
    def test_empty_feed_with_kickoff_shows_kickoff_not_bye(self):
        # Gordon's exact case: feed empty, CHI plays Sunday 1 PM.
        self.assertEqual(
            main_mod._pick_game_label("CHI", {}, SUN_KICKOFF),
            ("upcoming", "Sun 1:00 PM"))

    def test_empty_feed_without_kickoff_still_shows_bye(self):
        # A real bye (NYJ/BAL/IND/LV in Week 13) still shows Bye.
        self.assertEqual(
            main_mod._pick_game_label("NYJ", {}, None),
            ("bye", "Bye"))

    def test_pre_game_with_kickoff_shows_kickoff(self):
        states = {"CHI": _game("pre", "Sun 1:00 PM")}
        self.assertEqual(
            main_mod._pick_game_label("CHI", states, SUN_KICKOFF),
            ("upcoming", "Sun 1:00 PM"))

    def test_pre_game_without_kickoff_uses_feed_detail(self):
        states = {"CHI": _game("pre", "Sun 1:00 PM")}
        self.assertEqual(
            main_mod._pick_game_label("CHI", states, None),
            ("upcoming", "Sun 1:00 PM"))

    def test_pre_game_without_kickoff_or_detail_says_scheduled(self):
        states = {"CHI": _game("pre", "")}
        self.assertEqual(
            main_mod._pick_game_label("CHI", states, None),
            ("upcoming", "Scheduled"))

    def test_live_game_shows_quarter_and_clock(self):
        states = {"CHI": _game("in", "Q2 9:33", period=2, clock="9:33")}
        self.assertEqual(
            main_mod._pick_game_label("CHI", states, SUN_KICKOFF),
            ("live", "Q2 · 9:33"))

    def test_final_game_shows_final(self):
        states = {"CHI": _game("post", "Final")}
        self.assertEqual(
            main_mod._pick_game_label("CHI", states, SUN_KICKOFF),
            ("final", "Final"))


if __name__ == "__main__":
    unittest.main()
