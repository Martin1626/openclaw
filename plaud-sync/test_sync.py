import json
from pathlib import Path

import pytest

import plaud_sync
from conftest import FakeHttp, fixture_json, FIXTURES
from plaud_api import PlaudError

LIST = "/file-app/v4/recordings/all"
DETAIL_A = "/file-app/v4/files/detail/of_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
DETAIL_B = "/file-app/v4/files/detail/f_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
HEX_A = "a" * 32
HEX_B = "b" * 32
TITLE_A = "11-26 Projekt X: porada"


def blobs():
    return {
        "transcript": (FIXTURES / "transcript_a.json").read_bytes(),
        "summary": (FIXTURES / "summary_a.md").read_bytes(),
        "outline": (FIXTURES / "outline_a.json").read_bytes(),
    }


def http_full():
    http = FakeHttp()
    http.add("GET", LIST, fixture_json("recordings_page1.json"), fixture_json("recordings_page2.json"))
    http.add("GET", DETAIL_A, fixture_json("detail_a.json"))
    detail_b = {"status": 0, "data": {"meta": {}, "objects": []}}
    http.add("GET", DETAIL_B, detail_b)
    return http


@pytest.fixture(autouse=True)
def no_enrichment(monkeypatch):
    calls = []
    monkeypatch.setattr(plaud_sync, "run_link_enrichment", lambda vault_dir, paths: calls.append(list(paths)))
    return calls


@pytest.fixture
def vault(tmp_path):
    v = tmp_path / "vault"
    v.mkdir()
    (v / "projects.json").write_text(json.dumps({"Projekt X": "projekt-x"}), encoding="utf-8")
    return v


def seed(vault, entries):
    """Existing notes + v3-format state (bare 32hex keys)."""
    files = {}
    for key, rel, folder, version, body in entries:
        p = vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
        files[key] = {"folder": folder, "filepath": str(p), "file_version": version}
    (vault / ".plaud-state.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    return files


def note(plaud_id, my_notes="", transcript="**X** (00:00:00)\nstarý přepis"):
    return (
        "---\nplaud_id: {}\n---\n\n# t\n\n## Moje poznámky\n\n{}\n\n## Osnova\n\n- **00:00:00** bod\n\n"
        "## Přepis\n\n{}\n".format(plaud_id, my_notes, transcript)
    )


def md_files(vault):
    return sorted(p for p in vault.rglob("*.md"))


# --- regression: incident 2026-11-26 ----------------------------------------------


@pytest.mark.parametrize(
    "list_response",
    [
        fixture_json("v3_migrated.json"),
        {"status": -1, "msg": "invalid request"},
        {"status": 0, "data": {}},
    ],
)
def test_error_listing_never_touches_vault(make_client, vault, list_response):
    seed(vault, [(HEX_A, "Projekty/a.md", "Projekty", 1, note(HEX_A, "moje"))])
    before = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
    client = make_client(FakeHttp({("GET", LIST): [list_response]}))
    with pytest.raises(PlaudError):
        plaud_sync.sync(client, vault, pause_s=0)
    after = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
    assert after == before


def test_recording_missing_from_list_is_kept_and_marked(make_client, vault):
    seed(vault, [("c" * 32, "c.md", "", 5, note("c" * 32))])
    client = make_client(http_full(), blobs=blobs())
    counts = plaud_sync.sync(client, vault, pause_s=0)
    assert (vault / "c.md").exists()
    state = json.loads((vault / ".plaud-state.json").read_text(encoding="utf-8"))["files"]
    assert state["c" * 32]["missing_since"]
    assert counts["missing"] == 1


# --- normal flow ---------------------------------------------------------------------


def test_new_recordings_are_written_with_v4_content(make_client, vault):
    client = make_client(http_full(), blobs=blobs())
    counts = plaud_sync.sync(client, vault, pause_s=0)
    assert counts["NEW"] == 2 and counts["written"] == 2
    a = vault / "Projekty" / "2026-11-26_0900-plaud-11-26-projekt-x-porada.md"
    text = a.read_text(encoding="utf-8")
    assert "plaud_id: " + HEX_A in text
    assert "  - projekt-x" in text
    assert "Délka: 1h 2m" in text and "Složka: Projekty" in text
    assert "## Informace o schůzce\n\nPorada k projektu X." in text
    assert "## Další kroky" in text
    assert "**Řečník 1** (00:00:00)\nDobrý den, začneme." in text
    # unfiled recording (system folder "Recordings") goes to the vault root
    assert len(list(vault.glob("*-plaud-*.md"))) == 1
    state = json.loads((vault / ".plaud-state.json").read_text(encoding="utf-8"))["files"]
    assert set(state) == {HEX_A, HEX_B}
    assert state[HEX_A]["file_id"].startswith("of_")


def test_legacy_v3_state_matches_prefixed_v4_ids(make_client, vault):
    item = fixture_json("recordings_page1.json")["data"]["items"][0]
    path = plaud_sync.expected_path(vault, item, HEX_A)
    rel = path.relative_to(vault)
    seed(vault, [(HEX_A, str(rel), "Projekty", item["version_ms"], note(HEX_A))])
    http = FakeHttp({("GET", LIST): [{"status": 0, "data": {"items": [item], "next_cursor": ""}}]})
    counts = plaud_sync.sync(make_client(http), vault, pause_s=0)
    assert counts["SAME"] == 1 and counts["path_diff"] == 0 and counts["written"] == 0


def test_update_with_rename_keeps_my_notes_from_old_path(make_client, vault):
    seed(vault, [(HEX_A, "Stara/old-name.md", "Stara", 1, note(HEX_A, "Moje ruční poznámka"))])
    client = make_client(http_full(), blobs=blobs())
    plaud_sync.sync(client, vault, pause_s=0)
    new = vault / "Projekty" / "2026-11-26_0900-plaud-11-26-projekt-x-porada.md"
    assert "Moje ruční poznámka" in new.read_text(encoding="utf-8")
    assert "- **00:00:04** Shrnutí úkolů" in new.read_text(encoding="utf-8")  # fresh v4 outline
    assert not (vault / "Stara" / "old-name.md").exists()


def test_failed_content_download_leaves_note_untouched(make_client, vault):
    seed(vault, [(HEX_A, "Projekty/a.md", "Projekty", 1, note(HEX_A, "moje"))])
    original = (vault / "Projekty" / "a.md").read_bytes()
    client = make_client(http_full(), blobs={})  # S3 answers 403
    counts = plaud_sync.sync(client, vault, pause_s=0)
    assert (vault / "Projekty" / "a.md").read_bytes() == original
    assert counts["errors"] >= 1
    state = json.loads((vault / ".plaud-state.json").read_text(encoding="utf-8"))["files"]
    assert state[HEX_A]["file_version"] == 1  # retried next run


def test_note_without_outline_object_keeps_existing_outline(make_client, vault):
    seed(vault, [(HEX_B, "b.md", "", 1, note(HEX_B, transcript=""))])
    plaud_sync.sync(make_client(http_full(), blobs=blobs()), vault, pause_s=0)
    [new] = vault.glob("*-plaud-*.md")  # renamed to the v4 title, old b.md replaced
    text = new.read_text(encoding="utf-8")
    assert not (vault / "b.md").exists()
    assert "Zdroj: Plaud" in text  # note was really rewritten from v4
    assert "## Osnova\n\n- **00:00:00** bod" in text


def test_detail_without_transcript_does_not_drop_existing_transcript(make_client, vault):
    seed(vault, [(HEX_B, "b.md", "", 1, note(HEX_B, "", "**X** (00:00:01)\npůvodní"))])
    client = make_client(http_full(), blobs=blobs())
    plaud_sync.sync(client, vault, pause_s=0)
    assert "původní" in (vault / "b.md").read_text(encoding="utf-8")


def test_same_minute_same_title_does_not_overwrite_other_recording(make_client, vault):
    item = fixture_json("recordings_page1.json")["data"]["items"][0]
    path = plaud_sync.expected_path(vault, item, HEX_A)
    path.parent.mkdir(parents=True)
    path.write_text(note("d" * 32, "cizí"), encoding="utf-8")
    plaud_sync.sync(make_client(http_full(), blobs=blobs()), vault, pause_s=0)
    assert "cizí" in path.read_text(encoding="utf-8")
    assert path.with_name(path.stem + "-" + HEX_A[-6:] + ".md").exists()


def test_dry_run_writes_nothing(make_client, vault):
    seed(vault, [("c" * 32, "c.md", "", 5, note("c" * 32))])
    before = {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()}
    counts = plaud_sync.sync(make_client(http_full(), blobs=blobs()), vault, dry_run=True, pause_s=0)
    assert counts["NEW"] == 2 and counts["missing"] == 1
    assert {p: p.read_bytes() for p in vault.rglob("*") if p.is_file()} == before


def test_logs_contain_no_titles_paths_or_secrets(make_client, vault, capsys):
    plaud_sync.sync(make_client(http_full(), blobs=blobs()), vault, pause_s=0)
    out = capsys.readouterr()
    text = out.out + out.err
    assert TITLE_A not in text and "projekt-x-porada" not in text and "Projekty" not in text
    assert "eyJ" not in text and "amazonaws" not in text


def test_detail_limit_per_run(make_client, vault):
    counts = plaud_sync.sync(make_client(http_full(), blobs=blobs()), vault, max_details=1, pause_s=0)
    assert counts["written"] == 1


# --- reminder --------------------------------------------------------------------------


def test_reminder_thresholds_send_once_each(store, tmp_path):
    from conftest import NOW, valid_session

    sent = []
    rfile = tmp_path / "reminder.json"
    store.save(valid_session(login_expires_at=NOW + 1.5 * 86400))
    send = lambda text: sent.append(text) or True  # noqa: E731
    assert plaud_sync.maybe_remind(store, NOW, False, send=send, reminder_file=rfile)
    assert not plaud_sync.maybe_remind(store, NOW + 60, False, send=send, reminder_file=rfile)
    assert plaud_sync.maybe_remind(store, NOW + 0.6 * 86400, False, send=send, reminder_file=rfile)
    assert len(sent) == 2
    assert "zbývá 1 d" in sent[0] and "web.plaud.ai" in sent[0]
    assert plaud_sync.login_cmd() in sent[0] and "pld_urt" in sent[0]
    assert "\\" not in sent[0]  # Telegram Markdown would eat backslashes
    assert "eyJ" not in sent[0] and "ws_fixture" not in sent[0]


def test_invalid_login_reminds_once_per_day(store, tmp_path):
    from conftest import NOW

    sent = []
    rfile = tmp_path / "reminder.json"
    send = lambda text: sent.append(text) or True  # noqa: E731
    assert plaud_sync.maybe_remind(store, NOW, True, send=send, reminder_file=rfile)
    assert not plaud_sync.maybe_remind(store, NOW + 600, True, send=send, reminder_file=rfile)
    assert plaud_sync.maybe_remind(store, NOW + 86400, True, send=send, reminder_file=rfile)
    assert "NEPLATÍ" in sent[0]


def test_failed_send_is_retried_next_run(store, tmp_path):
    from conftest import NOW

    rfile = tmp_path / "reminder.json"
    assert not plaud_sync.maybe_remind(store, NOW, True, send=lambda t: False, reminder_file=rfile)
    assert plaud_sync.maybe_remind(store, NOW, True, send=lambda t: True, reminder_file=rfile)


def test_login_cmd_takes_server_address_from_local_file(tmp_path):
    f = tmp_path / "login-ssh.txt"
    assert plaud_sync.login_cmd(f).endswith("<server>")
    f.write_text("-p 2200 deploy@example.invalid\n", encoding="utf-8")
    assert plaud_sync.login_cmd(f).endswith("id_ed25519_plaud_login -p 2200 deploy@example.invalid")


def test_persistent_failure_alerts_once_a_day_after_three_hours(tmp_path):
    from conftest import NOW

    sent, f = [], tmp_path / "alert.json"
    send = lambda text: sent.append(text) or True  # noqa: E731
    err = PlaudError("Plaud vrátil status -1 (invalid request) eyJabc.eyJdef.sig")
    assert not plaud_sync.track_failure(err, NOW, send=send, alert_file=f)
    assert not plaud_sync.track_failure(err, NOW + 2 * 3600, send=send, alert_file=f)
    assert plaud_sync.track_failure(err, NOW + 3 * 3600, send=send, alert_file=f)
    assert not plaud_sync.track_failure(err, NOW + 4 * 3600, send=send, alert_file=f)
    assert len(sent) == 1 and "nefunguje" in sent[0] and "eyJ" not in sent[0]


def test_successful_run_clears_failure_streak(tmp_path):
    from conftest import NOW

    sent, f = [], tmp_path / "alert.json"
    send = lambda text: sent.append(text) or True  # noqa: E731
    plaud_sync.track_failure(PlaudError("x"), NOW, send=send, alert_file=f)
    plaud_sync.track_failure(None, NOW + 3600, send=send, alert_file=f)
    assert not plaud_sync.track_failure(PlaudError("x"), NOW + 4 * 3600, send=send, alert_file=f)
    assert sent == []
