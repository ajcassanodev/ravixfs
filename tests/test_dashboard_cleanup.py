"""Tests for the football dashboard cleanup + Vix line (2026-12-12.4).

Layout order (ticker -> status strip -> donuts -> recap/Vix -> MY
PICKS -> closed collapsibles), settings menu forms/state and JSON
endpoints, status-strip record for opted-in vs non-opted-in members,
compact bonus lines, and Vix's writer (composed fallback, mocked
Ember path, cache, backoff). Run with:
    python3 tests/test_dashboard_cleanup.py
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import bonus as _bonus  # noqa: E402
from app import db as _db  # noqa: E402
from app import main as _main  # noqa: E402
from app import recap as _recap  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEASON = 2026


def _ctx(**over):
    ctx = {
        "member_name": "Adam Cassano", "week": 14, "week_live": False,
        "rank": 1, "total": 101.1, "gap": 0.0,
        "leader_name": "Adam Cassano",
        "next_lock": {"matchup": "BUF @ GB", "label": "Sun 1:00 PM"},
        "season_pie": [], "week_pie": [],
        "recap": {"label": "Thursday night · Week 14",
                  "text": "Charles Demmings headlined Thursday night "
                          "for Vix.",
                  "vix_line": "Everyone chases sacks. I chase the ball.",
                  "strip": {"week_points": 0.5, "leg1_short": "1+ sack",
                            "leg1_banked": False}},
        "bonus": {"challenge": {"label": "1+ sack by one player"},
                  "leg1": {"banked": False, "hit_player": None, "pct": 75},
                  "leg2": {"locked": True, "mine": 0.5, "smart": 3.1,
                           "pct": 40},
                  "gamble": {"can_choose": False, "choice": None,
                             "lock_label": "Mon 8:15 PM"},
                  "projected_next": 0, "available": 0, "usable_week": 15},
        "token": "tok1", "subs_left": 2, "subs": [], "picks": [],
        "vs_cpu": {"opted_in": True, "opt_in_week": 10, "is_smart": False,
                   "record": "2-2", "ties": 0, "streak_label": "L1"},
        "why_changed": [], "summary": [], "top5": [], "trend": [],
        "receipts": [],
        "settings_member": {"email_opt_in": 1, "phone": "+15855550123",
                            "sms_opt_in": 0, "email": "a@example.com",
                            "auto_picks": 0},
        "settings_token": "tok1", "settings_auto_method": "Vix",
        "ticker": {"week": 14, "live": False, "entries": [],
                   "headline": "", "headline_id": None, "sub_news": [],
                   "leg1_news": [], "corrections": [],
                   "updated": "12:00 PM ET"},
        "request": SimpleNamespace(query_params={}),
    }
    ctx.update(over)
    return ctx


def _render(**over):
    return _main.templates.get_template("dashboard.html").render(_ctx(**over))


class TestLayout(unittest.TestCase):
    def test_order_ticker_recap_strip_donuts_picks_collapsibles(self):
        # MY RECAP sits directly under the ticker (Adam, 2026-12-12.6),
        # ahead of the status strip.
        html = _render()
        order = [html.index('id="ticker"'),
                 html.index('recap-eyebrow">MY RECAP'),
                 html.index("status-strip"),
                 html.index("donut-grid"),
                 html.index("MY PICKS — WEEK 14"),
                 html.index('id="scoring-detail"'),
                 html.index('id="league-trend"')]
        self.assertEqual(order, sorted(order))

    def test_strip_opted_in_record_and_subline(self):
        html = _render()
        self.assertIn("vs Vix 2–2 L1", html)
        self.assertIn("Leading the league · vs Vix recording since Week 10",
                      html)
        self.assertIn("WEEK 14", html)
        self.assertIn("Next lock Sun 1:00 PM", html)
        self.assertNotIn("VS CPU SMART", html.split("status-strip")[1])

    def test_strip_ties_shown_when_nonzero(self):
        html = _render(vs_cpu={"opted_in": True, "opt_in_week": 10,
                               "is_smart": False, "record": "2-1",
                               "ties": 1, "streak_label": "W1"})
        self.assertIn("vs Vix 2–1–1 W1", html)

    def test_strip_non_opted_in_omits_record_keeps_opt_in(self):
        html = _render(vs_cpu={"opted_in": False, "opt_in_week": None,
                               "is_smart": False, "record": "—",
                               "ties": 0, "streak_label": "—"})
        self.assertIn('id="dash-vs" hidden', html)
        self.assertNotIn("vs Vix 2", html)
        self.assertIn("Track my record vs Vix", html)
        self.assertIn('action="/submit/tok1/vs-cpu-opt-in"', html)

    def test_donuts_present_side_by_side(self):
        html = _render()
        self.assertIn("SEASON POINTS — WHERE THEY COME FROM", html)
        self.assertIn("THIS WEEK — WHERE THEY COME FROM", html)
        self.assertIn('id="dash-d1"', html)
        self.assertIn('id="dash-d2"', html)

    def test_recap_vix_line_and_deduped_strip(self):
        html = _render()
        self.assertIn('<span class="vix-tag">VIX</span>', html)
        self.assertIn("Everyone chases sacks. I chase the ball.", html)
        # Recap card only: it now sits above the status strip (.6),
        # so slice to the strip, not to MY PICKS.
        recap = html.split('id="recap-card"')[1].split("status-strip")[0]
        self.assertIn("Your week so far <b>0.5</b>", recap)
        self.assertNotIn("Season <b", recap)
        self.assertNotIn("101.1", recap)

    def test_bonus_two_leg_lines_no_banner(self):
        html = _render()
        self.assertNotIn("bonus-banner", html)
        self.assertIn("Leg 1 — 1+ sack by one player", html)
        self.assertIn("Leg 2 — Beat Vix", html)
        self.assertIn("LOCKED until Leg 1", html)
        # Release banner may explain the rename; dashboard surfaces
        # themselves say Vix.
        self.assertNotIn("Beat CPU Smart", html)
        self.assertNotIn("beat CPU Smart", html)

    def test_gamble_full_size_only_when_actionable(self):
        bonus = _ctx()["bonus"]
        bonus["leg1"] = {"banked": True, "hit_player": "David Bailey",
                         "pct": 100}
        bonus["leg2"] = {"locked": False, "mine": 2.8, "smart": 3.1,
                         "pct": 45}
        bonus["gamble"] = {"can_choose": True, "choice": None,
                           "lock_label": "Mon 8:15 PM"}
        html = _render(bonus=bonus)
        self.assertIn("gamble-banner", html)
        self.assertIn("beat Vix and take <b>2</b>", html)
        self.assertIn("Cash Out", html)
        self.assertIn("Ride it", html)

    def test_collapsibles_present_and_closed(self):
        html = _render()
        self.assertIn('<details class="dash-collapse" id="scoring-detail">',
                      html)
        self.assertIn('<details class="dash-collapse" id="league-trend">',
                      html)
        self.assertNotIn('<details class="dash-collapse" id="scoring-detail" open',
                         html)
        self.assertIn("WHY MY SCORE CHANGED", html)
        self.assertIn("MY SCORING SUMMARY", html)
        self.assertIn("TOP PERFORMERS", html)
        self.assertIn("WEEKLY TREND", html)

    def test_settings_cards_gone_menu_present_with_state(self):
        html = _render()
        self.assertNotIn("PICK REMINDERS", html)
        self.assertNotIn("AUTO-PICKS</div>", html)
        self.assertIn('id="settingsBtn"', html)
        self.assertIn('id="settingsPanel" hidden', html)
        self.assertIn('action="/submit/tok1/reminders"', html)
        self.assertIn('action="/submit/tok1/autopicks"', html)
        self.assertIn("Email pick reminders", html)
        # SMS rows left the menu in 2026-12-12.7 (Telegram replaced
        # them; hidden here because no bot username is configured).
        self.assertNotIn("Text pick reminders", html)
        self.assertNotIn('id="settingsTelegram"', html)
        self.assertIn("Auto-pick my lineup", html)
        # Saved state reflects: email on, text/auto off.
        self.assertIn('aria-label="Email pick reminders"', html)
        self.assertIn('name="email_opt_in" value="1"', html)
        self.assertIn('name="auto_picks" value="0"', html)
        self.assertIn('value="a@example.com"', html)
        self.assertIn('id="settingsSave"', html)
        self.assertIn('id="settingsDone"', html)


class TestSettingsStacking(unittest.TestCase):
    """Regression (2026-12-12.5): the open settings panel rendered
    BEHIND the ticker/status strip/donuts/recap. The header is a
    stacking context, so the panel's z-index only orders it within
    the header; when header, ticker, banner, main and footer all
    shared z-index:1, the later siblings painted over the panel.
    The header must outrank every content sibling, stay below the
    player-card overlay / scoring toasts, and main/.wrap must not
    create stacking contexts that would cap those overlays."""

    @classmethod
    def setUpClass(cls):
        cls.css = (ROOT / "app" / "static" / "style.css").read_text()

    def _rule(self, selector):
        import re
        m = re.search(r"(?m)^" + re.escape(selector) + r"\{([^}]*)\}",
                      self.css)
        self.assertIsNotNone(m, f"no rule for {selector}")
        return m.group(1)

    def _z(self, selector):
        import re
        m = re.search(r"z-index:\s*(-?\d+)", self._rule(selector))
        return int(m.group(1)) if m else None

    def test_header_above_content_below_overlays(self):
        header_z = self._z("header")
        self.assertIsNotNone(header_z)
        self.assertIn("position:relative", self._rule("header"))
        for sibling in (".ticker", ".release-banner", "main", "footer"):
            z = self._z(sibling)
            self.assertTrue(
                z is None or z < header_z,
                f"{sibling} z-index {z} would paint over the header "
                f"(z-index {header_z}) and its settings panel")
        for overlay in (".pcard-overlay", "#scoring-toasts"):
            self.assertGreater(self._z(overlay), header_z)

    def test_main_and_wrap_create_no_stacking_context(self):
        # A z-index here would cap the fixed overlays inside main
        # below the header, whatever their own z-index says.
        self.assertIsNone(self._z("main"))
        self.assertIsNone(self._z(".wrap"))

    def test_panel_positioned_within_header(self):
        rule = self._rule(".settings-panel")
        self.assertIn("position:absolute", rule)
        self.assertIsNotNone(self._z(".settings-panel"))


class TestSettingsEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.executescript((ROOT / "schema.sql").read_text())
        _db._migrate(con)
        con.execute(
            "INSERT INTO members (id, name, pick_token, is_test) "
            "VALUES (1, 'Adam Cassano', 'tok1', 1)")
        con.commit()
        con.close()
        self._orig_connect = _main._db.connect

        def connect():
            c = sqlite3.connect(self.db_path)
            c.row_factory = sqlite3.Row
            return c
        _main._db.connect = connect

    def tearDown(self):
        _main._db.connect = self._orig_connect
        self.tmp.cleanup()

    def _member(self):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT * FROM members WHERE id = 1").fetchone()
        con.close()
        return dict(row)

    @staticmethod
    def _req(json_accept=True):
        headers = {"accept": "application/json"} if json_accept else {}
        return SimpleNamespace(headers=headers)

    def test_reminders_json_save_and_state(self):
        resp = _main.save_reminders(
            self._req(), "tok1", phone="(585) 555-0123", sms_opt_in="1",
            email="adam@example.com", email_opt_in="1")
        body = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["email"], "adam@example.com")
        self.assertTrue(body["sms_opt_in"])
        member = self._member()
        self.assertEqual(member["email"], "adam@example.com")
        self.assertEqual(member["email_opt_in"], 1)
        self.assertEqual(member["sms_opt_in"], 1)
        self.assertTrue(member["phone"])

    def test_reminders_json_bad_phone(self):
        resp = _main.save_reminders(
            self._req(), "tok1", phone="123", sms_opt_in="1",
            email="", email_opt_in="")
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(json.loads(resp.body)["ok"])

    def test_reminders_plain_form_redirect_fallback(self):
        resp = _main.save_reminders(
            self._req(json_accept=False), "tok1", phone="",
            sms_opt_in="", email="adam@example.com", email_opt_in="1")
        self.assertEqual(resp.status_code, 303)
        self.assertIn("reminders=saved", resp.headers["location"])

    def test_autopicks_json_save_and_state(self):
        resp = _main.save_autopicks(self._req(), "tok1", auto_picks="1")
        self.assertTrue(json.loads(resp.body)["auto_picks"])
        self.assertEqual(self._member()["auto_picks"], 1)
        resp = _main.save_autopicks(
            self._req(json_accept=False), "tok1", auto_picks="")
        self.assertEqual(resp.status_code, 303)
        self.assertIn("autopicks=saved", resp.headers["location"])
        self.assertEqual(self._member()["auto_picks"], 0)


def _vix_facts(**over):
    facts = {
        "seed": "vix-2026-14-2026-12-10:thu-1", "member_id": 1,
        "window_key": "2026-12-10:thu", "season_year": 2026, "week": 14,
        "is_final": False, "window_name": "Thursday night",
        "window_label": "Thursday night", "member_first": "Adam",
        "member_week_points": 0.5, "vix_week_points": 3.1, "margin": 2.6,
        "vix_top_player": {"name": "Charles Demmings", "pts": 3.1,
                           "phrase": "an interception"},
        "member_best_window_pick": {"name": "Elijah Ponder", "pts": 0.5,
                                    "phrase": "five tackles"},
        "remaining_names": ["David Bailey", "T.J. Watt"],
        "leg1": {"short": "1+ sack", "my_banked": False},
        "vs_record": {"wins": 2, "losses": 2, "ties": 0,
                      "streak": "L1", "opt_in_week": 10},
    }
    facts.update(over)
    return facts


class _Resp:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def _ok(text):
    return _Resp({"choices": [{"message": {"role": "assistant",
                                           "content": text}}],
                  "usage": {"prompt_tokens": 200,
                            "completion_tokens": 30}})


class TestVixWriter(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self._env = {k: os.environ.get(k)
                     for k in ("MODEL_API_KEY", "RECAP_MODEL")}
        _recap._backoff_until = 0.0

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _recap._backoff_until = 0.0
        self.con.close()

    def test_composed_fallback_grounded_no_exclamation(self):
        os.environ.pop("MODEL_API_KEY", None)
        for i in range(12):
            line = _recap.write_vix(_vix_facts(seed=f"vix-{i}"), self.con)
            self.assertNotIn("!", line)
            self.assertNotIn("CPU Smart", line)
            self.assertTrue(line.endswith("."))

    def test_composed_variety_and_determinism(self):
        seen = {_recap.compose_vix(_vix_facts(seed=f"vix-{i}"))
                for i in range(12)}
        self.assertGreaterEqual(len(seen), 3)
        self.assertEqual(_recap.compose_vix(_vix_facts()),
                         _recap.compose_vix(_vix_facts()))

    def test_composed_final_tenth(self):
        line = _recap.compose_vix(_vix_facts(
            is_final=True, member_week_points=7.3, vix_week_points=7.2,
            margin=-0.1, remaining_names=[]))
        self.assertIn("7.3 to 7.2", line)
        self.assertNotIn("!", line)

    def test_llm_path_and_cache(self):
        os.environ["MODEL_API_KEY"] = "test-key"
        os.environ.pop("RECAP_MODEL", None)
        text = "Demmings. Interception, 3.1 points. I chase the ball."
        with mock.patch.object(_recap.urllib.request, "urlopen",
                               side_effect=lambda *a, **k: _ok(text)) as call:
            first = _recap.write_vix(_vix_facts(), self.con)
            second = _recap.write_vix(_vix_facts(), self.con)
        self.assertEqual(first, text)
        self.assertEqual(second, text)
        self.assertEqual(call.call_count, 1)  # second served from cache
        row = self.con.execute("SELECT text FROM vix_cache").fetchone()
        self.assertEqual(row["text"], text)

    def test_llm_prompt_is_vix_voice_and_grounded(self):
        os.environ["MODEL_API_KEY"] = "test-key"
        seen = {}

        def fake(req, timeout=None):
            seen["payload"] = json.loads(req.data.decode("utf-8"))
            return _ok("I lead you 3.1 to 0.5. The ball finds me.")

        with mock.patch.object(_recap.urllib.request, "urlopen",
                               side_effect=fake):
            _recap.write_vix(_vix_facts(), self.con)
        system = seen["payload"]["messages"][0]["content"]
        user = seen["payload"]["messages"][1]["content"]
        self.assertIn("You are Vix", system)
        self.assertIn("no exclamation marks", system)
        self.assertIn("Charles Demmings", user)
        self.assertIn('"vix_week_points": 3.1', user)
        self.assertNotIn("member_id", user)

    def test_llm_failure_falls_back_and_backs_off(self):
        os.environ["MODEL_API_KEY"] = "test-key"

        def boom(*a, **k):
            raise OSError("down")

        with mock.patch.object(_recap.urllib.request, "urlopen",
                               side_effect=boom) as call:
            first = _recap.write_vix(_vix_facts(), self.con)
            second = _recap.write_vix(_vix_facts(), self.con)
        self.assertEqual(first, _recap.compose_vix(_vix_facts()))
        self.assertEqual(second, first)
        self.assertEqual(call.call_count, 1)  # backoff, no retry per poll
        # Composed fallback is never cached.
        _recap.ensure_tables(self.con)
        self.assertIsNone(
            self.con.execute("SELECT * FROM vix_cache").fetchone())


class TestRecapCardVix(unittest.TestCase):
    """Integration: Thursday Demmings interception for CPU Smart reads
    as Vix in the recap prose and produces a Vix line."""

    def test_card_says_vix_and_carries_line(self):
        os.environ.pop("MODEL_API_KEY", None)
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript((ROOT / "schema.sql").read_text())
        _db._migrate(con)
        for mid, name in [(1, "Adam Cassano"), (4, "CPU Smart")]:
            con.execute(
                "INSERT INTO members (id, name, pick_token, is_test) "
                "VALUES (?, ?, ?, 1)", (mid, name, f"tok{mid}"))
        for pid, name, team in [("ponder", "Elijah Ponder", "NE"),
                                ("demmings", "Charles Demmings", "MIN"),
                                ("bailey", "David Bailey", "DEN")]:
            con.execute(
                "INSERT INTO players (player_id, name, team, position, "
                "position_group, status) VALUES (?, ?, ?, 'LB', 'LB', "
                "'ACT')", (pid, name, team))
        for away, home, ko in [
                ("MIN", "NE", "2026-12-11T01:15:00+00:00"),
                ("DEN", "KC", "2026-12-13T18:00:00+00:00")]:
            con.execute("INSERT INTO games VALUES (?, 14, ?, ?, ?)",
                        (SEASON, away, home, ko))
        for mid, pid in [(1, "ponder"), (1, "bailey"), (4, "demmings")]:
            con.execute(
                "INSERT INTO weekly_picks VALUES (?, ?, ?, 14, 'x', "
                "'manual', 0)", (mid, pid, SEASON))
        con.execute(
            "INSERT INTO bonus_challenges VALUES "
            "(?, 14, 'sacks', 1, '1+ sack by one player', 'x')", (SEASON,))
        con.execute(
            "INSERT INTO weekly_stats (player_id, season, week, tackles, "
            "sacks, interceptions, forced_fumbles, fumble_recoveries, "
            "safeties, def_tds) VALUES ('ponder', ?, 14, 5, 0, 0, 0, 0, "
            "0, 0)", (SEASON,))
        con.execute(
            "INSERT INTO weekly_stats (player_id, season, week, tackles, "
            "sacks, interceptions, forced_fumbles, fumble_recoveries, "
            "safeties, def_tds) VALUES ('demmings', ?, 14, 1, 0, 1, 0, "
            "0, 0, 0)", (SEASON,))
        con.commit()
        member = con.execute(
            "SELECT * FROM members WHERE id = 1").fetchone()
        bonus = _bonus.bonus_status(con, 1, SEASON, 14)
        vs_cpu = {"opted_in": True, "opt_in_week": 10, "record": "2-2",
                  "ties": 0, "streak_label": "L1"}
        card = _main._recap_card(
            con, member, SEASON, 14, 0.5, 1, 101.1, bonus,
            now=datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc),
            vs_cpu=vs_cpu)
        self.assertIsNotNone(card)
        self.assertIn("Vix", card["text"])
        self.assertNotIn("CPU Smart", card["text"])
        self.assertTrue(card["vix_line"])
        self.assertNotIn("CPU Smart", card["vix_line"])
        self.assertNotIn("season_rank", card["strip"])
        self.assertNotIn("season_total", card["strip"])
        con.close()


if __name__ == "__main__":
    unittest.main()
