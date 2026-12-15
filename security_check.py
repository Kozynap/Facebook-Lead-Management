"""Black-box security check of a running deployment, from an anonymous visitor's side.

    python security_check.py --url https://kozynap.pythonanywhere.com

Sends only harmless GET/POST requests. The optional --try-wrong-login sends ONE
wrong password (a single attempt cannot trigger the login lockout).
"""

import argparse
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

SENSITIVE_PATHS = [
    "/login_credentials.json", "/secret_key.txt", "/upload_code.txt", "/download_code.txt",
    "/app.py", "/auth.py", "/db.py", "/importer.py", "/requirements.txt", "/data/leads.db",
    "/uploads/", "/.git/config", "/.git/HEAD", "/static/../app.py", "/static/%2e%2e/app.py",
    "/static/..%2fapp.py", "/tests/test_auth.py", "/templates/index.html",
]
CLOSED_API_REQUESTS = [
    ("GET", "/api/leads"), ("GET", "/api/meta"), ("GET", "/api/campaign-map"),
    ("POST", "/api/campaign-map"), ("POST", "/api/upload"), ("POST", "/api/export/tracking"),
    ("POST", "/api/export/leads"), ("PATCH", "/api/leads/l:1"), ("GET", "/api/backup/snapshot"), ("GET", "/api/backup/excel"),
]
SECRET_CONTENT = re.compile(r"password_hash|import flask|from flask|SQLite format|pbkdf2", re.I)
REDIRECT_CODES = (301, 302, 303, 307, 308)


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Dict[str, str]
    body: str


Fetcher = Callable[[str, str, Optional[Dict[str, str]]], Reply]
Check = Tuple[str, bool, str]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def http_fetcher(method: str, url: str, form: Optional[Dict[str, str]] = None) -> Reply:
    data = urllib.parse.urlencode(form).encode() if form is not None else (b"{}" if method != "GET" else None)
    request = urllib.request.Request(url, data=data, method=method)
    if method != "GET":
        request.add_header("Content-Type", "application/x-www-form-urlencoded" if form is not None else "application/json")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        response = opener.open(request, timeout=20)
    except urllib.error.HTTPError as error:
        response = error
    headers = {name.lower(): value for name, value in response.headers.items()}
    return Reply(response.status if hasattr(response, "status") else response.code, headers, response.read(200000).decode("utf-8", "replace"))


def check_https_enforced(fetch: Fetcher, base: str) -> Check:
    name = "Plain http:// is redirected to https://"
    if not base.startswith("https://"):
        return name, True, "skipped (not an https URL)"
    reply = fetch("GET", "http://" + base[len("https://"):] + "/login", None)
    ok = reply.status in REDIRECT_CODES and reply.headers.get("location", "").startswith("https://")
    return name, ok, f"http answered {reply.status}" + ("" if ok else " - passwords could travel unencrypted")


def check_pages_need_login(fetch: Fetcher, base: str) -> Check:
    reply = fetch("GET", base + "/", None)
    ok = reply.status in REDIRECT_CODES and "/login" in reply.headers.get("location", "")
    return "Dashboard page redirects strangers to the login", ok, f"GET / answered {reply.status}"


def check_api_closed(fetch: Fetcher, base: str) -> Check:
    open_routes = [f"{m} {p} -> {r.status}" for m, p in CLOSED_API_REQUESTS
                   for r in [fetch(m, base + p, None)] if r.status != 401]
    return "Every data/upload/export route refuses strangers (401)", not open_routes, "; ".join(open_routes) or "all 401"


def check_no_secret_files(fetch: Fetcher, base: str) -> Check:
    leaks = []
    for path in SENSITIVE_PATHS:
        reply = fetch("GET", base + path, None)
        if reply.status == 200 and SECRET_CONTENT.search(reply.body):
            leaks.append(path)
    return "Secret and source files cannot be downloaded", not leaks, ", ".join(leaks) or f"{len(SENSITIVE_PATHS)} paths probed"


def check_login_form(fetch: Fetcher, base: str) -> List[Check]:
    reply = fetch("GET", base + "/login", None)
    html = reply.body
    form_ok = reply.status == 200 and re.search(r'<form[^>]*method="post"', html, re.I) is not None
    password_field = re.search(r'<input[^>]*type="password"[^>]*>', html, re.I)
    prefilled = bool(password_field and re.search(r"\bvalue=", password_field.group(0), re.I))
    return [
        ("Login form sends the password by POST (never in the URL)", form_ok, f"GET /login answered {reply.status}"),
        ("Password box is not pre-filled", password_field is not None and not prefilled, ""),
        ("No session cookie handed out before login", "set-cookie" not in reply.headers, ""),
    ]


def check_headers(fetch: Fetcher, base: str) -> Check:
    headers = fetch("GET", base + "/login", None).headers
    missing = [name for name in ("x-frame-options", "x-content-type-options", "referrer-policy")
               if name not in headers]
    if "frame-ancestors" not in headers.get("content-security-policy", ""):
        missing.append("content-security-policy(frame-ancestors)")
    if base.startswith("https://") and "strict-transport-security" not in headers:
        missing.append("strict-transport-security")
    if "no-store" not in headers.get("cache-control", ""):
        missing.append("cache-control(no-store)")
    return "Browser protection headers are present", not missing, ", ".join(missing) or "all present"


def check_wrong_login(fetch: Fetcher, base: str) -> Check:
    reply = fetch("POST", base + "/login", {"username": "security-check", "password": "definitely-wrong-password"})
    ok = reply.status in (401, 429) and "set-cookie" not in reply.headers
    return "A wrong password is rejected without a session", ok, f"POST /login answered {reply.status}"


def run_checks(fetch: Fetcher, base: str, try_wrong_login: bool = False) -> List[Check]:
    base = base.rstrip("/")
    checks = [check_https_enforced(fetch, base), check_pages_need_login(fetch, base),
              check_api_closed(fetch, base), check_no_secret_files(fetch, base),
              *check_login_form(fetch, base), check_headers(fetch, base)]
    if try_wrong_login:
        checks.append(check_wrong_login(fetch, base))
    return checks


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--url", required=True, help="site address, e.g. https://example.com")
    parser.add_argument("--try-wrong-login", action="store_true", help="send one wrong password")
    args = parser.parse_args(argv)
    results = run_checks(http_fetcher, args.url, args.try_wrong_login)
    for name, ok, detail in results:
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"\n{len(results) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
