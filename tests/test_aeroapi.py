import io
import json
import os
import stat
import tempfile
import unittest
import urllib.error
from unittest import mock

from flight_tracker import aeroapi
from flight_tracker.aeroapi import AeroAPI, AeroAPIError, ApiKey, KeySetupError, load_key, save_key

KEY = "abcdEFGH1234ijklMNOP5678qrst"


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class KeyLoading(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "aeroapi_key")

    def tearDown(self):
        self.dir.cleanup()

    def test_save_then_load_is_private(self):
        save_key(KEY, self.path)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        k = load_key({"key_file": self.path}, environ={})
        self.assertEqual(k.reveal(), KEY)

    def test_world_readable_file_refused(self):
        save_key(KEY, self.path)
        os.chmod(self.path, 0o644)
        with self.assertRaises(KeySetupError) as cm:
            load_key({"key_file": self.path}, environ={})
        self.assertNotIn(KEY, str(cm.exception))

    def test_symlink_refused(self):
        save_key(KEY, self.path)
        link = self.path + ".link"
        os.symlink(self.path, link)
        with self.assertRaises(KeySetupError):
            load_key({"key_file": link}, environ={})

    def test_missing_is_none(self):
        self.assertIsNone(load_key({"key_file": self.path}, environ={}))

    def test_key_in_config_refused(self):
        with self.assertRaises(KeySetupError):
            load_key({"key": KEY}, environ={})

    def test_order_systemd_then_env_then_file(self):
        save_key("file" + KEY, self.path)
        cred = os.path.join(self.dir.name, "creds")
        save_key("cred" + KEY, os.path.join(cred, "aeroapi_key"))
        env = {"AEROAPI_KEY": "env" + KEY, "CREDENTIALS_DIRECTORY": cred}
        self.assertEqual(load_key({"key_file": self.path}, env).reveal(), "cred" + KEY)
        del env["CREDENTIALS_DIRECTORY"]
        self.assertEqual(load_key({"key_file": self.path}, env).reveal(), "env" + KEY)

    def test_header_injection_refused(self):
        for bad in (KEY + "\r\nX-Evil: 1", "short", KEY + " x"):
            with self.assertRaises(KeySetupError):
                ApiKey(bad, "test")

    def test_repr_masks(self):
        k = ApiKey(KEY, "test")
        self.assertNotIn(KEY, repr(k))
        self.assertNotIn(KEY, str(k))
        self.assertIn("5678qrst"[-4:], repr(k))


class Client(unittest.TestCase):
    def setUp(self):
        self.api = AeroAPI(ApiKey(KEY, "test"))

    def test_sends_header_over_https(self):
        seen = {}

        def fake_open(req, timeout):
            seen["url"], seen["key"] = req.full_url, req.get_header("X-apikey")
            return FakeResp(json.dumps({"flights": []}).encode())

        with mock.patch.object(self.api._opener, "open", fake_open):
            self.api.flights("UAL 12/../x")
        self.assertTrue(seen["url"].startswith("https://aeroapi.flightaware.com/aeroapi/flights/"))
        self.assertIn("UAL%2012%2F..%2Fx", seen["url"])
        self.assertEqual(seen["key"], KEY)

    def test_errors_never_contain_key(self):
        def fail(req, timeout):
            raise urllib.error.URLError(f"boom {KEY}")

        with mock.patch.object(self.api._opener, "open", fail):
            with self.assertRaises(AeroAPIError) as cm:
                self.api.usage()
        self.assertNotIn(KEY, str(cm.exception))
        self.assertNotIn(KEY, self.api.last_error)

    def test_401_message(self):
        def fail(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

        with mock.patch.object(self.api._opener, "open", fail):
            with self.assertRaises(AeroAPIError) as cm:
                self.api.usage()
        self.assertEqual(cm.exception.status, 401)
        self.assertIn("rejected the key", str(cm.exception))

    def test_redirect_refused(self):
        h = aeroapi._NoRedirect()
        req = mock.Mock(full_url="https://aeroapi.flightaware.com/aeroapi/x")
        with self.assertRaises(urllib.error.HTTPError):
            h.redirect_request(req, None, 302, "Found", {}, "https://evil.example/")

    def test_https_only_and_bad_paths(self):
        with self.assertRaises(ValueError):
            AeroAPI(None, base_url="http://aeroapi.flightaware.com/aeroapi")
        for bad in ("flights/x", "//evil.example/x", "/flights/../account"):
            with self.assertRaises(ValueError):
                self.api.get(bad)

    def test_disabled_without_key(self):
        self.assertFalse(AeroAPI(None).enabled)
        with self.assertRaises(AeroAPIError):
            AeroAPI(None).usage()


if __name__ == "__main__":
    unittest.main()
