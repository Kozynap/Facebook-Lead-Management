import os
import tempfile
import unittest
from unittest import mock

from flask import Flask, jsonify

import auth

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USERNAME = "test-user"
PASSWORD = "Test-Login-Pass-1"


def build_app(settings: auth.AuthSettings, secure_cookies: bool = False) -> Flask:
    app = Flask(
        "auth_test_app",
        template_folder=os.path.join(REPO_DIR, "templates"),
        static_folder=os.path.join(REPO_DIR, "static"),
    )
    auth.register_auth(app, settings, secure_cookies=secure_cookies)

    @app.route("/")
    def home():
        return "home"

    @app.route("/api/data")
    def data():
        return jsonify({"ok": True})

    return app


FAST_HASH_METHOD = "pbkdf2:sha256:1000"


class AuthTestCase(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(auth, "PASSWORD_HASH_METHOD", FAST_HASH_METHOD)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.settings = auth.AuthSettings.for_directory(self._dir.name)
        auth.save_credentials(self.settings.credentials_path, USERNAME, PASSWORD)
        self.app = build_app(self.settings)
        self.client = self.app.test_client()

    def login(self, username=USERNAME, password=PASSWORD, **extra):
        return self.client.post("/login", data={"username": username, "password": password, **extra})


class AccessControlTests(AuthTestCase):
    def test_page_redirects_to_login_when_logged_out(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_api_returns_401_json_when_logged_out(self):
        response = self.client.get("/api/data")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "Authentication required.")

    def test_login_page_and_static_files_stay_public(self):
        self.assertEqual(self.client.get("/login").status_code, 200)
        with self.client.get("/static/css/style.css") as response:
            self.assertEqual(response.status_code, 200)

    def test_logged_in_user_reaches_pages_and_api(self):
        self.login()
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/api/data").status_code, 200)

    def test_logout_ends_the_session(self):
        self.login()
        self.client.post("/logout")
        self.assertEqual(self.client.get("/api/data").status_code, 401)

    def test_visiting_logout_link_does_not_log_you_out(self):
        self.login()
        self.client.get("/logout")
        self.assertEqual(self.client.get("/api/data").status_code, 200)


class LoginTests(AuthTestCase):
    def test_wrong_password_is_rejected_with_generic_message(self):
        response = self.login(password="wrong-password-123")
        self.assertEqual(response.status_code, 401)
        self.assertIn(b"Incorrect username or password.", response.data)
        self.assertEqual(self.client.get("/api/data").status_code, 401)

    def test_wrong_username_gets_the_same_message(self):
        response = self.login(username="someone-else")
        self.assertEqual(response.status_code, 401)
        self.assertIn(b"Incorrect username or password.", response.data)

    def test_empty_form_is_rejected(self):
        response = self.client.post("/login", data={})
        self.assertEqual(response.status_code, 401)

    def test_session_cookie_is_httponly_and_samesite_lax(self):
        response = self.login()
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)

    def test_session_cookie_is_secure_in_production_mode(self):
        app = build_app(self.settings, secure_cookies=True)
        response = app.test_client().post(
            "/login", data={"username": USERNAME, "password": PASSWORD}, base_url="https://localhost")
        self.assertIn("Secure", response.headers["Set-Cookie"])

    def test_next_url_is_followed_when_local(self):
        response = self.login(next="/reports?month=2026-11")
        self.assertEqual(response.headers["Location"], "/reports?month=2026-11")

    def test_next_url_to_another_site_is_ignored(self):
        for hostile in ("//evil.example", "https://evil.example", "/\\evil.example"):
            with self.subTest(hostile=hostile):
                self.client.post("/logout")
                response = self.login(next=hostile)
                self.assertEqual(response.headers["Location"], "/")


class ThrottleTests(AuthTestCase):
    def test_lockout_after_repeated_failures(self):
        for _ in range(auth.MAX_FAILED_LOGINS):
            self.assertEqual(self.login(password="wrong-password-123").status_code, 401)
        blocked = self.login()
        self.assertEqual(blocked.status_code, 429)
        self.assertIn(b"Too many failed attempts", blocked.data)
        self.assertEqual(self.client.get("/api/data").status_code, 401)

    def test_successful_login_resets_the_failure_count(self):
        for _ in range(auth.MAX_FAILED_LOGINS - 1):
            self.login(password="wrong-password-123")
        self.assertEqual(self.login().status_code, 302)
        self.client.post("/logout")
        for _ in range(auth.MAX_FAILED_LOGINS - 1):
            self.assertEqual(self.login(password="wrong-password-123").status_code, 401)

    def test_other_clients_are_not_locked_out(self):
        for _ in range(auth.MAX_FAILED_LOGINS):
            self.client.post("/login", data={"username": USERNAME, "password": "x" * 12},
                             headers={"X-Forwarded-For": "203.0.113.9"})
        other = self.client.post("/login", data={"username": USERNAME, "password": PASSWORD},
                                 headers={"X-Forwarded-For": "198.51.100.7"})
        self.assertEqual(other.status_code, 302)

    def test_spoofed_leading_forwarded_address_does_not_bypass_lockout(self):
        for attempt in range(auth.MAX_FAILED_LOGINS):
            self.client.post("/login", data={"username": USERNAME, "password": "x" * 12},
                             headers={"X-Forwarded-For": f"10.9.9.{attempt}, 203.0.113.9"})
        response = self.client.post("/login", data={"username": USERNAME, "password": PASSWORD},
                                    headers={"X-Forwarded-For": "10.1.1.1, 203.0.113.9"})
        self.assertEqual(response.status_code, 429)


class LoginThrottleUnitTests(unittest.TestCase):
    def test_failures_expire_after_the_window(self):
        now = [1000.0]
        throttle = auth.LoginThrottle(max_failures=2, window_seconds=60, clock=lambda: now[0])
        throttle.record_failure("ip")
        throttle.record_failure("ip")
        self.assertGreater(throttle.retry_after("ip"), 0)
        now[0] += 61
        self.assertEqual(throttle.retry_after("ip"), 0)


class SetupAndFailClosedTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(auth, "PASSWORD_HASH_METHOD", FAST_HASH_METHOD)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.settings = auth.AuthSettings.for_directory(self._dir.name)

    def test_without_credentials_nobody_can_log_in(self):
        client = build_app(self.settings).test_client()
        self.assertEqual(client.get("/login").status_code, 503)
        response = client.post("/login", data={"username": USERNAME, "password": PASSWORD})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(client.get("/api/data").status_code, 401)

    def test_corrupt_credentials_file_fails_closed(self):
        with open(self.settings.credentials_path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertIsNone(auth.load_credentials(self.settings.credentials_path))

    def test_saved_credentials_never_contain_the_plain_password(self):
        auth.save_credentials(self.settings.credentials_path, USERNAME, PASSWORD)
        with open(self.settings.credentials_path, "r", encoding="utf-8") as handle:
            stored = handle.read()
        self.assertNotIn(PASSWORD, stored)
        self.assertIn("pbkdf2:sha256", stored)

    def test_weak_or_malformed_credentials_are_refused(self):
        with self.assertRaises(auth.AuthConfigError):
            auth.save_credentials(self.settings.credentials_path, USERNAME, "short")
        with self.assertRaises(auth.AuthConfigError):
            auth.save_credentials(self.settings.credentials_path, "a b", PASSWORD)
        self.assertFalse(os.path.exists(self.settings.credentials_path))

    def test_secret_key_is_created_once_and_reused(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(auth.SECRET_KEY_ENV, None)
            first = auth.load_or_create_secret_key(self.settings.secret_key_path)
            second = auth.load_or_create_secret_key(self.settings.secret_key_path)
        self.assertEqual(first, second)
        self.assertGreaterEqual(len(first), 32)

    def test_secret_key_env_var_wins(self):
        with mock.patch.dict(os.environ, {auth.SECRET_KEY_ENV: "from-environment"}):
            self.assertEqual(auth.load_or_create_secret_key(self.settings.secret_key_path), "from-environment")


class DownloadCodeTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.settings = auth.AuthSettings.for_directory(self._dir.name)
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop(auth.DOWNLOAD_CODE_ENV, None)

    def write_code(self, text):
        with open(self.settings.download_code_path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_unconfigured_code_never_matches_anything(self):
        self.assertFalse(auth.download_code_is_configured(self.settings))
        for guess in ("changeme", "", None, 123):
            self.assertFalse(auth.download_code_matches(self.settings, guess))

    def test_empty_file_counts_as_unconfigured(self):
        self.write_code("  \n")
        self.assertFalse(auth.download_code_is_configured(self.settings))

    def test_configured_code_matches_only_exactly(self):
        self.write_code("s3cret-Code\n")
        self.assertTrue(auth.download_code_matches(self.settings, " s3cret-Code "))
        self.assertFalse(auth.download_code_matches(self.settings, "s3cret-code"))
        self.assertFalse(auth.download_code_matches(self.settings, ["s3cret-Code"]))

    def test_environment_variable_overrides_the_file(self):
        self.write_code("from-file")
        os.environ[auth.DOWNLOAD_CODE_ENV] = "from-env"
        self.assertTrue(auth.download_code_matches(self.settings, "from-env"))
        self.assertFalse(auth.download_code_matches(self.settings, "from-file"))

    def test_non_ascii_guess_does_not_crash(self):
        self.write_code("plain-ascii")
        self.assertFalse(auth.download_code_matches(self.settings, "pässword"))


class UploadCodeTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.settings = auth.AuthSettings.for_directory(self._dir.name)
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (auth.UPLOAD_CODE_ENV, auth.DOWNLOAD_CODE_ENV):
            os.environ.pop(name, None)

    def write_code(self, path, text):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_unconfigured_upload_code_never_matches_anything(self):
        self.assertFalse(auth.upload_code_is_configured(self.settings))
        for guess in ("changeme", "", None, 123):
            self.assertFalse(auth.upload_code_matches(self.settings, guess))

    def test_configured_upload_code_matches_only_exactly(self):
        self.write_code(self.settings.upload_code_path, "Up-Pass-1\n")
        self.assertTrue(auth.upload_code_matches(self.settings, " Up-Pass-1 "))
        self.assertFalse(auth.upload_code_matches(self.settings, "up-pass-1"))

    def test_environment_variable_overrides_the_file(self):
        self.write_code(self.settings.upload_code_path, "from-file")
        os.environ[auth.UPLOAD_CODE_ENV] = "from-env"
        self.assertTrue(auth.upload_code_matches(self.settings, "from-env"))
        self.assertFalse(auth.upload_code_matches(self.settings, "from-file"))

    def test_upload_and_download_codes_are_independent(self):
        self.write_code(self.settings.upload_code_path, "upload-secret")
        self.write_code(self.settings.download_code_path, "download-secret")
        self.assertFalse(auth.upload_code_matches(self.settings, "download-secret"))
        self.assertFalse(auth.download_code_matches(self.settings, "upload-secret"))

    def test_only_the_download_code_configured_leaves_uploads_closed(self):
        self.write_code(self.settings.download_code_path, "download-secret")
        self.assertFalse(auth.upload_code_is_configured(self.settings))


if __name__ == "__main__":
    unittest.main()
