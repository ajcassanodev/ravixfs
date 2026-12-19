"""Tests for Vix trash talk ratings (2026-12-19.5)."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db as _db  # noqa: E402
from app import telegram as _tg  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CTX = {"week": 15, "week_points": 7.0, "base_points": 7.0,
       "vix_base_points": 10.7, "picks": [],
       "leg1_challenge": "1+ sack", "leg1_banked": False}


class TrashTalk(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = sqlite3.connect(os.path.join(self.tmp.name, "t.db"))
        self.con.row_factory = sqlite3.Row
        self.con.executescript((ROOT / "schema.sql").read_text())
        _db._migrate(self.con)
        _tg.ensure_tables(self.con)
        self.con.execute(
            "INSERT INTO members (id, name, pick_token) "
            "VALUES (1, 'Adam Cassano', 'tok')")
        self.con.commit()

    def member(self):
        return self.con.execute(
            "SELECT * FROM members WHERE id = 1").fetchone()

    def test_default_rating_is_g(self):
        self.assertEqual(_tg.trash_rating(self.member()), "G")

    def test_rating_command(self):
        reply = _tg._handle_rating_command(
            self.con, self.member(), "set rating R")
        self.assertIn("R — no filter", reply)
        self.assertEqual(_tg.trash_rating(self.member()), "R")
        reply = _tg._handle_rating_command(
            self.con, self.member(), "rating pg-13 please")
        self.assertIn("PG-13", reply)
        self.assertIsNone(_tg._handle_rating_command(
            self.con, self.member(), "who do I have"))

    def test_style_learns_profanity(self):
        style = _tg._learn_style(
            self.con, self.member(), "your lineup is shit, dick")
        self.assertGreater(style["profanity_rate"], 0)
        self.assertEqual(style["messages"], 1)

    def test_chat_reply_uses_rating_prompt(self):
        _tg._handle_rating_command(self.con, self.member(),
                                   "set rating R")
        seen = {}

        def fake_llm(system, user, max_tokens=300):
            seen["system"] = system
            return "Nice pick, dick."

        with mock.patch.object(_tg._recap, "model_configured",
                               return_value=True), \
                mock.patch.object(_tg._recap, "llm_chat", fake_llm):
            reply = _tg._vix_chat_reply(
                self.con, self.member(), CTX, "you suck")
        self.assertEqual(reply, "Nice pick, dick.")
        self.assertIn("Rating R", seen["system"])
        self.assertIn("never", seen["system"].lower())
        history = _tg._chat_history(self.con, 1)
        self.assertEqual([h["role"] for h in history],
                         ["member", "vix"])

    def test_g_rating_prompt_is_classy(self):
        seen = {}

        def fake_llm(system, user, max_tokens=300):
            seen["system"] = system
            return "A valiant effort."

        with mock.patch.object(_tg._recap, "model_configured",
                               return_value=True), \
                mock.patch.object(_tg._recap, "llm_chat", fake_llm):
            _tg._vix_chat_reply(self.con, self.member(), CTX,
                                "fuck you vix")
        self.assertIn("Rating G", seen["system"])
        self.assertIn("No profanity", seen["system"])


    def test_filter_text_by_viewer_rating(self):
        raw = "Your shitty lineup sucks, dick. Damn."
        self.assertEqual(_tg.filter_text(raw, "R"), raw)
        pg = _tg.filter_text(raw, "PG13")
        self.assertNotIn("shit", pg)
        self.assertNotIn("dick", pg)
        self.assertIn("Damn", pg)
        g = _tg.filter_text(raw, "G")
        for word in ("shit", "dick", "damn", "sucks"):
            self.assertNotIn(word, g.lower())


    def test_telegram_reply_posts_to_news(self):
        self.con.execute(
            "INSERT INTO news_posts (id, season, week, window_key, "
            "kind, headline, body, author, created_at) VALUES "
            "(1, 2026, 15, 'sun-early', 'auto', 'Week 15 recap', "
            "'body', 'Prime5 Wire', '2026-12-19T00:00:00Z')")
        self.con.execute(
            "INSERT INTO telegram_news_messages (member_id, "
            "message_id, season, week, window_key) VALUES "
            "(1, 555, 2026, 15, 'sun-early')")
        self.con.commit()
        sent = []
        with mock.patch.object(_tg, "send_message",
                               lambda cid, text, **k: sent.append(text) or True), \
                mock.patch.object(_tg._recap, "model_configured",
                                  return_value=False):
            handled = _tg._handle_news_reply(
                self.con, self.member(), "123", "Chris is cooked",
                555)
        self.assertTrue(handled)
        rows = self.con.execute(
            "SELECT body, source FROM news_comments ORDER BY id"
        ).fetchall()
        self.assertEqual(rows[0]["body"], "Chris is cooked")
        self.assertEqual(rows[0]["source"], "telegram")
        self.assertIn("Posted to League News", sent[0])
        # Non-reply / unknown message falls through to normal chat.
        self.assertFalse(_tg._handle_news_reply(
            self.con, self.member(), "123", "hi", 999))


    def test_thread_reply_notifies_telegram_participants(self):
        self.con.execute(
            "INSERT INTO members (id, name, pick_token, "
            "telegram_chat_id, telegram_opt_in, trash_rating) "
            "VALUES (2, 'Chris Cassano', 'tok2', '999', 1, 'G')")
        self.con.execute(
            "INSERT INTO news_posts (id, season, week, window_key, "
            "kind, headline, body, author, created_at) VALUES "
            "(1, 2026, 15, 'sun-early', 'auto', 'Week 15 recap', "
            "'body', 'Prime5 Wire', '2026-12-19T00:00:00Z')")
        self.con.execute(
            "INSERT INTO news_comments (post_id, member_id, body, "
            "created_at) VALUES (1, 2, 'first', "
            "'2026-12-19T00:00:00Z')")
        self.con.commit()
        post = self.con.execute(
            "SELECT * FROM news_posts WHERE id = 1").fetchone()
        sent = []
        with mock.patch.object(_tg, "configured",
                               return_value=True), \
                mock.patch.object(
                    _tg, "send_message_id",
                    lambda cid, text, **k: sent.append((cid, text))
                    or 777):
            n = _tg.notify_news_reply(
                self.con, post, self.member(),
                "your shitty lineup sucks")
        self.assertEqual(n, 1)
        self.assertEqual(sent[0][0], "999")
        self.assertNotIn("shit", sent[0][1])  # G recipient, cleaned
        row = self.con.execute(
            "SELECT * FROM telegram_news_messages WHERE "
            "member_id = 2").fetchone()
        self.assertEqual(row["message_id"], 777)


if __name__ == "__main__":
    unittest.main()
