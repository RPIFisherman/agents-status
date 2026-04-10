#!/usr/bin/env python3
"""
Agent Status Dashboard v2 — FastAPI server.

Reads tmux pane info + hook-written status files, enriches with git context
and Claude session data, serves a live dashboard at http://localhost:7890.

Usage:
    cd ~/projects/agents-status && python3 server.py
    PORT=9999 python3 server.py
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import re
import subprocess
import time
from collections import deque
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

# ── configuration ────────────────────────────────────────────────────

PORT = int(os.environ.get("PORT", 7890))
STATUS_DIR = pathlib.Path(
    os.environ.get("XDG_RUNTIME_DIR", "/tmp")
) / "tmux-agent-status"
CONF_DIR = pathlib.Path(
    os.environ.get("XDG_CONFIG_HOME", pathlib.Path.home() / ".config")
) / "tmux-agent-status" / "agents"
CLAUDE_DIR = pathlib.Path.home() / ".claude"
SHELL_RE = re.compile(r"^(bash|zsh|fish|sh|dash|ksh|tmux|screen|nvim|vim)$", re.I)
STATIC_DIR = pathlib.Path(__file__).parent

HISTORY_INTERVAL = 30        # seconds between snapshots
HISTORY_MAX_AGE = 86400      # keep 24h of history
ACTIVITY_MAX = 100           # max activity log entries

# ── agent config loader ──────────────────────────────────────────────

def load_agent_configs() -> dict[str, dict]:
    agents: dict[str, dict] = {}
    if not CONF_DIR.is_dir():
        return agents
    for conf in sorted(CONF_DIR.glob("*.conf")):
        cfg: dict[str, str] = {}
        for line in conf.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
        name = cfg.get("name", "")
        if name:
            agents[name] = {
                "abbrev": cfg.get("abbrev", "??"),
                "process_names": [
                    p.strip()
                    for p in cfg.get("process_names", "").split(",")
                    if p.strip()
                ],
                "identity_hints": [
                    h.strip()
                    for h in cfg.get("identity_hints", "").split(",")
                    if h.strip()
                ],
                "wait_patterns": cfg.get("wait_patterns", "").strip(),
                "done_patterns": cfg.get("done_patterns", "").strip(),
                "err_patterns": cfg.get("err_patterns", "").strip(),
                "binary_status": cfg.get("binary_status", "false").lower() == "true",
            }
    return agents

# ── tmux queries ─────────────────────────────────────────────────────

SEP = "__OCSEP_9b2f6f__"
FMT = SEP.join([
    "#{session_name}", "#{window_index}", "#{window_name}",
    "#{pane_index}", "#{pane_id}", "#{pane_pid}",
    "#{@agent_label}", "#{pane_title}", "#{pane_current_command}",
    "#{pane_current_path}",
])

def tmux_panes() -> list[dict[str, str]]:
    try:
        out = subprocess.check_output(
            ["tmux", "list-panes", "-a", "-F", FMT],
            text=True, timeout=5,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return []
    panes = []
    for line in out.strip().splitlines():
        parts = line.split(SEP)
        if len(parts) < 10:
            continue
        panes.append({
            "session": parts[0],
            "window_index": parts[1],
            "window_name": parts[2],
            "pane_index": parts[3],
            "pane_id": parts[4],
            "pane_pid": parts[5],
            "agent_label": parts[6],
            "pane_title": parts[7],
            "current_cmd": parts[8],
            "cwd": parts[9],
        })
    return panes

# ── status file reader ───────────────────────────────────────────────

def read_status_file(
    pane_id: str, current_cmd: str
) -> dict[str, Any] | None:
    safe = pane_id.replace("%", "_")
    path = STATUS_DIR / safe
    if not path.is_file():
        return None
    try:
        raw = path.read_text().strip()
        parts = raw.split("\t")
        if len(parts) < 3:
            return None
        agent, status, ts = parts[0], parts[1], int(parts[2])
        context = parts[3] if len(parts) > 3 else ""
    except (ValueError, OSError):
        return None
    if status not in ("WAIT", "ERR", "DONE", "WORK", "IDLE"):
        return None
    now = time.time()
    if SHELL_RE.match(current_cmd) and (now - ts) > 60:
        path.unlink(missing_ok=True)
        return None
    return {"agent": agent, "status": status, "ts": ts, "context": context}

# ── agent detection ──────────────────────────────────────────────────

WRAPPER_RE = re.compile(r"^(node|python3?|java|ruby|deno|bun)$", re.I)

_descendant_cache: dict[str, tuple[float, set[str]]] = {}

def _get_descendant_commands(pane_pid: str) -> set[str]:
    """Get all command/arg names in the process tree under pane_pid.

    Returns a set of lowercase tokens that includes both the comm field
    AND basenames from the full cmdline.  This catches Node-wrapped CLIs
    where comm='MainThread' but args contain '/path/to/gemini'.
    Cached 10s.
    """
    now = time.time()
    cached = _descendant_cache.get(pane_pid)
    if cached and now - cached[0] < 10:
        return cached[1]
    tokens: set[str] = set()
    try:
        # Use args format to get full command line
        out = subprocess.check_output(
            ["ps", "-eo", "pid=,ppid=,comm=,args="], text=True, timeout=3,
        )
    except subprocess.SubprocessError:
        _descendant_cache[pane_pid] = (now, tokens)
        return tokens
    ppid_int = int(pane_pid)
    children: dict[int, list[tuple[int, str, str]]] = {}
    for line in out.strip().splitlines():
        parts = line.split(None, 3)
        if len(parts) >= 3:
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
                comm = parts[2]
                args = parts[3] if len(parts) > 3 else ""
                children.setdefault(ppid, []).append((pid, comm, args))
            except ValueError:
                continue
    # BFS from root
    queue = list(children.get(ppid_int, []))
    visited: set[int] = set()
    while queue:
        pid, comm, args = queue.pop(0)
        if pid in visited:
            continue
        visited.add(pid)
        tokens.add(comm.lower())
        # Extract basenames from args (catches node /path/to/gemini)
        for arg in args.split():
            basename = pathlib.PurePosixPath(arg).name.lower()
            # strip common extensions/flags
            basename = basename.split(":")[0]
            if basename and not basename.startswith("-"):
                tokens.add(basename)
        queue.extend(children.get(pid, []))
    _descendant_cache[pane_pid] = (now, tokens)
    return tokens

def detect_agent_kind(
    pane: dict[str, str], agents: dict[str, dict]
) -> str | None:
    cmd = pane["current_cmd"].lower()
    is_shell = bool(SHELL_RE.match(pane["current_cmd"]))

    # 1. Direct process name match
    for name, cfg in agents.items():
        for proc in cfg["process_names"]:
            if proc.lower() == cmd:
                return name

    if is_shell:
        return None

    # 2. Wrapper process (node, python, etc.) — walk process tree
    if WRAPPER_RE.match(pane["current_cmd"]) and pane.get("pane_pid"):
        descendants = _get_descendant_commands(pane["pane_pid"])
        if descendants:
            for name, cfg in agents.items():
                for proc in cfg["process_names"]:
                    if proc.lower() in descendants:
                        return name

    # 3. Identity hints in title + label
    title = pane["pane_title"].lower()
    label = pane["agent_label"].lower()
    search_text = f"{cmd} {title} {label}"
    for name, cfg in agents.items():
        for hint in cfg["identity_hints"]:
            if hint.lower() in search_text:
                return name
    return None

_capture_cache: dict[str, tuple[float, str]] = {}

def _capture_pane(pane_id: str) -> str:
    """Capture last 30 lines of a tmux pane.  Cached 5s."""
    now = time.time()
    cached = _capture_cache.get(pane_id)
    if cached and now - cached[0] < 5:
        return cached[1]
    try:
        text = subprocess.check_output(
            ["tmux", "capture-pane", "-p", "-J", "-t", pane_id, "-S", "-30"],
            text=True, timeout=3,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        text = ""
    _capture_cache[pane_id] = (now, text)
    return text

def infer_status(
    pane: dict[str, str], kind: str | None, agents_cfg: dict[str, dict]
) -> str:
    """Infer status when no hook file exists.

    Uses regex patterns from agent configs (same as .tmux-agent-status.sh
    status_for()), falling back to WORK/IDLE by process type.
    """
    if SHELL_RE.match(pane["current_cmd"]):
        return "IDLE"
    if not kind:
        return "WORK"
    cfg = agents_cfg.get(kind, {})
    # binary_status agents: just WORK if process running, no regex
    if cfg.get("binary_status"):
        return "WORK"
    wait_pat = cfg.get("wait_patterns", "")
    done_pat = cfg.get("done_patterns", "")
    err_pat = cfg.get("err_patterns", "")
    if not (wait_pat or done_pat or err_pat):
        return "WORK"
    # Capture pane content and run patterns (same order as tmux reader)
    text = _capture_pane(pane["pane_id"])
    if not text:
        return "WORK"
    bottom = "\n".join(text.strip().splitlines()[-18:]).lower()
    try:
        if wait_pat and re.search(wait_pat, bottom, re.I):
            return "WAIT"
        if err_pat and re.search(err_pat, bottom, re.I):
            return "ERR"
        if done_pat and re.search(done_pat, text.strip(), re.I):
            return "DONE"
    except re.error:
        pass
    return "WORK"

# ── git context ──────────────────────────────────────────────────────

_git_cache: dict[str, tuple[float, dict]] = {}

def get_git_context(cwd: str) -> dict[str, str]:
    now = time.time()
    cached = _git_cache.get(cwd)
    if cached and now - cached[0] < 30:
        return cached[1]
    result = {"repo": "", "branch": ""}
    try:
        root = subprocess.check_output(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            text=True, timeout=3, stderr=subprocess.DEVNULL,
        ).strip()
        result["repo"] = pathlib.Path(root).name
        result["branch"] = subprocess.check_output(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            text=True, timeout=3, stderr=subprocess.DEVNULL,
        ).strip()
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    _git_cache[cwd] = (now, result)
    return result

# ── Claude session / task summary ────────────────────────────────────

_task_cache: dict[int, tuple[float, str]] = {}

def _find_child_pid(parent_pid: str, target_cmd: str) -> int | None:
    """Walk process tree to find a child matching target_cmd."""
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid=,ppid=,comm="],
            text=True, timeout=3,
        )
    except subprocess.SubprocessError:
        return None
    ppid = int(parent_pid)
    # BFS through children
    children = {}
    for line in out.strip().splitlines():
        parts = line.split()
        if len(parts) >= 3:
            try:
                children.setdefault(int(parts[1]), []).append(
                    (int(parts[0]), parts[2])
                )
            except ValueError:
                continue
    queue = children.get(ppid, [])
    visited = set()
    while queue:
        pid, comm = queue.pop(0)
        if pid in visited:
            continue
        visited.add(pid)
        if comm.lower() == target_cmd.lower():
            return pid
        queue.extend(children.get(pid, []))
    return None

def _encode_project_path(cwd: str) -> str:
    return cwd.replace("/", "-").replace(".", "-")

OPENCLAW_DB = pathlib.Path.home() / ".openclaw" / "tasks" / "runs.sqlite"
_openclaw_cache: tuple[float, str, str] = (0.0, "", "")

def get_openclaw_summary(pane_id: str) -> tuple[str, str]:
    """Read latest task from OpenClaw's SQLite DB + TUI status line.

    Returns (task_summary, tui_info).
    """
    global _openclaw_cache
    now = time.time()
    if now - _openclaw_cache[0] < 15:
        return _openclaw_cache[1], _openclaw_cache[2]

    task_text = ""
    tui_info = ""

    # 1. SQLite: latest running or most recent task
    if OPENCLAW_DB.is_file():
        try:
            import sqlite3
            db = sqlite3.connect(
                f"file:{OPENCLAW_DB}?mode=ro", uri=True, timeout=2
            )
            db.row_factory = sqlite3.Row
            # prefer running, then most recent
            row = db.execute(
                "SELECT agent_id, label, status, progress_summary "
                "FROM task_runs ORDER BY "
                "CASE status WHEN 'running' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, "
                "last_event_at DESC LIMIT 1"
            ).fetchone()
            if row:
                parts = []
                if row["label"]:
                    parts.append(row["label"])
                if row["status"] and row["status"] != "succeeded":
                    parts.append(f"[{row['status']}]")
                if row["progress_summary"]:
                    parts.append(f"- {row['progress_summary'][:60]}")
                task_text = " ".join(parts)
                if row["agent_id"] and row["agent_id"] not in task_text.lower():
                    task_text = f"{row['agent_id']}: {task_text}"
            db.close()
        except Exception:
            pass

    # 2. TUI status line: capture bottom of the pane
    try:
        cap = subprocess.check_output(
            ["tmux", "capture-pane", "-p", "-t", pane_id, "-S", "-8"],
            text=True, timeout=2,
        )
        for line in reversed(cap.strip().splitlines()):
            line = line.strip()
            if not line or line.startswith("─"):
                continue
            # look for the status line: "agent X | session Y | model Z | tokens N"
            if "agent" in line.lower() and "|" in line:
                # parse model + tokens
                segments = [s.strip() for s in line.split("|")]
                info_parts = []
                for seg in segments:
                    seg_l = seg.lower()
                    if seg_l.startswith("agent"):
                        info_parts.append(seg)
                    elif "token" in seg_l:
                        info_parts.append(seg)
                    elif "/" in seg and ("openrouter" in seg_l or "anthropic" in seg_l or "nvidia" in seg_l or "google" in seg_l):
                        # model name — extract just the model part
                        model = seg.split("/")[-1].split(":")[0] if "/" in seg else seg
                        info_parts.append(model)
                tui_info = " | ".join(info_parts)
                break
    except (subprocess.SubprocessError, FileNotFoundError):
        pass

    if len(task_text) > 120:
        task_text = task_text[:117] + "..."
    _openclaw_cache = (now, task_text, tui_info)
    return task_text, tui_info

def get_task_summary(pane_pid: str, kind: str, pane_id: str = "") -> str:
    """Extract task info for any supported agent."""
    # OpenClaw: read from SQLite DB
    if kind == "openclaw":
        summary, _ = get_openclaw_summary(pane_id)
        return summary

    if kind != "claude":
        return ""
    # Find claude child process
    claude_pid = _find_child_pid(pane_pid, "claude")
    if not claude_pid:
        return ""
    now = time.time()
    cached = _task_cache.get(claude_pid)
    if cached and now - cached[0] < 30:
        return cached[1]
    # Find session file
    session_dir = CLAUDE_DIR / "sessions"
    session_file = session_dir / f"{claude_pid}.json"
    if not session_file.is_file():
        _task_cache[claude_pid] = (now, "")
        return ""
    try:
        meta = json.loads(session_file.read_text())
        session_id = meta.get("sessionId", "")
        cwd = meta.get("cwd", "")
    except (json.JSONDecodeError, OSError):
        _task_cache[claude_pid] = (now, "")
        return ""
    if not session_id or not cwd:
        return ""
    # Find JSONL
    project_key = _encode_project_path(cwd)
    jsonl_path = CLAUDE_DIR / "projects" / project_key / f"{session_id}.jsonl"
    if not jsonl_path.is_file():
        _task_cache[claude_pid] = (now, "")
        return ""
    # Read last user message (scan last 50 lines for efficiency)
    try:
        lines = jsonl_path.read_text().strip().splitlines()
        last_human = ""
        for line in reversed(lines[-50:]):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("type") == "human":
                msg = entry.get("message", "")
                if isinstance(msg, list):
                    for part in msg:
                        if isinstance(part, dict) and part.get("type") == "text":
                            last_human = part["text"]
                            break
                elif isinstance(msg, str):
                    last_human = msg
                if last_human:
                    break
        # Clean up: strip system reminder tags, truncate
        last_human = re.sub(r"<system-reminder>.*?</system-reminder>", "", last_human, flags=re.DOTALL).strip()
        last_human = re.sub(r"<[^>]+>", "", last_human).strip()
        if len(last_human) > 100:
            last_human = last_human[:97] + "..."
        _task_cache[claude_pid] = (now, last_human)
        return last_human
    except OSError:
        _task_cache[claude_pid] = (now, "")
        return ""

# ── history ring buffer + activity log ───────────────────────────────

history_buffer: deque[dict] = deque(maxlen=HISTORY_MAX_AGE // HISTORY_INTERVAL)
activity_log: deque[dict] = deque(maxlen=ACTIVITY_MAX)
_prev_statuses: dict[str, str] = {}

def _record_activity(pane_id: str, label: str, kind: str, old: str, new: str, ts: int):
    if old == new:
        return
    activity_log.appendleft({
        "ts": ts,
        "pane_id": pane_id,
        "label": label,
        "kind": kind,
        "old_status": old,
        "new_status": new,
    })

# ── build full status ────────────────────────────────────────────────

def build_status() -> dict[str, Any]:
    agents_cfg = load_agent_configs()
    panes = tmux_panes()
    now = int(time.time())
    counts = {"WAIT": 0, "WORK": 0, "DONE": 0, "ERR": 0, "IDLE": 0}
    total_panes = 0
    agent_panes = 0
    wait_ages: list[int] = []
    work_ages: list[int] = []
    sessions: dict[str, Any] = {}

    for p in panes:
        total_panes += 1
        sess = p["session"]
        win_key = p["window_index"]

        file_info = read_status_file(p["pane_id"], p["current_cmd"])
        if file_info:
            kind = file_info["agent"]
            status = file_info["status"]
            age = now - file_info["ts"]
            hook_context = file_info.get("context", "")
        else:
            kind = detect_agent_kind(p, agents_cfg)
            status = infer_status(p, kind, agents_cfg) if kind else "IDLE"
            age = None
            hook_context = ""

        abbrev = agents_cfg.get(kind, {}).get("abbrev", "") if kind else ""

        # label
        label = p["agent_label"].strip()
        if not label:
            title = p["pane_title"].strip()
            if title and not title.startswith(("/", "~", ".")) and title.lower() not in (
                "bash", "zsh", "fish", "sh", "tmux", "screen",
            ):
                label = title
        if not label:
            label = p["current_cmd"]

        # git context
        git = get_git_context(p["cwd"]) if p["cwd"] else {"repo": "", "branch": ""}

        # task summary + agent-specific metadata
        task = ""
        extra_info = ""
        if kind:
            task = hook_context or get_task_summary(
                p["pane_pid"], kind, pane_id=p["pane_id"]
            )
        if kind == "openclaw" and not task:
            task, extra_info = get_openclaw_summary(p["pane_id"])
        elif kind == "openclaw":
            _, extra_info = get_openclaw_summary(p["pane_id"])
        if not task and git["repo"]:
            task = f'{git["repo"]} ({git["branch"]})' if git["branch"] else git["repo"]

        # activity tracking
        old_status = _prev_statuses.get(p["pane_id"], "")
        if old_status and old_status != status and kind:
            _record_activity(p["pane_id"], label[:40], kind, old_status, status, now)
        _prev_statuses[p["pane_id"]] = status

        # counts
        if kind:
            agent_panes += 1
            counts[status] = counts.get(status, 0) + 1
            if status == "WAIT" and age is not None:
                wait_ages.append(age)
            if status == "WORK" and age is not None:
                work_ages.append(age)

        pane_info = {
            "pane_id": p["pane_id"],
            "pane_index": p["pane_index"],
            "label": label[:50],
            "current_cmd": p["current_cmd"],
            "kind": kind or "",
            "abbrev": abbrev,
            "status": status,
            "age_s": age,
            "cwd": p["cwd"],
            "git_repo": git["repo"],
            "git_branch": git["branch"],
            "task_summary": task,
            "extra_info": extra_info,
            "session_name": sess,
            "window_name": p["window_name"],
            "location": f'{sess}:{win_key}.{p["pane_index"]}',
        }

        if sess not in sessions:
            sessions[sess] = {"windows": {}}
        if win_key not in sessions[sess]["windows"]:
            sessions[sess]["windows"][win_key] = {"name": p["window_name"], "panes": []}
        sessions[sess]["windows"][win_key]["panes"].append(pane_info)

    # prune non-agent windows/sessions
    for sess in list(sessions):
        for wk in list(sessions[sess]["windows"]):
            ps = sessions[sess]["windows"][wk]["panes"]
            if all(not p["kind"] and p["status"] == "IDLE" for p in ps):
                del sessions[sess]["windows"][wk]
        if not sessions[sess]["windows"]:
            del sessions[sess]

    return {
        "ts": now,
        "counts": counts,
        "total_panes": total_panes,
        "agent_panes": agent_panes,
        "avg_wait_s": int(sum(wait_ages) / len(wait_ages)) if wait_ages else 0,
        "max_work_s": max(work_ages) if work_ages else 0,
        "sessions": sessions,
    }

# ── SSE client management ────────────────────────────────────────────

POLL_INTERVAL = 5  # seconds between status checks

_sse_clients: set[asyncio.Queue] = set()
_prev_snapshot_counts: dict = {}
_prev_snapshot_statuses: dict[str, str] = {}
_prev_activity_len: int = 0
_history_tick: int = 0

def _sse_format(event: str, data: Any) -> str:
    payload = json.dumps(data, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"

def _broadcast(event: str, data: Any):
    msg = _sse_format(event, data)
    dead: list[asyncio.Queue] = []
    for q in _sse_clients:
        try:
            q.put_nowait(msg)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        _sse_clients.discard(q)

# ── build feed (tmux pane captures) ─────────────────────────────────

def build_feed() -> list[dict]:
    agents_cfg = load_agent_configs()
    panes = tmux_panes()
    feeds = []
    for p in panes:
        file_info = read_status_file(p["pane_id"], p["current_cmd"])
        if file_info:
            kind = file_info["agent"]
            status = file_info["status"]
        else:
            kind = detect_agent_kind(p, agents_cfg)
            if not kind:
                continue
            status = infer_status(p, kind, agents_cfg)
        if not kind:
            continue
        abbrev = agents_cfg.get(kind, {}).get("abbrev", "")
        label = p["agent_label"].strip() or p["pane_title"].strip() or p["current_cmd"]
        try:
            text = subprocess.check_output(
                ["tmux", "capture-pane", "-p", "-J", "-t", p["pane_id"], "-S", "-20"],
                text=True, timeout=3,
            )
            lines = [l for l in text.splitlines() if l.strip()][-20:]
        except (subprocess.SubprocessError, FileNotFoundError):
            lines = []
        feeds.append({
            "pane_id": p["pane_id"],
            "label": label[:50],
            "kind": kind,
            "abbrev": abbrev,
            "status": status,
            "location": f'{p["session"]}:{p["window_index"]}.{p["pane_index"]}',
            "lines": lines,
        })
    return feeds

# ── FastAPI app ──────────────────────────────────────────────────────

app = FastAPI(title="Agent Status Dashboard", docs_url=None, redoc_url=None)

@app.get("/api/status")
async def api_status():
    data = await asyncio.to_thread(build_status)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})

@app.get("/api/history")
async def api_history(period: str = Query("1h")):
    now = time.time()
    seconds = {"1h": 3600, "5h": 18000, "24h": 86400}.get(period, 3600)
    cutoff = now - seconds
    points = [h for h in history_buffer if h["ts"] >= cutoff]
    return JSONResponse({"period": period, "points": points})

@app.get("/api/activity")
async def api_activity():
    return JSONResponse({"entries": list(activity_log)})

@app.get("/api/feed")
async def api_feed():
    feeds = await asyncio.to_thread(build_feed)
    return JSONResponse({"feeds": feeds}, headers={"Cache-Control": "no-store"})

@app.get("/api/stream")
async def api_stream():
    queue: asyncio.Queue = asyncio.Queue(maxsize=50)
    _sse_clients.add(queue)

    async def event_generator():
        try:
            # Send initial full state
            data = await asyncio.to_thread(build_status)
            yield _sse_format("status", data)
            yield _sse_format("activity", {"entries": list(activity_log)})
            # Stream updates
            while True:
                msg = await queue.get()
                yield msg
        except asyncio.CancelledError:
            pass
        finally:
            _sse_clients.discard(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# ── background status poller (replaces history_sampler) ──────────────

async def status_poller():
    global _prev_snapshot_counts, _prev_snapshot_statuses, _prev_activity_len, _history_tick
    while True:
        try:
            data = await asyncio.to_thread(build_status)

            # Detect status changes → broadcast to SSE clients
            new_counts = data["counts"]
            new_statuses = {}
            for s in data["sessions"].values():
                for w in s["windows"].values():
                    for p in w["panes"]:
                        if p["kind"]:
                            new_statuses[p["pane_id"]] = p["status"]

            if new_counts != _prev_snapshot_counts or new_statuses != _prev_snapshot_statuses:
                _broadcast("status", data)
                _prev_snapshot_counts = new_counts
                _prev_snapshot_statuses = new_statuses

            # Activity delta
            cur_len = len(activity_log)
            if cur_len > _prev_activity_len:
                delta = cur_len - _prev_activity_len
                _broadcast("activity", {
                    "delta": True,
                    "entries": list(activity_log)[:delta],
                })
                _prev_activity_len = cur_len

            # History snapshot every 30s (every 6 ticks at 5s interval)
            _history_tick += 1
            if _history_tick % (HISTORY_INTERVAL // POLL_INTERVAL) == 0:
                snapshot = {
                    "ts": data["ts"],
                    **data["counts"],
                    "agents": data["agent_panes"],
                }
                history_buffer.append(snapshot)
                _broadcast("history", {"point": snapshot})

        except Exception:
            pass
        await asyncio.sleep(POLL_INTERVAL)

@app.on_event("startup")
async def startup():
    asyncio.create_task(status_poller())

# ── main ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print(f"Agent Dashboard v3 → http://localhost:{PORT}")
    print(f"  SSE: /api/stream  |  Feed: /api/feed")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
