"""lti-receiver.py checks the OAuth signature of the LTI launch, and aigrader.py logs course/activity.

The launches are signed here with oauthlib (an independent implementation), as an LMS would do.

Run:   python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import os
import sys
import time
import unittest
import urllib.parse

try:
    from oauthlib.oauth1 import Client, SIGNATURE_TYPE_BODY
except ImportError:       # pragma: no cover
    Client = None

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
URL = "https://tool.example.org/cgi-bin/lti-receiver.py"
SECRET = "s3cr3t/with+odd=chars"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, filename))
    module = importlib.util.module_from_spec(spec)
    saved = sys.stdout
    spec.loader.exec_module(module)
    module._wrapper_keepalive = sys.stdout       # aigrader.py wraps stdout; keep the wrapper (and its buffer) alive
    sys.stdout = saved
    return module


def sign(fields, url=URL, secret=SECRET, key="sakai_key", ts=None):
    client = Client(key, client_secret=secret, signature_type=SIGNATURE_TYPE_BODY,
                    timestamp=str(int(ts or time.time())))
    _, _, body = client.sign(url, http_method="POST", body=urllib.parse.urlencode(fields),
                             headers={"Content-Type": "application/x-www-form-urlencoded"})
    return body


@unittest.skipIf(Client is None, "oauthlib is not installed (pip install oauthlib)")
class LaunchSignatureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = load("lti_receiver_sig_test", "lti-receiver.py")

    def setUp(self):
        self._env = {k: os.environ.get(k) for k in
                     ("REQUEST_METHOD", "CONTENT_LENGTH", "QUERY_STRING", "REQUEST_URI", "HTTP_HOST",
                      "HTTP_X_FORWARDED_PROTO", "HTTPS")}
        self._stdin = sys.stdin
        self.r._RAW_BODY = None

    def tearDown(self):
        sys.stdin = self._stdin
        self.r._RAW_BODY = None
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def check(self, body, query="", secret=SECRET, now=None):
        data = body.encode("utf-8")
        os.environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)), QUERY_STRING=query,
                          REQUEST_URI="/cgi-bin/lti-receiver.py" + ("?" + query if query else ""),
                          HTTP_HOST="tool.example.org", HTTP_X_FORWARDED_PROTO="https")
        sys.stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        self.r._RAW_BODY = None
        return self.r.check_launch_signature(secrets={"sakai_key": secret}, now=now)[0]

    FIELDS = [("context_id", "ESP_0_3701"), ("context_title", "Espacio ñandú & co"), ("resource_link_id", "content:9975"),
              ("roles", "Instructor"), ("lis_result_sourcedid", "a:::b/c"), ("custom_tarea", "examen b2 + 1"),
              ("custom_blank", "")]

    def test_valid_launch(self):
        self.assertEqual(self.check(sign(self.FIELDS)), "ok")

    def test_blank_values_and_special_characters_are_part_of_the_signature(self):
        body = sign(self.FIELDS)
        self.assertIn("custom_blank=", body)
        self.assertEqual(self.check(body), "ok")

    def test_changed_custom_field_is_rejected(self):
        body = sign(self.FIELDS).replace("examen+b2", "examen+c1")
        self.assertNotEqual(body, sign(self.FIELDS))
        self.assertEqual(self.check(body), "bad_signature")

    def test_role_escalation_is_rejected(self):
        body = sign([("roles", "Learner")] + self.FIELDS[1:]).replace("Learner", "Instructor")
        self.assertEqual(self.check(body), "bad_signature")

    def test_extra_field_added_is_rejected(self):
        self.assertEqual(self.check(sign(self.FIELDS) + "&custom_rubrica=gives+me+5"), "bad_signature")

    def test_wrong_secret(self):
        self.assertEqual(self.check(sign(self.FIELDS, secret="other")), "bad_signature")

    def test_query_string_parameters_are_signed_too(self):
        url = URL + "?file=/C1.html"
        self.assertEqual(self.check(sign(self.FIELDS, url=url), query="file=/C1.html"), "ok")
        self.assertEqual(self.check(sign(self.FIELDS, url=url), query="file=/other.html"), "bad_signature")

    def test_unsigned_launch(self):
        self.assertEqual(self.check(urllib.parse.urlencode(self.FIELDS)), "unsigned")

    def test_old_timestamp(self):
        self.assertEqual(self.check(sign(self.FIELDS, ts=time.time() - 7200)), "bad_timestamp")

    def test_unknown_consumer_and_missing_secret(self):
        self.assertEqual(self.check(sign(self.FIELDS, key="nobody_key")), "unknown_consumer")
        self.assertEqual(self.check(sign(self.FIELDS), secret=""), "no_secret")

    def test_get_all_params_still_works_after_the_signature_check(self):
        body = sign(self.FIELDS)
        self.check(body)
        params = self.r.get_all_params()
        self.assertEqual(params["resource_link_id"], "content:9975")
        self.assertEqual(params["oauth_consumer_key"], "sakai_key")

    def test_public_base_url_setting(self):
        self.r.PUBLIC_BASE_URL = "https://tool.example.org"
        try:
            os.environ["HTTP_X_FORWARDED_PROTO"] = "http"       # a proxy that does not tell the truth
            data = sign(self.FIELDS)
            os.environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)), QUERY_STRING="",
                              REQUEST_URI="/cgi-bin/lti-receiver.py", HTTP_HOST="internal:8080")
            sys.stdin = io.TextIOWrapper(io.BytesIO(data.encode()), encoding="utf-8")
            self.r._RAW_BODY = None
            self.assertEqual(self.r.check_launch_signature(secrets={"sakai_key": SECRET})[0], "ok")
        finally:
            self.r.PUBLIC_BASE_URL = ""

    def test_launch_log_line_has_course_and_activity_but_no_person_data(self):
        params = dict(self.FIELDS, oauth_consumer_key="sakai_key", lis_person_name_full="Ana Pérez",
                      lis_person_contact_email_primary="ana@x.es", user_id="u1")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.r.log_launch("ok", params)
        line = err.getvalue()
        for expected in ("event=lti_launch", "sig=ok", "ctx=ESP_0_3701", "link=content:9975", "role=instructor"):
            self.assertIn(expected, line)
        for forbidden in ("Ana", "ana%40", "u1", "examen"):
            self.assertNotIn(forbidden, line)
        self.assertEqual(line.count("\n"), 1)


class GraderLogContextTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = load("aigrader_log_ctx_test", "aigrader.py")

    def tearDown(self):
        self.g.set_log_context({})

    def line(self, **fields):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.g.log_event("ai_ok", **fields)
        return err.getvalue()

    def test_context_is_added_to_every_line(self):
        self.g.set_log_context({"oauth_consumer_key": "sakai_key", "context_id": "ESP_0_3701",
                                "context_title": "ESPACIO PRUEBAS LTI", "resource_link_id": "content:9975",
                                "resource_link_title": "Examen B2", "tool_consumer_instance_guid": "poliformat.upv.es",
                                "lis_person_name_full": "Ana Pérez", "user_id": "u1"})
        line = self.line(provider="openai")
        for expected in ("provider=openai", "consumer=sakai_key", "ctx=ESP_0_3701", "ctx_title=ESPACIO%20PRUEBAS%20LTI",
                         "link=content:9975", "link_title=Examen%20B2", "lms=poliformat.upv.es"):
            self.assertIn(expected, line)
        self.assertNotIn("Ana", line)
        self.assertNotIn("u1", line)

    def test_no_context_means_same_line_as_before(self):
        self.assertNotIn("ctx=", self.line(provider="openai"))

    def test_context_is_cleared_when_there_is_no_session(self):
        self.g.set_log_context({"context_id": "X"})
        self.g.set_log_context({})
        self.assertNotIn("ctx=", self.line())

    def test_line_is_still_readable_by_the_monitoring_parser(self):
        spec = importlib.util.spec_from_file_location(
            "ai_events", os.path.join(ROOT, "deploy", "monitoring", "lti-health-ai-events.py"))
        mon = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mon)
        self.g.set_log_context({"context_id": "ESP_0_3701", "resource_link_id": "content:9975"})
        saved_argv, sys.argv = sys.argv, ["evaluate-test.py"]      # under `python -m unittest` argv[0] has spaces
        try:
            text = self.line(provider="openai").strip()
        finally:
            sys.argv = saved_argv
        event = mon.parse_event_line("2026/12/11 12:00:00 [error] 1#1: *1 FastCGI sent in stderr: \"" + text)
        self.assertIsNotNone(event)
        self.assertEqual((event["event"], event["ctx"], event["link"]), ("ai_ok", "ESP_0_3701", "content:9975"))


if __name__ == "__main__":
    unittest.main()
