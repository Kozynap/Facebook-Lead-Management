import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
import zipfile
from unittest import mock

import db
import importer

BASE_HEADERS = ["id", "created_time", "ad_name", "campaign_name", "full_name", "phone"]


def export_zip(headers, rows, utf16=True):
    lines = ["\t".join(headers)] + ["\t".join(row) for row in rows]
    text = "\r\n".join(lines)
    payload = text.encode("utf-16") if utf16 else text.encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Ad One/leads.csv", payload)
    return buffer.getvalue()


def lead_row(lead_id, *answers):
    return [lead_id, "2026-12-10T09:00:00+0530", "Ad", "Camp", f"Person {lead_id}", "+919000000000", *answers]


class LeadAnswerTests(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db_path = os.path.join(self._dir.name, "leads.db")
        patcher = mock.patch.object(db, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        db.init_db()

    def upload(self, headers, rows, **kwargs):
        return importer.process_zip(export_zip(headers, rows, **kwargs), "export.zip", "2026-12-18T10:00:00+00:00")

    def leads(self):
        return {lead["id"]: lead for lead in db.get_all_leads()}

    def test_plain_column_names_are_read(self):
        self.upload(BASE_HEADERS + ["budget_expectation", "mattress_type"], [lead_row("l:1", "20000_to_30000", "orthopedic")])
        lead = self.leads()["l:1"]
        self.assertEqual((lead["budget_expectation"], lead["mattress_type"]), ("20000_to_30000", "orthopedic"))

    def test_the_real_facebook_export_header_is_read(self):
        headers = ["id", "created_time", "ad_id", "ad_name", "adset_id", "adset_name", "campaign_id",
                   "campaign_name", "form_id", "form_name", "is_organic", "platform",
                   "type_of_mattress_preferred", "budget_expectation", "email", "full_name", "phone", "street_address"]
        row = ["l:9", "2026-12-12T10:00:00+0530", "1", "Ad", "1", "Set", "1", "Camp", "1", "Form", "false", "fb",
               "ortho_-_physio_recommended,_full_size", "less_than_10k,_best_offer_prices",
               "a@example.com", "Person", "+919000000000", "Street"]
        self.assertEqual(importer.process_zip(export_zip(headers, [row]), "real.zip", "2026-12-18T10:00:00+00:00")["inserted"], 1)
        lead = self.leads()["l:9"]
        self.assertEqual((lead["mattress_type"], lead["budget_expectation"]),
                         ("ortho_-_physio_recommended,_full_size", "less_than_10k,_best_offer_prices"))

    def test_question_style_headers_from_facebook_are_read(self):
        headers = BASE_HEADERS + ["what_is_your_budget?", "which_type_of_mattress_are_you_looking_for?"]
        self.upload(headers, [lead_row("l:2", "below_15000", "king_size")], utf16=False)
        lead = self.leads()["l:2"]
        self.assertEqual((lead["budget_expectation"], lead["mattress_type"]), ("below_15000", "king_size"))

    def test_exports_without_the_columns_still_import(self):
        stats = self.upload(BASE_HEADERS, [lead_row("l:3")])
        self.assertEqual(stats["inserted"], 1)
        self.assertEqual((self.leads()["l:3"]["budget_expectation"], self.leads()["l:3"]["mattress_type"]), ("", ""))

    def test_a_later_export_without_the_columns_keeps_saved_answers(self):
        self.upload(BASE_HEADERS + ["budget_expectation", "mattress_type"], [lead_row("l:4", "50000", "memory_foam")])
        self.upload(BASE_HEADERS, [lead_row("l:4")])
        lead = self.leads()["l:4"]
        self.assertEqual((lead["budget_expectation"], lead["mattress_type"]), ("50000", "memory_foam"))

    def test_a_reupload_fills_answers_for_an_existing_lead_and_keeps_its_work(self):
        self.upload(BASE_HEADERS, [lead_row("l:5")])
        db.update_lead("l:5", status="Warm", remarks="call back", sales_person="")
        self.upload(BASE_HEADERS + ["budget_expectation", "mattress_type"], [lead_row("l:5", "40000", "spring")])
        lead = self.leads()["l:5"]
        self.assertEqual((lead["budget_expectation"], lead["mattress_type"], lead["status"], lead["remarks"]),
                         ("40000", "spring", "Warm", "call back"))

    def test_an_older_database_gains_the_columns(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            if sqlite3.sqlite_version_info < (3, 35):
                self.skipTest("SQLite too old to drop columns")
            conn.execute("ALTER TABLE leads DROP COLUMN budget_expectation")
            conn.execute("ALTER TABLE leads DROP COLUMN mattress_type")
        db.init_db()
        self.upload(BASE_HEADERS + ["budget_expectation"], [lead_row("l:6", "25000")])
        self.assertEqual(self.leads()["l:6"]["budget_expectation"], "25000")


if __name__ == "__main__":
    unittest.main()
