"""Report and alerts with a backup AI provider.

`ai_fallback` = the main provider failed and the backup was tried; the backup's own call carries fallback=1.
The report shows both; the alert still fires when the MAIN provider is down (as a WARNING if the backup served the
students), and the backup's answers do not count as the main provider recovering.

Run:   python3 -m unittest tests.test_report_fallback -v
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "deploy", "monitoring", "lti-health-ai-events.py")


def load():
    spec = importlib.util.spec_from_file_location("ai_events_fb", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    saved = sys.argv
    sys.argv = ["lti-health-ai-events.py"]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.argv = saved
    return module


def line(event, minute, extra="", day="2026-11-16"):
    return ('2026/11/16 10:00:00 [error] 1#1: *7 FastCGI sent in stderr: "[lti-ai-grader] '
            f'event={event} ts={day}T10:{minute:02d}:00+0100 script=evaluate-generico-LTI-conf.py ctx=ESP link=content:1 {extra}" while reading')


DOWN = "kind=URLError ms=3000 detail=No%20route%20to%20host to=google/gemini"


class FallbackReportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load()

    def run_report(self, lines):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "error.log")
            open(log, "w").write("\n".join(lines) + "\n")
            return subprocess.run([sys.executable, SCRIPT, "report", "--start", "2026-11-16", "--end", "2026-11-16",
                                   "--logs", log], capture_output=True, text=True).stdout

    def test_report_separates_main_failures_from_unanswered_calls(self):
        text = self.run_report([line("ai_fallback", 1, DOWN), line("ai_ok", 1, "provider=google ms=900 fallback=1"),
                                line("ai_fallback", 2, DOWN), line("ai_ok", 2, "provider=google ms=900 fallback=1"),
                                line("ai_ok", 3, "provider=openai ms=500")])
        self.assertIn("AI calls: 3   OK: 3   Provider errors: 0 (0.0 %)", text)
        self.assertIn("Main provider failed, backup provider tried: 2   Answered by the backup: 2", text)
        self.assertIn("MAIN PROVIDER FAILURES (the backup provider was tried)", text)
        self.assertNotIn("PROVIDER ERRORS BY CAUSE", text)

    def test_both_down_is_one_error(self):
        text = self.run_report([line("ai_fallback", 1, DOWN), line("ai_error", 1, "kind=HTTPError code=503 ms=10 fallback=1")])
        self.assertIn("AI calls: 1   OK: 0   Provider errors: 1 (100.0 %)", text)

    def test_watch_stream(self):
        events = [self.m.parse_event_line(l) for l in [
            line("ai_fallback", 1, DOWN), line("ai_ok", 1, "fallback=1"),
            line("ai_fallback", 2, DOWN), line("ai_error", 2, "kind=URLError fallback=1"),
            line("ai_ok", 3, "provider=openai")]]
        stream = self.m.watch_stream(events)
        self.assertEqual([(e["event"], e.get("_recovered")) for e in stream],
                         [("ai_error", True), ("ai_error", False), ("ai_ok", None)])


if __name__ == "__main__":
    unittest.main()
