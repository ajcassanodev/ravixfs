"""Tests for the dashboard Recap card (2026-12-12.2).

Window selection (before the first window, mid-week, after Monday
night, week rollover), fact grounding (every number in the prose
matches seeded data), empty/bye edges, composer determinism/variety,
and the card rendering on the dashboard template above MY PICKS.
Run with: python3 tests/test_recap.py
"""
import re
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import bonus as _bonus  # noqa: E402
from app import db as _db  # noqa: E402
from app import main as _main  # noqa: E402
from app import recap as _recap  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEASON = 2026

# Week 14, 2026 (UTC): Thu Dec 10 8:15 PM ET, Sun 1 PM / 4:25 / 8:20,
# Mon 8:15 PM. Week 13: Thu Dec 3 + Mon Dec 7 night for the fallback.
W14_GAMES = [
    ("MIN", "NE", "2026-12-11T01:15:00+00:00"),
    ("DEN", "KC", "2026-12-13T18:00:00+00:00"),
    ("MIA", "NYJ", "2026-12-13T18:00:00+00:00"),
    ("CIN", "BAL", "2026-12-13T18:00:00+00:00"),
    ("HOU", "TEN", "2026-12-13T18:00:00+00:00"),
    ("LV", "LAC", "2026-12-13T21:25:00+00:00"),
    ("SF", "SEA", "2026-12-13T21:25:00+00:00"),
    ("BUF", "GB", "2026-12-14T01:20:00+00:00"),
    ("PIT", "JAX", "2026-12-15T01:15:00+00:00"),
]
W13_GAMES = [
    ("DAL", "PHI", "2026-12-04T01:15:00+00:00"),
    ("PIT", "CLE", "2026-12-08T01:15:00+00:00"),
    ("CIN", "BAL", "2026-12-08T01:15:00+00:00"),
    ("SF", "SEA", "2026-12-08T01:15:00+00:00"),
]

SAT_NOON = datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc)
SUN_5PM = datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc)
MON_1AM = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
TUE_7AM = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
WED_BEFORE = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)


def _con(with_week13=True):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript((ROOT / "schema.sql").read_text())
    _db._migrate(con)
    for mid, name in [(1, "Adam Cassano"), (2, "Chris Cassano"),
                      (3, "Chad Cassano"), (4, "Vix"),
                      (5, "CPU Random"), (6, "Tim Biroscak")]:
        con.execute(
            "INSERT INTO members (id, name, pick_token, is_test) "
            "VALUES (?, ?, ?, 1)", (mid, name, f"tok{mid}"))
    for pid, name, team in [
            ("ponder", "Elijah Ponder", "NE"),
            ("bailey", "David Bailey", "DEN"),
            ("gordon", "Kyler Gordon", "MIA"),
            ("watt", "T.J. Watt", "PIT"),
            ("rousseau", "Greg Rousseau", "BUF"),
            ("mafe", "Boye Mafe", "CIN"),
            ("anderson", "Will Anderson Jr.", "HOU"),
            ("white", "Devin White", "LV"),
            ("warner", "Fred Warner", "SF"),
            ("oluokun", "Foyesade Oluokun", "JAX"),
            ("bye_guy", "Bye Week Guy", "ARI")]:
        con.execute(
            "INSERT INTO players (player_id, name, team, position, "
            "position_group, status) VALUES (?, ?, ?, 'LB', 'LB', 'ACT')",
            (pid, name, team))
    for away, home, ko in W14_GAMES:
        con.execute("INSERT INTO games VALUES (?, 14, ?, ?, ?)",
                    (SEASON, away, home, ko))
    if with_week13:
        for away, home, ko in W13_GAMES:
            con.execute("INSERT INTO games VALUES (?, 13, ?, ?, ?)",
                        (SEASON, away, home, ko))
    # Adam's five; Chris three; Chad two; Smart shares Ponder.
    for pid in ("ponder", "bailey", "gordon", "rousseau", "watt"):
        _pick(con, 1, pid, 14)
    for pid in ("mafe", "anderson", "warner"):
        _pick(con, 2, pid, 14)
    for pid in ("white", "oluokun"):
        _pick(con, 3, pid, 14)
    _pick(con, 4, "ponder", 14)
    con.execute(
        "INSERT INTO bonus_challenges VALUES "
        "(?, 14, 'sacks', 1, '1+ sack by one player', 'x')", (SEASON,))
    con.commit()
    return con


def _pick(con, mid, pid, week):
    con.execute(
        "INSERT INTO weekly_picks VALUES (?, ?, ?, ?, 'x', 'manual', 0)",
        (mid, pid, SEASON, week))


def _stats(con, pid, week, **kw):
    cols = ["tackles", "sacks", "interceptions", "forced_fumbles",
            "fumble_recoveries", "safeties", "def_tds"]
    vals = [kw.get(c, 0) for c in cols]
    con.execute(
        f"INSERT INTO weekly_stats (player_id, season, week, "
        f"{', '.join(cols)}) VALUES (?, ?, ?, {', '.join('?' * len(cols))})",
        (pid, SEASON, week, *vals))
    con.commit()


def _thursday(con):
    """The real Thursday: Ponder 5 tackles, no sack (0.5 pts)."""
    _stats(con, "ponder", 14, tackles=5)


def _sunday_early(con):
    _stats(con, "bailey", 14, tackles=3, sacks=1)    # 2.3, banks Leg 1
    _stats(con, "gordon", 14, tackles=4)             # 0.4
    _stats(con, "mafe", 14, tackles=2, sacks=2)      # 4.2, banks Leg 1
    _stats(con, "anderson", 14, tackles=6)           # 0.6
    _main._observe_leg1_banks(con, SEASON, 14, True)


def _rest_of_week(con):
    _stats(con, "warner", 14, tackles=8, interceptions=1)  # 3.8
    _stats(con, "white", 14, tackles=7)                    # 0.7
    _stats(con, "watt", 14, tackles=3, sacks=2)            # 4.3
    _stats(con, "oluokun", 14, tackles=9)                  # 0.9
    _main._observe_leg1_banks(con, SEASON, 14, True)


def _week13_final(con):
    """Week 13: Adam 7.3 (Watt), Smart 7.2 (Mafe), Chris 7.1 (Warner)."""
    for mid, pid in [(1, "watt"), (4, "mafe"), (2, "warner")]:
        _pick(con, mid, pid, 13)
    _stats(con, "watt", 13, tackles=3, sacks=2, forced_fumbles=1)   # 7.3
    _stats(con, "mafe", 13, tackles=2, sacks=2, interceptions=1)    # 7.2
    _stats(con, "warner", 13, tackles=1, interceptions=1, sacks=2)  # 7.1


def _card(con, mid, pick_week, now, week_total=0.0, rank=1, total=100.6):
    member = con.execute(
        "SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    bonus = _bonus.bonus_status(con, mid, SEASON, pick_week)
    return _main._recap_card(con, member, SEASON, pick_week, week_total,
                             rank, total, bonus, now=now)


def _sentences(text):
    # "T.J. Watt" would split naively; normalize initials first.
    norm = re.sub(r"\b([A-Z])\.", r"\1", text)
    return [s for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", norm) if s]


def _numbers(text):
    return [float(n) for n in re.findall(r"\d+\.\d+|\d+", text)]


class TestWindowSelection(unittest.TestCase):
    def test_before_first_window_shows_previous_final(self):
        con = _con()
        _week13_final(con)
        card = _card(con, 1, 14, WED_BEFORE)
        self.assertEqual(card["label"], "Week 13 final")

    def test_before_first_window_no_history_hides_card(self):
        con = _con(with_week13=False)
        self.assertIsNone(_card(con, 1, 14, WED_BEFORE))

    def test_midweek_latest_closed_window(self):
        con = _con()
        _thursday(con)
        self.assertEqual(_card(con, 1, 14, SAT_NOON)["label"],
                         "Thursday night · Week 14")
        _sunday_early(con)
        self.assertEqual(_card(con, 1, 14, SUN_5PM)["label"],
                         "Sunday 1 PM · Week 14")

    def test_scoreless_window_does_not_become_the_recap(self):
        # Sunday night closes with Rousseau scoreless; the recap stays
        # on the Sunday late window (Warner/White scored there).
        con = _con()
        _thursday(con)
        _sunday_early(con)
        _stats(con, "warner", 14, tackles=8, interceptions=1)
        _stats(con, "white", 14, tackles=7)
        self.assertEqual(_card(con, 1, 14, MON_1AM)["label"],
                         "Sunday 4 PM · Week 14")

    def test_after_monday_night_is_week_final(self):
        con = _con()
        _thursday(con)
        _sunday_early(con)
        _rest_of_week(con)
        self.assertEqual(_card(con, 1, 14, TUE_7AM)["label"],
                         "Week 14 final")

    def test_week_rollover_shows_previous_final(self):
        con = _con()
        _thursday(con)
        _sunday_early(con)
        _rest_of_week(con)
        con.execute("INSERT INTO games VALUES (?, 15, 'KC', 'LAC', ?)",
                    (SEASON, "2026-12-18T01:15:00+00:00"))
        con.commit()
        card = _card(con, 1, 15, TUE_7AM, week_total=0.0)
        self.assertEqual(card["label"], "Week 14 final")
        # Strip is the new week: 0.0 so far, Week 15's challenge.
        self.assertEqual(card["strip"]["week_points"], 0.0)
        self.assertTrue(card["strip"]["leg1_short"])

    def test_scoreless_thursday_falls_back_to_previous_final(self):
        con = _con()
        _week13_final(con)
        # No Thursday stats at all: window closed with zero points.
        card = _card(con, 1, 14, SAT_NOON)
        self.assertEqual(card["label"], "Week 13 final")


class TestGrounding(unittest.TestCase):
    def test_thursday_numbers_match_seeded_data(self):
        con = _con()
        _thursday(con)
        card = _card(con, 1, 14, SAT_NOON, week_total=0.5)
        text = card["text"]
        self.assertIn("Elijah Ponder", text)
        self.assertIn("five tackles", text)
        self.assertIn("0.5", text)
        # Every number in the prose is a seeded fact: Ponder's 0.5,
        # the Leg 1 "1". Nothing invented.
        self.assertTrue(set(_numbers(text)) <= {0.5, 1.0}, text)
        self.assertNotIn("!", text)
        self.assertTrue(3 <= len(_sentences(text)) <= 5, text)
        # Leg 1 open, chase names the remaining base picks.
        self.assertIn("David Bailey", text)
        self.assertIn("T.J. Watt", text)
        self.assertEqual(card["strip"]["leg1_short"], "1+ sack")
        self.assertFalse(card["strip"]["leg1_banked"])

    def test_sunday_numbers_and_leg1_bank(self):
        con = _con()
        _thursday(con)
        _sunday_early(con)
        card = _card(con, 1, 14, SUN_5PM, week_total=3.2)
        text = card["text"]
        # Adam 3.2 (0.5+2.3+0.4), Chris 4.8, Mafe 4.2, margin 1.6,
        # Smart base 0.5, Leg 1/2 digits, 2 sacks.
        self.assertTrue(
            set(_numbers(text)) <= {3.2, 4.8, 4.2, 1.6, 0.5, 2.0, 1.0},
            text)
        self.assertIn("David Bailey recorded a sack", text)
        self.assertTrue(card["strip"]["leg1_banked"])
        self.assertNotIn("!", text)
        self.assertTrue(3 <= len(_sentences(text)) <= 5, text)

    def test_final_numbers_and_season_wrap(self):
        con = _con()
        _thursday(con)
        _sunday_early(con)
        _rest_of_week(con)
        card = _card(con, 1, 14, TUE_7AM, week_total=7.5, rank=2,
                     total=108.1)
        text = card["text"]
        # Chris 8.6 wins by 1.1; Adam 7.5; Watt 4.3 / 2 sacks; Smart
        # base 0.5; season (only week seeded) 7.5, 1.1 back, 2nd.
        self.assertTrue(
            set(_numbers(text))
            <= {14.0, 8.6, 1.1, 7.5, 4.3, 2.0, 0.5, 1.0}, text)
        self.assertIn("Chris", text)
        self.assertNotIn("!", text)
        self.assertTrue(3 <= len(_sentences(text)) <= 5, text)

    def test_previous_final_grounding(self):
        con = _con()
        _week13_final(con)
        card = _card(con, 1, 14, WED_BEFORE)
        text = card["text"]
        self.assertIn("Week 13", text)
        self.assertIn("7.3", text)
        # Week 13, Adam 7.3, margin/season lead 0.1 over Smart's 7.2,
        # Watt's 2 sacks. Nothing else may appear.
        self.assertTrue(
            set(_numbers(text)) <= {13.0, 7.3, 7.2, 0.1, 2.0}, text)


class TestEdges(unittest.TestCase):
    def test_member_with_no_picks(self):
        con = _con()
        _thursday(con)
        card = _card(con, 6, 14, SAT_NOON)  # Tim: no Week 14 picks
        self.assertIsNotNone(card)
        self.assertIn("no picks", card["text"])
        self.assertTrue(3 <= len(_sentences(card["text"])) <= 5)

    def test_member_all_bye_picks(self):
        con = _con()
        _thursday(con)
        _pick(con, 6, "bye_guy", 14)  # ARI has no Week 14 game seeded
        con.commit()
        card = _card(con, 6, 14, SAT_NOON)
        self.assertIsNotNone(card)
        self.assertNotIn("Bye Week Guy", card["text"])
        self.assertTrue(3 <= len(_sentences(card["text"])) <= 5)

    def test_scoreless_final(self):
        con = _con()
        card = _card(con, 1, 14, TUE_7AM)
        self.assertEqual(card["label"], "Week 14 final")
        self.assertTrue("scoreless" in card["text"]
                        or "zero" in card["text"], card["text"])
        self.assertTrue(3 <= len(_sentences(card["text"])) <= 5,
                        card["text"])

    def test_tied_final_never_claims_a_winner(self):
        con = _con()
        _stats(con, "ponder", 14, tackles=5)   # Adam + Smart 0.5
        _stats(con, "mafe", 14, tackles=5)     # Chris 0.5
        card = _card(con, 1, 14, TUE_7AM)
        low = card["text"].lower()
        self.assertTrue("dead heat" in low or "tied" in low, card["text"])
        self.assertNotIn("takes week", low)
        self.assertNotIn("is yours", low)

    def test_tied_top_midweek_never_claims_sole_lead(self):
        con = _con()
        _thursday(con)  # Adam and CPU Smart tied at 0.5
        text = _card(con, 1, 14, SAT_NOON)["text"]
        low = text.lower()
        self.assertTrue("tied" in low or "dead heat" in low, text)
        self.assertNotIn("lead early", low)
        self.assertNotIn("leads early", low)

    def test_single_member_league(self):
        con = _con()
        con.execute("DELETE FROM members WHERE id != 1")
        con.execute("DELETE FROM weekly_picks WHERE member_id != 1")
        con.commit()
        _thursday(con)
        card = _card(con, 1, 14, SAT_NOON, week_total=0.5)
        self.assertIsNotNone(card)
        self.assertIn("0.5", card["text"])
        self.assertTrue(3 <= len(_sentences(card["text"])) <= 5,
                        card["text"])


class TestComposer(unittest.TestCase):
    def _facts(self, seed):
        return {
            "seed": seed, "season": SEASON, "week": 14,
            "is_final": False, "is_previous": False,
            "window_subj": "Thursday night",
            "window_adv": "Thursday night",
            "window_name": "Thursday night",
            "window_label": "Thursday night",
            "leader": {"name": "Adam Cassano", "first": "Adam",
                       "points": 0.5, "is_me": True, "window_gain": 0.5},
            "runner": {"name": "Chris Cassano", "first": "Chris",
                       "points": 0.0, "is_me": False, "window_gain": 0.0},
            "margin": 0.5, "tied": [], "before_leaders": [],
            "top_player": {"name": "Elijah Ponder", "pts": 0.5,
                           "phrase": "five tackles",
                           "owners_first": [], "mine": True},
            "second_player": None, "scorers": 1, "members": 6,
            "leg1": {"label": "1+ sack by one player", "short": "1+ sack",
                     "window_bankers": [], "week_bankers": [],
                     "my_banked": False, "my_hit_player": None},
            "smart": {"my_base": 0.5, "smart_base": 0.0},
            "season": None,
            "me": {"first": "Adam", "week_points": 0.5,
                   "window_gain": 0.5, "week_rank": 1,
                   "tied_rank": False, "pick_count": 5,
                   "had_window_pick": True,
                   "my_best_window_pick": {"name": "Elijah Ponder",
                                           "pts": 0.5,
                                           "phrase": "five tackles"},
                   "my_best_week_pick": None,
                   "remaining": [{"when": "Sunday 1 PM",
                                  "names": ["David Bailey"]}],
                   "remaining_base_names": ["David Bailey"],
                   "remaining_bonus_names": [],
                   "season_rank": 1, "season_total": 100.6},
        }

    def test_deterministic_per_seed(self):
        facts = self._facts("recap-test-1")
        self.assertEqual(_recap.write_recap(facts),
                         _recap.write_recap(facts))

    def test_voice_varies_across_seeds(self):
        seen = {_recap.write_recap(self._facts(f"recap-test-{i}"))
                for i in range(12)}
        self.assertGreaterEqual(len(seen), 2)


class TestDashboardRender(unittest.TestCase):
    def _ctx(self, recap):
        return {
            "member_name": "Adam Cassano", "week": 14,
            "week_live": False, "rank": 1, "total": 100.6, "gap": 0.0,
            "leader_name": "Adam Cassano", "next_lock": None,
            "season_pie": [], "week_pie": [], "recap": recap,
            "bonus": None, "token": "tok1", "subs_left": 2, "subs": [],
            "picks": [], "vs_cpu": None, "why_changed": [],
            "summary": [], "top5": [], "trend": [],
            "member": {"email_opt_in": 0, "phone": "", "sms_opt_in": 0,
                       "email": "", "auto_picks": 0},
            "auto_method": "Random", "receipts": [],
            "ticker": {"week": 14, "live": False, "entries": [],
                       "headline": "", "headline_id": None,
                       "sub_news": [], "leg1_news": [],
                       "corrections": [], "updated": "12:00 PM ET"},
            "request": SimpleNamespace(query_params={}),
        }

    def test_card_renders_above_my_picks(self):
        recap = {"label": "Thursday night · Week 14",
                 "text": "Elijah Ponder topped a low-scoring window.",
                 "vix_line": "Quiet window. I dislike sharing.",
                 "strip": {"week_points": 0.5, "leg1_short": "1+ sack",
                           "leg1_banked": False}}
        html = _main.templates.get_template("dashboard.html").render(
            self._ctx(recap))
        self.assertIn("MY RECAP", html)
        self.assertIn("Thursday night · Week 14", html)
        self.assertIn("Elijah Ponder topped", html)
        self.assertIn("Your week so far <b>0.5</b>", html)
        self.assertIn("Leg 1 · <b>1+ sack</b>", html)
        # Season rank/points live in the status strip only (2026-12-12.4),
        # not duplicated in the recap strip.
        self.assertIn('id="dash-rank">#1</span>', html)
        self.assertIn('id="dash-totalv" data-v="100.6">100.6</span> pts',
                      html)
        self.assertIn("VIX</span>", html)
        self.assertLess(html.index("MY RECAP"),
                        html.index("MY PICKS — WEEK 14"))
        self.assertIn('id="recap-card"', html)
        self.assertNotIn('id="recap-card" hidden', html)

    def test_card_hidden_when_no_recap(self):
        html = _main.templates.get_template("dashboard.html").render(
            self._ctx(None))
        # Collapsible card (Dec 16, 2026): the summary eyebrow is
        # always in the markup; with no recap the card stays hidden
        # and the body is empty.
        self.assertIn('id="recap-card" hidden', html)
        self.assertNotIn("recap-text", html.split('id="recap-card"')[1]
                         .split("MY PICKS")[0])


if __name__ == "__main__":
    unittest.main()
