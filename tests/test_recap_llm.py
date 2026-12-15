"""Tests for the Recap Muse (Meta Model API) writer (2026-12-12.3).

The HTTP layer is mocked throughout — no network, no real key. Covers:
LLM success, no key / no connection composing exactly as v1, API
error/timeout/malformed fallbacks, cache hits avoiding repeat calls
(the 60s dashboard poll), changed facts regenerating while volatile
live numbers don't, prompt grounding, failure backoff with the
fallback never cached, and the usage counter.
Run with: python3 tests/test_recap_llm.py
"""
import json
import os
import sqlite3
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import recap as _recap  # noqa: E402

LLM_TEXT = ("Elijah Ponder's five tackles were the window's best "
            "return, and you lead the week at 0.5 points. Leg 1 is "
            "still unclaimed, so the sack chase rides on David "
            "Bailey Sunday afternoon.")


def _facts(**over):
    facts = {
        "seed": "recap-2026-14-2026-12-10:thu-1",
        "member_id": 1, "window_key": "2026-12-10:thu",
        "season_year": 2026, "week": 14,
        "is_final": False, "is_previous": False,
        "window_subj": "Thursday night",
        "window_adv": "Thursday night",
        "window_name": "Thursday night",
        "window_label": "Thursday night",
        "leader": {"name": "Adam Cassano", "first": "Adam",
                   "points": 0.5, "is_me": True, "window_gain": 0.5},
        "runner": {"name": "Chris Cassano", "first": "Chris",
                   "points": 0.0, "is_me": False, "window_gain": 0.0},
        "margin": 0.5, "tied": [], "before_leaders": [],
        "top_player": {"name": "Elijah Ponder", "pts": 0.5,
                       "phrase": "five tackles",
                       "owners_first": [], "mine": True},
        "second_player": None, "scorers": 1, "members": 6,
        "leg1": {"label": "1+ sack by one player", "short": "1+ sack",
                 "window_bankers": [], "week_bankers": [],
                 "my_banked": False, "my_hit_player": None},
        "smart": {"my_base": 0.5, "smart_base": 3.1},
        "season": None,
        "me": {"first": "Adam", "week_points": 0.5,
               "window_gain": 0.5, "week_rank": 1,
               "tied_rank": False, "pick_count": 5,
               "had_window_pick": True,
               "my_best_window_pick": {"name": "Elijah Ponder",
                                       "pts": 0.5,
                                       "phrase": "five tackles"},
               "my_best_week_pick": None,
               "remaining": [{"when": "Sunday 1 PM",
                              "names": ["David Bailey"]}],
               "remaining_base_names": ["David Bailey"],
               "remaining_bonus_names": [],
               "season_rank": 1, "season_total": 101.1},
    }
    facts.update(over)
    return facts


class _Resp:
    """urlopen context-manager stand-in."""

    def __init__(self, payload):
        self._body = (payload if isinstance(payload, bytes)
                      else json.dumps(payload).encode("utf-8"))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def _ok(text=LLM_TEXT, usage=None):
    return _Resp({
        "choices": [{"message": {"role": "assistant",
                                 "content": text}}],
        "usage": usage or {"prompt_tokens": 812,
                           "completion_tokens": 64},
    })


class TestLlmWriter(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self._env = {k: os.environ.get(k)
                     for k in ("MODEL_API_KEY", "RECAP_MODEL",
                           "MODEL_PROVIDER", "MODEL_API_BASE")}
        os.environ["MODEL_API_KEY"] = "test-key"
        os.environ.pop("RECAP_MODEL", None)
        os.environ.pop("MODEL_PROVIDER", None)
        os.environ.pop("MODEL_API_BASE", None)
        _recap._backoff_until = 0.0

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _recap._backoff_until = 0.0
        self.con.close()

    def _write(self, facts, side_effect):
        with mock.patch.object(_recap.urllib.request, "urlopen",
                               side_effect=side_effect) as urlopen:
            return _recap.write_recap(facts, self.con), urlopen

    # ---------------------------------------------------------- success

    def test_llm_success_returns_model_text(self):
        text, urlopen = self._write(_facts(), lambda *a, **k: _ok())
        self.assertEqual(text, LLM_TEXT)
        self.assertEqual(urlopen.call_count, 1)
        row = self.con.execute(
            "SELECT model, text FROM recap_cache").fetchone()
        self.assertEqual(row["model"], "gpt-6-luna")
        self.assertEqual(row["text"], LLM_TEXT)

    def test_usage_counter_records_calls_and_tokens(self):
        self._write(_facts(), lambda *a, **k: _ok())
        row = self.con.execute("SELECT * FROM recap_usage").fetchone()
        self.assertEqual(row["calls"], 1)
        self.assertEqual(row["prompt_tokens"], 812)
        self.assertEqual(row["completion_tokens"], 64)

    def test_prompt_carries_facts_and_grounding(self):
        seen = {}

        def capture(req, timeout=None):
            seen["url"] = req.full_url
            seen["auth"] = req.headers.get("Authorization")
            seen["timeout"] = timeout
            seen["payload"] = json.loads(req.data.decode("utf-8"))
            return _ok()

        self._write(_facts(), capture)
        self.assertEqual(seen["url"],
                         "https://api.openai.com/v1/chat/completions")
        self.assertEqual(seen["auth"], "Bearer test-key")
        self.assertLessEqual(seen["timeout"], 10)
        payload = seen["payload"]
        self.assertEqual(payload["model"], "gpt-6-luna")
        self.assertEqual(payload["max_completion_tokens"], 300)
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertNotIn("max_tokens", payload)
        self.assertNotIn("temperature", payload)
        system, user = (m["content"] for m in payload["messages"])
        self.assertIn("Never invent NFL", system)
        self.assertIn("no exclamation marks", system)
        self.assertIn("Elijah Ponder", user)
        self.assertIn('"my_banked": false', user)
        # Identity and live strip numbers stay out of the prompt.
        self.assertNotIn("member_id", user)
        self.assertNotIn("season_total", user)
        self.assertNotIn("101.1", user)

    def test_model_env_override(self):
        os.environ["RECAP_MODEL"] = "gpt-6.1-terra"
        seen = {}

        def capture(req, timeout=None):
            seen["model"] = json.loads(
                req.data.decode("utf-8"))["model"]
            return _ok()

        self._write(_facts(), capture)
        self.assertEqual(seen["model"], "gpt-6.1-terra")

    def test_meta_provider_preset(self):
        # Switching back to Meta is env only (2026-12-15.1).
        os.environ["MODEL_PROVIDER"] = "meta"
        seen = {}

        def capture(req, timeout=None):
            seen["url"] = req.full_url
            seen["payload"] = json.loads(req.data.decode("utf-8"))
            return _ok()

        self._write(_facts(), capture)
        self.assertEqual(seen["url"],
                         "https://api.meta.ai/v1/chat/completions")
        payload = seen["payload"]
        self.assertEqual(payload["model"], "muse-ember-1.1")
        self.assertEqual(payload["max_tokens"], 300)
        self.assertEqual(payload["temperature"], 0.7)
        self.assertNotIn("reasoning_effort", payload)

    def test_output_cleaned_to_one_paragraph(self):
        messy = ('  "Ponder led the window with five tackles!\n\n'
                 'You lead the week at 0.5 points, and Leg 1 is '
                 'still unclaimed heading into Sunday."  ')
        text, _ = self._write(_facts(), lambda *a, **k: _ok(messy))
        self.assertNotIn("!", text)
        self.assertNotIn("\n", text)
        self.assertTrue(text.startswith("Ponder led"))
        self.assertTrue(text.endswith("Sunday."))

    # --------------------------------------------------------- fallback

    def test_no_key_composes_without_calling(self):
        os.environ.pop("MODEL_API_KEY")
        facts = _facts()
        text, urlopen = self._write(facts, lambda *a, **k: _ok())
        self.assertEqual(text, _recap.compose_recap(facts))
        self.assertEqual(urlopen.call_count, 0)

    def test_no_connection_composes_without_calling(self):
        facts = _facts()
        with mock.patch.object(_recap.urllib.request, "urlopen") as u:
            text = _recap.write_recap(facts)
        self.assertEqual(text, _recap.compose_recap(facts))
        self.assertEqual(u.call_count, 0)

    def test_missing_cache_identity_composes(self):
        facts = _facts()
        del facts["member_id"]
        text, urlopen = self._write(facts, lambda *a, **k: _ok())
        self.assertEqual(text, _recap.compose_recap(facts))
        self.assertEqual(urlopen.call_count, 0)

    def test_http_error_falls_back(self):
        def boom(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 500, "err",
                                         None, None)
        facts = _facts()
        text, _ = self._write(facts, boom)
        self.assertEqual(text, _recap.compose_recap(facts))

    def test_timeout_falls_back(self):
        def boom(req, timeout=None):
            raise TimeoutError("timed out")
        facts = _facts()
        text, _ = self._write(facts, boom)
        self.assertEqual(text, _recap.compose_recap(facts))

    def test_malformed_json_falls_back(self):
        facts = _facts()
        text, _ = self._write(facts,
                              lambda *a, **k: _Resp(b"not json"))
        self.assertEqual(text, _recap.compose_recap(facts))

    def test_empty_or_missing_content_falls_back(self):
        for payload in ({"choices": []},
                        {"choices": [{"message": {"content": ""}}]},
                        {"choices": [{"message": {"content": "Hi."}}]},
                        {"error": {"message": "nope"}}):
            _recap._backoff_until = 0.0
            facts = _facts()
            text, _ = self._write(facts,
                                  lambda *a, **k: _Resp(payload))
            self.assertEqual(text, _recap.compose_recap(facts),
                             payload)

    # ------------------------------------------------------------ cache

    def test_cache_hit_avoids_second_call(self):
        calls = []

        def once(req, timeout=None):
            calls.append(1)
            return _ok()

        first, _ = self._write(_facts(), once)
        second, _ = self._write(_facts(), once)
        self.assertEqual(first, LLM_TEXT)
        self.assertEqual(second, LLM_TEXT)
        self.assertEqual(len(calls), 1)

    def test_changed_facts_regenerate(self):
        texts = iter([LLM_TEXT, "A corrected score rewrites the "
                                  "window, and the lead changes "
                                  "hands heading into Sunday."])

        def gen(req, timeout=None):
            return _ok(next(texts))

        first, _ = self._write(_facts(), gen)
        changed = _facts()
        changed["leader"] = dict(changed["leader"], points=2.5)
        changed["margin"] = 2.5
        second, _ = self._write(changed, gen)
        self.assertEqual(first, LLM_TEXT)
        self.assertIn("corrected score", second)
        # One row, replaced — not one row per facts version.
        n = self.con.execute(
            "SELECT COUNT(*) AS n FROM recap_cache").fetchone()["n"]
        self.assertEqual(n, 1)

    def test_volatile_live_numbers_do_not_regenerate(self):
        # Season total/rank and the exact smart base scores move
        # during live games; the cached paragraph must ride through
        # the 60s poll without re-calling.
        calls = []

        def once(req, timeout=None):
            calls.append(1)
            return _ok()

        self._write(_facts(), once)
        moved = _facts()
        moved["me"] = dict(moved["me"], season_total=104.9,
                           season_rank=2)
        moved["smart"] = {"my_base": 1.9, "smart_base": 3.4}
        text, _ = self._write(moved, once)
        self.assertEqual(text, LLM_TEXT)
        self.assertEqual(len(calls), 1)

    def test_smart_lead_flip_regenerates(self):
        calls = []

        def gen(req, timeout=None):
            calls.append(1)
            return _ok()

        self._write(_facts(), gen)  # Smart leads 3.1 to 0.5
        flipped = _facts()
        flipped["smart"] = {"my_base": 4.0, "smart_base": 3.1}
        self._write(flipped, gen)
        self.assertEqual(len(calls), 2)

    def test_other_member_gets_own_cache_row(self):
        calls = []

        def gen(req, timeout=None):
            calls.append(1)
            return _ok()

        self._write(_facts(), gen)
        self._write(_facts(member_id=2), gen)
        self.assertEqual(len(calls), 2)

    # ---------------------------------------------------------- backoff

    def test_backoff_after_failure_and_fallback_not_cached(self):
        calls = []

        def flaky(req, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.URLError("down")
            return _ok()

        facts = _facts()
        first, _ = self._write(facts, flaky)
        self.assertEqual(first, _recap.compose_recap(facts))
        # Within the backoff window: composed again, no new call,
        # and nothing was cached from the failure.
        second, _ = self._write(facts, flaky)
        self.assertEqual(second, _recap.compose_recap(facts))
        self.assertEqual(len(calls), 1)
        n = self.con.execute(
            "SELECT COUNT(*) AS n FROM recap_cache").fetchone()["n"]
        self.assertEqual(n, 0)
        # Backoff expires: the API is retried and its text wins.
        _recap._backoff_until = 0.0
        third, _ = self._write(facts, flaky)
        self.assertEqual(third, LLM_TEXT)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
