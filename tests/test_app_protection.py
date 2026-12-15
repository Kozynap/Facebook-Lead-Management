import contextlib
import io
import os
import re
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from unittest import mock

from openpyxl import load_workbook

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
        rows = {cells[8]: cells for tab, cells in self.queued() if tab == "Change Log"}
        self.assertEqual(set(rows), {"status", "remarks"})
        self.assertEqual((rows["status"][3], rows["status"][5], rows["status"][9], rows["status"][10]),
                         (USERNAME, "lead_edit", "New", "Warm"))
        self.assertEqual(rows["status"][6:8], ["l:5001", "Log Subject"])
        self.assertTrue(rows["status"][4])

    def test_closing_the_response_delivers_the_rows_to_the_sheet(self):
        response = self.client.patch("/api/leads/l:5001", json={"status": "Cold"})
        response.close()
        self.assertEqual(len(self.sent), 1)
        tabs = {tab["name"]: tab["rows"] for tab in self.sent[0]["tabs"]}
        self.assertEqual(tabs["Change Log"][0][8:11], ["status", "New", "Cold"])
        self.assertEqual(tabs["Leads"][0][:4], ["l:5001", "Log Subject", "phone-1", "Cold"])
        self.assertEqual(self.queued(), [])

    def test_google_being_down_never_breaks_the_edit(self):
        self.reply = self.urllib_error.URLError("unreachable")
        response = self.client.patch("/api/leads/l:5001", json={"status": "Bulk Order"})
        self.assertEqual(response.status_code, 200)
        response.close()
        self.assertEqual(db.update_lead("l:5001")["status"], "Bulk Order")
        self.assertEqual([tab for tab, _ in self.queued()], ["Change Log", "Leads"])

    def test_rejected_edits_log_nothing(self):
        self.assertEqual(self.client.patch("/api/leads/l:5001", json={"status": "Nonsense"}).status_code, 400)
        self.assertEqual(self.client.patch("/api/leads/l:missing", json={"status": "Cold"}).status_code, 404)
        self.assertEqual(self.queued(), [])

    def test_nightly_backup_refuses_everyone_without_the_key(self):
        anonymous = self.app.test_client()
        attempts = {
            "no key": anonymous.get("/api/backup/snapshot"),
            "wrong key": anonymous.get("/api/backup/snapshot", headers={"X-Backup-Key": "y" * 24}),
            "key in the address": anonymous.get("/api/backup/snapshot?key=" + "x" * 24),
            "logged in but no key": self.client.get("/api/backup/snapshot"),
        }
        for label, response in attempts.items():
            with self.subTest(label):
                self.assertEqual(response.status_code, 401)
                self.assertNotIn("Log Subject", response.get_data(as_text=True))
        self.assertEqual(self.queued(), [])

    def test_nightly_backup_returns_every_lead_with_status_and_records_the_read(self):
        db.update_lead("l:5001", status="Warm", remarks="call Friday", sales_person="")
        response = self.app.test_client().get("/api/backup/snapshot", headers={"X-Backup-Key": "x" * 24})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        leads = {row[0]: dict(zip(body["headers"], row)) for row in body["rows"]}
        self.assertEqual(len(leads), len(db.get_all_leads()))
        self.assertEqual((leads["l:5001"]["Full name"], leads["l:5001"]["Status"], leads["l:5001"]["Remarks"]),
                         ("Log Subject", "Warm", "call Friday"))
        self.assertEqual(leads["l:5001"]["Sales value"], "")
        (_, cells), = self.queued()
        self.assertEqual((cells[3], cells[5]), ("nightly backup", "backup_read"))

    def test_nightly_backup_stays_closed_until_the_sheet_is_configured(self):
        import sheets_sync
        with mock.patch.object(__import__("app"), "SHEETS_SYNCER", sheets_sync.SheetsSyncer(lambda: None)):
            response = self.app.test_client().get("/api/backup/snapshot", headers={"X-Backup-Key": ""})
        self.assertEqual(response.status_code, 401)

    def fetch_excel(self, key="x" * 24):
        headers = {"X-Backup-Key": key} if key else {}
        response = self.app.test_client().get("/api/backup/excel", headers=headers)
        if response.status_code != 200:
            return response, {}
        sheet = load_workbook(io.BytesIO(response.get_data())).active
        titles = [cell.value for cell in sheet[1]]
        rows = {row[titles.index("Customer ID")].value: dict(zip(titles, row)) for row in sheet.iter_rows(min_row=2)}
        return response, rows

    def test_email_attachment_is_closed_without_the_key(self):
        for label, response in (
            ("no key", self.fetch_excel(key=None)[0]),
            ("wrong key", self.fetch_excel(key="y" * 24)[0]),
            ("logged in but no key", self.client.get("/api/backup/excel")),
        ):
            with self.subTest(label):
                self.assertEqual(response.status_code, 401)
        self.assertEqual(self.queued(), [])

    def test_email_attachment_holds_every_lead_with_its_current_status(self):
        db.update_lead("l:5001", status="Home Visit Done", sales_person="")
        response, rows = self.fetch_excel()
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response.headers["Content-Type"])
        self.assertEqual(response.headers["X-Lead-Count"], str(len(db.get_all_leads())))
        self.assertEqual(len(rows), len(db.get_all_leads()))
        self.assertEqual(rows["l:5001"]["Status"].value, "Home Visit Done")
        (_, cells), = self.queued()
        self.assertEqual((cells[5], cells[11].endswith("nightly email")), ("backup_read", True))

    def test_only_status_changes_from_the_last_day_are_counted(self):
        def changed():
            return int(self.fetch_excel()[0].headers["X-Status-Changes-24h"])

        def set_changed_at(moment):
            with contextlib.closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
                conn.execute("UPDATE leads SET status_updated_at = ? WHERE id = 'l:5001'", (moment,))

        set_changed_at(None)
        before = changed()
        db.update_lead("l:5001", remarks="a note is not a status change", sales_person="")
        self.assertEqual(changed(), before)
        db.update_lead("l:5001", status="Cold", sales_person="")
        self.assertEqual(changed(), before + 1)
        set_changed_at((datetime.now(timezone(timedelta(hours=5, minutes=30))) - timedelta(hours=23)).isoformat())
        self.assertEqual(changed(), before + 1)
        set_changed_at((datetime.now(timezone(timedelta(hours=5, minutes=30))) - timedelta(hours=25)).isoformat())
        self.assertEqual(changed(), before)

    def test_lead_text_cannot_become_a_formula_in_excel(self):
        trap = '=HYPERLINK("http://evil.example","open")'
        record = {field: "x" for field in db.LEAD_FIELDS} | {"id": "l:5002", "full_name": trap, "email": "a\x07b"}
        db.upsert_lead(record, "2026-12-01T10:00:00+00:00", "seed.zip::a.csv")
        _, rows = self.fetch_excel()
        self.assertEqual((rows["l:5002"]["Full Name"].value, rows["l:5002"]["Full Name"].data_type), (trap, "s"))
        self.assertEqual(rows["l:5002"]["Email"].value, "ab")
        download = self.client.post("/api/export/leads", json={"ids": ["l:5002"], "code": DOWNLOAD_CODE})
        cell = load_workbook(io.BytesIO(download.get_data())).active["C2"]
        self.assertEqual((cell.value, cell.data_type), (trap, "s"))

    def test_attempt_buttons_are_logged(self):
        self.client.patch("/api/leads/l:5001", json={"increment_attempts": True})
        (cells,) = [cells for tab, cells in self.queued() if tab == "Change Log"]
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
        self.assertEqual([cells[0] for cells in by_tab["Leads"]], ["l:6001", "l:6002"])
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


class HostileInputTests(unittest.TestCase):
    def setUp(self):
        self.client = _state["app"].test_client()
        self.client.post("/login", data={"username": USERNAME, "password": LOGIN_PASSWORD})
        db.upsert_lead({f: "x" for f in db.LEAD_FIELDS} | {"id": "l:7001"}, "2026-12-01T10:00:00+00:00", "s.zip::a.csv")
        db.update_lead("l:7001", status="New", remarks="", sales_person="")

    def patch(self, body):
        return self.client.patch("/api/leads/l:7001", json=body)

    def upload_bytes(self, payload, name="bomb.zip"):
        data = {"files": (io.BytesIO(payload), name), "code": UPLOAD_PASSWORD}
        return self.client.post("/api/upload", data=data, content_type="multipart/form-data")

    def test_wrong_types_and_oversized_text_are_refused(self):
        for body in ({"status": ["Cold"]}, {"remarks": {"a": 1}}, {"home_visit_date": 20261201},
                     {"model_name": 5}, {"remarks": "x" * 5001}, {"sales_value": "nan"}, {"sales_value": "inf"}):
            with self.subTest(body=body):
                self.assertEqual(self.patch(body).status_code, 400)
        self.assertEqual(db.update_lead("l:7001")["remarks"], "")

    def test_attempt_buttons_need_a_real_true(self):
        self.patch({"increment_attempts": "false"})
        self.assertEqual(db.update_lead("l:7001")["attempts"], 0)
        self.patch({"increment_attempts": True})
        self.assertEqual(db.update_lead("l:7001")["attempts"], 1)

    def test_edits_sent_as_a_plain_form_are_ignored(self):
        response = self.client.patch("/api/leads/l:7001", data='{"status": "Cold"}', content_type="text/plain")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(db.update_lead("l:7001")["status"], "New")

    def test_bad_campaign_and_id_lists_are_refused(self):
        self.assertEqual(self.client.post("/api/campaign-map", json={"campaign": {"x": 1}, "area": "Kolkata"}).status_code, 400)
        self.assertEqual(self.client.post("/api/campaign-map", json={"campaign": "c" * 501}).status_code, 400)
        body = {"ids": [["nested"]], "code": DOWNLOAD_CODE}
        self.assertEqual(self.client.post("/api/export/leads", json=body).status_code, 400)

    def test_a_zip_bomb_is_rejected_before_unpacking(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for index in range(6):
                archive.writestr(f"ad{index}/leads.csv", b"0" * (50 * 1024 * 1024))
        before = len(db.get_all_leads())
        response = self.upload_bytes(buffer.getvalue())
        self.assertEqual(response.status_code, 200)
        self.assertIn("rejected", " ".join(response.get_json()["errors"]))
        self.assertEqual(len(db.get_all_leads()), before)

    def test_upload_names_cannot_escape_the_upload_folder(self):
        before = set(os.listdir(_state["uploads_dir"]))
        self.upload_bytes(sample_export_zip(("l:7100",)), name="../../evil.zip")
        added = set(os.listdir(_state["uploads_dir"])) - before
        self.assertEqual(len(added), 1)
        self.assertTrue(next(iter(added)).endswith("__evil.zip"))


if __name__ == "__main__":
    unittest.main()
