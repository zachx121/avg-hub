import os
import pathlib
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

SRC_DIR = pathlib.Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from agy_hub import web


class WebAuthTests(unittest.TestCase):
    def test_password_hash_cookie_and_rate_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = pathlib.Path(tmp)
            with mock.patch.object(web._hub, "HUB_DATA_DIR", data_dir):
                p = web.set_web_auth_password("my-secret-99")
                self.assertTrue(p.is_file())
                mode = stat.S_IMODE(os.stat(p).st_mode)
                self.assertEqual(mode, 0o600)
                raw = p.read_text(encoding="utf-8")
                self.assertNotIn("my-secret-99", raw)

                cfg = web._load_web_auth_cfg()
                self.assertIsNotNone(cfg)
                self.assertTrue(web._verify_web_password("my-secret-99", cfg))
                self.assertFalse(web._verify_web_password("wrong-pass", cfg))

                tok, max_age = web._sign_auth_cookie(cfg)
                self.assertGreater(max_age, 0)
                self.assertTrue(web._verify_auth_cookie(f"{web._WEB_AUTH_COOKIE}={tok}", cfg))
                self.assertFalse(web._verify_auth_cookie(f"{web._WEB_AUTH_COOKIE}={tok}x", cfg))

                expired_tok = f"{int(time.time()) - 10}.deadbeef"
                self.assertFalse(web._verify_auth_cookie(f"{web._WEB_AUTH_COOKIE}={expired_tok}", cfg))

        # Rate limit per IP
        ip = "192.168.68.199"
        web._clear_auth_failure(ip)
        for _ in range(web._WEB_AUTH_MAX_FAILS):
            allowed, _ = web._check_auth_rate_limit(ip)
            self.assertTrue(allowed)
            web._record_auth_failure(ip)
        allowed, retry_s = web._check_auth_rate_limit(ip)
        self.assertFalse(allowed)
        self.assertGreater(retry_s, 0)
        web._clear_auth_failure(ip)
        allowed, _ = web._check_auth_rate_limit(ip)
        self.assertTrue(allowed)


if __name__ == "__main__":
    unittest.main()
