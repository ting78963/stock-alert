import base64
import json
import unittest
from unittest.mock import Mock

from money_flow_auth_v1 import AuthError, Session, TokenHTTP, scoped_mailbox

URL = "https://abcdefghijklmnopqrst.supabase.co"
UID = "c4fbd58a-283a-4a16-b7eb-8ab4fc315f1e"
KEY = "sb_publishable_example"


def response(n=1, **claims):
    payload = {"sub": UID, "role": "authenticated", "iss": URL+"/auth/v1", **claims}
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return {"access_token": "a."+encoded+".s"+str(n), "refresh_token": "r"+str(n),
            "expires_in": 3600, "user": {"id": UID}}


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.call = Mock(side_effect=[response(1), response(2), response(3)])
        self.pw = Mock(return_value="test-password")
        self.session = Session(self.call, URL+"/auth/v1", UID, "test@example.invalid",
                               self.pw, clock=lambda: self.now)

    def test_login_and_cache(self):
        self.assertEqual(self.session(), self.session())
        self.call.assert_called_once_with("password", {"email":"test@example.invalid",
                                                        "password":"test-password"})

    def test_rotation(self):
        self.session()
        self.now = 3550
        self.assertEqual(self.session(), response(2)["access_token"])
        self.call.assert_called_with("refresh_token", {"refresh_token":"r1"})
        self.now += 3550
        self.session()
        self.call.assert_called_with("refresh_token", {"refresh_token":"r2"})
        self.pw.assert_called_once()

    def test_failed_refresh_locks_and_no_leak(self):
        self.session()
        self.now = 3550
        self.call.side_effect = RuntimeError("test-password r1")
        for _ in range(2):
            with self.assertRaisesRegex(AuthError, "explicit restart|session locked") as cm:
                self.session()
            self.assertNotIn("test-password", str(cm.exception))
            self.assertNotIn("r1", str(cm.exception))
        self.assertEqual(self.call.call_count, 2)
        self.assertIsNone(self.session.refresh)
        self.pw.assert_called_once()

    def test_bad_claims(self):
        for values in ({"sub":"bad"}, {"role":"service_role"}, {"iss":"https://wrong"}):
            with self.subTest(values=values):
                s = Session(Mock(return_value=response(**values)), URL+"/auth/v1", UID,
                            "test@example.invalid", self.pw)
                with self.assertRaises(AuthError):
                    s()

    def test_bad_response(self):
        for data in ({}, {**response(), "expires_in":0}, {**response(), "expires_in":True},
                     {**response(), "user":{"id":"wrong"}}):
            s = Session(Mock(return_value=data), URL+"/auth/v1", UID,
                        "test@example.invalid", self.pw)
            with self.assertRaises(AuthError):
                s()

    def test_lazy_and_scope(self):
        scoped_mailbox(URL, KEY, UID, "test@example.invalid", self.pw)
        self.pw.assert_not_called()
        for url, key in (("http://abcdef.supabase.co", KEY), (URL, "sb_secret_bad"),
                         (URL, KEY+"\n")):
            with self.assertRaises(ValueError):
                TokenHTTP(url, key)

    def test_response_too_late(self):
        def call(*args):
            self.now = 3601
            return response()
        self.session.call = call
        with self.assertRaises(AuthError):
            self.session()


if __name__ == "__main__":
    unittest.main()
