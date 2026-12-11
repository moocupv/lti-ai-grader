"""lti-receiver.py reads the LTI launch POST without the `cgi` module (removed in Python 3.13).

Run:   python3 -m unittest discover -s tests -v
"""
import importlib.util
import io
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))


class ReceiverPostTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        saved = sys.stdout
        spec = importlib.util.spec_from_file_location("lti_receiver_post_test", os.path.join(ROOT, "lti-receiver.py"))
        cls.r = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.r)
        sys.stdout = saved

    def setUp(self):
        self._env = {k: os.environ.get(k) for k in ("REQUEST_METHOD", "CONTENT_LENGTH", "QUERY_STRING")}
        self._stdin = sys.stdin

    def tearDown(self):
        sys.stdin = self._stdin
        for k, v in self._env.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def params(self, body=b"", query="", method="POST", length=None):
        os.environ.update(REQUEST_METHOD=method, QUERY_STRING=query,
                          CONTENT_LENGTH=str(len(body)) if length is None else length)
        sys.stdin = io.TextIOWrapper(io.BytesIO(body), encoding="utf-8")
        self.r._RAW_BODY = None        # one request per process in CGI; tests reuse the module
        return self.r.get_all_params()

    def test_lti_launch_post_with_special_characters(self):
        body = (b"oauth_consumer_key=sakai_key&lis_result_sourcedid=a%3Ab%2Fc"
                b"&lis_outcome_service_url=https%3A%2F%2Fx.org%2Fo&custom_x=%C3%B1and%C3%BA+%E6%97%A5")
        got = self.params(body, query="file=%2FC1.html")
        self.assertEqual(got["oauth_consumer_key"], "sakai_key")
        self.assertEqual(got["lis_result_sourcedid"], "a:b/c")
        self.assertEqual(got["lis_outcome_service_url"], "https://x.org/o")
        self.assertEqual(got["custom_x"], "ñandú 日")
        self.assertEqual(got["file"], "/C1.html")

    def test_repeated_keys_give_a_list_and_blank_values_are_dropped(self):
        got = self.params(b"a=1&a=2&b=&c=3")
        self.assertEqual(got, {"a": ["1", "2"], "c": "3"})

    def test_same_key_in_body_and_url_gives_a_list_body_first(self):
        self.assertEqual(self.params(b"k=post", query="k=url")["k"], ["post", "url"])

    def test_get_ignores_the_body_and_empty_or_invalid_length_is_safe(self):
        self.assertEqual(self.params(b"a=1", query="q=1", method="GET"), {"q": "1"})
        self.assertEqual(self.params(b"a=1", length=""), {})
        self.assertEqual(self.params(b"a=1", length="abc"), {})

    def test_body_is_capped(self):
        big = b"a=" + b"x" * (self.r.MAX_POST_BYTES + 10)
        self.assertEqual(len(self.params(big)["a"]), self.r.MAX_POST_BYTES - 2)


if __name__ == "__main__":
    unittest.main()
