"""Send ONE test row to the Google Sheet log to confirm the setup works.

The row contains the text =1+1. In the sheet's "Change Log" tab it must appear
exactly as =1+1 (text), never as 2 - that proves formulas cannot be injected.
"""

import argparse
import json
import os
import sys
from typing import List, Optional

import audit
import sheets_sync

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXIT_OK, EXIT_FAILED, EXIT_NOT_CONFIGURED = 0, 1, 2


def main(argv: Optional[List[str]] = None, transport: sheets_sync.Transport = sheets_sync.post_json) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--settings", help="settings file (default: sheets_log.json next to app.py)")
    parser.add_argument("--dry-run", action="store_true", help="show what would be sent, send nothing")
    args = parser.parse_args(argv)

    settings = sheets_sync.load_settings(args.settings or sheets_sync.settings_path(BASE_DIR))
    if settings is None:
        print("Google Sheet logging is not set up yet. Run set_sheets_log.py first.", file=sys.stderr)
        return EXIT_NOT_CONFIGURED

    row = audit.change_log_row(
        audit.Actor("check_sheets_log", "local"), "connection_test", field="formula check",
        new="=1+1", details="Test row from check_sheets_log.py - safe to delete",
    )
    if args.dry_run:
        print(f"DRY RUN - would send 1 test row to the '{audit.CHANGE_LOG_TAB}' tab. Nothing was sent.")
        return EXIT_OK

    payload = sheets_sync.build_payload(settings, [(0, audit.CHANGE_LOG_TAB, row)])
    try:
        status, text = transport(settings.url, payload, 20)
        reply = json.loads(text)
    except (OSError, ValueError) as error:
        print(f"FAILED: could not reach the sheet script ({type(error).__name__}: {error})", file=sys.stderr)
        return EXIT_FAILED
    if status != 200 or reply.get("ok") is not True:
        print(f"FAILED: the script answered: {reply.get('error', 'HTTP ' + str(status))}", file=sys.stderr)
        return EXIT_FAILED
    print("OK: the test row was added.")
    print(f"Open the '{audit.CHANGE_LOG_TAB}' tab: the newest row must show =1+1 as plain text (not 2).")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
