"""Create or replace the dashboard login (stores a password hash only).

Prompts for the password so it never lands in shell history. Refuses to
overwrite an existing login unless --force is given.
"""

import argparse
import getpass
import os
import sys
from typing import List, Optional

import auth

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXIT_OK, EXIT_USAGE, EXIT_EXISTS = 0, 2, 3


def read_password(env_name: Optional[str]) -> str:
    if env_name:
        value = os.environ.get(env_name, "")
        if not value:
            raise auth.AuthConfigError(f"Environment variable {env_name} is not set or empty.")
        return value
    first = getpass.getpass("New password: ")
    if first != getpass.getpass("Repeat password: "):
        raise auth.AuthConfigError("The two passwords did not match.")
    return first


def parse_args(argv: Optional[List[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    parser.add_argument("--password-env", metavar="VAR",
                        help="read the password from this environment variable instead of prompting")
    parser.add_argument("--output", help="credentials file to write (default: next to app.py)")
    parser.add_argument("--force", action="store_true", help="overwrite an existing login")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    path = args.output or auth.AuthSettings.for_directory(BASE_DIR).credentials_path
    if os.path.exists(path) and not args.force:
        print(f"A login already exists at {path}. Use --force to replace it.", file=sys.stderr)
        return EXIT_EXISTS
    try:
        auth.save_credentials(path, args.username, read_password(args.password_env))
    except auth.AuthConfigError as error:
        print(f"Error: {error}", file=sys.stderr)
        return EXIT_USAGE
    print(f"Saved login for '{args.username}' to {path}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
