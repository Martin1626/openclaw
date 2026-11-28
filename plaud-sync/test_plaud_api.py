import gzip
import json
import os
import threading

import pytest

from conftest import (
    NEW_URT,
    NOW,
    OLD_URT,
    FakeContentSession,
    FakeHttp,
    FakeResponse,
    exchange_ok,
    fixture_json,
    valid_session,
)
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
USER_REFRESH = "/auth/refresh-user-token"
WS_TOKEN = "/user-app/auth/workspace/token/ws_fixture0001"
NEW_WT = fixture_json("refresh_ok.json")["data"]["workspace_token"]


def posts(http, path=None):
    return [c for c in http.calls if c["method"] == "POST" and (path is None or c["path"] == path)]


# --- body status -----------------------------------------------------------------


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
    assert "Cookie" not in h
    assert http.calls[0]["allow_redirects"] is False


def test_pagination_cycle_is_an_error(make_client):
    page = {"status": 0, "data": {"items": [], "next_cursor": "same"}}
    http = FakeHttp({("GET", LIST): [page, page, page]})
    with pytest.raises(PlaudError):
        make_client(http).recordings()


# --- workspace refresh ------------------------------------------------------------


@pytest.mark.parametrize("reject", [FakeResponse(401), fixture_json("token_revoked.json")])
def test_rejected_token_refreshes_workspace_pair_and_persists_it(make_client, store, reject):
    http = FakeHttp()
    http.add("GET", LIST, reject, fixture_json("recordings_page2.json"))
    http.add("POST", REFRESH, fixture_json("refresh_ok.json"))
    assert len(make_client(http).recordings()) == 1
    saved = store.load()
    new = fixture_json("refresh_ok.json")["data"]
    assert saved["ws_refresh_token"] == new["refresh_token"]
    assert saved["workspace_token"] == new["workspace_token"]
    assert saved["user_refresh_token"] == OLD_URT  # no exchange needed
    call = posts(http, REFRESH)[0]
    assert call["headers"]["Authorization"] == "Bearer " + valid_session()["ws_refresh_token"]
    assert call["json"] == {}
    assert not posts(http, USER_REFRESH)


def test_expired_workspace_token_refreshes_before_call(make_client):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("refresh_ok.json"))
    http.add("GET", LIST, fixture_json("recordings_page2.json"))
    make_client(http, session=valid_session(wt_expires_at=NOW + 60)).recordings()
    assert http.calls[0]["path"] == REFRESH
    assert http.calls[1]["headers"]["Authorization"] == "Bearer " + NEW_WT


# --- re-exchange via pld_urt (incident 2026-11-28: -420 after 24 h) ------------------


def test_refresh_420_triggers_reexchange_and_rotates_urt(make_client, store):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("reexchange_required.json"))
    http.add("POST", USER_REFRESH, exchange_ok(urt_expires=NOW + 25 * 86400))
    http.add("POST", WS_TOKEN, fixture_json("refresh_ok.json"))
    http.add("GET", LIST, fixture_json("recordings_page2.json"))
    assert len(make_client(http, session=valid_session(wt_expires_at=0)).recordings()) == 1

    user_call = posts(http, USER_REFRESH)[0]
    assert user_call["headers"]["Cookie"] == "pld_urt=" + OLD_URT
    assert "Authorization" not in user_call["headers"]
    assert user_call["json"] == {}
    ws_call = posts(http, WS_TOKEN)[0]
    assert ws_call["headers"]["Cookie"] == "pld_ut=fixture-user-token-24h; pld_vtag=fixture-vtag"
    assert "Authorization" not in ws_call["headers"]
    assert http.calls[-1]["headers"]["Authorization"] == "Bearer " + NEW_WT

    saved = store.load()
    assert saved["user_refresh_token"] == NEW_URT
    assert saved["login_expires_at"] == NOW + 25 * 86400
    assert saved["workspace_token"] == NEW_WT


def test_data_call_420_goes_straight_to_exchange(make_client):
    http = FakeHttp()
    http.add("GET", LIST, fixture_json("reexchange_required.json"), fixture_json("recordings_page2.json"))
    http.add("POST", USER_REFRESH, exchange_ok())
    http.add("POST", WS_TOKEN, fixture_json("refresh_ok.json"))
    make_client(http).recordings()
    assert not posts(http, REFRESH)
    assert len(posts(http, USER_REFRESH)) == 1


def test_419_tries_refresh_then_exchange(make_client):
    http = FakeHttp()
    http.add("GET", LIST, fixture_json("token_revoked.json"), fixture_json("recordings_page2.json"))
    http.add("POST", REFRESH, fixture_json("token_revoked.json"))
    http.add("POST", USER_REFRESH, exchange_ok())
    http.add("POST", WS_TOKEN, fixture_json("refresh_ok.json"))
    make_client(http).recordings()
    assert [c["path"] for c in posts(http)] == [REFRESH, USER_REFRESH, WS_TOKEN]


def test_rejected_urt_reports_invalid_login(make_client, store):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("reexchange_required.json"))
    http.add("POST", USER_REFRESH, FakeResponse(401))
    with pytest.raises(AuthInvalid):
        make_client(http, session=valid_session(wt_expires_at=0)).recordings()
    assert store.load()["user_refresh_token"] == OLD_URT
    assert not posts(http, WS_TOKEN)


def test_exchange_without_cookies_is_an_error_and_keeps_urt(make_client, store):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("reexchange_required.json"))
    http.add("POST", USER_REFRESH, {"status": 0})
    with pytest.raises(PlaudError):
        make_client(http, session=valid_session(wt_expires_at=0)).recordings()
    assert store.load()["user_refresh_token"] == OLD_URT


def test_rotated_urt_is_saved_even_when_workspace_token_step_fails(make_client, store):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("reexchange_required.json"))
    http.add("POST", USER_REFRESH, exchange_ok())
    http.add("POST", WS_TOKEN, {"status": -1, "msg": "invalid request"})
    with pytest.raises(AuthInvalid):
        make_client(http, session=valid_session(wt_expires_at=0)).recordings()
    assert store.load()["user_refresh_token"] == NEW_URT  # old one is spent


def test_unexpected_workspace_token_shape_names_keys_only(make_client):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("reexchange_required.json"))
    http.add("POST", USER_REFRESH, exchange_ok())
    http.add("POST", WS_TOKEN, {"status": 0, "data": {"token": "secret-value"}})
    with pytest.raises(PlaudError) as e:
        make_client(http, session=valid_session(wt_expires_at=0)).recordings()
    assert "token" in str(e.value) and "secret-value" not in str(e.value)


def test_expired_login_does_not_call_exchange(make_client):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("reexchange_required.json"))
    with pytest.raises(AuthInvalid):
        make_client(http, session=valid_session(wt_expires_at=0, login_expires_at=NOW - 1)).recordings()
    assert not posts(http, USER_REFRESH)


def test_second_rejection_reports_invalid_login(make_client):
    http = FakeHttp()
    http.add("GET", LIST, FakeResponse(401))
    http.add("POST", REFRESH, fixture_json("refresh_ok.json"))
    with pytest.raises(AuthInvalid):
        make_client(http).recordings()
    assert len(posts(http)) == 1


# --- concurrency -------------------------------------------------------------------


def test_renewal_is_skipped_when_another_process_already_rotated(make_client, store):
    """A rejected old token must not spend the (already rotated) refresh token again."""
    http = FakeHttp()
    http.add("GET", LIST, FakeResponse(401), fixture_json("recordings_page2.json"))
    client = make_client(http)
    rotated = valid_session(workspace_token="eyJ0ZXN0Ijoib3RoZXIifQ.eyJ4IjoxfQ.c2ln", user_refresh_token=NEW_URT)
    orig_session = client.session

    def session_then_rotate():
        s = orig_session()
        store.save(rotated)  # another process rotates between our read and the 401
        return s

    client.session = session_then_rotate
    client.recordings()
    assert not posts(http)
    assert http.calls[-1]["headers"]["Authorization"] == "Bearer " + rotated["workspace_token"]


def test_concurrent_exchange_uses_urt_once(make_client, store):
    http = FakeHttp()
    http.add("POST", REFRESH, fixture_json("reexchange_required.json"))
    http.add("POST", USER_REFRESH, exchange_ok())
    http.add("POST", WS_TOKEN, fixture_json("refresh_ok.json"))
    make_client(http, session=valid_session(wt_expires_at=0))
    clients = [PlaudClient(store, http=http, now=lambda: NOW) for _ in range(4)]
    threads = [threading.Thread(target=c.session) for c in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(posts(http, USER_REFRESH)) == 1


# --- redirects -----------------------------------------------------------------------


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


# --- login ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, ws",
    [
        (OLD_URT + "\r\n", None),
        ("﻿pld_urt=" + OLD_URT + "; Path=/auth/refresh-user-token", None),
        (json.dumps({"ws": "ws_fixture0001", "urt": OLD_URT}), "ws_fixture0001"),
    ],
)
def test_login_input_formats(raw, ws):
    assert parse_login_input(raw) == (ws, OLD_URT)


@pytest.mark.parametrize("raw", ["", "short", "has space inside the value 12345", '{"ws": "x", "urt": "' + OLD_URT + '"}'])
def test_login_input_is_validated_without_echo(raw):
    with pytest.raises(PlaudError) as e:
        parse_login_input(raw)
    assert "space inside" not in str(e.value)


def test_login_keeps_ws_from_existing_session_and_mints_pair(make_client, store):
    http = FakeHttp()
    http.add("POST", USER_REFRESH, exchange_ok(urt_expires=NOW + 30 * 86400))
    http.add("POST", WS_TOKEN, fixture_json("refresh_ok.json"))
    client = make_client(http, session=valid_session(user_refresh_token="dead-old-urt-value-000000", wt_expires_at=0))
    s = client.login(None, OLD_URT)
    assert posts(http, USER_REFRESH)[0]["headers"]["Cookie"] == "pld_urt=" + OLD_URT
    assert s["ws_id"] == "ws_fixture0001"
    assert s["login_expires_at"] == NOW + 30 * 86400
    assert store.load()["user_refresh_token"] == NEW_URT
    if os.name == "posix":
        assert (os.stat(store.path).st_mode & 0o777) == 0o600


def test_first_login_without_ws_is_refused(make_client):
    with pytest.raises(AuthInvalid):
        make_client(FakeHttp(), session=False).login(None, OLD_URT)


# --- misc ----------------------------------------------------------------------------


def test_epoch_parsing():
    assert to_epoch_s(1797000000) == 1797000000
    assert to_epoch_s(1797000000000) == 1797000000
    assert to_epoch_s("2026-12-26T00:00:00Z") == pytest.approx(1798243200)
    assert to_epoch_s(None, 86400, now=100) == 86500


def test_download_uses_fresh_session_without_auth_and_no_redirects(make_client):
    FakeContentSession.instances.clear()
    client = make_client(FakeHttp(), blobs={"transcript": gzip.compress(b"[]")})
    obj = fixture_json("detail_a.json")["data"]["objects"][1]
    assert client.download_text(obj) == "[]"
    assert FakeContentSession.instances[-1].requests[0]["allow_redirects"] is False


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
