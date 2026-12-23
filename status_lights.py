#!/usr/bin/env python3
"""Sort Herdr projects by attention priority, independently of icon styling.

LOCKED CONTRACT (Fred, 2026-10-08, OMW-HERDR-ORDER). Do not change without him.
  1. Needs attention (blocked, red) at the very top, newest first.
  2. Just finished (done: finished and not looked at yet) directly
     under it, most recent finish first, by Herdr's completion_seq.
  3. Working, in existing order.
  4. Idle (finished and already seen, or waiting), most recent finish first.
  5. Unknown (dim, no agent), in existing order.
This is Herdr's own light priority (workspace/aggregate.rs), so the list
always reads top to bottom in light order. Focus never promotes anything;
looking at a finished project drops it below working without erasing its check.
test_status_lights.LockedContractTest pins every rule above.
"""

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
import uuid

RANKS = {"blocked": 0, "done": 1, "working": 2, "idle": 3, "unknown": 4}
EVENTS = {"pane.agent_status_changed", "workspace.focused", "tab.focused",
          "workspace.created", "workspace.renamed", "pane.closed"}
MAX_REPLY = 4 * 1024 * 1024
PIN_SOURCE = "status-lights"
PIN_BREAK_TOKEN = "pin_break"
PIN_TOKEN = "pin"
ACTION_TOKEN = "action_icon"
TITLE_TOKEN = "project_title"
MAX_METADATA_CHARS = 80
# Every icon occupies two terminal cells, including the quiet pause and shell prompt.
ACTION_ICONS = {"blocked": "🆘", "done": "🆕", "viewed": "✅",
                "working": "⏳", "sleeping": "💤", "idle": "▍▍", "unknown": ">_", "unavailable": "🚫"}
# Unlike the cross-project sort, live work in a split outranks an older result.
TAB_PRIORITY = ("blocked", "working", "sleeping", "done", "viewed", "idle", "unknown", "unavailable")
CODEX_WAIT = re.compile(
    r"(?:[•◦]\s+)?Waiting for next check \((?:\d+h )?(?:\d+m )?\d+s"
    r"(?: • [^()\n]{1,32} to interrupt)?\)(?: · .+)?"
)
VIEWER_TOKEN = "car"
GIT_SYNC_TOKEN = "git_sync"
GIT_CONFLICT_TOKEN = "conflict"
NOTE_TOKEN = "note"
GIT_SYNC_TTL_SECONDS = 30
DEFAULT_BREAK_TEXT = "──────────────────────"
DEFAULT_VIEWER_BADGE = "CAR"
MAX_HUD_CHARS = 78


def request(socket_path, method, params, *, timeout=3):
    request_id = "status-lights:" + uuid.uuid4().hex
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(timeout)
        connection.connect(socket_path)
        connection.sendall((json.dumps({"id": request_id, "method": method,
                                        "params": params}) + "\n").encode())
        with connection.makefile("rb") as stream:
            line = stream.readline(MAX_REPLY + 1)
    if len(line) > MAX_REPLY or not line.endswith(b"\n"):
        raise RuntimeError("Incomplete or oversized Herdr response")
    response = json.loads(line)
    if response.get("id") != request_id or "error" in response:
        raise RuntimeError("Herdr API failed: " + str(response.get("error", "wrong response id")))
    return response["result"]


def notify(socket_path, title, body=None):
    params = {"title": title, "sound": "none"}
    if body:
        params["body"] = body
    try:
        request(socket_path, "notification.show", params)
    except (OSError, ValueError, RuntimeError):
        pass


def unix_http_json(socket_path, method, path, payload=None, timeout=0.5):
    if not socket_path or not os.path.exists(socket_path):
        return None
    body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else b""
    headers = [
        f"{method} {path} HTTP/1.1",
        "Host: localhost",
        "Connection: close",
    ]
    if payload is not None:
        headers.append("Content-Type: application/json")
        headers.append(f"Content-Length: {len(body_bytes)}")
    raw_req = ("\r\n".join(headers) + "\r\n\r\n").encode("utf-8") + body_bytes
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(socket_path)
            conn.sendall(raw_req)
            chunks = []
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                chunks.append(data)
        raw = b"".join(chunks)
        sep = raw.find(b"\r\n\r\n")
        if sep < 0:
            return None
        head = raw[:sep].decode("utf-8", errors="replace")
        body = raw[sep + 4:]
        status_line = head.split("\r\n", 1)[0]
        parts = status_line.split()
        code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        if "transfer-encoding: chunked" in head.lower():
            body = _decode_chunked(body)
        parsed = json.loads(body.decode("utf-8")) if body.strip() else {}
        return {"status": code, "body": parsed}
    except (OSError, ValueError):
        return None


def _decode_chunked(data):
    out = bytearray()
    idx = 0
    length = len(data)
    while idx < length:
        nl = data.find(b"\r\n", idx)
        if nl < 0:
            break
        size_hex = data[idx:nl].split(b";", 1)[0].strip()
        try:
            size = int(size_hex, 16)
        except ValueError:
            break
        if size == 0:
            break
        start = nl + 2
        out.extend(data[start:start + size])
        idx = start + size + 2
    return bytes(out)


def read_viewer_status(socket_path):
    res = unix_http_json(socket_path, "GET", "/status", timeout=0.35)
    if not res or res["status"] != 200 or not isinstance(res["body"], dict):
        return None
    return res["body"]


def active_viewer_workspace(viewer_status):
    if not isinstance(viewer_status, dict):
        return None
    if not viewer_status.get("car_online"):
        return None
    if viewer_status.get("screen") == "core":
        return None
    pane = viewer_status.get("active_pane")
    if isinstance(pane, str) and ":" in pane:
        return pane.split(":", 1)[0]
    return None


def recency(space, agents):
    # Herdr numbers every state change from one server-wide counter.
    # completion_seq is the number of the working->idle change that finished
    # the current idle state; seeing the pane later leaves it untouched.
    status = space.get("agent_status")
    mine = [agent for agent in agents if agent.get("workspace_id") == space["workspace_id"]]
    if status == "blocked":
        seqs = [agent.get("state_change_seq") for agent in mine
                if agent.get("agent_status") == "blocked"]
    elif status == "done":
        # Prefer the completion_seq of actually unseen (done) panes so a seen
        # idle sibling pane cannot inflate a stale background tab's recency.
        done_seqs = [agent.get("completion_seq") for agent in mine
                     if agent.get("agent_status") == "done"]
        seqs = done_seqs or [agent.get("completion_seq") for agent in mine]
    elif status == "idle":
        seqs = [agent.get("completion_seq") for agent in mine]
    else:
        return None
    seqs = [seq for seq in seqs if isinstance(seq, int)]
    return max(seqs) if seqs else None


def resolve_config_dir(environ):
    config_dir = environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if config_dir:
        return Path(config_dir)
    base = Path.home() / ".config" / "herdr" / "plugins" / "config"
    for name in ("pi.attention-spaces", "pi.attention-first"):
        candidate = base / name
        if (candidate / "pinned.json").is_file():
            return candidate
    return None


def resolve_socket_path(environ):
    return environ.get("HERDR_SOCKET_PATH") or str(Path.home() / ".config" / "herdr" / "herdr.sock")


def resolve_state_dir(environ):
    state = environ.get("HERDR_PLUGIN_STATE_DIR")
    if state:
        return Path(state)
    config_dir = resolve_config_dir(environ)
    plugin_name = config_dir.name if config_dir else "pi.attention-spaces"
    return Path.home() / ".local" / "state" / "herdr" / "plugins" / plugin_name


def load_config(environ):
    default = {
        "pinned": [],
        "break_text": DEFAULT_BREAK_TEXT,
        "pin_marker": "",
        "action_icons": False,
        "codex_wait_icon": False,
        "viewer_status_socket": "",
        "viewer_badge": DEFAULT_VIEWER_BADGE,
        "raw": {},
        "path": None,
    }
    config_dir = resolve_config_dir(environ)
    if not config_dir:
        return default
    path = config_dir / "pinned.json"
    default["path"] = path
    if not path.is_file():
        return default
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        raw_pinned = data
        raw_obj = {"pinned": raw_pinned}
    elif isinstance(data, dict):
        raw_pinned = data.get("pinned", [])
        raw_obj = dict(data)
    else:
        raise ValueError("pinned.json must be a JSON object or array")
    pinned = [item.strip() for item in raw_pinned if isinstance(item, str) and item.strip()]
    raw_break = raw_obj.get("break_text", DEFAULT_BREAK_TEXT)
    break_text = raw_break if isinstance(raw_break, str) else DEFAULT_BREAK_TEXT
    raw_marker = raw_obj.get("pin_marker", "")
    pin_marker = raw_marker if isinstance(raw_marker, str) else ""
    raw_sock = raw_obj.get("viewer_status_socket", "")
    viewer_sock = raw_sock.strip() if isinstance(raw_sock, str) else ""
    raw_badge = raw_obj.get("viewer_badge", DEFAULT_VIEWER_BADGE)
    viewer_badge = raw_badge.strip() if isinstance(raw_badge, str) and raw_badge.strip() else DEFAULT_VIEWER_BADGE
    return {
        "pinned": pinned,
        "break_text": break_text,
        "pin_marker": pin_marker,
        "action_icons": raw_obj.get("action_icons") is True,
        "codex_wait_icon": raw_obj.get("codex_wait_icon") is True,
        "viewer_status_socket": viewer_sock,
        "viewer_badge": viewer_badge,
        "raw": raw_obj,
        "path": path,
    }


def load_pin_config(environ):
    cfg = load_config(environ)
    return cfg["pinned"], cfg["break_text"]


def sort_pinned_names(pinned):
    seen = set()
    unique = []
    for item in pinned:
        clean = str(item).strip()
        if not clean:
            continue
        folded = clean.casefold()
        if folded not in seen:
            seen.add(folded)
            unique.append(clean)
    return sorted(unique, key=lambda name: (name.casefold(), name))


def pin_rank(space, pinned):
    if not pinned:
        return None
    wid = str(space.get("workspace_id", "")).strip()
    label = str(space.get("label", "")).strip().casefold()
    for index, entry in enumerate(pinned):
        if entry == wid or entry.casefold() == label:
            return index
    return None


def ordered(workspaces, agents=(), pinned=()):
    # Pinned (STAR'ed) workspaces stay locked at the top in automatic
    # case-insensitive alphabetical order (A-Z) regardless of status.
    # Everything below sorts in light order:
    # blocked > done > working > idle > unknown (newest first in red/teal/hollow).
    def key(space):
        pr = pin_rank(space, pinned)
        if pr is not None:
            label = str(space.get("label") or space.get("workspace_id") or "").strip()
            return (0, label.casefold(), label, str(space.get("workspace_id") or ""))
        seq = recency(space, agents)
        return (1, RANKS.get(space.get("agent_status"), 4), seq is None, -(seq or 0))
    return sorted(workspaces, key=key)


def git_sync_cache_path(state_dir, key):
    return state_dir / (key + ".git_sync.json")


def read_git_sync_counts(cwd):
    if not cwd or not os.path.isdir(cwd):
        return ""
    try:
        res = subprocess.run(
            ["git", "-C", cwd, "rev-list", "--left-right", "--count", "@{upstream}...HEAD"],
            capture_output=True,
            text=True,
            timeout=0.4,
            check=False,
        )
        if res.returncode != 0:
            return ""
        parts = res.stdout.strip().split()
        if len(parts) != 2:
            return ""
        behind, ahead = int(parts[0]), int(parts[1])
        tokens = []
        if ahead > 0:
            tokens.append(f"↑{ahead}")
        if behind > 0:
            tokens.append(f"↓{behind}")
        return "".join(tokens)
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def collect_git_sync_map(spaces, agents=(), state_dir=None, key=None, now_ts=None, ttl=GIT_SYNC_TTL_SECONDS):
    now_val = time.time() if now_ts is None else now_ts
    cache_path = git_sync_cache_path(state_dir, key) if (state_dir and key) else None
    parsed_cache = {}
    if cache_path and cache_path.is_file():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                parsed_cache = raw
        except (OSError, ValueError):
            parsed_cache = {}

    agent_cwds = {}
    for agent in agents:
        wid = agent.get("workspace_id")
        acwd = str(agent.get("cwd") or "").strip()
        if wid and acwd and (wid not in agent_cwds or agent.get("focused")):
            agent_cwds[wid] = acwd

    by_cwd = {}
    dirty = False
    out = {}
    for space in spaces:
        wid = space["workspace_id"]
        cwd = str(space.get("cwd") or agent_cwds.get(wid) or "").strip()
        if not cwd:
            continue
        if cwd not in by_cwd:
            entry = parsed_cache.get(cwd)
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("ts"), (int, float))
                and (now_val - entry["ts"]) < ttl
                and isinstance(entry.get("val"), str)
            ):
                by_cwd[cwd] = entry["val"]
            else:
                val = read_git_sync_counts(cwd)
                by_cwd[cwd] = val
                parsed_cache[cwd] = {"ts": now_val, "val": val}
                dirty = True
        if by_cwd[cwd]:
            out[wid] = by_cwd[cwd]

    if dirty and cache_path is not None:
        save_json_atomic(cache_path, parsed_cache)
    return out


def notes_file_path(environ):
    config_dir = resolve_config_dir(environ)
    if config_dir is None:
        config_dir = Path.home() / ".config" / "herdr" / "plugins" / "config" / "pi.attention-spaces"
    return config_dir / "notes.json"


def load_notes(environ):
    path = notes_file_path(environ)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v).strip() for k, v in data.items() if isinstance(k, str) and isinstance(v, str) and v.strip()}
    except (OSError, ValueError):
        pass
    return {}


def read_git_dirty_files(cwd):
    """Return (common_git_dir, set_of_dirty_relpaths) for a git working tree."""
    if not cwd or not os.path.isdir(cwd):
        return None, set()
    try:
        common = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=0.4, check=False,
        )
        if common.returncode != 0:
            return None, set()
        common_dir = common.stdout.strip()
        st = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain"],
            capture_output=True, text=True, timeout=0.4, check=False,
        )
        if st.returncode != 0:
            return common_dir, set()
        dirty = set()
        for line in st.stdout.splitlines():
            if len(line) > 3:
                rel = line[3:].strip().split(" -> ")[-1].strip('"')
                if rel:
                    dirty.add(rel)
        return common_dir, dirty
    except (OSError, subprocess.SubprocessError):
        return None, set()


def find_git_overlaps(spaces, agents=(), state_dir=None, key=None, now_ts=None, ttl=GIT_SYNC_TTL_SECONDS):
    """Find files dirty in 2+ workspaces sharing the same git common dir."""
    now_val = time.time() if now_ts is None else now_ts
    cache_path = (state_dir / (key + ".git_dirty.json")) if (state_dir and key) else None
    parsed_cache = {}
    if cache_path and cache_path.is_file():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                parsed_cache = raw
        except (OSError, ValueError):
            parsed_cache = {}

    agent_cwds = {}
    for agent in agents:
        wid = agent.get("workspace_id")
        acwd = str(agent.get("cwd") or "").strip()
        if wid and acwd and (wid not in agent_cwds or agent.get("focused")):
            agent_cwds[wid] = acwd

    by_cwd = {}
    dirty_cache = False
    file_owners = {}  # (common_dir, relpath) -> [(wid, label, cwd)]
    for space in spaces:
        wid = space["workspace_id"]
        label = str(space.get("label") or wid).strip()
        cwd = str(space.get("cwd") or agent_cwds.get(wid) or "").strip()
        if not cwd:
            continue
        if cwd not in by_cwd:
            entry = parsed_cache.get(cwd)
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("ts"), (int, float))
                and (now_val - entry["ts"]) < ttl
                and isinstance(entry.get("files"), list)
            ):
                by_cwd[cwd] = (entry.get("common"), set(entry["files"]))
            else:
                common_dir, files = read_git_dirty_files(cwd)
                by_cwd[cwd] = (common_dir, files)
                parsed_cache[cwd] = {"ts": now_val, "common": common_dir, "files": sorted(files)}
                dirty_cache = True
        common_dir, files = by_cwd[cwd]
        if common_dir and files:
            for rel in files:
                file_owners.setdefault((common_dir, rel), []).append((wid, label, cwd))

    if dirty_cache and cache_path is not None:
        save_json_atomic(cache_path, parsed_cache)

    overlaps = []
    counts_by_wid = {}
    for (common_dir, rel), owners in sorted(file_owners.items()):
        # Distinct workspaces (even on same or different worktree cwds)
        distinct_wids = {wid for wid, _, _ in owners}
        if len(distinct_wids) >= 2:
            overlaps.append({"repo": common_dir, "file": rel, "owners": owners})
            for wid in distinct_wids:
                counts_by_wid[wid] = counts_by_wid.get(wid, 0) + 1
    badges_by_wid = {wid: f"⚠{cnt}" for wid, cnt in counts_by_wid.items()}
    return badges_by_wid, overlaps


def project_title(icon, label):
    """Use Herdr's two-cell detail indent for the icon, without a token separator."""
    prefix = {">_": "> ", "▍▍": "‖ "}.get(icon, icon)
    name = " ".join(label.replace(".", " ").replace("·", " ").split())
    # Match Herdr's metadata normalization so a long title settles in one update.
    title = prefix + ("".join(c for c in name if c.isprintable()) or "Untitled")
    return title[:MAX_METADATA_CHARS].rstrip()


def codex_waiting(socket_path, pane_id):
    """Only the live timer above the last composer identifies a scheduled wait."""
    try:
        result = request(socket_path, "pane.read", {
            "pane_id": pane_id, "source": "detection", "format": "text", "lines": 16,
        }, timeout=0.2)
        read = result["read"]
        text = read["text"]
        if read["pane_id"] != pane_id or not isinstance(text, str):
            return False
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return False
    # Ignore old timers in the conversation and anything typed into the prompt.
    lines = reversed(text.splitlines())
    if not any(line.startswith("›") for line in lines):
        return False
    for line in lines:
        line = line.strip()
        if not line.strip("─") or line.startswith("└ Tip:"):
            continue
        return CODEX_WAIT.fullmatch(line) is not None
    return False


def sync_action_icons(socket_path, spaces, agents, codex_wait_icon=False):
    """Show the selected tab in Spaces and each individual result in Agents."""
    labels = {s["workspace_id"]: s.get("label") or s["workspace_id"] for s in spaces}

    def publish(kind, row, icon):
        key = kind + "_id"
        if not row.get(key):
            return False
        wid = row["workspace_id"]
        title = project_title(icon, labels.get(wid, wid))
        tokens = row.get("tokens") or {}
        if tokens.get(ACTION_TOKEN) == icon and tokens.get(TITLE_TOKEN) == title:
            return False
        request(socket_path, kind + ".report_metadata", {
            key: row[key], "source": PIN_SOURCE, "tokens": {ACTION_TOKEN: icon, TITLE_TOKEN: title},
        })
        # The HUD uses this snapshot immediately, before another workspace.list.
        row["tokens"] = {**tokens, ACTION_TOKEN: icon, TITLE_TOKEN: title}
        return True

    changed = False
    by_workspace = {}
    by_pane = {}
    for agent in agents:
        status = agent.get("agent_status")
        if status == "working" and codex_wait_icon:
            if (agent.get("agent") == "codex" and agent.get("pane_id")
                    and codex_waiting(socket_path, agent["pane_id"])):
                status = "sleeping"
        seq = agent.get("completion_seq")
        if (status == "idle" and isinstance(seq, int) and seq > 0
                and seq == agent.get("state_change_seq")):
            # Herdr reports unseen finishes as done and viewed ones as idle.
            status = "viewed"
        by_workspace.setdefault(agent["workspace_id"], set()).add(status)
        by_pane[agent.get("pane_id")] = status
        changed |= publish("pane", agent, ACTION_ICONS.get(status, ACTION_ICONS["unknown"]))

    # agent.list omits shells and failed restores. One pane snapshot covers all
    # tabs, including inactive workspaces whose panes never have focused=true.
    by_tab = {}
    if any(space.get("active_tab_id") for space in spaces):
        for pane in request(socket_path, "pane.list", {})["panes"]:
            pid = pane["pane_id"]
            status = pane.get("agent_status", "unknown")
            if pane.get("restore_error"):
                status = "unavailable"
            elif pid in by_pane and status in ("idle", "working"):
                # Apply completion/timer detail only if the snapshots agree.
                detail = by_pane[pid]
                if (status, detail) in (("idle", "viewed"), ("working", "sleeping")):
                    status = detail
            if pane.get("tab_id"):
                key = (pane["workspace_id"], pane["tab_id"])
                by_tab.setdefault(key, set()).add(status)
            # A shell can retain the pane metadata of an agent that exited.
            tokens = pane.get("tokens") or {}
            if (pid not in by_pane and not pane.get("agent") and status == "unknown"
                    and tokens.get(ACTION_TOKEN) in ACTION_ICONS.values() and TITLE_TOKEN in tokens):
                request(socket_path, "pane.report_metadata", {
                    "pane_id": pid, "source": PIN_SOURCE, "tokens": {ACTION_TOKEN: None, TITLE_TOKEN: None},
                })
                changed = True

    for space in spaces:
        # Keep the workspace aggregate for counts, sorting and older servers.
        wid = space["workspace_id"]
        states = by_workspace.get(wid, set())
        status = space.get("agent_status")
        if status == "working" and "sleeping" in states and "working" not in states:
            status = "sleeping"
        if status == "idle" and "viewed" in states:
            status = "viewed"
        space["_hud_status"] = status
        selected = by_tab.get((wid, space.get("active_tab_id")))
        if selected:
            status = next((state for state in TAB_PRIORITY if state in selected), "unknown")
        changed |= publish("workspace", space, ACTION_ICONS.get(status, ACTION_ICONS["unknown"]))
    return changed


def sync_tokens(socket_path, wanted, pinned, break_text, pin_marker="",
                viewer_wid=None, viewer_badge=DEFAULT_VIEWER_BADGE, manage_viewer=False,
                git_sync_map=None, conflict_map=None, notes_map=None):
    pinned_ids = [space["workspace_id"] for space in wanted if pin_rank(space, pinned) is not None]
    pinned_set = set(pinned_ids)
    has_unpinned = len(pinned_ids) < len(wanted)
    break_target = pinned_ids[-1] if (pinned_ids and has_unpinned and break_text) else None
    changed = False
    for space in wanted:
        wid = space["workspace_id"]
        tokens = space.get("tokens") or {}
        updates = {}

        want_break = break_text if wid == break_target else None
        cur_break = tokens.get(PIN_BREAK_TOKEN)
        if want_break != cur_break:
            updates[PIN_BREAK_TOKEN] = want_break

        want_pin = pin_marker if (pin_marker and wid in pinned_set) else None
        cur_pin = tokens.get(PIN_TOKEN)
        if want_pin != cur_pin:
            updates[PIN_TOKEN] = want_pin

        if manage_viewer:
            want_car = viewer_badge if (viewer_wid and wid == viewer_wid) else None
            cur_car = tokens.get(VIEWER_TOKEN)
            if want_car != cur_car:
                updates[VIEWER_TOKEN] = want_car

        if git_sync_map is not None:
            want_sync = git_sync_map.get(wid) or None
            cur_sync = tokens.get(GIT_SYNC_TOKEN)
            if want_sync != cur_sync:
                updates[GIT_SYNC_TOKEN] = want_sync

        if conflict_map is not None:
            want_conf = conflict_map.get(wid) or None
            cur_conf = tokens.get(GIT_CONFLICT_TOKEN)
            if want_conf != cur_conf:
                updates[GIT_CONFLICT_TOKEN] = want_conf

        if notes_map is not None:
            label = str(space.get("label") or wid).strip()
            note_txt = notes_map.get(wid) or notes_map.get(label) or ""
            want_note = (f"✎ {note_txt[:22]}…" if len(note_txt) > 23 else f"✎ {note_txt}") if note_txt else None
            cur_note = tokens.get(NOTE_TOKEN)
            if want_note != cur_note:
                updates[NOTE_TOKEN] = want_note

        if updates:
            request(socket_path, "workspace.report_metadata", {
                "workspace_id": wid,
                "source": PIN_SOURCE,
                "tokens": updates,
            })
            changed = True
    return changed


def sync_pin_break(socket_path, wanted, pinned, break_text):
    return sync_tokens(socket_path, wanted, pinned, break_text)


def sync_viewer_only(socket_path, spaces, viewer_wid, viewer_badge=DEFAULT_VIEWER_BADGE):
    changed = False
    for space in spaces:
        wid = space["workspace_id"]
        tokens = space.get("tokens") or {}
        want = viewer_badge if (viewer_wid and wid == viewer_wid) else None
        if tokens.get(VIEWER_TOKEN) != want:
            request(socket_path, "workspace.report_metadata", {
                "workspace_id": wid,
                "source": PIN_SOURCE,
                "tokens": {VIEWER_TOKEN: want},
            })
            changed = True
    return changed


def pin_map_path(state_dir, key):
    return state_dir / (key + ".pin_map.json")


def load_pin_map(path):
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
    except (OSError, ValueError):
        pass
    return {}


def save_json_atomic(path, payload):
    tmp_path = path.with_suffix(path.suffix + ".tmp." + str(os.getpid()))
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def reconcile_renamed_pins(spaces, cfg, pin_map):
    """Keep STAR'ed workspaces pinned and alphabetically sorted when renamed."""
    pinned = list(cfg["pinned"])
    pinned_folded = {entry.casefold() for entry in pinned}
    live_labels = {}
    for space in spaces:
        wid = str(space.get("workspace_id", "")).strip()
        label = str(space.get("label") or wid).strip()
        live_labels[wid] = label

    pinned_changed = False
    for wid, label in live_labels.items():
        old_label = pin_map.get(wid)
        if not old_label or old_label == label:
            continue
        if old_label.casefold() not in pinned_folded:
            continue
        other_holds_old = any(
            other_wid != wid and other_label.casefold() == old_label.casefold()
            for other_wid, other_label in live_labels.items()
        )
        if not other_holds_old:
            pinned = [entry for entry in pinned if entry.casefold() != old_label.casefold()]
        pinned.append(label)
        pinned = sort_pinned_names(pinned)
        pinned_folded = {entry.casefold() for entry in pinned}
        pinned_changed = True

    if pinned_changed and cfg.get("path") is not None:
        raw_obj = dict(cfg["raw"]) if isinstance(cfg["raw"], dict) else {}
        raw_obj["pinned"] = pinned
        raw_obj.setdefault("break_text", cfg["break_text"])
        save_json_atomic(cfg["path"], raw_obj)

    next_map = {
        wid: old_label
        for wid, old_label in pin_map.items()
        if wid not in live_labels and old_label.casefold() in pinned_folded
    }
    for space in spaces:
        wid = str(space.get("workspace_id", "")).strip()
        if pin_rank(space, pinned) is not None:
            next_map[wid] = live_labels[wid]
    return pinned, next_map, pinned_changed


def run(environ, now=False):
    if not now:
        event = json.loads(environ["HERDR_PLUGIN_EVENT_JSON"])
        name = event.get("event", "")
        if name not in EVENTS and name not in {value.replace(".", "_") for value in EVENTS}:
            return False
    socket_path = resolve_socket_path(environ)
    state_dir = resolve_state_dir(environ)
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_config(environ)
    viewer_sock = cfg["viewer_status_socket"]
    viewer_status = read_viewer_status(viewer_sock) if viewer_sock else None
    viewer_wid = active_viewer_workspace(viewer_status)
    key = hashlib.sha256(socket_path.encode()).hexdigest()[:24]
    pm_path = pin_map_path(state_dir, key)
    with (state_dir / (key + ".lights.lock")).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Read after acquiring the lock: concurrent hooks and stale events
        # must always sort the current visible lights, not old event payloads.
        spaces = request(socket_path, "workspace.list", {})["workspaces"]
        agents = request(socket_path, "agent.list", {}).get("agents", [])
        icons_changed = cfg["action_icons"] and sync_action_icons(socket_path, spaces, agents, cfg["codex_wait_icon"])
        old_pin_map = load_pin_map(pm_path)
        pinned, next_pin_map, pinned_changed = reconcile_renamed_pins(spaces, cfg, old_pin_map)
        if next_pin_map != old_pin_map:
            save_json_atomic(pm_path, next_pin_map)
        wanted = ordered(spaces, agents, pinned)
        git_sync_map = collect_git_sync_map(spaces, agents=agents, state_dir=state_dir, key=key)
        conflict_map, _ = find_git_overlaps(spaces, agents=agents, state_dir=state_dir, key=key)
        notes_map = load_notes(environ)
        tokens_changed = sync_tokens(
            socket_path, wanted, pinned, cfg["break_text"],
            pin_marker=cfg["pin_marker"],
            viewer_wid=viewer_wid,
            viewer_badge=cfg["viewer_badge"],
            manage_viewer=bool(viewer_sock),
            git_sync_map=git_sync_map,
            conflict_map=conflict_map,
            notes_map=notes_map,
        )
        ids = [space["workspace_id"] for space in wanted]
        if ids == [space["workspace_id"] for space in spaces]:
            return icons_changed or tokens_changed or pinned_changed
        request(socket_path, "workspace.move_block", {
            "workspace_ids": ids, "before_workspace_id": None,
        })
        print("Status lights: " + ", ".join(
            str(space.get("label", space["workspace_id"])) + " (" +
            str(space.get("agent_status", "unknown")) + ")" for space in wanted
            if pin_rank(space, pinned) is None and RANKS.get(space.get("agent_status"), 4) < 2), flush=True)
        return True


def toggle_pin(environ):
    socket_path = resolve_socket_path(environ)
    state_dir = resolve_state_dir(environ)
    state_dir.mkdir(parents=True, exist_ok=True)
    config_dir = resolve_config_dir(environ)
    if config_dir is None:
        config_dir = Path.home() / ".config" / "herdr" / "plugins" / "config" / "pi.attention-spaces"
    config_dir.mkdir(parents=True, exist_ok=True)
    cfg = load_config(environ)
    pin_path = cfg["path"] or (config_dir / "pinned.json")
    key = hashlib.sha256(socket_path.encode()).hexdigest()[:24]
    pm_path = pin_map_path(state_dir, key)
    with (state_dir / (key + ".lights.lock")).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        spaces = request(socket_path, "workspace.list", {})["workspaces"]
        agents = request(socket_path, "agent.list", {}).get("agents", [])
        target_wid = (environ.get("HERDR_WORKSPACE_ID")
                      or environ.get("HERDR_ACTIVE_WORKSPACE_ID")
                      or next((s["workspace_id"] for s in spaces if s.get("focused")), None))
        target = next((s for s in spaces if s["workspace_id"] == target_wid), None)
        if target is None:
            raise RuntimeError("No target workspace found to pin or unpin")
        label = str(target.get("label") or target["workspace_id"]).strip()
        pinned = list(cfg["pinned"])
        idx = pin_rank(target, pinned)
        if idx is not None:
            pinned.pop(idx)
            action = "Unpinned"
        else:
            pinned.append(label)
            action = "Pinned"
        pinned = sort_pinned_names(pinned)
        raw_obj = dict(cfg["raw"]) if isinstance(cfg["raw"], dict) else {}
        raw_obj["pinned"] = pinned
        raw_obj.setdefault("break_text", cfg["break_text"])
        save_json_atomic(pin_path, raw_obj)

        old_pin_map = load_pin_map(pm_path)
        pinned_folded = {entry.casefold() for entry in pinned}
        next_pin_map = {
            wid: old_label
            for wid, old_label in old_pin_map.items()
            if old_label.casefold() in pinned_folded
        }
        for space in spaces:
            wid = str(space.get("workspace_id", "")).strip()
            if pin_rank(space, pinned) is not None:
                next_pin_map[wid] = str(space.get("label") or wid).strip()
            else:
                next_pin_map.pop(wid, None)
        if next_pin_map != old_pin_map:
            save_json_atomic(pm_path, next_pin_map)

        viewer_sock = cfg["viewer_status_socket"]
        viewer_status = read_viewer_status(viewer_sock) if viewer_sock else None
        viewer_wid = active_viewer_workspace(viewer_status)
        wanted = ordered(spaces, agents, pinned)
        sync_tokens(
            socket_path, wanted, pinned, cfg["break_text"],
            pin_marker=cfg["pin_marker"],
            viewer_wid=viewer_wid,
            viewer_badge=cfg["viewer_badge"],
            manage_viewer=bool(viewer_sock),
        )
        ids = [space["workspace_id"] for space in wanted]
        if ids != [space["workspace_id"] for space in spaces]:
            request(socket_path, "workspace.move_block", {
                "workspace_ids": ids, "before_workspace_id": None,
            })
        notify(socket_path, f"{action}: {label}", f"{len(pinned)} pinned at top")
        print(f"{action}: {label} ({len(pinned)} pinned)", flush=True)
        return action


def push_viewer(environ):
    socket_path = resolve_socket_path(environ)
    cfg = load_config(environ)
    viewer_sock = cfg["viewer_status_socket"]
    if not viewer_sock:
        notify(socket_path, "Viewer bridge not configured", "Set viewer_status_socket in pinned.json")
        return False
    spaces = request(socket_path, "workspace.list", {})["workspaces"]
    agents = request(socket_path, "agent.list", {}).get("agents", [])
    target_wid = (environ.get("HERDR_ACTIVE_WORKSPACE_ID")
                  or environ.get("HERDR_WORKSPACE_ID")
                  or next((s["workspace_id"] for s in spaces if s.get("focused")), None))
    active_pid = environ.get("HERDR_ACTIVE_PANE_ID") or environ.get("HERDR_PANE_ID")
    ws = next((s for s in spaces if s["workspace_id"] == target_wid), None)
    label = str(ws.get("label") or target_wid or "workspace") if ws else (target_wid or "workspace")

    mine = [a for a in agents if a.get("workspace_id") == target_wid and a.get("pane_id")]
    if not mine:
        notify(socket_path, f"No agent pane in {label}", "Start an agent tab to display on viewer")
        return False
    active_tab = ws.get("active_tab_id") if ws else None
    mine.sort(key=lambda a: (
        0 if a.get("pane_id") == active_pid else 1,
        0 if a.get("agent_status") == "blocked" else 1,
        0 if active_tab and a.get("tab_id") == active_tab else 1,
        0 if a.get("agent_status") == "working" else 1,
        -(a.get("state_change_seq") or 0),
    ))
    pane_id = mine[0]["pane_id"]
    sel = unix_http_json(viewer_sock, "POST", "/select", {"pane": pane_id}, timeout=1.5)
    if not sel or sel["status"] != 200:
        err = (sel or {}).get("body", {}).get("message", "viewer bridge unreachable or no active session")
        notify(socket_path, f"{cfg['viewer_badge']} push failed", str(err))
        return False
    unix_http_json(viewer_sock, "POST", "/screen", {"screen": "panes"}, timeout=1.5)
    sync_viewer_only(socket_path, spaces, target_wid, viewer_badge=cfg["viewer_badge"])
    notify(socket_path, f"Sent to {cfg['viewer_badge']}: {label}", pane_id)
    print(f"Sent to {cfg['viewer_badge']}: {label} ({pane_id})", flush=True)
    return True


def detect_stale_herdr_clients(proc_root="/proc", bin_path="/usr/bin/herdr"):
    """Return PIDs of attached herdr client processes whose binary on disk was replaced."""
    if not os.path.isdir(proc_root) or not os.path.exists(bin_path):
        return []
    stale = []
    try:
        for entry in os.listdir(proc_root):
            if not entry.isdigit():
                continue
            pdir = os.path.join(proc_root, entry)
            try:
                with open(os.path.join(pdir, "cmdline"), "rb") as f:
                    args = [part.decode("utf-8", errors="replace") for part in f.read().split(b"\x00") if part]
                if not args:
                    continue
                if os.path.basename(args[0]) != "herdr":
                    continue
                # Skip headless server / remote-bridge / CLI subcommands; attached interactive clients
                # run as `herdr` or `herdr --remote ...` or `herdr --session ...`
                if len(args) > 1 and args[1] in ("server", "remote-client-bridge"):
                    continue
                exe_target = os.readlink(os.path.join(pdir, "exe"))
                if exe_target.endswith(" (deleted)"):
                    stale.append(int(entry))
            except OSError:
                continue
    except OSError:
        return []
    return sorted(stale)


def check_and_notify_stale_client(socket_path, state_dir, proc_root="/proc", bin_path="/usr/bin/herdr"):
    stale = detect_stale_herdr_clients(proc_root=proc_root, bin_path=bin_path)
    if not stale:
        return False
    marker_path = state_dir / "stale_client_notified.json"
    try:
        st = os.stat(bin_path)
        sig = f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}"
    except OSError:
        return True
    prev = {}
    if marker_path.is_file():
        try:
            prev = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            prev = {}
    if prev.get("sig") != sig or set(stale) - set(prev.get("pids") or []):
        notify(
            socket_path,
            "Herdr client outdated",
            "Run Ctrl+Space d then herdr to load new client",
        )
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            save_json_atomic(marker_path, {"sig": sig, "pids": stale})
        except OSError:
            pass
    return True


WEEK_SECONDS = 7 * 86400
PROVIDERS = ("Codex", "Grok", "Claude")


def _seconds(value):
    """Decode provider timestamps. Shepr's millisecond fields are handled separately."""
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (OSError, ValueError, OverflowError):
            return None
    if type(value) in (int, float):
        return value
    return None


def _tail_records(path, marker, limit):
    """Skip unrelated history, torn writes and incomplete first records."""
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - limit))
            lines = stream.read(limit).splitlines()
    except OSError:
        return
    for line in reversed(lines):
        if marker not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict):
            yield record


def _codex_rollouts(root, now):
    # An older session can still be the one getting new messages.
    recent = []
    for offset in range(8):
        day = datetime.fromtimestamp(now - offset * 86400, timezone.utc)
        for path in (root / day.strftime("%Y/%m/%d")).glob("rollout-*.jsonl"):
            try:
                recent.append((path.stat().st_mtime, path))
            except OSError:
                continue
    return [path for _, path in sorted(recent, reverse=True)[:12]]


def read_subscription_pace(now_s=None, home=None):
    """Weekly time elapsed minus quota used, in percentage points per provider."""
    now = time.time() if now_s is None else now_s
    home = Path.home() if home is None else Path(home)
    latest = {}

    def record(name, timestamp, used, reset, scale=1):
        if not all(type(v) in (float, int) for v in (timestamp, used, reset)):
            return False
        if not (0 <= used <= scale and now < reset <= now + WEEK_SECONDS
                and reset - WEEK_SECONDS <= timestamp <= now + 60):
            return False
        if name not in latest or timestamp > latest[name][0]:
            latest[name] = (timestamp, used / scale, reset)
        return True

    samples = home / ".local/state/shepr/usage-samples.jsonl"
    keys = {name.lower() + "|Weekly (7-day)": name for name in PROVIDERS}
    for row in _tail_records(samples, b"|Weekly (7-day)", 131072):
        key = row.get("key")
        if not isinstance(key, str) or key not in keys:
            continue
        ts, reset = row.get("ts"), row.get("resets")
        if all(type(v) in (int, float) and 0 < v < 1e15 for v in (ts, reset)):
            record(keys[key], ts / 1000, row.get("pct"), reset / 1000)

    status = home / ".claude/MEMORY/State/statusline-input.json"
    try:
        weekly = json.loads(status.read_bytes())["rate_limits"]["seven_day"]
        record("Claude", status.stat().st_mtime, weekly["used_percentage"],
               _seconds(weekly["resets_at"]), 100)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass

    for path in _codex_rollouts(home / ".codex/sessions", now):
        for row in _tail_records(path, b'"token_count"', 262144):
            payload = row.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            limits = payload.get("rate_limits")
            if not isinstance(limits, dict) or limits.get("limit_id") not in (None, "codex"):
                continue
            windows = (limits.get("primary"), limits.get("secondary"))
            if any(record("Codex", _seconds(row.get("timestamp")), window.get("used_percent"),
                          _seconds(window.get("resets_at")), 100)
                   for window in windows
                   if isinstance(window, dict) and window.get("window_minutes") == 10080):
                break

    log = home / ".grok/logs/unified.jsonl"
    for row in _tail_records(log, b"billing: fetched credits config", 2_000_000):
        if row.get("msg") != "billing: fetched credits config":
            continue
        try:
            cfg = row["ctx"]["config"]
            period = cfg.get("currentPeriod") or {}
            kind = str(period.get("type") or "").upper()
            if kind and "WEEK" not in kind:
                continue
            reset = _seconds(period.get("end") or cfg.get("billingPeriodEnd"))
            if record("Grok", _seconds(row.get("ts")), cfg.get("creditUsagePercent"), reset, 100):
                break
        except (KeyError, TypeError, AttributeError):
            continue

    def label(name):
        if name not in latest:
            return name + " ?"
        timestamp, fraction, reset = latest[name]
        pace = round((1 - (reset - now) / WEEK_SECONDS - fraction) * 100)
        prefix = "~" if now - timestamp > 86400 else ""
        signed = f"{pace:+d}" if pace else "0"
        return f"{name} {prefix}{signed}%"

    return "SUB " + " · ".join(label(name) for name in PROVIDERS)


def format_hud(spaces, viewer_status=None, viewer_badge=DEFAULT_VIEWER_BADGE, stale_client=False,
               sub_pace=None, action_icons=False):
    counts = {"blocked": 0, "done": 0, "working": 0}
    if action_icons:
        counts["sleeping"] = 0
    for space in spaces:
        st = space.get("agent_status")
        if action_icons and st == "working":
            if "_hud_status" in space:
                st = space["_hud_status"]
            elif (space.get("tokens") or {}).get(ACTION_TOKEN) == ACTION_ICONS["sleeping"]:
                st = "sleeping"
        if st in counts:
            counts[st] += 1
    icons = ACTION_ICONS if action_icons else {"blocked": "×", "done": "✓", "working": "◐"}
    light_parts = [f"{icons[state]}{count}" for state, count in counts.items() if count]
    # Each full-width action glyph uses a second terminal column.
    limit = MAX_HUD_CHARS - (len(light_parts) if action_icons else 0)
    segments = [" ".join(light_parts) if light_parts else "○"]

    if stale_client:
        segments.append("↻CLI")

    if isinstance(viewer_status, dict):
        if viewer_status.get("car_online"):
            if viewer_status.get("screen") == "core":
                segments.append(f"{viewer_badge} Core")
            elif viewer_status.get("active_label"):
                lbl = str(viewer_status["active_label"]).strip()
                if len(lbl) > 16:
                    lbl = lbl[:15] + "…"
                segments.append(f"{viewer_badge} {lbl}")
            else:
                segments.append(f"{viewer_badge} live")
        elif viewer_status.get("relay_connected") and viewer_status.get("active"):
            segments.append(f"{viewer_badge} rdy")

        pulse = viewer_status.get("core_pulse")
        if isinstance(pulse, dict) and isinstance(pulse.get("score"), (int, float)):
            score = int(round(pulse["score"]))
            red = int(pulse.get("red") or 0)
            amber = int(pulse.get("amber") or 0)
            grade = str(pulse.get("grade") or "").strip()
            tag = f"CORE {score}%"
            if red > 0:
                tag += f" R{red}"
            elif amber > 0:
                tag += f" A{amber}"
            elif grade:
                tag += f" {grade}"
            segments.append(tag)

    text = " │ ".join(segments)
    if sub_pace:
        # Herdr clips a command at 80 characters. Reserve the provider names
        # and numbers first, even with an active project or three busy counts.
        if len(text) + 3 + len(sub_pace) > limit:
            sub_pace = sub_pace.replace(" · ", " ")
        space = limit - len(sub_pace) - 3
        if len(text) > space and len(segments) > 1:
            for i, part in enumerate(segments):
                if part.startswith(viewer_badge + " "):
                    segments[i] = viewer_badge
                    break
            text = " │ ".join(segments)
        if len(text) > space:
            text = " ".join(segments)
        if len(text) > space:
            text = text[:space - 1].rstrip() + "…"
        text += " │ " + sub_pace
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return text


def hud_workspaces(socket_path, state_dir, action_icons, codex_wait_icon=False):
    # Seed on attach and recover missed events. Never wait behind a sorting hook.
    if action_icons:
        state_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(socket_path.encode()).hexdigest()[:24]
        with (state_dir / (key + ".lights.lock")).open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                spaces = request(socket_path, "workspace.list", {})["workspaces"]
                agents = request(socket_path, "agent.list", {}).get("agents", [])
                sync_action_icons(socket_path, spaces, agents, codex_wait_icon)
                return spaces
    return request(socket_path, "workspace.list", {})["workspaces"]


def run_hud(environ):
    socket_path = resolve_socket_path(environ)
    state_dir = resolve_state_dir(environ)
    cfg = load_config(environ)
    spaces = hud_workspaces(socket_path, state_dir, cfg["action_icons"], cfg["codex_wait_icon"])
    viewer_sock = cfg["viewer_status_socket"]
    viewer_status = read_viewer_status(viewer_sock) if viewer_sock else None
    if viewer_sock:
        viewer_wid = active_viewer_workspace(viewer_status)
        try:
            sync_viewer_only(socket_path, spaces, viewer_wid, viewer_badge=cfg["viewer_badge"])
        except (OSError, ValueError, RuntimeError):
            pass
    stale_client = check_and_notify_stale_client(socket_path, state_dir)
    sub_pace = read_subscription_pace()
    out = format_hud(
        spaces,
        viewer_status,
        viewer_badge=cfg["viewer_badge"],
        stale_client=stale_client,
        sub_pace=sub_pace,
        action_icons=cfg["action_icons"],
    )
    print(out, flush=True)
    return out


def score_agent_call(agent_status, ctx_pct, turn_count):
    if agent_status == "blocked":
        return "HAND OFF" if (ctx_pct is not None and ctx_pct >= 80) else "WATCH"
    if ctx_pct is not None:
        if ctx_pct >= 88:
            return "HAND OFF"
        if ctx_pct >= 72:
            return "COMPACT"
    if turn_count is not None and turn_count >= 45:
        return "COMPACT"
    if agent_status == "working":
        return "RUN"
    if agent_status == "done":
        return "STOP"
    return "WATCH"


def read_claude_transcript_stats(cwd):
    """Best-effort context % and turn count from newest Claude Code jsonl for cwd."""
    if not cwd:
        return None, None
    slug = cwd.replace("/", "-")
    proj_dir = Path.home() / ".claude" / "projects" / slug
    if not proj_dir.is_dir():
        return None, None
    try:
        files = sorted(proj_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            return None, None
        newest = files[0]
        with newest.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 131072))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
        turns = 0
        last_tokens = None
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("type") == "assistant":
                turns += 1
                msg = rec.get("message") or {}
                usage = msg.get("usage") or {}
                tok = (
                    (usage.get("input_tokens") or 0)
                    + (usage.get("cache_read_input_tokens") or 0)
                    + (usage.get("cache_creation_input_tokens") or 0)
                )
                if tok > 0:
                    last_tokens = tok
        ctx_pct = min(100, int(round((last_tokens / 200000.0) * 100.0))) if last_tokens else None
        return ctx_pct, turns or None
    except OSError:
        return None, None


def run_wall(environ):
    socket_path = resolve_socket_path(environ)
    spaces = request(socket_path, "workspace.list", {})["workspaces"]
    agents = request(socket_path, "agent.list", {}).get("agents", [])
    ws_labels = {s["workspace_id"]: str(s.get("label") or s["workspace_id"]) for s in spaces}
    rows = []
    rank = {"blocked": 0, "working": 1, "done": 2, "idle": 3, "unknown": 4}
    agents_sorted = sorted(agents, key=lambda a: (rank.get(a.get("agent_status"), 4), -(a.get("state_change_seq") or 0)))
    for a in agents_sorted:
        wid = a.get("workspace_id", "")
        pid = a.get("pane_id", "")
        st = a.get("agent_status", "unknown")
        agent_name = a.get("agent") or "agent"
        cwd = a.get("cwd") or ""
        ctx_pct, turns = read_claude_transcript_stats(cwd) if agent_name == "claude" else (None, None)
        call = score_agent_call(st, ctx_pct, turns)
        ctx_str = f"{ctx_pct:3d}%" if ctx_pct is not None else "  - "
        trn_str = f"{turns:2d}t" if turns is not None else " - "
        rows.append(f"{pid}\t{call:<8}  {st:<7}  ctx {ctx_str}  {trn_str}  {ws_labels.get(wid, wid):<24}  ({agent_name})  {cwd}")
    for r in rows:
        print(r)
    return rows


def run_overlap(environ):
    socket_path = resolve_socket_path(environ)
    spaces = request(socket_path, "workspace.list", {})["workspaces"]
    agents = request(socket_path, "agent.list", {}).get("agents", [])
    _, overlaps = find_git_overlaps(spaces, agents=agents, ttl=0)
    for item in overlaps:
        owners_str = ", ".join(f"{lbl} ({wid})" for wid, lbl, _ in item["owners"])
        first_wid = item["owners"][0][0]
        print(f"{first_wid}\t⚠ {item['file']}  <->  {owners_str}")
    return overlaps


def set_note(environ, wid=None, note_text=None):
    socket_path = resolve_socket_path(environ)
    spaces = request(socket_path, "workspace.list", {})["workspaces"]
    target_wid = (wid
                  or environ.get("HERDR_WORKSPACE_ID")
                  or environ.get("HERDR_ACTIVE_WORKSPACE_ID")
                  or next((s["workspace_id"] for s in spaces if s.get("focused")), None))
    ws = next((s for s in spaces if s["workspace_id"] == target_wid), None)
    if not ws:
        raise RuntimeError("No target workspace for sticky note")
    label = str(ws.get("label") or target_wid).strip()
    path = notes_file_path(environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    notes = load_notes(environ)
    clean = (note_text or "").strip()
    if clean:
        notes[label] = clean
        msg = f"Note saved: {label}"
    else:
        notes.pop(label, None)
        notes.pop(target_wid, None)
        msg = f"Note cleared: {label}"
    save_json_atomic(path, notes)
    run(environ, now=True)
    notify(socket_path, msg, clean or None)
    return notes


if __name__ == "__main__":
    try:
        if "--toggle-pin" in sys.argv:
            toggle_pin(os.environ)
        elif "--push-viewer" in sys.argv:
            if not push_viewer(os.environ):
                sys.exit(1)
        elif "--hud" in sys.argv:
            run_hud(os.environ)
        elif "--wall" in sys.argv:
            run_wall(os.environ)
        elif "--overlap" in sys.argv:
            run_overlap(os.environ)
        elif "--set-note" in sys.argv:
            idx = sys.argv.index("--set-note")
            val = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else ""
            set_note(os.environ, note_text=val)
        else:
            run(os.environ, now="--now" in sys.argv or "--sweep" in sys.argv)
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print("Status lights: " + str(error), file=sys.stderr)
        sys.exit(1)
