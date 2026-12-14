"""Connect the dashboard to its Google Sheet log (one-time setup).

Needs the web-app URL from the Apps Script deployment. Creates the shared
secret, saves both in a git-ignored file, and prints the secret ONCE so it
can be pasted into the script's properties. Refuses to overwrite without --force.
"""

import argparse
import os
import secrets
import sys
from typing import List, Optional

import auth
import sheets_sync

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXIT_OK, EXIT_USAGE, EXIT_EXISTS = 0, 2, 3


def parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--url", required=True, help="Apps Script web app URL (https://script.google.com/.../exec)")
    parser.add_argument("--output", help="settings file to write (default: next to app.py)")
    parser.add_argument("--force", action="store_true", help="replace existing settings (and the secret)")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    path = args.output or sheets_sync.settings_path(BASE_DIR)
    if os.path.exists(path) and not args.force:
        print(f"Settings already exist at {path}. Use --force to replace them.", file=sys.stderr)
        return EXIT_EXISTS
    secret = secrets.token_urlsafe(24)
    settings = sheets_sync.validate_settings(args.url, secret)
    if settings is None:
        print(f"Error: the URL must look like https://{sheets_sync.ALLOWED_HOST}/macros/s/.../exec", file=sys.stderr)
        return EXIT_USAGE
    auth.atomic_write_text(path, sheets_sync.settings_to_json(settings))
    print(f"Saved Google Sheet log settings to {path}")
    print("\nNow open the Apps Script project > Project Settings > Script properties and add:")
    print("  Property: LOG_SECRET")
    print(f"  Value:    {settings.secret}")
    print("\nThis secret is shown only once. Then run: python check_sheets_log.py")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
