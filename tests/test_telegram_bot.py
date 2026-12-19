"""Tests for the Telegram picks bot (2026-12-15.2).

Mocked LLM intent parsing + mocked Bot API: add+confirm applies,
cancel/expired/double-confirm apply nothing (or once), locked player
rejected, ambiguous name asks, unlinked sender refused, questions
answered from DB facts, no-key fallback. Run with:
    python3 tests/test_telegram_bot.py
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db as _db  # noqa: E402
from app import telegram as _tg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SEASON = 2026
WEEK = 15
ENV = {"TELEGRAM_BOT_TOKEN": "test-token",
       "TELEGRAM_BOT_USERNAME": "RavixSportsBot",
       "MODEL_API_KEY": "test-model-key"}


def _intent(kind, player_in=None, player_out=None, question_kind=None):
    return json.dumps({"intent": kind, "player_in": player_in,
                       "player_out": player_out,
                       "question_kind": question_kind})


class BotBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = sqlite3.connect(os.path.join(self.tmp.name, "t.db"))
        self.con.row_factory = sqlite3.Row
        self.con.executescript((ROOT / "schema.sql").read_text())
        _db._migrate(self.con)
        _tg.ensure_tables(self.con)
        self.sent = []       # sendMessage payloads
        self.callbacks = []  # answerCallbackQuery payloads
        self.updates = []
        self.llm_reply = _intent("unknown")

        def fake_api(method, payload):
            if method == "getUpdates":
                return list(self.updates)
            if method == "sendMessage":
                self.sent.append(payload)
                return {"message_id": len(self.sent)}
            if method == "answerCallbackQuery":
                self.callbacks.append(payload)
                return True
            if method == "editMessageReplyMarkup":
                return True
            if method == "sendChatAction":
                return True
            raise AssertionError(method)

        env = mock.patch.dict(os.environ, ENV)
        env.start()
        self.addCleanup(env.stop)
        for patcher in (
                mock.patch.object(_tg, "_api", side_effect=fake_api),
                mock.patch.object(
                    _tg._recap, "llm_chat",
                    side_effect=lambda *a, **k: self.llm_reply),
                # No live feed in tests: kickoff-window fallback only.
                mock.patch.object(_tg._gamestate, "fetch_states",
                                  return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self._seed()

    def tearDown(self):
        self.con.close()
        self.tmp.cleanup()

    def _seed(self):
        now = datetime.now(timezone.utc)
        self.con.execute(
            "INSERT INTO members (id, name, pick_token, is_test, "
            "telegram_chat_id, telegram_opt_in) "
            "VALUES (1, 'Adam Cassano', 'tok1', 1, '555', 1)")
        self.con.execute(
            "INSERT INTO members (id, name, pick_token, is_test) "
            "VALUES (99, 'Vix', 'tokcpu', 1)")
        players = [
            ("p1", "Boye Mafe", "SEA", "DE", "DL", "ACT"),
            ("p2", "Greg Rousseau", "BUF", "DE", "DL", "INA"),
            ("p3", "Micah Parsons", "GB", "LB", "LB", "ACT"),
            ("p4", "T.J. Watt", "PIT", "LB", "LB", "ACT"),
            ("p5", "John Smith", "BUF", "CB", "DB", "ACT"),
            ("p6", "James Smith", "GB", "S", "DB", "ACT"),
            ("p7", "Chris Jones", "KC", "DT", "DL", "ACT"),
        ]
        self.con.executemany(
            "INSERT INTO players (player_id, name, team, position, "
            "position_group, status) VALUES (?,?,?,?,?,?)", players)
        games = [
            ("BUF", "GB", now + timedelta(days=2)),
            ("SEA", "PIT", now + timedelta(days=2, hours=3)),
            ("KC", "DEN", now - timedelta(hours=1)),  # already locked
        ]
        for away, home, ko in games:
            self.con.execute(
                "INSERT INTO games (season, week, away_team, home_team, "
                "kickoff_utc) VALUES (?,?,?,?,?)",
                (SEASON, WEEK, away, home, ko.isoformat()))
        self.con.commit()

    # ------------------------------------------------------------ helpers

    def pick(self, pid, mid=1):
        self.con.execute(
            "INSERT INTO weekly_picks (member_id, player_id, season, "
            "week, submitted_at) VALUES (?,?,?,?,?)",
            (mid, pid, SEASON, WEEK,
             datetime.now(timezone.utc).isoformat()))
        self.con.commit()

    def picks(self, mid=1):
        return {r["player_id"] for r in self.con.execute(
            "SELECT player_id FROM weekly_picks WHERE member_id = ? "
            "AND season = ? AND week = ?", (mid, SEASON, WEEK))}

    def _next_id(self):
        self._uid = getattr(self, "_uid", 0) + 1
        return self._uid

    def message(self, text, chat_id=555):
        self.updates = [{"update_id": self._next_id(), "message": {
            "text": text, "chat": {"id": chat_id}}}]
        _tg.poll_updates(self.con)

    def tap(self, data, chat_id=555):
        self.updates = [{"update_id": self._next_id(),
                         "callback_query": {
                             "id": "cb1", "data": data,
                             "message": {"message_id": 7,
                                         "chat": {"id": chat_id}}}}]
        _tg.poll_updates(self.con)

    def last_text(self):
        return self.sent[-1]["text"]

    def confirm_data(self):
        keyboard = self.sent[-1]["reply_markup"]["inline_keyboard"][0]
        assert keyboard[0]["text"] == "Confirm"
        assert keyboard[1]["text"] == "Cancel"
        return keyboard[0]["callback_data"], keyboard[1]["callback_data"]


class TestConfirmFlow(BotBase):
    def test_add_confirm_applies(self):
        self.llm_reply = _intent("add_player", player_in="Mafe")
        self.message("add mafe")
        self.assertIn("Add Boye Mafe", self.last_text())
        self.assertIn("Tap Confirm", self.last_text())
        self.assertEqual(self.picks(), set())  # nothing yet
        confirm, _ = self.confirm_data()
        self.tap(confirm)
        self.assertEqual(self.picks(), {"p1"})
        self.assertIn("Done. Boye Mafe is in.", self.last_text())
        self.assertIn("Boye Mafe", self.last_text())

    def test_cancel_applies_nothing(self):
        self.llm_reply = _intent("add_player", player_in="Mafe")
        self.message("add mafe")
        _, cancel = self.confirm_data()
        self.tap(cancel)
        self.assertEqual(self.picks(), set())
        self.assertIn("Cancelled. No change made.", self.last_text())

    def test_expired_confirm_applies_nothing(self):
        self.llm_reply = _intent("add_player", player_in="Mafe")
        self.message("add mafe")
        confirm, _ = self.confirm_data()
        past = (datetime.now(timezone.utc)
                - timedelta(minutes=1)).isoformat()
        self.con.execute(
            "UPDATE telegram_pending_actions SET expires_at = ?", (past,))
        self.con.commit()
        self.tap(confirm)
        self.assertEqual(self.picks(), set())
        self.assertIn("expired", self.last_text())

    def test_double_confirm_applies_once(self):
        self.llm_reply = _intent("add_player", player_in="Mafe")
        self.message("add mafe")
        confirm, _ = self.confirm_data()
        self.tap(confirm)
        self.tap(confirm)
        self.assertEqual(self.picks(), {"p1"})
        self.assertEqual(
            self.con.execute(
                "SELECT COUNT(*) AS c FROM weekly_picks").fetchone()["c"],
            1)

    def test_swap_confirm_applies(self):
        self.pick("p2")
        self.llm_reply = _intent("swap_players", player_in="Parsons",
                                 player_out="Rousseau")
        self.message("swap rousseau for parsons")
        self.assertIn("Swap Greg Rousseau", self.last_text())
        self.assertIn("Micah Parsons", self.last_text())
        confirm, _ = self.confirm_data()
        self.tap(confirm)
        self.assertEqual(self.picks(), {"p3"})

    def test_drop_confirm_applies(self):
        self.pick("p4")
        self.llm_reply = _intent("drop_player", player_out="Watt")
        self.message("drop watt")
        confirm, _ = self.confirm_data()
        self.tap(confirm)
        self.assertEqual(self.picks(), set())

    def test_inactive_warning_in_proposal(self):
        self.llm_reply = _intent("add_player", player_in="Rousseau")
        self.message("add rousseau")
        self.assertIn("listed as Inactive", self.last_text())

    def test_locked_player_rejected_no_proposal(self):
        self.llm_reply = _intent("add_player", player_in="Chris Jones")
        self.message("add chris jones")
        self.assertIn("already started", self.last_text())
        self.assertNotIn("reply_markup", self.sent[-1])
        self.assertEqual(self.picks(), set())

    def test_live_sub_confirm_applies(self):
        # BUF/GB kicked off 30 minutes ago: live window, same kickoff.
        ko = (datetime.now(timezone.utc)
              - timedelta(minutes=30)).isoformat()
        self.con.execute(
            "UPDATE games SET kickoff_utc = ? WHERE away_team = 'BUF'",
            (ko,))
        self.con.commit()
        self.pick("p2")
        self.llm_reply = _intent("sub_player", player_in="Parsons",
                                 player_out="Rousseau")
        self.message("sub rousseau for parsons")
        self.assertIn("Live sub", self.last_text())
        confirm, _ = self.confirm_data()
        self.tap(confirm)
        subs = self.con.execute(
            "SELECT * FROM weekly_subs WHERE member_id = 1").fetchall()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["in_player_id"], "p3")


class TestResolutionAndAccess(BotBase):
    def test_ambiguous_name_asks(self):
        self.llm_reply = _intent("add_player", player_in="Smith")
        self.message("add smith")
        self.assertIn("Which Smith", self.last_text())
        self.assertIn("John Smith", self.last_text())
        self.assertIn("James Smith", self.last_text())
        self.assertEqual(self.picks(), set())

    def test_unknown_name_rejected(self):
        self.llm_reply = _intent("add_player", player_in="Nobody Here")
        self.message("add nobody here")
        self.assertIn("can't find", self.last_text())

    def test_unlinked_sender_refused(self):
        self.llm_reply = _intent("add_player", player_in="Mafe")
        self.message("add mafe", chat_id=999)
        self.assertIn("connect first", self.last_text())
        self.assertEqual(self.picks(), set())

    def test_opted_out_sender_refused(self):
        self.con.execute(
            "UPDATE members SET telegram_opt_in = 0 WHERE id = 1")
        self.con.commit()
        self.message("who do i have")
        self.assertIn("connect first", self.last_text())


class TestQuestions(BotBase):
    def test_lineup_question(self):
        self.pick("p1")
        self.llm_reply = _intent("question", question_kind="lineup")
        self.message("who do i have")
        self.assertIn("Boye Mafe", self.last_text())
        self.assertIn("1 of 5 slots filled", self.last_text())

    def test_vs_vix_question(self):
        self.pick("p1")
        self.llm_reply = _intent("question", question_kind="vs_vix")
        self.message("am i beating vix")
        self.assertIn("Vix", self.last_text())

    def test_lock_question(self):
        self.llm_reply = _intent("question", question_kind="lock",
                                 player_in="Mafe")
        self.message("when does mafe lock")
        self.assertIn("Boye Mafe locks", self.last_text())

    def test_unknown_goes_to_vix_chat(self):
        # 2026-12-19.5: greetings/banter route to Vix trash talk,
        # not the help text.
        self.llm_reply = _intent("unknown")
        self.message("hello there")
        self.assertNotIn("manage your picks", self.last_text())
        self.assertTrue(self.last_text())


class TestNoModelKey(BotBase):
    def setUp(self):
        super().setUp()
        os.environ.pop("MODEL_API_KEY", None)

    def test_question_answered_deterministically(self):
        self.pick("p1")
        self.message("who do i have")
        self.assertIn("Boye Mafe", self.last_text())

    def test_change_needs_ai_writer(self):
        self.message("add mafe")
        self.assertIn("AI writer", self.last_text())
        self.assertEqual(self.picks(), set())


if __name__ == "__main__":
    unittest.main()
