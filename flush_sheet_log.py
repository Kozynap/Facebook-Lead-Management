"""Send every queued log row to the Google Sheet right now.

The website sends rows by itself while it is being used; run this after the
one-time backfill, after a Google outage, or whenever the queue should drain
immediately. Stops at the first failure and keeps unsent rows safely queued.
"""

import argparse
import os
import sys
from typing import List, Optional

import db
import sheets_sync

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXIT_OK, EXIT_FAILED, EXIT_NOT_CONFIGURED = 0, 1, 2


def main(argv: Optional[List[str]] = None, transport: sheets_sync.Transport = sheets_sync.post_json) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--db", help="path to leads.db (default: data/leads.db)")
    parser.add_argument("--settings", help="settings file (default: sheets_log.json next to app.py)")
    args = parser.parse_args(argv)
    if args.db:
        db.DB_PATH = args.db

    settings = sheets_sync.load_settings(args.settings or sheets_sync.settings_path(BASE_DIR))
    if settings is None:
        print("Google Sheet logging is not set up yet. Run set_sheets_log.py first.", file=sys.stderr)
        return EXIT_NOT_CONFIGURED

    syncer = sheets_sync.SheetsSyncer(lambda: settings, transport)
    total = 0
    while True:
        result = syncer.flush()
        if result.status == "sent":
            total += result.rows
            print(f"Sent {total:,} row(s) so far; {db.count_outbox_rows():,} waiting.")
        elif result.status == "empty":
            print(f"Done. {total:,} row(s) sent; nothing left in the queue.")
            return EXIT_OK
        else:
            print(f"Stopped ({result.status}: {result.error or 'see log'}). "
                  f"{db.count_outbox_rows():,} row(s) remain queued and will be retried.", file=sys.stderr)
            return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
