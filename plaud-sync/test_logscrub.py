from logscrub import scrub

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaXh0dXJlIn0.c2lnbmF0dXJl"


def test_jwt_is_masked_anywhere():
    assert JWT not in scrub("chyba s tokenem " + JWT + " konec")


def test_token_keys_are_masked_in_json_and_kv():
    line = '{"refresh_token": "abc123", "workspace_token":"def456", "access_token": "ghi", "token": "x1"}'
    out = scrub(line)
    for secret in ("abc123", "def456", "ghi", "x1"):
        assert secret not in out
    assert "refresh_token" in out  # key names stay readable
    assert "abc" not in scrub("refreshToken=abc")


def test_bearer_ws_id_and_presigned_url_are_masked():
    out = scrub(
        "Authorization: Bearer opaque-value ws_Ab12cd "
        "https://b.s3-accelerate.amazonaws.com/o?X-Amz-Signature=deadbeef"
    )
    assert "opaque-value" not in out
    assert "ws_Ab12cd" not in out
    assert "deadbeef" not in out and "amazonaws" not in out


def test_plaud_cookies_and_session_keys_are_masked():
    out = scrub('Cookie: pld_urt=abc123def; pld_ut=ut-value {"user_refresh_token": "u1", "ws_refresh_token": "w1"}')
    for secret in ("abc123def", "ut-value", '"u1"', '"w1"'):
        assert secret not in out
