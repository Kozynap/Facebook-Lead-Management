"""Remove leads that were injected through specific uploaded ZIP files.

Dry run by default. With --apply it first saves a full database backup,
then deletes the matching leads in one transaction.

Every lead stores where it came from as "<zip name>::<file inside zip>"
and when it was first imported, so a ZIP name plus a time window picks
out exactly the leads that one bad upload created.
"""

import argparse
import os
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

import audit
import db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "data", "leads.db")
DEFAULT_MAX_DELETE = 40000
DELETE_CHUNK_SIZE = 500
EXIT_OK, EXIT_USAGE, EXIT_SAFETY = 0, 2, 3


@dataclass(frozen=True)
class SourceRow:
    lead_id: str
    zip_name: str
    first_imported_at: Optional[datetime]


def escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def parse_timestamp(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def open_database(path: str, read_only: bool) -> sqlite3.Connection:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Database not found: {path}")
    if read_only:
        return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
    return sqlite3.connect(path)


def find_rows_from_zips(conn: sqlite3.Connection, zip_names: Sequence[str]) -> List[SourceRow]:
    clauses = " OR ".join("source_zip LIKE ? ESCAPE '\\'" for _ in zip_names)
    patterns = [escape_like(name) + "::%" for name in zip_names]
    found = conn.execute(
        f"SELECT id, source_zip, first_imported_at FROM leads WHERE {clauses}", patterns
    ).fetchall()
    return [
        SourceRow(lead_id, source.split("::", 1)[0], parse_timestamp(imported_at))
        for lead_id, source, imported_at in found
    ]


def split_by_window(rows: Sequence[SourceRow], imported_after: datetime,
                    imported_before: datetime) -> Tuple[List[SourceRow], List[SourceRow]]:
    inside: List[SourceRow] = []
    outside: List[SourceRow] = []
    for row in rows:
        stamp = row.first_imported_at
        in_window = stamp is not None and imported_after <= stamp < imported_before
        (inside if in_window else outside).append(row)
    return inside, outside


def count_leads(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]


def backup_database(db_path: str, backup_dir: str, now: datetime, label: str = "cleanup") -> str:
    os.makedirs(backup_dir, exist_ok=True)
    target = os.path.join(backup_dir, f"leads-before-{label}-{now.strftime('%Y%m%dT%H%M%S%fZ')}.db")
    if os.path.exists(target):
        raise FileExistsError(f"Backup already exists: {target}")
    source, destination = sqlite3.connect(db_path), sqlite3.connect(target)
    try:
        source.backup(destination)
        if count_leads(source) != count_leads(destination):
            raise RuntimeError("Backup row count does not match the database; aborting.")
    finally:
        destination.close()
        source.close()
    return target


def delete_leads(conn: sqlite3.Connection, lead_ids: Sequence[str]) -> int:
    deleted = 0
    with conn:
        for start in range(0, len(lead_ids), DELETE_CHUNK_SIZE):
            chunk = list(lead_ids[start:start + DELETE_CHUNK_SIZE])
            placeholders = ",".join("?" for _ in chunk)
            deleted += conn.execute(f"DELETE FROM leads WHERE id IN ({placeholders})", chunk).rowcount
    return deleted


def aware_datetime(text: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not an ISO timestamp")
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError(
            f"'{text}' needs a timezone, e.g. 2026-12-01T19:00:00+00:00")
    return parsed


def parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help="path to leads.db")
    parser.add_argument("--zip-name", action="append", required=True, metavar="NAME",
                        help="ZIP file name the bad leads came from (repeat for several)")
    parser.add_argument("--imported-after", type=aware_datetime, required=True,
                        help="only leads first imported at or after this time")
    parser.add_argument("--imported-before", type=aware_datetime, required=True,
                        help="only leads first imported before this time")
    parser.add_argument("--max-delete", type=int, default=DEFAULT_MAX_DELETE,
                        help="abort if more leads than this would be deleted")
    parser.add_argument("--backup-dir", help="where to save the backup (default: <db folder>/backups)")
    parser.add_argument("--apply", action="store_true", help="really delete (default is a dry run)")
    return parser.parse_args(argv)


def print_report(total: int, rows: Sequence[SourceRow], inside: Sequence[SourceRow],
                 outside: Sequence[SourceRow]) -> None:
    print(f"Leads in database: {total:,}")
    print("Leads from the named ZIP files, by ZIP:")
    for name, count in sorted(Counter(row.zip_name for row in rows).items()):
        print(f"  {name}: {count:,}")
    print(f"Inside the time window (would be deleted): {len(inside):,}")
    print(f"Outside the window or undated (would be kept): {len(outside):,}")
    if inside:
        print(f"Sample ids to delete: {', '.join(row.lead_id for row in inside[:3])}")


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.imported_after >= args.imported_before:
        print("Error: --imported-after must be earlier than --imported-before.", file=sys.stderr)
        return EXIT_USAGE
    try:
        conn = open_database(args.db, read_only=not args.apply)
    except FileNotFoundError as error:
        print(f"Error: {error}", file=sys.stderr)
        return EXIT_USAGE

    try:
        rows = find_rows_from_zips(conn, args.zip_name)
        inside, outside = split_by_window(rows, args.imported_after, args.imported_before)
        print_report(count_leads(conn), rows, inside, outside)
        if len(inside) > args.max_delete:
            print(f"Refusing: {len(inside):,} leads exceeds --max-delete {args.max_delete:,}.", file=sys.stderr)
            return EXIT_SAFETY
        if not args.apply:
            print("DRY RUN - nothing was changed. Re-run with --apply to delete.")
            return EXIT_OK
        return apply_deletion(conn, args, inside)
    finally:
        conn.close()


def apply_deletion(conn: sqlite3.Connection, args: argparse.Namespace, inside: Sequence[SourceRow]) -> int:
    if not inside:
        print("Nothing to delete.")
        return EXIT_OK
    backup_dir = args.backup_dir or os.path.join(os.path.dirname(os.path.abspath(args.db)), "backups")
    backup_path = backup_database(args.db, backup_dir, datetime.now(timezone.utc))
    print(f"Backup saved: {backup_path}")
    deleted = delete_leads(conn, [row.lead_id for row in inside])
    print(f"Deleted {deleted:,} leads. {count_leads(conn):,} remain.")
    log_deletion(conn, args, deleted, backup_path)
    return EXIT_OK if deleted == len(inside) else EXIT_SAFETY


def log_deletion(conn: sqlite3.Connection, args: argparse.Namespace, deleted: int, backup_path: str) -> None:
    details = (f"Deleted {deleted} leads imported from {', '.join(args.zip_name)} between "
               f"{args.imported_after.isoformat()} and {args.imported_before.isoformat()}. Backup: {backup_path}")
    row = audit.change_log_row(audit.Actor("maintenance tool", "local"), "bulk_delete", details=details)
    with conn:
        db.enqueue_sheet_rows([(audit.CHANGE_LOG_TAB, row)], conn=conn)


if __name__ == "__main__":
    sys.exit(main())
