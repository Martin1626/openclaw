import gzip
import json
import os
import threading

import pytest

from conftest import NOW, FakeContentSession, FakeHttp, FakeResponse, fixture_json, valid_session
from plaud_api import (
    AuthInvalid,
    PlaudClient,
    PlaudError,
    parse_login_input,
    to_epoch_s,
    validate_api_domain,
)

LIST = "/file-app/v4/recordings/all"
REFRESH = "/user-app/auth/workspace/refresh/ws_fixture0001"


def test_v3_migrated_error_raises_instead_of_empty_list(make_client):
    http = FakeHttp({("GET", LIST): [fixture_json("v3_migrated.json")]})
    with pytest.raises(PlaudError) as e:
        make_client(http).recordings()
    assert e.value.status == -1800907


def test_body_without_status_is_an_error(make_client):
    http = FakeHttp({("GET", LIST): [{"data": {"items": [], "next_cursor": ""}}]})
    with pytest.raises(PlaudError):
        make_client(http).recordings()


def test_pagination_follows_cursor_and_sends_v4_headers(make_client):
    http = FakeHttp({("GET", LIST): [fixture_json("recordings_page1.json"), fixture_json("recordings_page2.json")]})
    items = make_client(http).recordings()
    assert [i["file_id"][:3] for i in items] == ["of_", "f_b"]
    assert http.calls[1]["params"] == {"limit": 100, "cursor": "cursor-2"}
    h = http.calls[0]["headers"]
    assert h["Authorization"].startswith("Bearer eyJ")
    assert h["app-platform"] == "web" and h["edit-from"] == "web"
    assert http.calls[0]["allow_redirects"] is False


def test_pagination_cycle_is_an_error(make_client):
    page = {"status": 0, "data": {"items": [], "next_cursor": "same"}}
    http = FakeHttp({("GET", LIST): [page, page, page]})
    with pytest.raises(PlaudError):
        make_client(http).recordings()


@pytest.mark.parametrize("reject", [FakeResponse(401), fixture_json("token_revoked.json")])
def test_rejected_token_refreshes_once_and_persists_rotated_pair(make_client, store, reject):
    http = FakeHttp()
    http.add("GET", LIST, reject, fixture_json("recordings_page2.json"))
    http.add("POST", REFRESH, fixture_json("refresh_ok.json"))
    items = make_client(http).recordings()
    assert len(items) == 1
    saved = store.load()
    new = fixture_json("refresh_ok.json")["data"]
    assert saved["refresh_token"] == new["refresh_token"]
    assert saved["workspace_token"] == new["workspace_token"]
    assert saved["refresh_expires_at"] == new["refresh_expires_at"]
    refresh_call = [c for c in http.calls if c["method"] == "POST"][0]
    assert refresh_call["headers"]["Authorization"] == "Bearer " + valid_session()["refresh_token"]
    assert refresh_call["json"] == {}


def test_second_rejection_reports_invalid_login(make_client):
    http = FakeHttp()
    http.add("GET", LIST, FakeResponse(401))
    http.add("POST", REFRESH, fixture_json("refresh_ok.json"))
    with pytest.raises(AuthInvalid):
        make_client(http).recordings()
    assert sum(1 for c in http.calls if c["method"] == "POST") == 1


def test_expired_workspace_token_refreshes_before_call(make_client, store):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("refresh_ok.json"))
    http.add("GET", LIST, fixture_json("recordings_page2.json"))
    make_client(http, session=valid_session(wt_expires_at=NOW + 60)).recordings()
    assert http.calls[0]["method"] == "POST"
    assert http.calls[1]["headers"]["Authorization"] == "Bearer " + fixture_json("refresh_ok.json")["data"]["workspace_token"]


def test_expired_login_does_not_call_refresh(make_client):
    http = FakeHttp()
    with pytest.raises(AuthInvalid):
        make_client(http, session=valid_session(wt_expires_at=0, refresh_expires_at=NOW - 1)).recordings()
    assert http.calls == []


def test_refresh_is_skipped_when_another_process_already_rotated(make_client, store):
    """A rejected old token must not spend the (already rotated) refresh token again."""
    http = FakeHttp()
    http.add("GET", LIST, FakeResponse(401), fixture_json("recordings_page2.json"))
    client = make_client(http)
    rotated = valid_session(workspace_token="eyJ0ZXN0Ijoib3RoZXIifQ.eyJ4IjoxfQ.c2ln", refresh_token="eyJyIjoib3RoZXIifQ.eyJ4IjoyfQ.c2ln")
    orig_session = client.session

    def session_then_rotate():
        s = orig_session()
        store.save(rotated)  # another process rotates between our read and the 401
        return s

    client.session = session_then_rotate
    client.recordings()
    assert not any(c["method"] == "POST" for c in http.calls)
    assert http.calls[-1]["headers"]["Authorization"] == "Bearer " + rotated["workspace_token"]


def test_concurrent_refresh_uses_refresh_token_once(make_client, store):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("refresh_ok.json"))
    make_client(http, session=valid_session(wt_expires_at=0))
    clients = [PlaudClient(store, http=http, now=lambda: NOW) for _ in range(4)]
    threads = [threading.Thread(target=c.session) for c in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for c in http.calls if c["method"] == "POST") == 1


def test_region_redirect_is_followed_and_stored(make_client, store):
    http = FakeHttp()
    http.add("GET", LIST, fixture_json("redirect_euc1.json"), fixture_json("recordings_page2.json"))
    make_client(http, session=valid_session(api_domain="https://api.plaud.ai")).recordings()
    assert [c["host"] for c in http.calls] == ["api.plaud.ai", "api-euc1.plaud.ai"]
    assert store.load()["api_domain"] == "https://api-euc1.plaud.ai"


@pytest.mark.parametrize(
    "url",
    ["http://api-euc1.plaud.ai", "https://evil.example", "https://plaud.ai.evil.example",
     "https://user@api.plaud.ai", "https://api.plaud.ai:8443", "https://notplaud.ai"],
)
def test_redirect_outside_plaud_https_is_rejected(url):
    with pytest.raises(PlaudError):
        validate_api_domain(url)


def test_redirect_inside_plaud_is_accepted():
    assert validate_api_domain("https://api-euc1.plaud.ai/") == "https://api-euc1.plaud.ai"
    assert validate_api_domain("https://plaud.ai") == "https://plaud.ai"


def test_login_parses_console_json_and_mints_session(make_client, store):
    raw = json.dumps({"ws": "ws_fixture0001", "refresh": "Bearer " + valid_session()["refresh_token"]}) + "\r\n"
    ws_id, refresh = parse_login_input("﻿" + raw)
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("redirect_euc1.json"), fixture_json("refresh_ok.json"))
    s = make_client(http, session=False).login(ws_id, refresh)
    assert s["api_domain"] == "https://api-euc1.plaud.ai"
    assert store.load()["refresh_token"] == fixture_json("refresh_ok.json")["data"]["refresh_token"]
    if os.name == "posix":
        assert (os.stat(store.path).st_mode & 0o777) == 0o600


@pytest.mark.parametrize("raw", ["", "not json", '{"ws": "x", "refresh": "y"}', '{"ws": "ws_ok", "refresh": "nope"}'])
def test_login_input_is_validated_without_echo(raw):
    with pytest.raises(PlaudError) as e:
        parse_login_input(raw)
    assert "nope" not in str(e.value)


def test_epoch_parsing():
    assert to_epoch_s(1797000000) == 1797000000
    assert to_epoch_s(1797000000000) == 1797000000
    assert to_epoch_s("2026-12-26T00:00:00Z") == pytest.approx(1798243200)
    assert to_epoch_s(None, 86400, now=100) == 86500


def test_download_uses_fresh_session_without_auth_and_no_redirects(make_client):
    FakeContentSession.instances.clear()
    blob = gzip.compress(b"[]")
    client = make_client(FakeHttp(), blobs={"transcript": blob})
    obj = fixture_json("detail_a.json")["data"]["objects"][1]
    assert client.download_text(obj) == "[]"
    req = FakeContentSession.instances[-1].requests[0]
    assert req["allow_redirects"] is False


def test_download_failure_does_not_leak_url(make_client):
    client = make_client(FakeHttp(), blobs={})
    obj = fixture_json("detail_a.json")["data"]["objects"][1]
    with pytest.raises(PlaudError) as e:
        client.download_text(obj)
    assert "amazonaws" not in str(e.value) and "X-Amz" not in str(e.value)


def test_download_rejects_size_mismatch(make_client):
    client = make_client(FakeHttp(), blobs={"audio": b"short"})
    with pytest.raises(PlaudError):
        client.download_text(fixture_json("detail_a.json")["data"]["objects"][0])
