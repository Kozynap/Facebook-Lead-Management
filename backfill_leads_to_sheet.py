"""One-time: queue every lead currently in the database for the "Leads Backup" tab.

Run it AFTER removing injected leads (and ideally after restoring statuses),
so the backup starts from clean data. Dry run by default; with --apply all rows
are queued in one transaction (all or nothing). Then run flush_sheet_log.py.
"""

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import List, Optional

import audit
import db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DONE_META_KEY = "sheet_backfill_done_at"
EXIT_OK, EXIT_USAGE, EXIT_ALREADY_DONE = 0, 2, 3


def build_entries(rows: list, recorded_at: datetime) -> list:
    return [
        (audit.LEADS_BACKUP_TAB,
         audit.leads_backup_row(dict(row), row["source_zip"] or "", event_id=f"backfill-{row['id']}", recorded_at=recorded_at))
        for row in rows
    ]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--db", default=db.DB_PATH, help="path to leads.db")
    parser.add_argument("--apply", action="store_true", help="really queue the rows (default is a dry run)")
    parser.add_argument("--force", action="store_true", help="run again even though a backfill was already done")
    args = parser.parse_args(argv)
    if not os.path.isfile(args.db):
        print(f"Error: database not found: {args.db}", file=sys.stderr)
        return EXIT_USAGE
    db.DB_PATH = args.db
    db.init_db()

    finished_at = db.get_meta(DONE_META_KEY)
    if finished_at and not args.force:
        print(f"A backfill was already queued on {finished_at}. Use --force to queue it again.", file=sys.stderr)
        return EXIT_ALREADY_DONE

    conn = db._connect()
    try:
        rows = conn.execute("SELECT * FROM leads ORDER BY created_time").fetchall()
        print(f"Leads in database: {len(rows):,}")
        if not args.apply:
            print("DRY RUN - nothing was queued. Re-run with --apply.")
            return EXIT_OK
        now = datetime.now(timezone.utc)
        db.enqueue_sheet_rows(build_entries(rows, now), conn=conn)
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (DONE_META_KEY, now.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()
    print(f"Queued {len(rows):,} lead(s). Now run: python flush_sheet_log.py")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
