"""Tests for the optional <resultData> (student answer + AI correction) sent with the grade (Sakai).

LTI 1.1/1.2 Basic Outcomes only define the score; <resultData><text> is an extension that Sakai stores as the
comment of the grade. It is opt-in per consumer key ("result_data_consumers"), so Open edX and Moodle keep
receiving exactly the same request as before.

Run:   python3 -m unittest discover -s tests -v          (needs: pip install oauthlib)
"""
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import xml.etree.ElementTree as ET
from unittest import mock

from test_lti_oauth_signature import OUTCOME_URL, verify_like_open_edx   # same verifier as the Open edX test

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
NS = {"p": "http://www.imsglobal.org/services/ltiv1p1/xsd/imsoms_v1p0"}


def load_aigrader():
    saved = sys.stdout
    spec = importlib.util.spec_from_file_location("aigrader_result_data_test", os.path.join(ROOT, "aigrader.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._wrapper_keepalive = sys.stdout
    sys.stdout = saved
    return module


class FakeResponse:
    def __init__(self, body=b"<imsx_codeMajor>success</imsx_codeMajor>", code=200):
        self.body, self.code = body, code

    def getcode(self):
        return self.code

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def parse(request):
    root = ET.fromstring(request.data.decode("utf-8"))
    result = root.find(".//p:result", NS)
    data = result.find("p:resultData/p:text", NS)
    return result.find("p:resultScore/p:textString", NS).text, (data.text if data is not None else None)


class ResultDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = load_aigrader()

    def setUp(self):
        self.events = []
        self._log = self.g.log_event
        self.g.log_event = lambda event, **fields: self.events.append((event, fields))
        self.config = {"DEBUG": False, "LTI_ALLOWED_DOMAINS": "lms.example.org",
                       "lti_consumer_secrets": {"sakai_key": "s3cr3t/ñ"}}

    def tearDown(self):
        self.g.log_event = self._log

    def names(self):
        return [e for e, _ in self.events]

    def send(self, responder, **kwargs):
        sent = []

        def fake_urlopen(request, timeout=None):
            sent.append(request)
            return responder(request, len(sent))

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            ok = self.g.send_grade_to_lti(OUTCOME_URL, "sid-1", "sakai_key", 0.8, self.config, **kwargs)
        return ok, sent

    # ---------------------------------------------------------------- the request
    def test_without_text_the_request_has_no_resultdata(self):
        """Open edX / Moodle path: nothing changes."""
        ok, sent = self.send(lambda r, n: FakeResponse())
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        self.assertNotIn(b"resultData", sent[0].data)
        self.assertEqual(parse(sent[0]), ("0.8000", None))

    def test_text_travels_in_resultdata_and_the_signature_covers_it(self):
        text = "=== A ===\nñandú 日本語 😀 <b>x</b> & ]]> fin"
        ok, sent = self.send(lambda r, n: FakeResponse(), result_text=text)
        self.assertTrue(ok)
        self.assertEqual(len(sent), 1)
        score, data = parse(sent[0])
        self.assertEqual(score, "0.8000")
        self.assertEqual(data, text)                       # "]]>" and markup survive intact
        self.assertTrue(verify_like_open_edx(sent[0], "s3cr3t/ñ", OUTCOME_URL), "body hash / signature must verify")

    # ---------------------------------------------------------------- the grade is the priority
    def test_if_the_lms_rejects_the_text_the_grade_is_sent_again_without_it(self):
        def responder(request, n):
            if b"resultData" in request.data:
                raise urllib.error.HTTPError(OUTCOME_URL, 400, "Bad Request", {}, io.BytesIO(b"nope"))
            return FakeResponse()

        ok, sent = self.send(responder, result_text="hello")
        self.assertTrue(ok)
        self.assertEqual([b"resultData" in r.data for r in sent], [True, False])
        self.assertTrue(verify_like_open_edx(sent[1], "s3cr3t/ñ", OUTCOME_URL))
        self.assertEqual(self.names(), ["lms_result_data_rejected"])       # not counted as a lost grade
        self.assertEqual(self.events[0][1]["cause"], "http_error")

    def test_lms_failure_inside_http_200_also_triggers_the_retry(self):
        failure = b"<imsx_codeMajor>failure</imsx_codeMajor><imsx_description>bad data</imsx_description>"

        def responder(request, n):
            return FakeResponse(failure if b"resultData" in request.data else b"<imsx_codeMajor>success</imsx_codeMajor>")

        ok, sent = self.send(responder, result_text="hello")
        self.assertTrue(ok)
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.names(), ["lms_result_data_rejected"])

    def test_if_both_attempts_fail_one_grade_failure_is_reported(self):
        def responder(request, n):
            raise urllib.error.HTTPError(OUTCOME_URL, 500, "Server Error", {}, io.BytesIO(b"boom"))

        ok, sent = self.send(responder, result_text="hello")
        self.assertFalse(ok)
        self.assertEqual(len(sent), 2)
        self.assertEqual(self.names(), ["lms_result_data_rejected", "lms_grade_failed"])

    def test_failure_without_text_is_reported_as_before(self):
        def responder(request, n):
            raise urllib.error.HTTPError(OUTCOME_URL, 500, "Server Error", {}, io.BytesIO(b"boom"))

        ok, sent = self.send(responder)
        self.assertFalse(ok)
        self.assertEqual(len(sent), 1)
        self.assertEqual(self.names(), ["lms_grade_failed"])
        self.assertEqual(self.events[0][1]["reason"], "http_error")

    # ---------------------------------------------------------------- building the text
    def test_split_task_answer(self):
        self.assertEqual(self.g.split_task_answer("####TASK\n\nWrite\n\n####ANSWER\n\nMy text"), ("Write", "My text"))
        self.assertEqual(self.g.split_task_answer("just text"), ("", "just text"))

    def test_html_format_escapes_markup_and_keeps_line_breaks(self):
        text = self.g.build_result_text("####TASK\nT\n####ANSWER\n<script>alert(1)</script> & co\nline 2", "Grade: 3/5", {})
        self.assertIn("=== STUDENT ANSWER ===", text)
        self.assertIn("=== AI CORRECTION ===", text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; co<br />\nline 2", text)
        self.assertNotIn("<script>", text)
        self.assertNotIn("\nT\n", text)                         # the task statement is not included

    def test_markdown_bold_and_headings_of_the_correction_become_html(self):
        text = self.g.build_result_text("####ANSWER\n**mine** stays", "**1. TITLE**\n## Heading\n• **a** and **b**\n**<b>x</b>** & 2*3*4", {})
        self.assertIn("**mine** stays", text)                          # the student's answer is never converted
        self.assertIn("<strong>1. TITLE</strong><br />", text)
        self.assertIn("<strong>Heading</strong><br />", text)
        self.assertIn("• <strong>a</strong> and <strong>b</strong>", text)
        self.assertIn("<strong>&lt;b&gt;x&lt;/b&gt;</strong> &amp; 2*3*4", text)   # content still escaped; lone * untouched

    def test_unbalanced_markdown_is_left_alone_and_can_be_switched_off(self):
        self.assertIn("**open and ** not bold", self.g.build_result_text("x", "**open and ** not bold", {}))
        text = self.g.build_result_text("x", "**1. TITLE**", {"result_data_markdown": False})
        self.assertIn("**1. TITLE**", text)
        self.assertNotIn("<strong>", text)

    def test_text_format_keeps_markdown_untouched(self):
        self.assertIn("**1. TITLE**", self.g.build_result_text("x", "**1. TITLE**", {"result_data_format": "text"}))

    def test_truncation_never_leaves_an_open_tag(self):
        for limit in (20, 45, 60, 75):
            with self.subTest(limit=limit):
                text = self.g.build_result_text("answer " * 3, "**bold one** and **bold two** end",
                                                {"result_data_max_chars": limit})
                self.assertEqual(text.count("<strong>"), text.count("</strong>"))

    def test_text_format_is_sent_as_it_is(self):
        text = self.g.build_result_text("####ANSWER\na < b\nc", "ok", {"result_data_format": "text"})
        self.assertIn("a < b\nc", text)
        self.assertNotIn("<br", text)

    def test_labels_are_configurable(self):
        text = self.g.build_result_text("x", "y", {"result_data_answer_label": "RESPUESTA DEL ALUMNO",
                                                   "result_data_feedback_label": "CORRECCIÓN DEL MODELO"})
        self.assertIn("=== RESPUESTA DEL ALUMNO ===", text)
        self.assertIn("=== CORRECCIÓN DEL MODELO ===", text)

    def test_control_characters_that_break_xml_are_removed(self):
        text = self.g.build_result_text("a\x00b\x0bc\x1fd", "ok", {"result_data_format": "text"})
        self.assertIn("abcd", text)
        ok, sent = self.send(lambda r, n: FakeResponse(), result_text=text)
        self.assertEqual(parse(sent[0])[1], text)              # the XML still parses

    def test_long_separator_lines_of_the_correction_are_shortened(self):
        long_rule = "─" * 42
        text = self.g.build_result_text("a\n" + "-" * 50 + "\nb", f"{long_rule}\nTITLE\n{long_rule}\n---\n" + "=" * 20,
                                        {"result_data_format": "text"})
        self.assertEqual(text.count("─" * 20), 2)
        self.assertNotIn("─" * 21, text)
        self.assertIn("\n---\n", text)                        # short markdown rules are left alone
        self.assertIn("=" * 20, text)                            # exactly 20 is not longer than the limit
        self.assertIn("-" * 50, text)                            # the student's answer is never touched

    def test_separator_shortening_can_be_disabled_or_changed(self):
        rule = "─" * 42
        self.assertIn(rule, self.g.build_result_text("x", rule, {"result_data_format": "text", "result_data_max_rule": 0}))
        short = self.g.build_result_text("x", rule, {"result_data_format": "text", "result_data_max_rule": 10})
        self.assertIn("─" * 10, short)
        self.assertNotIn("─" * 11, short)

    def test_long_text_is_truncated_with_a_note(self):
        text = self.g.build_result_text("x" * 500, "y", {"result_data_max_chars": 100, "result_data_format": "text"})
        self.assertLessEqual(len(text), 100 + len("\n[...] (truncated)"))
        self.assertTrue(text.endswith("(truncated)"))


class RunIntegrationTest(unittest.TestCase):
    """aigrader.run(): only the consumer keys listed in result_data_consumers get the text."""

    @classmethod
    def setUpClass(cls):
        cls.g = load_aigrader()

    def setUp(self):
        g = self.g
        self.dir = tempfile.mkdtemp(prefix="lti_sessions_")
        self.sent = []
        self._saved = {k: getattr(g, k) for k in ("log_event", "send_grade_to_lti", "call_ai_api", "setup_environment")}
        g.log_event = lambda event, **fields: None
        g.setup_environment = lambda debug: None
        g.call_ai_api = lambda text, config: {"success": True, "feedback": "FINAL_GRADE: 4/5\nWell done."}

        def fake_send(url, sourcedid, key, score, config, **extra):
            self.sent.append((key, score, extra))
            return True

        g.send_grade_to_lti = fake_send

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(self.g, k, v)
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_cgi(self, consumer_key, **cfg):
        with open(os.path.join(self.dir, "tok.json"), "w") as f:
            json.dump({"lti_params": {"lis_outcome_service_url": "https://lms.example.org/outcome",
                                      "lis_result_sourcedid": "sid", "oauth_consumer_key": consumer_key}}, f)
        config = {"DEBUG": False, "CORS_ALLOWED_ORIGINS": "*", "grade_identifier": "FINAL_GRADE",
                  "session_dir": self.dir, "send_grade_to_lms": True, "model_name": "m"}
        config.update(cfg)
        raw = json.dumps({"studentInput": "####TASK\nT\n####ANSWER\nMy answer", "token": "tok"})
        env = {"REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(raw.encode()))}
        saved_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        saved_io = sys.stdin, sys.stdout
        sys.stdin, sys.stdout = io.StringIO(raw), io.StringIO()
        try:
            self.g.run(config)
            out = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout = saved_io
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return json.loads(out.split("\n\n", 1)[1])

    def test_listed_consumer_gets_answer_and_correction(self):
        out = self.run_cgi("sakai_key", result_data_consumers=["sakai_key"])
        self.assertTrue(out["lti_notified"])
        key, score, extra = self.sent[0]
        self.assertEqual(score, 0.8)
        self.assertIn("My answer", extra["result_text"])
        self.assertIn("Well done.", extra["result_text"])

    def test_other_consumers_are_called_exactly_as_before(self):
        self.run_cgi("openedx_key", result_data_consumers=["sakai_key"])
        self.assertEqual(self.sent[0][2], {})                  # no extra argument at all

    def test_default_configuration_sends_no_text(self):
        self.run_cgi("sakai_key")
        self.assertEqual(self.sent[0][2], {})


if __name__ == "__main__":
    unittest.main()
