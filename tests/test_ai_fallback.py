"""Backup AI provider (Gemini, or a second OpenAI-compatible server) when the main one is down.

The backup is used for connection errors, 5xx, no credit (402), rate limit (429), bad key or missing model, but NOT for
timeouts (no time left) nor 400/413/422 (the request itself is wrong). It is configured once in the environment file
(AI_FALLBACK_*) for every grader, or per grader with CONFIG["fallback"] (False = none).

Run:   python3 -m unittest tests.test_ai_fallback -v
"""
import io
import json
import os
import socket
import unittest
import urllib.error
from unittest import mock

from tests.test_ai_timeout import load_aigrader, http_error

MAIN = {"DEBUG": False, "CORS_ALLOWED_ORIGINS": "*", "provider": "openai", "api_url": "https://main.example.org",
        "api_key": "main-key", "model_name": "main-model", "system_instructions": "INSTR", "grade_identifier": "NOTA_FINAL",
        "api_timeout": 285}
GEMINI_ENV = {"AI_FALLBACK_PROVIDER": "google", "AI_FALLBACK_API_KEY": "gem-key", "AI_FALLBACK_MODEL": "gemini-2.5-flash"}
OPENAI2_ENV = {"AI_FALLBACK_PROVIDER": "openai", "AI_FALLBACK_API_KEY": "k2", "AI_FALLBACK_MODEL": "m2",
               "AI_FALLBACK_API_URL": "https://second.example.org"}


class FakeResponse(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def ok_answer(text, url=""):
    if "generativelanguage" in url:
        return FakeResponse(json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}}]}).encode())
    return FakeResponse(json.dumps({"choices": [{"message": {"content": text}}]}).encode())


class FallbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = load_aigrader()

    def setUp(self):
        self.events, self.requests = [], []
        self._log = self.g.log_event
        self.g.log_event = lambda event, **fields: self.events.append((event, fields))

    def tearDown(self):
        self.g.log_event = self._log

    def call(self, main_failure, backup=("ok", "RESPUESTA DEL BACKUP"), env=None, config=None):
        def fake(request, timeout=None):
            self.requests.append((request.full_url, dict(request.header_items()), json.loads(request.data), timeout))
            if "main.example.org" in request.full_url:
                raise main_failure
            if backup[0] == "ok":
                return ok_answer(backup[1], request.full_url)
            raise backup[1]
        with mock.patch.dict(os.environ, env if env is not None else GEMINI_ENV, clear=False), \
                mock.patch("urllib.request.urlopen", fake):
            return self.g.call_ai_api("texto del alumno", dict(MAIN, **(config or {})))

    def names(self):
        return [e for e, _ in self.events]

    def test_main_down_uses_gemini_and_reports_it(self):
        result = self.call(urllib.error.URLError(OSError(113, "No route to host")))
        self.assertEqual(result, {"success": True, "feedback": "RESPUESTA DEL BACKUP"})
        self.assertEqual(self.names(), ["ai_fallback", "ai_ok"])
        fallback, ok = self.events[0][1], self.events[1][1]
        self.assertEqual((fallback["kind"], fallback["to"]), ("URLError", "google/gemini-2.5-flash"))
        self.assertEqual((ok["provider"], ok["fallback"]), ("google", 1))
        url, headers, body, timeout = self.requests[1]
        self.assertTrue(url.startswith("https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"))
        self.assertIn("INSTR", body["contents"][0]["parts"][0]["text"])        # same instructions
        self.assertIn("texto del alumno", body["contents"][0]["parts"][0]["text"])
        self.assertEqual(timeout, 120)

    def test_second_openai_compatible_server(self):
        self.assertTrue(self.call(http_error(503), env=dict(OPENAI2_ENV, AI_FALLBACK_TIMEOUT="60"))["success"])
        url, headers, body, timeout = self.requests[1]
        self.assertEqual(url, "https://second.example.org/v1/chat/completions")
        self.assertEqual((headers.get("Authorization"), body["model"], timeout), ("Bearer k2", "m2", 60))

    def test_errors_that_trigger_the_backup(self):
        for failure in (http_error(500), http_error(503), http_error(402, "Payment Required"), http_error(429),
                        http_error(401), http_error(404), urllib.error.URLError(ConnectionRefusedError()),
                        ConnectionResetError()):
            self.events.clear(); self.requests.clear()
            self.assertTrue(self.call(failure)["success"], repr(failure))
            self.assertEqual(self.names(), ["ai_fallback", "ai_ok"], repr(failure))

    def test_timeouts_and_bad_requests_do_not_use_the_backup(self):
        for failure in (socket.timeout("timed out"), urllib.error.URLError(socket.timeout("timed out")),
                        http_error(400, "bad request"), http_error(413), http_error(422)):
            self.events.clear(); self.requests.clear()
            result = self.call(failure)
            self.assertFalse(result["success"], repr(failure))
            self.assertEqual(self.names(), ["ai_error"], repr(failure))
            self.assertEqual(len(self.requests), 1, repr(failure))          # the backup was never called

    def test_without_configuration_nothing_changes(self):
        empty = {k: "" for k in GEMINI_ENV}
        result = self.call(urllib.error.URLError("down"), env=empty)
        self.assertFalse(result["success"])
        self.assertEqual(self.names(), ["ai_error"])
        self.assertIsNone(self.events[0][1].get("fallback"))     # (log_event leaves out empty fields)

    def test_incomplete_configuration_is_ignored(self):
        env = dict(GEMINI_ENV, AI_FALLBACK_API_KEY="")
        self.assertFalse(self.call(urllib.error.URLError("down"), env=env)["success"])

    def test_a_grader_can_turn_it_off_or_set_its_own(self):
        self.assertFalse(self.call(urllib.error.URLError("down"), config={"fallback": False})["success"])
        own = {"provider": "openai", "api_url": "https://other.example.org", "api_key": "k2", "model_name": "m2"}
        self.events.clear(); self.requests.clear()
        result = self.call(urllib.error.URLError("down"), config={"fallback": own}, env={})
        self.assertTrue(result["success"])
        self.assertEqual(self.requests[1][0], "https://other.example.org/v1/chat/completions")

    def test_both_down_is_one_error_for_the_student(self):
        result = self.call(http_error(503), backup=("fail", http_error(502)))
        self.assertFalse(result["success"])
        self.assertEqual(self.names(), ["ai_fallback", "ai_error"])
        self.assertEqual(self.events[1][1]["fallback"], 1)
        self.assertEqual(self.events[1][1]["provider"], "google")

    def test_empty_answer_counts_as_a_failure(self):
        def fake(request, timeout=None):
            return FakeResponse(json.dumps({"choices": [{"message": {"content": None}}]}).encode())
        with mock.patch("urllib.request.urlopen", fake), mock.patch.dict(os.environ, {k: "" for k in GEMINI_ENV}):
            self.assertFalse(self.g.call_ai_api("t", dict(MAIN))["success"])
        self.assertEqual(self.names(), ["ai_error"])


if __name__ == "__main__":
    unittest.main()
