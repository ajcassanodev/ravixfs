"""Tests for Telegram webhook delivery (2026-12-15.3).

Route secret check, handle_update dedupe, webhook-mode polling
no-op, handler-exception-still-200, and the setup script's
set/delete/info against a mocked Bot API. Route handler is called
directly (no TestClient in the venv); handle_update is exercised
end-to-end through the picks-bot test base. Run with:
    python3 tests/test_telegram_webhook.py
"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import main as _main  # noqa: E402
from app import telegram as _tg  # noqa: E402
from tests.test_telegram_bot import BotBase, _intent  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SECRET = "test-webhook-secret"


def _load_setup():
    spec = importlib.util.spec_from_file_location(
        "telegram_webhook_setup",
        ROOT / "poller" / "telegram_webhook_setup.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _DummyCon:
    def close(self):
        pass


class TestWebhookRoute(unittest.TestCase):
    def setUp(self):
        self.handled = []
        env = mock.patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_WEBHOOK_SECRET": SECRET})
        env.start()
        self.addCleanup(env.stop)
        for patcher in (
                mock.patch.object(
                    _tg, "handle_update",
                    side_effect=lambda con, upd: self.handled.append(upd)),
                mock.patch.object(_main._db, "connect",
                                  return_value=_DummyCon())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_wrong_secret_403_no_handling(self):
        resp = _main.telegram_webhook(
            {"update_id": 1, "message": {"text": "hi"}}, "wrong")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.handled, [])

    def test_missing_secret_header_403(self):
        resp = _main.telegram_webhook({"update_id": 1}, "")
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.handled, [])

    def test_no_secret_configured_route_disabled(self):
        with mock.patch.dict(os.environ,
                             {"TELEGRAM_WEBHOOK_SECRET": ""}):
            resp = _main.telegram_webhook({"update_id": 1}, SECRET)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.handled, [])

    def test_correct_secret_handles_update_200(self):
        update = {"update_id": 42, "message": {
            "text": "who do i have", "chat": {"id": 555}}}
        resp = _main.telegram_webhook(update, SECRET)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.handled, [update])

    def test_handler_exception_still_200(self):
        with mock.patch.object(_tg, "handle_update",
                               side_effect=RuntimeError("boom")):
            resp = _main.telegram_webhook({"update_id": 7}, SECRET)
        self.assertEqual(resp.status_code, 200)


class TestHandleUpdateDedupe(BotBase):
    def test_duplicate_update_id_skipped(self):
        self.pick("p1")
        self.llm_reply = _intent("question", question_kind="lineup")
        update = {"update_id": 100, "message": {
            "text": "who do i have", "chat": {"id": 555}}}
        _tg.handle_update(self.con, update)
        self.assertEqual(len(self.sent), 1)
        _tg.handle_update(self.con, dict(update))  # redelivery
        self.assertEqual(len(self.sent), 1)
        older = {"update_id": 99, "message": {
            "text": "who do i have", "chat": {"id": 555}}}
        _tg.handle_update(self.con, older)
        self.assertEqual(len(self.sent), 1)

    def test_webhook_and_poll_share_handling(self):
        # Same update shape via handle_update produces the proposal,
        # exactly as polling did in test_telegram_bot.
        self.llm_reply = _intent("add_player", player_in="Mafe")
        _tg.handle_update(self.con, {"update_id": 5, "message": {
            "text": "add mafe", "chat": {"id": 555}}})
        self.assertIn("Add Boye Mafe", self.last_text())
        self.assertEqual(self.picks(), set())


class TestWebhookModePolling(BotBase):
    def test_poll_updates_noop_in_webhook_mode(self):
        self.updates = [{"update_id": 1, "message": {
            "text": "who do i have", "chat": {"id": 555}}}]
        with mock.patch.dict(os.environ,
                             {"TELEGRAM_INBOUND": "webhook"}):
            self.assertEqual(_tg.inbound_mode(), "webhook")
            self.assertEqual(_tg.poll_updates(self.con), 0)
        self.assertEqual(self.sent, [])

    def test_inbound_mode_defaults_to_poll(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_INBOUND": ""}):
            self.assertEqual(_tg.inbound_mode(), "poll")
        with mock.patch.dict(os.environ,
                             {"TELEGRAM_INBOUND": "nonsense"}):
            self.assertEqual(_tg.inbound_mode(), "poll")


class TestSetupScript(unittest.TestCase):
    def setUp(self):
        self.setup = _load_setup()
        self.calls = []

        def fake_api(method, payload):
            self.calls.append((method, payload))
            if method == "getWebhookInfo":
                return {"url": "https://staging.ravixfs.com"
                               "/telegram/webhook",
                        "pending_update_count": 0}
            return True

        env = mock.patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_WEBHOOK_SECRET": SECRET})
        env.start()
        self.addCleanup(env.stop)
        api = mock.patch.object(_tg, "_api", side_effect=fake_api)
        api.start()
        self.addCleanup(api.stop)

    def test_set_webhook_payload(self):
        self.assertEqual(self.setup.main(["set"]), 0)
        method, payload = self.calls[-1]
        self.assertEqual(method, "setWebhook")
        self.assertEqual(payload["url"],
                         "https://staging.ravixfs.com/telegram/webhook")
        self.assertEqual(payload["secret_token"], SECRET)
        self.assertEqual(payload["allowed_updates"],
                         ["message", "callback_query"])
        self.assertFalse(payload["drop_pending_updates"])

    def test_set_without_secret_refuses(self):
        with mock.patch.dict(os.environ,
                             {"TELEGRAM_WEBHOOK_SECRET": ""}):
            self.assertEqual(self.setup.main(["set"]), 1)
        self.assertEqual(self.calls, [])

    def test_delete_webhook(self):
        self.assertEqual(self.setup.main(["delete"]), 0)
        method, payload = self.calls[-1]
        self.assertEqual(method, "deleteWebhook")
        self.assertFalse(payload["drop_pending_updates"])

    def test_info(self):
        self.assertEqual(self.setup.main(["info"]), 0)
        self.assertEqual(self.calls[-1][0], "getWebhookInfo")

    def test_bad_usage(self):
        self.assertEqual(self.setup.main([]), 2)
        self.assertEqual(self.setup.main(["bogus"]), 2)


if __name__ == "__main__":
    unittest.main()
