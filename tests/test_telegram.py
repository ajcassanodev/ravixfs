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
        self.assertEqual(self.sent, [])

    def test_no_username_no_connect_url(self):
        self.add_member()
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_USERNAME": ""}):
            self.assertEqual(_tg.bot_username(), "")
            self.assertEqual(_tg.connect_url(self.con, 1), "")


class TestSettingsSection(unittest.TestCase):
    def _render(self, **over):
        ctx = {
            "settings_member": {"email_opt_in": 1, "email": "a@example.com",
                                "auto_picks": 0},
            "settings_token": "tok1", "settings_auto_method": "Vix",
            "settings_telegram_username": "",
            "settings_telegram_connected": False,
            "settings_telegram_opt_in": False,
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

    def test_connected_state(self):
        html = self._render(
            settings_telegram_username="Prime5AlertsBot",
            settings_telegram_connected=True,
            settings_telegram_opt_in=True)
        self.assertIn("· Connected", html)
        self.assertIn('name="telegram_opt_in" value="1"', html)
        self.assertIn("Send test message", html)
        self.assertIn("Disconnect", html)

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
                mock.patch.object(_tg, "run_lock_warnings") as warn:
            self.assertEqual(fast.main(), 0)
        rem.assert_not_called()
        warn.assert_not_called()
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
