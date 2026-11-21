"""Unit tests for ticker headline variety + the tie rule (2026-11-21.2).

_headline_for_window rotates voices per situation (seeded per window, so
the ticker never flickers on refresh) and never claims a sole lead when
the top of the leaderboard is tied. Regression case: Week 11 Thursday,
CPU Smart 6.4 tied with Chris Cassano 6.4 (both hold Will Anderson Jr.),
which live read "puts CPU Smart on top early". Run with:
    python3 tests/test_headlines.py
"""
import sqlite3
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import bonus as _bonus  # noqa: E402
from app import db as _db  # noqa: E402
from app import main as _main  # noqa: E402
from app import scoring as _scoring  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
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


class TestRealWindowShape(unittest.TestCase):
    """Nov 21, 2026 regression: _headline_seed read active['key'] as
    ((date, part), ko) but _week_windows stores (date, part), so
    key[0][0] raised TypeError on EVERY window and the ticker headline
    went blank (swallowed by _ticker_data). The tests above built the
    fabricated shape, so they never caught it."""

    def test_real_key_shape_returns_tie_headline(self):
        # key exactly as _week_windows builds it.
        a = _thursday_tie(key=(date(2026, 11, 19), "night"))
        h = _main._headline_for_window(11, a, False, SEASON)
        self.assertTrue(h)
        low = h.lower()
        self.assertTrue("tied" in low or "dead heat" in low, h)
        self.assertIn("CPU Smart", h)
        self.assertIn("Chris", h)
        self.assertNotIn("on top early", low)
        self.assertNotIn("into the lead", low)

    def test_seed_same_for_both_key_shapes(self):
        # Both shapes must seed identically — the voice picks the
        # earlier tests pinned stay the same.
        real = _thursday_tie(key=(date(2026, 11, 19), "night"))
        fab = _thursday_tie(key=((date(2026, 11, 19), "night"), None))
        self.assertEqual(
            _main._headline_seed(SEASON, 11, real).random(),
            _main._headline_seed(SEASON, 11, fab).random())

    def test_malformed_key_falls_back_to_label(self):
        # A missing or malformed key must never raise — the label seeds it.
        for bad in (None, "bogus", (None,), (date(2026, 11, 19),)):
            a = dict(_thursday_tie(key=(date(2026, 11, 19), "night")))
            a["key"] = bad
            h = _main._headline_for_window(11, a, False, SEASON)
            self.assertTrue(h, f"bad key {bad!r}")
            self.assertTrue(
                "tied" in h.lower() or "dead heat" in h.lower(), h)


def _e2e_con():
    """In-memory DB with the real schema, like test_vs_cpu.py."""
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    with open(ROOT / "schema.sql") as f:
        con.executescript(f.read())
    _db._migrate(con)
    con.commit()
    return con


def _seed_week11(con):
    """Week 11 as it was live Nov 21: Smart + Chris banked 6.4 Thursday
    on Will Anderson Jr.; Adam holds a Sunday player (0.0 so far).

    Kickoffs are relative to now so the test holds whenever it runs:
    the Thursday game closed ~30h ago, the Sunday game is ~24h out
    (so Thursday is the latest closed window with points, not final).
    """
    con.execute(
        "INSERT INTO members (id, name, pick_token, is_test) VALUES "
        "(1, 'Adam Cassano', 't-adam', 0), "
        "(2, 'Chris Cassano', 't-chris', 0), "
        "(3, 'CPU Smart', 't-smart', 1), "
        "(4, 'CPU Random', 't-rand', 1)")
    con.execute(
        "INSERT INTO players (player_id, name, team, position, "
        "position_group, status) VALUES "
        "('anderson', 'Will Anderson Jr.', 'HOU', 'DE', 'DL', 'ACT'), "
        "('watt', 'T.J. Watt', 'PIT', 'DE', 'DL', 'ACT')")
    now = datetime.now(timezone.utc)
    thu = (now - timedelta(hours=30)).isoformat()
    sun = (now + timedelta(hours=24)).isoformat()
    con.execute(
        "INSERT INTO games (season, week, away_team, home_team, "
        "kickoff_utc) VALUES "
        "(?, 11, 'IND', 'HOU', ?), (?, 11, 'PIT', 'PHI', ?)",
        (SEASON, thu, SEASON, sun))
    for mid, pid in ((3, "anderson"), (2, "anderson"), (1, "watt")):
        con.execute(
            "INSERT INTO weekly_picks (member_id, player_id, season, "
            "week, submitted_at, source, is_bonus) VALUES "
            "(?, ?, ?, 11, '2026-11-19T12:00:00+00:00', 'manual', 0)",
            (mid, pid, SEASON))
    con.execute(
        "INSERT INTO weekly_stats (player_id, season, week, tackles, "
        "sacks, interceptions, forced_fumbles, fumble_recoveries, "
        "safeties, def_tds) VALUES "
        "('anderson', ?, 11, 4, 1, 0, 0, 0, 1, 0)",
        (SEASON,))
    con.commit()


def _e2e_entries(con):
    entries, member_lines = [], {}
    for mid, name in con.execute("SELECT id, name FROM members ORDER BY name"):
        pts, lines = _scoring.member_week_points(con, mid, SEASON, 11)
        entries.append({"name": name, "points": pts})
        member_lines[name] = lines
    entries.sort(key=lambda e: e["points"], reverse=True)
    return entries, member_lines


class TestTickerHeadlineEndToEnd(unittest.TestCase):
    """The headline through the real window-building path
    (_week_windows -> _headline_for_window, and _ticker_data) on a
    seeded DB — the gap the Nov 21 blank-ticker regression slipped
    through."""

    def test_ticker_headline_names_the_tie(self):
        con = _e2e_con()
        _seed_week11(con)
        entries, member_lines = _e2e_entries(con)
        self.assertEqual([e["points"] for e in entries],
                         [6.4, 6.4, 0.0, 0.0])
        h = _main._ticker_headline(con, SEASON, 11, entries, member_lines)
        self.assertTrue(h)
        low = h.lower()
        # Some tie voices name the tied members, some just say dead heat;
        # either way it must read as a tie, never a sole lead.
        self.assertTrue("tied" in low or "dead heat" in low, h)
        self.assertNotIn("on top early", low)
        self.assertNotIn("into the lead", low)

    def test_ticker_data_headline_and_news_post(self):
        con = _e2e_con()
        _seed_week11(con)
        d = _main._ticker_data(con, SEASON, include_test=True)
        h = d["headline"]
        self.assertTrue(h)
        low = h.lower()
        self.assertTrue("tied" in low or "dead heat" in low, h)
        self.assertIsNotNone(d["headline_id"])
        rows = con.execute(
            "SELECT headline FROM news_posts WHERE season = ? AND week = ?",
            (SEASON, 11)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["headline"], h)
        self.assertTrue(
            "tied" in rows[0]["headline"].lower()
            or "dead heat" in rows[0]["headline"].lower(),
            rows[0]["headline"])


def _seed_week12(con):
    """Week 12 with two Leg 1 banks on live_stats rows (no finals):
    Chris's Roquan Smith clears the 5-tackle challenge in the closed
    Sunday 1 PM window; Tim's Fred Warner clears it in the open Sunday
    night window. Kickoffs relative to now: the 1 PM game closed ~30h
    ago, the night game kicked off ~1h ago (close ~2.5h out), the
    Monday game is ~24h out so the pick week stays 12. Both hit
    players also record a sack so the window's top player clears 1.0
    pts (the headline's player clause needs it)."""
    con.execute(
        "INSERT INTO members (id, name, pick_token, is_test) VALUES "
        "(1, 'Adam Cassano', 't-adam', 0), "
        "(2, 'Chris Cassano', 't-chris', 0), "
        "(3, 'Tim Biroscak', 't-tim', 0), "
        "(4, 'CPU Smart', 't-smart', 1), "
        "(5, 'CPU Random', 't-rand', 1)")
    con.execute(
        "INSERT INTO players (player_id, name, team, position, "
        "position_group, status) VALUES "
        "('smith', 'Roquan Smith', 'BAL', 'LB', 'LB', 'ACT'), "
        "('warner', 'Fred Warner', 'SF', 'LB', 'LB', 'ACT'), "
        "('watt', 'T.J. Watt', 'PIT', 'DE', 'DL', 'ACT')")
    now = datetime.now(timezone.utc)
    sun1 = (now - timedelta(hours=30)).isoformat()
    snf = (now - timedelta(hours=1)).isoformat()
    mnf = (now + timedelta(hours=24)).isoformat()
    con.execute(
        "INSERT INTO games (season, week, away_team, home_team, "
        "kickoff_utc) VALUES "
        "(?, 12, 'CLE', 'BAL', ?), (?, 12, 'SEA', 'SF', ?), "
        "(?, 12, 'PIT', 'CIN', ?)",
        (SEASON, sun1, SEASON, snf, SEASON, mnf))
    for mid, pid in ((2, "smith"), (3, "warner"), (1, "watt")):
        con.execute(
            "INSERT INTO weekly_picks (member_id, player_id, season, "
            "week, submitted_at, source, is_bonus) VALUES "
            "(?, ?, ?, 12, '2026-11-29T12:00:00+00:00', 'manual', 0)",
            (mid, pid, SEASON))
    con.execute(
        "INSERT INTO bonus_challenges (season, week, kind, threshold, "
        "label, drawn_at) VALUES (?, 12, 'tackles', 5, "
        "'5+ tackles by one player', '2026-11-24T00:00:00+00:00')",
        (SEASON,))
    for pid in ("smith", "warner"):
        con.execute(
            "INSERT INTO live_stats (player_id, season, week, tackles, "
            "sacks, interceptions, forced_fumbles, fumble_recoveries, "
            "safeties, def_tds, solo_tackles, pass_defended) VALUES "
            "(?, ?, 12, 5, 1, 0, 0, 0, 0, 0, 0, 0)",
            (pid, SEASON))
    con.commit()


def _leg1_posts(con, week=12):
    return con.execute(
        "SELECT * FROM news_posts WHERE season = ? AND week = ? "
        "AND kind = 'leg1' ORDER BY id", (SEASON, week)).fetchall()


class TestCompletedChallenge(unittest.TestCase):
    """Completed challenges in the headlines (2026-11-21.5): a Leg 1
    bank shows live in the ticker as COMPLETED CHALLENGE, gets a quick
    Prime5 Wire announcement per banker, and folds into the window's
    headline + recap at close. Driven through the real paths
    (_ticker_data, _headline_for_window, _ensure_news_posts) on a
    seeded DB."""

    def test_live_ticker_item_and_announcement_posts(self):
        con = _e2e_con()
        _seed_week12(con)
        d = _main._ticker_data(con, SEASON, include_test=True)
        # The open night window's bank scrolls live; the closed 1 PM
        # window's bank already folded into its (published) recap.
        items = d["leg1_news"]
        self.assertEqual(len(items), 1, items)
        self.assertIn("Tim", items[0]["text"])
        self.assertIn("Fred Warner", items[0]["text"])
        # It is Tim's bank, not Chris's — Chris's player must not appear
        # (his name may still appear as the first banker in a "joins …"
        # voice, which is correct).
        self.assertNotIn("Roquan Smith", items[0]["text"])
        # One announcement post per banker, each naming its member.
        posts = _leg1_posts(con)
        self.assertEqual(len(posts), 2)
        by_member = {}
        for ev in _bonus.leg1_events(con, SEASON, 12):
            post = next(p for p in posts if p["id"] == ev["post_id"])
            by_member[ev["member_name"]] = post
        self.assertEqual(set(by_member), {"Chris Cassano", "Tim Biroscak"})
        self.assertIn("Chris", by_member["Chris Cassano"]["headline"])
        self.assertIn("Tim", by_member["Tim Biroscak"]["headline"])
        self.assertIn("Roquan Smith", by_member["Chris Cassano"]["body"])
        self.assertIn("Leg 2 is now unlocked",
                      by_member["Chris Cassano"]["body"])

    def test_item_leaves_once_window_report_published(self):
        con = _e2e_con()
        _seed_week12(con)
        d = _main._ticker_data(con, SEASON, include_test=True)
        self.assertEqual(len(d["leg1_news"]), 1)
        # Simulate the night window's recap going out (what
        # _ensure_news_posts does at close): the item must leave.
        wk = con.execute(
            "SELECT window_key FROM bonus_leg1_events WHERE member_id = 3"
            ).fetchone()["window_key"]
        con.execute(
            "INSERT INTO news_posts (season, week, window_key, kind, "
            "headline, body, author, created_at) VALUES "
            "(?, 12, ?, 'auto', 'x', '', 'Prime5 Wire', "
            "'2026-11-29T00:00:00Z')", (SEASON, wk))
        con.commit()
        d2 = _main._ticker_data(con, SEASON, include_test=True)
        self.assertEqual(d2["leg1_news"], [])

    def test_no_duplicates_on_repeated_builds(self):
        con = _e2e_con()
        _seed_week12(con)
        for _ in range(3):
            _main._ticker_data(con, SEASON, include_test=True)
        n_ev = con.execute(
            "SELECT COUNT(*) AS n FROM bonus_leg1_events").fetchone()["n"]
        self.assertEqual(n_ev, 2)
        self.assertEqual(len(_leg1_posts(con)), 2)

    def test_wording_deterministic_and_varied(self):
        con = _e2e_con()
        _seed_week12(con)
        d1 = _main._ticker_data(con, SEASON, include_test=True)
        d2 = _main._ticker_data(con, SEASON, include_test=True)
        self.assertEqual([i["text"] for i in d1["leg1_news"]],
                         [i["text"] for i in d2["leg1_news"]])
        # Same member+window always reads the same; different members
        # read differently across a sweep (seeded per member).
        first = lambda n: n.split()[0]
        challenge = {"kind": "tackles", "threshold": 5}
        seen = set()
        for mid in range(1, 25):
            ev = {"member_id": mid, "member_name": "Member",
                  "player_name": "Roquan Smith", "value": 5,
                  "window_key": "2026-11-29:early", "stat_key": "tackles"}
            seen.add(_main._leg1_ticker_text(
                SEASON, 12, ev, 3, "Chris", first, challenge))
        self.assertGreaterEqual(len(seen), 2, seen)

    def test_foldin_in_headline_and_recap(self):
        con = _e2e_con()
        _seed_week12(con)
        d = _main._ticker_data(con, SEASON, include_test=True)
        h = d["headline"]
        self.assertIn("Chris", h)
        tail = h.split(" — ")[-1].lower()
        self.assertTrue(
            "completes the challenge" in tail
            or "clears the challenge" in tail
            or tail.endswith("banks it"), h)
        rows = con.execute(
            "SELECT body FROM news_posts WHERE season = ? AND week = 12 "
            "AND kind = 'auto'", (SEASON,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("Completed challenges:", rows[0]["body"])
        self.assertIn("Chris Cassano", rows[0]["body"])
        self.assertIn("Roquan Smith", rows[0]["body"])

    def test_foldin_unit(self):
        a = _thursday_tie()
        a["leg1"] = [{"member_name": "Chris Cassano",
                      "player_name": "Will Anderson Jr.", "value": 5,
                      "window_key": "2026-11-19:night",
                      "stat_key": "tackles"}]
        h = _main._headline_for_window(11, a, False, SEASON)
        tail = h.split(" — ")[-1].lower()
        self.assertTrue(
            "completes the challenge" in tail
            or "clears the challenge" in tail
            or tail.endswith("banks it"), h)
        # No events: the headline is exactly the base headline.
        h2 = _main._headline_for_window(11, _thursday_tie(), False, SEASON)
        a2 = _thursday_tie()
        a2["leg1"] = []
        self.assertEqual(
            h2, _main._headline_for_window(11, a2, False, SEASON))


class TestSoloTacklesFinalsOnly(unittest.TestCase):
    """A solo-tackles challenge cannot bank on live-only stats: Tank01
    never supplies the column, so the bank waits for finals."""

    def _seed(self, con):
        con.execute(
            "INSERT INTO members (id, name, pick_token, is_test) VALUES "
            "(1, 'Adam Cassano', 't-adam', 0), "
            "(2, 'Chris Cassano', 't-chris', 0)")
        con.execute(
            "INSERT INTO players (player_id, name, team, position, "
            "position_group, status) VALUES "
            "('warner', 'Fred Warner', 'SF', 'LB', 'LB', 'ACT'), "
            "('watt', 'T.J. Watt', 'PIT', 'DE', 'DL', 'ACT')")
        now = datetime.now(timezone.utc)
        snf = (now - timedelta(hours=1)).isoformat()
        mnf = (now + timedelta(hours=24)).isoformat()
        con.execute(
            "INSERT INTO games (season, week, away_team, home_team, "
            "kickoff_utc) VALUES "
            "(?, 12, 'SEA', 'SF', ?), (?, 12, 'PIT', 'CIN', ?)",
            (SEASON, snf, SEASON, mnf))
        con.execute(
            "INSERT INTO weekly_picks (member_id, player_id, season, "
            "week, submitted_at, source, is_bonus) VALUES "
            "(2, 'warner', ?, 12, '2026-11-29T12:00:00+00:00', 'manual', 0)",
            (SEASON,))
        con.execute(
            "INSERT INTO bonus_challenges (season, week, kind, threshold, "
            "label, drawn_at) VALUES (?, 12, 'solo_tackles', 4, "
            "'4+ solo tackles by one player', '2026-11-24T00:00:00+00:00')",
            (SEASON,))
        # Tank01-style live row: tackles + a sack, but solo_tackles 0 —
        # the live feed cannot supply the column.
        con.execute(
            "INSERT INTO live_stats (player_id, season, week, tackles, "
            "sacks, interceptions, forced_fumbles, fumble_recoveries, "
            "safeties, def_tds, solo_tackles, pass_defended) VALUES "
            "('warner', ?, 12, 6, 1, 0, 0, 0, 0, 0, 0, 0)", (SEASON,))
        con.commit()

    def test_no_bank_on_live_only(self):
        con = _e2e_con()
        self._seed(con)
        _main._ticker_data(con, SEASON, include_test=True)
        self.assertEqual(
            con.execute("SELECT COUNT(*) AS n FROM bonus_leg1_events")
            .fetchone()["n"], 0)
        self.assertEqual(len(_leg1_posts(con)), 0)

    def test_bank_once_finals_land(self):
        con = _e2e_con()
        self._seed(con)
        _main._ticker_data(con, SEASON, include_test=True)
        con.execute(
            "INSERT INTO weekly_stats (player_id, season, week, tackles, "
            "sacks, interceptions, forced_fumbles, fumble_recoveries, "
            "safeties, def_tds, solo_tackles, pass_defended) VALUES "
            "('warner', ?, 12, 6, 1, 0, 0, 0, 0, 0, 4, 0)", (SEASON,))
        con.commit()
        d = _main._ticker_data(con, SEASON, include_test=True)
        self.assertEqual(
            con.execute("SELECT COUNT(*) AS n FROM bonus_leg1_events")
            .fetchone()["n"], 1)
        self.assertEqual(len(_leg1_posts(con)), 1)
        self.assertEqual(len(d["leg1_news"]), 1)
        self.assertIn("Chris", d["leg1_news"][0]["text"])


if __name__ == "__main__":
    unittest.main()
