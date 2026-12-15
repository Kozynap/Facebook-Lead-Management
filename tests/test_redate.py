import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import db
import redate_old_leads as redate


def lead(lead_id, created_time="2026-11-05T14:30:00+05:30", month="2026-11"):
    record = {field: f"{field}-{lead_id}" for field in db.LEAD_FIELDS}
    record.update(id=lead_id, created_time=created_time, created_month=month)
    return record


class RedateTestCase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db_path = os.path.join(self._dir.name, "leads.db")
        patcher = mock.patch.object(db, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()
        db.upsert_lead(lead("l:1"), "2026-11-06T10:00:00+00:00", "old.zip::a.csv")
        db.upsert_lead(lead("l:2", "2026-10-20T09:00:00+05:30", "2026-10"), "2026-10-21T10:00:00+00:00", "old.zip::a.csv")
        db.update_lead("l:1", status="Home Visit Booked", remarks="keep me", sales_person="")

    def run_tool(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = redate.main(["--db", self.db_path, *args])
        return code, out.getvalue() + err.getvalue()

    def rows(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            found = conn.execute("SELECT id, created_time, created_month, status, remarks FROM leads").fetchall()
        return {row[0]: row[1:] for row in found}

    def test_dry_run_changes_nothing_and_takes_no_backup(self):
        before = self.rows()
        code, output = self.run_tool()
        self.assertEqual(code, redate.EXIT_OK)
        self.assertIn("Dates that would change: 2", output)
        self.assertEqual(self.rows(), before)
        self.assertFalse(os.path.exists(os.path.join(self._dir.name, "backups")))

    def test_apply_moves_dates_only_and_keeps_a_backup(self):
        code, _ = self.run_tool("--apply")
        self.assertEqual(code, redate.EXIT_OK)
        moved = "2025-01-01T00:00:00+05:30"
        self.assertEqual(self.rows()["l:1"], (moved, "2025-01", "Home Visit Booked", "keep me"))
        self.assertEqual(self.rows()["l:2"][:2], (moved, "2025-01"))
        self.assertEqual(len(os.listdir(os.path.join(self._dir.name, "backups"))), 1)
        (_, tab, cells), = db.fetch_outbox_batch(10)
        self.assertEqual((tab, cells[5]), ("Change Log", "bulk_redate"))
        self.assertIn("2 leads", cells[11])
        self.assertEqual(db.get_all_leads()[0]["created_date"], "2025-01-01")

    def test_a_second_run_is_refused_so_new_leads_are_safe(self):
        self.run_tool("--apply")
        db.upsert_lead(lead("l:new", "2026-12-15T11:00:00+05:30", "2026-12"), "2099-01-01T00:00:00+00:00", "n.zip::a.csv")
        code, output = self.run_tool("--apply")
        self.assertEqual(code, redate.EXIT_SAFETY)
        self.assertIn("already moved", output)
        self.assertEqual(self.rows()["l:new"][:2], ("2026-12-15T11:00:00+05:30", "2026-12"))

    def test_reuploading_an_old_lead_keeps_its_moved_date_but_updates_details(self):
        self.run_tool("--apply")
        again = lead("l:1") | {"phone": "new-phone"}
        self.assertEqual(db.upsert_lead(again, "2026-12-20T10:00:00+00:00", "again.zip::a.csv"), "updated")
        stored = {row["id"]: row for row in db.get_all_leads()}["l:1"]
        self.assertEqual((stored["created_date"], stored["created_month"], stored["phone"]),
                         ("2025-01-01", "2025-01", "new-phone"))

    def test_reupload_before_any_move_still_updates_the_date(self):
        db.upsert_lead(lead("l:1", "2026-11-07T08:00:00+05:30"), "2026-11-08T10:00:00+00:00", "again.zip::a.csv")
        self.assertEqual(self.rows()["l:1"][0], "2026-11-07T08:00:00+05:30")

    def test_undo_puts_the_real_dates_back_exactly(self):
        before = self.rows()
        self.run_tool("--apply")
        code, _ = self.run_tool("--undo", "--apply")
        self.assertEqual(code, redate.EXIT_OK)
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.run_tool("--apply")[0], redate.EXIT_OK)

    def test_undo_without_a_move_is_refused(self):
        code, output = self.run_tool("--undo", "--apply")
        self.assertEqual(code, redate.EXIT_SAFETY)
        self.assertIn("Nothing to undo", output)

    def test_cutoff_leaves_later_imports_alone(self):
        self.run_tool("--imported-before", "2026-11-01T00:00:00+00:00", "--apply")
        self.assertEqual(self.rows()["l:1"][1], "2026-11")
        self.assertEqual(self.rows()["l:2"][1], "2025-01")

    def test_bad_input_is_rejected(self):
        for args in (["--date", "01-01-2025"], ["--imported-before", "2026-11-01T00:00:00"]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.run_tool(*args)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(redate.main(["--db", os.path.join(self._dir.name, "missing.db")]), redate.EXIT_USAGE)

    def test_an_older_database_gains_the_columns_when_opened(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            for column in ("original_created_time", "original_created_month"):
                if sqlite3.sqlite_version_info >= (3, 35):
                    conn.execute(f"ALTER TABLE leads DROP COLUMN {column}")
        db.init_db()
        self.assertEqual(self.run_tool("--apply")[0], redate.EXIT_OK)


if __name__ == "__main__":
    unittest.main()
