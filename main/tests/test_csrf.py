import unittest
from types import SimpleNamespace

from fastapi import HTTPException

from csrf import is_valid_csrf, issue_csrf_token, require_csrf


def req():
    return SimpleNamespace(session={})


class CsrfTests(unittest.TestCase):
    def test_issue_is_stable_and_per_key(self):
        r = req()
        a = issue_csrf_token(r, "k1")
        self.assertEqual(a, issue_csrf_token(r, "k1"))
        self.assertNotEqual(a, issue_csrf_token(r, "k2"))

    def test_validation(self):
        r = req()
        token = issue_csrf_token(r, "k")
        self.assertTrue(is_valid_csrf(r, token, "k"))
        for bad in ("", None, "x", 123, "日本語"):
            self.assertFalse(is_valid_csrf(r, bad, "k"))
        self.assertFalse(is_valid_csrf(req(), token, "k"))  # セッションに無ければ拒否

    def test_require_raises_403_with_message(self):
        with self.assertRaises(HTTPException) as ctx:
            require_csrf(req(), "x", "k", "NG")
        self.assertEqual((ctx.exception.status_code, ctx.exception.detail), (403, "NG"))


if __name__ == "__main__":
    unittest.main()
