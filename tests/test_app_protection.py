import io
import os
import re
import tempfile
import unittest
import zipfile
from unittest import mock

import auth
import db

USERNAME = "test-user"
LOGIN_PASSWORD = "Test-Login-Pass-1"
UPLOAD_PASSWORD = "Test-Upload-Pass-1"
DOWNLOAD_CODE = "Download-Test-9"

_state = {}


def write_text(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def setUpModule():
    tmp = tempfile.TemporaryDirectory()
    settings = auth.AuthSettings.for_directory(tmp.name)
    with mock.patch.object(auth, "PASSWORD_HASH_METHOD", "pbkdf2:sha256:1000"):
        auth.save_credentials(settings.credentials_path, USERNAME, LOGIN_PASSWORD)
    write_text(settings.upload_code_path, UPLOAD_PASSWORD)
    write_text(settings.download_code_path, DOWNLOAD_CODE)
    uploads_dir = os.path.join(tmp.name, "uploads")

    patches = [
        mock.patch.object(db, "DB_PATH", os.path.join(tmp.name, "leads.db")),
        mock.patch.dict(os.environ, {auth.SECRET_KEY_ENV: "test-only-secret-key"}),
    ]
    for patch in patches:
        patch.start()
    for name in (auth.UPLOAD_CODE_ENV, auth.DOWNLOAD_CODE_ENV):
        os.environ.pop(name, None)

    import app as flask_app
    patches += [
        mock.patch.object(flask_app, "AUTH_SETTINGS", settings),
        mock.patch.object(flask_app, "UPLOAD_DIR", uploads_dir),
        mock.patch.object(flask_app.app.extensions["auth"], "settings", settings),
    ]
    for patch in patches[2:]:
        patch.start()
    _state.update(tmp=tmp, patches=patches, app=flask_app.app, settings=settings, uploads_dir=uploads_dir)


def tearDownModule():
    for patch in reversed(_state["patches"]):
        patch.stop()
    _state["tmp"].cleanup()


def concrete_path(rule) -> str:
    return re.sub(r"<[^>]+>", "x", rule.rule)


def sample_export_zip(lead_ids) -> bytes:
    header = ("id,created_time,ad_id,ad_name,adset_id,adset_name,campaign_id,campaign_name,"
              "form_id,form_name,is_organic,platform,email,full_name,phone,street_address")
    rows = [
        f"{lead_id},2026-12-10T09:00:00+0530,1,Ad,1,Set,1,Camp,1,Form,false,fb,"
        f"{lead_id}@example.com,Person {lead_id},+919000000000,Street"
        for lead_id in lead_ids
    ]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Ad One/leads.csv", "\r\n".join([header, *rows]))
    return buffer.getvalue()


class EveryRouteIsProtectedTests(unittest.TestCase):
    def setUp(self):
        self.app = _state["app"]
        self.client = self.app.test_client()

    def protected_rules(self):
        return [rule for rule in self.app.url_map.iter_rules() if rule.endpoint not in auth.PUBLIC_ENDPOINTS]

    def test_there_are_routes_to_check(self):
        self.assertGreaterEqual(len(self.protected_rules()), 8)

    def test_no_route_answers_while_logged_out(self):
        for rule in self.protected_rules():
            for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                with self.subTest(route=rule.rule, method=method):
                    response = self.client.open(concrete_path(rule), method=method)
                    self.assertIn(response.status_code, (401, 302))
                    if rule.rule.startswith("/api/"):
                        self.assertEqual(response.status_code, 401)

    def test_lead_data_and_upload_are_closed_to_anonymous_visitors(self):
        self.assertEqual(self.client.get("/api/leads").status_code, 401)
        self.assertEqual(self.client.post("/api/upload").status_code, 401)
        self.assertEqual(self.client.patch("/api/leads/l:1", json={"status": "Cold"}).status_code, 401)

    def test_upload_size_limit_is_set(self):
        self.assertEqual(self.app.config["MAX_CONTENT_LENGTH"], 25 * 1024 * 1024)


class SecurityHeaderTests(unittest.TestCase):
    def setUp(self):
        self.client = _state["app"].test_client()
        self.client.post("/login", data={"username": USERNAME, "password": LOGIN_PASSWORD})

    def nonce_from(self, response) -> str:
        return re.search(r"'nonce-([^']+)'", response.headers["Content-Security-Policy"]).group(1)

    def test_dashboard_page_carries_matching_csp_nonce(self):
        response = self.client.get("/")
        nonce = self.nonce_from(response)
        self.assertIn(f'<script nonce="{nonce}">', response.get_data(as_text=True))

    def test_every_request_gets_a_fresh_nonce(self):
        self.assertNotEqual(self.nonce_from(self.client.get("/")), self.nonce_from(self.client.get("/")))

    def test_csp_forbids_framing_plugins_and_foreign_connections(self):
        policy = self.client.get("/").headers["Content-Security-Policy"]
        for required in ("frame-ancestors 'none'", "object-src 'none'", "connect-src 'self'",
                         "base-uri 'none'", "form-action 'self'"):
            self.assertIn(required, policy)
        self.assertNotIn("script-src 'self' 'unsafe-inline'", policy)

    def test_basic_hardening_headers_on_pages_and_api(self):
        for path in ("/", "/api/meta", "/login"):
            with self.subTest(path=path):
                headers = self.client.get(path).headers
                self.assertEqual(headers["X-Frame-Options"], "DENY")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Referrer-Policy"], "no-referrer")
                self.assertIn("max-age=", headers["Strict-Transport-Security"])
                self.assertEqual(headers["Cache-Control"], "no-store")

    def test_static_files_stay_cacheable(self):
        with self.client.get("/static/css/style.css") as response:
            self.assertNotEqual(response.headers.get("Cache-Control"), "no-store")
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    def test_chart_library_is_pinned_with_an_integrity_hash(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertRegex(html, r'chart\.umd\.min\.js"\s+integrity="sha384-[A-Za-z0-9+/=]+"\s+crossorigin="anonymous"')

    def test_login_page_has_no_inline_script_to_exploit(self):
        html = self.client.get("/login").get_data(as_text=True)
        self.assertNotIn("<script", html)


class SheetLogIntegrationTests(unittest.TestCase):
    def setUp(self):
        import json
        import sheets_sync
        import urllib.error
        self.json, self.urllib_error = json, urllib.error
        self.app = _state["app"]
        self.client = self.app.test_client()
        self.client.post("/login", data={"username": USERNAME, "password": LOGIN_PASSWORD})
        stale = [row_id for row_id, _, _ in db.fetch_outbox_batch(100000)]
        db.delete_outbox_rows(stale)
        db.upsert_lead({f: f"{f}-1" for f in db.LEAD_FIELDS} | {"id": "l:5001", "full_name": "Log Subject"},
                       "2026-12-01T10:00:00+00:00", "seed.zip::a.csv")
        db.update_lead("l:5001", status="New", remarks="", sales_person="")
        self.sent, self.reply = [], {"ok": True}

        def transport(url, body, timeout):
            self.sent.append(json.loads(body))
            if isinstance(self.reply, Exception):
                raise self.reply
            return 200, json.dumps(self.reply)

        settings = sheets_sync.SheetsSettings("https://script.google.com/macros/s/X/exec", "x" * 24)
        syncer = sheets_sync.SheetsSyncer(lambda: settings, transport)
        patcher = mock.patch.object(__import__("app"), "SHEETS_SYNCER", syncer)
        patcher.start()
        self.addCleanup(patcher.stop)

    def queued(self):
        return [(tab, cells) for _, tab, cells in db.fetch_outbox_batch(100000)]

    def test_an_edit_is_logged_with_user_ip_old_and_new_value(self):
        response = self.client.patch("/api/leads/l:5001", json={"status": "Warm", "remarks": "called twice"})
        self.assertEqual(response.status_code, 200)
        rows = {cells[8]: cells for tab, cells in self.queued()}
        self.assertEqual(set(rows), {"status", "remarks"})
        self.assertEqual((rows["status"][3], rows["status"][5], rows["status"][9], rows["status"][10]),
                         (USERNAME, "lead_edit", "New", "Warm"))
        self.assertEqual(rows["status"][6:8], ["l:5001", "Log Subject"])
        self.assertTrue(rows["status"][4])

    def test_closing_the_response_delivers_the_rows_to_the_sheet(self):
        response = self.client.patch("/api/leads/l:5001", json={"status": "Cold"})
        response.close()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["tabs"][0]["rows"][0][8:11], ["status", "New", "Cold"])
        self.assertEqual(self.queued(), [])

    def test_google_being_down_never_breaks_the_edit(self):
        self.reply = self.urllib_error.URLError("unreachable")
        response = self.client.patch("/api/leads/l:5001", json={"status": "Bulk Order"})
        self.assertEqual(response.status_code, 200)
        response.close()
        self.assertEqual(db.update_lead("l:5001")["status"], "Bulk Order")
        self.assertEqual(len(self.queued()), 1)

    def test_rejected_edits_log_nothing(self):
        self.assertEqual(self.client.patch("/api/leads/l:5001", json={"status": "Nonsense"}).status_code, 400)
        self.assertEqual(self.client.patch("/api/leads/l:missing", json={"status": "Cold"}).status_code, 404)
        self.assertEqual(self.queued(), [])

    def test_attempt_buttons_are_logged(self):
        self.client.patch("/api/leads/l:5001", json={"increment_attempts": True})
        (_, cells), = self.queued()
        self.assertEqual((cells[8], cells[9], cells[10]), ("attempts", "0", "1"))

    def test_upload_logs_a_summary_and_every_new_lead_once(self):
        def upload(ids):
            data = {"files": (io.BytesIO(sample_export_zip(ids)), "daily.zip"), "code": UPLOAD_PASSWORD}
            return self.client.post("/api/upload", data=data, content_type="multipart/form-data")

        self.assertEqual(upload(("l:6001", "l:6002")).status_code, 200)
        by_tab = {}
        for tab, cells in self.queued():
            by_tab.setdefault(tab, []).append(cells)
        self.assertEqual(len(by_tab["Change Log"]), 1)
        self.assertIn("daily.zip: 2 new, 0 refreshed", by_tab["Change Log"][0][11])
        self.assertEqual(len(by_tab["Leads Backup"]), 2)
        db.delete_outbox_rows([row_id for row_id, _, _ in db.fetch_outbox_batch(1000)])
        upload(("l:6001", "l:6002"))
        again = [tab for tab, _ in self.queued()]
        self.assertEqual(again, ["Change Log"])

    def test_a_wrong_upload_password_logs_nothing(self):
        data = {"files": (io.BytesIO(sample_export_zip(("l:6100",))), "x.zip"), "code": "wrong"}
        self.client.post("/api/upload", data=data, content_type="multipart/form-data")
        self.assertEqual(self.queued(), [])

    def test_campaign_mapping_changes_are_logged(self):
        self.client.post("/api/campaign-map", json={"campaign": "Winter", "area": "Kolkata"})
        self.client.post("/api/campaign-map", json={"campaign": "Winter", "area": "Kolkata"})
        self.client.post("/api/campaign-map", json={"campaign": "Winter", "area": "North East"})
        rows = [cells for tab, cells in self.queued()]
        self.assertEqual([(r[5], r[8], r[9], r[10]) for r in rows],
                         [("campaign_area", "Winter", "", "Kolkata"), ("campaign_area", "Winter", "Kolkata", "North East")])


class UploadPasswordTests(unittest.TestCase):
    def setUp(self):
        self.app = _state["app"]
        self.client = self.app.test_client()
        login = self.client.post("/login", data={"username": USERNAME, "password": LOGIN_PASSWORD})
        self.assertEqual(login.status_code, 302)
        self._saved_files = set(os.listdir(_state["uploads_dir"])) if os.path.isdir(_state["uploads_dir"]) else set()
        self._lead_count = len(db.get_all_leads())

    def upload(self, code=None, lead_ids=("l:1001", "l:1002"), filename="export.zip"):
        data = {"files": (io.BytesIO(sample_export_zip(lead_ids)), filename)}
        if code is not None:
            data["code"] = code
        return self.client.post("/api/upload", data=data, content_type="multipart/form-data")

    def assert_nothing_changed(self):
        saved = set(os.listdir(_state["uploads_dir"])) if os.path.isdir(_state["uploads_dir"]) else set()
        self.assertEqual(saved, self._saved_files)
        self.assertEqual(len(db.get_all_leads()), self._lead_count)

    def test_missing_password_is_refused_and_nothing_is_imported(self):
        response = self.upload(code=None)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"], "Incorrect upload password.")
        self.assert_nothing_changed()

    def test_wrong_password_is_refused_and_nothing_is_imported(self):
        response = self.upload(code="Wrong-Upload-Pass-0")
        self.assertEqual(response.status_code, 403)
        self.assert_nothing_changed()

    def test_download_code_cannot_be_used_to_upload(self):
        self.assertEqual(self.upload(code=DOWNLOAD_CODE).status_code, 403)
        self.assert_nothing_changed()

    def test_login_password_cannot_be_used_to_upload(self):
        self.assertEqual(self.upload(code=LOGIN_PASSWORD).status_code, 403)
        self.assert_nothing_changed()

    def test_correct_password_imports_the_leads(self):
        response = self.upload(code=UPLOAD_PASSWORD, lead_ids=("l:2001", "l:2002", "l:2003"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["inserted"], 3)
        self.assertEqual(len(db.get_all_leads()), self._lead_count + 3)
        self.assertEqual(len(os.listdir(_state["uploads_dir"])), len(self._saved_files) + 1)

    def test_password_with_stray_spaces_still_works(self):
        response = self.upload(code=f"  {UPLOAD_PASSWORD} ", lead_ids=("l:3001",))
        self.assertEqual(response.status_code, 200)

    def test_unconfigured_upload_password_blocks_every_upload(self):
        path = _state["settings"].upload_code_path
        os.replace(path, path + ".off")
        self.addCleanup(os.replace, path + ".off", path)
        response = self.upload(code=UPLOAD_PASSWORD)
        self.assertEqual(response.status_code, 503)
        self.assertIn("not configured", response.get_json()["error"])
        self.assert_nothing_changed()

    def test_logged_out_visitor_with_the_right_password_is_still_refused(self):
        anonymous = self.app.test_client()
        data = {"files": (io.BytesIO(sample_export_zip(("l:4001",))), "export.zip"), "code": UPLOAD_PASSWORD}
        response = anonymous.post("/api/upload", data=data, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 401)
        self.assert_nothing_changed()


if __name__ == "__main__":
    unittest.main()
