"""Tests for Telegram private messages (2026-12-12.7).

Link-code flow with mocked getUpdates, welcome send, Thursday reminder
targeting/dedup, lock warnings, toggle/disconnect/test endpoints,
blocked-bot handling, no-op without env, settings section hidden
without a bot username. Run with:
    python3 tests/test_telegram.py
"""
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db as _db  # noqa: E402
from app import main as _main  # noqa: E402
from app import telegram as _tg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
SEASON = 2026
ENV = {"TELEGRAM_BOT_TOKEN": "test-token",
       "TELEGRAM_BOT_USERNAME": "Prime5AlertsBot"}


def _fresh_db(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript((ROOT / "schema.sql").read_text())
    _db._migrate(con)
    _tg.ensure_tables(con)
    con.commit()
    return con


class TelegramBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        self.con = _fresh_db(self.db_path)
        self.sent = []  # (chat_id, text)
        self.updates = []

        def fake_api(method, payload):
            if method == "getUpdates":
                return list(self.updates)
            if method == "sendMessage":
                self.sent.append((payload["chat_id"], payload["text"]))
                return {"message_id": len(self.sent)}
            raise AssertionError(method)

        env = mock.patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        api = mock.patch.object(_tg, "_api", side_effect=fake_api)
        api.start()
        self.addCleanup(api.stop)

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def add_member(self, mid=1, name="Adam Cassano", token="tok1", **kw):
        cols = ["id", "name", "pick_token", "is_test"] + list(kw)
        vals = [mid, name, token, 1] + list(kw.values())
        self.con.execute(
            f"INSERT INTO members ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(vals))})", vals)
        self.con.commit()

    def member(self, mid=1):
        return dict(self.con.execute(
            "SELECT * FROM members WHERE id = ?", (mid,)).fetchone())

    def add_game(self, week, kickoff):
        self.con.execute(
            "INSERT INTO games (season, week, away_team, home_team, "
            "kickoff_utc) VALUES (?,?,?,?,?)",
            (SEASON, week, "BUF", "GB", kickoff.isoformat()))
        self.con.commit()

    def add_picks(self, mid, week, n):
        for i in range(n):
            self.con.execute(
                "INSERT INTO weekly_picks (member_id, season, week, "
                "player_id, submitted_at) VALUES (?,?,?,?,?)",
                (mid, SEASON, week, f"p{i}",
                 datetime.now(timezone.utc).isoformat()))
        self.con.commit()


class TestLinking(TelegramBase):
    def test_start_with_code_connects_and_welcomes(self):
        self.add_member()
        code = _tg.link_code_for(self.con, 1)
        self.assertNotEqual(code, "tok1")
        self.updates = [{"update_id": 10, "message": {
            "text": f"/start {code}", "chat": {"id": 555}}}]
        self.assertEqual(_tg.poll_updates(self.con), 1)
        m = self.member()
        self.assertEqual(m["telegram_chat_id"], "555")
        self.assertEqual(m["telegram_opt_in"], 1)
        self.assertIsNone(m["telegram_link_code"])  # code burned
        self.assertEqual(self.sent, [(555, _tg.WELCOME)])
        # Offset advanced past the update.
        row = self.con.execute(
            "SELECT value FROM telegram_state WHERE key='update_offset'"
        ).fetchone()
        self.assertEqual(row["value"], "11")

    def test_start_without_or_bad_code_is_polite_no_link(self):
        self.add_member()
        self.updates = [
            {"update_id": 1, "message": {"text": "/start",
                                         "chat": {"id": 777}}},
            {"update_id": 2, "message": {"text": "/start nope",
                                         "chat": {"id": 778}}},
        ]
        self.assertEqual(_tg.poll_updates(self.con), 0)
        self.assertIsNone(self.member()["telegram_chat_id"])
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Connect Telegram", self.sent[0][1])

    def test_stop_pauses_opt_in(self):
        self.add_member(telegram_chat_id="555", telegram_opt_in=1)
        self.updates = [{"update_id": 3, "message": {
            "text": "/stop", "chat": {"id": 555}}}]
        _tg.poll_updates(self.con)
        self.assertEqual(self.member()["telegram_opt_in"], 0)
        self.assertEqual(self.member()["telegram_chat_id"], "555")

    def test_connect_url_uses_username_and_code(self):
        self.add_member()
        url = _tg.connect_url(self.con, 1)
        self.assertTrue(url.startswith(
            "https://t.me/Prime5AlertsBot?start="))
        self.assertNotIn("tok1", url)


class TestReminders(TelegramBase):
    def _thursday(self):
        # Thu Dec 17, 2026, 9:05 AM ET (inside the reminder window).
        return datetime(2026, 12, 17, 9, 5, tzinfo=ET)

    def test_thursday_reminder_targeting_and_dedup(self):
        now = datetime.now(timezone.utc)
        self.add_game(15, now + timedelta(days=2))
        # Connected, opted in, 3 picks -> reminded.
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1)
        self.add_picks(1, 15, 3)
        # Connected but full lineup -> skipped.
        self.add_member(2, "Full", "tok2",
                        telegram_chat_id="556", telegram_opt_in=1)
        self.add_picks(2, 15, 5)
        # Connected but opted out -> skipped.
        self.add_member(3, "Out", "tok3",
                        telegram_chat_id="557", telegram_opt_in=0)
        # Not connected -> skipped.
        self.add_member(4, "None", "tok4")
        n = _tg.run_telegram_reminders(
            self.con, SEASON, self._thursday(), "https://staging.example")
        self.assertEqual(n, 1)
        self.assertEqual(len(self.sent), 1)
        chat, text = self.sent[0]
        self.assertEqual(chat, "555")
        self.assertIn("2 open pick slots", text)
        self.assertIn("3 of 5 made", text)
        self.assertIn("First lock:", text)
        self.assertIn("https://staging.example/submit/tok1", text)
        # Dedup: second run in the window sends nothing.
        n = _tg.run_telegram_reminders(
            self.con, SEASON, self._thursday(), "https://staging.example")
        self.assertEqual(n, 0)
        self.assertEqual(len(self.sent), 1)

    def test_reminder_outside_window_noop(self):
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1)
        wed = datetime(2026, 12, 16, 9, 5, tzinfo=ET)
        self.assertEqual(_tg.run_telegram_reminders(
            self.con, SEASON, wed, "https://x"), 0)
        self.assertEqual(self.sent, [])

    def test_blocked_bot_marks_disconnected(self):
        now = datetime.now(timezone.utc)
        self.add_game(15, now + timedelta(days=2))
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1)
        with mock.patch.object(_tg, "send_message",
                               side_effect=_tg.TelegramBlocked("x")):
            n = _tg.run_telegram_reminders(
                self.con, SEASON, self._thursday(), "https://x")
        self.assertEqual(n, 0)
        m = self.member()
        self.assertIsNone(m["telegram_chat_id"])
        self.assertEqual(m["telegram_opt_in"], 0)
        self.assertTrue(m["telegram_link_code"])  # fresh code rotated in

    def test_lock_warning_once_per_kickoff(self):
        now = datetime.now(timezone.utc)
        self.add_game(15, now + timedelta(minutes=30))
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1)
        self.add_picks(1, 15, 4)
        n = _tg.run_lock_warnings(self.con, SEASON, "https://x",
                                  now_utc=now)
        self.assertEqual(n, 1)
        self.assertIn("lock warning", self.sent[0][1])
        self.assertIn("1 open pick slot", self.sent[0][1])
        # Deduped on the next poller cycle.
        n = _tg.run_lock_warnings(self.con, SEASON, "https://x",
                                  now_utc=now + timedelta(minutes=15))
        self.assertEqual(n, 0)


class TestNoEnv(TelegramBase):
    def test_no_token_noop_everywhere(self):
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1)
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}):
            self.assertEqual(_tg.poll_updates(self.con), 0)
            self.assertFalse(_tg.send_message("555", "hi"))
            thu = datetime(2026, 12, 17, 9, 5, tzinfo=ET)
            self.assertEqual(_tg.run_telegram_reminders(
                self.con, SEASON, thu, "https://x"), 0)
            self.assertEqual(_tg.run_lock_warnings(
                self.con, SEASON, "https://x"), 0)
            self.assertEqual(_tg.run_recap_messages(
                self.con, SEASON, "https://x"), 0)
            self.assertEqual(_tg.run_score_alerts(self.con, SEASON), 0)
        self.assertEqual(self.sent, [])
        # No token: the no-backfill markers are not seeded either, so
        # configuring the bot later still can't blast old windows.
        self.assertIsNone(self.con.execute(
            "SELECT value FROM telegram_state "
            "WHERE key = 'recaps_since'").fetchone())
        self.assertIsNone(self.con.execute(
            "SELECT value FROM telegram_state "
            "WHERE key = 'score_alerts_watermark'").fetchone())

    def test_no_username_no_connect_url(self):
        self.add_member()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_USERNAME": ""}):
            self.assertEqual(_tg.bot_username(), "")
            self.assertEqual(_tg.connect_url(self.con, 1), "")


class TestRecapMessages(TelegramBase):
    """2026-12-12.10: personal MY RECAP + Vix line after each window
    closes. Week 14, 2026: Thu Dec 10 8:15 PM ET, Sun 1 / 4:25 /
    8:20 PM ET, Mon 8:15 PM ET (kickoffs in UTC below)."""

    SAT_NOON = datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc)
    SUN_5PM = datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc)
    MON_1AM = datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc)
    MON_9AM = datetime(2026, 12, 14, 14, 0, tzinfo=timezone.utc)
    TUE_1AM = datetime(2026, 12, 15, 6, 0, tzinfo=timezone.utc)
    TUE_9AM = datetime(2026, 12, 15, 14, 0, tzinfo=timezone.utc)
    BASE = "https://staging.example"

    def setUp(self):
        super().setUp()
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1)
        self.add_member(4, "CPU Smart", "tok4")
        for away, home, ko in [
                ("MIN", "NE", "2026-12-11T01:15:00+00:00"),
                ("DEN", "KC", "2026-12-13T18:00:00+00:00"),
                ("LV", "LAC", "2026-12-13T21:25:00+00:00"),
                ("BUF", "GB", "2026-12-14T01:20:00+00:00"),
                ("PIT", "JAX", "2026-12-15T01:15:00+00:00")]:
            self.con.execute(
                "INSERT INTO games VALUES (?, 14, ?, ?, ?)",
                (SEASON, away, home, ko))
        for pid, name, team in [("ponder", "Elijah Ponder", "NE"),
                                ("bailey", "David Bailey", "DEN"),
                                ("rousseau", "Greg Rousseau", "BUF"),
                                ("watt", "T.J. Watt", "PIT")]:
            self.con.execute(
                "INSERT INTO players (player_id, name, team, position, "
                "position_group, status) VALUES (?, ?, ?, 'LB', 'LB', "
                "'ACT')", (pid, name, team))
            self.con.execute(
                "INSERT INTO weekly_picks VALUES (1, ?, ?, 14, 'x', "
                "'manual', 0)", (pid, SEASON))
        self.con.execute(
            "INSERT INTO weekly_picks VALUES (4, 'ponder', ?, 14, 'x', "
            "'manual', 0)", (SEASON,))
        self.con.execute(
            "INSERT INTO bonus_challenges VALUES "
            "(?, 14, 'sacks', 1, '1+ sack by one player', 'x')",
            (SEASON,))
        self.con.commit()

    def stats(self, pid, **kw):
        cols = ["tackles", "sacks", "interceptions", "forced_fumbles",
                "fumble_recoveries", "safeties", "def_tds"]
        self.con.execute(
            f"INSERT INTO weekly_stats (player_id, season, week, "
            f"{', '.join(cols)}) VALUES (?, ?, 14, "
            f"{', '.join('?' * len(cols))})",
            (pid, SEASON, *[kw.get(c, 0) for c in cols]))
        self.con.commit()

    def run_recaps(self, now):
        return _tg.run_recap_messages(self.con, SEASON, self.BASE,
                                      now_utc=now)

    def test_window_close_sends_once_with_recap_vix_and_link(self):
        self.stats("ponder", tackles=5)          # Thursday, 0.5 pts
        # First run (deploy, Saturday) seeds the no-backfill marker:
        # Thursday's already-closed window is never blasted.
        self.assertEqual(self.run_recaps(self.SAT_NOON), 0)
        self.assertEqual(self.sent, [])
        self.stats("bailey", tackles=3, sacks=1)  # Sunday 1 PM, 2.3
        self.assertEqual(self.run_recaps(self.SUN_5PM), 1)
        chat, text = self.sent[0]
        self.assertEqual(chat, "555")
        self.assertTrue(text.startswith(
            "MY RECAP — Sunday 1 PM · Week 14"))
        self.assertIn("Bailey", text)
        self.assertIn("\n\nVIX: ", text)
        self.assertIn(f"Dashboard: {self.BASE}/submit/tok1", text)
        self.assertNotIn("Thursday", text.split("\n")[0])
        # Dedup across poller cycles/restarts.
        self.assertEqual(self.run_recaps(
            self.SUN_5PM + timedelta(minutes=15)), 0)
        self.assertEqual(len(self.sent), 1)
        rows = self.con.execute(
            "SELECT window_key FROM telegram_recaps").fetchall()
        self.assertEqual([r["window_key"] for r in rows],
                         ["2026-12-13:early"])

    def test_first_run_after_close_never_backfills(self):
        self.stats("ponder", tackles=5)
        self.stats("bailey", tackles=3, sacks=1)
        # Deploy lands after the Sunday 1 PM window already closed.
        self.assertEqual(self.run_recaps(self.SUN_5PM), 0)
        self.assertEqual(self.run_recaps(
            self.SUN_5PM + timedelta(minutes=15)), 0)
        self.assertEqual(self.sent, [])

    def test_late_night_hold_releases_in_morning(self):
        self.stats("ponder", tackles=5)
        self.stats("bailey", tackles=3, sacks=1)
        self.stats("rousseau", tackles=5)  # Sunday night, 0.5 pts
        self.assertEqual(self.run_recaps(self.SAT_NOON), 0)
        self.assertEqual(self.run_recaps(self.SUN_5PM), 1)  # Sun 1 PM
        # Sunday night closes 11:50 PM ET: held at 1 AM, and the
        # scoreless Sunday late window never becomes a recap.
        self.assertEqual(self.run_recaps(self.MON_1AM), 0)
        self.assertEqual(self.run_recaps(self.MON_9AM), 1)
        self.assertTrue(self.sent[-1][1].startswith(
            "MY RECAP — Sunday night · Week 14"))
        self.assertEqual(self.run_recaps(
            self.MON_9AM + timedelta(minutes=15)), 0)
        keys = [r["window_key"] for r in self.con.execute(
            "SELECT window_key FROM telegram_recaps ORDER BY sent_at")]
        self.assertNotIn("2026-12-13:late", keys)

    def test_final_window_held_until_tuesday_morning(self):
        self.stats("ponder", tackles=5)
        self.stats("bailey", tackles=3, sacks=1)
        self.stats("rousseau", tackles=5)
        self.stats("watt", tackles=3, sacks=2)  # Monday night
        self.assertEqual(self.run_recaps(self.SAT_NOON), 0)
        self.assertEqual(self.run_recaps(self.SUN_5PM), 1)
        self.assertEqual(self.run_recaps(self.MON_9AM), 1)  # SNF
        # Monday night closes 11:45 PM ET: held at 1 AM Tuesday.
        self.assertEqual(self.run_recaps(self.TUE_1AM), 0)
        self.assertEqual(self.run_recaps(self.TUE_9AM), 1)
        self.assertTrue(self.sent[-1][1].startswith(
            "MY RECAP — Week 14 final"))
        self.assertEqual(self.run_recaps(
            self.TUE_9AM + timedelta(minutes=15)), 0)

    def test_opted_out_and_disconnected_skipped(self):
        self.add_member(2, "Chris Cassano", "tok2",
                        telegram_chat_id="556", telegram_opt_in=0)
        self.add_member(3, "Tim Biroscak", "tok3")  # never connected
        self.stats("bailey", tackles=3, sacks=1)
        self.assertEqual(self.run_recaps(self.SAT_NOON), 0)
        self.assertEqual(self.run_recaps(self.SUN_5PM), 1)
        self.assertEqual([c for c, _t in self.sent], ["555"])

    def test_blocked_bot_marks_disconnected(self):
        self.stats("bailey", tackles=3, sacks=1)
        self.assertEqual(self.run_recaps(self.SAT_NOON), 0)
        with mock.patch.object(_tg, "send_message",
                               side_effect=_tg.TelegramBlocked("x")):
            self.assertEqual(self.run_recaps(self.SUN_5PM), 0)
        m = self.member()
        self.assertIsNone(m["telegram_chat_id"])
        self.assertEqual(m["telegram_opt_in"], 0)
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) AS c FROM telegram_recaps"
        ).fetchone()["c"], 0)

    def test_deliver_at_hold_rules(self):
        # Thu close 11:45 PM ET -> Fri 8 AM ET.
        self.assertEqual(
            _tg.recap_deliver_at(
                datetime(2026, 12, 11, 4, 45, tzinfo=timezone.utc)),
            datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc))
        # Sun 1 PM window close 4:30 PM ET -> immediate.
        close = datetime(2026, 12, 13, 21, 30, tzinfo=timezone.utc)
        self.assertEqual(_tg.recap_deliver_at(close), close)
        # SNF close 11:50 PM ET -> Mon 8 AM ET.
        self.assertEqual(
            _tg.recap_deliver_at(
                datetime(2026, 12, 14, 4, 50, tzinfo=timezone.utc)),
            datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc))


class TestScoreAlerts(TelegramBase):
    """2026-12-12.11: score alerts in three tiers, riding
    scoring_events. Week 14, Sunday Dec 13, 2026 early window."""

    NOW = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)
    T0 = "2026-12-13T18:40:00+00:00"
    T1 = "2026-12-13T18:50:00+00:00"

    def setUp(self):
        super().setUp()
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1,
                        telegram_connected_at="2026-12-12T20:00:00+00:00")
        self.add_member(4, "CPU Smart", "tok4")
        for pid, name, team in [("bailey", "David Bailey", "DEN"),
                                ("gordon", "Kyler Gordon", "CHI"),
                                ("watt", "T.J. Watt", "PIT"),
                                ("rousseau", "Greg Rousseau", "BUF"),
                                ("mafe", "Boye Mafe", "CIN"),
                                ("ponder", "Elijah Ponder", "NE")]:
            self.con.execute(
                "INSERT INTO players (player_id, name, team, position, "
                "position_group, status) VALUES (?, ?, ?, 'LB', 'LB', "
                "'ACT')", (pid, name, team))
        self.con.execute(
            "INSERT INTO bonus_challenges VALUES "
            "(?, 14, 'sacks', 1, '1+ sack by one player', 'x')",
            (SEASON,))
        self.con.commit()
        # First run seeds the no-backfill watermark.
        self.assertEqual(self.run_alerts(), 0)

    def run_alerts(self, now=None):
        return _tg.run_score_alerts(self.con, SEASON,
                                    now_utc=now or self.NOW)

    def pick(self, mid, pid, bonus=0):
        self.con.execute(
            "INSERT INTO weekly_picks VALUES (?, ?, ?, 14, 'x', "
            "'manual', ?)", (mid, pid, SEASON, bonus))
        self.con.commit()

    def stats(self, pid, **kw):
        cols = ["tackles", "sacks", "interceptions", "forced_fumbles",
                "fumble_recoveries", "safeties", "def_tds"]
        self.con.execute(
            f"INSERT INTO weekly_stats (player_id, season, week, "
            f"{', '.join(cols)}) VALUES (?, ?, 14, "
            f"{', '.join('?' * len(cols))})",
            (pid, SEASON, *[kw.get(c, 0) for c in cols]))
        self.con.commit()

    def event(self, pid, stat, old, new, pts, at=None):
        self.con.execute(
            "INSERT INTO scoring_events (player_id, season, week, "
            "stat_key, old_total, new_total, points_delta, game_id, "
            "created_at) VALUES (?, ?, 14, ?, ?, ?, ?, 'g', ?)",
            (pid, SEASON, stat, old, new, pts, at or self.T0))
        self.con.commit()

    def test_big_play_alert_with_leg1_and_vix_lead(self):
        self.pick(1, "bailey")
        self.pick(4, "ponder")
        self.stats("bailey", tackles=3, sacks=1)   # 2.3 pts
        self.stats("ponder", tackles=5)            # Vix base 0.5
        self.event("bailey", "sacks", 0, 1, 2.0)
        self.assertEqual(self.run_alerts(), 1)
        chat, text = self.sent[0]
        self.assertEqual(chat, "555")
        self.assertEqual(
            text,
            "SACK — David Bailey +2.0\n"
            "Week 14 total 2.3 · Leg 1 banked ✓ · "
            "You lead Vix by 1.8")
        # Dedup: next cycle sends nothing.
        self.assertEqual(self.run_alerts(
            self.NOW + timedelta(minutes=1)), 0)
        self.assertEqual(len(self.sent), 1)

    def test_leg1_flag_only_on_banking_play(self):
        self.pick(1, "bailey")
        self.stats("bailey", sacks=1)
        self.event("bailey", "sacks", 0, 1, 2.0)
        self.assertEqual(self.run_alerts(), 1)
        self.assertIn("Leg 1 banked ✓", self.sent[0][1])
        self.con.execute(
            "UPDATE weekly_stats SET sacks = 2 WHERE player_id='bailey'")
        self.con.commit()
        self.event("bailey", "sacks", 1, 2, 2.0, at=self.T1)
        self.assertEqual(self.run_alerts(
            self.NOW + timedelta(minutes=15)), 1)
        self.assertNotIn("Leg 1 banked", self.sent[1][1])

    def test_tiers_filter_tackles(self):
        self.add_member(2, "Chris Cassano", "tok2",
                        telegram_chat_id="556", telegram_opt_in=1,
                        telegram_alert_level="every",
                        telegram_connected_at="2026-12-12T20:00:00+00:00")
        self.add_member(3, "Tim Biroscak", "tok3",
                        telegram_chat_id="557", telegram_opt_in=1,
                        telegram_alert_level="off",
                        telegram_connected_at="2026-12-12T20:00:00+00:00")
        for mid in (1, 2, 3):
            self.pick(mid, "watt")
        self.stats("watt", tackles=1, sacks=1)
        self.event("watt", "tackles", 0, 1, 0.1)
        self.event("watt", "sacks", 0, 1, 2.0, at=self.T1)
        self.assertEqual(self.run_alerts(), 2)  # big + every, not off
        by_chat = dict(self.sent)
        self.assertNotIn("557", by_chat)
        # Big tier: sack only. Every score: tackle line too.
        self.assertEqual(by_chat["555"].count("\n"), 1)
        self.assertIn("SACK — T.J. Watt +2.0", by_chat["555"])
        self.assertNotIn("Tackle", by_chat["555"])
        self.assertIn("Tackle — T.J. Watt +0.1", by_chat["556"])
        self.assertIn("SACK — T.J. Watt +2.0", by_chat["556"])

    def test_tackle_only_every_score_format(self):
        self.con.execute(
            "UPDATE members SET telegram_alert_level='every' WHERE id=1")
        self.con.commit()
        self.pick(1, "watt")
        self.stats("watt", tackles=3)
        self.event("watt", "tackles", 2, 3, 0.1)
        self.assertEqual(self.run_alerts(), 1)
        self.assertEqual(
            self.sent[0][1],
            "Tackle — T.J. Watt +0.1 · Week 14 total 0.3")

    def test_pick_six_is_one_combined_message(self):
        self.pick(1, "gordon")
        self.stats("gordon", tackles=1, interceptions=1, def_tds=1)
        self.event("gordon", "interceptions", 0, 1, 3.0)
        self.event("gordon", "def_tds", 0, 1, 6.0)
        self.event("gordon", "tackles", 0, 1, 0.1)
        self.assertEqual(self.run_alerts(), 1)
        text = self.sent[0][1]
        self.assertIn("PICK-SIX — Kyler Gordon +9.0", text)
        self.assertEqual(text.count("Kyler Gordon"), 1)

    def test_half_sack_is_big_play(self):
        self.pick(1, "bailey")
        self.stats("bailey", sacks=0.5)
        self.event("bailey", "sacks", 0, 0.5, 1.0)
        self.assertEqual(self.run_alerts(), 1)
        self.assertIn("HALF SACK — David Bailey +1.0", self.sent[0][1])
        # Half a sack does not clear the 1+ sack challenge.
        self.assertNotIn("Leg 1 banked", self.sent[0][1])

    def test_multiple_plays_batch_into_one_message(self):
        self.pick(1, "bailey")
        self.pick(1, "gordon")
        self.stats("bailey", sacks=1)
        self.stats("gordon", interceptions=1)
        self.event("bailey", "sacks", 0, 1, 2.0)
        self.event("gordon", "interceptions", 0, 1, 3.0, at=self.T1)
        self.assertEqual(self.run_alerts(), 1)
        text = self.sent[0][1]
        self.assertIn("SACK — David Bailey +2.0", text)
        self.assertIn("INTERCEPTION — Kyler Gordon +3.0", text)
        self.assertIn("Week 14 total 5.0", text)

    def test_subbed_out_player_never_alerts(self):
        self.pick(1, "rousseau")
        self.stats("rousseau", tackles=2, sacks=1)
        self.stats("mafe", tackles=1, sacks=1)
        self.con.execute(
            "INSERT INTO weekly_subs (member_id, season, week, "
            "out_player_id, in_player_id, subbed_at, game_label, "
            "out_stats, in_stats) VALUES (1, ?, 14, 'rousseau', "
            "'mafe', 'x', 'Q2', ?, ?)",
            (SEASON,
             json.dumps({"tackles": 2, "sacks": 0}),
             json.dumps({"tackles": 1, "sacks": 0})))
        self.con.commit()
        # Rousseau's sack came after the sub; Mafe's counts.
        self.event("rousseau", "sacks", 0, 1, 2.0)
        self.event("mafe", "sacks", 0, 1, 2.0, at=self.T1)
        self.assertEqual(self.run_alerts(), 1)
        text = self.sent[0][1]
        self.assertIn("SACK — Boye Mafe +2.0", text)
        self.assertNotIn("Rousseau", text)

    def test_bonus_pick_alerts_but_never_banks_leg1(self):
        self.pick(1, "bailey", bonus=1)
        self.stats("bailey", sacks=1)
        self.event("bailey", "sacks", 0, 1, 2.0)
        self.assertEqual(self.run_alerts(), 1)
        self.assertIn("SACK — David Bailey +2.0", self.sent[0][1])
        self.assertNotIn("Leg 1 banked", self.sent[0][1])

    def test_tackle_banking_leg1_alerts_on_big_tier(self):
        self.con.execute(
            "UPDATE bonus_challenges SET kind='tackles', threshold=5, "
            "label='5+ tackles by one player'")
        self.con.commit()
        self.pick(1, "bailey")
        self.stats("bailey", tackles=5)
        self.event("bailey", "tackles", 4, 5, 0.1)
        self.assertEqual(self.run_alerts(), 1)
        self.assertIn("Leg 1 banked ✓", self.sent[0][1])

    def test_no_backfill_and_pre_connect_events_skipped(self):
        # Event exists before the first-ever run seeds the watermark.
        self.pick(1, "bailey")
        self.stats("bailey", sacks=2)
        self.event("bailey", "sacks", 0, 1, 2.0)
        self.con.execute(
            "DELETE FROM telegram_state "
            "WHERE key='score_alerts_watermark'")
        self.con.commit()
        self.assertEqual(self.run_alerts(), 0)
        self.assertEqual(self.run_alerts(
            self.NOW + timedelta(minutes=1)), 0)
        self.assertEqual(self.sent, [])
        # A member who connected after a play never hears about it.
        self.add_member(2, "Chris Cassano", "tok2",
                        telegram_chat_id="556", telegram_opt_in=1,
                        telegram_connected_at="2026-12-13T18:45:00+00:00")
        self.pick(2, "bailey")
        self.event("bailey", "sacks", 1, 2, 2.0, at=self.T0)
        self.assertEqual(self.run_alerts(
            self.NOW + timedelta(minutes=15)), 1)  # Adam only
        self.assertEqual([c for c, _t in self.sent], ["555"])

    def test_failed_send_retries_without_duplicate(self):
        self.pick(1, "bailey")
        self.stats("bailey", sacks=1)
        self.event("bailey", "sacks", 0, 1, 2.0)
        with mock.patch.object(_tg, "send_message",
                               return_value=False) as send:
            self.assertEqual(self.run_alerts(), 0)
            self.assertEqual(send.call_count, 1)
        # Watermark held: the retry sends it, once.
        self.assertEqual(self.run_alerts(
            self.NOW + timedelta(minutes=1)), 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.run_alerts(
            self.NOW + timedelta(minutes=2)), 0)

    def test_blocked_bot_marks_disconnected(self):
        self.pick(1, "bailey")
        self.stats("bailey", sacks=1)
        self.event("bailey", "sacks", 0, 1, 2.0)
        with mock.patch.object(_tg, "send_message",
                               side_effect=_tg.TelegramBlocked("x")):
            self.assertEqual(self.run_alerts(), 0)
        m = self.member()
        self.assertIsNone(m["telegram_chat_id"])
        self.assertEqual(m["telegram_opt_in"], 0)

    def test_opted_out_skipped(self):
        self.con.execute(
            "UPDATE members SET telegram_opt_in=0 WHERE id=1")
        self.con.commit()
        self.pick(1, "bailey")
        self.stats("bailey", sacks=1)
        self.event("bailey", "sacks", 0, 1, 2.0)
        self.assertEqual(self.run_alerts(), 0)
        self.assertEqual(self.sent, [])


class TestSettingsSection(unittest.TestCase):
    def _render(self, **over):
        ctx = {
            "settings_member": {"email_opt_in": 1, "email": "a@example.com",
                                "auto_picks": 0},
            "settings_token": "tok1", "settings_auto_method": "Vix",
            "settings_telegram_username": "",
            "settings_telegram_connected": False,
            "settings_telegram_opt_in": False,
            "settings_telegram_alert_level": "big",
            "settings_telegram_url": "",
        }
        ctx.update(over)
        return _main.templates.get_template("base.html").render(ctx)

    def test_hidden_without_username(self):
        html = self._render()
        self.assertNotIn('id="settingsTelegram"', html)
        self.assertNotIn("Text pick reminders", html)

    def test_connect_state(self):
        html = self._render(
            settings_telegram_username="Prime5AlertsBot",
            settings_telegram_url="https://t.me/Prime5AlertsBot?start=abc")
        self.assertIn("Telegram messages", html)
        self.assertIn("Connect Telegram", html)
        self.assertIn("https://t.me/Prime5AlertsBot?start=abc", html)
        self.assertIn("no phone number needed", html)
        # Both states render; the picker lives in the connected box,
        # which stays hidden until the member connects.
        self.assertIn('id="telegramConnected" hidden', html)

    def test_connected_state(self):
        html = self._render(
            settings_telegram_username="Prime5AlertsBot",
            settings_telegram_connected=True,
            settings_telegram_opt_in=True)
        self.assertIn("· Connected", html)
        self.assertIn('name="telegram_opt_in" value="1"', html)
        self.assertIn("Send test message", html)
        self.assertIn("Disconnect", html)
        self.assertIn(
            "Recaps after each window, lock warnings, and score "
            "alerts.", html)
        # Segmented picker, Big plays selected by default.
        self.assertIn("Score alerts", html)
        self.assertIn('value="off"', html)
        self.assertIn('value="big" checked', html)
        self.assertIn('value="every"', html)
        self.assertIn(
            "Big plays: sacks, turnovers, safeties, defensive TDs. "
            "Every score adds tackles too.", html)

    def test_picker_reflects_saved_level(self):
        html = self._render(
            settings_telegram_username="Prime5AlertsBot",
            settings_telegram_connected=True,
            settings_telegram_opt_in=True,
            settings_telegram_alert_level="every")
        self.assertIn('value="every" checked', html)
        self.assertNotIn('value="big" checked', html)

    def test_settings_js_fetch_urls_use_getattribute(self):
        # Regression (2026-12-12.9): the Telegram form's buttons are
        # named "action", which shadows the form's action property
        # (returns a RadioNodeList). Fetch URLs must come from
        # getAttribute('action') or they POST to
        # "/[object RadioNodeList]".
        html = self._render(
            settings_telegram_username="Prime5AlertsBot",
            settings_telegram_connected=True,
            settings_telegram_opt_in=True)
        self.assertIn("fetch(form.getAttribute('action')", html)
        self.assertIn("fetch(telegramForm.getAttribute('action')", html)
        # The forms themselves post to their real endpoints.
        self.assertIn('action="/submit/tok1/reminders"', html)
        self.assertIn('action="/submit/tok1/telegram"', html)
        self.assertIn('action="/submit/tok1/autopicks"', html)
        # No template anywhere derives a fetch URL from the bare
        # action property.
        bare = re.compile(r"fetch\(\s*[A-Za-z_$][\w$]*\.action\b")
        for tpl in (ROOT / "app" / "templates").glob("*.html"):
            self.assertIsNone(bare.search(tpl.read_text()),
                              f"bare form action fetch in {tpl.name}")


class TestEndpoints(TelegramBase):
    def setUp(self):
        super().setUp()
        self._orig_connect = _main._db.connect

        def connect():
            c = sqlite3.connect(self.db_path)
            c.row_factory = sqlite3.Row
            return c
        _main._db.connect = connect
        self.addCleanup(setattr, _main._db, "connect", self._orig_connect)
        self.add_member(1, telegram_chat_id="555", telegram_opt_in=1)

    @staticmethod
    def _req(json_accept=True):
        headers = {"accept": "application/json"} if json_accept else {}
        return SimpleNamespace(headers=headers)

    def test_toggle_save_json(self):
        resp = _main.save_telegram(self._req(), "tok1", action="save",
                                   telegram_opt_in="")
        body = json.loads(resp.body)
        self.assertTrue(body["ok"])
        self.assertFalse(body["telegram_opt_in"])
        self.assertEqual(self.member()["telegram_opt_in"], 0)
        # No level sent: the stored tier survives.
        self.assertEqual(body["telegram_alert_level"], "big")
        self.assertEqual(self.member()["telegram_alert_level"], "big")

    def test_alert_level_save_json(self):
        resp = _main.save_telegram(
            self._req(), "tok1", action="save", telegram_opt_in="1",
            telegram_alert_level="every")
        body = json.loads(resp.body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["telegram_alert_level"], "every")
        self.assertEqual(self.member()["telegram_alert_level"], "every")
        # A bogus level never overwrites the stored one.
        resp = _main.save_telegram(
            self._req(), "tok1", action="save", telegram_opt_in="1",
            telegram_alert_level="everything")
        self.assertEqual(json.loads(resp.body)["telegram_alert_level"],
                         "every")
        self.assertEqual(self.member()["telegram_alert_level"], "every")

    def test_disconnect_json_rotates_code(self):
        resp = _main.save_telegram(self._req(), "tok1",
                                   action="disconnect")
        body = json.loads(resp.body)
        self.assertTrue(body["ok"])
        self.assertFalse(body["connected"])
        self.assertIn("connect_url", body)
        m = self.member()
        self.assertIsNone(m["telegram_chat_id"])
        self.assertTrue(m["telegram_link_code"])

    def test_test_message_json(self):
        resp = _main.save_telegram(self._req(), "tok1", action="test")
        body = json.loads(resp.body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["test_sent"])
        self.assertEqual(self.sent, [("555", _tg.TEST_MESSAGE)])

    def test_test_blocked_disconnects(self):
        with mock.patch.object(_tg, "send_message",
                               side_effect=_tg.TelegramBlocked("x")):
            resp = _main.save_telegram(self._req(), "tok1", action="test")
        body = json.loads(resp.body)
        self.assertFalse(body["ok"])
        self.assertFalse(body["connected"])
        self.assertIsNone(self.member()["telegram_chat_id"])

    def test_plain_form_redirect_fallback(self):
        resp = _main.save_telegram(self._req(json_accept=False), "tok1",
                                   action="disconnect")
        self.assertEqual(resp.status_code, 303)
        self.assertIn("telegram=disconnected", resp.headers["location"])

    def test_reminders_save_preserves_dormant_sms(self):
        # Menu no longer sends phone/sms fields; stored values survive.
        self.con.execute(
            "UPDATE members SET phone = '+15855550123', sms_opt_in = 1 "
            "WHERE id = 1")
        self.con.commit()
        resp = _main.save_reminders(
            self._req(), "tok1", email="adam@example.com",
            email_opt_in="1")
        self.assertTrue(json.loads(resp.body)["ok"])
        m = self.member()
        self.assertEqual(m["phone"], "+15855550123")
        self.assertEqual(m["sms_opt_in"], 1)


class TestFastCheck(TelegramBase):
    """2026-12-12.8: 1-minute telegram-only check + overlap guard."""

    def _fast_module(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "telegram_fast", ROOT / "poller" / "telegram_fast.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.DB_PATH = self.db_path
        return mod

    def test_fast_path_links_and_welcomes_only(self):
        self.add_member()
        code = _tg.link_code_for(self.con, 1)
        self.updates = [{"update_id": 20, "message": {
            "text": f"/start {code}", "chat": {"id": 555}}}]
        fast = self._fast_module()
        with mock.patch.object(_tg, "run_telegram_reminders") as rem, \
                mock.patch.object(_tg, "run_lock_warnings") as warn, \
                mock.patch.object(_tg, "run_score_alerts",
                                  return_value=0) as alerts:
            self.assertEqual(fast.main(), 0)
        rem.assert_not_called()
        warn.assert_not_called()
        alerts.assert_called_once()
        m = self.member()
        self.assertEqual(m["telegram_chat_id"], "555")
        self.assertEqual(self.sent, [(555, _tg.WELCOME)])
        row = self.con.execute(
            "SELECT value FROM telegram_state WHERE key='update_offset'"
        ).fetchone()
        self.assertEqual(row["value"], "21")

    def test_fast_path_no_token_noop(self):
        fast = self._fast_module()
        fast.DB_PATH = os.path.join(self.tmp.name, "never-created.db")
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}):
            self.assertEqual(fast.main(), 0)
        self.assertFalse(os.path.exists(fast.DB_PATH))
        self.assertEqual(self.sent, [])

    def test_overlap_guard_skips_and_preserves_offset(self):
        self.add_member()
        code = _tg.link_code_for(self.con, 1)
        self.updates = [{"update_id": 30, "message": {
            "text": f"/start {code}", "chat": {"id": 555}}}]
        held = _tg._acquire_poll_lock(self.con)
        self.assertIsNotNone(held)
        try:
            # Second run (fast timer vs 15-min poller) skips entirely:
            # no getUpdates, no link, no offset write.
            self.assertEqual(_tg.poll_updates(self.con), 0)
            self.assertIsNone(self.member()["telegram_chat_id"])
            self.assertEqual(self.sent, [])
            row = self.con.execute(
                "SELECT value FROM telegram_state "
                "WHERE key='update_offset'").fetchone()
            self.assertIsNone(row)
        finally:
            held.close()
        # Lock released: the next run links and advances the offset.
        self.assertEqual(_tg.poll_updates(self.con), 1)
        self.assertEqual(self.member()["telegram_chat_id"], "555")
        row = self.con.execute(
            "SELECT value FROM telegram_state WHERE key='update_offset'"
        ).fetchone()
        self.assertEqual(row["value"], "31")

    def test_timer_units_run_every_minute(self):
        timer = (ROOT / "deploy" /
                 "ravixfs-staging-telegram.timer").read_text()
        self.assertIn("OnUnitActiveSec=1min", timer)
        service = (ROOT / "deploy" /
                   "ravixfs-staging-telegram.service").read_text()
        self.assertIn("poller/telegram_fast.py", service)
        self.assertIn("EnvironmentFile=/etc/ravixfs.env", service)
        self.assertIn(
            "Environment=RAVIXFS_DB=/opt/ravixfs-staging/ravixfs.db",
            service)


if __name__ == "__main__":
    unittest.main()
