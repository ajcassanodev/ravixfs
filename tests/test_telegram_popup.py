"""Tests for the Telegram connect popup (2026-12-15.4).

Popup renders only for members who have not connected Telegram and
have not permanently dismissed it; "Don't show again" persists
server-side; connect link carries the member's link code; store
links match the member's platform. Run with:
    python3 tests/test_telegram_popup.py
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db as _db  # noqa: E402
from app import main as _main  # noqa: E402
from app import telegram as _tg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
ENV = {"TELEGRAM_BOT_TOKEN": "test-token",
       "TELEGRAM_BOT_USERNAME": "Prime5AlertsBot"}
CONNECT = "https://t.me/Prime5AlertsBot?start=abc123"
APP_STORE = "https://apps.apple.com/app/telegram-messenger/id686449807"
PLAY = "https://play.google.com/store/apps/details?id=org.telegram.messenger"


def _render(**over):
    ctx = {
        "settings_member": {"email_opt_in": 1, "email": "a@example.com",
                            "auto_picks": 0},
        "settings_token": "tok1", "settings_auto_method": "Vix",
        "settings_telegram_username": "Prime5AlertsBot",
        "settings_telegram_connected": False,
        "settings_telegram_opt_in": False,
        "settings_telegram_alert_level": "big",
        "settings_telegram_url": CONNECT,
        "settings_telegram_popup": True,
        "settings_telegram_platform": "",
    }
    ctx.update(over)
    return _main.templates.get_template("base.html").render(ctx)


class TestPopupRender(unittest.TestCase):
    def test_renders_for_unconnected_member(self):
        html = _render()
        self.assertIn('id="tgPopOverlay"', html)
        self.assertIn("Manage your picks by message", html)
        self.assertIn("Nothing ever applies without your confirmation",
                      html)
        self.assertIn(CONNECT, html)
        self.assertIn("CONNECT TELEGRAM", html)
        self.assertIn("Maybe later", html)
        self.assertIn("Don't show again", html)
        self.assertIn('action="/submit/tok1/telegram-popup-dismiss"',
                      html)
        # Animated example chat + Adobe kit.
        self.assertIn("swap bailey for crosby", html)
        self.assertIn("use.typekit.net/oqa7sii.css", html)
        # Dismissal fetch must use getAttribute (2026-12-12.9).
        self.assertIn("fetch(form.getAttribute('action')", html)

    def test_absent_when_flag_off(self):
        # Connected members and permanent dismissals both arrive
        # here as popup=False from the context processor.
        html = _render(settings_telegram_popup=False)
        self.assertNotIn('id="tgPopOverlay"', html)
        self.assertNotIn("Manage your picks by message", html)

    def test_store_links_both_by_default(self):
        html = _render()
        self.assertIn(APP_STORE, html)
        self.assertIn(PLAY, html)
        self.assertIn("Don't have Telegram?", html)

    def test_store_link_ios_only(self):
        html = _render(settings_telegram_platform="ios")
        self.assertIn(APP_STORE, html)
        self.assertNotIn(PLAY, html)

    def test_store_link_android_only(self):
        html = _render(settings_telegram_platform="android")
        self.assertIn(PLAY, html)
        self.assertNotIn(APP_STORE, html)


class PopupBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "test.db")
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.executescript((ROOT / "schema.sql").read_text())
        _db._migrate(con)
        _tg.ensure_tables(con)
        con.commit()
        con.close()
        env = mock.patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        self._orig_connect = _main._db.connect

        def connect():
            c = sqlite3.connect(self.db_path)
            c.row_factory = sqlite3.Row
            return c
        _main._db.connect = connect
        self.addCleanup(setattr, _main._db, "connect",
                        self._orig_connect)
        tok = mock.patch.object(_main, "_request_pick_token",
                                return_value="tok1")
        tok.start()
        self.addCleanup(tok.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def add_member(self, **kw):
        cols = ["id", "name", "pick_token", "is_test"] + list(kw)
        vals = [1, "Adam Cassano", "tok1", 1] + list(kw.values())
        con = _main._db.connect()
        con.execute(
            f"INSERT INTO members ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(vals))})", vals)
        con.commit()
        con.close()

    def member(self):
        con = _main._db.connect()
        row = dict(con.execute(
            "SELECT * FROM members WHERE id = 1").fetchone())
        con.close()
        return row

    @staticmethod
    def _req(ua="", query=None, json_accept=True):
        headers = {"user-agent": ua}
        if json_accept:
            headers["accept"] = "application/json"
        return SimpleNamespace(headers=headers,
                               query_params=query or {})


class TestPopupTargeting(PopupBase):
    def test_unconnected_member_gets_popup(self):
        self.add_member()
        ctx = _main._settings_context(self._req())
        self.assertTrue(ctx["settings_telegram_popup"])
        self.assertIn("?start=", ctx["settings_telegram_url"])

    def test_connected_member_never_sees_it(self):
        self.add_member(telegram_chat_id="555", telegram_opt_in=1)
        ctx = _main._settings_context(self._req())
        self.assertFalse(ctx["settings_telegram_popup"])

    def test_dismissed_member_never_sees_it(self):
        self.add_member(telegram_popup_dismissed=1)
        ctx = _main._settings_context(self._req())
        self.assertFalse(ctx["settings_telegram_popup"])

    def test_disconnected_member_sees_it_again(self):
        # Connected once, disconnected since: chat id cleared, so
        # the popup returns unless permanently dismissed.
        self.add_member(telegram_chat_id=None, telegram_opt_in=0,
                        telegram_connected_at=None)
        ctx = _main._settings_context(self._req())
        self.assertTrue(ctx["settings_telegram_popup"])

    def test_preview_param_forces_for_connected_member(self):
        self.add_member(telegram_chat_id="555", telegram_opt_in=1)
        ctx = _main._settings_context(
            self._req(query={"telegram_popup": "preview"}))
        self.assertTrue(ctx["settings_telegram_popup"])
        self.assertIn("?start=", ctx["settings_telegram_url"])

    def test_platform_from_user_agent(self):
        self.add_member()
        ios = _main._settings_context(self._req(
            ua="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"))
        self.assertEqual(ios["settings_telegram_platform"], "ios")
        android = _main._settings_context(self._req(
            ua="Mozilla/5.0 (Linux; Android 15; Pixel 9)"))
        self.assertEqual(android["settings_telegram_platform"],
                         "android")
        desktop = _main._settings_context(self._req(
            ua="Mozilla/5.0 (Macintosh; Intel Mac OS X)"))
        self.assertEqual(desktop["settings_telegram_platform"], "")


class TestDismissEndpoint(PopupBase):
    def test_dismiss_persists_and_hides_popup(self):
        self.add_member()
        resp = _main.dismiss_telegram_popup(self._req(), "tok1")
        body = json.loads(resp.body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["dismissed"])
        self.assertEqual(self.member()["telegram_popup_dismissed"], 1)
        ctx = _main._settings_context(self._req())
        self.assertFalse(ctx["settings_telegram_popup"])

    def test_dismiss_redirect_fallback(self):
        self.add_member()
        resp = _main.dismiss_telegram_popup(
            self._req(json_accept=False), "tok1")
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.member()["telegram_popup_dismissed"], 1)

    def test_dismiss_bad_token_404(self):
        self.add_member()
        with self.assertRaises(Exception) as cm:
            _main.dismiss_telegram_popup(self._req(), "nope")
        self.assertEqual(getattr(cm.exception, "status_code", None),
                         404)


if __name__ == "__main__":
    unittest.main()
