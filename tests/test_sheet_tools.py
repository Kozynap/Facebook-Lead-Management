import contextlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

import audit
import backfill_leads_to_sheet as backfill
import check_sheets_log
import db
import flush_sheet_log
import set_sheets_log
import sheets_sync

GOOD_URL = "https://script.google.com/macros/s/AKfycbxTEST/exec"
GOOD_SECRET = "x" * 24


def read_json(path):
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def run(main, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(args), **kwargs)
    return code, out.getvalue(), err.getvalue()


class SettingsFileTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.settings_path = os.path.join(self._dir.name, "sheets_log.json")
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in (sheets_sync.URL_ENV, sheets_sync.SECRET_ENV):
            os.environ.pop(name, None)

    def write_settings(self):
        with open(self.settings_path, "w", encoding="utf-8") as handle:
            json.dump({"url": GOOD_URL, "secret": GOOD_SECRET}, handle)


class SetSheetsLogTests(SettingsFileTestCase):
    def test_saves_url_and_a_fresh_secret_and_shows_the_secret_once(self):
        code, out, _ = run(set_sheets_log.main, "--url", GOOD_URL, "--output", self.settings_path)
        self.assertEqual(code, set_sheets_log.EXIT_OK)
        saved = read_json(self.settings_path)
        self.assertEqual(saved["url"], GOOD_URL)
        self.assertGreaterEqual(len(saved["secret"]), sheets_sync.MIN_SECRET_LENGTH)
        self.assertIn(saved["secret"], out)
        self.assertIn("LOG_SECRET", out)

    def test_refuses_to_overwrite_existing_settings(self):
        self.write_settings()
        code, _, err = run(set_sheets_log.main, "--url", GOOD_URL, "--output", self.settings_path)
        self.assertEqual(code, set_sheets_log.EXIT_EXISTS)
        self.assertIn("--force", err)
        self.assertEqual(read_json(self.settings_path)["secret"], GOOD_SECRET)

    def test_force_replaces_the_secret(self):
        self.write_settings()
        code, _, _ = run(set_sheets_log.main, "--url", GOOD_URL, "--output", self.settings_path, "--force")
        self.assertEqual(code, set_sheets_log.EXIT_OK)
        self.assertNotEqual(read_json(self.settings_path)["secret"], GOOD_SECRET)

    def test_rejects_urls_that_are_not_google_script_https(self):
        for url in ("http://script.google.com/macros/s/x/exec", "https://evil.example/exec", "not a url"):
            with self.subTest(url=url):
                with self.assertLogs(sheets_sync.logger, level="ERROR"):
                    code, _, _ = run(set_sheets_log.main, "--url", url, "--output", self.settings_path)
                self.assertEqual(code, set_sheets_log.EXIT_USAGE)
                self.assertFalse(os.path.exists(self.settings_path))


class CheckSheetsLogTests(SettingsFileTestCase):
    def test_not_configured_is_reported(self):
        code, _, err = run(check_sheets_log.main, "--settings", self.settings_path)
        self.assertEqual(code, check_sheets_log.EXIT_NOT_CONFIGURED)
        self.assertIn("set_sheets_log.py", err)

    def test_dry_run_sends_nothing(self):
        self.write_settings()
        transport = mock.Mock()
        code, out, _ = run(check_sheets_log.main, "--settings", self.settings_path, "--dry-run", transport=transport)
        self.assertEqual(code, check_sheets_log.EXIT_OK)
        transport.assert_not_called()
        self.assertIn("DRY RUN", out)

    def test_success_sends_one_canary_row_with_the_secret(self):
        self.write_settings()
        sent = []

        def transport(url, body, timeout):
            sent.append((url, json.loads(body)))
            return 200, json.dumps({"ok": True, "appended": {"Change Log": 1}})

        code, out, _ = run(check_sheets_log.main, "--settings", self.settings_path, transport=transport)
        self.assertEqual(code, check_sheets_log.EXIT_OK)
        (url, payload), = sent
        self.assertEqual((url, payload["secret"]), (GOOD_URL, GOOD_SECRET))
        row = payload["tabs"][0]["rows"][0]
        self.assertEqual((row[5], row[10]), ("connection_test", "=1+1"))
        self.assertIn("=1+1", out)

    def test_wrong_secret_is_explained(self):
        self.write_settings()
        transport = lambda url, body, timeout: (200, json.dumps({"ok": False, "error": "Unauthorized"}))
        code, _, err = run(check_sheets_log.main, "--settings", self.settings_path, transport=transport)
        self.assertEqual(code, check_sheets_log.EXIT_FAILED)
        self.assertIn("Unauthorized", err)

    def test_unreachable_google_is_explained(self):
        self.write_settings()

        def transport(url, body, timeout):
            raise urllib.error.URLError("no route")

        code, _, err = run(check_sheets_log.main, "--settings", self.settings_path, transport=transport)
        self.assertEqual(code, check_sheets_log.EXIT_FAILED)
        self.assertIn("could not reach", err)

    def test_html_login_page_instead_of_json_is_a_clear_failure(self):
        self.write_settings()
        transport = lambda url, body, timeout: (200, "<html>Sign in to Google</html>")
        code, _, _ = run(check_sheets_log.main, "--settings", self.settings_path, transport=transport)
        self.assertEqual(code, check_sheets_log.EXIT_FAILED)


class DatabaseToolTestCase(SettingsFileTestCase):
    def setUp(self):
        super().setUp()
        self.db_path = os.path.join(self._dir.name, "leads.db")
        patcher = mock.patch.object(db, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()


class FlushSheetLogTests(DatabaseToolTestCase):
    def test_drains_the_queue_in_batches(self):
        self.write_settings()
        total = sheets_sync.BATCH_SIZE + 50
        db.enqueue_sheet_rows([(audit.CHANGE_LOG_TAB, [f"e{i}"]) for i in range(total)])
        calls = []

        def transport(url, body, timeout):
            calls.append(len(json.loads(body)["tabs"][0]["rows"]))
            return 200, json.dumps({"ok": True})

        code, out, _ = run(flush_sheet_log.main, "--settings", self.settings_path, transport=transport)
        self.assertEqual(code, flush_sheet_log.EXIT_OK)
        self.assertEqual(calls, [sheets_sync.BATCH_SIZE, 50])
        self.assertEqual(db.count_outbox_rows(), 0)
        self.assertIn(f"{total:,} row(s) sent", out)

    def test_stops_at_the_first_failure_and_keeps_rows(self):
        self.write_settings()
        db.enqueue_sheet_rows([(audit.CHANGE_LOG_TAB, ["e1"]), (audit.CHANGE_LOG_TAB, ["e2"])])
        transport = lambda url, body, timeout: (200, json.dumps({"ok": False, "error": "quota"}))
        with self.assertLogs(sheets_sync.logger, level="WARNING"):
            code, _, err = run(flush_sheet_log.main, "--settings", self.settings_path, transport=transport)
        self.assertEqual(code, flush_sheet_log.EXIT_FAILED)
        self.assertEqual(db.count_outbox_rows(), 2)
        self.assertIn("2 row(s) remain queued", err)

    def test_not_configured(self):
        code, _, _ = run(flush_sheet_log.main, "--settings", self.settings_path)
        self.assertEqual(code, flush_sheet_log.EXIT_NOT_CONFIGURED)

    def test_empty_queue_is_fine(self):
        self.write_settings()
        code, out, _ = run(flush_sheet_log.main, "--settings", self.settings_path,
                           transport=mock.Mock(side_effect=AssertionError("must not be called")))
        self.assertEqual(code, flush_sheet_log.EXIT_OK)
        self.assertIn("nothing left", out)


class BackfillTests(DatabaseToolTestCase):
    def setUp(self):
        super().setUp()
        for number in range(3):
            record = {field: f"{field}-{number}" for field in db.LEAD_FIELDS}
            record["id"] = f"l:{number}"
            db.upsert_lead(record, "2026-11-01T10:00:00+00:00", "old.zip::a.csv")
        db.update_lead("l:1", status="Warm", remarks="called", sales_person="Abhishek")

    def run_backfill(self, *args):
        return run(backfill.main, "--db", self.db_path, *args)

    def test_dry_run_queues_nothing(self):
        code, out, _ = self.run_backfill()
        self.assertEqual(code, backfill.EXIT_OK)
        self.assertIn("Leads in database: 3", out)
        self.assertEqual(db.count_outbox_rows(), 0)

    def test_apply_queues_every_lead_with_current_work_fields(self):
        code, _, _ = self.run_backfill("--apply")
        self.assertEqual(code, backfill.EXIT_OK)
        rows = {cells[3 + db.LEAD_FIELDS.index("id")]: cells for _, tab, cells in db.fetch_outbox_batch(100)}
        self.assertEqual(set(rows), {"l:0", "l:1", "l:2"})
        warm = rows["l:1"]
        self.assertEqual(len(warm), len(audit.LEADS_BACKUP_HEADERS))
        self.assertEqual(warm[0], "backfill-l:1")
        self.assertEqual(warm[2], "old.zip::a.csv")
        work = dict(zip(audit.LEADS_BACKUP_HEADERS[3 + len(db.LEAD_FIELDS):], warm[3 + len(db.LEAD_FIELDS):]))
        self.assertEqual((work["Status"], work["Remarks"], work["Called by"]), ("Warm", "called", "Abhishek"))

    def test_running_twice_is_refused_unless_forced(self):
        self.run_backfill("--apply")
        code, _, err = self.run_backfill("--apply")
        self.assertEqual(code, backfill.EXIT_ALREADY_DONE)
        self.assertIn("--force", err)
        self.assertEqual(db.count_outbox_rows(), 3)
        self.assertEqual(self.run_backfill("--apply", "--force")[0], backfill.EXIT_OK)
        self.assertEqual(db.count_outbox_rows(), 6)

    def test_missing_database_is_reported(self):
        code, _, err = run(backfill.main, "--db", os.path.join(self._dir.name, "nope.db"))
        self.assertEqual(code, backfill.EXIT_USAGE)
        self.assertIn("not found", err)


if __name__ == "__main__":
    unittest.main()
