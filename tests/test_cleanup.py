import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import cleanup_injected_leads as cleanup
import db

AFTER = "2026-12-01T19:00:00+00:00"
BEFORE = "2026-12-01T21:00:00+00:00"
REAL_IMPORT = "2026-11-20T05:00:00+00:00"
OLD_IMPORT = "2026-11-10T05:00:00+00:00"
ATTACK_IMPORT = "2026-12-01T19:56:50.961557+00:00"
EARLY_ATTACK_IMPORT = "2026-12-01T19:22:26.526668+00:00"


def record_for(lead_id: str) -> dict:
    record = {field: f"{field}-{lead_id}" for field in db.LEAD_FIELDS}
    record["id"] = lead_id
    return record


class CleanupTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db_path = os.path.join(self._dir.name, "leads.db")
        patcher = mock.patch.object(db, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        self.seed()

    def seed(self):
        for number in range(4):
            db.upsert_lead(record_for(f"real-{number}"), REAL_IMPORT, "Multi_ad_objects_Leads.zip::leads.csv")
        for number in range(5):
            db.upsert_lead(record_for(f"fake-big-{number}"), ATTACK_IMPORT, "random_leads_30k.zip::leads.csv")
        for number in range(2):
            db.upsert_lead(record_for(f"fake-test-{number}"), EARLY_ATTACK_IMPORT, "test.zip::a.csv")
        db.upsert_lead(record_for("overwritten-real"), OLD_IMPORT, "Multi_ad_objects_Leads.zip::leads.csv")
        db.upsert_lead(record_for("overwritten-real"), ATTACK_IMPORT, "random_leads_30k.zip::leads.csv")
        db.upsert_lead(record_for("lookalike-1"), REAL_IMPORT, "xtest.zip::f.csv")
        db.upsert_lead(record_for("lookalike-2"), REAL_IMPORT, "randomXleadsY30k.zip::f.csv")

    def lead_ids(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return {row[0] for row in conn.execute("SELECT id FROM leads")}
        finally:
            conn.close()

    def run_cli(self, *extra, zips=("random_leads_30k.zip", "test.zip")):
        argv = ["--db", self.db_path, "--imported-after", AFTER, "--imported-before", BEFORE, *extra]
        for name in zips:
            argv += ["--zip-name", name]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cleanup.main(argv)
        return code, out.getvalue(), err.getvalue()


class MatchingTests(CleanupTestCase):
    def test_only_exact_zip_names_match(self):
        conn = sqlite3.connect(self.db_path)
        rows = cleanup.find_rows_from_zips(conn, ["random_leads_30k.zip", "test.zip"])
        conn.close()
        matched = {row.lead_id for row in rows}
        self.assertEqual(matched, {f"fake-big-{n}" for n in range(5)} | {"fake-test-0", "fake-test-1", "overwritten-real"})

    def test_window_keeps_leads_that_existed_before_the_attack(self):
        conn = sqlite3.connect(self.db_path)
        rows = cleanup.find_rows_from_zips(conn, ["random_leads_30k.zip"])
        conn.close()
        inside, outside = cleanup.split_by_window(
            rows, datetime.fromisoformat(AFTER), datetime.fromisoformat(BEFORE))
        self.assertEqual({row.lead_id for row in outside}, {"overwritten-real"})
        self.assertEqual(len(inside), 5)

    def test_window_end_is_exclusive(self):
        row = cleanup.SourceRow("a", "z.zip", datetime(2026, 12, 1, 21, 0, tzinfo=timezone.utc))
        inside, outside = cleanup.split_by_window(
            [row], datetime.fromisoformat(AFTER), datetime.fromisoformat(BEFORE))
        self.assertEqual((len(inside), len(outside)), (0, 1))

    def test_undated_rows_are_never_deleted(self):
        self.assertIsNone(cleanup.parse_timestamp("not a date"))
        self.assertIsNone(cleanup.parse_timestamp(None))
        row = cleanup.SourceRow("a", "z.zip", None)
        inside, _ = cleanup.split_by_window(
            [row], datetime.fromisoformat(AFTER), datetime.fromisoformat(BEFORE))
        self.assertEqual(inside, [])

    def test_like_wildcards_are_escaped(self):
        self.assertEqual(cleanup.escape_like("a_b%c\\d"), "a\\_b\\%c\\\\d")


class DryRunTests(CleanupTestCase):
    def test_dry_run_changes_nothing_and_reports(self):
        before = self.lead_ids()
        code, out, _ = self.run_cli()
        self.assertEqual(code, cleanup.EXIT_OK)
        self.assertEqual(self.lead_ids(), before)
        self.assertIn("DRY RUN", out)
        self.assertIn("random_leads_30k.zip: 6", out)
        self.assertIn("would be deleted): 7", out)
        self.assertFalse(os.path.exists(os.path.join(self._dir.name, "backups")))


class ApplyTests(CleanupTestCase):
    def test_apply_deletes_only_injected_leads_and_backs_up_first(self):
        total_before = len(self.lead_ids())
        code, out, _ = self.run_cli("--apply")
        self.assertEqual(code, cleanup.EXIT_OK)
        remaining = self.lead_ids()
        self.assertEqual(
            remaining,
            {f"real-{n}" for n in range(4)} | {"overwritten-real", "lookalike-1", "lookalike-2"})
        backups = os.listdir(os.path.join(self._dir.name, "backups"))
        self.assertEqual(len(backups), 1)
        backup_conn = sqlite3.connect(os.path.join(self._dir.name, "backups", backups[0]))
        self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0], total_before)
        backup_conn.close()
        self.assertIn("Deleted 7 leads", out)

    def test_apply_logs_one_summary_row_for_the_sheet_and_dry_run_logs_none(self):
        self.run_cli()
        self.assertEqual(db.fetch_outbox_batch(10), [])
        self.run_cli("--apply")
        (_, tab, cells), = db.fetch_outbox_batch(10)
        self.assertEqual((tab, cells[3], cells[5]), ("Change Log", "maintenance tool", "bulk_delete"))
        self.assertIn("Deleted 7 leads", cells[11])
        self.assertIn("random_leads_30k.zip", cells[11])

    def test_second_run_finds_nothing_to_delete(self):
        self.run_cli("--apply")
        code, out, _ = self.run_cli("--apply")
        self.assertEqual(code, cleanup.EXIT_OK)
        self.assertIn("Nothing to delete", out)

    def test_safety_cap_blocks_deletion(self):
        before = self.lead_ids()
        code, _, err = self.run_cli("--apply", "--max-delete", "3")
        self.assertEqual(code, cleanup.EXIT_SAFETY)
        self.assertIn("exceeds --max-delete", err)
        self.assertEqual(self.lead_ids(), before)


class InputValidationTests(CleanupTestCase):
    def test_missing_database_is_reported_not_created(self):
        missing = os.path.join(self._dir.name, "nope.db")
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cleanup.main(["--db", missing, "--zip-name", "x.zip",
                                 "--imported-after", AFTER, "--imported-before", BEFORE])
        self.assertEqual(code, cleanup.EXIT_USAGE)
        self.assertFalse(os.path.exists(missing))

    def test_window_must_run_forwards(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cleanup.main(["--db", self.db_path, "--zip-name", "x.zip",
                                 "--imported-after", BEFORE, "--imported-before", AFTER])
        self.assertEqual(code, cleanup.EXIT_USAGE)

    def test_timestamp_without_timezone_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cleanup.parse_args(["--zip-name", "x.zip", "--imported-after", "2026-12-01T19:00:00",
                                "--imported-before", BEFORE])

    def test_zip_name_is_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cleanup.parse_args(["--imported-after", AFTER, "--imported-before", BEFORE])


if __name__ == "__main__":
    unittest.main()
