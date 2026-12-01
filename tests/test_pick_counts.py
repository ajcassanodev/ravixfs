"""Unit tests for live pick counts on the projections page (2026-12-01).

_pick_counts: per-player member counts for the current week — weekly
picks plus sub-ins, each member once per player, CPU Smart/Random
excluded. Template: the gold "×N picked" pill after the name, hidden
when the count is 0. Run with: python3 tests/test_pick_counts.py
"""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import main as main_mod  # noqa: E402

SEASON = 2026
WEEK = 13


def _con(with_subs=True):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute(
        "CREATE TABLE members (id INTEGER PRIMARY KEY, name TEXT, "
        "pick_token TEXT)")
    con.execute(
        "CREATE TABLE weekly_picks (member_id INTEGER, player_id TEXT, "
        "season INTEGER, week INTEGER, submitted_at TEXT, source TEXT, "
        "is_bonus INTEGER DEFAULT 0)")
    if with_subs:
        con.execute(
            "CREATE TABLE weekly_subs (id INTEGER PRIMARY KEY, "
            "member_id INTEGER, season INTEGER, week INTEGER, "
            "out_player_id TEXT, in_player_id TEXT, out_stats TEXT, "
            "in_stats TEXT, subbed_at TEXT)")
    for mid, name in ((1, "Adam Cassano"), (2, "Chris Cassano"),
                      (3, "CPU Smart"), (4, "CPU Random")):
        con.execute("INSERT INTO members VALUES (?, ?, ?)",
                    (mid, name, f"tok{mid}"))
    con.commit()
    return con


def _pick(con, member_id, player_id):
    con.execute(
        "INSERT INTO weekly_picks (member_id, player_id, season, week,"
        " submitted_at, source) VALUES (?, ?, ?, ?, 'x', 'manual')",
        (member_id, player_id, SEASON, WEEK))


def _sub(con, member_id, out_player_id, in_player_id):
    con.execute(
        "INSERT INTO weekly_subs (member_id, season, week,"
        " out_player_id, in_player_id, out_stats, in_stats, subbed_at)"
        " VALUES (?, ?, ?, ?, ?, '{}', '{}', 'x')",
        (member_id, SEASON, WEEK, out_player_id, in_player_id))


class TestPickCounts(unittest.TestCase):
    def test_counts_members_and_excludes_cpu(self):
        con = _con()
        _pick(con, 1, "P1")
        _pick(con, 1, "P2")
        _pick(con, 2, "P1")
        _pick(con, 3, "P1")  # CPU Smart — not counted
        _pick(con, 3, "P2")
        _pick(con, 4, "P2")  # CPU Random — not counted
        self.assertEqual(main_mod._pick_counts(con, SEASON, WEEK),
                         {"P1": 2, "P2": 1})

    def test_sub_ins_counted_and_member_counted_once(self):
        con = _con()
        _pick(con, 1, "P1")
        _sub(con, 1, "P1", "P2")  # Adam subbed P1 out for P2
        _pick(con, 2, "P2")
        self.assertEqual(main_mod._pick_counts(con, SEASON, WEEK),
                         {"P1": 1, "P2": 2})

    def test_empty_week_returns_empty(self):
        self.assertEqual(main_mod._pick_counts(_con(), SEASON, WEEK), {})

    def test_picks_only_fallback_when_no_subs_table(self):
        con = _con(with_subs=False)
        _pick(con, 1, "P1")
        _pick(con, 2, "P1")
        self.assertEqual(main_mod._pick_counts(con, SEASON, WEEK),
                         {"P1": 2})

    def test_other_weeks_not_counted(self):
        con = _con()
        con.execute(
            "INSERT INTO weekly_picks (member_id, player_id, season,"
            " week, submitted_at, source) VALUES (1, 'P9', 2026, 12,"
            " 'x', 'manual')")
        self.assertEqual(main_mod._pick_counts(con, SEASON, WEEK), {})


def _row(player_id, name, pick_count, state="open", chip=None, badge=None):
    return {
        "player_id": player_id, "name": name, "team": "PIT",
        "position": "OLB", "proj_pts": 4.18, "adj_pts": 3.87,
        "opponent": "HOU",
        "avg": {"tkl": 5.0, "sacks": 0.5, "ff": 0.1, "fr": 0.1,
                "ints": 0.0, "tds": 0.0},
        "season_pts": 41.0, "state": state, "chip": chip, "badge": badge,
        "pick_count": pick_count,
    }


class TestPickCountPill(unittest.TestCase):
    def test_template_renders_pill_after_name(self):
        template = main_mod.templates.get_template("projections.html")
        html = template.render({
            "week": WEEK, "through": 12, "member": {"name": "Adam Cassano"},
            "token": "tok1", "notice": "", "picks": [], "cap": 7,
            "sort": "proj", "dir": "", "pos": "", "q": "",
            "sort_links": [
                {"label": "PLAYER", "url": "#", "active": False, "arrow": ""},
                {"label": "PROJ", "url": "#", "active": True, "arrow": "▼"},
            ],
            "rows": [
                _row("P1", "T.J. Watt", 2,
                     chip={"kind": "ok", "label": "Ready"},
                     badge={"kind": "bad",
                            "text": "tough matchup vs HOU"}),
                _row("P2", "Kyler Gordon", 0,
                     chip={"kind": "out", "label": "Inactive"}),
            ],
            "scoring": {"tackles": 0.1, "sacks": 2, "forced_fumbles": 3,
                        "fumble_recoveries": 3, "interceptions": 3,
                        "safeties": 4, "def_tds": 6},
        })
        # Counted player: pill visible, right after the name button.
        self.assertIn('class="pickcount" data-pid="P1"', html)
        self.assertIn("×2 picked", html)
        self.assertLess(html.index(">T.J. Watt</button>"),
                        html.index("×2 picked"))
        # Zero-count player: pill present but hidden, never a bare "×0".
        self.assertIn('class="pickcount" data-pid="P2" hidden', html)
        self.assertIn("hidden>×0 picked</span>", html)


if __name__ == "__main__":
    unittest.main()
