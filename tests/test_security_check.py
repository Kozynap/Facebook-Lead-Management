import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from flask import Flask, jsonify

import auth
import security_check
from security_check import Reply
from security_headers import register_security_headers

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORIGIN = "http://localhost"


def protected_app(settings: auth.AuthSettings) -> Flask:
    app = Flask("check_target", template_folder=os.path.join(REPO_DIR, "templates"),
                static_folder=os.path.join(REPO_DIR, "static"))
    register_security_headers(app)
    auth.register_auth(app, settings, secure_cookies=False)
    app.add_url_rule("/", "home", lambda: "dashboard")
    app.add_url_rule("/api/leads", "leads", lambda: jsonify([]))
    return app


def flask_fetcher(client):
    def fetch(method, url, form):
        kwargs = {"data": form} if form is not None else ({"json": {}} if method != "GET" else {})
        response = client.open(url[len(ORIGIN):], method=method, **kwargs)
        return Reply(response.status_code, {k.lower(): v for k, v in response.headers.items()},
                     response.get_data(as_text=True))
    return fetch


def open_house_fetcher(method, url, form):
    leaky = any(part in url for part in ("login_credentials", "app.py", "secret_key"))
    body = '{"password_hash": "pbkdf2:sha256:1$x$y"}' if leaky else "<form method='get'><input type='password' value='abc'>"
    return Reply(200, {}, body)


def results_by_name(results):
    return {name: ok for name, ok, _ in results}


class CheckerOnProtectedAppTests(unittest.TestCase):
    def test_a_properly_protected_app_passes_every_check(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(auth, "PASSWORD_HASH_METHOD", "pbkdf2:sha256:1000"):
            settings = auth.AuthSettings.for_directory(tmp)
            auth.save_credentials(settings.credentials_path, "test-user", "Test-Login-Pass-1")
            client = protected_app(settings).test_client()
            results = security_check.run_checks(flask_fetcher(client), ORIGIN, try_wrong_login=True)
        failed = [(name, detail) for name, ok, detail in results if not ok]
        self.assertEqual(failed, [])
        self.assertGreaterEqual(len(results), 8)


class CheckerOnVulnerableAppTests(unittest.TestCase):
    def test_an_open_app_fails_the_important_checks(self):
        results = results_by_name(security_check.run_checks(open_house_fetcher, ORIGIN, try_wrong_login=True))
        self.assertFalse(results["Dashboard page redirects strangers to the login"])
        self.assertFalse(results["Every data/upload/export route refuses strangers (401)"])
        self.assertFalse(results["Secret and source files cannot be downloaded"])
        self.assertFalse(results["Login form sends the password by POST (never in the URL)"])
        self.assertFalse(results["Password box is not pre-filled"])
        self.assertFalse(results["Browser protection headers are present"])
        self.assertFalse(results["A wrong password is rejected without a session"])

    def test_leaked_file_names_are_reported(self):
        _, ok, detail = security_check.check_no_secret_files(open_house_fetcher, ORIGIN)
        self.assertFalse(ok)
        self.assertIn("/login_credentials.json", detail)


class HttpsCheckTests(unittest.TestCase):
    def fetcher_answering(self, status, location=""):
        headers = {"location": location} if location else {}
        return lambda method, url, form: Reply(status, headers, "")

    def test_redirect_to_https_passes(self):
        check = security_check.check_https_enforced(self.fetcher_answering(301, "https://example.com/login"), "https://example.com")
        self.assertTrue(check[1])

    def test_plain_http_being_served_fails(self):
        for status in (200, 404):
            with self.subTest(status=status):
                check = security_check.check_https_enforced(self.fetcher_answering(status), "https://example.com")
                self.assertFalse(check[1])

    def test_redirect_to_another_http_page_fails(self):
        check = security_check.check_https_enforced(self.fetcher_answering(302, "http://example.com/login"), "https://example.com")
        self.assertFalse(check[1])

    def test_check_is_skipped_for_local_http_testing(self):
        self.assertTrue(security_check.check_https_enforced(self.fetcher_answering(200), "http://localhost:5000")[1])


class CommandLineTests(unittest.TestCase):
    def run_main(self, fetcher):
        out = io.StringIO()
        with mock.patch.object(security_check, "http_fetcher", fetcher), contextlib.redirect_stdout(out):
            code = security_check.main(["--url", ORIGIN])
        return code, out.getvalue()

    def test_exit_code_is_one_when_anything_fails(self):
        code, output = self.run_main(open_house_fetcher)
        self.assertEqual(code, 1)
        self.assertIn("[FAIL]", output)

    def test_url_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            security_check.main([])


if __name__ == "__main__":
    unittest.main()
