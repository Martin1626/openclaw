import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from plaud_api import PlaudClient, SessionStore  # noqa: E402

FIXTURES = HERE / "fixtures"
NOW = 1795700000.0  # fixed clock (2026-11)


def fixture_json(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, status_code=200, payload=None, content=b"", headers=None):
        self.status_code = status_code
        self._payload = payload
        self.content = content
        self.headers = headers or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeHttp:
    """Routes keyed by (METHOD, path); each value is a list of responses consumed in order."""

    def __init__(self, routes=None):
        self.routes = {k: list(v) for k, v in (routes or {}).items()}
        self.calls = []

    def add(self, method, path, *responses):
        self.routes.setdefault((method, path), []).extend(responses)

    def request(self, method, url, headers=None, params=None, json=None, timeout=None, allow_redirects=True):
        parts = urlsplit(url)
        self.calls.append(
            {"method": method, "host": parts.hostname, "path": parts.path, "headers": dict(headers or {}),
             "params": dict(params or {}), "json": json, "allow_redirects": allow_redirects}
        )
        queue = self.routes.get((method, parts.path))
        if not queue:
            raise AssertionError("unexpected call {} {}".format(method, parts.path))
        resp = queue.pop(0) if len(queue) > 1 else queue[0]
        return resp if isinstance(resp, FakeResponse) else FakeResponse(200, resp)


class FakeContentSession:
    """Presigned S3 download stand-in; records headers of each GET."""

    instances = []

    def __init__(self, blobs):
        self.blobs = blobs
        self.requests = []
        FakeContentSession.instances.append(self)

    def get(self, url, timeout=None, allow_redirects=True):
        self.requests.append({"url": url, "allow_redirects": allow_redirects, "has_auth": False})
        key = urlsplit(url).path.strip("/")
        if key not in self.blobs:
            return FakeResponse(403)
        return FakeResponse(200, content=self.blobs[key])

    def close(self):
        pass


def valid_session(**over):
    s = {
        "ws_id": "ws_fixture0001",
        "api_domain": "https://api-euc1.plaud.ai",
        "refresh_token": "eyJ0ZXN0Ijoib2xkLXJlZnJlc2gifQ.eyJmYWtlIjoib2xkIn0.c2lnLW9sZA",
        "refresh_expires_at": NOW + 20 * 86400,
        "workspace_token": "eyJ0ZXN0Ijoib2xkLXdzIn0.eyJmYWtlIjoib2xkd3MifQ.c2lnLW93",
        "wt_expires_at": NOW + 3600,
    }
    s.update(over)
    return s


@pytest.fixture
def store(tmp_path):
    return SessionStore(tmp_path / "session.json")


@pytest.fixture
def make_client(store):
    def _make(http, blobs=None, session=None):
        if session is not False:
            store.save(session or valid_session())
        return PlaudClient(
            store,
            http=http,
            content_session_factory=lambda: FakeContentSession(blobs or {}),
            now=lambda: NOW,
        )

    return _make
