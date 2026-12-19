"""Tests for conduct moderation (2026-12-19.7)."""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import db as _db  # noqa: E402
from app import moderation as _mod  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


class Moderation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.con = sqlite3.connect(os.path.join(self.tmp.name, "t.db"))
        self.con.row_factory = sqlite3.Row
        self.con.executescript((ROOT / "schema.sql").read_text())
        _db._migrate(self.con)
        _mod.ensure_tables(self.con)
        self.con.execute(
            "INSERT INTO members (id, name, pick_token, email) "
            "VALUES (1, 'Test Member', 'tok', 'test@example.com')")
        self.con.commit()
        self.emails = []

    def member(self):
        return self.con.execute(
            "SELECT * FROM members WHERE id = 1").fetchone()

    def flag(self, text):
        with mock.patch.object(_mod._recap, "model_configured",
                               return_value=False), \
                mock.patch.object(
                    _mod._emailer, "send_email",
                    lambda to, subj, body: self.emails.append(
                        (to, subj, body)) or True):
            return _mod.flag_if_needed(
                self.con, self.member(), "test", text)

    def test_profanity_never_flags(self):
        self.assertIsNone(self.flag(
            "your shitty lineup sucks, dick. fuck this week"))
        self.assertIsNone(self.flag("Chris is cooked, tell him"))

    def test_threat_flags_and_emails_admin(self):
        iid = self.flag("I will kill you if you win again")
        self.assertIsNotNone(iid)
        self.assertEqual(self.emails[0][0], "info@ravixfs.com")
        self.assertIn("threat", self.emails[0][1])

    def test_one_warning_then_auto_terminate(self):
        first = self.flag("I will kill you")
        with mock.patch.object(
                _mod._emailer, "send_email",
                lambda to, subj, body: self.emails.append(
                    (to, subj, body)) or True):
            self.assertEqual(
                _mod.review(self.con, first, "warn"), "warned")
        warn_mail = [e for e in self.emails
                     if e[0] == "test@example.com"]
        self.assertEqual(len(warn_mail), 1)
        self.assertIn("one official warning", warn_mail[0][2])
        second = self.flag("watch out, you're dead")
        self.assertIsNotNone(second)
        with mock.patch.object(_mod._emailer, "send_email",
                               return_value=True):
            # Admin clicks Warn again -> auto-terminate (2nd).
            self.assertEqual(
                _mod.review(self.con, second, "warn"), "terminated")
        self.assertEqual(dict(self.member())["is_active"], 0)

    def test_ignore_clears(self):
        iid = self.flag("I know where you live")
        self.assertEqual(_mod.review(self.con, iid, "ignore"),
                         "ignored")
        self.assertEqual(_mod.incident_count(self.con, 1), 0)


if __name__ == "__main__":
    unittest.main()
