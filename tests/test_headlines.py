"""Unit tests for ticker headline variety + the tie rule (2026-11-21.2).

_headline_for_window rotates voices per situation (seeded per window, so
the ticker never flickers on refresh) and never claims a sole lead when
the top of the leaderboard is tied. Regression case: Week 11 Thursday,
CPU Smart 6.4 tied with Chris Cassano 6.4 (both hold Will Anderson Jr.),
which live read "puts CPU Smart on top early". Run with:
    python3 tests/test_headlines.py
"""
import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import main as _main  # noqa: E402

SEASON = 2026


def _active(label, entries, gains=None, players=None, key=None):
    return {
        "key": key or ((date(2026, 11, 19), "night"), None),
        "label": label,
        "gains": gains or {},
        "players": players or {},
        "entries": [{"name": n, "points": p} for n, p in entries],
    }


def _player(name, pts, stats, owners):
    return {"name": name, "pts": pts, "stats": stats,
            "owners": set(owners)}


ANDERSON_STATS = {"tackles": 4, "sacks": 1, "safeties": 1,
                  "interceptions": 0, "forced_fumbles": 0,
                  "fumble_recoveries": 0, "def_tds": 0}


def _thursday_tie(week=11, key=None):
    """Week 11 Thursday as it was live Nov 21: Smart and Chris tied 6.4
    on Will Anderson Jr., Adam 0.0. CPU Random is in the entries so
    first-name lookup keeps 'CPU Smart' whole (shared 'CPU')."""
    return _active(
        "THURSDAY NIGHT",
        [("CPU Smart", 6.4), ("Chris Cassano", 6.4),
         ("Adam Cassano", 0.0), ("CPU Random", 0.0)],
        gains={"CPU Smart": 6.4, "Chris Cassano": 6.4},
        players={"anderson": _player(
            "Will Anderson Jr.", 6.4, ANDERSON_STATS,
            ["CPU Smart", "Chris Cassano"])},
        key=key or ((date(2026, 11, 19), "night"), None),
    )


class TestThursdayTieRegression(unittest.TestCase):
    def test_tie_never_reads_as_sole_lead(self):
        h = _main._headline_for_window(11, _thursday_tie(), False, SEASON)
        self.assertTrue(h.startswith("THURSDAY NIGHT — "))
        low = h.lower()
        self.assertIn("tied", low)
        self.assertNotIn("on top early", low)
        self.assertNotIn("into the lead", low)
        self.assertNotIn("puts cpu smart on top", low)
        self.assertNotIn("pads the lead", low)
        self.assertIn("CPU Smart", h)
        self.assertIn("Chris", h)

    def test_tie_reads_sensibly_across_windows(self):
        # The tie voice holds for every seed in a sweep, not just one.
        for week in range(7, 19):
            h = _main._headline_for_window(
                week, _thursday_tie(week=week), False, SEASON)
            low = h.lower()
            self.assertTrue("tied" in low or "dead heat" in low,
                            f"week {week}: {h}")
            self.assertNotIn("on top early", low)
            self.assertNotIn("into the lead", low)

    def test_three_way_tie(self):
        a = _active(
            "SUNDAY 1 PM",
            [("Adam Cassano", 5.0), ("Tim Biroscak", 5.0),
             ("Chris Cassano", 5.0), ("CPU Random", 0.0)],
            gains={"Adam Cassano": 5.0, "Tim Biroscak": 5.0,
                   "Chris Cassano": 5.0},
            players={"p": _player(
                "T.J. Watt", 5.0,
                {"tackles": 2, "sacks": 2, "safeties": 0,
                 "interceptions": 0, "forced_fumbles": 0,
                 "fumble_recoveries": 0, "def_tds": 0},
                ["Adam Cassano"])},
            key=((date(2026, 11, 22), "early"), None))
        h = _main._headline_for_window(11, a, False, SEASON)
        low = h.lower()
        self.assertTrue("three-way" in low or "tied on top" in low, h)
        self.assertNotIn("on top early", low)
        self.assertNotIn("into the lead", low)


class TestFinalTie(unittest.TestCase):
    def test_final_tie_names_the_dead_heat(self):
        a = _active(
            "MONDAY NIGHT",
            [("Adam Cassano", 10.0), ("Tim Biroscak", 10.0),
             ("Chris Cassano", 2.0)],
            gains={"Adam Cassano": 5.0, "Tim Biroscak": 4.0},
            players={"r": _player(
                "Greg Rousseau", 5.1,
                {"tackles": 1, "sacks": 1, "safeties": 0,
                 "interceptions": 0, "forced_fumbles": 0,
                 "fumble_recoveries": 1, "def_tds": 0},
                ["Adam Cassano"])},
            key=((date(2026, 11, 16), "night"), None))
        h = _main._headline_for_window(10, a, True, SEASON)
        self.assertTrue(h.startswith("WEEK 10 FINAL — "))
        low = h.lower()
        self.assertTrue("tied" in low or "dead heat" in low, h)
        self.assertNotIn("beats", low)
        self.assertNotIn("holds off", low)
        self.assertNotIn("seals it", low)

    def test_scoreless_final_is_not_a_tie(self):
        a = _active(
            "MONDAY NIGHT",
            [("Adam Cassano", 0.0), ("Tim Biroscak", 0.0)],
            gains={},
            players={},
            key=((date(2026, 11, 16), "night"), None))
        h = _main._headline_for_window(10, a, True, SEASON)
        self.assertEqual(
            h, "WEEK 10 FINAL — Adam holds off Tim 0.0–0.0")
        self.assertNotIn("tied", h.lower())
        self.assertNotIn("dead heat", h.lower())


class TestDeterminism(unittest.TestCase):
    def test_same_window_same_headline(self):
        a = _thursday_tie()
        h1 = _main._headline_for_window(11, a, False, SEASON)
        h2 = _main._headline_for_window(11, a, False, SEASON)
        self.assertEqual(h1, h2)

    def test_voice_varies_across_weeks(self):
        seen = set()
        for week in range(7, 19):
            seen.add(_main._headline_for_window(
                week, _thursday_tie(week=week), False, SEASON))
        self.assertGreaterEqual(len(seen), 2)


class TestMarginFinals(unittest.TestCase):
    def _final(self, a_pts, b_pts, week=10):
        return _active(
            "MONDAY NIGHT",
            [("Adam Cassano", a_pts), ("Tim Biroscak", b_pts),
             ("Chris Cassano", 0.0)],
            gains={"Adam Cassano": 5.8, "Tim Biroscak": 0.0},
            players={"v": _player(
                "Andrew Van Ginkel", 5.8,
                {"tackles": 6, "sacks": 1, "safeties": 0,
                 "interceptions": 0, "forced_fumbles": 0,
                 "fumble_recoveries": 0, "def_tds": 0},
                ["Adam Cassano"])},
            key=((date(2026, 11, 16), "night"), None))

    def test_close_final_gets_close_voice(self):
        # Margin 0.9 across a sweep of seeds: never a blowout voice.
        seen_close = False
        for week in range(7, 19):
            h = _main._headline_for_window(
                week, self._final(13.8, 12.9, week), True, SEASON)
            low = h.lower()
            self.assertNotIn("cruises", low, h)
            self.assertNotIn("runs away", low, h)
            if ("edges" in low or "survives" in low
                    or "by a hair" in low):
                seen_close = True
        self.assertTrue(seen_close)

    def test_blowout_final_gets_blowout_voice(self):
        # Margin 6.1 across a sweep of seeds: never a close voice.
        seen_blow = False
        for week in range(7, 19):
            h = _main._headline_for_window(
                week, self._final(15.2, 9.1, week), True, SEASON)
            low = h.lower()
            self.assertNotIn("edges", low, h)
            self.assertNotIn("survives", low, h)
            self.assertNotIn("by a hair", low, h)
            if "cruises" in low or "runs away" in low:
                seen_blow = True
        self.assertTrue(seen_blow)


class TestSoleLeaderPreserved(unittest.TestCase):
    def test_lead_change_still_reads_as_change(self):
        a = _active(
            "SUNDAY 1 PM",
            [("Adam Cassano", 8.0), ("Tim Biroscak", 5.0),
             ("Chris Cassano", 0.0)],
            gains={"Adam Cassano": 8.0},
            players={"v": _player(
                "Andrew Van Ginkel", 8.0,
                {"tackles": 6, "sacks": 1, "safeties": 0,
                 "interceptions": 0, "forced_fumbles": 0,
                 "fumble_recoveries": 0, "def_tds": 0},
                ["Adam Cassano"])},
            key=((date(2026, 11, 15), "early"), None))
        h = _main._headline_for_window(10, a, False, SEASON)
        self.assertIn("Adam", h)
        self.assertNotIn("tied", h.lower())
        self.assertTrue(
            any(m in h for m in ("into the lead", "snatches",
                                 "leapfrogs", "takes the lead",
                                 "moves in front")),
            h)

    def test_extends_still_reads_as_extends(self):
        a = _active(
            "SUNDAY 4 PM",
            [("Adam Cassano", 9.0), ("Tim Biroscak", 3.0)],
            gains={"Adam Cassano": 4.0},
            players={"v": _player(
                "Andrew Van Ginkel", 4.0,
                {"tackles": 4, "sacks": 1, "safeties": 0,
                 "interceptions": 0, "forced_fumbles": 0,
                 "fumble_recoveries": 0, "def_tds": 0},
                ["Adam Cassano"])},
            key=((date(2026, 11, 15), "late"), None))
        h = _main._headline_for_window(10, a, False, SEASON)
        self.assertNotIn("tied", h.lower())
        self.assertTrue(
            any(m in h for m in ("pads the lead", "stretches the lead",
                                 "pulls away")),
            h)

    def test_breaking_a_tie_reads_as_breaking_it(self):
        a = _active(
            "SUNDAY 1 PM",
            [("Adam Cassano", 9.0), ("Tim Biroscak", 5.0)],
            gains={"Adam Cassano": 4.0},
            players={"v": _player(
                "Andrew Van Ginkel", 4.0,
                {"tackles": 4, "sacks": 1, "safeties": 0,
                 "interceptions": 0, "forced_fumbles": 0,
                 "fumble_recoveries": 0, "def_tds": 0},
                ["Adam Cassano"])},
            key=((date(2026, 11, 15), "early"), None))
        # Before the window Adam and Tim were tied 5.0-5.0 (totals minus
        # gains: Adam 9.0-4.0, Tim 5.0-0.0); Adam's 4.0 breaks it.
        h = _main._headline_for_window(10, a, False, SEASON)
        self.assertTrue("breaks the tie" in h or "breaks clear" in h, h)
        self.assertNotIn("tied on top", h.lower())
        self.assertNotIn("into the lead", h.lower())


if __name__ == "__main__":
    unittest.main()
