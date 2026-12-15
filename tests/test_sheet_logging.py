import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

import audit
import db
import sheets_sync

ACTOR = audit.Actor(user="test-user", ip="203.0.113.7")
GOOD_URL = "https://script.google.com/macros/s/AKfycbxTEST/exec"
GOOD_SECRET = "x" * 24


def lead_record(lead_id: str, name: str = "Test Person") -> dict:
    record = {field: f"{field}-{lead_id}" for field in db.LEAD_FIELDS}
    record.update(id=lead_id, full_name=name, created_month="2026-12")
    return record


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        patcher = mock.patch.object(db, "DB_PATH", os.path.join(self._dir.name, "leads.db"))
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        db.upsert_lead(lead_record("l:1", "Asha Rao"), "2026-12-01T10:00:00+00:00", "x.zip::a.csv")

    def outbox(self):
        return db.fetch_outbox_batch(1000)


class LeadChangeCaptureTests(DatabaseTestCase):
    def changes(self, **kwargs):
        update = db.apply_lead_update("l:1", **kwargs)
        return {c.field: (c.old, c.new) for c in update.changes}

    def test_status_change_records_old_and_new(self):
        self.assertEqual(self.changes(status="Warm"), {"status": ("New", "Warm")})

    def test_saving_the_same_value_records_nothing(self):
        self.assertEqual(self.changes(status="New", remarks="", sales_person=""), {})

    def test_several_fields_in_one_edit_are_each_reported(self):
        got = self.changes(remarks="called", sales_person="Abhishek", home_visit_date="2026-12-20")
        self.assertEqual(got, {"remarks": ("", "called"), "sales_person": ("", "Abhishek"),
                               "home_visit_date": ("", "2026-12-20")})

    def test_attempt_counter_changes_and_floor(self):
        self.assertEqual(self.changes(increment_attempts=True), {"attempts": (0, 1)})
        self.assertEqual(self.changes(decrement_attempts=True), {"attempts": (1, 0)})
        self.assertEqual(self.changes(decrement_attempts=True), {})

    def test_sales_value_can_be_set_and_cleared(self):
        self.assertEqual(self.changes(sales_value=5000.0), {"sales_value": (None, 5000.0)})
        self.assertEqual(self.changes(sales_value=None), {"sales_value": (5000.0, None)})

    def test_unknown_lead_returns_none(self):
        self.assertIsNone(db.apply_lead_update("l:missing", status="Cold"))
        self.assertIsNone(db.update_lead("l:missing", status="Cold"))

    def test_old_update_lead_api_still_returns_the_lead(self):
        lead = db.update_lead("l:1", status="Cold")
        self.assertEqual(lead["status"], "Cold")

    def test_lead_name_is_reported_for_the_log(self):
        self.assertEqual(db.apply_lead_update("l:1", status="Cold").lead_name, "Asha Rao")

    def test_campaign_area_returns_the_previous_area(self):
        self.assertIsNone(db.set_campaign_area("Camp", "North Bengal"))
        self.assertEqual(db.set_campaign_area("Camp", "Kolkata"), "North Bengal")
        self.assertEqual(db.set_campaign_area("Camp", None), "Kolkata")


class AuditRowTests(DatabaseTestCase):
    def test_lead_edit_row_contains_who_what_old_new(self):
        audit.record_lead_changes(ACTOR, db.apply_lead_update("l:1", status="Warm", remarks="hi"))
        everything = self.outbox()
        rows = [entry for entry in everything if entry[1] == audit.CHANGE_LOG_TAB]
        self.assertEqual((len(everything), len(rows)), (3, 2))
        for _, tab, cells in rows:
            self.assertEqual(tab, audit.CHANGE_LOG_TAB)
            self.assertEqual(len(cells), len(audit.CHANGE_LOG_HEADERS))
        by_field = {cells[8]: cells for _, _, cells in rows}
        status = by_field["status"]
        self.assertEqual((status[3], status[4], status[5]), ("test-user", "203.0.113.7", "lead_edit"))
        self.assertEqual((status[6], status[7], status[9], status[10]), ("l:1", "Asha Rao", "New", "Warm"))
        self.assertEqual(len({cells[0] for _, _, cells in rows}), 2)

    def test_an_edit_that_changes_nothing_logs_nothing(self):
        audit.record_lead_changes(ACTOR, db.apply_lead_update("l:1", status="New"))
        self.assertEqual(self.outbox(), [])

    def test_times_are_shown_in_utc_and_india_time(self):
        row = audit.change_log_row(ACTOR, "x", now=__import__("datetime").datetime(2026, 12, 1, 19, 30, tzinfo=__import__("datetime").timezone.utc))
        self.assertEqual((row[1], row[2]), ("2026-12-01 19:30:00", "2026-12-02 01:00:00"))

    def test_an_edit_sends_the_clients_latest_row_to_the_leads_tab(self):
        audit.record_lead_changes(ACTOR, db.apply_lead_update("l:1", status="Home Visit Booked"))
        (row,) = [cells for _, tab, cells in self.outbox() if tab == audit.LEADS_TAB]
        latest = dict(zip(audit.TAB_HEADERS[audit.LEADS_TAB], row))
        self.assertEqual(len(row), len(audit.LEADS_TAB_COLUMNS))
        self.assertEqual((latest["Lead ID"], latest["Full name"], latest["Status"], latest["Phone"]),
                         ("l:1", "Asha Rao", "Home Visit Booked", "phone-l:1"))

    def test_upload_logs_a_summary_and_a_leads_row_per_new_lead(self):
        summary = audit.UploadSummary("export.zip", inserted=2, updated=5, skipped_rows=1)
        audit.record_upload(ACTOR, [summary], [(lead_record("l:9"), "export.zip::a.csv"), (lead_record("l:10"), "export.zip::a.csv")])
        by_tab = {}
        for _, tab, cells in self.outbox():
            by_tab.setdefault(tab, []).append(cells)
        self.assertEqual(len(by_tab[audit.CHANGE_LOG_TAB]), 1)
        self.assertIn("export.zip: 2 new, 5 refreshed, 1 skipped", by_tab[audit.CHANGE_LOG_TAB][0][11])
        added = [dict(zip(audit.TAB_HEADERS[audit.LEADS_TAB], cells)) for cells in by_tab[audit.LEADS_TAB]]
        self.assertEqual([(row["Lead ID"], row["Status"], row["Attempts"]) for row in added],
                         [("l:9", "New", "0"), ("l:10", "New", "0")])

    def test_campaign_area_change_is_logged_only_when_it_changes(self):
        audit.record_campaign_area_change(ACTOR, "Camp", None, "Kolkata")
        audit.record_campaign_area_change(ACTOR, "Camp", "Kolkata", "Kolkata")
        rows = self.outbox()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2][5], "campaign_area")
        self.assertEqual((rows[0][2][9], rows[0][2][10]), ("", "Kolkata"))

    def test_logging_trouble_never_breaks_the_edit(self):
        update = db.apply_lead_update("l:1", status="Cold")
        with mock.patch.object(db, "enqueue_sheet_rows", side_effect=RuntimeError("disk full")):
            with self.assertLogs(audit.logger, level="ERROR"):
                audit.record_lead_changes(ACTOR, update)
        self.assertEqual(db.update_lead("l:1")["status"], "Cold")

    def test_very_long_text_is_trimmed_to_fit_a_sheet_cell(self):
        self.assertEqual(len(audit.cell("x" * 100000)), audit.MAX_CELL_CHARS)

    def test_enqueue_works_on_a_database_created_before_this_feature(self):
        with db._connect() as conn:
            conn.execute("DROP TABLE sheet_outbox")
        db.enqueue_sheet_rows([("Change Log", ["e1"])])
        self.assertEqual(len(self.outbox()), 1)


class PostJsonOverRealHttpTests(unittest.TestCase):
    """Mimics Apps Script: POST answers 302, the result is fetched from the new address."""

    @classmethod
    def setUpClass(cls):
        import http.server
        import threading
        cls.received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                cls.received.append((self.path, self.headers["Content-Type"], body))
                if self.path == "/slow":
                    threading.Event().wait(2)
                self.send_response(302)
                self.send_header("Location", "/echo")
                self.end_headers()

            def do_GET(self):
                payload = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)

    def test_post_with_redirect_delivers_the_body_and_returns_the_final_json(self):
        status, text = sheets_sync.post_json(self.base + "/exec", b'{"hello": "world"}', 5)
        self.assertEqual((status, json.loads(text)), (200, {"ok": True}))
        path, content_type, body = self.received[-1]
        self.assertEqual((path, content_type, body), ("/exec", "application/json", b'{"hello": "world"}'))

    def test_a_slow_server_times_out_instead_of_hanging_the_dashboard(self):
        with self.assertRaises(OSError):
            sheets_sync.post_json(self.base + "/slow", b"{}", 1)


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, "sheets_log.json")
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (sheets_sync.URL_ENV, sheets_sync.SECRET_ENV):
            os.environ.pop(name, None)

    def write(self, data):
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write(data if isinstance(data, str) else json.dumps(data))

    def test_missing_file_means_not_configured(self):
        self.assertIsNone(sheets_sync.load_settings(self.path))

    def test_valid_file_is_loaded(self):
        self.write({"url": GOOD_URL, "secret": GOOD_SECRET})
        self.assertEqual(sheets_sync.load_settings(self.path), sheets_sync.SheetsSettings(GOOD_URL, GOOD_SECRET))

    def test_only_google_script_https_urls_are_accepted(self):
        for url in ("http://script.google.com/macros/s/x/exec", "https://evil.example/macros/s/x/exec",
                    "https://script.google.com.evil.example/x", "ftp://script.google.com/x", ""):
            with self.subTest(url=url):
                self.write({"url": url, "secret": GOOD_SECRET})
                with self.assertLogs(sheets_sync.logger, level="ERROR"):
                    self.assertIsNone(sheets_sync.load_settings(self.path))

    def test_short_secret_is_rejected(self):
        self.write({"url": GOOD_URL, "secret": "short"})
        with self.assertLogs(sheets_sync.logger, level="ERROR"):
            self.assertIsNone(sheets_sync.load_settings(self.path))

    def test_corrupt_file_is_reported_not_ignored(self):
        self.write("{nope")
        with self.assertLogs(sheets_sync.logger, level="ERROR"):
            self.assertIsNone(sheets_sync.load_settings(self.path))

    def test_environment_variables_take_priority(self):
        self.write({"url": "https://script.google.com/other", "secret": "x" * 20})
        os.environ[sheets_sync.URL_ENV] = GOOD_URL
        os.environ[sheets_sync.SECRET_ENV] = GOOD_SECRET
        self.assertEqual(sheets_sync.load_settings(self.path).url, GOOD_URL)


class SyncerTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.now = [1000.0]
        self.sent = []
        self.reply = {"ok": True}
        self.settings = sheets_sync.SheetsSettings(GOOD_URL, GOOD_SECRET)
        self.syncer = sheets_sync.SheetsSyncer(lambda: self.settings, self.transport, lambda: self.now[0])
        row = audit.change_log_row(ACTOR, "lead_edit", "l:1", "Asha Rao", "status", "New", "Warm")
        db.enqueue_sheet_rows([(audit.CHANGE_LOG_TAB, row)])

    def transport(self, url, body, timeout):
        self.sent.append((url, json.loads(body), timeout))
        if isinstance(self.reply, Exception):
            raise self.reply
        return 200, json.dumps(self.reply)

    def test_successful_delivery_empties_the_outbox_and_sends_headers(self):
        result = self.syncer.flush()
        self.assertEqual((result.status, result.rows), ("sent", 1))
        self.assertEqual(db.count_outbox_rows(), 0)
        url, payload, timeout = self.sent[0]
        self.assertEqual((url, payload["secret"], timeout), (GOOD_URL, GOOD_SECRET, sheets_sync.REQUEST_TIMEOUT_SECONDS))
        tab = payload["tabs"][0]
        self.assertEqual((tab["name"], tab["headers"]), (audit.CHANGE_LOG_TAB, audit.CHANGE_LOG_HEADERS))
        self.assertEqual(tab["rows"][0][8:11], ["status", "New", "Warm"])

    def test_rejection_by_google_keeps_the_rows_and_remembers_why(self):
        self.reply = {"ok": False, "error": "Unauthorized"}
        result = self.syncer.flush()
        self.assertEqual(result.status, "failed")
        self.assertEqual(db.count_outbox_rows(), 1)
        conn = db._connect()
        self.addCleanup(conn.close)
        attempts, last_error = conn.execute("SELECT attempts, last_error FROM sheet_outbox").fetchone()
        self.assertEqual(attempts, 1)
        self.assertIn("Unauthorized", last_error)

    def test_network_errors_keep_the_rows(self):
        for error in (urllib.error.URLError("no route"), TimeoutError("slow"), ConnectionResetError("reset")):
            with self.subTest(error=type(error).__name__):
                self.now[0] += 10_000
                self.reply = error
                self.assertEqual(self.syncer.flush().status, "failed")
                self.assertEqual(db.count_outbox_rows(), 1)

    def test_garbage_reply_counts_as_failure(self):
        self.transport = lambda url, body, timeout: (200, "<html>Sign in</html>")
        syncer = sheets_sync.SheetsSyncer(lambda: self.settings, self.transport, lambda: self.now[0])
        self.assertEqual(syncer.flush().status, "failed")
        self.assertEqual(db.count_outbox_rows(), 1)

    def test_after_a_failure_it_backs_off_then_recovers(self):
        self.reply = {"ok": False, "error": "down"}
        self.syncer.flush()
        sent_before = len(self.sent)
        self.assertEqual(self.syncer.flush().status, "backoff")
        self.assertEqual(len(self.sent), sent_before)
        self.now[0] += sheets_sync.FIRST_BACKOFF_SECONDS + 1
        self.reply = {"ok": True}
        self.assertEqual(self.syncer.flush().status, "sent")
        self.assertEqual(db.count_outbox_rows(), 0)

    def test_backoff_grows_but_is_capped(self):
        self.reply = {"ok": False, "error": "down"}
        for _ in range(12):
            self.now[0] += 10_000
            self.syncer.flush()
        self.assertLessEqual(self.syncer._next_attempt - self.now[0], sheets_sync.MAX_BACKOFF_SECONDS)

    def test_nothing_is_sent_when_not_configured_and_rows_are_kept(self):
        syncer = sheets_sync.SheetsSyncer(lambda: None, self.transport, lambda: self.now[0])
        self.assertEqual(syncer.flush().status, "not_configured")
        self.assertEqual((self.sent, db.count_outbox_rows()), ([], 1))

    def test_empty_outbox_sends_nothing(self):
        self.syncer.flush()
        self.sent.clear()
        self.assertEqual(self.syncer.flush().status, "empty")
        self.assertEqual(self.sent, [])

    def test_a_second_flush_at_the_same_moment_is_skipped(self):
        self.syncer._lock.acquire()
        self.addCleanup(self.syncer._lock.release)
        self.assertEqual(self.syncer.flush().status, "busy")

    def test_flush_if_due_is_rate_limited(self):
        self.assertEqual(self.syncer.flush_if_due().status, "sent")
        self.assertIsNone(self.syncer.flush_if_due())
        self.now[0] += sheets_sync.MIN_SECONDS_BETWEEN_FLUSHES + 1
        self.assertEqual(self.syncer.flush_if_due().status, "empty")

    def test_unexpected_errors_are_logged_not_raised(self):
        with mock.patch.object(db, "fetch_outbox_batch", side_effect=RuntimeError("db locked")):
            with self.assertLogs(sheets_sync.logger, level="ERROR"):
                self.assertEqual(self.syncer.flush_if_due().status, "error")

    def test_large_backlogs_are_sent_in_batches(self):
        db.enqueue_sheet_rows([(audit.CHANGE_LOG_TAB, [f"e{i}"]) for i in range(sheets_sync.BATCH_SIZE + 10)])
        self.assertEqual(self.syncer.flush().rows, sheets_sync.BATCH_SIZE)
        self.assertEqual(db.count_outbox_rows(), 11)


if __name__ == "__main__":
    unittest.main()
