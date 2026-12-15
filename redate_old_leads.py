"""Move every lead already in the database to one date, so old data stands apart.

Dry run by default. With --apply it first saves a full database backup, then
changes each lead's date. The real dates are kept in extra columns and
--undo --apply puts them back. Leads uploaded afterwards keep their own dates.
"""

import argparse
import os
import sqlite3
import sys
from datetime import date, datetime, timezone
from typing import List, Optional

import audit
import db
from cleanup_injected_leads import DEFAULT_DB_PATH, aware_datetime, backup_database, open_database

DEFAULT_DATE = date(2025, 1, 1)
DONE_META_KEY = "old_leads_redated_at"
IMPORTED_BEFORE = "(first_imported_at IS NULL OR julianday(first_imported_at) < julianday(?))"
EXIT_OK, EXIT_USAGE, EXIT_SAFETY = 0, 2, 3


def calendar_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a date like 2025-01-01")


def parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="path to leads.db")
    parser.add_argument("--date", type=calendar_date, default=DEFAULT_DATE, help="new date (default 2025-01-01)")
    parser.add_argument("--imported-before", type=aware_datetime,
                        help="only leads first imported before this time (default: now)")
    parser.add_argument("--backup-dir", help="where to save the backup (default: <db folder>/backups)")
    parser.add_argument("--undo", action="store_true", help="put the real dates back")
    parser.add_argument("--apply", action="store_true", help="really change (default is a dry run)")
    return parser.parse_args(argv)


def already_redated_at(conn: sqlite3.Connection) -> Optional[str]:
    found = conn.execute("SELECT value FROM meta WHERE key = ?", (DONE_META_KEY,)).fetchone()
    return found[0] if found else None


def count_affected(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    if args.undo:
        return conn.execute("SELECT COUNT(*) FROM leads WHERE original_created_time IS NOT NULL").fetchone()[0]
    query = f"SELECT COUNT(*) FROM leads WHERE {IMPORTED_BEFORE}"
    return conn.execute(query, (args.imported_before.isoformat(),)).fetchone()[0]


def move_dates(conn: sqlite3.Connection, day: date, imported_before: datetime) -> int:
    changed = conn.execute(
        f"""UPDATE leads SET
                original_created_time = COALESCE(created_time, ''),
                original_created_month = COALESCE(created_month, ''),
                created_time = ?, created_month = ?
            WHERE original_created_time IS NULL AND {IMPORTED_BEFORE}""",
        (f"{day.isoformat()}T00:00:00+05:30", day.strftime("%Y-%m"), imported_before.isoformat()),
    ).rowcount
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                 (DONE_META_KEY, datetime.now(timezone.utc).isoformat()))
    return changed


def restore_dates(conn: sqlite3.Connection) -> int:
    changed = conn.execute(
        """UPDATE leads SET
               created_time = original_created_time, created_month = original_created_month,
               original_created_time = NULL, original_created_month = NULL
           WHERE original_created_time IS NOT NULL"""
    ).rowcount
    conn.execute("DELETE FROM meta WHERE key = ?", (DONE_META_KEY,))
    return changed


def apply_change(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    backup_dir = args.backup_dir or os.path.join(os.path.dirname(os.path.abspath(args.db)), "backups")
    label = "undo-redate" if args.undo else "redate"
    print(f"Backup saved: {backup_database(args.db, backup_dir, datetime.now(timezone.utc), label)}")
    db.DB_PATH = args.db
    db.init_db()
    with conn:
        changed = restore_dates(conn) if args.undo else move_dates(conn, args.date, args.imported_before)
        what = "Restored the real dates of" if args.undo else f"Moved to {args.date.isoformat()} the dates of"
        row = audit.change_log_row(audit.Actor("maintenance tool", "local"), "bulk_redate",
                                   details=f"{what} {changed} leads")
        db.enqueue_sheet_rows([(audit.CHANGE_LOG_TAB, row)], conn=conn)
    print(f"{what} {changed:,} leads.")
    return EXIT_OK


def refusal(args: argparse.Namespace, done_at: Optional[str]) -> Optional[str]:
    if args.undo and not done_at:
        return "Nothing to undo: the dates have not been moved."
    if not args.undo and done_at:
        return f"Refusing: dates were already moved on {done_at}. Use --undo to reverse that first."
    return None


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    args.imported_before = args.imported_before or datetime.now(timezone.utc)
    try:
        conn = open_database(args.db, read_only=not args.apply)
    except FileNotFoundError as error:
        print(f"Error: {error}", file=sys.stderr)
        return EXIT_USAGE
    try:
        reason = refusal(args, already_redated_at(conn))
        if reason:
            print(reason, file=sys.stderr)
            return EXIT_SAFETY
        total = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        print(f"Leads in database: {total:,}. Dates that would change: {count_affected(conn, args):,}.")
        if not args.apply:
            print("DRY RUN - nothing was changed. Re-run with --apply.")
            return EXIT_OK
        return apply_change(conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
