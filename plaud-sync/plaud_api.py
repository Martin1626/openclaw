"""Plaud API v4 client with a rotating workspace session.

Session model (Plaud 4.0): data is read with a 24 h workspace token; a refresh
token (absolute lifetime 30 days from the web login) mints a new pair. Every
refresh rotates the refresh token, so the new pair must be persisted before
anything else happens, and one refresh token must never be used twice. The
session file is therefore rewritten atomically and every read-refresh-write
cycle runs under an exclusive file lock.

All Plaud responses are HTTP 200 with a body `status`; only `status == 0` is
success. Anything else raises, so callers never mistake an error for an empty
result.
"""

import gzip
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import requests

API_GLOBAL = "https://api.plaud.ai"

STATUS_OK = 0
STATUS_REDIRECT = -302
STATUS_TOKEN_REVOKED = -419
STATUS_TOKEN_SOURCE_INVALID = -401
STATUS_MIGRATED = -1800907
STATUS_VERSION_CONFLICT = -1800313

# Refresh the workspace token when less than this many seconds remain.
TOKEN_MIN_REMAINING_S = 600
MAX_PAGES = 500

_WS_ID_RE = re.compile(r"^ws_[A-Za-z0-9_-]+$")
_JWT_RE = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*$")

try:
    import fcntl

    def _lock_file(f):
        fcntl.flock(f, fcntl.LOCK_EX)

    def _unlock_file(f):
        fcntl.flock(f, fcntl.LOCK_UN)

except ImportError:  # Windows: only the local test run
    import msvcrt

    def _lock_file(f):
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)

    def _unlock_file(f):
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


class PlaudError(Exception):
    """Plaud refused or returned something unusable. Message carries no secrets."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class AuthInvalid(PlaudError):
    """Login no longer works; the user must hand over a new refresh token."""


class RateLimited(PlaudError):
    pass


# --- helpers ---------------------------------------------------------------


def validate_api_domain(url):
    """Accept only https://plaud.ai or https://*.plaud.ai (SSRF guard)."""
    parts = urlsplit(str(url))
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.username or parts.password:
        raise PlaudError("odmítnuto přesměrování API mimo https")
    if parts.port not in (None, 443):
        raise PlaudError("odmítnuto přesměrování API na nestandardní port")
    if host != "plaud.ai" and not host.endswith(".plaud.ai"):
        raise PlaudError("odmítnuto přesměrování API mimo plaud.ai")
    return "https://" + host


def to_epoch_s(value, fallback_in_s=None, now=None):
    """Plaud expiry fields: epoch seconds, epoch ms or ISO string."""
    now = time.time() if now is None else now
    if isinstance(value, (int, float)) and value > 0:
        return float(value) / 1000.0 if value > 1e12 else float(value)
    if isinstance(value, str) and value.strip():
        v = value.strip()
        if v.isdigit():
            return to_epoch_s(int(v), fallback_in_s, now)
        from datetime import datetime

        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    if isinstance(fallback_in_s, (int, float)) and fallback_in_s > 0:
        return now + float(fallback_in_s)
    return None


def parse_login_input(raw):
    """Parse the `{ws, refresh}` JSON copied from the browser console."""
    try:
        data = json.loads(raw.strip().lstrip("﻿"))
    except (ValueError, AttributeError):
        raise PlaudError("vstup není JSON ve tvaru {\"ws\": ..., \"refresh\": ...}") from None
    if not isinstance(data, dict):
        raise PlaudError("vstup není JSON objekt")
    ws_id = str(data.get("ws", "")).strip()
    refresh = re.sub(r"(?i)^bearer\s+", "", str(data.get("refresh", "")).strip())
    if not _WS_ID_RE.match(ws_id):
        raise PlaudError("ws chybí nebo nemá tvar ws_…")
    if not _JWT_RE.match(refresh):
        raise PlaudError("refresh token chybí nebo nemá tvar JWT")
    return ws_id, refresh


# --- session store -----------------------------------------------------------


class SessionStore:
    """Session JSON (mode 0600) with atomic replace and an exclusive lock file."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+") as f:
            _lock_file(f)
            try:
                yield
            finally:
                _unlock_file(f)

    def load(self):
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError:
            raise PlaudError("soubor session je poškozený, spusť login") from None
        return data if isinstance(data, dict) else None

    def save(self, data):
        atomic_write_text(self.path, json.dumps(data, indent=2), mode=0o600)


def atomic_write_text(path, text, mode=0o644):
    """Write via temp file + fsync + os.replace, so readers never see half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".{}.tmp-{}".format(path.name, os.getpid()))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    if hasattr(os, "O_DIRECTORY"):
        dfd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


# --- client --------------------------------------------------------------------


class PlaudClient:
    def __init__(self, store, http=None, content_session_factory=None, now=time.time):
        self.store = store
        self.http = http or requests.Session()
        # Presigned downloads use a fresh session each time, so no Authorization
        # header or cookie from the API session can leak to S3.
        self.content_session_factory = content_session_factory or requests.Session
        self.now = now

    # -- low level

    @staticmethod
    def _headers(token):
        return {
            "Authorization": "Bearer " + token,
            "app-platform": "web",
            "edit-from": "web",
            "Content-Type": "application/json",
        }

    def _send(self, method, url, token, params=None, body=None):
        """Return (http_status, json_body); HTTP 401 comes back as (401, None)."""
        try:
            resp = self.http.request(
                method,
                url,
                headers=self._headers(token),
                params=params,
                json=body,
                timeout=30,
                allow_redirects=False,
            )
        except requests.RequestException as e:
            raise PlaudError("spojení s Plaud selhalo ({})".format(type(e).__name__)) from None
        if resp.status_code == 401:
            return 401, None
        if resp.status_code == 429:
            raise RateLimited("Plaud omezuje počet volání (HTTP 429)")
        if resp.status_code != 200:
            raise PlaudError("Plaud vrátil HTTP {}".format(resp.status_code))
        try:
            payload = resp.json()
        except ValueError:
            raise PlaudError("Plaud vrátil odpověď, která není JSON") from None
        if not isinstance(payload, dict) or "status" not in payload:
            raise PlaudError("Plaud vrátil odpověď bez pole status")
        return 200, payload

    @staticmethod
    def _status_error(payload):
        status = payload.get("status")
        msg = str(payload.get("msg", ""))[:120]
        if status == STATUS_MIGRATED:
            return PlaudError("endpoint v3 už pro účet 4.0 nefunguje", status)
        return PlaudError("Plaud vrátil status {} ({})".format(status, msg), status)

    # -- session

    def _do_refresh(self, session):
        """POST refresh with the stored refresh token; caller holds the lock."""
        refresh_at = session.get("refresh_expires_at")
        if refresh_at and refresh_at <= self.now():
            raise AuthInvalid("přihlášení vypršelo, je potřeba nový refresh token")
        domain = session.get("api_domain") or API_GLOBAL
        for _ in range(3):
            url = "{}/user-app/auth/workspace/refresh/{}".format(domain, session["ws_id"])
            code, payload = self._send("POST", url, session["refresh_token"], body={})
            if code == 401:
                raise AuthInvalid("přihlášení neplatí (refresh odmítnut)")
            status = payload.get("status")
            if status == STATUS_REDIRECT:
                domain = self._redirect_domain(payload)
                continue
            if status in (STATUS_TOKEN_REVOKED, STATUS_TOKEN_SOURCE_INVALID):
                raise AuthInvalid("přihlášení neplatí (status {})".format(status), status)
            if status != STATUS_OK:
                raise self._status_error(payload)
            data = payload.get("data") or {}
            token = data.get("workspace_token")
            new_refresh = data.get("refresh_token")
            if not token or not new_refresh:
                raise PlaudError("odpověď refresh neobsahuje tokeny")
            now = self.now()
            wt_expires_at = to_epoch_s(data.get("wt_expires_at"), data.get("expires_in"), now)
            if not wt_expires_at or wt_expires_at <= now:
                # Clock skew must not make every call spend another refresh token.
                wt_expires_at = now + float(data.get("expires_in") or 3600)
            fresh = dict(session)
            fresh.update(
                {
                    "api_domain": domain,
                    "workspace_token": re.sub(r"(?i)^bearer\s+", "", token),
                    "wt_expires_at": wt_expires_at,
                    "refresh_token": re.sub(r"(?i)^bearer\s+", "", new_refresh),
                    "refresh_expires_at": to_epoch_s(
                        data.get("refresh_expires_at"), data.get("refresh_expires_in"), now
                    )
                    or session.get("refresh_expires_at"),
                    "refreshed_at": now,
                }
            )
            # Persist before anything else: the old refresh token is now spent.
            self.store.save(fresh)
            return fresh
        raise PlaudError("příliš mnoho přesměrování domény")

    def _redirect_domain(self, payload):
        domains = (payload.get("data") or {}).get("domains") or {}
        return validate_api_domain(domains.get("api", ""))

    def login(self, ws_id, refresh_token):
        """Store a refresh token from the browser and mint the first workspace token."""
        with self.store.locked():
            seed = {
                "ws_id": ws_id,
                "api_domain": API_GLOBAL,
                "refresh_token": refresh_token,
                "refresh_expires_at": None,
                "workspace_token": "",
                "wt_expires_at": 0,
            }
            return self._do_refresh(seed)

    def session(self):
        with self.store.locked():
            s = self.store.load()
            if not s or not s.get("refresh_token"):
                raise AuthInvalid("chybí session, spusť login")
            if (s.get("wt_expires_at") or 0) - self.now() > TOKEN_MIN_REMAINING_S and s.get(
                "workspace_token"
            ):
                return s
            return self._do_refresh(s)

    def _refresh_after_reject(self, rejected_token):
        """Refresh once, unless another process already rotated the pair."""
        with self.store.locked():
            s = self.store.load()
            if not s:
                raise AuthInvalid("chybí session, spusť login")
            if s.get("workspace_token") != rejected_token and (
                (s.get("wt_expires_at") or 0) > self.now()
            ):
                return s
            return self._do_refresh(s)

    # -- API

    def call(self, method, path, params=None, body=None):
        """Call a v4 endpoint and return `data`; raises on any non-zero status."""
        s = self.session()
        refreshed = False
        redirects = 0
        while True:
            code, payload = self._send(
                method, s["api_domain"] + path, s["workspace_token"], params=params, body=body
            )
            status = None if payload is None else payload.get("status")
            if code == 401 or status == STATUS_TOKEN_REVOKED:
                if refreshed:
                    raise AuthInvalid("přihlášení neplatí ani po obnově tokenu")
                s = self._refresh_after_reject(s["workspace_token"])
                refreshed = True
                continue
            if status == STATUS_REDIRECT:
                redirects += 1
                if redirects > 2:
                    raise PlaudError("příliš mnoho přesměrování domény")
                domain = self._redirect_domain(payload)
                with self.store.locked():
                    current = self.store.load() or s
                    current["api_domain"] = domain
                    self.store.save(current)
                s = dict(s, api_domain=domain)
                continue
            if status != STATUS_OK:
                raise self._status_error(payload)
            return payload.get("data")

    def list_all(self, path):
        """Follow next_cursor to the end; returns only a complete list."""
        items, cursor, seen = [], "", set()
        for _ in range(MAX_PAGES):
            params = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = self.call("GET", path, params=params) or {}
            page = data.get("items")
            if not isinstance(page, list):
                raise PlaudError("seznam neobsahuje items")
            items.extend(page)
            cursor = data.get("next_cursor") or ""
            if not cursor:
                return items
            if cursor in seen:
                raise PlaudError("stránkování se zacyklilo")
            seen.add(cursor)
        raise PlaudError("příliš mnoho stránek seznamu")

    def recordings(self):
        return self.list_all("/file-app/v4/recordings/all")

    def folders(self):
        return self.list_all("/file-app/v4/folders/children")

    def detail(self, file_id):
        if not re.match(r"^[A-Za-z0-9_-]+$", file_id):
            raise PlaudError("neplatné file_id")
        return self.call("GET", "/file-app/v4/files/detail/" + file_id) or {}

    def download_text(self, obj):
        """Fetch a detail object's presigned content (never logs the URL)."""
        url = obj.get("content_url") or ""
        if urlsplit(url).scheme != "https":
            raise PlaudError("obsah {} nemá https URL".format(obj.get("object_type")))
        session = self.content_session_factory()
        try:
            resp = session.get(url, timeout=60, allow_redirects=False)
        except requests.RequestException as e:
            raise PlaudError("stažení obsahu selhalo ({})".format(type(e).__name__)) from None
        finally:
            close = getattr(session, "close", None)
            if close:
                close()
        if resp.status_code != 200:
            raise PlaudError("stažení obsahu selhalo (HTTP {})".format(resp.status_code))
        raw = resp.content
        sizes = {len(raw)}
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
            sizes.add(len(raw))
        expected = obj.get("object_size") or 0
        header_len = (getattr(resp, "headers", None) or {}).get("Content-Length")
        if header_len and str(header_len).isdigit():
            sizes.add(int(header_len))
        if expected and expected not in sizes:
            raise PlaudError("velikost obsahu nesouhlasí s object_size")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise PlaudError("obsah není UTF-8 text") from None
