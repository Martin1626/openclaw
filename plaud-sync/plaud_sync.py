#!/usr/bin/env python3
"""Plaud (API v4) -> Obsidian vault sync.

Commands:
  plaud_sync.py [sync] [--dry-run] [--max-details N]
  plaud_sync.py login     # reads the pld_urt cookie value from stdin
  plaud_sync.py status
  plaud_sync.py remind    # send the login reminder now (test)

Data-safety rules (incident 2026-11-26: an error answer read as "no recordings"
wiped 808 vault notes):
  * any Plaud error aborts the run before the vault is touched;
  * the sync never deletes a note. A recording missing from a complete listing
    is only marked `missing_since` in state (the v4 trash endpoint is unknown);
  * a note is rewritten only after all its content downloaded, written via
    temp file + rename, and "Moje poznámky" are read from the previous path.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from logscrub import log, scrub
from plaud_api import (
    AuthInvalid,
    PlaudClient,
    PlaudError,
    RateLimited,
    SessionStore,
    atomic_write_text,
    parse_login_input,
)

SCRIPT_DIR = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("PLAUD_VAULT_DIR", "/home/deploy/.openclaw-gw/workspace/vault/Inbox/Plaud"))
SESSION_FILE = Path(os.environ.get("PLAUD_SESSION_FILE", str(SCRIPT_DIR / "session.json")))
REMINDER_FILE = SCRIPT_DIR / "reminder-state.json"
ALERT_FILE = SCRIPT_DIR / "alert-state.json"
# A sync failing for this long (not a login problem) is reported on Telegram once a day.
ALERT_AFTER_S = 3 * 3600
RUN_LOCK_FILE = SCRIPT_DIR / "sync.lock"
OPENCLAW_CONFIG = Path(os.environ.get("OPENCLAW_CONFIG", "/home/deploy/.openclaw-gw/openclaw.json"))
LOCAL_TZ = ZoneInfo("Europe/Prague")
MAX_DETAILS_PER_RUN = 15
DETAIL_PAUSE_S = 2

ENRICH_CONTAINER = "openclaw-openclaw-gateway-1"
ENRICH_SCRIPT_IN_CONTAINER = "/home/node/.openclaw/workspace/scripts/plaud_link_enrich.py"
ENRICH_VAULT_IN_CONTAINER = "/home/node/.openclaw/workspace/vault/Inbox/Plaud"
ENRICH_TIMEOUT_SEC = 60

REMIND_DAYS = (5, 2, 1)
# The key is restricted in authorized_keys to `plaud_sync.py login` (forced command).
# The server address stays out of the public repo: `login-ssh.txt` next to the
# script holds the ssh arguments (e.g. `-p <port> deploy@<host>`).
LOGIN_SSH_FILE = SCRIPT_DIR / "login-ssh.txt"
# Forward slashes on purpose: Telegram Markdown eats "\." and Windows OpenSSH accepts "/".
LOGIN_CMD_PREFIX = "Get-Clipboard | ssh -i $HOME/.ssh/id_ed25519_plaud_login "

_HEX_ID_RE = re.compile(r"^(?:of_|f_)?([0-9a-f]{32})$")


# --- ids, state ------------------------------------------------------------------


def state_key(file_id):
    """v4 id = prefix + v3 32hex id; state keeps the bare hex (v3-compatible)."""
    m = _HEX_ID_RE.match(file_id or "")
    return m.group(1) if m else file_id


def short_id(file_id):
    return "…" + state_key(file_id)[-6:]


def load_state(state_file):
    if not state_file.exists():
        return {}
    data = json.loads(state_file.read_text(encoding="utf-8"))
    if "processed" in data and isinstance(data["processed"], list):
        return {fid: {"folder": "", "filepath": "", "file_version": 0} for fid in data["processed"]}
    return data.get("files", {})


def save_state(state_file, files_state):
    atomic_write_text(
        state_file,
        json.dumps(
            {"schema": 2, "files": files_state, "last_sync": datetime.now(timezone.utc).isoformat()},
            indent=2,
            ensure_ascii=False,
        ),
    )


# --- content formatting (unchanged output format from the v3 script) -------------


def load_projects(vault_dir):
    f = vault_dir / "projects.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


def extract_project_tag(title, projects):
    m = re.match(r"^\d{2}-\d{2}\s+(.+?):\s", title)
    return projects.get(m.group(1).strip(), "") if m else ""


def slugify(text, max_len=80):
    text = text.lower()
    text = re.sub(r"[^a-z0-9áčďéěíňóřšťúůýž]+", "-", text)
    text = re.sub(r"^-+|-+$", "", text)
    return text[:max_len]


def _ts(ms):
    total_s = int(ms or 0) // 1000
    m, s = divmod(total_s, 60)
    h, m = divmod(m, 60)
    return "{:02d}:{:02d}:{:02d}".format(h, m, s)


def format_transcript_segments(raw):
    try:
        segments = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return raw
    if not isinstance(segments, list):
        return raw
    lines, prev_speaker = [], ""
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        speaker = seg.get("speaker", seg.get("original_speaker", ""))
        content = seg.get("content", seg.get("text", ""))
        start_ms = seg.get("start_time", 0)
        if not start_ms and not speaker:
            continue
        if content and content.strip().startswith("##"):
            continue
        if speaker and speaker != prev_speaker:
            lines.append("")
            lines.append("**" + speaker + "** (" + _ts(start_ms) + ")")
            prev_speaker = speaker
        if content:
            lines.append(content.strip())
    return "\n".join(lines).strip()


def format_outline(raw):
    """OUTLINE (text/vnd.plaud.outline+json, verified 2026-11-27): [{start_time, end_time, topic}]."""
    try:
        items = json.loads(raw)
    except ValueError:
        raise PlaudError("OUTLINE není JSON") from None
    if not isinstance(items, list):
        raise PlaudError("OUTLINE nemá tvar seznamu")
    lines = [
        "- **" + _ts(i.get("start_time", 0)) + "** " + i["topic"]
        for i in items
        if isinstance(i, dict) and i.get("topic")
    ]
    return "\n".join(lines)


def summary_text(raw):
    """SUMMARY is markdown; tolerate the v3 `{"ai_content": ...}` wrapper."""
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict) and isinstance(parsed.get("ai_content"), str):
                return parsed["ai_content"]
        except ValueError:
            pass
    return raw


def split_summary_sections(summary):
    if not summary:
        return {}
    sections, current_name, current_lines = {}, None, []
    for line in summary.split("\n"):
        if line.startswith("## "):
            if current_name is not None:
                sections[current_name] = "\n".join(current_lines).strip()
            current_name, current_lines = line[3:].strip(), []
        else:
            current_lines.append(line)
    if current_name is not None:
        sections[current_name] = "\n".join(current_lines).strip()
    elif current_lines:
        sections["Shrnutí"] = "\n".join(current_lines).strip()
    return sections


def format_duration(ms):
    if not ms:
        return ""
    s = int(ms) // 1000
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return "{}h {}m".format(h, m) if h else "{}m {}s".format(m, s)


def extract_section(filepath, heading):
    """Body of `## heading` (up to the next `## `) from an existing note."""
    if not filepath or not Path(filepath).exists():
        return ""
    content = Path(filepath).read_text(encoding="utf-8")
    marker = "## " + heading
    idx = content.find("\n" + marker + "\n")
    if idx < 0:
        if not content.startswith(marker + "\n"):
            return ""
        idx = -1
    after = content[idx + 1 + len(marker):]
    nxt = re.search(r"^## ", after, re.MULTILINE)
    return (after[: nxt.start()] if nxt else after).strip()


def read_plaud_id(filepath):
    try:
        head = Path(filepath).read_text(encoding="utf-8")[:2000]
    except OSError:
        return ""
    m = re.search(r"^plaud_id:\s*(\S+)", head, re.MULTILINE)
    return m.group(1) if m else ""


# --- recording -> note ------------------------------------------------------------


def folder_name(item):
    """Only user folders (system_folder_type 0) become vault subfolders."""
    pf = item.get("parent_folder") or {}
    if pf.get("system_folder_type") == 0 and pf.get("name"):
        return str(pf["name"])
    return ""


def recording_dt(item):
    ms = item.get("created_at_show_ms") or 0
    if isinstance(ms, (int, float)) and ms > 1e12:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(LOCAL_TZ)
    raise PlaudError("nahrávka {} nemá created_at_show_ms".format(short_id(item.get("file_id", ""))))


def expected_path(vault_dir, item, key):
    folder = folder_name(item)
    target_dir = vault_dir / re.sub(r'[<>:"/\\|?*]', "-", folder) if folder else vault_dir
    dt = recording_dt(item)
    base = dt.strftime("%Y-%m-%d") + "_" + dt.strftime("%H%M") + "-plaud-" + slugify(item.get("name") or "untitled")
    path = target_dir / (base + ".md")
    # Two recordings with the same minute and title must not overwrite each other.
    if path.exists() and read_plaud_id(path) not in ("", key):
        path = target_dir / (base + "-" + key[-6:] + ".md")
    return path


def objects_by_type(detail):
    out = {}
    for obj in detail.get("objects") or []:
        if isinstance(obj, dict) and obj.get("object_type"):
            out.setdefault(obj["object_type"], obj)
    return out


def fetch_content(client, item):
    """Download everything a note needs; any failure raises (note stays as is)."""
    detail = client.detail(item["file_id"])
    objs = objects_by_type(detail)
    transcript_obj = objs.get("TRANSCRIPT") or objs.get("POLISHED_TRANSCRIPT")
    transcript = format_transcript_segments(client.download_text(transcript_obj)) if transcript_obj else ""
    summary = summary_text(client.download_text(objs["SUMMARY"])) if "SUMMARY" in objs else ""
    outline = format_outline(client.download_text(objs["OUTLINE"])) if "OUTLINE" in objs else None
    meta = detail.get("meta") or {}
    return {"transcript": transcript, "summary": summary, "outline": outline,
            "duration_ms": item.get("duration_ms") or meta.get("duration")}


def render_note(item, key, content, folder, user_notes, outline, projects):
    title = item.get("name") or "untitled"
    dt = recording_dt(item)
    raw_date = dt.strftime("%Y-%m-%d")
    lines = ["---", 'title: "' + title.replace('"', '\\"') + '"', "created: " + dt.isoformat(), "source: plaud", "plaud_id: " + key]
    tag = extract_project_tag(title, projects)
    if tag:
        lines += ["tags:", "  - " + tag]
    lines += ["---", "", "# " + title, "", "Vytvořeno: " + raw_date + " " + dt.strftime("%H:%M")]
    duration = format_duration(content.get("duration_ms"))
    if duration:
        lines.append("Délka: " + duration)
    if folder:
        lines.append("Složka: " + folder)
    lines.append("Zdroj: Plaud")

    sections = split_summary_sections(content.get("summary", ""))
    info = sections.pop("Informace o schůzce", "")
    notes_from_meeting = sections.pop("Poznámky ze schůzky", "")
    if info:
        lines += ["", "## Informace o schůzce", "", info]
    lines += ["", "## Moje poznámky", ""]
    if user_notes:
        lines.append(user_notes)
    if outline:
        lines += ["", "## Osnova", "", outline]
    for name, body in sections.items():
        lines += ["", "## " + name, "", body]
    if notes_from_meeting:
        lines += ["", "## Poznámky ze schůzky", "", notes_from_meeting]
    if content.get("transcript"):
        lines += ["", "## Přepis", "", content["transcript"]]
    lines.append("")
    return "\n".join(lines), dt


def write_note(vault_dir, client, item, key, prev, projects):
    """Write the note for one recording; returns its new state entry."""
    content = fetch_content(client, item)  # raises before anything is written
    folder = folder_name(item)
    new_path = expected_path(vault_dir, item, key)
    old_path = Path(prev["filepath"]) if prev.get("filepath") else None
    source = old_path if old_path and old_path.exists() else new_path
    if not content["transcript"] and extract_section(source, "Přepis"):
        raise PlaudError("detail zatím nemá přepis, poznámka s přepisem zůstává")
    user_notes = extract_section(source, "Moje poznámky")
    # No OUTLINE object (yet): keep the outline the note already has.
    outline = content["outline"] if content["outline"] is not None else extract_section(source, "Osnova")
    text, dt = render_note(item, key, content, folder, user_notes, outline, projects)
    new_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(new_path, text)
    os.utime(new_path, (dt.timestamp(), dt.timestamp()))
    if old_path and old_path != new_path and old_path.exists() and read_plaud_id(old_path) in ("", key):
        old_path.unlink()  # superseded copy of the same recording, new one is on disk
    return {"file_id": item["file_id"], "folder": folder, "filepath": str(new_path), "file_version": item.get("version_ms") or 0}


# --- sync ----------------------------------------------------------------------------


def classify(item, prev, vault_dir):
    if not prev:
        return "NEW"
    if (item.get("version_ms") or 0) != prev.get("file_version"):
        return "UPDATE"
    if folder_name(item) != prev.get("folder", ""):
        return "MOVE"
    return "SAME"


def sync(client, vault_dir, dry_run=False, max_details=MAX_DETAILS_PER_RUN, pause_s=DETAIL_PAUSE_S):
    """One sync cycle. Returns a dict of counts (no names, no paths)."""
    state_file = vault_dir / ".plaud-state.json"
    files_state = load_state(state_file)
    projects = load_projects(vault_dir)

    # Fails loudly on any error, before the vault or state is touched.
    items = client.recordings()
    log("Seznam: {} nahrávek, ve stavu {}".format(len(items), len(files_state)))

    counts = {"NEW": 0, "UPDATE": 0, "MOVE": 0, "SAME": 0, "path_diff": 0, "missing": 0, "written": 0, "errors": 0}
    listed = set()
    pending = []
    for item in items:
        if not item.get("file_id"):
            continue
        key = state_key(item["file_id"])
        listed.add(key)
        prev = files_state.get(key, {})
        action = classify(item, prev, vault_dir)
        try:
            if action == "SAME" and prev.get("filepath"):
                if str(expected_path(vault_dir, item, key)) != prev["filepath"]:
                    counts["path_diff"] += 1
            else:
                recording_dt(item)
        except PlaudError as e:
            log("  [SKIP] {}: {}".format(short_id(key), e), err=True)
            counts["errors"] += 1
            continue
        counts[action] += 1
        if action != "SAME":
            pending.append((action, item, key, prev))

    now_iso = datetime.now(timezone.utc).isoformat()
    for key, entry in files_state.items():
        if key not in listed:
            counts["missing"] += 1
            if not dry_run and not entry.get("missing_since"):
                entry["missing_since"] = now_iso
        elif entry.get("missing_since") and not dry_run:
            entry.pop("missing_since", None)

    if dry_run:
        log("DRY-RUN (nic se nezapisuje): " + json.dumps(counts))
        return counts

    save_state(state_file, files_state)
    changed_paths, details = [], 0
    for action, item, key, prev in pending:
        if details >= max_details:
            log("Limit {} detailů za běh, pokračuji příště.".format(max_details))
            break
        details += 1
        try:
            if details > 1 and pause_s:
                time.sleep(pause_s)
            entry = write_note(vault_dir, client, item, key, prev, projects)
        except RateLimited as e:
            log("  [{}] {}: {}".format(action, short_id(key), e), err=True)
            counts["errors"] += 1
            break
        except AuthInvalid:
            raise
        except (PlaudError, OSError, ValueError) as e:
            log("  [{}] {}: chyba, poznámka nezměněna ({})".format(action, short_id(key), e), err=True)
            counts["errors"] += 1
            continue
        files_state[key] = entry
        save_state(state_file, files_state)
        changed_paths.append(entry["filepath"])
        counts["written"] += 1
        log("  [{}] {}".format(action, short_id(key)))

    log("Hotovo: " + json.dumps(counts))
    if changed_paths:
        run_link_enrichment(vault_dir, changed_paths)
    return counts


def run_link_enrichment(vault_dir, host_paths):
    """Deterministic link enrichment (layer A) inside the gateway container."""
    container_files = []
    for p in host_paths:
        try:
            container_files.append(ENRICH_VAULT_IN_CONTAINER + "/" + Path(p).relative_to(vault_dir).as_posix())
        except ValueError:
            continue
    if not container_files:
        return
    cmd = ["docker", "exec", ENRICH_CONTAINER, "python3", ENRICH_SCRIPT_IN_CONTAINER, "--files"] + container_files
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=ENRICH_TIMEOUT_SEC)
    except (subprocess.TimeoutExpired, OSError) as e:
        log("Link enrichment selhal: " + type(e).__name__, err=True)
        return
    if result.returncode != 0:
        log("Link enrichment selhal (exit {})".format(result.returncode), err=True)
        return
    try:
        log("Link enrichment: {} souborů".format(json.loads(result.stdout).get("changedCount", 0)))
    except ValueError:
        log("Link enrichment hotov")


# --- login reminder ------------------------------------------------------------------


def login_cmd(login_ssh_file=None):
    try:
        target = Path(login_ssh_file or LOGIN_SSH_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        target = ""
    return LOGIN_CMD_PREFIX + (target or "<server>")


def reminder_text(expires_at, now):
    if expires_at and expires_at > now:
        when = datetime.fromtimestamp(expires_at, tz=LOCAL_TZ).strftime("%d. %m. %Y %H:%M")
        days = int((expires_at - now) // 86400)
        head = "Plaud: přihlášení pro sync vyprší {} (zbývá {} d).".format(when, days)
    else:
        head = "Plaud: přihlášení pro sync NEPLATÍ, nahrávky se nestahují."
    return "\n".join(
        [
            head,
            "",
            "1) Otevři anonymní okno a přihlas se na https://web.plaud.ai",
            "2) F12 → Application (Aplikace) → Cookies (Soubory cookie) → položka s plaud.ai",
            "   Není-li tam pld_urt: smaž řádek pld_ut a stiskni F5 (web si vymění přihlášení).",
            "   Pak řádek pld_urt → dvojklik na Value (Hodnota) → Ctrl+C",
            "3) Zavři anonymní okno BEZ odhlášení.",
            "4) Ve Windows PowerShellu (ne v Claude) spusť:",
            login_cmd(),
            "5) Vymaž schránku: Set-Clipboard -Value ' '",
            "",
            "Hodnota jde ze schránky rovnou na server, nikam ji nevkládej.",
        ]
    )


def telegram_target():
    target = os.environ.get("PLAUD_NOTIFY_TARGET", "").strip()
    if target:
        return target
    try:
        cfg = json.loads(OPENCLAW_CONFIG.read_text(encoding="utf-8"))
        allow = cfg["channels"]["telegram"]["accounts"]["reporter"].get("allowFrom") or []
        return str(allow[0]) if allow else ""
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def send_telegram(text):
    target = telegram_target()
    if not target:
        log("Připomínka: chybí Telegram cíl (reporter.allowFrom)", err=True)
        return False
    cmd = ["docker", "exec", ENRICH_CONTAINER, "openclaw", "message", "send", "--channel", "telegram",
           "--account", "reporter", "--target", target, "-m", text]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)  # CLI start is slow on the 4 GB host
    except (subprocess.TimeoutExpired, OSError) as e:
        log("Připomínka se neodeslala: " + type(e).__name__, err=True)
        return False
    if result.returncode != 0:
        log("Připomínka se neodeslala (exit {})".format(result.returncode), err=True)
        return False
    return True


def maybe_remind(store, now, auth_invalid, send=send_telegram, reminder_file=REMINDER_FILE):
    """Telegram reminder 5/2/1 days before the 30-day login ends, then daily once invalid."""
    try:
        rstate = json.loads(reminder_file.read_text(encoding="utf-8")) if reminder_file.exists() else {}
    except ValueError:
        rstate = {}
    session = None
    try:
        with store.locked():
            session = store.load()
    except PlaudError:
        pass
    expires_at = (session or {}).get("login_expires_at")
    if rstate.get("for_expiry") != expires_at:
        rstate = {"for_expiry": expires_at, "sent": []}

    due = None
    if auth_invalid or not expires_at or expires_at <= now:
        today = datetime.fromtimestamp(now, tz=LOCAL_TZ).strftime("%Y-%m-%d")
        if rstate.get("invalid_notice") != today:
            due = ("invalid", today)
    else:
        days_left = (expires_at - now) / 86400
        for d in sorted(REMIND_DAYS):
            if days_left <= d and d not in rstate["sent"]:
                due = ("days", d)
                break
    if not due:
        return False
    if not send(reminder_text(None if due[0] == "invalid" else expires_at, now)):
        return False
    if due[0] == "invalid":
        rstate["invalid_notice"] = due[1]
    else:
        rstate["sent"] = sorted(set(rstate["sent"]) | {d for d in REMIND_DAYS if d >= due[1]})
    atomic_write_text(reminder_file, json.dumps(rstate))
    return True


# --- CLI -------------------------------------------------------------------------------


def _fmt(ts):
    return datetime.fromtimestamp(ts, tz=LOCAL_TZ).strftime("%d. %m. %Y %H:%M") if ts else "?"


def cmd_login(store):
    raw = sys.stdin.read()
    try:
        ws_id, urt = parse_login_input(raw)
        s = PlaudClient(store).login(ws_id, urt)
    except PlaudError as e:
        log("Login selhal: " + str(e), err=True)
        return 2
    log("Přihlášení OK, platí do " + _fmt(s.get("login_expires_at")))
    return 0


def cmd_status(store):
    with store.locked():
        s = store.load()
    if not s:
        log("Session chybí, spusť login.")
        return 1
    log("Workspace token do: " + _fmt(s.get("wt_expires_at")))
    log("Přihlášení (pld_urt) do: " + _fmt(s.get("login_expires_at")))
    return 0


def track_failure(error, now, send=None, alert_file=ALERT_FILE):
    """Telegram once a day when the sync keeps failing for a non-login reason.

    `error=None` records a successful run and clears the failure streak.
    """
    send = send or send_telegram
    try:
        st = json.loads(alert_file.read_text(encoding="utf-8")) if alert_file.exists() else {}
    except ValueError:
        st = {}
    if error is None:
        if st:
            atomic_write_text(alert_file, "{}")
        return False
    st.setdefault("fail_since", now)
    today = datetime.fromtimestamp(now, tz=LOCAL_TZ).strftime("%Y-%m-%d")
    sent = False
    if now - st["fail_since"] >= ALERT_AFTER_S and st.get("notice") != today:
        text = "Plaud sync nefunguje od {}. Vault zůstává beze změny.\nPoslední chyba: {}".format(
            _fmt(st["fail_since"]), scrub(str(error))[:300]
        )
        if send(text):
            st["notice"] = today
            sent = True
    atomic_write_text(alert_file, json.dumps(st))
    return sent


def run_sync(store, dry_run, max_details):
    try:
        import fcntl
    except ImportError:
        fcntl = None
    with open(RUN_LOCK_FILE, "a+") as lock:
        if fcntl:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("Jiný běh sync ještě neskončil, končím.")
                return 0
        client = PlaudClient(store)
        auth_invalid, failure = False, None
        try:
            sync(client, VAULT_DIR, dry_run=dry_run, max_details=max_details)
            code = 0
        except AuthInvalid as e:
            log("Přihlášení neplatí: {}. Vault zůstal beze změny.".format(e), err=True)
            auth_invalid, code = True, 3
        except PlaudError as e:
            log("Sync přerušen, vault zůstal beze změny: " + str(e), err=True)
            failure, code = e, 4
        if not dry_run:
            maybe_remind(store, time.time(), auth_invalid)
            if not auth_invalid:  # login problems already have their own reminder
                track_failure(failure, time.time())
        return code


def main(argv=None):
    ap = argparse.ArgumentParser(description="Plaud v4 -> vault sync")
    ap.add_argument("command", nargs="?", default="sync", choices=["sync", "login", "status", "remind"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-details", type=int, default=MAX_DETAILS_PER_RUN)
    args = ap.parse_args(argv)
    store = SessionStore(SESSION_FILE)
    if args.command == "login":
        return cmd_login(store)
    if args.command == "status":
        return cmd_status(store)
    if args.command == "remind":
        with store.locked():
            s = store.load() or {}
        exp = s.get("login_expires_at")
        return 0 if send_telegram(reminder_text(exp if exp and exp > time.time() else None, time.time())) else 1
    return run_sync(store, args.dry_run, args.max_details)


if __name__ == "__main__":
    sys.exit(main())
