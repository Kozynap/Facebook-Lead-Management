"""Login, session and download-code handling for the lead dashboard.

Everything fails closed: with no credentials file nobody can log in, and
with no download code nobody can export.
"""

import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import tempfile
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from typing import Dict, List, Optional
from urllib.parse import urlparse

from flask import (
    Blueprint, Flask, current_app, jsonify, redirect, render_template,
    request, session, url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

logger = logging.getLogger(__name__)

PASSWORD_HASH_METHOD = "pbkdf2:sha256:600000"
SESSION_USER_KEY = "user"
SESSION_LIFETIME = timedelta(hours=12)
MAX_FAILED_LOGINS = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60
MIN_PASSWORD_LENGTH = 10
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9._@-]{3,64}$")
# Backup routes check their own key.
PUBLIC_ENDPOINTS = frozenset({"auth.login", "auth.logout", "static", "api_backup_snapshot", "api_backup_excel"})
SECRET_KEY_ENV = "APP_SECRET_KEY"
DOWNLOAD_CODE_ENV = "DOWNLOAD_CODE"
UPLOAD_CODE_ENV = "UPLOAD_CODE"

auth_bp = Blueprint("auth", __name__)


class AuthConfigError(ValueError):
    """Credentials supplied to the setup tool are not acceptable."""


@dataclass(frozen=True)
class AuthSettings:
    credentials_path: str
    secret_key_path: str
    download_code_path: str
    upload_code_path: str

    @classmethod
    def for_directory(cls, base_dir: str) -> "AuthSettings":
        return cls(
            credentials_path=os.path.join(base_dir, "login_credentials.json"),
            secret_key_path=os.path.join(base_dir, "secret_key.txt"),
            download_code_path=os.path.join(base_dir, "download_code.txt"),
            upload_code_path=os.path.join(base_dir, "upload_code.txt"),
        )


@dataclass(frozen=True)
class Credentials:
    username: str
    password_hash: str


class LoginThrottle:
    """Blocks a client after too many failed logins in a sliding window."""

    def __init__(self, max_failures: int = MAX_FAILED_LOGINS,
                 window_seconds: int = LOGIN_LOCKOUT_SECONDS, clock=time.monotonic):
        self._max_failures = max_failures
        self._window = window_seconds
        self._clock = clock
        self._failures: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def retry_after(self, key: str) -> int:
        with self._lock:
            recent = self._recent(key)
            if len(recent) < self._max_failures:
                return 0
            return max(1, int(recent[0] + self._window - self._clock()))

    def record_failure(self, key: str) -> None:
        with self._lock:
            recent = self._recent(key)
            recent.append(self._clock())
            self._failures[key] = recent

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def _recent(self, key: str) -> List[float]:
        cutoff = self._clock() - self._window
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent


@dataclass
class AuthState:
    settings: AuthSettings
    throttle: LoginThrottle


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip() or None
    except FileNotFoundError:
        return None


def atomic_write_text(path: str, text: str) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def validate_new_credentials(username: str, password: str) -> None:
    if not USERNAME_PATTERN.match(username):
        raise AuthConfigError("Username must be 3-64 characters: letters, digits, . _ @ -")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthConfigError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")


def save_credentials(path: str, username: str, password: str) -> None:
    validate_new_credentials(username, password)
    payload = {
        "username": username,
        "password_hash": generate_password_hash(password, method=PASSWORD_HASH_METHOD),
    }
    atomic_write_text(path, json.dumps(payload))


def load_credentials(path: str) -> Optional[Credentials]:
    try:
        raw = _read_text(path)
        data = json.loads(raw) if raw else None
        if not isinstance(data, dict):
            return None
        username, password_hash = data.get("username"), data.get("password_hash")
        if not isinstance(username, str) or not isinstance(password_hash, str):
            raise ValueError("username and password_hash must be strings")
        return Credentials(username=username, password_hash=password_hash)
    except (OSError, ValueError) as error:
        logger.error("Login credentials file %s is unreadable: %s", path, error)
        return None


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return generate_password_hash(secrets.token_hex(8), method=PASSWORD_HASH_METHOD)


def verify_login(credentials: Credentials, username: str, password: str) -> bool:
    username_ok = hmac.compare_digest(username.encode("utf-8"), credentials.username.encode("utf-8"))
    # Hash anyway so timing hides valid usernames.
    hash_to_check = credentials.password_hash if username_ok else _dummy_hash()
    return check_password_hash(hash_to_check, password) and username_ok


def load_or_create_secret_key(path: str) -> str:
    from_env = os.environ.get(SECRET_KEY_ENV, "").strip()
    if from_env:
        return from_env
    for _ in range(5):
        existing = _read_text(path)
        if existing:
            return existing
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            time.sleep(0.05)
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secrets.token_hex(32))
    raise RuntimeError(f"Could not read or create the session secret key at {path}")


def _configured_code(env_name: str, path: str) -> Optional[str]:
    from_env = os.environ.get(env_name, "").strip()
    return from_env or _read_text(path)


def _code_matches(expected: Optional[str], candidate: object) -> bool:
    if expected is None or not isinstance(candidate, str):
        return False
    return hmac.compare_digest(candidate.strip().encode("utf-8"), expected.encode("utf-8"))


def download_code_is_configured(settings: AuthSettings) -> bool:
    return _configured_code(DOWNLOAD_CODE_ENV, settings.download_code_path) is not None


def download_code_matches(settings: AuthSettings, candidate: object) -> bool:
    return _code_matches(_configured_code(DOWNLOAD_CODE_ENV, settings.download_code_path), candidate)


def upload_code_is_configured(settings: AuthSettings) -> bool:
    return _configured_code(UPLOAD_CODE_ENV, settings.upload_code_path) is not None


def upload_code_matches(settings: AuthSettings, candidate: object) -> bool:
    return _code_matches(_configured_code(UPLOAD_CODE_ENV, settings.upload_code_path), candidate)


def client_ip() -> str:
    # Only the last proxy hop is trustworthy.
    last_hop = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
    return last_hop or request.remote_addr or "unknown"


def safe_next_url(target: Optional[str]) -> str:
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    parsed = urlparse(target)
    return "/" if parsed.scheme or parsed.netloc else target


def _state() -> AuthState:
    return current_app.extensions["auth"]


def _login_page(status: int, next_url: str, error: Optional[str] = None, setup_missing: bool = False):
    page = render_template("login.html", error=error, next_url=next_url, setup_missing=setup_missing)
    return page, status


def require_login():
    if request.endpoint in PUBLIC_ENDPOINTS or session.get(SESSION_USER_KEY):
        return None
    if request.path.startswith("/api/"):
        return jsonify({"error": "Authentication required."}), 401
    return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    state = _state()
    next_url = safe_next_url(request.values.get("next"))
    credentials = load_credentials(state.settings.credentials_path)
    if credentials is None:
        return _login_page(503, next_url, "Login is not set up on this server yet.", setup_missing=True)
    if request.method == "GET":
        return redirect(next_url) if session.get(SESSION_USER_KEY) else _login_page(200, next_url)

    ip = client_ip()
    wait_seconds = state.throttle.retry_after(ip)
    if wait_seconds:
        minutes = max(1, -(-wait_seconds // 60))
        return _login_page(429, next_url, f"Too many failed attempts. Try again in {minutes} minute(s).")
    if not verify_login(credentials, request.form.get("username", ""), request.form.get("password", "")):
        state.throttle.record_failure(ip)
        return _login_page(401, next_url, "Incorrect username or password.")

    state.throttle.clear(ip)
    session.clear()
    session[SESSION_USER_KEY] = credentials.username
    session.permanent = True
    return redirect(next_url)


@auth_bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


def register_auth(app: Flask, settings: AuthSettings, secure_cookies: bool = True) -> None:
    app.secret_key = load_or_create_secret_key(settings.secret_key_path)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=secure_cookies,
        PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME,
    )
    app.extensions["auth"] = AuthState(settings=settings, throttle=LoginThrottle())
    app.register_blueprint(auth_bp)
    app.before_request(require_login)
