#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "faker"]
# ///

import hashlib
import http.client
import json
import os
import queue
import select
import tempfile
import random
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote
import requests

try:
    from faker import Faker as _Faker
except Exception:
    _Faker = None

QUOTA_ERROR_PATTERNS = (
    "rate limit",
    "rate_limit",
    "quota",
    "credit",
    "429",
    "insufficient",
    "exhausted",
    "token limit",
    "context window",
    "billing",
    "payment required",
    "overloaded",
    "capacity",
    "unauthorized",
    "authentication",
    "invalid api key",
    "not logged in",
)

# Matched against stderr *and* the model's last words, so plain substrings gave false positives
# ("429" inside epoch timestamps, "capacity"/"credit" in ordinary code or prose). Word-bounded
# and phrase-level patterns only; QUOTA_ERROR_PATTERNS is kept for reference/back-compat.
QUOTA_ERROR_RE = re.compile(
    r"rate[ _-]?limit|\bquota\b|\b429\b|too many requests|insufficient[ _](?:balance|credits?|funds|quota)"
    r"|credit balance|out of credits|\bexhausted\b|token limit|usage limit|go-limit"
    r"|billing|payment required|\boverloaded\b|at capacity|over capacity|\bunauthori[sz]ed\b"
    r"|authentication (?:failed|error|required)|invalid api key|not logged in|please (?:log ?in|login)",
    re.IGNORECASE,
)

QUOTA_THRESHOLD_80_PCT = 0.80  # default; see quota_guard()


def quota_guard(cwd: str | None = None) -> float | None:
    """The usage guard as a fraction (0.8 = 80 %), or None when it is switched off (/quota-guard off):
    then providers are used until they really hit their limit, and sweeps never stop early."""
    raw = os.environ.get("ACP_QUOTA_GUARD")
    if raw is None:
        try:
            raw = load_team_config(cwd or os.getcwd()).get("quota_guard")
        except Exception:  # noqa: BLE001
            raw = None
    if raw is None or raw is True:
        return QUOTA_THRESHOLD_80_PCT
    if raw is False or str(raw).strip().lower() in ("off", "false", "0", "no", "none"):
        return None
    try:
        v = float(str(raw).strip().rstrip("%"))
        return v / 100.0 if v > 1 else v
    except ValueError:
        return QUOTA_THRESHOLD_80_PCT

ALL_PROVIDERS = ("gemini", "claude", "opencode", "open_ai", "openrouter", "local")
DEFAULT_PROVIDERS = ["gemini", "claude", "opencode", "open_ai"]

STRATEGY_QUICK_WINS = "quick_wins"
STRATEGY_RELATED_CLUSTER = "related_cluster"
STRATEGY_SINGLE_DEEP_DIVE = "single_deep_dive"
STRATEGY_SEQUENTIAL_SWEEP = "sequential_sweep"

VALID_THINKING_LEVELS = ("low", "medium", "high")

SERVER_NAME = "Orcha"  # (sic) orca + orchestra: the team conductor
SERVER_TITLE = "Orcha - Server"
SERVER_VERSION = "2.3.0"

# Run lifecycle states. Everything except FINISHED can be continued with /resume.
STATE_RUNNING = "RUNNING"
STATE_FINISHED = "FINISHED"
STATE_ABORTED = "ABORTED_ERROR"
STATE_CANCELLED = "CANCELLED"
STATE_INTERRUPTED = "INTERRUPTED"
STATE_PAUSED_QUOTA = "PAUSED_QUOTA"
STATE_ON_BREAK = "ON_BREAK"
RESUMABLE_STATES = (STATE_RUNNING, STATE_ABORTED, STATE_CANCELLED, STATE_INTERRUPTED, STATE_PAUSED_QUOTA, STATE_ON_BREAK)

# Slash commands that run the backlog pipeline (as opposed to quick utility commands).
BACKLOG_COMMANDS = ("all-issues", "quick-wins", "cluster", "deep-dive", "sweep", "triage", "continuous")

SLASH_COMMANDS = [
    {
        "name": "work",
        "description": "Work on the whole backlog, easiest first, round after round (`/work menu` to pick another way)",
        "input": {"hint": "(whole backlog) | menu | quick-wins | cluster | deep-dive | all-issues | triage | groom | resume"},
    },
    {
        "name": "poke",
        "description": "👉 Poke quiet workers: each says what it is doing (from its log and processes) · add `restart` if stuck",
        "input": {"hint": "(all quiet ones) | <name> | #<issue> | <name> restart"},
    },
    {
        "name": "release",
        "description": "🏷️ Versions & releases: status · now · auto on|off · history [apply] · build <version|all> · github",
        "input": {"hint": "now | auto on|off | history | history apply [--github] | build 1.4.0 | build all | github"},
    },
    {
        "name": "brief",
        "description": "📣 Tell all busy workers something new without stopping them (a Herald delivers it) · list · done <id>",
        "input": {"hint": "<new information> | list | done <id|all>"},
    },
    {
        "name": "opencode",
        "description": "Which OpenCode models the team uses (OpenCode Go subscription: only opencode-go/* models)",
        "input": {"hint": "opencode-go/<model> | go | any | auto | paygo on|off"},
    },
    {
        "name": "republish",
        "description": "Publish approved work again whose publishing failed (no new workers, no new review)",
        "input": {"hint": "all | 76 77 78"},
    },
    {
        "name": "reset-usage",
        "description": "Forget a provider's usage limit/block (e.g. after its 5-hour window reset) so it is used again now",
        "input": {"hint": "claude | codex | gemini | opencode | openrouter | all"},
    },
    {
        "name": "quota-guard",
        "description": "Usage guard: avoid providers above 80 % of their limit and stop sweeps early — on, off or a percentage",
        "input": {"hint": "on | off | 90"},
    },
    {
        "name": "autopush",
        "description": "Deliver approved work by pushing straight to the default branch instead of opening pull requests",
        "input": {"hint": "on | off"},
    },
    {"name": "doctor", "description": "Verify CLI paths, gh auth status, and AGENTS.md presence"},
    {
        "name": "setup",
        "description": "First-time setup: CLIs, GitHub, AGENTS.md, OpenRouter key (macOS prompt), local model via Ollama, project deps",
        "input": {"hint": "(all) | local [model|off] | openrouter | openrouter-key <key> | tooling"},
    },
    {"name": "recruit", "description": "Recruit an AI provider (open_ai/codex, gemini, claude, opencode) to the team"},
    {"name": "dismiss", "description": "Dismiss a provider (open_ai/codex, gemini, claude, opencode) from the active team"},
    {"name": "dashboard", "description": "Check background dashboard server & print current project URL"},
    {"name": "all-issues", "description": "Work on all open todo issues sequentially (auto-pauses at >=80% quota)"},
    {
        "name": "resume",
        "description": "Continue the last interrupted, cancelled, failed or quota-paused run where it stopped",
        "input": {"hint": "optional thinking level: low | medium | high"},
    },
    {
        "name": "break",
        "description": "Team takes a break after the current step (everything saved); edit/update the server, then /resume",
    },
    {
        "name": "break-and-wait",
        "description": "Break after the current step, then continue automatically at a time or after a duration",
        "input": {"hint": "21:00 | 2h | 90m | 1h30m"},
    },
    {"name": "thinking-low", "description": "Set thinking level to Low (fast, concise reasoning)"},
    {"name": "thinking-medium", "description": "Set thinking level to Medium (balanced reasoning)"},
    {"name": "thinking-high", "description": "Set thinking level to High (deep multi-step analysis)"},
    {"name": "triage", "description": "Rank all open todo issues & save backlog plan without executing"},
    {"name": "quick-wins", "description": "Run top 3-5 high-ROI quick-win todo issues immediately"},
    {"name": "cluster", "description": "Run a cohesive cluster of related todo issues"},
    {"name": "deep-dive", "description": "Run the single highest-impact todo issue in depth"},
    {"name": "sweep", "description": "Sequentially sweep todo issues; auto-pauses at >=80% 5h/30d quota"},
    {"name": "clean", "description": "Remove /tmp worktrees, agent/* branches, and .agent-team live/sessions/status (keeps config.json)"},
    {"name": "status", "description": "Show current run status, recruited team, thinking level, and quota"},
    {"name": "stats", "description": "Team statistics: issues, commits, lines changed, PRs, tokens per provider, personas"},
    {
        "name": "openrouter",
        "description": "OpenRouter (free tier): status, free models with tool support, enable/disable or pick a model",
        "input": {"hint": "on | off | <model id, e.g. qwen/qwen3-coder:free>"},
    },
    {
        "name": "groom",
        "description": "Rewrite issues once (category, title, body, labels, priority); then they are locked (comments only)",
        "input": {"hint": "(backlog) | open | archive (board: Done) | titles | all | 12 15 | --force"},
    },
    {"name": "agents-md", "description": "Write a default AGENTS.md (team rules incl. live GitHub tracking); suggests one if it exists"},
]

FALLBACK_FIRST_NAMES = [
    "Jim", "Jeff", "Clara", "Nora", "Leo", "Maya", "Hugo", "Tara",
    "Owen", "Zoe", "Sam", "Iris", "Max", "Freya", "Theo", "Ruby",
    "Finn", "Ada", "Enzo", "Cleo",
    "Alma", "Ben", "Cara", "Dario", "Elin", "Felix", "Greta", "Hanna", "Ivo", "Jana", "Kai", "Lena", "Milo",
    "Nina", "Oskar", "Paula", "Quinn", "Rosa", "Silas", "Tilda", "Ugo", "Vera", "Wim", "Xenia", "Yara", "Zeno",
    "Anton", "Bea", "Cyrus", "Dana", "Emil", "Fiona", "Gus", "Hedda", "Ines", "Jonas", "Kira", "Lars", "Mira",
    "Noah", "Olga", "Pia", "Rafael", "Sina", "Tom", "Ulla", "Valentin", "Wanda", "Yusuf", "Zita", "Arlo", "Bruno",
    "Chiara", "Dora", "Eric", "Frida", "Gil", "Helga", "Ilse", "Joel", "Klara", "Luca", "Marta", "Nils", "Otto",
    "Petra", "Rina", "Stella", "Timo", "Una", "Viktor", "Willa", "Yann", "Zara",
]


# ==============================================================================
# 1. Persona Name Generator (Faker with Safe Fallback)
# ==============================================================================

class NameGenerator:
    """Assigns unique human first names like `Jim` or `Jeff` for roles and workers."""

    def __init__(self, seed: int | None = None) -> None:
        locale = os.environ.get("FAKER_LOCALE")
        if _Faker is not None:
            self._faker = _Faker(locale) if locale else _Faker()
        else:
            self._faker = None
        if self._faker is not None and seed is not None:
            self._faker.seed_instance(seed)
        self._rng = random.Random(seed)
        self._used: set[str] = set()

    _lock = threading.Lock()

    def next_name(self) -> str:
        with NameGenerator._lock:
            return self._next_name()

    def _next_name(self) -> str:
        for _ in range(50):
            if self._faker is not None:
                candidate = self._faker.first_name()
            else:
                candidate = self._rng.choice(FALLBACK_FIRST_NAMES)
            clean = re.sub(r"[^A-Za-z]", "", candidate) or self._rng.choice(FALLBACK_FIRST_NAMES)
            if clean not in self._used:
                self._used.add(clean)
                return clean

        for base in FALLBACK_FIRST_NAMES:
            if base not in self._used:
                self._used.add(base)
                return base

        idx = len(self._used) + 1
        fallback = f"Agent{idx}"
        self._used.add(fallback)
        return fallback


# ==============================================================================
# 2. ACP (Agent Client Protocol) Bidirectional Stdio Transport
# ==============================================================================

_STDOUT_LOCK = threading.Lock()
_PENDING_RESPONSES: dict[int | str, queue.Queue] = {}
_NEXT_REQ_ID = 1000
_REQ_ID_LOCK = threading.Lock()
_CANCEL_EVENT = threading.Event()      # set by session/cancel, stdin EOF or a termination signal
_STATUS_LOCK = threading.RLock()       # status.json read-modify-write (parallel lanes)
_USAGE_LOCK = threading.RLock()        # provider_usage.json read-modify-write
_GIT_LOCK = threading.RLock()          # git commands that mutate the shared repository (.git)
class _OwnedLock:
    """Lock that knows its owner thread, so a lane can safely release it in `finally`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.owner: int | None = None

    def acquire_cancellable(self) -> None:
        while not self._lock.acquire(timeout=0.5):
            if _CANCEL_EVENT.is_set():
                raise RunCancelled()
        self.owner = threading.get_ident()

    def release_if_owner(self) -> bool:
        if self.owner == threading.get_ident():
            self.owner = None
            self._lock.release()
            return True
        return False

    def held_by_other(self) -> bool:
        return self.owner is not None and self.owner != threading.get_ident()


_LIVE_MOUNT_LOCK = _OwnedLock()         # only one lane may use the main checkout at a time
_SHUTDOWN_EVENT = threading.Event()    # set when the process is about to exit (Zed closed / killed us)


class RunCancelled(RuntimeError):
    """Raised when a run stops because of session/cancel or agent shutdown (not a real failure)."""

    def __init__(self, message: str = "Run cancelled via ACP session/cancel.") -> None:
        super().__init__(message)


class RunOnBreak(RunCancelled):
    """Raised at a safe point (between steps) after /break: progress is saved, nothing is lost."""


BREAK_REQUEST_FILE = "break_request.json"


def parse_break_until(text: str, now: float | None = None) -> float | None:
    """'21:00' (next occurrence, local time), '2h', '90m', '1h30m', '1h30', '45' (minutes) -> epoch."""
    now = time.time() if now is None else now
    raw = str(text or "").strip().lower().replace(" ", "")
    if not raw:
        return None
    m = re.fullmatch(r"(?:at)?(\d{1,2})[:.h](\d{2})(?:uhr)?", raw) or re.fullmatch(r"(?:at)?(\d{1,2})(?:uhr|o'?clock)", raw)
    if m and not re.fullmatch(r"\d+h\d+m?", raw):
        hour, minute = int(m.group(1)), int(m.group(2)) if m.lastindex and m.lastindex > 1 else 0
        if hour < 24 and minute < 60:
            lt = time.localtime(now)
            target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, minute, 0, 0, 0, -1))
            return target + 86400 if target <= now + 30 else target
    m = re.fullmatch(r"(?:in)?(?:(\d+(?:\.\d+)?)h)?(?:(\d+)(?:m|min)?)?", raw)
    if m and (m.group(1) or m.group(2)):
        minutes = float(m.group(1) or 0) * 60 + float(m.group(2) or 0)
        if 0 < minutes <= 7 * 24 * 60:
            return now + minutes * 60
    return None


def fmt_clock(epoch: float | None) -> str:
    if not epoch:
        return "?"
    same_day = time.localtime(epoch).tm_yday == time.localtime().tm_yday
    return time.strftime("%H:%M" if same_day else "%a %H:%M", time.localtime(epoch))


def fmt_wait(seconds: float) -> str:
    minutes = max(0, int(round(seconds / 60)))
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


class BreakControl:
    """/break state shared by all lanes of this process (and requests from the dashboard via a file)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requested = threading.Event()
        self.resume_now = threading.Event()
        self.until: float | None = None
        self.source = ""
        self.quick = True  # True: stop running agents right away (their work is saved); False: after the current step

    def request(self, until: float | None, source: str, quick: bool = True) -> None:
        with self._lock:
            self.until, self.source, self.quick = until, source, quick
            self.requested.set()

    def clear(self) -> None:
        with self._lock:
            self.until, self.source = None, ""
            self.requested.clear()
            self.resume_now.clear()

    def poll_file(self, cwd: str) -> None:
        """Requests written by the dashboard or `acp_team_server.py --break` (other processes)."""
        path = Path(cwd).resolve() / ".agent-team" / BREAK_REQUEST_FILE
        if not path.exists():
            return
        try:
            req = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            req = {}
        try:
            path.unlink()
        except OSError:
            pass
        action = str((req or {}).get("action") or "break")
        until = req.get("until")
        until_f = float(until) if isinstance(until, (int, float)) else None
        if action == "resume_now":
            self.resume_now.set()
        elif action == "break":
            self.request(until_f, str(req.get("source") or "dashboard"), quick=req.get("quick", True) is not False)


_BREAK = BreakControl()


def break_point(cwd: str) -> None:
    """Called between steps; raises RunOnBreak if a break was requested."""
    _BREAK.poll_file(cwd)
    if _BREAK.requested.is_set() and not _CANCEL_EVENT.is_set():
        raise RunOnBreak("team is taking a break")


def write_break_request(cwd: str, action: str = "break", until: float | None = None, source: str = "zed") -> Path:
    path = Path(cwd).resolve() / ".agent-team" / BREAK_REQUEST_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, {"action": action, "until": until, "source": source, "requested_at": time.time()})
    return path


def log(message: str) -> None:
    """Diagnostics go to stderr; stdout is reserved for JSON-RPC (Zed shows stderr in its ACP logs)."""
    try:
        sys.stderr.write(f"[acp-team] {message}\n")
        sys.stderr.flush()
    except Exception:
        pass


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _one_line(text: object, limit: int = 160) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _atomic_write_json(path: Path, data: object) -> None:
    """Write JSON via temp file + rename so the dashboard never reads a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _alloc_req_id() -> int:
    global _NEXT_REQ_ID
    with _REQ_ID_LOCK:
        _NEXT_REQ_ID += 1
        return _NEXT_REQ_ID


def send_rpc(payload: dict) -> None:
    line = json.dumps(payload) + "\n"
    with _STDOUT_LOCK:
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except (BrokenPipeError, ValueError, OSError):
            # Zed went away: stop the current run gracefully instead of crashing mid-cleanup.
            _SHUTDOWN_EVENT.set()
            _CANCEL_EVENT.set()


def send_error(req_id: int | str, code: int, message: str) -> None:
    send_rpc({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def send_update(session_id: str, kind: str, text: str) -> None:
    """Sends a `session/update` text chunk (`agent_message_chunk` or `user_message_chunk`)."""
    if session_id.startswith("ui-"):  # started from Orcha - UI: the text goes to the UI, not to Zed
        if kind == "agent_message_chunk":
            _ui_capture(session_id, text)
        return
    send_rpc({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": kind,
                "content": {"type": "text", "text": text},
            },
        },
    })


def send_chunk(session_id: str, text: str) -> None:
    """Streams live Markdown updates directly into Zed's Agent Panel."""
    send_update(session_id, "agent_message_chunk", text)


def send_available_commands(session_id: str) -> None:
    """Advertises slash commands to Zed via ACP `available_commands_update`."""
    if session_id.startswith("ui-"):
        return
    send_rpc({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {
            "sessionId": session_id,
            "update": {
                "sessionUpdate": "available_commands_update",
                "availableCommands": SLASH_COMMANDS,
            },
        },
    })


def request_permission_choice(
    session_id: str,
    title: str,
    options: list[dict],
    default_option_id: str,
    timeout: float = 120.0,
) -> str:
    """
    Sends ACP `session/request_permission` to Zed and waits for user selection.
    Falls back to `default_option_id` on timeout or an unrecognised response shape.
    Raises `RunCancelled` when the user dismisses the prompt or the turn is cancelled.
    """
    if session_id.startswith("ui-"):  # nobody can answer a Zed prompt for a UI command: take the default
        return default_option_id
    req_id = _alloc_req_id()
    resp_q: queue.Queue = queue.Queue(maxsize=1)
    _PENDING_RESPONSES[req_id] = resp_q

    send_rpc({
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "session/request_permission",
        "params": {
            "sessionId": session_id,
            "toolCall": {
                "title": title,
                "kind": "other",
            },
            "options": options,
        },
    })

    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _CANCEL_EVENT.is_set():
                raise RunCancelled()
            try:
                msg = resp_q.get(timeout=0.5)
                result = msg.get("result") or {}
                outcome = result.get("outcome")
                # ACP: {"outcome": {"outcome": "cancelled"}} means the user dismissed the prompt.
                if isinstance(outcome, dict) and outcome.get("outcome") == "cancelled":
                    raise RunCancelled("Permission prompt dismissed in Zed.")
                if isinstance(outcome, dict):
                    opt_id = outcome.get("optionId")
                    if opt_id:
                        return str(opt_id)
                if isinstance(outcome, str) and outcome:
                    return outcome
                selected = result.get("selectedOptionId") or result.get("optionId")
                if selected:
                    return str(selected)
                return default_option_id
            except queue.Empty:
                continue
        return default_option_id
    finally:
        _PENDING_RESPONSES.pop(req_id, None)


def write_status(cwd: str, state: str, extra: dict | None = None, fresh: bool = False) -> None:
    with _STATUS_LOCK:
        _write_status_locked(cwd, state, extra, fresh)


def write_lane_status(cwd: str, lane_key: str, lane: dict) -> None:
    """Updates one issue lane inside status.json (parallel issues each have their own lane)."""
    with _STATUS_LOCK:
        status_path = Path(cwd).resolve() / ".agent-team" / "status.json"
        payload: dict = {}
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                payload = loaded
        except (OSError, ValueError):
            pass
        lanes = payload.get("lanes") if isinstance(payload.get("lanes"), dict) else {}
        lanes[lane_key] = {**lanes.get(lane_key, {}), **lane, "updated_at": _now_iso()}
        payload["lanes"] = lanes
        payload.setdefault("state", STATE_RUNNING)
        payload["updated_at"] = _now_iso()
        _atomic_write_json(status_path, payload)


def _write_status_locked(cwd: str, state: str, extra: dict | None = None, fresh: bool = False) -> None:
    """Persists run lifecycle state to `.agent-team/status.json` for external monitors."""
    resolved = Path(cwd).resolve()
    team_dir = resolved / ".agent-team"
    team_dir.mkdir(exist_ok=True)
    status_path = team_dir / "status.json"

    payload: dict = {}
    if status_path.exists() and not fresh:
        try:
            existing = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload.update(existing)
        except Exception:
            pass

    payload.update({
        "project_name": resolved.name,
        "project_path": str(resolved),
        "state": state,
        "pid": os.getpid(),
        "updated_at": _now_iso(),
    })
    if extra:
        payload.update(extra)
    _atomic_write_json(status_path, payload)


# ==============================================================================
# 3. Per-Session History Persistence (.agent-team/sessions/<sid>.json)
# ==============================================================================

def _session_file_path(cwd: str, session_id: str) -> Path:
    safe_sid = re.sub(r"[^a-zA-Z0-9._-]", "_", session_id)
    sessions_dir = Path(cwd).resolve() / ".agent-team" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return sessions_dir / f"{safe_sid}.json"


def load_session_record(cwd: str, session_id: str) -> dict:
    path = _session_file_path(cwd, session_id)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    now_iso = _now_iso()
    return {
        "session_id": session_id,
        "cwd": str(Path(cwd).resolve()),
        "created_at": now_iso,
        "updated_at": now_iso,
        "prompts": [],
        "events": [],
        "last_status": {},
    }


def save_session_record(cwd: str, session_id: str, record: dict) -> None:
    record["updated_at"] = _now_iso()
    _atomic_write_json(_session_file_path(cwd, session_id), record)


def append_session_prompt(
    cwd: str,
    session_id: str,
    user_prompt: str,
    zed_context: str,
    thinking_level: str,
    command: str | None = None,
) -> None:
    rec = load_session_record(cwd, session_id)
    rec.setdefault("prompts", []).append({
        "timestamp": _now_iso(),
        "prompt": user_prompt,
        "command": command or "default",
        "has_zed_context": bool(zed_context.strip()),
        "thinking_level": thinking_level,
    })
    save_session_record(cwd, session_id, rec)


def append_session_status(
    cwd: str,
    session_id: str,
    state: str,
    details: dict | None = None,
) -> None:
    rec = load_session_record(cwd, session_id)
    entry: dict = {
        "timestamp": _now_iso(),
        "state": state,
        "pid": os.getpid(),
    }
    if details:
        entry.update(details)
    rec.setdefault("events", []).append(entry)
    rec["last_status"] = entry
    save_session_record(cwd, session_id, rec)


# ------------------------------------------------------------------------------
# 3b. Run Checkpoint (.agent-team/run_checkpoint.json) — powers /resume
# ------------------------------------------------------------------------------
# One checkpoint per project (the latest backlog run). It is project-level rather
# than per-session so `/resume` also works from a brand-new Zed thread.

def _checkpoint_path(cwd: str) -> Path:
    return Path(cwd).resolve() / ".agent-team" / "run_checkpoint.json"


def load_checkpoint(cwd: str) -> dict | None:
    path = _checkpoint_path(cwd)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def save_checkpoint(cwd: str, checkpoint: dict, claim: bool = False) -> None:
    """
    Persists the checkpoint. Unless `claim` is set (a new run taking over), a write is
    skipped when the file on disk belongs to a different run — so a stale or parallel
    agent process can't clobber the newer run's progress.
    """
    if not claim:
        on_disk = load_checkpoint(cwd)
        if on_disk and on_disk.get("run_id") and on_disk.get("run_id") != checkpoint.get("run_id"):
            log(f"checkpoint now belongs to run {on_disk.get('run_id')}; not overwriting with {checkpoint.get('run_id')}")
            return
    checkpoint["updated_at"] = _now_iso()
    _atomic_write_json(_checkpoint_path(cwd), checkpoint)


def set_checkpoint_state(cwd: str, checkpoint: dict, state: str, claim: bool = False, **extra: object) -> None:
    checkpoint.update({"state": state, "pid": os.getpid(), **extra})
    checkpoint.setdefault("history", []).append({
        "timestamp": _now_iso(),
        "state": state,
        "processed": list(checkpoint.get("processed", [])),
        **{k: v for k, v in extra.items() if k in ("event", "error", "note")},
    })
    checkpoint["history"] = checkpoint["history"][-50:]
    save_checkpoint(cwd, checkpoint, claim=claim)


def remaining_issues(checkpoint: dict) -> list[int]:
    done = {int(n) for n in checkpoint.get("processed", [])}
    return [int(n) for n in checkpoint.get("selected_issues", []) if int(n) not in done]


def _owner_alive(pid: object) -> bool:
    """
    True only if `pid` is a *different*, still-running process, i.e. a run that is
    genuinely in progress elsewhere (another Zed window on the same project).
    Our own pid counts as "not alive": this process handles turns one at a time,
    so a RUNNING marker inspected between turns can only be a leftover.
    """
    try:
        pid_int = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if pid_int <= 0 or pid_int == os.getpid():
        return False
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def reconcile_stale_state(cwd: str, session_id: str | None = None) -> None:
    """
    Turns RUNNING markers left behind by a killed agent process (Zed closed, crash,
    machine slept) into INTERRUPTED, in the checkpoint, `status.json` and the session.
    """
    reason = "Agent process exited mid-run (Zed closed, crash or kill)."
    team_dir = Path(cwd).resolve() / ".agent-team"
    if not team_dir.exists():
        return

    cp = load_checkpoint(cwd)
    if cp and cp.get("state") == STATE_RUNNING and not _owner_alive(cp.get("pid")):
        set_checkpoint_state(cwd, cp, STATE_INTERRUPTED, note=reason)

    status_path = team_dir / "status.json"
    if status_path.exists():
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(status, dict) and status.get("state") == STATE_RUNNING and not _owner_alive(status.get("pid")):
                status.update({"state": STATE_INTERRUPTED, "interrupted_reason": reason, "updated_at": _now_iso()})
                _atomic_write_json(status_path, status)
        except Exception:
            pass

    if session_id:
        rec = load_session_record(cwd, session_id)
        last = rec.get("last_status") or {}
        if last.get("state") == STATE_RUNNING and not _owner_alive(last.get("pid")):
            append_session_status(
                cwd,
                session_id,
                STATE_INTERRUPTED,
                {"command": last.get("command"), "reason": reason},
            )


def resume_hint(cwd: str) -> str:
    """One-line Markdown hint about a resumable run, or "" if there is nothing to resume."""
    cp = load_checkpoint(cwd)
    if not cp:
        return ""
    state = cp.get("state")
    if state == STATE_RUNNING and _owner_alive(cp.get("pid")):
        return f"🔄 A run (`{cp.get('strategy')}`) is in progress in another agent process (pid `{cp.get('pid')}`)."
    remaining = remaining_issues(cp)
    if state not in RESUMABLE_STATES or not remaining:
        return ""
    done = len(cp.get("processed", []))
    total = len(cp.get("selected_issues", []))
    if state == STATE_ON_BREAK:
        until = cp.get("break_until")
        when = (f" until **{fmt_clock(until)}** — **`/resume`** waits for it, **`/resume now`** continues immediately"
                if isinstance(until, (int, float)) and until > time.time() else " — type **`/resume`** to continue")
        return f"☕ The team is on break after {done}/{total} issue(s){when}. Next up: `#{remaining[0]}`."
    return (
        f"⏸️ Last run (`/{cp.get('command', 'default')}` · `{cp.get('strategy')}`) is **{state}** "
        f"after {done}/{total} issue(s). Next up: `#{remaining[0]}`. Type **`/resume`** to continue."
    )


# ------------------------------------------------------------------------------
# 3c. History Replay for ACP session/load
# ------------------------------------------------------------------------------

_STATE_ICONS = {
    STATE_RUNNING: "🔄",
    STATE_FINISHED: "✅",
    STATE_ABORTED: "❌",
    STATE_CANCELLED: "⏹️",
    STATE_INTERRUPTED: "⏸️",
    STATE_PAUSED_QUOTA: "⏸️",
    STATE_ON_BREAK: "☕",
}


def _event_line(event: dict) -> str:
    state = str(event.get("state", "?"))
    bits = [f"{_STATE_ICONS.get(state, '•')} `{state}`"]
    if event.get("command"):
        bits.append(f"`{event['command']}`")
    if event.get("strategy"):
        bits.append(f"strategy `{event['strategy']}`")
    if event.get("processed_issues") is not None:
        bits.append(f"processed `{event['processed_issues']}`")
    if event.get("error"):
        bits.append(f"error: {_one_line(event['error'], 160)}")
    if event.get("reason"):
        bits.append(_one_line(event["reason"], 120))
    return f"- _{event.get('timestamp', '')}_ · " + " · ".join(bits)


def replay_session_history(session_id: str, record: dict, max_prompts: int = 20) -> None:
    """
    Replays the stored conversation as ACP `session/update` notifications: prompts as
    real user messages (so Zed renders them in full) and run events as compact agent
    notes. Per the ACP spec this happens *before* the session/load response.
    """
    prompts = [p for p in record.get("prompts", []) if isinstance(p, dict)][-max_prompts:]
    if not prompts:
        return
    cutoff = str(prompts[0].get("timestamp", ""))
    timeline: list[tuple[str, int, str, dict]] = [(str(p.get("timestamp", "")), 0, "prompt", p) for p in prompts]
    timeline += [
        (str(e.get("timestamp", "")), 1, "event", e)
        for e in record.get("events", [])
        if isinstance(e, dict) and str(e.get("timestamp", "")) >= cutoff
    ]
    timeline.sort(key=lambda item: (item[0], item[1]))

    pending: list[str] = []

    def flush() -> None:
        if pending:
            send_chunk(session_id, "\n".join(pending) + "\n")
            pending.clear()

    for _, _, kind, item in timeline:
        if kind == "prompt":
            flush()
            text = str(item.get("prompt", "")).strip()
            if text:
                send_update(session_id, "user_message_chunk", text)
        else:
            pending.append(_event_line(item))
    flush()


def _is_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def dashboard_fingerprint(script: Path) -> str:
    """Short hash of the dashboard source; a running dashboard reporting another value is outdated."""
    try:
        return hashlib.sha1(script.read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


def _probe_dashboard(host: str, port: int) -> dict | None:
    """GET /api/health without any proxy settings. None if unreachable, {"http_status": n} if not ours/old."""
    try:
        conn = http.client.HTTPConnection(host, port, timeout=1.5)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
    except (OSError, http.client.HTTPException):
        return None
    if resp.status != 200:
        return {"http_status": resp.status}
    try:
        data = json.loads(body)
        return data if isinstance(data, dict) else {"http_status": resp.status}
    except ValueError:
        return {"http_status": resp.status}


def _listener_pids(port: int) -> list[int]:
    code, out, _ = run_raw(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], cwd="/", timeout=5)
    if code != 0:
        return []
    return [int(tok) for tok in out.split() if tok.isdigit()]


def _is_dashboard_process(pid: int) -> bool:
    code, out, _ = run_raw(["ps", "-p", str(pid), "-o", "command="], cwd="/", timeout=5)
    return code == 0 and "dashboard_server.py" in out


def _stop_dashboard(host: str, port: int, health: dict | None) -> bool:
    """Stops an outdated dashboard on `port` (only if it really is dashboard_server.py)."""
    pids = [int(health["pid"])] if health and str(health.get("pid", "")).isdigit() else _listener_pids(port)
    targets = [pid for pid in pids if pid != os.getpid() and _is_dashboard_process(pid)]
    if not targets:
        return False
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in targets:
            try:
                if pid != os.getpid() and pid != os.getppid():
                    os.kill(pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _is_port_open(host, port):
            time.sleep(0.1)
        if not _is_port_open(host, port):
            return True
    return not _is_port_open(host, port)


def ensure_dashboard_running(
    cwd: str,
    host: str | None = None,
    port: int | None = None,
) -> tuple[str, str]:
    """
    Ensures `dashboard_server.py` (located next to this script) is running in the
    background and returns `(markdown_link, full_url)`.
    """
    dash_host = host or os.environ.get("ACP_DASHBOARD_HOST", "127.0.0.1")
    dash_port = port if port is not None else int(os.environ.get("ACP_DASHBOARD_PORT", "8765"))
    resolved_cwd = str(Path(cwd).resolve())
    dashboard_script = Path(__file__).resolve().parent / "dashboard_server.py"
    log_file = Path(f"/tmp/acp-dashboard-{dash_port}.log")
    expected = dashboard_fingerprint(dashboard_script)

    # A dashboard started by an older version of these scripts keeps running (it is
    # detached) and would keep serving old code. Replace it when its source changed.
    if dashboard_script.exists() and _is_port_open(dash_host, dash_port):
        health = _probe_dashboard(dash_host, dash_port)
        running_version = (health or {}).get("version")
        if running_version != expected:
            if _stop_dashboard(dash_host, dash_port, health):
                log(f"restarted outdated dashboard on :{dash_port} ({running_version or 'unknown'} -> {expected})")
            else:
                log(f"port {dash_port} is busy with a process that isn't an outdated dashboard; leaving it alone")

    if dashboard_script.exists() and not _is_port_open(dash_host, dash_port):
        args = ["--host", dash_host, "--port", str(dash_port), "--project", resolved_cwd]
        with log_file.open("ab") as log_fp:
            # Prefer the script's own shebang (uv); fall back to this interpreter if uv is missing
            # or the file isn't executable — the dashboard only needs the stdlib.
            for launcher in ([str(dashboard_script)], [sys.executable, str(dashboard_script)]):
                try:
                    subprocess.Popen(
                        launcher + args,
                        cwd=str(dashboard_script.parent),
                        stdout=log_fp,
                        stderr=log_fp,
                        stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    break
                except OSError as exc:
                    log(f"dashboard launch via {launcher[0]} failed: {exc}")

        deadline = time.monotonic() + 8.0  # first `uv run` may need a moment to set up
        while time.monotonic() < deadline:
            if _is_port_open(dash_host, dash_port):
                break
            time.sleep(0.1)

    encoded_proj = quote(resolved_cwd, safe="")
    full_url = f"http://{dash_host}:{dash_port}/?project={encoded_proj}"
    markdown_link = f"🐋 **Orcha - UI** ({dash_host}:{dash_port}): [open]({full_url}) · commands, briefings & todos live there too"
    return markdown_link, full_url


# ------------------------------------------------------------------------------
# Worker environment: the user's login-shell env (Zed may start agents with a bare
# PATH, hiding Homebrew/nvm/npm-global tools), plus helpers that use it.
# ------------------------------------------------------------------------------

_WORKER_ENV: dict[str, str] | None = None
_EXTRA_PATH_DIRS = (
    "/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "~/.local/bin", "~/.bun/bin", "~/.cargo/bin",
    "~/.npm-global/bin", "~/.composer/vendor/bin", "~/.config/composer/vendor/bin", "~/.deno/bin", "~/go/bin",
)


def worker_env() -> dict[str, str]:
    """os.environ merged with the login shell's environment (captured once, ~1s)."""
    global _WORKER_ENV
    if _WORKER_ENV is not None:
        return _WORKER_ENV
    env = dict(os.environ)
    shell = os.environ.get("SHELL") or ("/bin/zsh" if sys.platform == "darwin" else "/bin/bash")
    marker = "__ACP_ENV_START__"
    if os.environ.get("ACP_LOGIN_ENV", "1") != "0" and Path(shell).exists():
        try:
            res = subprocess.run(
                [shell, "-l", "-i", "-c", f"printf '{marker}'; env -0"],
                capture_output=True, timeout=20, stdin=subprocess.DEVNULL,
            )
            raw = res.stdout.decode("utf-8", errors="replace")
            if marker in raw:
                for item in raw.split(marker, 1)[1].split("\0"):
                    key, sep, val = item.partition("=")
                    if not sep or not key or key in ("PWD", "OLDPWD", "SHLVL", "_", "PS1", "PROMPT"):
                        continue
                    if key == "PATH":
                        continue
                    env.setdefault(key, val)
                login_path = next((i.split("=", 1)[1] for i in raw.split(marker, 1)[1].split("\0") if i.startswith("PATH=")), "")
                env["PATH"] = _merge_paths(env.get("PATH", ""), login_path)
        except (subprocess.TimeoutExpired, OSError) as exc:
            log(f"could not read the login shell environment ({exc}); using the inherited one")
    extra = os.pathsep.join(str(Path(p).expanduser()) for p in _EXTRA_PATH_DIRS if Path(p).expanduser().is_dir())
    env["PATH"] = _merge_paths(env.get("PATH", ""), extra)
    _WORKER_ENV = env
    return env


def _merge_paths(first: str, second: str) -> str:
    seen: list[str] = []
    for part in [*first.split(os.pathsep), *second.split(os.pathsep)]:
        if part and part not in seen:
            seen.append(part)
    return os.pathsep.join(seen)


def which(cmd: str) -> str | None:
    return shutil.which(cmd, path=worker_env().get("PATH"))


def run_raw(cmd: list[str], cwd: str, timeout: int = 300) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=worker_env(),
            stdin=subprocess.DEVNULL,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError as exc:
        return 127, "", f"Executable not found ({cmd[0]}): {exc}"


# ==============================================================================
# 6b. Structured CLI Output: tool calls, reasoning, messages & real token usage
# ==============================================================================
# Each provider CLI is asked for its machine-readable event stream when it supports
# one (feature-detected via --help, so older CLIs keep working in plain mode):
#   claude   -p --output-format stream-json --verbose
#   codex    exec --json
#   opencode run --format json
#   agy      -p --output-format stream-json
# Events are normalised to {"kind": tool|tool_result|thought|message|usage|error|log|status, ...},
# appended to `.agent-team/live/<slot>.events.jsonl` for the dashboard, and the final
# answer text is reconstructed so the pipeline sees exactly what plain mode returned.

_CLI_FLAG_CACHE: dict[tuple, bool] = {}
_PLAIN_CMD_RE = re.compile(
    r"^\s*(?:\$\s+|>\s*(?:bash|sh|git|gh|npm|pnpm|yarn|uv|python3?|node|pytest|php|composer|wp|docker|make)\b"
    r"|(?:Running|Executing|Command|Tool):\s|(?:Bash|Shell|Edit|Write|Read|ReadFile|WriteFile|Grep|Glob)\()",
    re.IGNORECASE,
)


def structured_output_enabled() -> bool:
    return os.environ.get("ACP_STRUCTURED_OUTPUT", "1").strip().lower() not in ("0", "false", "no", "off")


def cli_supports(exe: str, help_args: list[str], needle: str) -> bool:
    key = (exe, tuple(help_args), needle)
    if key not in _CLI_FLAG_CACHE:
        code, out, err = run_raw([exe, *help_args], cwd="/", timeout=20)
        _CLI_FLAG_CACHE[key] = needle in f"{out}\n{err}"
        log(f"{exe} {' '.join(help_args)}: structured output {'available' if _CLI_FLAG_CACHE[key] else 'not available'}")
    return _CLI_FLAG_CACHE[key]


def _short(value: object, limit: int = 200) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return _one_line(value, limit)


def _tool_summary(inp: object) -> str:
    if isinstance(inp, dict):
        for key in ("command", "cmd", "file_path", "filePath", "path", "pattern", "url", "query", "description", "prompt"):
            val = inp.get(key)
            if val:
                return _short(" ".join(map(str, val)) if isinstance(val, list) else val, 220)
        return _short(inp, 220)
    return _short(inp, 220)


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(c.get("text", "")) if isinstance(c, dict) else str(c) for c in content
        )
    return "" if content is None else str(content)


class OutputParser:
    """Plain-text mode: every line is narration, obvious shell/tool lines become tool events."""

    structured = False

    def __init__(self) -> None:
        self.raw_lines: list[str] = []
        self.usage_total = 0          # input+output tokens across the call, if reported
        self.context_tokens = 0       # size of the latest prompt/context, if reported
        self.model: str | None = None # model name, if the CLI reports it

    def feed(self, line: str) -> list[dict]:
        self.raw_lines.append(line)
        text = line.strip()
        if not text:
            return []
        if _PLAIN_CMD_RE.match(text):
            return [{"kind": "tool", "tool": "shell", "text": _short(text.lstrip("$> "), 220)}]
        return [{"kind": "message", "text": text}]

    def feed_stderr(self, line: str) -> list[dict]:
        self.raw_lines.append(line)
        return [{"kind": "log", "text": line.strip()}] if line.strip() else []

    def final_text(self) -> str:
        return "\n".join(self.raw_lines).strip()

    def _deep_text_fallback(self) -> str:
        """Last resort for unknown JSON shapes: collect text-like string fields."""
        found: list[str] = []

        def walk(v: object, key: str = "") -> None:
            if isinstance(v, dict):
                for k, sub in v.items():
                    walk(sub, k)
            elif isinstance(v, list):
                for sub in v:
                    walk(sub, key)
            elif isinstance(v, str) and key in ("text", "result", "message", "content", "last_agent_message") and v.strip():
                found.append(v.strip())

        for raw in self.raw_lines:
            try:
                walk(json.loads(raw))
            except ValueError:
                continue
        return "\n\n".join(dict.fromkeys(found))


def _find_model_name(obj: object, depth: int = 0) -> str | None:
    """First plausible model id in a CLI event ("model", "modelID", "model_id")."""
    if depth > 3 or not isinstance(obj, dict):
        return None
    for key in ("model", "modelID", "model_id", "modelId"):
        val = obj.get(key)
        if isinstance(val, str) and 2 < len(val) < 80 and not val.startswith(("<", "{")):
            provider = obj.get("providerID") or obj.get("provider_id")
            return f"{provider}/{val}" if isinstance(provider, str) and provider and "/" not in val else val
    for val in obj.values():
        if isinstance(val, dict):
            found = _find_model_name(val, depth + 1)
            if found:
                return found
    return None


class _JsonLinesParser(OutputParser):
    structured = True

    def feed(self, line: str) -> list[dict]:
        self.raw_lines.append(line)
        text = line.strip()
        if not text:
            return []
        try:
            obj = json.loads(text)
        except ValueError:
            return [{"kind": "log", "text": _short(text, 300)}]
        if not isinstance(obj, dict):
            return []
        events: list[dict] = []
        if self.model is None:
            found = _find_model_name(obj)
            if found:
                self.model = found
                events.append({"kind": "status", "text": f"Model: {found}", "model": found})
        try:
            return events + self.handle(obj)
        except Exception as exc:  # never let a parser bug kill a worker
            return events + [{"kind": "log", "text": f"(unparsed event: {exc})"}]

    def handle(self, obj: dict) -> list[dict]:
        return []


class ClaudeStreamParser(_JsonLinesParser):
    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []
        self.result: str | None = None

    def handle(self, obj: dict) -> list[dict]:
        kind = obj.get("type")
        events: list[dict] = []
        if kind == "system" and obj.get("subtype") == "init":
            events.append({"kind": "status", "text": f"Session started · model {obj.get('model', '?')}"})
        elif kind == "assistant":
            msg = obj.get("message") or {}
            for block in msg.get("content") or []:
                btype = block.get("type")
                if btype == "text" and block.get("text", "").strip():
                    self.texts.append(block["text"])
                    events.append({"kind": "message", "text": block["text"].strip()})
                elif btype == "thinking" and block.get("thinking", "").strip():
                    events.append({"kind": "thought", "text": block["thinking"].strip()})
                elif btype == "tool_use":
                    events.append({
                        "kind": "tool", "id": block.get("id"), "tool": block.get("name", "tool"),
                        "text": _tool_summary(block.get("input")),
                    })
            usage = msg.get("usage") or {}
            ctx = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if ctx:
                self.context_tokens = ctx
                events.append({"kind": "usage", "context": ctx, "output": int(usage.get("output_tokens") or 0)})
        elif kind == "user":
            for block in (obj.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    events.append({
                        "kind": "tool_result", "id": block.get("tool_use_id"), "ok": not block.get("is_error"),
                        "text": _short(_content_text(block.get("content")), 240),
                    })
        elif kind == "result":
            self.result = obj.get("result") if isinstance(obj.get("result"), str) else None
            usage = obj.get("usage") or {}
            self.usage_total = sum(int(usage.get(k) or 0) for k in (
                "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            if obj.get("is_error"):
                events.append({"kind": "error", "text": _short(self.result or obj.get("subtype"), 300)})
            cost = obj.get("total_cost_usd")
            events.append({"kind": "status", "text": f"Finished · {obj.get('num_turns', '?')} turns"
                           + (f" · ${cost:.3f}" if isinstance(cost, (int, float)) else "")})
            if isinstance(cost, (int, float)):
                events.append({"kind": "cost", "usd": float(cost), "final": True})
        return events

    def final_text(self) -> str:
        if self.result is not None and self.result.strip():
            return self.result.strip()
        return ("\n\n".join(self.texts).strip()) or self._deep_text_fallback()


class AgyStreamParser(_JsonLinesParser):
    """Antigravity `agy -p --output-format stream-json`: `init`, then `step_update` per step (user_input,
    agent_response with `text_delta`s, tool with ACTIVE/DONE states), then `result` with the full response."""

    def __init__(self) -> None:
        super().__init__()
        self.texts: dict[int, str] = {}   # step_index -> streamed answer text
        self.result: str | None = None

    def handle(self, obj: dict) -> list[dict]:
        event = obj.get("event")
        events: list[dict] = []
        if event == "init":
            init = obj.get("init") or {}
            events.append({"kind": "status", "text": f"Session started · {len(init.get('tools') or [])} tools"})
        elif event == "step_update":
            step = obj.get("step_update") or {}
            idx, state, stype = step.get("step_index"), str(step.get("state") or ""), step.get("step_type")
            if stype == "agent_response":
                self.texts[idx] = self.texts.get(idx, "") + str(step.get("text_delta") or "")
                if state != "ACTIVE" and self.texts[idx].strip():
                    events.append({"kind": "message", "text": self.texts[idx].strip()})
            elif stype == "tool":
                info = step.get("tool_info") or {}
                name = step.get("tool_name") or info.get("name") or "tool"
                if state == "ACTIVE":
                    params = info.get("parameters")
                    if isinstance(params, dict):  # agy uses CamelCase keys (Path, CommandLine, TargetFile)
                        params = {re.sub(r"(?<!^)(?=[A-Z])", "_", str(k)).lower(): v for k, v in params.items()}
                        for alias, key in (("command_line", "command"), ("target_file", "path"),
                                           ("absolute_path", "path"), ("search_path", "path")):
                            if alias in params:
                                params.setdefault(key, params[alias])
                    events.append({"kind": "tool", "id": idx, "tool": name, "text": _tool_summary(params)})
                else:
                    events.append({"kind": "tool_result", "id": idx, "ok": state == "DONE",
                                   "text": _short(info.get("output") or state, 240)})
            usage = step.get("usage") or {}
            ctx = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_tokens") or 0)
            if ctx:
                self.context_tokens = ctx
                events.append({"kind": "usage", "context": ctx, "output": int(usage.get("output_tokens") or 0)})
        elif event == "result":
            res = obj.get("result") or {}
            self.result = res.get("response") if isinstance(res.get("response"), str) else None
            self.usage_total = int((res.get("usage") or {}).get("total_tokens") or 0)
            status = str(res.get("status") or "")
            if status and status != "SUCCESS":
                events.append({"kind": "error", "text": _short(self.result or status, 300)})
            events.append({"kind": "status", "text": f"Finished · {res.get('num_turns', '?')} turns · {status or '?'}"})
        return events

    def final_text(self) -> str:
        if self.result is not None and self.result.strip():
            return self.result.strip()
        return "\n\n".join(t for _, t in sorted(self.texts.items()) if t.strip()).strip() or self._deep_text_fallback()


class CodexJsonParser(_JsonLinesParser):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []
        self.started_cmds: set[str] = set()

    def handle(self, obj: dict) -> list[dict]:
        events: list[dict] = []
        etype = obj.get("type")
        if etype in ("item.started", "item.updated", "item.completed"):
            item = obj.get("item") or {}
            itype = item.get("type")
            iid = item.get("id")
            done = etype == "item.completed"
            if itype in ("command_execution", "commandExecution"):
                if not done or iid not in self.started_cmds:
                    if iid not in self.started_cmds:
                        self.started_cmds.add(iid)
                        events.append({"kind": "tool", "id": iid, "tool": "shell", "text": _short(item.get("command"), 220)})
                if done:
                    code = item.get("exit_code", item.get("exitCode"))
                    events.append({
                        "kind": "tool_result", "id": iid, "ok": code in (0, None),
                        "text": _short(item.get("aggregated_output") or item.get("aggregatedOutput") or "", 240),
                    })
            elif done and itype == "reasoning" and str(item.get("text", "")).strip():
                events.append({"kind": "thought", "text": str(item["text"]).strip()})
            elif done and itype in ("agent_message", "assistant_message", "agentMessage") and str(item.get("text", "")).strip():
                self.messages.append(str(item["text"]))
                events.append({"kind": "message", "text": str(item["text"]).strip()})
            elif done and itype in ("file_change", "fileChange"):
                changes = item.get("changes") or []
                desc = ", ".join(f"{c.get('kind', 'edit')} {c.get('path', '?')}" for c in changes if isinstance(c, dict))
                events.append({"kind": "tool", "id": iid, "tool": "edit", "text": _short(desc or "file change", 220)})
                events.append({"kind": "tool_result", "id": iid, "ok": item.get("status") != "failed", "text": ""})
            elif done and itype in ("mcp_tool_call", "mcpToolCall"):
                events.append({"kind": "tool", "id": iid, "tool": f"mcp:{item.get('server', '?')}",
                               "text": _short(f"{item.get('tool', '')} {item.get('arguments') or ''}", 220)})
            elif done and itype in ("web_search", "webSearch"):
                events.append({"kind": "tool", "id": iid, "tool": "web_search", "text": _short(item.get("query"), 220)})
            elif done and itype in ("todo_list", "todoList"):
                todo = "; ".join(str(t.get("text", "")) for t in item.get("items", []) if isinstance(t, dict))
                if todo:
                    events.append({"kind": "thought", "text": f"Plan: {todo}"})
        elif etype == "turn.completed":
            usage = obj.get("usage") or {}
            ctx = int(usage.get("input_tokens") or 0)
            out = int(usage.get("output_tokens") or 0)
            self.context_tokens = ctx or self.context_tokens
            self.usage_total += ctx + out
            events.append({"kind": "usage", "context": ctx, "output": out})
        elif etype in ("turn.failed", "error"):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else obj
            events.append({"kind": "error", "text": _short(err.get("message") or err, 300)})
        elif isinstance(obj.get("msg"), dict):  # legacy (pre item.*) codex event stream
            m = obj["msg"]
            mt = m.get("type")
            if mt in ("agent_reasoning", "agent_reasoning_raw_content") and m.get("text"):
                events.append({"kind": "thought", "text": str(m["text"]).strip()})
            elif mt == "agent_message" and m.get("message"):
                self.messages.append(str(m["message"]))
                events.append({"kind": "message", "text": str(m["message"]).strip()})
            elif mt == "exec_command_begin":
                cmd = m.get("command")
                events.append({"kind": "tool", "id": m.get("call_id"), "tool": "shell",
                               "text": _short(" ".join(cmd) if isinstance(cmd, list) else cmd, 220)})
            elif mt == "exec_command_end":
                events.append({"kind": "tool_result", "id": m.get("call_id"), "ok": m.get("exit_code") in (0, None),
                               "text": _short(m.get("aggregated_output") or m.get("stdout") or "", 240)})
            elif mt == "patch_apply_begin":
                paths = list((m.get("changes") or {}).keys())
                events.append({"kind": "tool", "id": m.get("call_id"), "tool": "edit", "text": _short(", ".join(paths), 220)})
            elif mt == "task_complete" and m.get("last_agent_message"):
                self.messages.append(str(m["last_agent_message"]))
            elif mt == "error":
                events.append({"kind": "error", "text": _short(m.get("message"), 300)})
        return events

    def final_text(self) -> str:
        return (self.messages[-1].strip() if self.messages else "") or self._deep_text_fallback()


class OpenCodeJsonParser(_JsonLinesParser):
    def __init__(self) -> None:
        super().__init__()
        self.texts: list[str] = []

    def handle(self, obj: dict) -> list[dict]:
        events: list[dict] = []
        etype = obj.get("type")
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        if etype == "tool_use":
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            cid = part.get("callID") or part.get("id")
            events.append({"kind": "tool", "id": cid, "tool": part.get("tool", "tool"),
                           "text": _short(state.get("title") or _tool_summary(state.get("input")), 220)})
            status = state.get("status")
            if status in ("completed", "error"):
                events.append({"kind": "tool_result", "id": cid, "ok": status == "completed",
                               "text": _short(state.get("output") or state.get("error") or "", 240)})
        elif etype == "text" and str(part.get("text", "")).strip():
            self.texts.append(str(part["text"]))
            events.append({"kind": "message", "text": str(part["text"]).strip()})
        elif etype == "reasoning" and str(part.get("text", "")).strip():
            events.append({"kind": "thought", "text": str(part["text"]).strip()})
        elif etype == "step_finish":
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            ctx = int(tokens.get("input") or 0) + int(cache.get("read") or 0)
            out = int(tokens.get("output") or 0) + int(tokens.get("reasoning") or 0)
            if ctx or out:
                self.context_tokens = ctx or self.context_tokens
                self.usage_total += ctx + out
                events.append({"kind": "usage", "context": ctx, "output": out})
            if isinstance(part.get("cost"), (int, float)):
                events.append({"kind": "cost", "usd": float(part["cost"]), "delta": True})
        elif etype == "error":
            err = obj.get("error")
            if isinstance(err, dict):
                err = (err.get("data") or {}).get("message") if isinstance(err.get("data"), dict) else err.get("name")
            events.append({"kind": "error", "text": _short(err or obj, 300)})
        return events

    def final_text(self) -> str:
        return ("\n\n".join(self.texts).strip()) or self._deep_text_fallback()


def event_summary(event: dict) -> str:
    """One human-readable line per event (used for the .log file and live activity)."""
    kind = event.get("kind")
    if kind == "tool":
        return f"🔧 {event.get('tool', 'tool')} · {event.get('text', '')}"
    if kind == "tool_result":
        return f"{'✓' if event.get('ok', True) else '✕'} {event.get('text', '')}".rstrip()
    if kind == "thought":
        return f"💭 {_one_line(event.get('text'), 300)}"
    if kind == "usage":
        return f"📊 context {event.get('context', 0)} · output {event.get('output', 0)} tokens"
    if kind == "error":
        return f"⚠️ {event.get('text', '')}"
    return str(event.get("text", ""))


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """Kill the CLI and everything it spawned (agents often run their own subprocesses)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _events_path(live_log_path: Path) -> Path:
    return live_log_path.with_name(live_log_path.stem + ".events.jsonl")


def reset_live_log(live_log_path: Path | None) -> None:
    """Starts a fresh .log/.events.jsonl pair for a new call (attempts within it append)."""
    if live_log_path is None:
        return
    live_log_path.parent.mkdir(parents=True, exist_ok=True)
    live_log_path.write_text("", encoding="utf-8")
    _events_path(live_log_path).write_text("", encoding="utf-8")


def append_live_event(live_log_path: Path | None, event: dict) -> None:
    if live_log_path is None:
        return
    try:
        with _events_path(live_log_path).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        with live_log_path.open("a", encoding="utf-8") as fh:
            fh.write(event_summary(event) + "\n")
    except OSError:
        pass


def _stream_cli_output(
    cmd: list[str],
    cwd: str,
    timeout: int = 900,
    live_log_path: Path | None = None,
    on_line: Callable[[dict], None] | None = None,
    parser: OutputParser | None = None,
    provider: str = "",
) -> tuple[int, str, str]:
    """
    Runs a provider CLI, feeding stdout/stderr (separate pipes, so long JSON lines can't
    interleave with log output) through `parser`. Every normalised event is appended to
    the slot's `.events.jsonl` + `.log` and passed to `on_line`. Returns
    (exit_code, final_answer_text, error_text) like plain mode did.

    Output is read on helper threads so cancellation and the timeout still work
    while the CLI is silent (long reasoning, slow tool calls).
    """
    parser = parser or OutputParser()
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            bufsize=1,
            env=worker_env(),
            start_new_session=True,  # own process group -> we can kill the whole tree
        )
    except (FileNotFoundError, PermissionError) as exc:
        return 127, "", f"Executable not found or not runnable ({cmd[0]}): {exc}"
    proc_key = str(live_log_path) if live_log_path else None
    proc_rec = {"proc": proc, "started": time.time(), "last": time.time(), "provider": provider, "restart": False,
                "cwd": cwd}
    if proc_key:
        _LIVE_PROCS[proc_key] = proc_rec

    line_q: queue.Queue[tuple[str, str | None]] = queue.Queue()

    def pump(stream: object, name: str) -> None:
        try:
            for raw in stream:  # type: ignore[union-attr]
                line_q.put((name, raw.rstrip("\r\n")))
        finally:
            line_q.put((name, None))

    threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True).start()
    threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True).start()

    stderr_lines: list[str] = []
    open_streams = 2
    deadline = time.monotonic() + timeout

    def emit(events: list[dict]) -> None:
        if events:
            proc_rec["last"] = time.time()
        for ev in events:
            ev.setdefault("ts", time.time())
            if provider:
                ev.setdefault("provider", provider)
            append_live_event(live_log_path, ev)
            if on_line is not None:
                try:
                    on_line(ev)
                except Exception:
                    pass

    project_dir = None
    if live_log_path is not None:
        try:
            project_dir = str(Path(live_log_path).resolve().parents[2])
        except (OSError, IndexError):
            project_dir = None
    next_break_poll = 0.0
    # Automatic version of `/poke restart`: a call that has been silent for `idle_limit` seconds AND
    # whose whole process tree is idle (<1 % CPU on two samples 30 s apart) is hung, not thinking.
    # Before, such a call blocked its lane until the full ACP_CLI_TIMEOUT (15 min) ran out.
    idle_limit = int(os.environ.get("ACP_CLI_IDLE_TIMEOUT", "300"))
    next_idle_check = time.monotonic() + idle_limit
    idle_strikes = 0
    # Plain-text CLIs print nothing until they finish: report their file changes so the Inspector shows progress.
    files_seen = 0.0
    next_files_check = time.monotonic() + 60 if not parser.structured else float("inf")

    def file_activity() -> None:
        nonlocal files_seen
        count, newest, path = _workdir_changes(cwd)
        if newest > max(files_seen, proc_rec["started"]):
            files_seen = newest
            emit([{"kind": "status", "text": f"✎ working on files: {count} changed, latest `{path}`"}])

    try:
        while open_streams:
            if _CANCEL_EVENT.is_set():
                _kill_process_tree(proc)
                return 130, parser.final_text(), "Run cancelled via ACP session/cancel."
            if project_dir and time.monotonic() > next_break_poll:
                next_break_poll = time.monotonic() + 1.0
                _BREAK.poll_file(project_dir)
            if _BREAK.requested.is_set() and _BREAK.quick:
                _kill_process_tree(proc)  # pause now: the caller saves this agent's work first
                return 131, parser.final_text(), "Paused by /break."
            if time.monotonic() > deadline:
                _kill_process_tree(proc)
                return 124, parser.final_text(), f"Command timed out after {timeout}s: {' '.join(cmd[:3])} …"
            if proc_rec["restart"]:
                _kill_process_tree(proc)
                return 137, "", "Restarted by /poke: the call looked stuck (no output, no CPU)."
            if time.monotonic() > next_files_check:
                next_files_check = time.monotonic() + 60
                file_activity()
            if idle_limit > 0 and time.monotonic() > next_idle_check:
                next_idle_check = time.monotonic() + 30
                if time.time() - proc_rec["last"] >= idle_limit:
                    file_activity()  # new file changes count as output: the call is working, not hung
                quiet = time.time() - proc_rec["last"]
                if quiet >= idle_limit and proc.poll() is None:
                    cpu = sum(p["cpu"] for p in _proc_tree(proc.pid))
                    idle_strikes = idle_strikes + 1 if cpu < 1.0 else 0
                    if idle_strikes >= 2:
                        _kill_process_tree(proc)
                        return 137, "", (f"Stuck-call watchdog: no output or file changes for {int(quiet)}s and no CPU use; "
                                         f"restarting on the next model (ACP_CLI_IDLE_TIMEOUT={idle_limit}).")
                else:
                    idle_strikes = 0
            try:
                name, line = line_q.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                open_streams -= 1
                continue
            if "rate_limit" in line or "rateLimit" in line:
                try:
                    found = extract_rate_limits(json.loads(line[line.index("{"):]))
                    if found:
                        parser.rate_limits = {**getattr(parser, "rate_limits", {}), **found}
                except (ValueError, json.JSONDecodeError):
                    pass
            if name == "err":
                stderr_lines.append(line)
                emit(parser.feed_stderr(line))
            else:
                emit(parser.feed(line))
        proc.wait()
    finally:
        if proc_key and _LIVE_PROCS.get(proc_key) is proc_rec:
            _LIVE_PROCS.pop(proc_key, None)
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()  # type: ignore[union-attr]
            except Exception:
                pass

    rc = proc.returncode if proc.returncode is not None else 1
    final = parser.final_text()
    if rc == 0:
        return 0, final, ""
    # Error text for quota/auth detection: stderr plus whatever the CLI said.
    return rc, "", "\n".join([*stderr_lines[-80:], final]).strip()


def run_cmd(cmd: list[str], cwd: str, timeout: int = 120) -> str:
    code, out, err = run_raw(cmd, cwd=cwd, timeout=timeout)
    if code != 0:
        raise RuntimeError(
            f"Command failed: {' '.join(cmd)}\nSTDERR: {err}\nSTDOUT: {out}"
        )
    return out


# ==============================================================================
# 4. Team Config, Provider Recruitment/Dismissal & Thinking Level
# ==============================================================================

def _normalize_providers(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: list[str] = []
    for item in raw:
        name = str(item).strip().lower()
        if name == "codex":
            name = "open_ai"
        if name in ALL_PROVIDERS and name not in seen:
            seen.append(name)
    return seen


def load_team_config(cwd: str) -> dict:
    cfg_path = Path(cwd).resolve() / ".agent-team" / "config.json"
    default_cfg = {
        "thinking_level": "medium",
        "providers_recruited": False,
        "active_providers": list(DEFAULT_PROVIDERS),
    }
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                default_cfg.update(loaded)
        except Exception:
            pass
    if default_cfg.get("thinking_level") not in VALID_THINKING_LEVELS:
        default_cfg["thinking_level"] = "medium"
    default_cfg["active_providers"] = _normalize_providers(default_cfg.get("active_providers")) or list(DEFAULT_PROVIDERS)
    default_cfg["providers_recruited"] = bool(default_cfg.get("providers_recruited", False))
    return default_cfg


def save_team_config(cwd: str, cfg: dict) -> dict:
    team_dir = Path(cwd).resolve() / ".agent-team"
    team_dir.mkdir(exist_ok=True)
    if cfg.get("thinking_level") not in VALID_THINKING_LEVELS:
        cfg["thinking_level"] = "medium"
    cfg["active_providers"] = _normalize_providers(cfg.get("active_providers")) or list(DEFAULT_PROVIDERS)
    cfg["providers_recruited"] = bool(cfg.get("providers_recruited", False))
    (team_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


def recruit_team_providers(
    session_id: str,
    cwd: str,
    cfg: dict,
    forced_choice: str | None = None,
    initial_recruitment: bool = False,
) -> dict:
    current_roster = _normalize_providers(cfg.get("active_providers"))

    if forced_choice:
        choice = forced_choice.strip().lower()
    else:
        if initial_recruitment:
            options = [
                {
                    "optionId": "all",
                    "name": "Recruit All Providers (gemini + claude + opencode + open_ai/codex) [Recommended]",
                    "kind": "allow_once",
                },
                {
                    "optionId": "open_ai",
                    "name": "Recruit open_ai (codex CLI)",
                    "kind": "allow_once",
                },
                {
                    "optionId": "gemini",
                    "name": "Recruit gemini (agy)",
                    "kind": "allow_once",
                },
                {
                    "optionId": "claude",
                    "name": "Recruit claude",
                    "kind": "allow_once",
                },
                {
                    "optionId": "opencode",
                    "name": "Recruit opencode",
                    "kind": "allow_once",
                },
            ]
            choice = request_permission_choice(
                session_id=session_id,
                title="First-run recruitment: choose AI providers for your team before starting:",
                options=options,
                default_option_id="all",
            )
        else:
            existing_str = ", ".join(current_roster) if current_roster else "none"
            options = [
                {
                    "optionId": "open_ai",
                    "name": f"Add open_ai (codex CLI) alongside [{existing_str}]",
                    "kind": "allow_once",
                },
                {
                    "optionId": "opencode",
                    "name": f"Add opencode alongside [{existing_str}]",
                    "kind": "allow_once",
                },
                {
                    "optionId": "claude",
                    "name": f"Add claude alongside [{existing_str}]",
                    "kind": "allow_once",
                },
                {
                    "optionId": "gemini",
                    "name": f"Add gemini (agy) alongside [{existing_str}]",
                    "kind": "allow_once",
                },
                {
                    "optionId": "all",
                    "name": "Recruit All Providers (gemini + claude + opencode + open_ai)",
                    "kind": "allow_once",
                },
            ]
            choice = request_permission_choice(
                session_id=session_id,
                title=f"Recruit a provider to work alongside current team [{existing_str}]:",
                options=options,
                default_option_id="open_ai",
            )

    if choice in ("all", "all_providers", "every"):
        new_roster = list(DEFAULT_PROVIDERS)
    elif "," in choice or " " in choice:
        tokens = [t.strip().lower() for t in re.split(r"[,\s]+", choice) if t.strip()]
        mapped = [("open_ai" if t in ("open_ai", "openai", "codex") else t) for t in tokens]
        valid = [t for t in mapped if t in ALL_PROVIDERS]
        new_roster = list(dict.fromkeys(current_roster + valid)) if valid else list(current_roster)
    else:
        target = "open_ai" if choice in ("open_ai", "openai", "codex") else choice
        if target not in ALL_PROVIDERS:
            target = "open_ai"
        if initial_recruitment and not cfg.get("providers_recruited"):
            new_roster = [target]
        else:
            new_roster = list(current_roster)
            if target not in new_roster:
                new_roster.append(target)

    cfg["active_providers"] = new_roster
    cfg["providers_recruited"] = True
    return save_team_config(cwd, cfg)


def dismiss_team_provider(
    session_id: str,
    cwd: str,
    cfg: dict,
    forced_target: str | None = None,
) -> tuple[dict, str]:
    current_roster = _normalize_providers(cfg.get("active_providers"))
    if len(current_roster) <= 1:
        only = current_roster[0] if current_roster else "none"
        return cfg, f"Cannot dismiss `{only}` — at least one active provider must remain on the team."

    if forced_target:
        choice = forced_target.strip().lower()
    else:
        options = [
            {
                "optionId": p,
                "name": f"Dismiss {p}" + (" (codex CLI)" if p == "open_ai" else ""),
                "kind": "allow_once",
            }
            for p in current_roster
        ]
        choice = request_permission_choice(
            session_id=session_id,
            title=f"Dismiss which provider from [{', '.join(current_roster)}]?",
            options=options,
            default_option_id=current_roster[-1],
        )

    target = "open_ai" if choice in ("open_ai", "openai", "codex") else choice
    if target not in ALL_PROVIDERS:
        return cfg, f"Unknown provider `{choice}`. Valid providers: `{', '.join(ALL_PROVIDERS)}`."
    if target not in current_roster:
        return cfg, f"Provider `{target}` is not currently in the active roster (`{', '.join(current_roster)}`)."

    new_roster = [p for p in current_roster if p != target]
    cfg["active_providers"] = new_roster
    cfg["providers_recruited"] = True
    saved = save_team_config(cwd, cfg)
    return saved, f"Dismissed `{target}`. Remaining active providers: {', '.join(f'`{p}`' for p in new_roster)}."


def thinking_guidance(level: str) -> str:
    lvl = level if level in VALID_THINKING_LEVELS else "medium"
    if lvl == "low":
        return (
            "THINKING LEVEL = LOW: Keep reasoning concise, direct, and fast. "
            "Avoid long exploratory detours; focus on clear minimal changes."
        )
    if lvl == "high":
        return (
            "THINKING LEVEL = HIGH: Perform thorough multi-step analysis, check edge cases, "
            "verify invariants and file boundaries carefully, and provide complete verification notes."
        )
    return (
        "THINKING LEVEL = MEDIUM: Balance clear reasoning with practical speed; "
        "verify key assumptions and acceptance criteria without over-complicating."
    )


# ==============================================================================
# 5. Failure Cleanup Utility
# ==============================================================================

def _active_worktree_branches(repo_root: str) -> set[str]:
    code, out, _ = run_raw(["git", "worktree", "list", "--porcelain"], cwd=repo_root, timeout=15)
    if code != 0 or not out:
        return set()
    checked_out: set[str] = set()
    for line in out.splitlines():
        if line.startswith("branch refs/heads/"):
            checked_out.add(line.removeprefix("branch refs/heads/").strip())
    return checked_out


def _matches_issue_branch(branch: str, issue_num: int | None) -> bool:
    name = branch.strip()
    if not name.startswith("agent/"):
        return False
    if issue_num is None:
        return True
    return bool(re.match(rf"^agent/issue-{int(issue_num)}(?:-|$)", name))


def _unique_branch_name(repo_root: str, base_branch: str, keep_branches: set[str], suffix: str) -> str:
    """Returns base_branch if unused, or a suffixed name if base_branch already exists."""
    if base_branch in keep_branches:
        return base_branch
    exists = run_raw(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{base_branch}"], cwd=repo_root, timeout=10)[0] == 0
    if not exists:
        return base_branch
    candidate = f"{base_branch}-{suffix}"
    idx = 2
    while run_raw(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{candidate}"], cwd=repo_root, timeout=10)[0] == 0:
        candidate = f"{base_branch}-{suffix}-{idx}"
        idx += 1
    return candidate


def _free_branch(repo_root: str, branch: str) -> list[str]:
    """Removes other worktrees that still have `branch` checked out (e.g. leftovers of an earlier run;
    on macOS they show up as /private/tmp/... even though we created /tmp/...). Returns removed paths."""
    code, out, _ = run_raw(["git", "worktree", "list", "--porcelain"], cwd=repo_root, timeout=15)
    if code != 0:
        return []
    main = os.path.realpath(repo_root)
    removed: list[str] = []
    path = None
    for line in out.splitlines() + [""]:
        if line.startswith("worktree "):
            path = line[len("worktree "):].strip()
        elif line.strip() == f"branch refs/heads/{branch}" and path and os.path.realpath(path) != main:
            subprocess.run(["git", "worktree", "remove", "--force", path], cwd=repo_root, capture_output=True)
            if Path(path).exists():
                shutil.rmtree(path, ignore_errors=True)
            removed.append(path)
        elif not line.strip():
            path = None
    if removed:
        subprocess.run(["git", "worktree", "prune"], cwd=repo_root, capture_output=True)
        log(f"freed branch {branch} from stale worktree(s): {removed}")
    return removed


def _add_worktree_safely(repo_root: str, branch: str, wt_dir: str, start_ref: str) -> None:
    """Ensures start_ref exists, clears stale worktree paths/locks, and retries once on failure."""
    rev_code, _, rev_err = run_raw(["git", "rev-parse", "--verify", f"{start_ref}^{{commit}}"], cwd=repo_root, timeout=15)
    if rev_code != 0:
        raise RuntimeError(f"Cannot create worktree for `{branch}`: invalid start commit `{start_ref}` ({rev_err}).")

    subprocess.run(["git", "worktree", "remove", "--force", wt_dir], cwd=repo_root, capture_output=True)
    _free_branch(repo_root, branch)
    wt_path = Path(wt_dir)
    if wt_path.exists() or wt_path.is_symlink():
        shutil.rmtree(wt_path, ignore_errors=True)
        if wt_path.exists() or wt_path.is_symlink():
            wt_path.unlink(missing_ok=True)
    subprocess.run(["git", "worktree", "prune"], cwd=repo_root, capture_output=True)

    res = subprocess.run(
        ["git", "worktree", "add", "-B", branch, wt_dir, start_ref],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        return

    first_err = (res.stderr or res.stdout or "").strip()
    subprocess.run(["git", "worktree", "prune"], cwd=repo_root, capture_output=True)
    res2 = subprocess.run(
        ["git", "worktree", "add", "-B", branch, wt_dir, start_ref],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if res2.returncode != 0:
        second_err = (res2.stderr or res2.stdout or "").strip()
        raise RuntimeError(
            f"`git worktree add -B {branch} {wt_dir} {start_ref}` failed (exit {res2.returncode}).\n"
            f"First stderr: {first_err}\nRetry stderr: {second_err}"
        )


def cleanup_failed_artifacts(
    cwd: str,
    created_worktrees: list[str],
    created_branches: list[str],
    delete_branches: bool = True,
    restore_branch: str | None = None,
    keep_branches: set[str] | None = None,
    issue_num: int | None = None,
) -> list[str]:
    """With `issue_num`, only that issue's worktrees/branches are touched (other lanes keep running)."""
    with _GIT_LOCK:
        return _cleanup_failed_artifacts_locked(
            cwd, created_worktrees, created_branches, delete_branches, restore_branch, keep_branches, issue_num,
        )


def _cleanup_failed_artifacts_locked(
    cwd: str,
    created_worktrees: list[str],
    created_branches: list[str],
    delete_branches: bool,
    restore_branch: str | None,
    keep_branches: set[str] | None,
    issue_num: int | None,
) -> list[str]:
    """Removes agent worktrees/branches after a failure. `keep_branches` hold saved subtask commits for /resume."""
    keep = set(keep_branches or ())
    actions: list[str] = []
    repo_root = str(Path(cwd).resolve())
    repo_slug = Path(repo_root).name

    if restore_branch and not _LIVE_MOUNT_LOCK.held_by_other():
        cur_code, cur_branch, _ = run_raw(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo_root, timeout=15)
        if cur_code == 0 and cur_branch and cur_branch != restore_branch and cur_branch.startswith("agent/"):
            checkout_res = subprocess.run(["git", "checkout", restore_branch], cwd=repo_root, capture_output=True, text=True)
            if checkout_res.returncode == 0:
                actions.append(f"restored main checkout to `{restore_branch}`")

    candidate_wts = list(dict.fromkeys(created_worktrees))
    scope = f"{issue_num}-" if issue_num is not None else ""
    for wt in Path("/tmp").glob(f"{repo_slug}-agent-issue-{scope}*"):
        candidate_wts.append(str(wt))
    for wt in Path("/tmp").glob(f"{repo_slug}-pr-issue-{issue_num if issue_num is not None else ''}*"):
        candidate_wts.append(str(wt))

    for wt in dict.fromkeys(candidate_wts):
        if wt == repo_root:
            continue
        subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=repo_root, capture_output=True)
        wt_path = Path(wt)
        if wt_path.exists():
            subprocess.run(["rm", "-rf", wt], cwd=repo_root, capture_output=True)
        actions.append(f"removed worktree `{wt}`")

    subprocess.run(["git", "worktree", "prune"], cwd=repo_root, capture_output=True)
    actions.append("pruned git worktrees")

    if delete_branches:
        active_branches = _active_worktree_branches(repo_root)
        branches = list(dict.fromkeys(created_branches))
        res = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/agent/"],
            cwd=repo_root,
            capture_output=True,
            text=True,
        )
        if res.returncode == 0 and res.stdout.strip():
            for b in res.stdout.strip().splitlines():
                name = b.strip()
                if name and _matches_issue_branch(name, issue_num):
                    branches.append(name)

        for branch in dict.fromkeys(branches):
            if branch in keep:
                actions.append(f"kept branch `{branch}` (saved subtask commit for `/resume`)")
                continue
            if branch in active_branches:
                actions.append(f"kept branch `{branch}` (currently checked out in a worktree)")
                continue
            del_res = subprocess.run(
                ["git", "branch", "-D", branch],
                cwd=repo_root,
                capture_output=True,
                text=True,
            )
            if del_res.returncode == 0:
                actions.append(f"deleted branch `{branch}`")

    return actions


# ==============================================================================
# 6. Live Team Status Board with Per-Agent Circular Context Rings
# ==============================================================================

def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def circle_glyph(ratio: float) -> str:
    clamped = max(0.0, min(1.0, ratio))
    if clamped <= 0.02:
        return "○"
    if clamped < 0.375:
        return "◔"
    if clamped < 0.625:
        return "◑"
    if clamped < 0.875:
        return "◕"
    return "●"


# Worker personas: the planner picks one per subtask; it decides the worker's title and adds a short
# role brief to its prompt (what to focus on and how to verify), so e.g. a Tester actually writes tests.
PERSONAS: dict[str, dict[str, str]] = {
    "developer": {
        "title": "Developer",
        "brief": "You implement features and fixes. Keep the change minimal and idiomatic for this codebase, "
                 "follow existing patterns, and run the relevant build/lint/tests before you finish.",
    },
    "designer": {
        "title": "Designer",
        "brief": "You own UI and UX: layout, styles, markup, accessibility (labels, contrast, focus, keyboard), "
                 "responsive behaviour and copy. Reuse the existing design tokens/components; check the result "
                 "in a real browser (Playwright screenshot) when a UI is involved.",
    },
    "optimizer": {
        "title": "Optimizer",
        "brief": "You improve performance and code quality: remove duplication, simplify, fix N+1 queries, slow "
                 "loops and heavy assets, tighten types. Behaviour must stay identical; prove it with the existing "
                 "tests and mention measurable effects where you can.",
    },
    "tester": {
        "title": "Tester",
        "brief": "You own verification: write or extend automated tests (unit, integration, e2e) that cover the "
                 "acceptance criteria and edge cases, run them, and fix only what the tests reveal inside your paths.",
    },
    "guardian": {
        "title": "Guardian",
        "brief": "You own security and robustness: input validation, sanitising/escaping output, nonces/capabilities, "
                 "authz checks, secrets, safe error handling. Follow the platform's security APIs; never weaken checks.",
    },
    "writer": {
        "title": "Writer",
        "brief": "You own documentation and wording: READMEs, changelogs, inline docs, translations and user-facing "
                 "text. Be precise and concise, and keep examples runnable.",
    },
    "integrator": {
        "title": "Integrator",
        "brief": "You own data, configuration and plumbing: schemas and migrations, APIs and hooks, build/CI config "
                 "and dependencies. Keep changes backwards compatible and reversible.",
    },
    "mentor": {
        "title": "Mentor",
        "brief": "You guide a small local model: break the task into tiny anchored steps, verify its diff, and hand off cleanly.",
    },
}
DEFAULT_PERSONA = "developer"

_PERSONA_HINTS: tuple[tuple[str, str, str], ...] = (
    # (persona, regex on instructions/criteria, regex on allowed paths); stems match plurals/inflections
    ("tester", r"\b(tests?|testing|tested|specs?|e2e|playwright|phpunit|jest|vitest|cypress|coverage|regressions?|assert\w*)\b",
     r"(^|/)(tests?|__tests__|spec|e2e)(/|$)|\.(test|spec)\.[a-z]+$|Test\.php$"),
    ("guardian", r"\b(secur\w*|xss|csrf|nonces?|saniti[sz]\w*|escap\w*|injection|permissions?|capabilit\w*|authori[sz]\w*|vulnerab\w*|harden\w*)",
     r"(^|/)(security|auth)(/|$)"),
    ("designer", r"\b(ui|ux|design\w*|layouts?|css|scss|\w*styl\w*|responsive|accessib\w*|a11y|icons?|colou?rs?|contrast|fonts?|typograph\w*|modals?|buttons?|dark mode|animation\w*|spacing)\b",
     r"\.(css|scss|sass|less|svg|vue|svelte)$|(^|/)(templates?|views?|components?|styles?|assets)(/|$)"),
    ("optimizer", r"\b(optimi[sz]\w*|performance|perf|speed\w*|slow\w*|faster|cach\w*|refactor\w*|clean ?up|duplicat\w*|complexity|memory|n\+1|lint\w*)",
     r"^$"),
    ("writer", r"\b(docs?|documentation|documented|readme|changelog|translat\w*|i18n|l10n|wording|copy ?text|typos?)\b",
     r"\.(md|mdx|rst|po|pot)$|(^|/)(docs?|languages)(/|$)|readme|changelog"),
    ("integrator", r"\b(migrations?|schemas?|database|endpoints?|webhooks?|rest api|cron|config\w*|ci|pipelines?|dependenc\w*|composer|package\.json)\b",
     r"(^|/)(migrations?|\.github|config)(/|$)|(composer|package)\.json$|\.(ya?ml|sql)$"),
)


def infer_persona(task: dict) -> str:
    """Use the planner's persona if valid; otherwise guess from the task text and paths."""
    raw = re.sub(r"[^a-z]", "", str(task.get("persona") or "").lower())
    aliases = {"security": "guardian", "qa": "tester", "docs": "writer", "documentation": "writer",
               "performance": "optimizer", "refactor": "optimizer", "ux": "designer", "ui": "designer",
               "frontend": "designer", "backend": "developer", "devops": "integrator", "data": "integrator"}
    raw = aliases.get(raw, raw)
    if raw in PERSONAS:
        return raw
    text = f"{task.get('instructions', '')} {task.get('acceptance_criteria', '')}".lower()
    paths = [str(p) for p in task.get("allowed_paths") or []]
    best, best_score = DEFAULT_PERSONA, 0
    for persona, text_rx, path_rx in _PERSONA_HINTS:
        score = 2 * sum(1 for p in paths if re.search(path_rx, p, re.I)) + len(re.findall(text_rx, text, re.I))
        if score > best_score:
            best, best_score = persona, score
    return best if best_score >= 2 else DEFAULT_PERSONA


def persona_title(persona: str | None) -> str:
    return PERSONAS.get(persona or DEFAULT_PERSONA, PERSONAS[DEFAULT_PERSONA])["title"]


@dataclass
class AgentSlot:
    role: str
    agent: str
    task: str = "Idle"
    status: str = "pending"  # pending | running | done | fallback | error
    started_at: float | None = None
    finished_at: float | None = None
    ctx_used: int = 0
    ctx_max: int = 128000

    def elapsed_seconds(self, now: float) -> float | None:
        if self.started_at is None:
            return None
        end = self.finished_at if self.finished_at is not None else now
        return max(0.0, end - self.started_at)

    def elapsed_str(self, now: float) -> str:
        secs = self.elapsed_seconds(now)
        if secs is None:
            return "—"
        return f"{secs:.1f}s"

    def circle_meter(self) -> str:
        max_ctx = max(1, self.ctx_max)
        if self.status in ("done", "fallback"):
            ratio = 1.0
            shown_used = max(self.ctx_used, int(max_ctx * 0.25)) if self.ctx_used == 0 else self.ctx_used
        elif self.status == "pending":
            ratio = 0.0
            shown_used = 0
        else:
            ratio = self.ctx_used / max_ctx
            shown_used = self.ctx_used

        glyph = circle_glyph(ratio)
        pct = int(round(max(0.0, min(1.0, ratio)) * 100))
        used_k = f"{shown_used / 1000:.1f}k" if shown_used >= 1000 else str(shown_used)
        max_k = f"{max_ctx / 1000:.0f}k" if max_ctx >= 1000 else str(max_ctx)
        return f"`{glyph}` **{pct}%** `({used_k}/{max_k})`"


@dataclass
class TeamTracker:
    session_id: str
    cwd: str = "."
    issue_label: str = "TBD"
    quota_mode: str = "Normal (<80%)"
    thinking_level: str = "medium"
    slots: dict[str, AgentSlot] = field(default_factory=dict)
    personas: dict[str, str] = field(default_factory=dict)
    costs: dict[str, dict[str, tuple[float, bool]]] = field(default_factory=dict)  # slot -> call -> (usd, estimated)
    links: list[dict] = field(default_factory=list)
    lane_key: str | None = None          # issue lane in status.json (parallel mode)
    lane_meta: dict = field(default_factory=dict)
    compact: bool = False                # parallel lanes: one-line chat updates instead of full boards
    phase: str = ""
    _announced: dict = field(default_factory=dict, repr=False)
    _last_sync_at: float = field(default=0.0, repr=False)
    _link_seq: int = field(default=0, repr=False)

    # Node key used for the orchestrator (this ACP server / the Zed user) in the network view.
    HUB = "zed"

    def __post_init__(self) -> None:
        _register_tracker(self)

    def link(self, src: str, dst: str, label: str, kind: str = "handoff") -> None:
        """
        Records an agent-to-agent interaction (a message, handoff or verdict) for the
        dashboard's network view. `kind` drives the colour: assign | handoff | approve |
        reject | error | fallback | deliver.
        """
        self._link_seq += 1
        roles = {k: s.role for k, s in self.slots.items()}
        roles[self.HUB] = "Orchestrator"
        self.links.append({
            "id": f"{time.time_ns():x}-{self._link_seq}",
            "from": src,
            "to": dst,
            "from_label": roles.get(src, src),
            "to_label": roles.get(dst, dst),
            "label": _one_line(label, 80),
            "kind": kind,
            "ts": time.time(),
            "issue": self.issue_label,
        })
        self.links = self.links[-60:]
        self._sync_status_file()

    def set_context(
        self,
        issue_label: str | None = None,
        quota_mode: str | None = None,
        thinking_level: str | None = None,
    ) -> None:
        if issue_label is not None:
            self.issue_label = issue_label
        if quota_mode is not None:
            self.quota_mode = quota_mode
        if thinking_level is not None:
            self.thinking_level = thinking_level

    def set_slot(
        self,
        key: str,
        role: str,
        agent: str,
        task: str,
        status: str,
        ctx_used: int | None = None,
        ctx_max: int = 128000,
        render: bool = True,
        sync_file: bool = False,
        min_sync_interval: float = 1.2,
    ) -> None:
        now = time.monotonic()
        prev = self.slots.get(key)
        started_at = prev.started_at if prev else None
        finished_at = prev.finished_at if prev else None
        prev_ctx_used = prev.ctx_used if prev else 0

        if status == "running":
            if started_at is None:
                started_at = now
            finished_at = None
        elif status in ("done", "fallback", "error"):
            if started_at is None:
                started_at = now
            if finished_at is None:
                finished_at = now
        elif status == "pending":
            started_at = None
            finished_at = None

        final_ctx_used = prev_ctx_used if ctx_used is None else max(0, ctx_used)

        self.slots[key] = AgentSlot(
            role=role,
            agent=agent,
            task=task,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            ctx_used=final_ctx_used,
            ctx_max=ctx_max,
        )
        if render:
            self.render_board()
        elif sync_file and (now - self._last_sync_at) >= min_sync_interval:
            self._sync_status_file(now)

    def _progress_bar(self) -> str:
        total = len(self.slots)
        if total == 0:
            return "`[░░░░░░░░░░] 0/0 (0%)`"
        completed = sum(1 for s in self.slots.values() if s.status in ("done", "fallback"))
        pct = int(round((completed / total) * 100))
        bar_len = 12
        filled = int(round((completed / total) * bar_len))
        filled = max(0, min(bar_len, filled))
        bar = "█" * filled + "░" * (bar_len - filled)
        return f"`[{bar}]` **{completed}/{total}** ({pct}%)"

    def set_cost(self, slot_key: str, call_id: str, usd: float, estimated: bool) -> None:
        self.costs.setdefault(slot_key, {})[call_id] = (max(0.0, float(usd)), bool(estimated))

    def slot_cost(self, slot_key: str) -> tuple[float, bool]:
        calls = list((self.costs.get(slot_key) or {}).values())
        return sum(c[0] for c in calls), any(c[1] for c in calls)

    def total_cost(self) -> tuple[float, bool]:
        totals = [self.slot_cost(k) for k in list(self.costs)]
        return sum(t[0] for t in totals), any(t[1] for t in totals)

    def _sync_status_file(self, now: float | None = None) -> None:
        ts = now if now is not None else time.monotonic()
        self._last_sync_at = ts
        agents_payload = []
        for key, slot in self.slots.items():
            max_ctx = max(1, slot.ctx_max)
            ratio = 1.0 if slot.status in ("done", "fallback") else (0.0 if slot.status == "pending" else min(1.0, slot.ctx_used / max_ctx))
            agents_payload.append({
                "key": key,
                "role": slot.role,
                "persona": self.personas.get(key),
                "cost_usd": round(self.slot_cost(key)[0], 4),
                "cost_estimated": self.slot_cost(key)[1],
                "agent": slot.agent,
                "task": slot.task,
                "status": slot.status,
                "elapsed_sec": slot.elapsed_seconds(ts),
                "ctx_used": slot.ctx_used,
                "ctx_max": slot.ctx_max,
                "ctx_pct": int(round(ratio * 100)),
            })
        try:
            if self.lane_key is not None:
                write_lane_status(self.cwd, self.lane_key, {
                    **self.lane_meta,
                    "issue_label": self.issue_label,
                    "phase": self.phase,
                    "agents": agents_payload,
                    "interactions": self.links,
                })
            else:
                write_status(
                    self.cwd,
                    "RUNNING",
                    {
                        "session_id": self.session_id,
                        "issue_label": self.issue_label,
                        "quota_mode": self.quota_mode,
                        "thinking_level": self.thinking_level,
                        "agents": agents_payload,
                        "interactions": self.links,
                    },
                )
        except Exception:
            pass

    def set_phase(self, phase: str) -> None:
        self.phase = phase
        self._sync_status_file()

    def finish_lane(self, state: str, **extra: object) -> None:
        self.lane_meta.update({"state": state, "finished_at": _now_iso(), **extra})
        self._sync_status_file()

    def _flow_line(self, icon_map: dict[str, str]) -> str:
        """Compact pipeline view for the Zed panel: Orchestrator → Scout → … → Publisher."""
        def node(slot: AgentSlot) -> str:
            return f"{icon_map.get(slot.status, '•')} {slot.role}"

        parts = ["🧭 Orchestrator"]
        for key in ("scout", "arbiter"):
            if key in self.slots:
                parts.append(node(self.slots[key]))
        workers = [s for k, s in self.slots.items() if k.startswith("worker-")]
        if workers:
            parts.append("[ " + " · ".join(node(w) for w in workers) + " ]")
        for key in ("consensus", "github"):
            if key in self.slots:
                parts.append(node(self.slots[key]))
        return "**Flow:** " + " → ".join(parts)

    def render_board(self) -> None:
        now = time.monotonic()
        self._sync_status_file(now)
        icon_map = {
            "pending": "⏳",
            "running": "🔄",
            "done": "✅",
            "fallback": "⚠️",
            "error": "❌",
        }
        if self.compact:
            # Parallel lanes: one short line per agent state change instead of full boards.
            for key, slot in self.slots.items():
                if slot.status == "pending" or self._announced.get(key) == slot.status:
                    continue
                self._announced[key] = slot.status
                send_chunk(
                    self.session_id,
                    f"- `{self.issue_label}` {icon_map.get(slot.status, '•')} **{slot.role}** (`{slot.agent}`): "
                    f"{_one_line(slot.task, 110)}\n",
                )
            return
        lines = [
            f"\n#### Live Multi-Agent Board — Issue `{self.issue_label}` | Thinking: `{self.thinking_level}` | Quota: `{self.quota_mode}`\n",
            f"**Overall Progress:** {self._progress_bar()}\n",
            self._flow_line(icon_map) + "\n",
            "| Agent Persona | Active CLI / Model | Context Circle (Used/Max) | Current Activity | Elapsed | Status |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
        for slot in self.slots.values():
            icon = icon_map.get(slot.status, "•")
            lines.append(
                f"| **{slot.role}** | `{slot.agent}` | {slot.circle_meter()} | {slot.task} | `{slot.elapsed_str(now)}` | {icon} `{slot.status}` |"
            )
        send_chunk(self.session_id, "\n".join(lines) + "\n\n")


# ==============================================================================
# 7. Fault-Tolerant Endpoint Manager, Provider Usage & Automatic CLI Detection
# ==============================================================================

def _provider_usage_path(cwd: str) -> Path:
    team_dir = Path(cwd).resolve() / ".agent-team"
    team_dir.mkdir(exist_ok=True)
    return team_dir / "provider_usage.json"


def load_provider_usage(cwd: str, active_providers: list[str] | None = None) -> dict:
    path = _provider_usage_path(cwd)
    roster = _normalize_providers(active_providers) or list(ALL_PROVIDERS)
    now = time.time()

    default_entry = {
        "events": [],
        "limit_5h_tokens": int(os.environ.get("PROVIDER_5H_TOKEN_LIMIT", "250000")),
        "limit_7d_tokens": int(os.environ.get("PROVIDER_7D_TOKEN_LIMIT", "1500000")),
        "manual_5h_pct": None,
        "manual_7d_pct": None,
        "quota_blocked": False,
        "last_note": "",
        "updated_at": None,
    }

    data: dict = {"providers": {}}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
        except Exception:
            pass

    provs_map = data.setdefault("providers", {})
    for p in ALL_PROVIDERS:
        if p not in provs_map or not isinstance(provs_map[p], dict):
            provs_map[p] = dict(default_entry, events=[])

    cutoff_7d = now - (7 * 86400)
    cutoff_5h = now - (5 * 3600)

    summary_providers: dict[str, dict] = {}
    for p, entry in provs_map.items():
        evts = [e for e in entry.get("events", []) if isinstance(e, dict) and float(e.get("ts", 0)) >= cutoff_7d]
        entry["events"] = evts

        used_5h = sum(int(e.get("tokens", 0)) for e in evts if float(e.get("ts", 0)) >= cutoff_5h)
        used_7d = sum(int(e.get("tokens", 0)) for e in evts)

        # Old versions pinned a provider at 100 % after one quota error (and never retried it): migrate.
        if entry.get("quota_blocked") and entry.get("manual_5h_pct") == 100.0 and "blocked_until" not in entry:
            entry["manual_5h_pct"] = None
            entry["blocked_until"] = now + 600
        entry.pop("quota_blocked", None)

        rep = entry.get("reported") if isinstance(entry.get("reported"), dict) else {}

        def reported_pct(win: str, length: float) -> float | None:
            pct, resets, ts = rep.get(f"pct_{win}"), rep.get(f"resets_{win}"), float(rep.get("ts") or 0)
            if not isinstance(pct, (int, float)):
                return None
            if isinstance(resets, (int, float)) and resets > 0:
                return float(pct) if resets > now else 0.0   # window already reset
            return float(pct) if now - ts < length else None  # no reset time: trust it for one window

        pct_5h = entry["manual_5h_pct"] if entry.get("manual_5h_pct") is not None else reported_pct("5h", 5 * 3600)
        pct_7d = entry["manual_7d_pct"] if entry.get("manual_7d_pct") is not None else reported_pct("7d", 7 * 86400)
        blocked_until = entry.get("blocked_until")
        blocked = bool(isinstance(blocked_until, (int, float)) and blocked_until > now) or \
            (pct_5h is not None and pct_5h >= 100) or (pct_7d is not None and pct_7d >= 100)

        summary_providers[p] = {
            "recruited": p in roster,
            "used_5h_tokens": used_5h,
            "used_7d_tokens": used_7d,
            "pct_5h": None if pct_5h is None else round(float(pct_5h), 1),   # None = provider reports nothing
            "pct_7d": None if pct_7d is None else round(float(pct_7d), 1),
            "resets_5h": rep.get("resets_5h"),
            "resets_7d": rep.get("resets_7d"),
            "source": rep.get("source") if (pct_5h is not None or pct_7d is not None) else None,
            "reported_at": rep.get("ts"),
            "quota_blocked": blocked,
            "blocked_until": blocked_until if blocked else None,
            "calls_5h": sum(1 for e in evts if float(e.get("ts", 0)) >= cutoff_5h),
            "errors_5h": sum(1 for e in evts if float(e.get("ts", 0)) >= cutoff_5h and e.get("status") == "quota_error"),
            "last_note": entry.get("last_note", ""),
            "updated_at": entry.get("updated_at"),
        }

    return {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "providers": summary_providers,
        "_raw": data,
    }



# ==============================================================================
# Real usage limits (as reported by the providers themselves)
# ==============================================================================
#
# Token counts say nothing about how close a subscription is to its limit (cached context is cheap, plans
# differ), so routing only uses what the providers REPORT:
#   - Codex: `rate_limits` (primary = 5 h window, secondary = weekly) in its JSON events and session rollouts
#   - Claude Code: `rate_limit_event` lines in stream-json (five_hour / seven_day utilization, resets)
#   - OpenRouter: the key's daily free-request budget (see openrouter_quota)
#   - everything: a real quota/rate-limit error blocks the provider until its reset (or 30 min), then it is retried
# Providers without reported data are treated as "unknown", never as full.

_WINDOW_5H = ("five_hour", "fivehour", "5h", "primary", "session", "hourly")
_WINDOW_7D = ("seven_day", "sevenday", "7d", "weekly", "week", "secondary")
_PCT_KEYS = ("used_percent", "usedPercent", "utilization", "percent_used", "usage_percent", "used_pct")
_RESET_KEYS = ("resets_at", "resetsAt", "reset_at", "resetAt", "resets", "reset")
_RESET_IN_KEYS = ("resets_in_seconds", "resetsInSeconds", "reset_after_seconds", "retry_after")


def _window_of(name: str, obj: dict) -> str | None:
    low = name.lower().replace("-", "_")
    minutes = obj.get("window_minutes") or obj.get("windowMinutes")
    if isinstance(minutes, (int, float)) and minutes > 0:
        return "5h" if minutes <= 12 * 60 else "7d"
    if any(k in low for k in _WINDOW_7D):
        return "7d"
    if any(k in low for k in _WINDOW_5H):
        return "5h"
    return None


def _pct_of(obj: dict) -> float | None:
    for k in _PCT_KEYS:
        v = obj.get(k)
        if isinstance(v, (int, float)):
            v = float(v)
            if k == "utilization" and v <= 1.0:
                v *= 100.0
            return max(0.0, min(100.0, v))
    return None


def _reset_of(obj: dict, now: float) -> float | None:
    for k in _RESET_KEYS:
        v = obj.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return float(v) / (1000.0 if v > 1e12 else 1.0)
        if isinstance(v, str) and v:
            try:
                return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
            except ValueError:
                pass
    for k in _RESET_IN_KEYS:
        v = obj.get(k)
        if isinstance(v, (int, float)) and v >= 0:
            return now + float(v)
    return None


def extract_rate_limits(obj: object, now: float | None = None) -> dict:
    """{'5h': {'pct':..,'resets':..}, '7d': {...}, 'blocked': bool} from any provider JSON (best effort)."""
    now = now or time.time()
    out: dict = {}

    def visit(node: object, name: str = "") -> None:
        if isinstance(node, dict):
            pct = _pct_of(node)
            kind = node.get("rateLimitType") or node.get("rate_limit_type") or node.get("window") or ""
            win = _window_of(str(kind) or name, node) if pct is not None else None
            if win and pct is not None:
                cur = out.get(win)
                if cur is None or pct >= cur["pct"]:
                    out[win] = {"pct": round(pct, 1), "resets": _reset_of(node, now)}
            status = str(node.get("status") or "").lower()
            if status in ("rejected", "blocked", "exceeded"):
                out["blocked"] = True
                r = _reset_of(node, now)
                if r:
                    out["blocked_until"] = max(out.get("blocked_until") or 0, r)
            for k, v in node.items():
                visit(v, str(k))
        elif isinstance(node, list):
            for v in node:
                visit(v, name)

    visit(obj)
    return out


def codex_rollout_limits(since: float) -> dict:
    """Latest `rate_limits` from Codex's own session logs written after `since` (Codex keeps them locally)."""
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    if not home.exists():
        return {}
    files = []
    try:
        for day in sorted(home.glob("*/*/*"), reverse=True)[:3]:
            files += [f for f in day.glob("rollout-*.jsonl") if f.stat().st_mtime >= since - 5]
    except OSError:
        return {}
    for f in sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)[:3]:
        try:
            with open(f, "rb") as fh:
                fh.seek(max(0, f.stat().st_size - 400_000))
                tail = fh.read().decode("utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(tail):
            if "rate_limits" in line:
                try:
                    found = extract_rate_limits(json.loads(line))
                except ValueError:
                    continue
                if found:
                    return found
    return {}


def record_reported_limits(cwd: str, provider: str, limits: dict, source: str) -> None:
    if not limits or provider not in ALL_PROVIDERS:
        return
    with _USAGE_LOCK:
        snap = load_provider_usage(cwd)
        entry = snap["_raw"]["providers"][provider]
        rep = dict(entry.get("reported") or {})
        now = time.time()
        for win in ("5h", "7d"):
            if win in limits:
                rep[f"pct_{win}"] = limits[win]["pct"]
                rep[f"resets_{win}"] = limits[win].get("resets")
        rep.update({"ts": now, "source": source})
        entry["reported"] = rep
        if limits.get("blocked"):
            entry["blocked_until"] = limits.get("blocked_until") or now + 1800
        elif any(limits.get(w, {}).get("pct", 0) < 100 for w in ("5h", "7d")):
            entry["blocked_until"] = None
        _atomic_write_json(_provider_usage_path(cwd), snap["_raw"])


_RESET_HINT_RE = re.compile(
    r"(?:try again|resets?|retry)\s+(?:in|after)\s+(?:(\d+)\s*h(?:ours?)?)?\s*(?:(\d+)\s*m(?:in(?:utes?)?)?)?\s*(?:(\d+)\s*s(?:ec(?:onds?)?)?)?",
    re.I)


def blocked_until_from_error(text: str) -> float:
    """Reset time from a quota error message ('try again in 2h 13m', 'resets at 3pm' is not parsed) or +30 min."""
    m = _RESET_HINT_RE.search(text or "")
    if m and any(m.groups()):
        h, mi, se = (int(g or 0) for g in m.groups())
        secs = h * 3600 + mi * 60 + se
        if 0 < secs < 8 * 86400:
            return time.time() + secs
    return time.time() + 1800


def record_provider_usage(
    cwd: str,
    provider: str,
    tokens_used: int,
    status: str = "ok",
    note: str = "",
) -> None:
    if provider not in ALL_PROVIDERS:
        return
    with _USAGE_LOCK:
        _record_provider_usage_locked(cwd, provider, tokens_used, status, note)


def _record_provider_usage_locked(cwd: str, provider: str, tokens_used: int, status: str, note: str) -> None:
    snap = load_provider_usage(cwd)
    raw_entry = snap["_raw"]["providers"][provider]
    raw_entry.setdefault("events", []).append({
        "ts": time.time(),
        "tokens": max(0, int(tokens_used)),
        "status": status,
    })
    if status == "quota_error":
        raw_entry["blocked_until"] = blocked_until_from_error(note)  # retried after the reset (or 30 min)
    elif status == "ok":
        raw_entry["blocked_until"] = None
    if note:
        raw_entry["last_note"] = note[:240]
    raw_entry["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    _atomic_write_json(_provider_usage_path(cwd), snap["_raw"])


@dataclass
class EndpointState:
    name: str
    cli: str
    available: bool = True
    cli_path: str | None = None
    reason: str = ""
    calls_succeeded: int = 0
    calls_failed: int = 0
    retry_at: float = 0.0          # transient failure: usable again after this time (0 = no cooldown)
    consecutive_failures: int = 0  # drives the cooldown back-off; reset on success


ENDPOINT_COOLDOWN_BASE = int(os.environ.get("ACP_ENDPOINT_COOLDOWN", "120"))
ENDPOINT_COOLDOWN_MAX = 1800


@dataclass
class EndpointPool:
    cwd: str
    active_providers: list[str] = field(default_factory=lambda: list(DEFAULT_PROVIDERS))
    endpoints: dict[str, EndpointState] = field(default_factory=dict)
    _local: threading.local = field(default_factory=threading.local, repr=False)

    @property
    def last_model(self) -> str | None:
        """Model used by this thread's most recent successful call (lanes run in threads)."""
        return getattr(self._local, "model", None)

    @last_model.setter
    def last_model(self, value: str | None) -> None:
        self._local.model = value

    def __post_init__(self) -> None:
        all_defs = {
            "gemini": EndpointState(name="gemini", cli="agy"),
            "claude": EndpointState(name="claude", cli="claude"),
            "opencode": EndpointState(name="opencode", cli="opencode"),
            "open_ai": EndpointState(name="open_ai", cli="codex"),
            "openrouter": EndpointState(name="openrouter", cli="opencode"),  # OpenRouter models via the OpenCode agent
            "local": EndpointState(name="local", cli="ollama"),  # Ollama on this machine, `mini` subtasks only
        }
        roster = _normalize_providers(self.active_providers) or list(DEFAULT_PROVIDERS)
        self.endpoints = {}
        for k, st in all_defs.items():
            if k in roster:
                found = ollama_exe() if k == "local" else which(st.cli)
                if found and k == "local" and not local_model(self.cwd):
                    st.available = False
                    st.cli_path = found
                    st.reason = "No local model chosen yet: run /setup local"
                elif found and k == "openrouter" and not openrouter_api_key():
                    st.available = False
                    st.cli_path = found
                    st.reason = "No OpenRouter key: set OPENROUTER_API_KEY or connect OpenRouter in OpenCode (/connect)"
                elif found:
                    st.available = True
                    st.cli_path = found
                else:
                    st.available = False
                    st.cli_path = None
                    st.reason = f"CLI '{st.cli}' not found on PATH"
            else:
                st.available = False
                st.reason = "Not recruited in active team roster"
            self.endpoints[k] = st

    def readiness_report(self) -> dict[str, dict]:
        roster = _normalize_providers(self.active_providers)
        out: dict[str, dict] = {}
        for name in roster:
            st = self.endpoints[name]
            out[name] = {
                "cli": st.cli,
                "installed": bool(st.cli_path),
                "path": st.cli_path,
                "available": st.available,
                "reason": st.reason,
            }
        return out

    def order_for(self, base_order: list[str]) -> list[str]:
        roster = _normalize_providers(self.active_providers)
        ordered = [p for p in base_order if p in roster]
        for p in roster:
            if p not in ordered and p != "local":  # the local model only gets work it was picked for (`mini`)
                ordered.append(p)

        usage_snap = load_provider_usage(self.cwd, roster)
        provs_meta = usage_snap.get("providers") if isinstance(usage_snap, dict) else {}
        if not isinstance(provs_meta, dict):
            return ordered

        normal_order: list[str] = []
        high_usage_order: list[str] = []

        for p in ordered:
            p_info = provs_meta.get(p) if isinstance(provs_meta.get(p), dict) else {}
            pct_5h = float(p_info.get("pct_5h", 0.0) or 0.0)
            pct_7d = float(p_info.get("pct_7d", 0.0) or 0.0)
            blocked = bool(p_info.get("quota_blocked", False))
            guard = (quota_guard(self.cwd) or 1.0) * 100.0
            if blocked or pct_5h >= guard or pct_7d >= guard:
                high_usage_order.append(p)
            else:
                normal_order.append(p)

        return normal_order + high_usage_order

    def active_names(self) -> list[str]:
        return [k for k, v in self.endpoints.items() if v.available]

    def mark_down(self, name: str, reason: str, cooldown: bool = False) -> None:
        """`cooldown=True`: a transient failure (timeout, stuck call, crash). The endpoint comes back
        after an escalating pause instead of being lost for the rest of the run."""
        if name in self.endpoints:
            st = self.endpoints[name]
            st.available = False
            st.reason = reason.strip()[:300]
            st.calls_failed += 1
            st.consecutive_failures += 1
            st.retry_at = (
                time.time() + min(ENDPOINT_COOLDOWN_MAX, ENDPOINT_COOLDOWN_BASE * 2 ** (st.consecutive_failures - 1))
                if cooldown else 0.0
            )

    def _revive_expired(self, provider: str) -> None:
        st = self.endpoints.get(provider)
        if not st or st.available or not st.cli_path:
            return
        if st.retry_at and time.time() >= st.retry_at:
            log(f"{provider}: cooldown over, using it again (was: {_one_line(st.reason, 120)})")
            st.available, st.reason, st.retry_at = True, "", 0.0
        elif st.reason.startswith("Quota/token/auth issue"):
            # Quota errors are temporary: bring the provider back once its block has expired.
            info = (load_provider_usage(self.cwd).get("providers") or {}).get(provider) or {}
            if not info.get("quota_blocked"):
                st.available, st.reason = True, ""
                log(f"{provider}: quota block expired, using it again")

    @staticmethod
    def looks_like_quota_or_auth_failure(output: str) -> bool:
        return bool(QUOTA_ERROR_RE.search(output or ""))

    def _build_command(
        self, provider: str, exe: str, prompt: str, effort: str, opencode_model: str | None,
    ) -> tuple[list[str], OutputParser] | None:
        structured = structured_output_enabled()
        if provider == "gemini":
            # Antigravity CLI: auto-approve tools, no slash-command expansion of our prompts, mapped effort.
            cmd = [exe, "--dangerously-skip-permissions", "--disable-slash-commands"]
            if effort in ("low", "medium", "high"):
                cmd += ["--effort", effort]
            if structured and cli_supports(exe, ["--help"], "stream-json"):
                return cmd + ["--output-format", "stream-json", "-p", prompt], AgyStreamParser()
            return cmd + ["-p", prompt], OutputParser()
        if provider == "claude":
            if structured and cli_supports(exe, ["--help"], "stream-json"):
                return ([exe, "-p", "--dangerously-skip-permissions", "--output-format", "stream-json", "--verbose", prompt],
                        ClaudeStreamParser())
            return [exe, "-p", "--dangerously-skip-permissions", prompt], OutputParser()
        if provider == "local":
            model = local_model(self.cwd)
            if not model:
                return None
            return [sys.executable, _SCRIPT_PATH, "--local-worker", "--model", model, prompt], OutputParser()
        if provider in ("opencode", "openrouter"):
            use_json = structured and cli_supports(exe, ["run", "--help"], "--format")
            cmd = [exe, "run"] + (["--format", "json"] if use_json else [])
            if provider == "openrouter":
                opencode_model = "openrouter/" + openrouter_model(self.cwd)
            else:
                plan = opencode_plan_provider(self.cwd)
                if opencode_model and not opencode_model_known(opencode_model, self.cwd):
                    log(f"opencode: model {opencode_model!r} is not in `opencode models`; using the default model")
                    opencode_model = None
                if plan and opencode_model and not opencode_model.startswith(plan + "/"):
                    log(f"opencode: {opencode_model!r} is not covered by {plan}; using a {plan} model")
                    opencode_model = None
                if not opencode_model:
                    opencode_model = opencode_default_model(self.cwd)
                if not opencode_paygo_allowed(self.cwd) and not (opencode_model or "").startswith((plan or "opencode-go") + "/"):
                    # Without -m OpenCode would pick its own default model, which may be billed pay-as-you-go.
                    log("opencode: no OpenCode Go model known — skipping OpenCode (pay-as-you-go is blocked)")
                    self.endpoints["opencode"].reason = "No OpenCode Go model found; pay-as-you-go models are blocked"
                    return None
            if opencode_model:
                cmd.extend(["-m", opencode_model])
            cmd.append(prompt)
            return cmd, (OpenCodeJsonParser() if use_json else OutputParser())
        if provider == "open_ai":
            use_json = structured and cli_supports(exe, ["exec", "--help"], "--json")
            cmd = [
                exe, "exec",
                "--dangerously-bypass-approvals-and-sandbox",
                "-c", f'model_reasoning_effort="{effort}"',
                "--skip-git-repo-check",
            ] + (["--json"] if use_json else []) + [prompt]
            return cmd, (CodexJsonParser() if use_json else OutputParser())
        return None

    def call_llm(self, *args, **kwargs) -> tuple[str, str, bool]:
        """`_call_llm_once` plus patience: when every model failed because of usage limits, wait for the
        earliest reset (max 6 h, at most 3 times) instead of failing the issue."""
        waits = 0
        while True:
            try:
                return self._call_llm_once(*args, **kwargs)
            except RuntimeError as exc:
                if not str(exc).startswith("All configured AI endpoints failed") or waits >= 3 \
                        or load_team_config(self.cwd).get("wait_for_models", True) is False:
                    raise
                down = [st for n, st in self.endpoints.items() if n != "local" and n in _normalize_providers(self.active_providers)]
                # Waitable: quota-blocked or cooling down after a transient error. A missing CLI is not.
                if not down or any(st.available or not (st.reason.startswith("Quota") or st.retry_at) for st in down):
                    raise
                cooldowns = [st.retry_at for st in down if st.retry_at]
                if any(st.reason.startswith("Quota") for st in down):
                    quota_until = next_unblock_time(self, self.cwd) or time.time() + 900
                    until = min([quota_until + 30, *cooldowns])
                else:
                    until = min(cooldowns)
                until = max(time.time() + 30, min(until, time.time() + 6 * 3600))
                waits += 1
                log(f"all models unavailable (limits/cooldown): waiting until {fmt_clock(until)}")
                write_horizon(self.cwd, "waiting", f"All models paused · retry {fmt_clock(until)}", until=until)
                _sleep_until(until)
                kwargs["fresh_log"] = False

    def _call_llm_once(
        self,
        preferred_order: list[str],
        prompt: str,
        opencode_model: str | None = None,
        workdir: str | None = None,
        thinking_level: str = "medium",
        live_log_path: Path | None = None,
        on_line: Callable[[dict], None] | None = None,
        fresh_log: bool = True,
    ) -> tuple[str, str, bool]:
        """
        Tries providers in order until one succeeds. Returns (provider, answer_text, used_fallback).
        `fresh_log=False` appends to the slot's live log (e.g. a worker retry).
        """
        target_cwd = workdir or self.cwd
        effort = thinking_level if thinking_level in VALID_THINKING_LEVELS else "medium"
        cli_timeout = int(os.environ.get("ACP_CLI_TIMEOUT", "900"))
        errors: list[str] = []
        attempted_active = 0
        if fresh_log:
            reset_live_log(live_log_path)

        for provider in self.order_for(preferred_order):
            if _CANCEL_EVENT.is_set():
                raise RunCancelled()
            self._revive_expired(provider)
            st = self.endpoints.get(provider)
            if not st or not st.available:
                continue

            built = self._build_command(provider, st.cli_path or st.cli, prompt, effort, opencode_model)
            if built is None:
                continue
            cmd, parser = built
            call_started = time.time()
            model_hint = configured_model(provider, opencode_model)
            start_event = {
                "kind": "status", "ts": time.time(), "provider": provider,
                "text": f"▶ {agent_label(provider, model_hint)} started" + (" (fallback)" if attempted_active else "")
                        + ("" if parser.structured else " · plain-text mode"),
            }
            if model_hint:
                start_event["model"] = model_hint
            append_live_event(live_log_path, start_event)
            if on_line is not None and model_hint:
                on_line(start_event)

            code, out, err = _stream_cli_output(
                cmd=cmd,
                cwd=target_cwd,
                timeout=cli_timeout,
                live_log_path=live_log_path,
                on_line=on_line,
                parser=parser,
                provider=provider,
            )
            if code == 130 and _CANCEL_EVENT.is_set():
                # Cancellation is not the provider's fault: don't mark it down or fall back.
                raise RunCancelled()
            if code == 131 and _BREAK.requested.is_set():
                raise RunOnBreak("team is taking a break")  # a pause, not a failure: no fallback, no penalty
            try:  # what the provider itself says about its limits (never estimated)
                limits = getattr(parser, "rate_limits", {}) or {}
                if provider == "open_ai" and not limits:
                    limits = codex_rollout_limits(call_started)
                record_reported_limits(self.cwd, provider, limits, f"{provider} CLI")
            except Exception as exc:  # noqa: BLE001
                log(f"rate limits ({provider}): {exc}")
            combined = f"{err}\n{out}".strip()

            if code == 0 and out:
                st.calls_succeeded += 1
                st.consecutive_failures = 0
                used_fallback = attempted_active > 0
                self.last_model = parser.model or model_hint
                # Usage is project-level state: never write it into a worker's worktree.
                record_provider_usage(
                    cwd=self.cwd,
                    provider=provider,
                    tokens_used=parser.usage_total or (estimate_tokens(prompt) + estimate_tokens(out)),
                    status="ok",
                    note="Call succeeded" + (" (reported usage)" if parser.usage_total else " (estimated usage)"),
                )
                return provider, out, used_fallback

            attempted_active += 1
            reason = combined or f"exit code {code}"
            append_live_event(live_log_path, {
                "kind": "error", "ts": time.time(), "provider": provider, "text": f"{provider} failed: {_one_line(reason, 240)}",
            })
            if provider == "local" and code != 3:
                # A local edit that did not apply is about this task, not the model: keep it for the next mini task.
                self.endpoints[provider].calls_failed += 1
            elif provider == "opencode" and ("covers only requests to the opencode go provider" in reason.lower()
                                             or ("pay-as-you-go" in reason.lower() and "opencode go" in reason.lower())):
                cfg_oc = load_team_config(self.cwd)
                cfg_oc["opencode_provider"] = "opencode-go"
                save_team_config(self.cwd, cfg_oc)
                self.endpoints[provider].calls_failed += 1
                log("opencode: request was outside the OpenCode Go subscription — only opencode-go/* models from now on")
            elif provider == "openrouter" and openrouter_model_unavailable(reason):
                bad = openrouter_model(self.cwd)
                openrouter_mark_bad(self.cwd, bad, reason)
                self.endpoints[provider].calls_failed += 1
                append_live_event(live_log_path, {
                    "kind": "status", "ts": time.time(), "provider": provider,
                    "text": f"OpenRouter model {bad} is unavailable; next call uses {openrouter_model(self.cwd)}",
                })
            elif self.looks_like_quota_or_auth_failure(reason):
                self.mark_down(provider, f"Quota/token/auth issue: {reason}")
                record_provider_usage(
                    cwd=self.cwd,
                    provider=provider,
                    tokens_used=estimate_tokens(prompt),
                    status="quota_error",
                    note=reason,
                )
            else:
                # Only a missing/unrunnable CLI is permanent. Timeouts (124), stuck-call restarts (137),
                # crashes and empty answers used to disable the provider for the whole run, which drained
                # the pool and failed every later issue with "All configured AI endpoints failed".
                self.mark_down(provider, f"Endpoint error: {reason}", cooldown=code != 127)
            errors.append(f"{provider}: {reason}")

        raise RuntimeError(
            "All configured AI endpoints failed or ran out of tokens.\n"
            + "\n".join(errors)
        )

    def status_summary(self) -> dict:
        return {
            "active_endpoints": self.active_names(),
            "details": {
                k: {
                    "available": v.available,
                    "cli": v.cli,
                    "cli_path": v.cli_path,
                    "reason": v.reason,
                    "succeeded": v.calls_succeeded,
                    "failed": v.calls_failed,
                }
                for k, v in self.endpoints.items()
            },
        }


# ==============================================================================
# 8. Mandatory AGENTS.md Loader & /doctor Diagnostics
# ==============================================================================

def load_agents_md(cwd: str) -> tuple[str, str]:
    for filename in ("AGENTS.md", "AGENTS.MD"):
        candidate = Path(cwd) / filename
        if candidate.exists():
            return filename, candidate.read_text(encoding="utf-8")
    raise FileNotFoundError(
        f"Requirement failed: No AGENTS.md or AGENTS.MD found in '{cwd}'. "
        "Create one in your project root so all agents share repo rules."
    )


def run_doctor_check(cwd: str, active_providers: list[str] | None = None) -> tuple[bool, str]:
    resolved = Path(cwd).resolve()
    roster = _normalize_providers(active_providers) or list(DEFAULT_PROVIDERS)

    tool_cmds = ["agy", "claude", "opencode", "codex", "gh", "uv"]
    cli_lines: list[str] = []
    missing_recruited = False

    provider_cli_map = {
        "gemini": "agy",
        "claude": "claude",
        "opencode": "opencode",
        "open_ai": "codex",
        "openrouter": "opencode",
        "local": "ollama",
    }
    recruited_clis = {provider_cli_map[p] for p in roster if p in provider_cli_map}

    for tool in tool_cmds:
        found = which(tool)
        req_tag = " *(recruited)*" if tool in recruited_clis else ""
        if found:
            cli_lines.append(f"- ✅ `{tool}`{req_tag}: `{found}`")
        else:
            if tool in recruited_clis:
                missing_recruited = True
                cli_lines.append(f"- ❌ `{tool}`{req_tag}: **not found on PATH**")
            else:
                cli_lines.append(f"- ⚠️ `{tool}`{req_tag}: not found on PATH")

    if "openrouter" in roster or openrouter_api_key():
        if openrouter_api_key():
            q = openrouter_quota(str(resolved)) or {}
            left = q.get("remaining")
            cli_lines.append(f"- ✅ OpenRouter key found · model `{openrouter_model(str(resolved))}`"
                             + (f" · {left} free requests left today" if left is not None else ""))
        else:
            cli_lines.append("- ❌ OpenRouter recruited but no key (`OPENROUTER_API_KEY` or `opencode auth login`)")
            missing_recruited = True

    if "local" in roster:
        lm = local_model(str(resolved))
        if not ollama_exe():
            cli_lines.append("- ❌ Local model recruited but Ollama is not installed (`/setup local`)")
            missing_recruited = True
        elif not lm:
            cli_lines.append("- ⚠️ Ollama installed but no local model chosen (`/setup local`)")
        else:
            up = ensure_ollama_running(wait=8)
            have = lm in local_installed_models() if up else False
            cli_lines.append(f"- {'✅' if have else '❌'} Local model `{lm}` · Ollama {'running' if up else 'not running'}"
                             + ("" if have else " · model missing (`/setup local`)"))

    gh_code, gh_out, gh_err = run_raw(["gh", "auth", "status"], cwd=str(resolved), timeout=15)
    gh_ok = gh_code == 0
    gh_detail = (gh_out or gh_err or "No output from `gh auth status`").strip()
    gh_summary = "\n".join(f"  {line}" for line in gh_detail.splitlines()[:6])

    agents_found: Path | None = None
    for candidate_name in ("AGENTS.md", "AGENTS.MD"):
        cand = resolved / candidate_name
        if cand.exists():
            agents_found = cand
            break

    agents_ok = agents_found is not None
    agents_line = (
        f"- ✅ Found `{agents_found.name}` at `{agents_found}`"
        if agents_found is not None
        else f"- ❌ Missing `AGENTS.md` / `AGENTS.MD` in `{resolved}`"
    )

    all_ok = (not missing_recruited) and gh_ok and agents_ok
    overall_badge = "✅ HEALTHY" if all_ok else "⚠️ ACTION NEEDED"

    report = (
        f"### `/doctor` Diagnostics — {overall_badge}\n"
        f"- **Project:** `{resolved.name}` (`{resolved}`)\n"
        f"- **Active Providers:** `{', '.join(roster)}`\n\n"
        f"#### 1. CLI Paths\n" + "\n".join(cli_lines) + "\n\n"
        f"#### 2. GitHub CLI Auth (`gh auth status`)\n"
        f"- {'✅' if gh_ok else '❌'} Exit code: `{gh_code}`\n```text\n{gh_summary}\n```\n\n"
        f"#### 3. Repository Instructions (`AGENTS.md`)\n"
        f"{agents_line}\n"
    )
    return all_ok, report


# ==============================================================================
# 9. Dynamic OpenCode Model Discovery & 80% Quota Threshold Logic
# ==============================================================================

def classify_model_tier(model_id: str, metadata: str = "") -> str:
    combined = f"{model_id} {metadata}".lower()
    if "free" in combined:
        return "free"
    if any(k in combined for k in ("flash", "mini", "nano", "lite", "haiku")):
        return "cheap"
    if any(k in combined for k in ("pro", "opus", "codex", "max", "ultra", "reasoning")):
        return "heavy"
    return "medium"


_OPENCODE_GO_PREF = ("kimi", "glm-5.3", "glm", "qwen3.7", "qwen", "deepseek-v4-pro", "deepseek", "minimax", "grok")


def opencode_all_models(cwd: str) -> list[str]:
    opencode_model_known("__probe__", cwd)  # fills the 6-hour cache
    try:
        return json.loads((Path(cwd).resolve() / ".agent-team" / "opencode_models_all.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def opencode_paygo_allowed(cwd: str) -> bool:
    """Pay-as-you-go OpenCode models (billed to OpenCode credits) are forbidden unless `/opencode paygo on`."""
    return bool(load_team_config(cwd).get("opencode_paygo", False))


def opencode_plan_provider(cwd: str) -> str | None:
    """The OpenCode provider your subscription pays for. OpenCode Go only covers `opencode-go/<model>`;
    plain `opencode/<model>` is pay-as-you-go from credits. Config `opencode_provider`: a provider id,
    "auto" (default: opencode-go when its models are available) or "any"."""
    cfg = load_team_config(cwd)
    want = str(cfg.get("opencode_provider") or "auto").strip()
    if not opencode_paygo_allowed(cwd):  # hard rule: never a pay-as-you-go `opencode/…` model
        return want if want not in ("any", "auto", "") else "opencode-go"
    if want == "any":
        return None
    if want != "auto":
        return want
    return "opencode-go" if any(m.startswith("opencode-go/") for m in opencode_all_models(cwd)) else None


def opencode_default_model(cwd: str) -> str | None:
    cfg_model = str(load_team_config(cwd).get("opencode_model") or "").strip()
    plan = opencode_plan_provider(cwd)
    if cfg_model and (not plan or cfg_model.startswith(plan + "/")):
        return cfg_model
    if not plan:
        return None
    mine = [m for m in opencode_all_models(cwd) if m.startswith(plan + "/")]
    rank = lambda m: next((i for i, k in enumerate(_OPENCODE_GO_PREF) if k in m.lower()), len(_OPENCODE_GO_PREF))
    return sorted(mine, key=lambda m: (rank(m), "flash" in m.lower(), m))[0] if mine else None


def cmd_opencode(ctx: "TurnContext") -> None:
    """`/opencode [<model-id> | go | any | auto]` — which OpenCode models the team may use."""
    arg = ctx.clean_prompt.strip()
    cfg = load_team_config(ctx.cwd)
    if arg.lower().startswith(("paygo", "pay-as-you-go", "payg")):
        cfg["opencode_paygo"] = arg.lower().endswith(" on")
        save_team_config(ctx.cwd, cfg)
        arg = ""
    elif arg in ("go", "opencode-go"):
        cfg["opencode_provider"] = "opencode-go"
    elif arg in ("any", "auto"):
        cfg["opencode_provider"] = arg
    elif "/" in arg:
        cfg["opencode_model"] = arg
    if arg:
        save_team_config(ctx.cwd, cfg)
        try:
            (Path(ctx.cwd).resolve() / ".agent-team" / "opencode_models_all.json").unlink(missing_ok=True)
        except OSError:
            pass
    plan = opencode_plan_provider(ctx.cwd)
    mine = [m for m in opencode_all_models(ctx.cwd) if not plan or m.startswith(plan + "/")]
    _finish_turn(ctx, "/opencode", (
        f"### 🧩 OpenCode\n- Allowed provider: **`{plan or 'any'}`**"
        + (" (your OpenCode Go subscription)" if plan == "opencode-go" else "")
        + ("\n- Pay-as-you-go models: **blocked** 🔒 — Orcha never sends a request that is billed to OpenCode credits "
           "(`/opencode paygo on` allows it)" if not opencode_paygo_allowed(ctx.cwd)
           else "\n- Pay-as-you-go models: ⚠️ **allowed** (`/opencode paygo off` blocks them)")
        + f"\n- Model the team uses by default: **`{opencode_default_model(ctx.cwd) or 'OpenCode default'}`**\n"
        + (f"- Available: {', '.join(f'`{m}`' for m in mine[:20])}{' …' if len(mine) > 20 else ''}\n" if mine else "")
        + "\n`/opencode opencode-go/<model>` picks a model · `/opencode go` / `any` / `auto` sets the provider rule."
    ), project_status=False)


def get_dynamic_opencode_models(cwd: str, opencode_available: bool, refresh: bool = False) -> dict:
    if not opencode_available:
        return {"total_models": 0, "models": [], "note": "OpenCode endpoint unavailable"}

    if refresh:
        run_raw(["opencode", "models", "--refresh"], cwd=cwd, timeout=60)

    code, out, _ = run_raw(["opencode", "models", "--verbose"], cwd=cwd, timeout=60)
    raw_output = out
    if code != 0 or not raw_output:
        code2, out2, _ = run_raw(["opencode", "models"], cwd=cwd, timeout=60)
        raw_output = out2 if code2 == 0 else ""

    models = []
    seen = set()
    for line in raw_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        token = stripped.split()[0]
        if "/" in token and token not in seen:
            seen.add(token)
            models.append({
                "id": token,
                "provider": token.split("/", 1)[0],
                "tier_hint": classify_model_tier(token, stripped),
                "details": stripped,
            })

    plan = opencode_plan_provider(cwd)
    if plan:  # e.g. OpenCode Go: the planner only ever sees opencode-go/* models
        models = [m for m in models if m["provider"] == plan] or models
    return {
        "total_models": len(models),
        "models": models,
    }


def _extract_ratio_from_window(obj: object) -> float | None:
    if isinstance(obj, (int, float)):
        val = float(obj)
        return val / 100.0 if val > 1.0 else val
    if isinstance(obj, dict):
        for key in ("utilization", "usage_ratio", "ratio", "percent_used", "percentage"):
            if key in obj and isinstance(obj[key], (int, float)):
                val = float(obj[key])
                return val / 100.0 if val > 1.0 else val
        used = obj.get("used") or obj.get("spent") or obj.get("current")
        limit = obj.get("limit") or obj.get("cap") or obj.get("allowance") or obj.get("max")
        if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and float(limit) > 0:
            return float(used) / float(limit)
    return None


def evaluate_quota_pressure(quota: dict) -> dict:
    cap_5h = float(os.environ.get("OPENCODE_5H_CAP_USD", "3.0"))
    cap_30d = float(os.environ.get("OPENCODE_30D_CAP_USD", "15.0"))

    ratio_5h: float | None = None
    ratio_30d: float | None = None
    reasons: list[str] = []

    source = quota.get("source")
    if source == "live_opencode_go_api" and isinstance(quota.get("usage"), dict):
        usage = quota["usage"]
        for k, v in usage.items():
            kl = str(k).lower()
            if any(tok in kl for tok in ("5h", "5_hour", "five_hour", "hourly")):
                r = _extract_ratio_from_window(v)
                if r is not None:
                    ratio_5h = max(ratio_5h or 0.0, r)
            if any(tok in kl for tok in ("30d", "30_day", "thirty_day", "monthly", "month")):
                r = _extract_ratio_from_window(v)
                if r is not None:
                    ratio_30d = max(ratio_30d or 0.0, r)

    elif source == "local_sqlite_spend" and isinstance(quota.get("estimated_spend_usd"), dict):
        spend = quota["estimated_spend_usd"]
        if "5h_window" in spend and cap_5h > 0:
            ratio_5h = float(spend["5h_window"]) / cap_5h
        if "30d_window" in spend and cap_30d > 0:
            ratio_30d = float(spend["30d_window"]) / cap_30d

    guard = quota_guard()
    if guard is not None and ratio_5h is not None and ratio_5h >= guard:
        reasons.append(f"5h spend at {ratio_5h * 100:.1f}% (>= 80% threshold)")
    if guard is not None and ratio_30d is not None and ratio_30d >= guard:
        reasons.append(f"30d spend at {ratio_30d * 100:.1f}% (>= 80% threshold)")

    tight_quota = len(reasons) > 0
    return {
        "threshold": QUOTA_THRESHOLD_80_PCT,
        "ratio_5h": round(ratio_5h, 4) if ratio_5h is not None else None,
        "ratio_30d": round(ratio_30d, 4) if ratio_30d is not None else None,
        "cap_5h_usd": cap_5h,
        "cap_30d_usd": cap_30d,
        "tight_quota": tight_quota,
        "prioritize_tier": "free_or_cheap_first" if tight_quota else "tier_matched_to_difficulty",
        "reasons": reasons,
    }


def get_opencode_quota_report() -> dict:
    auth_path = Path.home() / ".local/share/opencode/auth.json"
    db_path = Path.home() / ".local/share/opencode/opencode.db"
    report: dict = {"source": "unavailable"}

    if auth_path.exists():
        try:
            auth_data = json.loads(auth_path.read_text(encoding="utf-8"))
            go_key = auth_data.get("opencode-go", {}).get("key")
            if go_key:
                resp = requests.get(
                    "https://opencode.ai/zen/go/v1/usage",
                    headers={"Authorization": f"Bearer {go_key}"},
                    timeout=5,
                )
                if resp.ok:
                    report["source"] = "live_opencode_go_api"
                    report["usage"] = resp.json()
                    report["pressure"] = evaluate_quota_pressure(report)
                    return report
        except Exception:
            pass

    if db_path.exists():
        try:
            now_ms = int(time.time() * 1000)
            windows = {
                "5h_window": 5 * 3600 * 1000,
                "7d_window": 7 * 86400 * 1000,
                "30d_window": 30 * 86400 * 1000,
            }
            spend = {}
            with sqlite3.connect(db_path) as conn:
                for label, delta in windows.items():
                    cur = conn.execute(
                        "SELECT COALESCE(SUM(cost), 0) FROM session WHERE time_created >= ?",
                        (now_ms - delta,),
                    )
                    spend[label] = round(float(cur.fetchone()[0]), 4)
            report["source"] = "local_sqlite_spend"
            report["estimated_spend_usd"] = spend
        except Exception:
            pass

    report["pressure"] = evaluate_quota_pressure(report)
    return report


_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")


def _balanced_object_end(text: str, start: int) -> int:
    """Index just past the `}` closing the object opened at `text[start]`, or -1. String-aware."""
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    return -1


def _json_candidates(text: str) -> list[dict]:
    """
    Every top-level JSON object in `text`, in order. Each candidate is cut at its own
    balanced closing brace, so prose, a second object or stray braces after the JSON
    ("Extra data") can't break parsing. Trailing commas are repaired as a fallback.
    """
    found: list[dict] = []
    idx = 0
    while True:
        start = text.find("{", idx)
        if start == -1:
            return found
        end = _balanced_object_end(text, start)
        if end == -1:
            return found
        chunk = text[start:end]
        obj = None
        for candidate in (chunk, _TRAILING_COMMA_RE.sub(r"\1", chunk)):
            try:
                obj = json.loads(candidate)
                break
            except json.JSONDecodeError:
                continue
        if isinstance(obj, dict):
            found.append(obj)
            idx = end          # skip nested objects of a parsed one
        else:
            idx = start + 1    # not JSON (e.g. "{issue}" in prose): try the next brace


def extract_json_block(raw_text: str, required_keys: tuple[str, ...] = ()) -> dict:
    """
    Pulls a JSON object out of LLM output. Looks inside ``` fences first, then anywhere
    in the text; returns the first object containing all `required_keys` (or, with none
    required, the largest object). Raises ValueError if nothing fits.
    """
    text = raw_text.strip()
    fenced = re.findall(r"```(?:json|JSON)?[ \t]*\n?(.*?)```", text, re.DOTALL)
    candidates = [c for block in fenced for c in _json_candidates(block)] + _json_candidates(text)
    if required_keys:
        for obj in candidates:
            if all(k in obj for k in required_keys):
                return obj
    elif candidates:
        return max(candidates, key=lambda o: len(json.dumps(o)))
    keys_hint = f" with keys {list(required_keys)}" if required_keys else ""
    raise ValueError(f"No valid JSON object{keys_hint} found in model output ({len(text)} chars).")


def is_consensus_approved(consensus_md: str) -> bool:
    verdict_match = re.search(
        r"##\s*Verdict\s*\n+([^\n#]+)", consensus_md, re.IGNORECASE
    )
    if verdict_match:
        line = verdict_match.group(1).upper()
        return "APPROVED" in line and "NEEDS_REVISION" not in line
    upper = consensus_md.upper()
    return "APPROVED" in upper and "NEEDS_REVISION" not in upper


# ==============================================================================
# 10. Starter & Slash Command Parser
# ==============================================================================

def parse_command_and_thinking(
    user_prompt: str,
    current_thinking: str,
) -> tuple[str | None, str, str, str | None]:
    thinking = current_thinking if current_thinking in VALID_THINKING_LEVELS else "medium"
    text = user_prompt.strip()
    low = text.lower()

    if "/thinking-low" in low or "thinking level to low" in low or "set thinking low" in low:
        thinking = "low"
        text = re.sub(r"(?i)/thinking-low|set thinking level to low|set thinking low", "", text).strip()
        if not text:
            return "set-thinking", thinking, "", None
    elif "/thinking-medium" in low or "thinking level to medium" in low or "set thinking medium" in low:
        thinking = "medium"
        text = re.sub(r"(?i)/thinking-medium|set thinking level to medium|set thinking medium", "", text).strip()
        if not text:
            return "set-thinking", thinking, "", None
    elif "/thinking-high" in low or "thinking level to high" in low or "set thinking high" in low:
        thinking = "high"
        text = re.sub(r"(?i)/thinking-high|set thinking level to high|set thinking high", "", text).strip()
        if not text:
            return "set-thinking", thinking, "", None

    m = re.match(r"^/([a-zA-Z0-9_-]+)\s*(.*)$", text, re.DOTALL)
    if m:
        cmd_name = m.group(1).lower()
        rest = m.group(2).strip()
        if cmd_name == "thinking-low":
            return "set-thinking", "low", rest, None
        if cmd_name == "thinking-medium":
            return "set-thinking", "medium", rest, None
        if cmd_name == "thinking-high":
            return "set-thinking", "high", rest, None
        if cmd_name in ("recruit", "dismiss"):
            target = rest.split()[0].lower() if rest else None
            return cmd_name, thinking, "", target
        if cmd_name == "doctor":
            return "doctor", thinking, "", None
        return cmd_name, thinking, rest, None

    if "work on all open issues" in low or "all open issues" in low:
        return "all-issues", thinking, text, None

    return None, thinking, text, None


def detect_explicit_strategy(user_prompt: str) -> str | None:
    low = user_prompt.lower()
    if "quick win" in low or "quick wins" in low or "top 3" in low or "top 5" in low:
        return STRATEGY_QUICK_WINS
    if "cluster" in low or "related" in low or "shared module" in low:
        return STRATEGY_RELATED_CLUSTER
    if "deep dive" in low or "deep-dive" in low or "single issue" in low:
        return STRATEGY_SINGLE_DEEP_DIVE
    if "sweep" in low or "sequential" in low or "all issues" in low or "all open issues" in low:
        return STRATEGY_SEQUENTIAL_SWEEP
    return None


def rank_and_plan_backlog(
    pool: EndpointPool,
    agents_filename: str,
    agents_rules: str,
    issues: list[dict],
    catalog: dict,
    quota: dict,
    thinking_level: str,
    user_prompt: str,
    zed_context: str,
    live_log_path: Path | None = None,
) -> tuple[dict, str]:
    prompt = f"""You are triaging a GitHub issue backlog for a multi-agent engineering team.
Obey {agents_filename}:
<AGENTS_MD>
{agents_rules}
</AGENTS_MD>

{thinking_guidance(thinking_level)}

USER REQUEST & ZED CONTEXT:
{user_prompt}
{zed_context}

ALL OPEN TODO ISSUES ({len(issues)} total):
{json.dumps(issues, indent=2)}

LIVE OPENCODE CATALOG SUMMARY:
{json.dumps({"total_models": catalog.get("total_models", 0), "models": catalog.get("models", [])[:40]}, indent=2)}

QUOTA & 80% THRESHOLD STATUS:
{json.dumps(quota, indent=2)}

Rank all issues and construct issue number lists (using real issue numbers from the list above) for 4 strategies:
1. `{STRATEGY_QUICK_WINS}`: Top 3-5 smallest, clearest, high-ROI quick wins with low quota burn.
2. `{STRATEGY_RELATED_CLUSTER}`: A cohesive cluster of 2-4 issues touching the same module/files to reduce PR conflicts.
3. `{STRATEGY_SINGLE_DEEP_DIVE}`: The single highest-impact or most complex issue for focused execution.
4. `{STRATEGY_SEQUENTIAL_SWEEP}`: Full ranked order of all open todo issues for sequential sweep (stops automatically when 5h or 30d spend >= 80%).

Return TWO sections separated by `---BACKLOG_JSON---`:
- Section 1 (Markdown): Ranked table/list of the issues and why each strategy groups them that way.
- Section 2 (Valid JSON only):
{{
  "ranked_issues": [
    {{"number": 1, "title": "...", "roi_score": 9, "effort": "low|medium|high", "cluster": "area", "reason": "..."}}
  ],
  "strategies": {{
    "{STRATEGY_QUICK_WINS}": [1, 2, 3],
    "{STRATEGY_RELATED_CLUSTER}": [1, 4],
    "{STRATEGY_SINGLE_DEEP_DIVE}": [5],
    "{STRATEGY_SEQUENTIAL_SWEEP}": [1, 2, 3, 4, 5]
  }}
}}"""

    _, raw_out, _ = pool.call_llm(
        preferred_order=["gemini", "claude", "opencode", "open_ai"],
        prompt=prompt,
        thinking_level=thinking_level,
        live_log_path=live_log_path,
    )
    md_part, delim, json_part = raw_out.partition("---BACKLOG_JSON---")
    try:
        plan = extract_json_block(json_part if delim else raw_out, ("strategies",))
        if isinstance(plan.get("strategies"), dict):
            return plan, md_part.strip()
    except ValueError as exc:
        log(f"triage JSON unusable ({exc}); falling back to default issue order")

    numbers = [int(i["number"]) for i in issues]
    fallback_plan = {
        "ranked_issues": [{"number": n, "title": "", "roi_score": 5, "effort": "medium", "cluster": "general", "reason": "Default order"} for n in numbers],
        "strategies": {
            STRATEGY_QUICK_WINS: numbers[:5],
            STRATEGY_RELATED_CLUSTER: numbers[:3],
            STRATEGY_SINGLE_DEEP_DIVE: numbers[:1],
            STRATEGY_SEQUENTIAL_SWEEP: numbers,
        },
    }
    return fallback_plan, (md_part if delim else raw_out).strip()


# ==============================================================================
# 11. GitHub Publication (Issue Comment + Integrated Draft PR + Label Swap)
# ==============================================================================

_UNION_FILE_RE = re.compile(r"(^|/)(CHANGELOG|CHANGES|HISTORY|RELEASE[_-]?NOTES)[^/]*$", re.I)
_CONFLICT_RE = re.compile(r"^<<<<<<< [^\n]*\n(.*?)^=======[ \t]*\n(.*?)^>>>>>>> [^\n]*\n?", re.S | re.M)


def _union_resolve(text: str) -> str:
    """Both sides of every conflict: ours, then the lines of theirs that ours does not have (changelog entries)."""
    def merge(m: re.Match) -> str:
        ours, theirs = m.group(1), m.group(2)
        have = set(ours.splitlines())
        extra = "".join(l for l in theirs.splitlines(keepends=True) if l.rstrip("\n") not in have)
        return theirs if not ours.strip() else ours + extra
    return _CONFLICT_RE.sub(merge, text)


def resolve_cherry_pick_conflict(cwd: str, wt: str, paths: list[str], pool: "EndpointPool | None",
                                 issue_num: int, live_dir: Path | None, lp: str) -> bool:
    """Finishes a conflicted cherry-pick: changelog-like files by union, everything else by a model (markers must be
    gone and the file must still parse). True when the cherry-pick could be continued."""
    root = Path(wt)
    hard = []
    for rel in paths:
        f = root / rel
        if not f.is_file():
            hard.append(rel)
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if _UNION_FILE_RE.search(rel) and "<<<<<<< " in text:
            f.write_text(_union_resolve(text), encoding="utf-8")
        else:
            hard.append(rel)
    if hard:
        if pool is None or load_team_config(cwd).get("auto_resolve_conflicts", True) is False:
            return False
        prompt = (f"A cherry-pick for issue #{issue_num} stopped with git conflict markers in: {', '.join(hard)}.\n"
                  "The part between <<<<<<< and ======= is the NEWER code already on the default branch; the part between "
                  "======= and >>>>>>> is the approved change for this issue. Edit ONLY these files so that both intents "
                  "are kept (apply the change on top of the newer code) and every conflict marker is gone. "
                  "Do not run git commands, do not touch other files. Reply with one line saying what you merged.")
        order = [p for p in pool.order_for(["claude", "open_ai", "gemini", "opencode"]) if p != "local"]
        try:
            pool.call_llm(order, prompt, workdir=wt, thinking_level="medium",
                          live_log_path=(live_dir / f"{lp}github.log") if live_dir else None, fresh_log=False)
        except Exception as exc:  # noqa: BLE001
            log(f"conflict resolver failed: {exc}")
            return False
        for rel in hard:
            f = root / rel
            if f.is_file():
                txt = f.read_text(encoding="utf-8", errors="replace")
                if re.search(r"^(<<<<<<< |>>>>>>> )", txt, re.M) or quick_syntax_check(f):
                    return False
    run_raw(["git", "add", "--", *paths], cwd=wt, timeout=60)
    code, out, err = run_raw(["git", "-c", "core.editor=true", "cherry-pick", "--continue"], cwd=wt, timeout=120)
    if code != 0 and "nothing to commit" in (out + err):
        code = run_raw(["git", "cherry-pick", "--skip"], cwd=wt, timeout=60)[0]
    if code == 0:
        log(f"#{issue_num}: resolved a cherry-pick conflict in {', '.join(paths)}")
    return code == 0


def note_doc_author(cwd: str, name: str, authors: list[dict], issue=None) -> None:
    """Who wrote a team document (`.agent-team/doc_meta.json`, shown with face + name in Orcha - UI)."""
    path = Path(cwd).resolve() / ".agent-team" / "doc_meta.json"
    try:
        meta = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        meta = {}
    meta[name] = {"authors": [a for a in authors if a.get("name")], "issue": issue, "ts": time.time()}
    try:
        _atomic_write_json(path, meta)
    except OSError:
        pass


def _slot_author(tracker: "TeamTracker | None", key: str, persona: str | None = None) -> dict:
    sl = tracker.slots.get(key) if tracker else None
    return {"name": sl.role if sl else "", "provider": sl.agent if sl else "", "key": key, "persona": persona or key}


def publish_approved_work(
    cwd: str,
    issue_num: int,
    issue_title: str,
    consensus_path: Path,
    worker_reports: list[dict],
    tracker: TeamTracker,
    publisher_label: str,
    pub_ctx_used: int = 0,
    restore_branch: str | None = None,
    label_swap: bool = True,
    pool: "EndpointPool | None" = None,
    writer_label: str = "Writer",
    agents_rules: str = "",
    live_dir: Path | None = None,
    lp: str = "",
) -> tuple[str, str]:
    tracker.set_slot("github", publisher_label, "gh CLI", f"Commenting on issue #{issue_num}", "running", ctx_used=pub_ctx_used)
    comment_url = run_cmd(
        ["gh", "issue", "comment", str(issue_num), "--body-file", str(consensus_path)],
        cwd=cwd,
    )

    repo_info = json.loads(
        run_cmd(["gh", "repo", "view", "--json", "defaultBranchRef"], cwd=cwd)
    )
    base_branch = repo_info["defaultBranchRef"]["name"]
    direct_push = delivery_mode(cwd) == "push"

    if restore_branch and not _LIVE_MOUNT_LOCK.held_by_other():
        with _GIT_LOCK:
            subprocess.run(["git", "checkout", restore_branch], cwd=cwd, capture_output=True)

    pr_branch = (f"agent/issue-{issue_num}-push" if direct_push else
                 pr_branch_name(cwd, issue_num, issue_title, next((str(r.get("executor") or "") for r in worker_reports if r.get("commit")), "agent")))
    integration_wt = f"/tmp/{Path(cwd).name}-pr-issue-{issue_num}"
    tracker.set_slot(
        "github",
        publisher_label,
        "git + gh CLI",
        f"Cherry-picking worktrees onto `{pr_branch}`",
        "running",
        ctx_used=pub_ctx_used + 400,
    )
    start_ref = base_branch
    if direct_push:  # build on the newest remote state: the result goes straight onto it
        run_raw(["git", "fetch", "origin", base_branch], cwd=cwd, timeout=120)
        if run_raw(["git", "rev-parse", "--verify", f"origin/{base_branch}^{{commit}}"], cwd=cwd, timeout=15)[0] == 0:
            start_ref = f"origin/{base_branch}"
    elif run_raw(["git", "rev-parse", "--verify", f"{base_branch}^{{commit}}"], cwd=cwd, timeout=15)[0] != 0:
        if run_raw(["git", "rev-parse", "--verify", f"origin/{base_branch}^{{commit}}"], cwd=cwd, timeout=15)[0] == 0:
            start_ref = f"origin/{base_branch}"

    with _GIT_LOCK:
        _add_worktree_safely(cwd, pr_branch, integration_wt, start_ref)

    try:
        # Subtasks are stacked, so pick each subtask's own commit (not the branch tip,
        # which also contains the earlier subtasks). No-change subtasks have no commit.
        for report in worker_reports:
            sha = report.get("commit")
            if sha:
                cp_code, cp_out, cp_err = run_raw(
                    ["git", "cherry-pick", "--allow-empty", sha],
                    cwd=integration_wt,
                    timeout=120,
                )
                if cp_code != 0:
                    _, conflict_paths, _ = run_raw(
                        ["git", "diff", "--name-only", "--diff-filter=U"],
                        cwd=integration_wt,
                        timeout=30,
                    )
                    tracker.set_slot("github", publisher_label, "git", f"Resolving a conflict in {conflict_paths.strip()[:60]}",
                                     "running", ctx_used=pub_ctx_used)
                    if resolve_cherry_pick_conflict(cwd, integration_wt, conflict_paths.split(), pool, issue_num, live_dir, lp):
                        continue
                    run_raw(["git", "cherry-pick", "--abort"], cwd=integration_wt, timeout=30)
                    detail = "\n".join(filter(None, [cp_err, cp_out]))
                    raise RuntimeError(
                        f"Cherry-pick conflict on commit `{sha}` ({report.get('task_id')}) onto `{pr_branch}`.\n"
                        f"Conflicted files: {conflict_paths or '(none reported)'}\n"
                        f"{detail}"
                    )

        # The Writer decides the category from the final diff ([BUGFIX], [FEATURE], …) and documents the work.
        resolution = None
        if pool is not None and github_feature(cwd, "github_resolution", "ACP_GITHUB_RESOLUTION"):
            resolution = write_resolution(
                cwd=cwd, workdir=integration_wt, issue_num=issue_num, issue_title=issue_title, base_ref=start_ref,
                consensus_md=consensus_path.read_text(encoding="utf-8"), worker_reports=worker_reports, pool=pool,
                tracker=tracker, writer_label=writer_label, agents_rules=agents_rules, live_dir=live_dir, lp=lp,
            )
        models = implemented_by(worker_reports)

        tracker.set_slot(
            "github",
            publisher_label,
            "gh pr create",
            f"Pushing `{pr_branch}` & opening Draft PR",
            "running",
            ctx_used=pub_ctx_used + 800,
        )
        if direct_push:
            tracker.set_slot("github", publisher_label, "git push", f"Pushing #{issue_num} straight to `{base_branch}`", "running",
                             ctx_used=pub_ctx_used + 800)
            pr_url = push_to_base(cwd, integration_wt, base_branch)
        else:
            # The branch may exist on GitHub from an earlier attempt: fetch it so the lease is known, and as it is
            # the team's own ai/* branch (never the default branch) fall back to a plain force push.
            run_raw(["git", "fetch", "origin", f"+refs/heads/{pr_branch}:refs/remotes/origin/{pr_branch}"], cwd=integration_wt, timeout=120)
            code, out, err = run_raw(["git", "push", "-u", "origin", pr_branch, "--force-with-lease"], cwd=integration_wt, timeout=300)
            if code != 0:
                if pr_branch == base_branch:
                    raise RuntimeError(f"refusing to force-push the default branch: {_one_line(err or out, 200)}")
                run_cmd(["git", "push", "-u", "origin", pr_branch, "--force"], cwd=integration_wt)

            pr_body_file = consensus_path.parent / f"04-pr-body-issue-{issue_num}.md"
            resolution_md = ""
            if resolution:
                resolution_md = (resolution_markdown(resolution, issue_num, "", models)
                                 .replace(RESOLVED_MARK + "\n", "").replace(CURATED_MARK + "\n", ""))
            pr_body_file.write_text(
                f"Closes #{issue_num}\n\n"
                + (f"{resolution_md}\n---\n\n" if resolution_md else "")
                + f"{consensus_path.read_text(encoding='utf-8')}",
                encoding="utf-8",
            )
            note_doc_author(cwd, pr_body_file.name, [{"name": publisher_label, "provider": "gh CLI", "key": "github", "persona": "github"},
                                                     _slot_author(tracker, "writer", "writer")], issue_num)

            pr_title = resolution_title(resolution) if resolution else f"feat(#{issue_num}): {issue_title}"
            code, out, err = run_raw(
                ["gh", "pr", "create", "--draft", "--base", base_branch, "--head", pr_branch,
                 "--title", pr_title, "--body-file", str(pr_body_file)],
                cwd=integration_wt, timeout=120,
            )
            if code == 0:
                pr_url = out.strip().splitlines()[-1] if out.strip() else ""
            else:
                # An open PR for this branch already exists (earlier attempt): update it instead of failing.
                existing = []
                try:
                    existing = _gh_json(["pr", "list", "--head", pr_branch, "--state", "open", "--json", "url"], cwd) or []
                except Exception:  # noqa: BLE001
                    pass
                if not existing:
                    raise RuntimeError(f"gh pr create failed: {_one_line(err or out, 300)}")
                pr_url = str(existing[0].get("url") or "")
                run_raw(["gh", "pr", "edit", pr_url, "--title", pr_title, "--body-file", str(pr_body_file)], cwd=cwd, timeout=60)
                run_raw(["gh", "pr", "comment", pr_url, "--body",
                         f"🔁 Updated by a new attempt of the agent team (review approved again)."], cwd=cwd, timeout=60)

        if resolution:
            note = apply_resolution_to_issue(cwd, issue_num, resolution, pr_url.strip(), models)
            log(f"writer #{issue_num}: {note}")
            ai_labels = [f"ai/{_model_slug(m)}" for m in models] + ([resolution["type_label"]] if resolution.get("type_label") else [])
            if ai_labels and not direct_push:
                run_raw(["gh", "pr", "edit", pr_url.strip(), "--add-label", ",".join(ai_labels)], cwd=cwd, timeout=60)
        if direct_push:
            run_raw(["gh", "issue", "close", str(issue_num), "--comment",
                     f"✅ Approved by the review and **pushed straight to `{base_branch}`**: {pr_url}"], cwd=cwd, timeout=60)

        lbl_code, _, lbl_err = (0, "", "") if (not label_swap or direct_push) else run_raw(
            [
                "gh", "issue", "edit", str(issue_num),
                *(["--remove-label", backlog_label(cwd)] if backlog_label(cwd) not in ("*", "all") else []),
                "--add-label", "in-review",
            ],
            cwd=cwd,
            timeout=30,
        )
        if direct_push:
            label_summary = f"pushed to `{base_branch}`, issue closed"
        elif not label_swap:
            label_summary = "board status updated separately"
        elif lbl_code == 0:
            label_summary = f"swapped `{backlog_label(cwd)}` -> `in-review`"
        else:
            label_summary = f"label swap skipped ({lbl_err or 'missing in-review label'})"

        tracker.set_slot(
            "github",
            publisher_label,
            "gh CLI",
            f"Commented #{issue_num} + {'pushed' if direct_push else 'Draft PR'} ({label_summary})",
            "done",
            ctx_used=pub_ctx_used + 1200,
        )
    except Exception as exc:
        tracker.set_slot(
            "github",
            publisher_label,
            "gh CLI",
            f"Publishing #{issue_num} failed: {_one_line(exc, 160)}",
            "error",
            ctx_used=pub_ctx_used + 400,
        )
        raise
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", integration_wt], cwd=cwd, capture_output=True)
        for report in worker_reports:
            if not report.get("live_mount") and report.get("worktree_path"):
                subprocess.run(
                    ["git", "worktree", "remove", "--force", report["worktree_path"]],
                    cwd=cwd,
                    capture_output=True,
                )

    return comment_url, pr_url


# ==============================================================================
# 12. Single-Issue Execution & Multi-Issue Backlog Orchestration
# ==============================================================================

def backlog_label(cwd: str | None = None, cfg: dict | None = None) -> str:
    """Label that marks issues for the team: ACP_ISSUE_LABEL env > config.json `issue_label` > "todo".
    "*" means every open issue."""
    env = os.environ.get("ACP_ISSUE_LABEL", "").strip()
    if env:
        return env
    if cfg is None and cwd is not None:
        cfg = load_team_config(cwd)
    return str((cfg or {}).get("issue_label") or "todo").strip() or "todo"


def _label_desc(label: str) -> str:
    return "open issues" if label in ("*", "all") else f"open issues labelled `{label}`"


def fetch_backlog_issues(cwd: str, label: str) -> tuple[list[dict], str | None]:
    """Open issues for the team, or ([], error) when GitHub can't be read. Never fails silently."""
    cmd = ["gh", "issue", "list", "--state", "open", "--limit", "200", "--json", "number,title,body,labels"]
    if label not in ("*", "all"):
        cmd += ["--label", label]
    code, out, err = run_raw(cmd, cwd=cwd, timeout=45)
    if code == 127:
        return [], "the GitHub CLI `gh` is not on PATH"
    if code != 0:
        return [], f"`gh issue list` failed ({_one_line(err or out or f'exit {code}', 240)}); check `gh auth status` and the `origin` remote"
    try:
        data = json.loads(out or "[]")
    except ValueError:
        return [], "`gh issue list` returned invalid JSON"
    return (data if isinstance(data, list) else []), None


def count_open_issues(cwd: str) -> int | None:
    code, out, _ = run_raw(["gh", "issue", "list", "--state", "open", "--limit", "500", "--json", "number"], cwd=cwd, timeout=45)
    if code != 0:
        return None
    try:
        return len(json.loads(out or "[]"))
    except ValueError:
        return None


# ==============================================================================
# 12a. Goals: GitHub Project board (Status + heartbeat) with label fallback
# ==============================================================================
# Board mode (default when the repo is linked to a GitHub Project with a Status field):
#   goals = items in "Todo"  +  items "In Progress" whose agent heartbeat went stale.
# While an issue is worked on, the team sets it to "In Progress" and refreshes an
# "Agent Heartbeat" text field (created on first use) every few minutes. A finished
# issue moves to "In Review" (if that status exists); a failed/cancelled one returns
# to "Todo". "In Progress" items without an agent heartbeat are assumed to be owned by
# a person and are only reclaimed after ACP_UNCLAIMED_STALE_HOURS (default 24).
#
# Config (.agent-team/config.json → "project": {...}) or env:
#   number / ACP_PROJECT_NUMBER, status_field / ACP_PROJECT_STATUS_FIELD ("Status"),
#   stale_minutes / ACP_STALE_MINUTES (20), unclaimed_stale_hours / ACP_UNCLAIMED_STALE_HOURS (24),
#   heartbeat_minutes / ACP_HEARTBEAT_MINUTES (5), "issue_source": auto | project | label

HEARTBEAT_PREFIX = "acp-heartbeat"
PR_MARKER = "acp-pr"
_HEARTBEAT_RE = re.compile(
    r"acp-heartbeat\s+(?P<ts>\S+)\s+host=(?P<host>\S+)\s+pid=(?P<pid>\d+)(?:\s+run=(?P<run>\S+))?"
)

_Q_PROJECTS = """
query($owner: String!, $name: String!, $status: String!, $hb: String!) {
  repository(owner: $owner, name: $name) {
    projectsV2(first: 20) {
      nodes {
        id number title url closed
        status: field(name: $status) { ... on ProjectV2SingleSelectField { id name options { id name } } }
        heartbeat: field(name: $hb) { ... on ProjectV2Field { id name } }
      }
    }
  }
}"""

_Q_ITEMS = """
query($id: ID!, $status: String!, $hb: String!, $cursor: String) {
  node(id: $id) {
    ... on ProjectV2 {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id updatedAt
          status: fieldValueByName(name: $status) { ... on ProjectV2ItemFieldSingleSelectValue { name optionId } }
          heartbeat: fieldValueByName(name: $hb) { ... on ProjectV2ItemFieldTextValue { text } }
          content {
            ... on Issue { number title body state url repository { nameWithOwner } labels(first: 20) { nodes { name } } }
          }
        }
      }
    }
  }
}"""

_M_SET_OPTION = """mutation($p: ID!, $i: ID!, $f: ID!, $o: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i, fieldId: $f, value: {singleSelectOptionId: $o}}) { projectV2Item { id } } }"""
_M_SET_TEXT = """mutation($p: ID!, $i: ID!, $f: ID!, $t: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i, fieldId: $f, value: {text: $t}}) { projectV2Item { id } } }"""
_M_CLEAR = """mutation($p: ID!, $i: ID!, $f: ID!) {
  clearProjectV2ItemFieldValue(input: {projectId: $p, itemId: $i, fieldId: $f}) { projectV2Item { id } } }"""
_M_CREATE_FIELD = """mutation($p: ID!, $n: String!) {
  createProjectV2Field(input: {projectId: $p, dataType: TEXT, name: $n}) { projectV2Field { ... on ProjectV2Field { id name } } } }"""


def _setting(cfg_section: dict, key: str, env: str, default: object) -> object:
    raw = os.environ.get(env, "").strip()
    if raw:
        return raw
    val = cfg_section.get(key)
    return default if val in (None, "") else val


def _fmt_age(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


class ProjectBoard:
    TODO_NAMES = ("todo", "to do", "to-do")
    IN_PROGRESS_NAMES = ("in progress", "in-progress", "doing", "wip")
    REVIEW_NAMES = ("in review", "review", "in-review", "ready for review")

    def __init__(self, cwd: str, cfg: dict) -> None:
        section = cfg.get("project") if isinstance(cfg.get("project"), dict) else {}
        self.cwd = cwd
        self.status_field = str(_setting(section, "status_field", "ACP_PROJECT_STATUS_FIELD", "Status"))
        self.heartbeat_field_name = str(_setting(section, "heartbeat_field", "ACP_HEARTBEAT_FIELD", "Agent Heartbeat"))
        number = _setting(section, "number", "ACP_PROJECT_NUMBER", None)
        self.project_number = int(number) if str(number or "").isdigit() else None
        self.stale_seconds = float(_setting(section, "stale_minutes", "ACP_STALE_MINUTES", 20)) * 60
        self.unclaimed_seconds = float(_setting(section, "unclaimed_stale_hours", "ACP_UNCLAIMED_STALE_HOURS", 24)) * 3600
        self.heartbeat_seconds = max(30.0, float(_setting(section, "heartbeat_minutes", "ACP_HEARTBEAT_MINUTES", 5)) * 60)
        self.host = socket.gethostname()
        self.repo = ""
        self.project: dict | None = None
        self.items: dict[int, dict] = {}
        self.can_write = True
        self.write_warning = ""
        self._lock = threading.Lock()

    # -- GraphQL via gh ---------------------------------------------------------

    def _gql(self, query: str, **variables: object) -> tuple[dict | None, str | None]:
        cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
        for key, val in variables.items():
            if val is not None:
                cmd += ["-f", f"{key}={val}"]
        code, out, err = run_raw(cmd, cwd=self.cwd, timeout=60)
        try:
            data = json.loads(out) if out else {}
        except ValueError:
            data = {}
        errors = data.get("errors") if isinstance(data, dict) else None
        if code != 0 or errors:
            msg = "; ".join(str(e.get("message", e)) for e in errors) if errors else (err or out or f"exit {code}")
            return (data.get("data") if isinstance(data, dict) else None), _one_line(msg, 300)
        return data.get("data"), None

    @staticmethod
    def _scope_hint(err: str) -> str:
        if "scope" in err.lower() or "INSUFFICIENT_SCOPES" in err:
            return " (the gh token lacks project access: run `gh auth refresh -s project`)"
        return ""

    # -- discovery & reading ----------------------------------------------------

    def discover(self) -> str | None:
        """Finds the linked project with a Status field. Returns an error, or None when found
        (self.project stays None when the repo simply has no suitable project)."""
        code, out, err = run_raw(["gh", "repo", "view", "--json", "nameWithOwner"], cwd=self.cwd, timeout=30)
        if code != 0:
            return f"`gh repo view` failed ({_one_line(err or out, 200)})"
        self.repo = json.loads(out or "{}").get("nameWithOwner", "")
        owner, _, name = self.repo.partition("/")
        data, err = self._gql(_Q_PROJECTS, owner=owner, name=name, status=self.status_field, hb=self.heartbeat_field_name)
        if err and not data:
            return f"could not read the project board: {err}{self._scope_hint(err)}"
        nodes = (((data or {}).get("repository") or {}).get("projectsV2") or {}).get("nodes") or []
        candidates = []
        for node in nodes:
            status = node.get("status") or {}
            if node.get("closed") or not status.get("options"):
                continue
            if self.project_number is not None and node.get("number") != self.project_number:
                continue
            options = {str(o["name"]).strip().lower(): o["id"] for o in status["options"]}
            if self.project_number is None and not any(n in options for n in self.TODO_NAMES):
                continue
            candidates.append({
                "id": node["id"], "number": node.get("number"), "title": node.get("title"), "url": node.get("url"),
                "status_field_id": status.get("id"), "options": options,
                "option_names": {str(o["name"]).strip().lower(): o["name"] for o in status["options"]},
                "heartbeat_field_id": (node.get("heartbeat") or {}).get("id"),
            })
        self.project = candidates[0] if candidates else None
        return None

    def load_items(self, include_closed: bool = False) -> str | None:
        assert self.project is not None
        self.items = {}
        cursor = None
        for _ in range(30):
            data, err = self._gql(_Q_ITEMS, id=self.project["id"], status=self.status_field,
                                  hb=self.heartbeat_field_name, cursor=cursor)
            if err and not data:
                return f"could not read project items: {err}{self._scope_hint(err)}"
            items = (((data or {}).get("node") or {}).get("items") or {})
            for node in items.get("nodes") or []:
                content = node.get("content") or {}
                if not content.get("number") or (content.get("state") != "OPEN" and not include_closed):
                    continue
                if str((content.get("repository") or {}).get("nameWithOwner", "")).lower() != self.repo.lower():
                    continue
                self.items[int(content["number"])] = {
                    "number": int(content["number"]),
                    "title": content.get("title", ""),
                    "body": content.get("body", ""),
                    "url": content.get("url", ""),
                    "labels": [{"name": l.get("name")} for l in ((content.get("labels") or {}).get("nodes") or [])],
                    "item_id": node.get("id"),
                    "status": ((node.get("status") or {}).get("name") or ""),
                    "heartbeat": ((node.get("heartbeat") or {}).get("text") or ""),
                    "updated_at": node.get("updatedAt"),
                    "state": content.get("state"),
                }
            page = items.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        return None

    def classify(self, item: dict) -> tuple[str, str]:
        """("todo" | "stale" | "active" | "review" | "other", human-readable reason)."""
        status = item.get("status", "").strip().lower()
        if status in self.TODO_NAMES:
            return "todo", "Todo"
        if status in self.REVIEW_NAMES:
            return "review", item.get("status", "")
        if status not in self.IN_PROGRESS_NAMES:
            return "other", item.get("status") or "no status"
        hb_text = item.get("heartbeat", "")
        now = time.time()
        if hb_text.startswith(PR_MARKER):
            return "review", "In Progress with an open agent PR"
        match = _HEARTBEAT_RE.search(hb_text)
        if match:
            try:
                ts = datetime.fromisoformat(match.group("ts")).timestamp()
            except ValueError:
                ts = 0.0
            age = now - ts
            if match.group("host") == self.host and not _owner_alive(match.group("pid")):
                return "stale", f"claimed by an agent process on this machine that has exited ({_fmt_age(age)} ago)"
            if age > self.stale_seconds:
                return "stale", f"no agent heartbeat for {_fmt_age(age)}"
            return "active", f"agent heartbeat {_fmt_age(age)} ago ({match.group('host')})"
        try:
            updated = datetime.fromisoformat(str(item.get("updated_at", "")).replace("Z", "+00:00")).timestamp()
        except ValueError:
            updated = now
        age = now - updated
        if age > self.unclaimed_seconds:
            return "stale", f"In Progress without an agent heartbeat, untouched for {_fmt_age(age)}"
        return "active", f"In Progress without an agent heartbeat (assumed someone is on it; updated {_fmt_age(age)} ago)"

    def snapshot(self) -> list[dict]:
        rows = []
        for item in self.items.values():
            cls, reason = self.classify(item)
            rows.append({k: item[k] for k in ("number", "title", "url", "status")} | {"class": cls, "reason": reason})
        return sorted(rows, key=lambda r: r["number"])

    def goals(self) -> list[dict]:
        out = []
        for row in self.snapshot():
            if row["class"] in ("todo", "stale"):
                item = dict(self.items[row["number"]])
                item["goal_reason"] = row["reason"]
                out.append({k: item[k] for k in ("number", "title", "body", "labels", "url", "goal_reason")})
        return out

    # -- writing ------------------------------------------------------------------

    def _write(self, query: str, **variables: object) -> bool:
        if not self.can_write:
            return False
        _, err = self._gql(query, **variables)
        if err:
            self.can_write = False
            self.write_warning = f"Project board is read-only for the agent: {err}{self._scope_hint(err)}"
            log(self.write_warning)
            return False
        return True

    def _set_status(self, number: int, names: tuple[str, ...]) -> bool:
        item = self.items.get(number)
        if not item or not self.project:
            return False
        option = next((self.project["options"][n] for n in names if n in self.project["options"]), None)
        if not option:
            return False
        ok = self._write(_M_SET_OPTION, p=self.project["id"], i=item["item_id"], f=self.project["status_field_id"], o=option)
        if ok:
            item["status"] = self.project["option_names"].get(next(n for n in names if n in self.project["options"]), "")
        return ok

    def _ensure_heartbeat_field(self) -> str | None:
        if self.project and not self.project.get("heartbeat_field_id") and self.can_write:
            data, err = self._gql(_M_CREATE_FIELD, p=self.project["id"], n=self.heartbeat_field_name)
            fid = ((((data or {}).get("createProjectV2Field") or {}).get("projectV2Field")) or {}).get("id")
            if fid:
                self.project["heartbeat_field_id"] = fid
                log(f"created project field '{self.heartbeat_field_name}'")
            elif err:
                self.write_warning = f"Could not create the '{self.heartbeat_field_name}' field: {err}{self._scope_hint(err)}"
                log(self.write_warning)
        return (self.project or {}).get("heartbeat_field_id")

    def _set_heartbeat_text(self, number: int, text: str | None) -> bool:
        item = self.items.get(number)
        field_id = self._ensure_heartbeat_field()
        if not item or not field_id:
            return False
        if text is None:
            return self._write(_M_CLEAR, p=self.project["id"], i=item["item_id"], f=field_id)
        return self._write(_M_SET_TEXT, p=self.project["id"], i=item["item_id"], f=field_id, t=text)

    def heartbeat_text(self, run_id: str) -> str:
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return f"{HEARTBEAT_PREFIX} {ts} host={self.host} pid={os.getpid()} run={run_id}"

    def claim(self, number: int, run_id: str) -> bool:
        with self._lock:
            if number not in self.items:
                return False
            moved = self._set_status(number, self.IN_PROGRESS_NAMES)
            beat = self._set_heartbeat_text(number, self.heartbeat_text(run_id))
            return moved or beat

    def heartbeat(self, number: int, run_id: str) -> None:
        with self._lock:
            self._set_heartbeat_text(number, self.heartbeat_text(run_id))

    def release(self, number: int) -> None:
        """Back to Todo (failure, cancel, needs revision)."""
        with self._lock:
            self._set_status(number, self.TODO_NAMES)
            self._set_heartbeat_text(number, None)

    DONE_NAMES = ("done", "closed", "complete", "completed", "merged", "shipped")

    def finish(self, number: int) -> str:
        """Pushed directly: Done."""
        with self._lock:
            moved = self._set_status(number, self.DONE_NAMES)
            self._set_heartbeat_text(number, None)
            return "Done" if moved else "unchanged (no Done column)"

    def complete(self, number: int, pr_url: str) -> str:
        """PR opened: In Review when the board has it; otherwise stay In Progress, marked with the PR."""
        with self._lock:
            moved = self._set_status(number, self.REVIEW_NAMES)
            self._set_heartbeat_text(number, None if moved else f"{PR_MARKER} {pr_url}")
            return "In Review" if moved else "In Progress (PR linked)"


class HeartbeatThread(threading.Thread):
    def __init__(self, board: ProjectBoard, number: int, run_id: str) -> None:
        super().__init__(daemon=True)
        self.board, self.number, self.run_id = board, number, run_id
        self._stop_evt = threading.Event()

    def run(self) -> None:
        while not self._stop_evt.wait(self.board.heartbeat_seconds):
            try:
                self.board.heartbeat(self.number, self.run_id)
            except Exception as exc:
                log(f"heartbeat for #{self.number} failed: {exc}")

    def stop(self) -> None:
        self._stop_evt.set()


_M_ADD_ITEM = """mutation($p: ID!, $c: ID!) {
  addProjectV2ItemById(input: {projectId: $p, contentId: $c}) { item { id } }
}"""
_TODO_SYNC = {"at": 0.0, "busy": False}


def _todos_path(cwd: str) -> Path:
    return Path(cwd).resolve() / ".agent-team" / "ui" / "todos.json"


def sync_todos_to_issues(cwd: str, cfg: dict) -> list[str]:
    """Open todos from Orcha - UI become GitHub issues in the team's backlog (board column Todo, or the backlog
    label), so a run works on them. Todos whose issue got closed are ticked off. Returns notes for the run log."""
    if cfg.get("todos_to_issues", True) is False or _TODO_SYNC["busy"] or time.time() - _TODO_SYNC["at"] < 15:
        return []
    path = _todos_path(cwd)
    try:
        todos = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(todos, list):
        return []
    pending = [t for t in todos if isinstance(t, dict) and not t.get("done") and not t.get("issue") and not t.get("local")]
    linked = [t for t in todos if isinstance(t, dict) and not t.get("done") and t.get("issue")]
    if not pending and not linked:
        return []
    _TODO_SYNC.update(busy=True, at=time.time())
    notes: list[str] = []
    try:
        board = None
        if pending and str(cfg.get("issue_source") or "auto").lower() in ("auto", "project", "board"):
            board = ProjectBoard(cwd, cfg)
            if board.discover() is not None or board.project is None:
                board = None
        label = backlog_label(cfg=cfg)
        if pending and board is None and label not in ("*", "all"):
            run_raw(["gh", "label", "create", label, "--color", "0E8A16", "--description", "Work for the agent team"],
                    cwd=cwd, timeout=30)  # fails harmlessly when it exists
        created = []
        for t in pending:
            text = str(t.get("text") or "").strip()
            if not text:
                continue
            first = text.splitlines()[0]
            title = first if len(first) <= 110 else first[:107].rsplit(" ", 1)[0] + "…"
            body = (text + "\n\n" if text != title else "") + "_Created from an Orcha todo — the team picks it up in its next round._"
            args = ["gh", "issue", "create", "--title", title, "--body", body]
            if board is None and label not in ("*", "all"):
                args += ["--label", label]
            code, out, err = run_raw(args, cwd=cwd, timeout=60)
            url = out.strip().splitlines()[-1] if code == 0 and out.strip() else ""
            m = re.search(r"/issues/(\d+)", url)
            if not m:
                why = _one_line(err or out or "gh issue create failed", 160)
                t["error"] = why
                notes.append(f"⚠️ Todo “{_one_line(title, 50)}” could not become an issue: {why}")
                continue
            num = int(m.group(1))
            if board is not None:
                _, nid, _ = run_raw(["gh", "issue", "view", str(num), "--json", "id", "--jq", ".id"], cwd=cwd, timeout=30)
                ok = bool(nid.strip()) and board._write(_M_ADD_ITEM, p=board.project["id"], c=nid.strip())
                if ok and board.load_items() is None:
                    board._set_status(num, board.TODO_NAMES)
                if not ok:
                    notes.append(f"⚠️ #{num} could not be added to the board ({board.write_warning or 'no permission'}) — "
                                 "the team still works on it, because it came from a todo.")
            t.pop("error", None)
            t.update(issue=num, issue_url=url, synced_at=time.time())
            created.append(num)
        if created:
            notes.append(f"📝 {len(created)} todo(s) from Orcha - UI became issue(s) "
                         + ", ".join(f"#{n}" for n in created) + " and are in the backlog now.")
        # todos whose issue is closed → done
        for t in linked[:25]:
            code, out, _ = run_raw(["gh", "issue", "view", str(t["issue"]), "--json", "state", "--jq", ".state"], cwd=cwd, timeout=30)
            if code == 0 and out.strip().upper() == "CLOSED":
                t.update(done=True, done_at=time.time())
                notes.append(f"✅ Todo “{_one_line(t.get('text'), 50)}” is done (#{t['issue']} closed).")
        # write back, keeping anything the UI changed meanwhile
        try:
            latest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            latest = todos
        byid = {t.get("id"): t for t in todos if isinstance(t, dict)}
        for t in latest:
            src = byid.get(t.get("id"))
            if src:
                for k in ("issue", "issue_url", "synced_at", "done", "done_at", "error"):
                    if k in src:
                        t[k] = src[k]
                if "error" not in src:
                    t.pop("error", None)
        _atomic_write_json(path, latest)
    except Exception as exc:  # noqa: BLE001 - todos must never break a run
        log(f"todo sync: {exc}")
    finally:
        _TODO_SYNC["busy"] = False
    return notes


def todo_goal_issues(cwd: str, have: set[int], board: "ProjectBoard | None" = None) -> list[dict]:
    """Open issues that came from Orcha todos are always backlog — even when the board/label step failed.
    Skipped when the board already has them in another column (In Progress, In Review, Done)."""
    try:
        todos = json.loads(_todos_path(cwd).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for t in todos if isinstance(todos, list) else []:
        num = int(t.get("issue") or 0) if isinstance(t, dict) else 0
        if not num or num in have or t.get("done") or t.get("local"):
            continue
        if board is not None:
            item = board.items.get(num)
            status = str((item or {}).get("status") or "").strip().lower()
            if item is not None and status and status not in board.TODO_NAMES and status != "no status":
                continue
        code, js, _ = run_raw(["gh", "issue", "view", str(num), "--json", "number,title,body,labels,url,state"], cwd=cwd, timeout=30)
        try:
            it = json.loads(js) if code == 0 else {}
        except ValueError:
            it = {}
        if str(it.get("state") or "").upper() != "OPEN":
            continue
        out.append({"number": num, "title": it.get("title") or t.get("text"), "body": it.get("body") or t.get("text") or "",
                    "labels": it.get("labels") or [], "url": it.get("url") or t.get("issue_url", ""), "goal_reason": "from an Orcha todo"})
    return out


def fetch_goals(cwd: str, cfg: dict) -> tuple[list[dict], str | None, dict]:
    """
    Issues the team should work on. Returns (issues, error, info); info describes the
    source and carries the ProjectBoard (board mode) for claiming/heartbeats.
    """
    source = str(os.environ.get("ACP_ISSUE_SOURCE") or cfg.get("issue_source") or "auto").lower()
    notes: list[str] = sync_todos_to_issues(cwd, cfg)
    if source in ("auto", "project", "board"):
        board = ProjectBoard(cwd, cfg)
        err = board.discover()
        if err is None and board.project is not None:
            err = board.load_items()
        if err is None and board.project is not None:
            snapshot = board.snapshot()
            counts: dict[str, int] = {}
            for row in snapshot:
                counts[row["class"]] = counts.get(row["class"], 0) + 1
            info = {
                "source": "project", "board": board, "items": snapshot, "counts": counts,
                "project": {k: board.project[k] for k in ("number", "title", "url")},
                "desc": f"project board “{board.project['title']}” (#{board.project['number']})",
                "notes": notes,
            }
            goals = board.goals()
            extra = todo_goal_issues(cwd, {int(g["number"]) for g in goals}, board)
            if extra:
                notes.append(f"📝 Your todo(s) {', '.join('#' + str(e['number']) for e in extra)} are added to this run "
                             "(they were not in the board's Todo column yet).")
            return goals + extra, None, info
        if source in ("project", "board"):
            return [], err or "this repository is not linked to a GitHub Project with a Status field", {"source": "project"}
        if err:
            notes.append(f"Project board unavailable ({err}); using labels instead.")
    label = backlog_label(cfg=cfg)
    issues, err = fetch_backlog_issues(cwd, label)
    if not err:
        issues = issues + todo_goal_issues(cwd, {int(i.get("number") or 0) for i in issues})
    return issues, err, {"source": "label", "label": label, "desc": _label_desc(label), "notes": notes}


def write_goals_snapshot(cwd: str, info: dict, goals: list[dict]) -> None:
    """`.agent-team/goals.json` for /status and the dashboard."""
    payload = {
        "updated_at": _now_iso(),
        "source": info.get("source"),
        "desc": info.get("desc"),
        "project": info.get("project"),
        "label": info.get("label"),
        "counts": info.get("counts") or {"todo": len(goals)},
        "items": info.get("items") or [
            {"number": g.get("number"), "title": g.get("title"), "url": g.get("url", ""), "status": "label", "class": "todo", "reason": info.get("desc")}
            for g in goals
        ],
    }
    try:
        _atomic_write_json(Path(cwd).resolve() / ".agent-team" / "goals.json", payload)
    except OSError:
        pass


def describe_goals(info: dict, goals: list[dict]) -> str:
    lines = [f"- **Goal source:** {info.get('desc')}"]
    if info.get("project", {}) and info.get("project", {}).get("url"):
        lines[0] += f" ([open board]({info['project']['url']}))"
    for note in info.get("notes") or []:
        lines.append(f"- {note}")
    if info.get("source") == "project":
        c = info.get("counts", {})
        lines.append(
            f"- **Todo:** {c.get('todo', 0)} · **stale In Progress (reclaimed):** {c.get('stale', 0)} · "
            f"**active In Progress (skipped):** {c.get('active', 0)} · **In Review:** {c.get('review', 0)}"
        )
        for row in info.get("items", []):
            if row["class"] in ("stale", "active"):
                verb = "reclaiming" if row["class"] == "stale" else "skipping"
                lines.append(f"  - {verb} `#{row['number']}` {row['title'][:60]}: {row['reason']}")
        board = info.get("board")
        if board is not None and board.write_warning:
            lines.append(f"- ⚠️ {board.write_warning}")
    return "\n".join(lines) + "\n\n"


def build_routing_policy_text(pressure: dict) -> str:
    if pressure.get("tight_quota"):
        reasons_str = "; ".join(pressure.get("reasons", [])) or "5h or 30d usage >= 80%"
        return (
            "QUOTA PRESSURE MODE ACTIVE (>= 80% 5h or 30d spend):\n"
            f"- Triggered by: {reasons_str}\n"
            "- STRICT RULE: Prioritize models with `tier_hint` of `free` or `cheap` over `heavy` (and over `medium` when `free`/`cheap` can handle the subtask).\n"
            "- Do NOT assign `heavy` models unless no `free`, `cheap`, or `medium` model in the catalog is capable of the subtask."
        )
    return (
        "NORMAL QUOTA MODE (< 80% 5h and 30d spend):\n"
        "- Assign `free` or `cheap` models to `easy` subtasks.\n"
        "- Assign `heavy` (or capable `medium`) models to `heavy` subtasks."
    )


DEFAULT_COST_PER_MTOK = {  # rough API list prices (USD per 1M input/output tokens) for estimates only
    "open_ai": (1.25, 10.0), "gemini": (1.25, 10.0), "claude": (3.0, 15.0), "opencode": (1.0, 5.0),
    "openrouter": (0.0, 0.0),  # :free models
    "local": (0.0, 0.0),  # Ollama on this machine
}


def estimate_cost_usd(cwd: str, provider: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate for CLIs that report tokens but no cost; override via config `cost_per_mtok`."""
    table = dict(DEFAULT_COST_PER_MTOK)
    custom = load_team_config(cwd).get("cost_per_mtok")
    if isinstance(custom, dict):
        for k, v in custom.items():
            if isinstance(v, (list, tuple)) and len(v) == 2:
                table[k] = (float(v[0]), float(v[1]))
    pin, pout = table.get(provider, (1.0, 5.0))
    return (input_tokens * pin + output_tokens * pout) / 1_000_000


def _make_live_callback(
    tracker: TeamTracker,
    slot_key: str,
    role_label: str,
    agent_label: str,  # noqa: shadows the module helper on purpose (initial label text)
    base_task: str,
    ctx_in: int,
    ctx_max: int,
) -> Callable[[dict], None]:
    """Turns CLI events into live slot updates (activity line + context usage)."""
    streamed_chars = [0]
    reported_ctx = [0]
    model = [None]
    call_id = uuid.uuid4().hex[:10]
    real_cost: dict[str, float] = {}
    est_cost: dict[str, float] = {}
    usage_seen: set[str] = set()
    cur_prov = ["?"]
    last_est = [0]

    def on_event(event: dict) -> None:
        kind = event.get("kind")
        if event.get("model"):
            model[0] = str(event["model"])
        if event.get("provider"):
            cur_prov[0] = str(event["provider"])
        prov = str(event.get("provider") or cur_prov[0])
        if kind == "usage":
            usage_seen.add(prov)
        elif prov not in usage_seen and prov not in real_cost and prov not in ("local", "openrouter", "?") \
                and (streamed_chars[0] - last_est[0] > 1500 or not last_est[0]):
            # CLIs without token/cost reports (e.g. Antigravity): estimate from prompt size + streamed answer.
            last_est[0] = streamed_chars[0]
            est_cost[prov] = estimate_cost_usd(tracker.cwd, prov, ctx_in, streamed_chars[0] // 4)
            tracker.set_cost(slot_key, call_id, sum(real_cost.values()) + sum(v for p, v in est_cost.items() if p not in real_cost), True)
        if kind == "cost" and isinstance(event.get("usd"), (int, float)):
            real_cost[prov] = float(event["usd"]) if event.get("final") else real_cost.get(prov, 0.0) + float(event["usd"])
        elif kind == "usage" and (event.get("context") or event.get("output")):
            est_cost[prov] = estimate_cost_usd(tracker.cwd, prov, int(event.get("context") or 0), int(event.get("output") or 0))
        if kind in ("cost", "usage"):
            total = sum(real_cost.values()) + sum(v for p, v in est_cost.items() if p not in real_cost)
            tracker.set_cost(slot_key, call_id, total, any(p not in real_cost for p in est_cost))
        if kind == "usage" and event.get("context"):
            reported_ctx[0] = int(event["context"]) + int(event.get("output") or 0)
        text = str(event.get("text", ""))
        streamed_chars[0] += len(text) + 1
        if kind in ("usage", "log", "tool_result"):
            snippet = ""
        elif kind == "tool":
            snippet = f"🔧 {event.get('tool', 'tool')}: {text}"
        else:
            snippet = text
        snippet = _one_line(snippet, 72)
        provider = event.get("provider")
        base = agent_label if not provider or agent_label.startswith(str(provider)) else str(provider)
        agent = f"{base.split(' · ')[0].split(' (')[0]} · {model[0]}" if model[0] else base
        est_used = reported_ctx[0] or (ctx_in + max(1, streamed_chars[0] // 4))
        prev = tracker.slots.get(slot_key)
        activity = f"{base_task} — {snippet}" if snippet else (prev.task if prev else base_task)
        tracker.set_slot(
            slot_key,
            role_label,
            agent,
            activity,
            "running",
            ctx_used=est_used,
            ctx_max=ctx_max,
            render=False,
            sync_file=True,
            min_sync_interval=1.2,
        )

    return on_event


CONTRACT_DELIM = "---CONTRACT_JSON---"


def _relativize_path(path: str, repo_root: str | None) -> str:
    """Planner paths like /Users/me/repo/src/a.py would send workers into the main checkout."""
    p = str(path).strip()
    if repo_root and p.startswith("/"):
        try:
            return str(Path(p).resolve().relative_to(Path(repo_root).resolve())) or "."
        except ValueError:
            return p
    return p.removeprefix("./")


def normalize_contract(contract: dict, issue_num: int, repo_root: str | None = None) -> dict:
    """Validates a planner contract and fills safe defaults so workers never hit a KeyError."""
    subtasks = contract.get("subtasks")
    if not isinstance(subtasks, list) or not subtasks:
        raise ValueError("Contract has no `subtasks` list.")
    clean: list[dict] = []
    seen: set[str] = set()
    for i, task in enumerate(subtasks, 1):
        if not isinstance(task, dict):
            continue
        task_id = re.sub(r"[^A-Za-z0-9._-]", "-", str(task.get("id") or f"task-{i}"))[:40].strip("-.") or f"task-{i}"
        while task_id in seen:
            task_id = f"{task_id}-{i}"
        seen.add(task_id)
        instructions = str(task.get("instructions") or task.get("description") or "").strip()
        if not instructions:
            raise ValueError(f"Subtask `{task_id}` has no instructions.")
        paths = task.get("allowed_paths")
        difficulty = str(task.get("difficulty", "medium")).lower()
        if difficulty == "mini" and not (isinstance(paths, list) and 0 < len(paths) <= LOCAL_MINI_MAX_FILES):
            difficulty = "easy"  # local models only get tiny, clearly scoped edits
        clean.append({
            **task,
            "id": task_id,
            "difficulty": difficulty if difficulty in ("mini", "easy", "medium", "heavy") else "medium",
            "live_mount": bool(task.get("live_mount", False)),
            "allowed_paths": [_relativize_path(p, repo_root) for p in paths] if isinstance(paths, list) else [],
            "persona": infer_persona({**task, "instructions": instructions}),
            "instructions": instructions,
            "acceptance_criteria": str(
                task.get("acceptance_criteria") or "Changes satisfy the instructions and existing tests still pass."
            ),
        })
    if not clean:
        raise ValueError("Contract `subtasks` contained no valid task objects.")
    contract["subtasks"] = clean
    contract["issue_number"] = issue_num
    return contract


def _split_contract(plan_text: str, issue_num: int, repo_root: str | None = None) -> tuple[str, dict]:
    notes, _, after = plan_text.partition(CONTRACT_DELIM)
    try:
        return notes, normalize_contract(extract_json_block(after or plan_text, ("subtasks",)), issue_num, repo_root)
    except ValueError:
        # The delimiter may be echoed in the prose, or missing entirely: search everything.
        return notes, normalize_contract(extract_json_block(plan_text, ("subtasks",)), issue_num, repo_root)


def parse_contract_with_repair(
    pool: "EndpointPool",
    plan_text: str,
    issue_num: int,
    thinking_level: str,
    live_dir: Path,
    tracker: "TeamTracker | None" = None,
    repo_root: str | None = None,
) -> tuple[str, dict]:
    """
    Parses the locked contract. If the model's JSON is unusable, asks an available
    provider once to re-emit it as pure JSON before failing the issue. The raw output
    is saved under `.agent-team/live/` for debugging either way.
    """
    raw_path = live_dir / f"contract-raw-issue-{issue_num}.txt"
    try:
        notes, contract = _split_contract(plan_text, issue_num, repo_root)
        return notes.strip(), contract
    except ValueError as first_err:
        raw_path.write_text(plan_text, encoding="utf-8")
        log(f"contract for #{issue_num} unparseable ({first_err}); requesting a JSON repair")
        if tracker is not None:
            tracker.link("arbiter", TeamTracker.HUB, "Contract JSON invalid → auto-repair", kind="error")
        repair_prompt = (
            f"The planner output below should contain a JSON contract, but it could not be parsed ({first_err}).\n"
            "Return ONLY one valid JSON object: no prose, no Markdown, no code fences. Keys: "
            f"`issue_number` ({issue_num}), `issue_title`, `routing_summary`, `subtasks` (array of objects with "
            "`id`, `difficulty` mini|easy|heavy, `live_mount` boolean, `model`, `allowed_paths` array, `instructions`, "
            "`acceptance_criteria`). Keep the plan's content exactly; only fix the format.\n\n"
            f"<PLANNER_OUTPUT>\n{plan_text[-30000:]}\n</PLANNER_OUTPUT>"
        )
        provider, repaired, _ = pool.call_llm(
            preferred_order=pool.order_for(["claude", "open_ai", "gemini", "opencode"]),
            prompt=repair_prompt,
            thinking_level="low",
            live_log_path=live_dir / f"i{issue_num}--contract-repair.log",
        )
        try:
            contract = normalize_contract(extract_json_block(repaired, ("subtasks",)), issue_num, repo_root)
        except ValueError as second_err:
            raw_path.write_text(f"{plan_text}\n\n===== REPAIR ATTEMPT ({provider}) =====\n{repaired}", encoding="utf-8")
            raise ValueError(
                f"Could not parse the contract for #{issue_num}, even after a repair attempt ({second_err}). "
                f"Raw output saved to {raw_path}."
            ) from second_err
        if tracker is not None:
            tracker.link(TeamTracker.HUB, "arbiter", f"Contract repaired by {provider}", kind="fallback")
        return plan_text.partition(CONTRACT_DELIM)[0].strip(), contract


# ------------------------------------------------------------------------------
# Worker helpers: git state, misplaced-edit rescue, "no changes needed" protocol
# ------------------------------------------------------------------------------

NO_CHANGES_MARKER = "NO_CHANGES_NEEDED"
_NO_CHANGES_RE = re.compile(r"NO_CHANGES_NEEDED\s*[:\-–]?\s*(.*)", re.IGNORECASE)


def ensure_agent_team_ignored(cwd: str) -> None:
    """Keeps `.agent-team/` out of `git add -A` via the repo-local `.git/info/exclude` (never committed)."""
    code, common_dir, _ = run_raw(["git", "rev-parse", "--git-common-dir"], cwd=cwd, timeout=10)
    if code != 0 or not common_dir:
        return
    exclude = (Path(cwd) / common_dir).resolve() / "info" / "exclude"
    try:
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if not any(line.strip() in ("/.agent-team/", ".agent-team/", ".agent-team", "/.agent-team") for line in existing.splitlines()):
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a", encoding="utf-8") as fh:
                fh.write(("" if existing.endswith("\n") or not existing else "\n") + "/.agent-team/\n")
    except OSError as exc:
        log(f"could not update {exclude}: {exc}")


def git_changed_paths(repo: str) -> dict[str, str]:
    """{path: porcelain status} of uncommitted changes, untracked files included."""
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
            cwd=repo, capture_output=True, text=True, timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {}
    if res.returncode != 0:
        return {}
    out: dict[str, str] = {}
    tokens = res.stdout.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        out[path] = status
        if status[0] in "RC":  # renames/copies carry the source path as the next token
            i += 1
    return out


def _path_allowed(path: str, allowed: list[str]) -> bool:
    from fnmatch import fnmatch
    for raw in allowed:
        pattern = str(raw).strip().removeprefix("./").rstrip("/")
        if not pattern:
            continue
        if path == pattern or path.startswith(pattern + "/") or fnmatch(path, pattern):
            return True
    return False


def rescue_misplaced_edits(
    main_repo: str,
    worktree: str,
    before: dict[str, str],
    allowed_paths: list[str],
) -> tuple[list[str], list[str]]:
    """
    A worker sometimes edits the main checkout (absolute paths, wrong cwd) instead of
    its worktree. Moves such edits, limited to the subtask's allowed paths and to files
    that were clean before the worker started, into the worktree and restores them in
    the main checkout. Returns (moved_paths, other_new_changes_in_main).
    """
    after = git_changed_paths(main_repo)
    new_changes = [p for p, st in after.items() if before.get(p) != st]
    movable = [p for p in new_changes if p not in before and _path_allowed(p, allowed_paths)]
    others = [p for p in new_changes if p not in movable]
    if not movable:
        return [], others

    untracked = [p for p in movable if after[p] == "??"]
    tracked = [p for p in movable if after[p] != "??"]
    if untracked:
        subprocess.run(["git", "add", "-N", "--", *untracked], cwd=main_repo, capture_output=True)
    diff = subprocess.run(
        ["git", "diff", "--binary", "HEAD", "--", *movable],
        cwd=main_repo, capture_output=True, text=True,
    )
    if diff.returncode != 0 or not diff.stdout.strip():
        if untracked:
            subprocess.run(["git", "rm", "--cached", "-q", "--", *untracked], cwd=main_repo, capture_output=True)
        return [], others + movable
    applied = subprocess.run(
        ["git", "apply", "--3way", "--whitespace=nowarn", "-"],
        cwd=worktree, input=diff.stdout, capture_output=True, text=True,
    )
    if untracked:
        subprocess.run(["git", "rm", "--cached", "-q", "--", *untracked], cwd=main_repo, capture_output=True)
    if applied.returncode != 0:
        log(f"could not move misplaced edits into {worktree}: {applied.stderr.strip()[:300]}")
        return [], others + movable

    # Restore the main checkout exactly as it was for these (previously clean) files.
    if tracked:
        subprocess.run(["git", "checkout", "HEAD", "--", *tracked], cwd=main_repo, capture_output=True)
    for rel in untracked:
        try:
            (Path(main_repo) / rel).unlink()
        except OSError:
            pass
    # git apply --3way may stage files; the commit step uses `git add -A` anyway.
    return movable, others


def no_changes_reason(worker_output: str) -> str | None:
    """The worker's NO_CHANGES_NEEDED reason, if it declared that the subtask needs no edits."""
    matches = _NO_CHANGES_RE.findall(worker_output or "")
    if not matches:
        return None
    reason = _one_line(matches[-1].strip(" `*_\"'"), 200)
    return reason or "worker reported that no changes are needed"


def _output_tail(text: str, limit: int = 600) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]



# ------------------------------------------------------------------------------
# Workspace preparation: worktrees lack untracked deps (node_modules, vendor, .env),
# so link them from the main checkout; optional setup commands; tool probe.
# Config (.agent-team/config.json): "workspace": {"link": [...], "setup": ["npm ci"]}
# ------------------------------------------------------------------------------

DEFAULT_WORKSPACE_LINKS = (
    "node_modules", "vendor", ".venv", "venv", "bower_components",
    ".env", ".env.local", ".env.development", ".env.development.local", ".env.test", ".env.test.local",
)


def prepare_workspace(repo_root: str, wt_dir: str, cfg: dict, log_path: Path | None = None) -> list[str]:
    """Links dependency dirs/env files from the main checkout into a worktree.
    Returns the linked relative paths (kept out of change detection and commits)."""
    ws = cfg.get("workspace") if isinstance(cfg.get("workspace"), dict) else {}
    names = ws.get("link") if isinstance(ws.get("link"), list) else list(DEFAULT_WORKSPACE_LINKS)
    linked: list[str] = []
    for rel in names:
        rel = str(rel).strip().strip("/")
        if not rel or ".." in Path(rel).parts:
            continue
        src, dst = Path(repo_root) / rel, Path(wt_dir) / rel
        if not src.exists() or dst.exists() or dst.is_symlink():
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.symlink_to(src, target_is_directory=src.is_dir())
            linked.append(rel)
        except OSError as exc:
            log(f"could not link {rel} into {wt_dir}: {exc}")
    for cmd in ws.get("setup") or []:
        code, out, err = run_raw(["/bin/sh", "-c", str(cmd)], cwd=wt_dir, timeout=900)
        append_live_event(log_path, {
            "kind": "tool", "ts": time.time(), "tool": "setup", "text": str(cmd),
        })
        append_live_event(log_path, {
            "kind": "tool_result", "ts": time.time(), "ok": code == 0, "text": _one_line(err or out, 240),
        })
    if linked:
        append_live_event(log_path, {
            "kind": "status", "ts": time.time(), "text": "Linked from main checkout: " + ", ".join(linked),
        })
    return linked


def changed_paths_excluding(repo: str, ignore: list[str]) -> dict[str, str]:
    ignore_set = {p.strip("/") for p in ignore}
    return {
        p: st for p, st in git_changed_paths(repo).items()
        if p.rstrip("/") not in ignore_set and not any(p.startswith(i + "/") for i in ignore_set)
    }


def _gitignored(repo: str, paths: list[str]) -> set[str]:
    if not paths:
        return set()
    proc = subprocess.run(["git", "check-ignore", "--", *paths], cwd=repo,
                          capture_output=True, text=True)
    return {ln.strip().rstrip("/") for ln in proc.stdout.splitlines() if ln.strip()}


def stage_all_except(repo: str, ignore: list[str]) -> None:
    """Stage every change except the paths linked from the main checkout.

    Naming a *gitignored* path in a pathspec - even as `:(exclude)` - makes `git add` exit 1
    ("The following paths are ignored..."). The workspace links `.env` by default and nearly every
    project ignores it, so this used to fail every worker right after it had finished its work.
    Ignored links are skipped by `git add -A` anyway; only non-ignored links need an exclude."""
    rels = [p.strip("/") for p in ignore if p.strip("/")]
    ignored = _gitignored(repo, rels)
    pathspec = ["."] + [f":(exclude){p}" for p in rels if p not in ignored]
    proc = subprocess.run(["git", "add", "-A", "--", *pathspec], cwd=repo, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git add failed in {repo} (exit {proc.returncode}): {_one_line(proc.stderr or proc.stdout, 400)}")


def absorb_worker_commits(repo: str, base_sha: str, branch: str) -> int:
    """Workers sometimes `git commit` themselves (AGENTS.md often asks for it), leaving a clean
    tree. Fold such commits back into uncommitted changes so the pipeline sees and owns them."""
    code, out, _ = run_raw(["git", "rev-list", "--count", f"{base_sha}..HEAD"], cwd=repo, timeout=30)
    count = int(out) if code == 0 and out.strip().isdigit() else 0
    if count:
        run_raw(["git", "reset", "--soft", base_sha], cwd=repo, timeout=30)
        run_raw(["git", "checkout", "-B", branch], cwd=repo, timeout=30)  # in case it switched branches
        run_raw(["git", "reset", "-q"], cwd=repo, timeout=30)  # unstage; stage_all_except re-adds
    return count


_ENV_REPORT_CACHE: dict[str, tuple[float, str]] = {}


def environment_report(repo_root: str) -> str:
    """Short inventory of tools for worker prompts (cached 10 min per repo)."""
    cached = _ENV_REPORT_CACHE.get(repo_root)
    if cached and time.time() - cached[0] < 600:
        return cached[1]
    probes = [
        ("node", ["node", "--version"]), ("npm", ["npm", "--version"]), ("pnpm", ["pnpm", "--version"]),
        ("php", ["php", "-r", "echo PHP_VERSION;"]), ("composer", ["composer", "--version"]),
        ("wp-cli", ["wp", "--version"]), ("python3", ["python3", "--version"]), ("uv", ["uv", "--version"]),
        ("docker", ["docker", "--version"]), ("gh", ["gh", "--version"]),
    ]
    found = []
    for name, cmd in probes:
        if which(cmd[0]):
            code, out, err = run_raw(cmd, cwd=repo_root, timeout=10)
            ver = (out or err).splitlines()[0][:40] if code == 0 and (out or err) else "installed"
            found.append(f"{name} ({ver})")
    root = Path(repo_root)
    deps = [d for d in ("node_modules", "vendor", ".venv") if (root / d).exists()]
    playwright = ""
    if (root / "node_modules" / "playwright").exists() or (root / "node_modules" / "@playwright" / "test").exists():
        code, out, _ = run_raw(["npx", "--no-install", "playwright", "--version"], cwd=repo_root, timeout=30)
        playwright = f"Playwright {out.strip()} is installed in node_modules (`npx playwright ...`)." if code == 0 else ""
    containers = ""
    if which("docker"):
        code, out, _ = run_raw(["docker", "ps", "--format", "{{.Names}} ({{.Image}})"], cwd=repo_root, timeout=10)
        if code == 0 and out.strip():
            containers = "Running Docker containers: " + "; ".join(out.splitlines()[:8]) + "."
    lines = [
        "ENVIRONMENT (probed on this machine):",
        "- Tools on PATH: " + (", ".join(found) or "none detected"),
        "- Dependencies linked from the main checkout into your worktree: " + (", ".join(deps) or "none"),
    ]
    if playwright:
        lines.append(f"- {playwright}")
    if containers:
        lines.append(f"- {containers} They serve the MAIN checkout ({repo_root}), not a worktree.")
    lines.append(
        "- If a tool or package you need is missing, INSTALL it (e.g. `npx playwright install chromium`, "
        "`npm i -D <pkg>`, `composer require --dev <pkg>`, `uv pip install <pkg>`) instead of skipping verification. "
        "Never report a tool as unavailable without trying to run or install it."
    )
    lines.append("- Do not run `git commit`, `git push` or switch branches: the team commits your changes for you.")
    report = "\n".join(lines)
    _ENV_REPORT_CACHE[repo_root] = (time.time(), report)
    return report


# ------------------------------------------------------------------------------
# Model names: from the CLI's own event stream, else from its configuration
# ------------------------------------------------------------------------------

def configured_model(provider: str, opencode_model: str | None = None) -> str | None:
    home = Path.home()
    try:
        if provider == "openrouter":
            return "openrouter/" + openrouter_model(os.getcwd())
        if provider == "local":
            model = local_model(os.getcwd())
            return f"ollama/{model}" if model else None
        if provider == "opencode":
            if opencode_model:
                return opencode_model
            for path in (home / ".config/opencode/opencode.json", home / ".config/opencode/config.json"):
                if path.exists():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data.get("model"):
                        return str(data["model"])
        elif provider == "open_ai":
            path = Path(os.environ.get("CODEX_HOME", home / ".codex")) / "config.toml"
            if path.exists():
                top = path.read_text(encoding="utf-8").split("\n[", 1)[0]
                m = re.search(r'^\s*model\s*=\s*"([^"]+)"', top, re.MULTILINE)
                if m:
                    return m.group(1)
        elif provider == "claude":
            if os.environ.get("ANTHROPIC_MODEL"):
                return os.environ["ANTHROPIC_MODEL"]
            path = home / ".claude" / "settings.json"
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("model"):
                    return str(data["model"])
    except (OSError, ValueError):
        pass
    return None


def agent_label(provider: str, model: str | None) -> str:
    return f"{provider} · {model}" if model else provider


agent_label_fn = agent_label  # alias for scopes where `agent_label` is a parameter name


def _release_live_mount(cwd: str, initial_branch: str | None) -> None:
    """Puts the main checkout back on the user's branch and lets the next lane use it."""
    if _LIVE_MOUNT_LOCK.owner == threading.get_ident():
        if initial_branch:
            with _GIT_LOCK:
                run_raw(["git", "checkout", initial_branch], cwd=cwd, timeout=60)
        _LIVE_MOUNT_LOCK.release_if_owner()


def _negotiate_contract(
    *,
    session_id: str,
    cwd: str,
    team_dir: Path,
    live_dir: Path,
    target_issue: dict,
    all_issues: list[dict],
    issue_num: int,
    issue_title: str,
    agents_filename: str,
    agents_rules: str,
    catalog: dict,
    quota: dict,
    thinking_level: str,
    pool: "EndpointPool",
    tracker: "TeamTracker",
    routing_policy: str,
    scout_label: str,
    arbiter_label: str,
    user_prompt: str,
    zed_context: str,
    lane_provider: str | None = None,
    review_provider: str | None = None,
) -> tuple[dict, str]:
    """Phase 3: Scout drafts a contract, Arbiter reviews/locks it. Returns (contract, issue_title)."""
    lp = f"i{issue_num}--"
    tracker.set_phase("3-negotiate-contract")
    local_ep = pool.endpoints.get("local")
    local_mini_note = (
        f" — or `mini` for a tiny, fully specified edit of at most {LOCAL_MINI_MAX_FILES} small file(s) listed in "
        f"`allowed_paths` (rename, typo, copy text, constant/config value, docblock, ≤ ~40 changed lines, no exploration "
        f"and no tests needed). `mini` subtasks run for free on the local model `{local_model(pool.cwd)}`, which sees only "
        "those files, so put exact old/new values in the instructions. When in doubt use `easy`"
        if local_ep is not None and local_ep.available else ""
    )
    planner_prompt = f"""You are planning work for a multi-agent engineering team.
You MUST obey the repository rules in {agents_filename}:
<AGENTS_MD>
{agents_rules}
</AGENTS_MD>

{thinking_guidance(thinking_level)}

USER REQUEST & ZED OPEN CONTEXT:
{user_prompt}
{zed_context}

TARGET ISSUE:
{json.dumps(target_issue, indent=2)}

OTHER OPEN TODO ISSUES (for context / avoiding collisions):
{json.dumps(all_issues[:25], indent=2)}

LIVE OPENCODE MODEL CATALOG (dynamically fetched):
{json.dumps(catalog, indent=2)}

CURRENT OPENCODE QUOTA / SPEND TELEMETRY:
{json.dumps(quota, indent=2)}

ROUTING POLICY:
{routing_policy}

ACTIVE ENDPOINTS RIGHT NOW:
{json.dumps(pool.status_summary(), indent=2)}

TASK:
1. Build a contract specifically for issue_number {issue_num}.
2. Split into 1 to 3 subtasks with strictly non-overlapping `allowed_paths`.
3. Give each subtask the `persona` whose skills fit it best: {", ".join(f"`{k}`" for k in PERSONAS)} (`developer` = general implementation, `designer` = UI/UX/styles, `optimizer` = performance & code quality, `tester` = automated tests & verification, `guardian` = security & validation, `writer` = docs & wording, `integrator` = data, config, APIs & CI). Split along these skills where it makes sense (e.g. implementation + tests).
   Subtasks without `depends_on` run IN PARALLEL in separate checkouts (much faster) — prefer that. Add an id to `depends_on` ONLY when the subtask cannot be built or verified without that subtask's finished files (e.g. tests that run the new code). If it only needs to know names, types or an API of another subtask, spell that interface out in BOTH subtasks' `instructions` and keep them parallel.
   Mark each subtask `easy` or `heavy`{local_mini_note}, set `"live_mount": true` when live testing in the main checkout is needed, and pick an exact OpenCode model ID following ROUTING POLICY above if OpenCode models exist in the catalog (otherwise `"none"`).
4. Return TWO sections separated by the exact delimiter `---CONTRACT_JSON---`:
   - Section 1 (Markdown): Contract reasoning, model choices vs. credits/80% quota rule, and any endpoint fallbacks noted.
   - Section 2 (Valid JSON only):
{{
  "issue_number": {issue_num},
  "issue_title": "{issue_title}",
  "routing_summary": "Reasoning for models, 80% quota rule & endpoints",
  "subtasks": [
    {{
      "id": "task-1",
      "persona": "developer",
      "depends_on": [],
      "difficulty": "easy",
      "live_mount": false,
      "model": "provider/model-or-none",
      "allowed_paths": ["path/to/file.py"],
      "instructions": "Detailed implementation instructions",
      "acceptance_criteria": "Concrete verification check"
    }}
  ]
}}"""

    scout_base = ["gemini", "claude", "opencode", "open_ai"]
    if lane_provider:
        scout_base = [lane_provider] + [p for p in scout_base if p != lane_provider]
    scout_order = pool.order_for(scout_base)
    primary_scout = scout_order[0] if scout_order else "none"
    scout_ctx_max = 1000000 if primary_scout == "gemini" else 200000
    scout_ctx_in = estimate_tokens(planner_prompt)
    scout_log = live_dir / f"{lp}scout.log"
    scout_task_base = f"Drafting contract for #{issue_num}"

    tracker.set_slot(
        "scout",
        scout_label,
        primary_scout,
        scout_task_base,
        "running",
        ctx_used=scout_ctx_in,
        ctx_max=scout_ctx_max,
    )
    tracker.link(TeamTracker.HUB, "scout", f"Issue #{issue_num}: {issue_title}", kind="assign")
    scout_provider, first_plan, scout_fb = pool.call_llm(
        preferred_order=scout_order,
        prompt=planner_prompt,
        thinking_level=thinking_level,
        live_log_path=scout_log,
        on_line=_make_live_callback(
            tracker=tracker,
            slot_key="scout",
            role_label=scout_label,
            agent_label=primary_scout,
            base_task=scout_task_base,
            ctx_in=scout_ctx_in,
            ctx_max=scout_ctx_max,
        ),
    )
    scout_ctx_total = scout_ctx_in + estimate_tokens(first_plan)
    tracker.set_slot(
        "scout",
        scout_label,
        agent_label_fn(scout_provider, pool.last_model),
        f"Drafted contract for #{issue_num}",
        "fallback" if scout_fb else "done",
        ctx_used=scout_ctx_total,
        ctx_max=1000000 if scout_provider == "gemini" else 200000,
    )

    review_base = ["claude", "open_ai", "gemini", "opencode"]
    if review_provider:
        review_base = [review_provider] + [p for p in review_base if p != review_provider]
    remaining_planners = [
        p for p in pool.order_for(review_base)
        if p != scout_provider and pool.endpoints[p].available
    ]
    if remaining_planners and "---CONTRACT_JSON---" in first_plan:
        arbiter_prompt = f"""You are reviewing an initial task plan and locking the final contract.
You MUST enforce {agents_filename}:
<AGENTS_MD>
{agents_rules}
</AGENTS_MD>

{thinking_guidance(thinking_level)}

ROUTING POLICY:
{routing_policy}

CURRENT ENDPOINT STATUS & QUOTA:
{json.dumps({"endpoints": pool.status_summary(), "quota": quota}, indent=2)}

INITIAL PLAN FROM {scout_provider.upper()}:
{first_plan}

Review, enforce ROUTING POLICY strictly (prioritizing `free`/`cheap` over `heavy` when 5h or 30d spend >= 80%), and return TWO sections separated by `---CONTRACT_JSON---`:
- Section 1 (Markdown): Review & sign-off notes.
- Section 2 (Valid JSON only): contract JSON with `issue_number`, `issue_title`, `routing_summary`, `subtasks`."""
        arbiter_ctx_in = estimate_tokens(arbiter_prompt)
        arbiter_log = live_dir / f"{lp}arbiter.log"
        arbiter_task_base = f"Locking contract for #{issue_num}"
        tracker.set_slot(
            "arbiter",
            arbiter_label,
            remaining_planners[0],
            arbiter_task_base,
            "running",
            ctx_used=arbiter_ctx_in,
            ctx_max=200000,
        )
        tracker.link(
            "scout", "arbiter",
            f"Draft contract ({scout_provider})" + (" · after fallback" if scout_fb else ""),
            kind="fallback" if scout_fb else "handoff",
        )
        arbiter_provider, final_plan_text, arbiter_fb = pool.call_llm(
            preferred_order=remaining_planners + [scout_provider],
            prompt=arbiter_prompt,
            thinking_level=thinking_level,
            live_log_path=arbiter_log,
            on_line=_make_live_callback(
                tracker=tracker,
                slot_key="arbiter",
                role_label=arbiter_label,
                agent_label=remaining_planners[0],
                base_task=arbiter_task_base,
                ctx_in=arbiter_ctx_in,
                ctx_max=200000,
            ),
        )
        arbiter_ctx_total = arbiter_ctx_in + estimate_tokens(final_plan_text)
        tracker.set_slot(
            "arbiter",
            arbiter_label,
            agent_label_fn(arbiter_provider, pool.last_model),
            f"Locked contract for #{issue_num}",
            "fallback" if arbiter_fb else "done",
            ctx_used=arbiter_ctx_total,
            ctx_max=1000000 if arbiter_provider == "gemini" else 200000,
        )
    else:
        arbiter_provider = scout_provider
        final_plan_text = first_plan
        tracker.set_slot(
            "arbiter",
            arbiter_label,
            arbiter_provider,
            "Single-endpoint contract lock",
            "done",
            ctx_used=scout_ctx_total,
            ctx_max=200000,
        )
        tracker.link("scout", "arbiter", "Draft contract (self-locked: single endpoint)", kind="handoff")

    notes_md, contract = parse_contract_with_repair(
        pool=pool,
        plan_text=final_plan_text,
        issue_num=issue_num,
        thinking_level=thinking_level,
        live_dir=live_dir,
        tracker=tracker,
        repo_root=str(Path(cwd).resolve()),
    )
    issue_title = contract.get("issue_title") or issue_title

    neg_path = team_dir / f"01-negotiation-issue-{issue_num}.md"
    contract_path = team_dir / f"02-contract-issue-{issue_num}.json"

    neg_path.write_text(
        f"# Agent Negotiation — Issue #{issue_num}: {issue_title}\n\n"
        f"- **Thinking Level:** `{thinking_level}`\n"
        f"- **Active Providers:** `{', '.join(pool.active_names())}`\n\n"
        f"## 1. Endpoint, Quota & 80% Pressure Snapshot\n"
        f"```json\n{json.dumps({'endpoints': pool.status_summary(), 'quota': quota, 'routing_policy': routing_policy}, indent=2)}\n```\n\n"
        f"## 2. Initial Plan ({scout_label} / `{scout_provider}`)\n{first_plan}\n\n"
        f"## 3. Contract Lock ({arbiter_label} / `{arbiter_provider}`)\n{notes_md.strip()}\n",
        encoding="utf-8",
    )
    contract_path.write_text(json.dumps(contract, indent=2), encoding="utf-8")
    note_doc_author(cwd, neg_path.name, [_slot_author(tracker, "scout", "scout"), _slot_author(tracker, "arbiter", "arbiter")], issue_num)
    note_doc_author(cwd, contract_path.name, [_slot_author(tracker, "arbiter", "arbiter")], issue_num)
    return contract, issue_title


_COMMIT_TYPES = {"tester": "test", "writer": "docs", "optimizer": "refactor"}


def agent_commit_message(task: dict, issue_num: int, issue_title: str, worker_label: str, used_label: str) -> str:
    """Conventional commit (`type(#issue): summary`) with `Implemented-by` / `Agent` trailers."""
    ctype = _COMMIT_TYPES.get(str(task.get("persona") or ""))
    if not ctype:
        bugish = re.search(r"\b(bug|fix|broken|error|crash|jiggl|wrong|regress|fail)", f"{issue_title} {task.get('instructions', '')}", re.I)
        ctype = "fix" if bugish else "feat"
    text = str(task.get("instructions") or task.get("id") or "")
    if text.startswith("REVISION"):  # revision round: name the first fix
        first_fix = next((ln[2:] for ln in text.splitlines() if ln.startswith("- ")), "")
        text = f"address review: {first_fix}" if first_fix else text
    summary = re.sub(r"\s+", " ", text).strip()
    summary = re.split(r"(?<=[.!?])\s", summary)[0].rstrip(".")
    if len(summary) > 68:
        summary = summary[:67].rsplit(" ", 1)[0] + "…"
    summary = summary[:1].lower() + summary[1:] if summary[:2].isupper() is False else summary
    return (f"{ctype}(#{issue_num}): {summary}\n\n"
            f"Implemented-by: {used_label}\nAgent: {worker_label}/{task.get('id')}\nRefs: #{issue_num}")


def pr_branch_name(cwd: str, issue_num: int, issue_title: str, model_label: str) -> str:
    """Branch for the draft PR; template from config `pr_branch_template` (keys: issue, slug, model)."""
    template = str(load_team_config(cwd).get("pr_branch_template") or "ai/{model}/{issue}-{slug}")
    slug = re.sub(r"[^a-z0-9]+", "-", issue_title.lower()).strip("-")[:40].strip("-") or "change"
    model = re.sub(r"[^a-z0-9.]+", "-", (model_label or "agent").lower()).strip("-") or "agent"
    name = template.format(issue=issue_num, slug=slug, model=model)
    name = re.sub(r"[^A-Za-z0-9._/-]+", "-", name).strip("/")
    return name or f"agent/issue-{issue_num}-consensus"


def parse_revision_requests(consensus_md: str, task_ids: list[str]) -> dict[str, str]:
    """`---REVISION_JSON---` block from the reviewer: {"blocking": [{"task": "task-1", "fix": "..."}]}."""
    out: dict[str, str] = {}
    if "---REVISION_JSON---" not in consensus_md:
        return out
    tail = consensus_md.split("---REVISION_JSON---", 1)[1]
    data = next((c for c in _json_candidates(tail) if "blocking" in c), {})
    for item in data.get("blocking") or []:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("task") or "").strip()
        fix = str(item.get("fix") or "").strip()
        if not fix:
            continue
        if tid not in task_ids:
            tid = task_ids[-1] if task_ids else ""
        if tid:
            out[tid] = (out[tid] + "\n- " + fix) if tid in out else "- " + fix
    return out


def reuse_previous_enabled(cwd: str) -> bool:
    env = os.environ.get("ACP_REUSE_PREVIOUS", "").strip().lower()
    if env:
        return env not in ("0", "false", "no", "off")
    return load_team_config(cwd).get("reuse_previous_attempts", True) is not False


def _patch_id(cwd: str, sha: str) -> str:
    try:
        show = subprocess.run(["git", "show", sha], cwd=cwd, capture_output=True, text=True, timeout=60).stdout
        pid = subprocess.run(["git", "patch-id", "--stable"], cwd=cwd, input=show, capture_output=True, text=True, timeout=60).stdout
        return pid.split()[0] if pid.strip() else sha
    except (OSError, subprocess.SubprocessError):
        return sha


def collect_previous_attempt(cwd: str, issue_num: int, base_commit: str) -> dict | None:
    """Commits for this issue on earlier agent branches (not yet in the base) plus stashed leftovers
    and the last review. None when there is nothing to reuse."""
    if issue_num <= 0:
        return None
    issue_rx = re.compile(rf"#{issue_num}\b")
    refs: list[str] = []
    for pattern in (f"refs/heads/agent/issue-{issue_num}-*", "refs/heads/ai/"):
        _, out, _ = run_raw(["git", "for-each-ref", "--format=%(refname:short)", pattern], cwd=cwd, timeout=20)
        for ref in out.split():
            if ref.startswith("ai/") and not re.search(rf"/{issue_num}-", ref):
                continue
            if ref.endswith("-carry") or "-carry-" in ref:
                continue
            refs.append(ref)
    commits: dict[str, tuple[int, str, str]] = {}
    for ref in refs:
        _, log_out, _ = run_raw(["git", "log", "--reverse", "--no-merges", "--format=%H %ct %s", f"{base_commit}..{ref}"],
                                cwd=cwd, timeout=30)
        for line in log_out.splitlines():
            parts = line.split(" ", 2)
            if len(parts) < 3 or not issue_rx.search(parts[2]) or parts[2].startswith(f"chore(#{issue_num}): carry over"):
                continue
            pid = _patch_id(cwd, parts[0])
            if pid not in commits:
                commits[pid] = (int(parts[1]), parts[0], parts[2])
    _, stash_out, _ = run_raw(["git", "stash", "list", "--format=%gd%x09%s"], cwd=cwd, timeout=20)
    stashes = [ln.split("\t", 1)[0] for ln in stash_out.splitlines()
               if f"leftovers from agent/issue-{issue_num}-" in ln]
    review_path = Path(cwd).resolve() / ".agent-team" / f"03-consensus-issue-{issue_num}.md"
    review = review_path.read_text(encoding="utf-8")[:8000] if review_path.exists() else ""
    ordered = [c for c in sorted(commits.values())]
    if not ordered and not stashes:
        return None
    return {"commits": [(sha, subj) for _, sha, subj in ordered], "stashes": stashes, "review": review}


def build_carry_over(cwd: str, issue_num: int, base_commit: str, attempt: dict) -> dict | None:
    """Applies the earlier attempt onto the base as ONE commit on `agent/issue-N-carry`."""
    branch = f"agent/issue-{issue_num}-carry"
    wt = f"/tmp/{Path(cwd).name}-agent-issue-{issue_num}-carry-{uuid.uuid4().hex[:6]}"
    with _GIT_LOCK:
        code, _, err = run_raw(["git", "worktree", "add", "-B", branch, wt, base_commit], cwd=cwd, timeout=60)
    if code != 0:
        log(f"carry-over worktree failed: {err}")
        return None
    applied, skipped = [], []
    try:
        for sha, subj in attempt["commits"]:
            c, _, _ = run_raw(["git", "cherry-pick", "--allow-empty", "--keep-redundant-commits", sha], cwd=wt, timeout=120)
            if c == 0:
                applied.append(f"{sha[:8]} {subj}")
            else:
                run_raw(["git", "cherry-pick", "--abort"], cwd=wt, timeout=30)
                skipped.append(f"{sha[:8]} {subj} (conflict)")
        for ref in attempt["stashes"]:
            patch = subprocess.run(["git", "stash", "show", "-p", "--include-untracked", ref], cwd=cwd,
                                   capture_output=True, text=True, timeout=60)
            if patch.returncode != 0 or not patch.stdout.strip():
                patch = subprocess.run(["git", "stash", "show", "-p", ref], cwd=cwd, capture_output=True, text=True, timeout=60)
            res = subprocess.run(["git", "apply", "--3way", "--whitespace=nowarn"], cwd=wt, input=patch.stdout,
                                 capture_output=True, text=True, timeout=60)
            if res.returncode == 0 and patch.stdout.strip():
                applied.append(f"{ref} (stashed leftovers)")
            else:
                run_raw(["git", "checkout", "--", "."], cwd=wt, timeout=30)
                skipped.append(f"{ref} (did not apply cleanly)")
        run_raw(["git", "reset", "--soft", base_commit], cwd=wt, timeout=30)
        run_raw(["git", "add", "-A"], cwd=wt, timeout=60)
        if not run_raw(["git", "diff", "--cached", "--quiet"], cwd=wt, timeout=30)[0]:
            return None  # nothing left after applying (already in the base)
        msg = (f"chore(#{issue_num}): carry over the previous attempt\n\n"
               + "\n".join(f"Carried-over: {a}" for a in applied)
               + f"\nImplemented-by: earlier agent runs\nAgent: Curator/carry-over\nRefs: #{issue_num}")
        c, _, err = run_raw(["git", "commit", "--no-verify", "-m", msg], cwd=wt, timeout=60)
        if c != 0:
            log(f"carry-over commit failed: {err}")
            return None
        _, tip, _ = run_raw(["git", "rev-parse", "HEAD"], cwd=wt, timeout=10)
        stat = run_cmd(["git", "show", "--stat", "HEAD"], cwd=wt)
        patch_txt = run_cmd(["git", "show", "HEAD"], cwd=wt)
        return {"tip": tip.strip(), "branch": branch, "applied": applied, "skipped": skipped,
                "diff_stat": stat, "diff_patch": patch_txt[:5000]}
    finally:
        with _GIT_LOCK:
            run_raw(["git", "worktree", "remove", "--force", wt], cwd=cwd, timeout=60)


# ==============================================================================
# GitHub: Curator (issue grooming) + live status comment
# ==============================================================================

CURATED_MARK = "<!-- acp-team-curated -->"
LIVE_MARK = "<!-- acp-team-live -->"
CURATOR_DELIM = "---CURATOR_JSON---"


def github_feature(cwd: str, key: str, env: str) -> bool:
    val = os.environ.get(env, "").strip().lower()
    if val:
        return val not in ("0", "false", "no", "off")
    return load_team_config(cwd).get(key, True) is not False and bool(which("gh"))


def _gh_json(args: list[str], cwd: str, timeout: int = 40):
    code, out, err = run_raw(["gh", *args], cwd=cwd, timeout=timeout)
    if code != 0:
        raise RuntimeError(err or out)
    return json.loads(out) if out.strip() else None


def _gh_api_body(method: str, endpoint: str, payload: dict, cwd: str) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        json.dump(payload, fh)
        path = fh.name
    try:
        return _gh_json(["api", "-X", method, endpoint, "--input", path], cwd) or {}
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass



# ==============================================================================
# Resolution Writer: categorises the finished work and documents it on GitHub
# ==============================================================================
#
# After the review approved the work, a Writer agent looks at what was ACTUALLY changed (diff, commits,
# review) and decides the category. The category goes in brackets at the start of the issue and PR title
# ("[BUGFIX] Settings menu jumps on scroll"), the issue body is rewritten as documentation of what was done
# (previous text kept in a collapsed section), and type + ai/<model> labels are added.

RESOLVED_MARK = "<!-- acp-team-resolved -->"
WRITER_DELIM = "---RESOLUTION_JSON---"

# Category → default type label. Projects override/extend with config `issue_categories` ({"WP.ORG": "wp-org"})
# or by listing categories in AGENTS.md (the Writer reads the repository rules).
DEFAULT_ISSUE_CATEGORIES: dict[str, str] = {
    "BUGFIX": "bug", "FEATURE": "enhancement", "TWEAK": "tweak", "UI": "ui/ux", "PERFORMANCE": "performance",
    "SECURITY": "security", "DOCS": "documentation", "REFACTOR": "refactor", "TESTS": "tests", "CHORE": "chore",
}
_COMMIT_TYPE_CATEGORY = {
    "fix": "BUGFIX", "feat": "FEATURE", "perf": "PERFORMANCE", "docs": "DOCS", "style": "UI",
    "refactor": "REFACTOR", "test": "TESTS", "chore": "CHORE", "build": "CHORE", "ci": "CHORE",
}
_CATEGORY_RE = re.compile(r"^[A-Z][A-Z0-9.\-/]{1,15}$")
_TITLE_PREFIX_RE = re.compile(r"^\s*(\[[^\]]{1,24}\]\s*)+")


def issue_categories(cwd: str) -> dict[str, str]:
    cats = dict(DEFAULT_ISSUE_CATEGORIES)
    custom = load_team_config(cwd).get("issue_categories")
    if isinstance(custom, dict):
        for k, v in custom.items():
            key = str(k).strip().strip("[]").upper()
            if _CATEGORY_RE.match(key):
                cats[key] = str(v or "").strip()
    return cats


def strip_title_prefix(title: str) -> str:
    return _TITLE_PREFIX_RE.sub("", title or "").strip()


def category_from_commits(subjects: list[str]) -> str:
    """Fallback when no Writer model answers: the 'strongest' Conventional Commit type wins."""
    found = set()
    for s in subjects:
        m = re.match(r"(\w+)(\(|:)", s.strip())
        if m and m.group(1) in _COMMIT_TYPE_CATEGORY:
            found.add(_COMMIT_TYPE_CATEGORY[m.group(1)])
    for cat in ("SECURITY", "BUGFIX", "FEATURE", "PERFORMANCE", "UI", "REFACTOR", "DOCS", "TESTS", "CHORE"):
        if cat in found:
            return cat
    return "TWEAK"


def _model_slug(executor: str) -> str:
    model = executor.split("·", 1)[1] if "·" in executor else executor
    model = model.strip().split("/")[-1]
    return re.sub(r"[^a-z0-9.]+", "-", model.lower()).strip("-")[:40] or "agent"


def implemented_by(worker_reports: list[dict]) -> list[str]:
    seen: list[str] = []
    for r in worker_reports:
        ex = str(r.get("executor") or "").strip()
        if r.get("commit") and ex and ex not in ("git", "saved", "none") and ex not in seen:
            seen.append(ex)
    return seen


def write_resolution(
    *, cwd: str, workdir: str, issue_num: int, issue_title: str, base_ref: str, consensus_md: str,
    worker_reports: list[dict], pool: "EndpointPool", tracker: "TeamTracker", writer_label: str,
    agents_rules: str, live_dir: Path | None, lp: str = "", thinking_level: str = "medium",
) -> dict:
    """Asks a Writer agent for category + resolution text. Never raises: falls back to commit types."""
    slot = "worker-resolution"
    tracker.personas[slot] = "writer"
    cats = issue_categories(cwd)
    _, subjects_out, _ = run_raw(["git", "log", "--format=%s", f"{base_ref}..HEAD"], cwd=workdir, timeout=30)
    subjects = [s for s in subjects_out.splitlines() if s.strip()]
    _, stat, _ = run_raw(["git", "diff", "--stat", f"{base_ref}..HEAD"], cwd=workdir, timeout=30)
    _, diff, _ = run_raw(["git", "diff", "--unified=2", f"{base_ref}..HEAD"], cwd=workdir, timeout=60)
    issue_body = ""
    try:
        data = _gh_json(["issue", "view", str(issue_num), "--json", "body"], cwd) or {}
        issue_body = str(data.get("body") or "")
    except Exception:  # noqa: BLE001
        pass
    fallback_cat = category_from_commits(subjects)
    result = {
        "category": fallback_cat, "reason": "derived from the commit types", "title": strip_title_prefix(issue_title),
        "type_label": cats.get(fallback_cat, ""), "summary": "", "root_cause": "", "what_changed": [],
        "verification": [], "not_verified": [], "subjects": subjects, "stat": stat.strip(), "issue_body": issue_body,
        "by": "fallback",
    }
    tracker.set_slot(slot, writer_label, "pending", f"Categorising #{issue_num} from the final diff", "running",
                     ctx_used=estimate_tokens(diff[:24000]), ctx_max=200000)
    tracker.link("consensus", slot, "Approved: document what was done", kind="handoff")
    cat_lines = "\n".join(f"- [{k}]" + (f" (label `{v}`)" if v else "") for k, v in cats.items())
    prompt = f"""You are the WRITER of an engineering team. The work on GitHub issue #{issue_num} was reviewed and
approved. Decide which CATEGORY the finished work belongs to, based on what was ACTUALLY changed (the diff),
not on how the issue was originally worded, and document it for a human who reads the issue later.

CATEGORIES (use one of these; if the repository rules below define their own categories, use those):
{cat_lines}
Guidance: BUGFIX = something was broken and now works; FEATURE = new capability for users; TWEAK = small
adjustment of existing behaviour or defaults; UI = visual/interaction polish without new capability;
PERFORMANCE = faster/lighter with same behaviour; SECURITY = hardening, permissions, escaping, nonces;
DOCS = documentation/readme/changelog only; REFACTOR = code structure only; TESTS = tests only;
CHORE = build, CI, tooling, release housekeeping. When several apply, pick the one that matters most to users.

<ISSUE title="{strip_title_prefix(issue_title)}">
{issue_body[:5000]}
</ISSUE>
<COMMITS>
{chr(10).join(subjects) or '(none)'}
</COMMITS>
<DIFF_STAT>
{stat[:3000]}
</DIFF_STAT>
<DIFF>
{diff[:24000]}
</DIFF>
<REVIEW>
{consensus_md[:6000]}
</REVIEW>
<REPOSITORY_RULES>
{agents_rules[:5000]}
</REPOSITORY_RULES>

Write one short sentence of reasoning, then {WRITER_DELIM} and JSON only:
{{"category": "BUGFIX", "reason": "why this category, one sentence",
  "title": "short imperative title WITHOUT any [..] prefix (keep the original wording if it is good)",
  "type_label": "existing type label or empty",
  "summary": "1-2 sentences: what was wrong or asked, what was done",
  "root_cause": "concise technical cause (bugs only, else empty)",
  "what_changed": [{{"path": "js/file.js", "what": "what changed there"}}],
  "verification": ["checks that the REVIEW confirms were run and passed"],
  "not_verified": ["checks that could not be run, if any"]}}"""
    try:
        order = pool.order_for(["claude", "open_ai", "gemini", "opencode", "openrouter"])
        prov, answer, _ = pool.call_llm(order, prompt, workdir=workdir, thinking_level="low",
                                        live_log_path=(live_dir / f"{lp}{slot}.log") if live_dir else None)
        raw = answer.split(WRITER_DELIM, 1)[1] if WRITER_DELIM in answer else answer
        plan = next((c for c in _json_candidates(raw) if "category" in c), {})
        cat = str(plan.get("category") or "").strip().strip("[]").upper()
        if _CATEGORY_RE.match(cat):
            result.update({k: plan.get(k) or result[k] for k in
                           ("summary", "root_cause", "what_changed", "verification", "not_verified", "reason")})
            result["category"] = cat
            result["title"] = strip_title_prefix(str(plan.get("title") or "")) or result["title"]
            result["type_label"] = str(plan.get("type_label") or "").strip() or cats.get(cat, "")
            result["by"] = agent_label_fn(prov, pool.last_model)
    except Exception as exc:  # noqa: BLE001 - documentation must never block publishing
        log(f"writer: {exc}")
    tracker.set_slot(slot, writer_label, result["by"], f"#{issue_num} → [{result['category']}] {result['title'][:60]}",
                     "done", ctx_used=0)
    tracker.link(slot, "github", f"[{result['category']}] {result['title'][:60]}", kind="handoff")
    return result


def resolution_title(res: dict, issue_num: int | None = None) -> str:
    return f"[{res['category']}] {res['title']}"[:250]


def resolution_markdown(res: dict, issue_num: int, pr_url: str = "", models: list[str] | None = None) -> str:
    lines = [RESOLVED_MARK, CURATED_MARK, "## Summary", str(res.get("summary") or res["title"]).strip(), ""]
    if str(res.get("root_cause") or "").strip():
        lines += ["## Root cause", str(res["root_cause"]).strip(), ""]
    changed = [c for c in res.get("what_changed") or [] if isinstance(c, dict) and c.get("path")]
    lines.append("## What changed")
    if changed:
        lines += [f"- `{c['path']}` — {str(c.get('what') or '').strip()}" for c in changed[:20]]
    elif res.get("stat"):
        lines += ["```text", str(res["stat"])[:2000], "```"]
    lines.append("")
    ver = [str(v).strip() for v in res.get("verification") or [] if str(v).strip()]
    nov = [str(v).strip() for v in res.get("not_verified") or [] if str(v).strip()]
    if ver or nov:
        lines.append("## Verification")
        lines += [f"- [x] {v}" for v in ver] + [f"- [ ] {v} _(not verified)_" for v in nov]
        lines.append("")
    lines.append("## Commits / PR")
    if pr_url:
        lines.append(f"- {'Pushed' if '/compare/' in pr_url or '@' in pr_url else 'Pull request'}: {pr_url}")
    lines += [f"- {s}" for s in (res.get("subjects") or [])[:15]]
    lines.append("")
    for m in models or []:
        lines.append(f"Implemented-by: {m}")
    lines.append(f"\n<sub>✍️ Categorised as **[{res['category']}]** by the Writer ({res.get('by')}): "
                 f"{str(res.get('reason') or '').strip()}</sub>")
    return "\n".join(lines).strip() + "\n"


def apply_resolution_to_issue(cwd: str, issue_num: int, res: dict, pr_url: str, models: list[str]) -> str:
    """Renames + rewrites the issue, adds type/ai labels and a comment. Returns a short summary for the log."""
    previous = str(res.get("issue_body") or "")
    if RESOLVED_MARK in previous:  # a second publish of the same issue: keep the first "before" text only
        m = re.search(r"<details><summary>Description before the work</summary>\n\n(.*?)\n\n</details>", previous, re.S)
        previous = m.group(1) if m else ""
    body = (resolution_markdown(res, issue_num, pr_url, models)
            + f"\n<details><summary>Description before the work</summary>\n\n{previous.strip() or '_(empty)_'}\n\n</details>\n")
    labels = [l for l in [res.get("type_label")] + [f"ai/{_model_slug(m)}" for m in models] if l]
    try:
        existing = {str(l.get("name")) for l in (_gh_json(["label", "list", "--limit", "300", "--json", "name"], cwd) or [])}
    except Exception:  # noqa: BLE001
        existing = set()
    for lab in labels:
        if existing and lab not in existing:
            desc = f"Implemented by {lab[3:]} (agent team)" if lab.startswith("ai/") else "added by the agent team writer"
            run_raw(["gh", "label", "create", lab, "--color", "0EA5E9" if lab.startswith("ai/") else "%06x" % (hash(lab) & 0xFFFFFF),
                     "--description", desc], cwd=cwd, timeout=30)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(body)
        body_file = fh.name
    edit = ["gh", "issue", "edit", str(issue_num), "--title", resolution_title(res), "--body-file", body_file]
    if labels:
        edit += ["--add-label", ",".join(labels)]
    # Swap a wrong provisional type label (e.g. `bug` on what turned out to be a feature) for the right one.
    type_labels = {v for v in issue_categories(cwd).values() if v}
    try:
        current = {str(l.get("name")) for l in ((_gh_json(["issue", "view", str(issue_num), "--json", "labels"], cwd) or {}).get("labels") or [])}
    except Exception:  # noqa: BLE001
        current = set()
    wrong = sorted((current & type_labels) - {res.get("type_label")}) if res.get("type_label") else []
    if wrong:
        edit += ["--remove-label", ",".join(wrong)]
    code, _, err = run_raw(edit, cwd=cwd, timeout=60)
    os.unlink(body_file)
    if code != 0:
        return f"could not update the issue: {_one_line(err, 120)}"
    run_raw(["gh", "issue", "comment", str(issue_num), "--body",
             f"✍️ **Writer:** categorised the finished work as **[{res['category']}]** — {str(res.get('reason') or '').strip()}\n\n"
             f"The description now documents what was done (the previous text is kept at the bottom)."
             + (f" Pull request: {pr_url}" if pr_url else "")], cwd=cwd, timeout=60)
    return f"[{res['category']}] title, resolution body, labels {', '.join(labels) or '–'}"


def curate_issue(
    *, cwd: str, session_id: str, issue: dict, all_issues: list[dict], agents_rules: str, pool: "EndpointPool",
    tracker: "TeamTracker", label: str, live_dir: Path, lp: str, provider: str | None, thinking_level: str,
    hint: str = "",
    categorize: bool = False,
) -> dict:
    """Rewrites title/body into a clear structure (original kept in <details>), tags labels, optionally
    splits clearly separate problems into sub-issues and comments on important changes.
    Returns the issue dict the planners should use. Never fatal."""
    num = int(issue.get("number") or 0)
    try:
        data = _gh_json(["issue", "view", str(num), "--json", "title,body,labels,comments,url"], cwd) or {}
    except Exception as exc:  # noqa: BLE001
        log(f"curator: cannot read #{num}: {exc}")
        return issue
    body = str(data.get("body") or "")
    if CURATED_MARK in body and not load_team_config(cwd).get("curator_force"):
        tracker.set_slot("curator", label, "GitHub", f"#{num} already curated", "done", ctx_used=0, render=False)
        tracker.link(TeamTracker.HUB, "curator", f"#{num} is already curated", kind="assign")
        return {**issue, "title": data.get("title") or issue.get("title"), "body": body}
    try:
        repo_labels = [l["name"] for l in (_gh_json(["label", "list", "--limit", "200", "--json", "name"], cwd) or [])]
    except Exception:  # noqa: BLE001
        repo_labels = []
    comments = "\n".join(f"- {c.get('author', {}).get('login', '?')}: {_one_line(str(c.get('body', '')), 300)}"
                         for c in (data.get("comments") or [])[-8:])
    others = "\n".join(f"#{i.get('number')}: {i.get('title')}" for i in all_issues if int(i.get("number") or 0) != num)[:4000]
    prompt = f"""You are the CURATOR of a GitHub issue that an AI engineering team is about to work on.
Rewrite it so it is clear and actionable, WITHOUT losing or changing the author's intent or any information.

<ISSUE number="{num}">
Title: {data.get('title')}
Labels: {', '.join(l.get('name', '') for l in data.get('labels') or [])}
Body:
{body[:12000]}
Recent comments:
{comments or '(none)'}
</ISSUE>
{hint}
<EXISTING_LABELS>{', '.join(repo_labels) or '(none)'}</EXISTING_LABELS>
<OTHER_OPEN_ISSUES>
{others or '(none)'}
</OTHER_OPEN_ISSUES>
<REPOSITORY_RULES>
{agents_rules[:6000]}
</REPOSITORY_RULES>

Rules:
- Follow the repository rules for labels if they define any. Do NOT add a category prefix like [BUGFIX] to the
  title and remove none that exist: the Writer sets the category after the work, from what was actually changed.
- Body structure: ## Problem, ## Expected behaviour, ## Acceptance criteria (as "- [ ]" checklist),
  ## Scope (affected areas/files if known), ## Notes. Do not invent requirements; mark guesses as "(assumption)".
- Prefer existing labels; propose new ones only for type / priority / area.
- Split ONLY if the issue clearly contains several independent problems (max 3 new issues); the current issue
  keeps the main problem.
- duplicate_of: number of an open issue that is clearly the same, else null.

Answer with a short note, then {CURATOR_DELIM} and JSON:
{{"changed": true, "title": "...", "category": "BUGFIX|FEATURE|TWEAK|UI|PERFORMANCE|SECURITY|DOCS|REFACTOR|TESTS|CHORE (or the repository's own)", "body": "...", "labels_add": [], "labels_remove": [], "split": [{{"title": "...", "body": "..."}}],
  "duplicate_of": null, "important_changes": "one short paragraph for an issue comment, or empty"}}"""
    order = pool.order_for(([provider] if provider else []) + ["open_ai", "claude", "gemini", "opencode"])
    tracker.set_slot("curator", label, " / ".join(order[:2]) or "none", f"Curating #{num} on GitHub", "running",
                     ctx_used=estimate_tokens(prompt), ctx_max=200000)
    tracker.link(TeamTracker.HUB, "curator", f"Curate #{num} before planning", kind="assign")
    try:
        prov, answer, _ = pool.call_llm(
            preferred_order=order, prompt=prompt, thinking_level="low" if thinking_level != "high" else "medium",
            live_log_path=live_dir / f"{lp}curator.log",
            on_line=_make_live_callback(tracker=tracker, slot_key="curator", role_label=label, agent_label=order[0] if order else "",
                                        base_task=f"Curating #{num}", ctx_in=estimate_tokens(prompt), ctx_max=200000),
        )
        raw = answer.split(CURATOR_DELIM, 1)[1] if CURATOR_DELIM in answer else answer
        plan = next((c for c in _json_candidates(raw) if "title" in c or "changed" in c), {})
    except Exception as exc:  # noqa: BLE001 - grooming must never block the real work
        tracker.set_slot("curator", label, "", f"Skipped curation: {_one_line(exc, 80)}", "error", ctx_used=0)
        return issue
    if not plan.get("changed"):
        tracker.set_slot("curator", label, agent_label_fn(prov, pool.last_model), f"#{num} is already clear", "done", ctx_used=0)
        tracker.link("curator", "scout", f"#{num} needs no curation", kind="handoff")
        return issue

    changes: list[str] = []
    # Normal runs: no category before the work (the Writer sets it from the final diff). /groom: a provisional
    # category in brackets, which the Writer confirms or corrects when the work is done.
    new_title = strip_title_prefix(str(plan.get("title") or data.get("title") or ""))[:240] or strip_title_prefix(str(data.get("title") or ""))
    cat = str(plan.get("category") or "").strip().strip("[]").upper()
    if categorize and _CATEGORY_RE.match(cat):
        new_title = f"[{cat}] {new_title}"
        type_label = issue_categories(cwd).get(cat)
        if type_label and type_label not in [str(l) for l in plan.get("labels_add") or []]:
            plan["labels_add"] = [*(plan.get("labels_add") or []), type_label]
    new_body = (f"{CURATED_MARK}\n{str(plan.get('body') or '').strip()}\n\n<details><summary>Original description</summary>\n\n"
                f"{body.strip() or '_(empty)_'}\n\n</details>\n\n<sub>✏️ Curated by the agent team · {time.strftime('%Y-%m-%d %H:%M')}</sub>")
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
        fh.write(new_body)
        body_file = fh.name
    edit = ["issue", "edit", str(num), "--body-file", body_file]
    if new_title and new_title != data.get("title"):
        edit += ["--title", new_title]
        changes.append(f"title: “{data.get('title')}” → “{new_title}”")
    adds = [str(l).strip() for l in plan.get("labels_add") or [] if str(l).strip()][:6]
    for lab in adds:
        if lab not in repo_labels:
            run_raw(["gh", "label", "create", lab, "--color", "%06x" % (hash(lab) & 0xFFFFFF),
                     "--description", "added by the agent team curator"], cwd=cwd, timeout=30)
    if adds:
        edit += ["--add-label", ",".join(adds)]
        changes.append("labels +" + ", +".join(adds))
    removes = [str(l).strip() for l in plan.get("labels_remove") or [] if str(l).strip()][:6]
    if removes:
        edit += ["--remove-label", ",".join(removes)]
        changes.append("labels −" + ", −".join(removes))
    code, _, err = run_raw(["gh", *edit], cwd=cwd, timeout=60)
    os.unlink(body_file)
    if code != 0:
        tracker.set_slot("curator", label, "gh", f"Could not edit #{num}: {_one_line(err, 80)}", "error", ctx_used=0)
        return issue
    changes.insert(0, "rewrote the description into Problem / Expected / Acceptance criteria / Scope (original kept below it)")

    created: list[str] = []
    if load_team_config(cwd).get("curator_split", True) is not False:
        for part in (plan.get("split") or [])[:3]:
            if not isinstance(part, dict) or not part.get("title"):
                continue
            with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as fh:
                fh.write(f"{CURATED_MARK}\nSplit out of #{num} by the agent team curator.\n\n{part.get('body') or ''}")
                pf = fh.name
            c, url, _ = run_raw(["gh", "issue", "create", "--title", str(part["title"])[:250], "--body-file", pf,
                                 *(["--label", ",".join(adds)] if adds else [])], cwd=cwd, timeout=60)
            os.unlink(pf)
            if c == 0 and url.strip():
                child = url.strip().rsplit("/", 1)[-1]
                created.append(f"#{child}")
                try:  # real sub-issue link where the repo supports it
                    child_id = _gh_json(["api", f"repos/{{owner}}/{{repo}}/issues/{child}", "--jq", "{id: .id}"], cwd)["id"]
                    _gh_api_body("POST", f"repos/{{owner}}/{{repo}}/issues/{num}/sub_issues", {"sub_issue_id": child_id}, cwd)
                except Exception as exc:  # noqa: BLE001
                    log(f"sub-issue link #{num}->{child}: {exc}")
        if created:
            changes.append("split out " + ", ".join(created))
    dup = plan.get("duplicate_of")
    if isinstance(dup, int) and dup != num:
        changes.append(f"looks like a duplicate of #{dup} (not closed — please check)")
    note = str(plan.get("important_changes") or "").strip()
    comment = ("### ✏️ Curated by the agent team\n" + (note + "\n\n" if note else "")
               + "\n".join(f"- {c}" for c in changes)
               + "\n\n<sub>The original description is kept in the collapsed section of the issue body.</sub>")
    run_raw(["gh", "issue", "comment", str(num), "--body", comment], cwd=cwd, timeout=60)
    tracker.set_slot("curator", label, agent_label_fn(prov, pool.last_model),
                     f"Curated #{num}: " + "; ".join(c.split(":")[0] for c in changes[1:]) if len(changes) > 1 else f"Curated #{num}",
                     "done", ctx_used=0)
    tracker.link("curator", "scout", f"Curated #{num}" + (f" · {', '.join(created)} split out" if created else ""), kind="handoff")
    send_chunk(session_id, f"- ✏️ `#{num}` curated on GitHub: " + "; ".join(changes) + "\n")
    return {**issue, "title": new_title or issue.get("title"), "body": new_body,
            "labels": [*(issue.get("labels") or []), *adds]}


_STATUS_ICON = {"running": "🟢 working", "done": "✅ done", "fallback": "✅ done (fallback)", "error": "❌ error", "pending": "⏳ waiting"}
_PHASE_TEXT = {"1": "Planning", "2": "Planning", "3": "Reviewing the plan", "4": "Implementing",
               "5": "Reviewing the combined result", "6": "Publishing"}


class GitHubLiveStatus:
    """One comment per issue that the team keeps editing while it works (live view on GitHub)."""

    def __init__(self, cwd: str, issue_num: int, tracker: "TeamTracker", extra: dict) -> None:
        self.cwd, self.num, self.tracker, self.extra = cwd, issue_num, tracker, extra
        self.comment_id: int | None = None
        self.last_body = ""
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name=f"gh-live-{issue_num}")
        self.interval = float(load_team_config(cwd).get("github_live_interval", 20))

    def start(self) -> "GitHubLiveStatus":
        self._thread.start()
        return self

    def stop(self, final_note: str = "") -> None:
        self._stop.set()
        if final_note:
            self.extra["final"] = final_note
        self.flush()

    def _loop(self) -> None:
        self.flush()  # the comment appears as soon as the issue starts
        while not self._stop.wait(self.interval):
            self.flush()

    def render(self) -> str:
        t = self.tracker
        slots = list(t.slots.items())
        total, est = t.total_cost()
        phase = t.phase or ""
        phase_txt = _PHASE_TEXT.get(phase[:1], phase.split("-", 1)[-1].replace("-", " ").capitalize() or "Starting")
        rows = []
        for key, slot in slots:
            cost, c_est = t.slot_cost(key)
            rows.append(f"| {slot.role} | {slot.agent or '–'} | {_STATUS_ICON.get(slot.status, slot.status)} | "
                        f"{_one_line(slot.task, 90).replace('|', '/')} | {('≈' if c_est else '') + f'${cost:.2f}' if cost else '–'} |")
        lines = [
            LIVE_MARK,
            f"### 🤖 Agent team — live · {phase_txt}",
            f"<sub>Updated {time.strftime('%H:%M:%S')} · edited automatically while the team works"
            + (f" · total {'≈' if est else ''}${total:.2f}" if total else "") + "</sub>",
            "",
            "| Agent | Model | Status | Doing | Cost |",
            "|---|---|---|---|---|",
            *rows,
        ]
        subtasks = self.extra.get("subtasks") or []
        if subtasks:
            lines += ["", "**Subtasks**"]
            for st in subtasks:
                lines.append(f"- [{'x' if st.get('done') else ' '}] `{st['id']}` · {st.get('who', '')} · {st.get('what', '')}"
                             + (f" — `{st['commit'][:7]}`" if st.get("commit") else ""))
        if self.extra.get("review"):
            lines += ["", f"**Review:** {self.extra['review']}"]
        recent = list(t.links)[-6:]
        if recent:
            lines += ["", "<details><summary>Recent hand-offs</summary>", ""]
            lines += [f"- {l.get('from_label', l.get('from'))} → {l.get('to_label', l.get('to'))}: {_one_line(l.get('label', ''), 100)}" for l in recent]
            lines += ["", "</details>"]
        if self.extra.get("final"):
            lines += ["", f"**Result:** {self.extra['final']}"]
        return "\n".join(lines)

    def flush(self) -> None:
        try:
            body = self.render()
            if body == self.last_body:
                return
            if self.comment_id is None:
                found = _gh_json(["api", f"repos/{{owner}}/{{repo}}/issues/{self.num}/comments", "--paginate",
                                  "--jq", f'[.[] | select(.body | contains("{LIVE_MARK}")) | .id] | last'], self.cwd)
                if isinstance(found, int):
                    self.comment_id = found
            if self.comment_id is None:
                res = _gh_api_body("POST", f"repos/{{owner}}/{{repo}}/issues/{self.num}/comments", {"body": body}, self.cwd)
                self.comment_id = res.get("id")
            else:
                _gh_api_body("PATCH", f"repos/{{owner}}/{{repo}}/issues/comments/{self.comment_id}", {"body": body}, self.cwd)
            self.last_body = body
        except Exception as exc:  # noqa: BLE001 - the live view is a nice-to-have
            log(f"github live status #{self.num}: {exc}")


def revision_rounds_allowed(cwd: str) -> int:
    env = os.environ.get("ACP_REVISION_ROUNDS", "").strip()
    try:
        return max(0, int(env if env else load_team_config(cwd).get("max_revision_rounds", 2)))
    except (TypeError, ValueError):
        return 2


def prepare_review_checkout(
    cwd: str, tip: str, issue_num: int, initial_branch: str | None, session_id: str, cfg: dict,
) -> tuple[str, bool, Callable[[], None]]:
    """Where the reviewer works: the main checkout switched to the combined result (so the live site serves it)
    when that checkout is clean, else an isolated worktree. Returns (dir, is_live, release_fn)."""
    live_ok = os.environ.get("ACP_LIVE_REVIEW", "").strip().lower() not in ("0", "false", "no", "off") \
        and load_team_config(cwd).get("live_review", True) is not False
    restore_to = initial_branch if initial_branch and not initial_branch.startswith("agent/") else default_branch_name(cwd)
    if live_ok and restore_to and not git_changed_paths(cwd):
        if _LIVE_MOUNT_LOCK.held_by_other():
            send_chunk(session_id, f"- `#{issue_num}` review waits for the main checkout (another lane is testing live)…\n")
        _LIVE_MOUNT_LOCK.acquire_cancellable()
        if not git_changed_paths(cwd):
            with _GIT_LOCK:
                code, _, err = run_raw(["git", "checkout", "--detach", tip], cwd=cwd, timeout=60)
            if code == 0:
                def release_live() -> None:
                    if git_changed_paths(cwd):  # the reviewer must not edit; keep anything it did, recoverably
                        run_raw(["git", "stash", "push", "--include-untracked", "-m",
                                 f"acp-team: reviewer edits on #{issue_num} ({time.strftime('%H:%M')})"], cwd=cwd, timeout=60)
                    _release_live_mount(cwd, restore_to)
                return cwd, True, release_live
            log(f"live review checkout failed: {err}")
        _LIVE_MOUNT_LOCK.release_if_owner()
    wt = f"/tmp/{Path(cwd).name}-agent-issue-{issue_num}-review-{uuid.uuid4().hex[:6]}"
    with _GIT_LOCK:
        code, _, err = run_raw(["git", "worktree", "add", "--detach", wt, tip], cwd=cwd, timeout=60)
    if code != 0:
        log(f"review worktree failed ({err}); reviewing from the main checkout")
        return cwd, False, lambda: None
    try:
        prepare_workspace(str(Path(cwd).resolve()), wt, cfg)
    except Exception as exc:  # noqa: BLE001 - linking deps is best effort for a review copy
        log(f"review workspace prep: {exc}")

    def release_wt() -> None:
        with _GIT_LOCK:
            run_raw(["git", "worktree", "remove", "--force", wt], cwd=cwd, timeout=60)
    return wt, False, release_wt


def parallel_subtasks_enabled(cwd: str) -> bool:
    env = os.environ.get("ACP_PARALLEL_SUBTASKS", "").strip().lower()
    if env:
        return env not in ("0", "false", "no", "off")
    return load_team_config(cwd).get("parallel_subtasks", True) is not False


def plan_subtask_waves(subtasks: list[dict], parallel: bool) -> tuple[dict[str, list[str]], list[list[dict]]]:
    """Dependencies per subtask and the resulting waves (each wave runs in parallel).

    `depends_on` from the planner wins; otherwise tests, docs and live-mount checks wait for the earlier
    subtasks, everything else is independent. With parallel off every subtask depends on the previous one."""
    ids = [t["id"] for t in subtasks]
    deps: dict[str, list[str]] = {}

    def overlaps(a: dict, b: dict) -> bool:
        pa = [str(p).strip().strip("/") for p in a.get("allowed_paths") or [] if str(p).strip()]
        pb = [str(p).strip().strip("/") for p in b.get("allowed_paths") or [] if str(p).strip()]
        if not pa or not pb or "." in pa or "." in pb:
            return True  # unknown scope: never run side by side
        return any(_path_allowed(x, [y]) or _path_allowed(y, [x]) for x in pa for y in pb)

    for i, task in enumerate(subtasks):
        earlier = ids[:i]
        raw = task.get("depends_on")
        if not parallel:
            d = earlier[-1:]
        elif isinstance(raw, list):
            d = [str(x) for x in raw if str(x) in earlier]
        elif isinstance(raw, str) and raw.strip():
            d = [x.strip() for x in raw.split(",") if x.strip() in earlier]
        elif task.get("persona") in ("tester", "writer") or task.get("live_mount"):
            d = list(earlier)
        else:
            d = []
        # Safety net: subtasks that may touch the same files never run in parallel.
        d += [e for e, t in zip(earlier, subtasks[:i]) if e not in d and overlaps(task, t)]
        deps[task["id"]] = d
    level: dict[str, int] = {}
    for task in subtasks:
        level[task["id"]] = 1 + max((level[d] for d in deps[task["id"]]), default=-1)
    waves: list[list[dict]] = []
    for task in subtasks:
        while len(waves) <= level[task["id"]]:
            waves.append([])
        waves[level[task["id"]]].append(task)
    return deps, [w for w in waves if w]


def combine_commits(cwd: str, tip: str, shas: list[str | None], issue_num: int) -> str:
    """Stacks the commits of one wave onto `tip` (cherry-picks in a scratch worktree). A single commit
    that already sits on `tip` is used as is, so sequential subtasks behave exactly like before."""
    shas = [s for s in shas if s]
    if not shas:
        return tip
    _, parent, _ = run_raw(["git", "rev-parse", f"{shas[0]}^"], cwd=cwd, timeout=15)
    if len(shas) == 1 and parent.strip() == tip:
        return shas[0]
    wt = f"/tmp/{Path(cwd).name}-agent-issue-{issue_num}-combine-{uuid.uuid4().hex[:6]}"
    with _GIT_LOCK:
        code, _, err = run_raw(["git", "worktree", "add", "--detach", wt, tip], cwd=cwd, timeout=60)
    if code != 0:
        raise RuntimeError(f"Could not create a worktree to combine parallel subtasks: {err}")
    try:
        for sha in shas:
            code, out, err = run_raw(["git", "cherry-pick", "--allow-empty", "--keep-redundant-commits", sha], cwd=wt, timeout=120)
            if code != 0:
                _, conflicts, _ = run_raw(["git", "diff", "--name-only", "--diff-filter=U"], cwd=wt, timeout=30)
                run_raw(["git", "cherry-pick", "--abort"], cwd=wt, timeout=30)
                raise RuntimeError(
                    f"Parallel subtasks of #{issue_num} changed the same lines ({conflicts or 'unknown files'}); "
                    "their commits are saved. Give the later subtask `depends_on`, or set "
                    "`\"parallel_subtasks\": false` in .agent-team/config.json, then `/resume`.\n" + (err or out)
                )
        _, new_tip, _ = run_raw(["git", "rev-parse", "HEAD"], cwd=wt, timeout=15)
        return new_tip.strip()
    finally:
        with _GIT_LOCK:
            run_raw(["git", "worktree", "remove", "--force", wt], cwd=cwd, timeout=60)


_LIVE_STATUS: dict[int, "GitHubLiveStatus"] = {}


def execute_single_issue(*args, **kwargs) -> dict:
    """Runs one issue; keeps the GitHub live-status comment updated until it ends, however it ends."""
    issue_num = int(((kwargs.get("target_issue") or (args[2] if len(args) > 2 else {})) or {}).get("number", 0))
    try:
        outcome = _execute_single_issue_impl(*args, **kwargs)
    except RunOnBreak:
        _finish_live_status(issue_num, "☕ Paused for a break — everything so far is saved; the team continues later.")
        raise
    except RunCancelled:
        _finish_live_status(issue_num, "⏹ Stopped by the user. Saved subtasks are kept for `/resume`.")
        raise
    except Exception as exc:
        _finish_live_status(issue_num, f"❌ Failed: {_one_line(exc, 300)}")
        raise
    if outcome.get("pr_url"):
        note = f"✅ Approved — draft PR: {outcome['pr_url']}"
    elif outcome.get("approved"):
        note = "✅ Approved — no code changes were needed."
    else:
        note = "🔁 Needs revision — see the consensus comment / `.agent-team/03-consensus-issue-*.md`."
    _finish_live_status(issue_num, note)
    return outcome


def _finish_live_status(issue_num: int, note: str) -> None:
    live = _LIVE_STATUS.pop(issue_num, None)
    if live is not None:
        live.stop(note)


def _execute_single_issue_impl(
    session_id: str,
    cwd: str,
    target_issue: dict,
    all_issues: list[dict],
    agents_filename: str,
    agents_rules: str,
    catalog: dict,
    quota: dict,
    thinking_level: str,
    pool: EndpointPool,
    names: NameGenerator,
    created_worktrees: list[str],
    created_branches: list[str],
    user_prompt: str,
    zed_context: str,
    initial_branch: str | None = None,
    progress: dict | None = None,
    on_progress: Callable[[dict], None] | None = None,
    label_swap: bool = True,
    lane_provider: str | None = None,
    review_provider: str | None = None,
    compact: bool = False,
) -> dict:
    """
    Plans (or reuses a saved plan for) one issue, runs its subtasks as a chain of
    commits, reviews them and publishes. `progress`/`on_progress` persist the contract
    and every committed subtask so `/resume` can continue mid-issue.
    """
    team_dir = Path(cwd).resolve() / ".agent-team"
    live_dir = team_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    pressure = quota.get("pressure", evaluate_quota_pressure(quota))
    routing_policy = build_routing_policy_text(pressure)
    quota_mode = "TIGHT (>=80%)" if pressure.get("tight_quota") else "Normal (<80%)"

    scout_label = f"Scout {names.next_name()}"
    arbiter_label = f"Arbiter {names.next_name()}"
    consensus_label = f"Consensus {names.next_name()}"
    publisher_label = f"Publisher {names.next_name()}"

    issue_num = int(target_issue.get("number", 0))
    issue_title = target_issue.get("title", f"Issue #{issue_num}")
    lp = f"i{issue_num}--"  # per-issue prefix for live logs (parallel lanes must not share files)
    break_point(cwd)
    tracker = TeamTracker(
        session_id=session_id,
        cwd=cwd,
        issue_label=f"#{issue_num}",
        quota_mode=quota_mode,
        thinking_level=thinking_level,
        lane_key=str(issue_num),
        lane_meta={
            "issue_number": issue_num, "title": issue_title, "url": target_issue.get("url", ""),
            "provider": lane_provider, "reviewer": review_provider, "state": STATE_RUNNING, "started_at": _now_iso(),
            "log_prefix": lp,
        },
        compact=compact,
    )

    reuse = (
        progress
        if isinstance(progress, dict) and progress.get("issue") == issue_num and isinstance(progress.get("contract"), dict)
        else None
    )
    live_extra: dict = {}
    if issue_num > 0 and github_feature(cwd, "github_live_status", "ACP_GITHUB_LIVE"):
        _LIVE_STATUS[issue_num] = GitHubLiveStatus(cwd, issue_num, tracker, live_extra).start()
    if reuse is None and issue_num > 0 and github_feature(cwd, "curate_issues", "ACP_CURATE"):
        tracker.set_slot("scout", scout_label, "", "Waiting for the curator", "pending", ctx_used=0, render=False)
        target_issue = curate_issue(
            cwd=cwd, session_id=session_id, issue=target_issue, all_issues=all_issues, agents_rules=agents_rules,
            pool=pool, tracker=tracker, label=f"Curator {names.next_name()}", live_dir=live_dir, lp=lp,
            provider=lane_provider, thinking_level=thinking_level,
        )
        issue_title = target_issue.get("title", issue_title)

    # Where the work starts: the run's branch (never whatever HEAD shows while lanes run in parallel).
    base_ref = initial_branch if initial_branch and not initial_branch.startswith("agent/") else (default_branch_name(cwd) or "HEAD")
    _, head_sha, _ = run_raw(["git", "rev-parse", base_ref], cwd=cwd, timeout=10)
    head_sha = head_sha.strip()
    carry_report: dict | None = (reuse or {}).get("carry") if reuse is not None else None
    if reuse is None and reuse_previous_enabled(cwd):
        attempt = collect_previous_attempt(cwd, issue_num, head_sha)
        carry = build_carry_over(cwd, issue_num, head_sha, attempt) if attempt else None
        if attempt:
            prev_lines = [
                "PREVIOUS ATTEMPT ON THIS ISSUE (reuse it, do not start from zero):",
                ("Its changes are ALREADY APPLIED in every checkout as one carry-over commit:\n" + carry["diff_stat"][:4000])
                if carry else "Its code could not be carried over automatically (conflicts); see the review below.",
            ]
            if carry and carry["skipped"]:
                prev_lines.append("Not carried over (conflicts): " + "; ".join(carry["skipped"][:10]))
            if attempt.get("review"):
                prev_lines.append("Last review of that attempt:\n" + attempt["review"][:6000])
            prev_lines.append(
                "Plan only what is still missing or wrong (prefer small fix subtasks). If the carried-over work already "
                "satisfies the issue, plan ONE tester subtask that verifies it and may answer NO_CHANGES_NEEDED."
            )
            zed_context = (zed_context + "\n\n" if zed_context else "") + "\n".join(prev_lines)
        if carry:
            carry_report = {
                "worker_name": "Carry-over (earlier attempts)", "task_id": "carry-over", "difficulty": "easy",
                "live_mount": False, "executor": "git", "branch": carry["branch"], "commit": carry["tip"],
                "no_op": False, "worktree_path": None,
                "worker_summary": "Reused from earlier attempts:\n" + "\n".join(carry["applied"])
                                  + ("\nSkipped:\n" + "\n".join(carry["skipped"]) if carry["skipped"] else ""),
                "diff_stat": carry["diff_stat"], "diff_patch": carry["diff_patch"],
            }
            send_chunk(session_id, f"- ♻️ `#{issue_num}`: reusing an earlier attempt — {len(carry['applied'])} piece(s) carried over"
                                   + (f", {len(carry['skipped'])} skipped (conflicts)" if carry["skipped"] else "")
                                   + ". The scout plans only what is still missing.\n")
    if carry_report:
        tracker.personas["worker-carry-over"] = "integrator"
        tracker.set_slot("worker-carry-over", "Carry-over", "git", "Reused work from earlier attempts", "done",
                         ctx_used=0, ctx_max=1, render=False)
        tracker.link(TeamTracker.HUB, "worker-carry-over", "♻️ reuse the earlier attempt", kind="handoff")

    if reuse is not None:
        # Resumed issue: keep the locked contract instead of paying for a new negotiation.
        contract = reuse["contract"]
        issue_title = reuse.get("issue_title") or issue_title
        n_done = len(reuse.get("completed", {}))
        n_total = len(contract.get("subtasks", []))
        tracker.set_slot("scout", scout_label, "saved plan", f"Reused contract for #{issue_num}", "done", ctx_used=0, render=False)
        tracker.set_slot(
            "arbiter", arbiter_label, "saved plan",
            f"Reused locked contract ({n_done}/{n_total} subtasks already done)", "done", ctx_used=0,
        )
        tracker.link(TeamTracker.HUB, "scout", f"Resume #{issue_num}: reuse saved contract", kind="assign")
        tracker.link("scout", "arbiter", "Saved contract (no re-planning)", kind="handoff")
        send_chunk(session_id, f"- ♻️ Reusing the saved contract for #{issue_num}: {n_done}/{n_total} subtask(s) already done.\n")
    else:
        contract, issue_title = _negotiate_contract(
            session_id=session_id,
            cwd=cwd,
            team_dir=team_dir,
            live_dir=live_dir,
            target_issue=target_issue,
            all_issues=all_issues,
            issue_num=issue_num,
            issue_title=issue_title,
            agents_filename=agents_filename,
            agents_rules=agents_rules,
            catalog=catalog,
            quota=quota,
            thinking_level=thinking_level,
            pool=pool,
            tracker=tracker,
            routing_policy=routing_policy,
            scout_label=scout_label,
            arbiter_label=arbiter_label,
            user_prompt=user_prompt,
            zed_context=zed_context,
            lane_provider=lane_provider,
            review_provider=review_provider,
        )

    exec_order = pool.order_for(["open_ai", "opencode", "claude", "gemini"])
    subtasks = contract.get("subtasks", [])
    worker_names: dict[str, str] = {}

    # Saved progress from an earlier attempt: keep commits that still exist, in order.
    completed: dict[str, dict] = {}
    if reuse is not None:
        saved = reuse.get("completed", {}) if isinstance(reuse.get("completed"), dict) else {}
        for task in subtasks:
            info = saved.get(task["id"])
            if not isinstance(info, dict):
                break
            sha = info.get("commit")
            if sha and run_raw(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=cwd, timeout=10)[0] != 0:
                break  # commit gone (e.g. /clean): redo from here on
            completed[task["id"]] = info
    # Work of agents that were stopped by a quick pause (WIP commits + what they had done)
    paused_work: dict[str, dict] = {
        k: v for k, v in (((reuse or {}).get("paused") or {}) if isinstance((reuse or {}).get("paused"), dict) else {}).items()
        if isinstance(v, dict) and k not in completed
    }

    # Workers start on top of the carry-over (if any); the review and the PR cover everything since the base.
    review_base = str((reuse or {}).get("review_base") or (reuse or {}).get("base_commit") or head_sha)
    base_commit = str((reuse or {}).get("base_commit") or (carry_report["commit"] if carry_report else head_sha))

    persist_lock = threading.RLock()

    def persist_progress() -> None:
        try:
            refresh_live_extra()
        except NameError:
            pass
        if on_progress is not None:
            with persist_lock:  # parallel teammates finish at the same time
                on_progress({
                    "issue": issue_num,
                    "issue_title": issue_title,
                    "contract": contract,
                    "base_commit": base_commit,
                    "review_base": review_base,
                    "carry": carry_report,
                    "completed": dict(completed),
                    "paused": dict(paused_work),
                    "updated_at": _now_iso(),
                })

    persist_progress()

    for idx_t, task in enumerate(subtasks):
        task_id = task["id"]
        persona = task.get("persona") or infer_persona(task)
        tracker.personas[f"worker-{task_id}"] = persona
        worker_label = f"{persona_title(persona)} {names.next_name()}"
        if task_id in completed and completed[task_id].get("worker_name"):
            worker_label = str(completed[task_id]["worker_name"])
        worker_names[task_id] = worker_label
        slot_key = f"worker-{task_id}"
        branch = f"agent/issue-{issue_num}-{task_id}"
        if task_id in completed:
            info = completed[task_id]
            done_note = "no changes needed" if info.get("no_op") else f"commit `{str(info.get('commit'))[:8]}`"
            tracker.set_slot(
                slot_key, info.get("worker_name") or worker_label, str(info.get("executor") or "saved"),
                f"Reused from previous attempt ({done_note})", "done", ctx_used=0, ctx_max=128000, render=False,
            )
            continue
        is_live_mount = bool(task.get("live_mount", False))
        env_tag = "main-checkout [live_mount]" if is_live_mount else f"worktree `{branch}`"
        chosen_model = task.get("model") if task.get("model") not in (None, "", "none") else None
        assigned_provider = exec_order[idx_t % len(exec_order)] if exec_order else "none"
        if local_eligible(cwd, task) and pool.endpoints.get("local") and pool.endpoints["local"].available:
            assigned_provider = "local"
        planned_agent_label = (
            f"opencode ({chosen_model})"
            if assigned_provider == "opencode" and chosen_model
            else assigned_provider
        )
        tracker.set_slot(
            slot_key,
            worker_label,
            planned_agent_label,
            f"Queued `{task_id}` on {env_tag} ({task.get('difficulty', 'medium')})",
            "pending",
            ctx_used=0,
            ctx_max=128000,
            render=False,
        )
    tracker.render_board()

    # --- Phase 4: Execute subtasks in waves (parallel where independent, chained where dependent) ---
    tracker.set_phase("4-execute-workers")
    worker_reports: list[dict] = [carry_report] if carry_report else []
    repo_root = str(Path(cwd).resolve())

    def refresh_live_extra() -> None:
        live_extra["subtasks"] = [
            {"id": t["id"], "who": worker_names.get(t["id"], ""), "what": _one_line(t.get("instructions", ""), 90),
             "done": t["id"] in completed, "commit": (completed.get(t["id"]) or {}).get("commit")}
            for t in subtasks
        ]

    refresh_live_extra()

    progress_lock = threading.RLock()
    deps_by_id, waves = plan_subtask_waves(subtasks, parallel_subtasks_enabled(cwd))

    def saved_report(task: dict) -> dict:
        task_id = task["id"]
        worker_label = worker_names[task_id]
        branch = f"agent/issue-{issue_num}-{task_id}"
        info = completed[task_id]
        sha = info.get("commit")
        return {
            "worker_name": info.get("worker_name") or worker_label,
            "task_id": task_id,
            "difficulty": task.get("difficulty", "medium"),
            "live_mount": bool(info.get("live_mount")),
            "executor": info.get("executor"),
            "branch": info.get("branch") or branch,
            "commit": sha,
            "no_op": bool(info.get("no_op")),
            "worktree_path": None,
            "worker_summary": info.get("worker_summary", ""),
            "diff_stat": run_cmd(["git", "show", "--stat", sha], cwd=cwd) if sha else "(no changes needed)",
            "diff_patch": run_cmd(["git", "show", sha], cwd=cwd)[:5000] if sha else "",
        }


    def run_subtask(idx_t: int, task: dict, start_tip: str, pos: int, wave_size: int, prior_done: list[str]) -> dict:
        task_id = task["id"]
        worker_label = worker_names[task_id]
        slot_key = f"worker-{task_id}"
        branch = f"agent/issue-{issue_num}-{task_id}"
        deps = deps_by_id.get(task_id, [])
        break_point(cwd)  # safe point: earlier subtasks are committed and saved
        is_live_mount = bool(task.get("live_mount", False))
        downgrade_note = ""
        if is_live_mount:
            if _LIVE_MOUNT_LOCK.held_by_other():
                send_chunk(session_id, f"- `#{issue_num}` `{task_id}` waits for the main checkout (another lane is testing live)…\n")
            _LIVE_MOUNT_LOCK.acquire_cancellable()
        if is_live_mount and git_changed_paths(cwd):
            _LIVE_MOUNT_LOCK.release_if_owner()
            # Never mix the user's uncommitted work into an agent commit.
            is_live_mount = False
            downgrade_note = " (live_mount skipped: main checkout has uncommitted changes)"
            send_chunk(session_id, f"- `{task_id}` asked for live_mount, but your main checkout has uncommitted changes, so it runs in an isolated worktree instead.\n")
        if not is_live_mount:
            with _GIT_LOCK:
                keep_now = {
                    str(v.get("branch"))
                    for p in list((progress or {}).get("completed") and [progress] or [])
                    for v in (p.get("completed") or {}).values()
                    if isinstance(v, dict) and v.get("commit") and v.get("branch")
                }
                branch = _unique_branch_name(repo_root, branch, keep_now, uuid.uuid4().hex[:6])
        wt_dir = repo_root if is_live_mount else f"/tmp/{Path(cwd).name}-{branch.replace('/', '-')}"
        created_branches.append(branch)
        if not is_live_mount:
            created_worktrees.append(wt_dir)

        chosen_model = task.get("model") if task.get("model") not in (None, "", "none") else None
        base_order = ([lane_provider] + [p for p in exec_order if p != lane_provider]
                      if lane_provider and lane_provider in exec_order else list(exec_order))
        # Parallel teammates spread over providers (quota!); sequential ones rotate as before.
        shift = ((pos if lane_provider else idx_t) % len(base_order)) if base_order else 0
        rotated_order = base_order[shift:] + base_order[:shift]
        if local_eligible(cwd, task) and pool.endpoints.get("local") and pool.endpoints["local"].available:
            rotated_order = ["local"] + [p for p in rotated_order if p != "local"]  # free local model first
        primary_provider = rotated_order[0] if rotated_order else "none"
        planned_agent_label = (
            f"opencode ({chosen_model})"
            if primary_provider == "opencode" and chosen_model
            else primary_provider
        )

        if is_live_mount:
            mount_note = (
                "LIVE MOUNT MODE: You are working directly on a branch in the main repository checkout "
                "so Docker/WordPress can test changes live."
            )
        else:
            mount_note = (
                f"WORKTREE MODE: You are working in an isolated git worktree at {wt_dir}. "
                f"Use paths relative to it. Do NOT edit files under {repo_root}: that is a different checkout."
            )
        env_report = environment_report(repo_root)
        chain_note = (
            f"Changes from the earlier subtasks {prior_done} are already committed in this checkout; build on them."
            if prior_done else ""
        )
        if wave_size > 1:
            chain_note += (f"\nOther teammates work IN PARALLEL on {wave_size - 1} other subtask(s) of this issue in separate "
                           "checkouts. Stay strictly inside your allowed paths so the results combine cleanly.")

        verify_note = "" if is_live_mount else (
            "VERIFICATION: you work in an isolated copy; the live site (e.g. WordPress) serves the main checkout, so it "
            "does NOT show your changes. Do not try to verify in the live site. Run static checks and tests in your "
            "copy instead. After all subtasks, the reviewer checks the combined result on the live site."
        )
        register_worker_spot(cwd, wt_dir, tracker, slot_key, task, issue_num)
        brief_block = briefing_prompt_block(cwd, str(task_id))
        worker_prompt = f"""Execute this assigned subtask in your current working directory ({wt_dir}).
{mount_note}
{verify_note}
{chain_note}
{env_report}
MANDATORY REPOSITORY RULES ({agents_filename}):
{agents_rules}

{thinking_guidance(thinking_level)}

YOUR ROLE: {persona_title(task.get("persona"))}. {PERSONAS.get(task.get("persona") or DEFAULT_PERSONA, PERSONAS[DEFAULT_PERSONA])["brief"]}

SUBTASK CONTRACT:
- Assignee: {worker_label}
- Task ID: {task_id}
- Difficulty: {task.get('difficulty', 'medium')}
- Live Mount: {is_live_mount}
- Instructions: {task['instructions']}
- Allowed Paths (ONLY edit inside these paths): {json.dumps(task.get('allowed_paths', []))}
- Acceptance Criteria: {task['acceptance_criteria']}

{brief_block}
{briefing_file_note(wt_dir)}

Make the required code/file edits directly in {wt_dir} and summarize what changed.
If, after inspecting the code, this subtask genuinely needs no file changes (already implemented,
or verification only), do not invent edits: end your reply with the line
`{NO_CHANGES_MARKER}: <one-sentence reason>`."""

        worker_log = live_dir / f"{lp}{slot_key}.log"
        worker_task_base = (
            f"Live main checkout `{branch}` ({task.get('difficulty', 'medium')})"
            if is_live_mount
            else f"Worktree `{branch}` ({task.get('difficulty', 'medium')}){downgrade_note}"
        )
        w_ctx_in = estimate_tokens(worker_prompt)
        tracker.set_slot(
            slot_key,
            worker_label,
            planned_agent_label,
            worker_task_base,
            "running",
            ctx_used=w_ctx_in,
            ctx_max=128000,
        )
        tracker.link(
            "arbiter", slot_key,
            f"{task_id} · {persona_title(task.get('persona')).lower()} · {task.get('difficulty', 'medium')} · "
            f"{len(task.get('allowed_paths', []))} path(s)",
            kind="assign",
        )
        for prev_task in deps:
            prev = completed.get(prev_task)
            if not prev:
                continue
            tracker.link(
                f"worker-{prev_task}", slot_key,
                (f"Build on my commit {str(prev.get('commit'))[:7]}" if prev.get("commit")
                 else f"{prev_task} needed no changes, carry on from here"),
                kind="handoff",
            )

        linked: list[str] = []
        if is_live_mount:
            with _GIT_LOCK:
                _free_branch(cwd, branch)  # a leftover worktree may still hold this branch
                run_cmd(["git", "checkout", "-B", branch, start_tip], cwd=cwd)
        else:
            with _GIT_LOCK:
                _add_worktree_safely(cwd, branch, wt_dir, start_tip)
            reset_live_log(worker_log)
            linked = prepare_workspace(repo_root, wt_dir, load_team_config(cwd), worker_log)

        # After a quick pause: bring back this agent's unfinished changes and tell it what it had done.
        was_paused = paused_work.get(task_id)
        if was_paused:
            restored = False
            wip = str(was_paused.get("wip") or "")
            if wip and run_raw(["git", "cat-file", "-e", f"{wip}^{{commit}}"], cwd=cwd, timeout=10)[0] == 0:
                code_cp, _, _ = run_raw(["git", "cherry-pick", "--no-commit", wip], cwd=wt_dir, timeout=60)
                if code_cp == 0:
                    run_raw(["git", "reset", "-q"], cwd=wt_dir, timeout=30)  # keep the changes, unstaged
                    restored = True
                else:
                    run_raw(["git", "cherry-pick", "--abort"], cwd=wt_dir, timeout=30)
                    run_raw(["git", "reset", "--hard", "-q", start_tip], cwd=wt_dir, timeout=30)
            worker_prompt += (
                "\n\nRESUMING AFTER A PAUSE: this subtask was already in progress when the team paused.\n"
                + ("Its unfinished changes are restored in this checkout (see `git status` / `git diff`): continue from "
                   "there, keep what is good, do NOT start over.\n" if restored else
                   "Its changes could not be restored, so redo them — but use what was learned:\n")
                + "What had been done before the pause:\n" + str(was_paused.get("summary") or "(no notes)")[:3000]
            )
            tracker.link("zed", slot_key, f"☕→▶ resume {task_id}" + (" with saved work" if restored else ""), kind="handoff")
            send_chunk(session_id, f"- `#{issue_num}` {worker_label} resumes `{task_id}`"
                                   + (" with its saved unfinished work.\n" if restored else " (saved changes did not apply; redoing).\n"))

        # Spawn replacement workers with another model/provider when quota is hit or a worker fails
        tried: list[str] = []
        retry_note = ""
        no_op: str | None = None
        rescued: list[str] = []
        stray_main_edits: list[str] = []
        exec_provider, worker_output, used_fb = "none", "", False
        active_slot_key = slot_key
        active_worker_label = worker_label
        spawn_idx = 0
        max_attempts = max(2, len(rotated_order) + 1)

        def _healthy_fallback_providers(excluded: list[str]) -> list[str]:
            usage_snap = load_provider_usage(cwd, _normalize_providers(pool.active_providers))
            provs_meta = (usage_snap.get("providers") if isinstance(usage_snap, dict) else {}) or {}
            guard = (quota_guard(cwd) or 1.0) * 100.0
            cands: list[str] = []
            for p in pool.order_for(rotated_order):
                if p in excluded or p == "local":
                    continue
                st = pool.endpoints.get(p)
                if not st or not st.available:
                    continue
                p_info = provs_meta.get(p) if isinstance(provs_meta.get(p), dict) else {}
                pct_5h = float(p_info.get("pct_5h") or 0.0)
                pct_7d = float(p_info.get("pct_7d") or 0.0)
                if not p_info.get("quota_blocked") and pct_5h < guard and pct_7d < guard:
                    cands.append(p)
            return cands

        for attempt in range(1, max_attempts + 1):
            avail_fallbacks = _healthy_fallback_providers(tried)
            order = avail_fallbacks or [p for p in rotated_order if p not in tried] or rotated_order
            current_agent_label = (
                f"opencode ({chosen_model})"
                if order and order[0] == "opencode" and chosen_model
                else (order[0] if order else planned_agent_label)
            )
            main_before = git_changed_paths(cwd) if not is_live_mount else {}
            if attempt == 1 and order and order[0] == "local" and local_mode(cwd) == "tandem":
                ok, summary, mentor = run_tandem(cwd=cwd, wt=wt_dir, task=task, pool=pool, tracker=tracker, slot_key=active_slot_key,
                                                 label=active_worker_label, live_log=worker_log, thinking_level=thinking_level)
                if ok:
                    exec_provider, worker_output, used_fb = "local", f"{summary}\nSUMMARY: {summary}", False
                    tried.append("local")
                    tandem_done = True
                else:
                    tried.append("local")
                    order = [p for p in order if p != "local"] or order
                    tandem_done = False
            else:
                tandem_done = False
            try:
                if tandem_done:
                    raise _TandemDone()
                exec_provider, worker_output, used_fb = pool.call_llm(
                    fresh_log=attempt == 1 and is_live_mount,
                    preferred_order=order,
                    opencode_model=chosen_model if order and order[0] == "opencode" else None,
                    prompt=worker_prompt + retry_note,
                    workdir=wt_dir,
                    thinking_level=thinking_level,
                    live_log_path=worker_log,
                    on_line=_make_live_callback(
                        tracker=tracker,
                        slot_key=active_slot_key,
                        role_label=active_worker_label,
                        agent_label=current_agent_label,
                        base_task=worker_task_base + (f" · sub #{spawn_idx}" if spawn_idx > 0 else (" · retry" if attempt > 1 else "")),
                        ctx_in=w_ctx_in,
                        ctx_max=128000,
                    ),
                )
            except _TandemDone:
                pass
            except RunOnBreak:
                # Quick pause: keep this agent's unfinished work (a WIP commit on its branch) and its notes.
                info = save_paused_work(cwd, wt_dir, branch, start_tip, linked, worker_log, is_live_mount)
                info.update(label=active_worker_label, provider=current_agent_label, at=_now_iso())
                paused_work[task_id] = info
                persist_progress()
                tracker.set_slot(active_slot_key, active_worker_label, current_agent_label,
                                 "☕ paused · work saved" + (f" ({info.get('files', 0)} file(s))" if info.get("wip") else ""),
                                 "pending", ctx_used=w_ctx_in, ctx_max=128000)
                raise
            except Exception as call_exc:
                prev_slot = active_slot_key
                prev_label = active_worker_label
                failed_prov = order[0] if order else "none"
                if failed_prov not in tried:
                    tried.append(failed_prov)
                next_fallbacks = _healthy_fallback_providers(tried)
                if next_fallbacks:
                    spawn_idx += 1
                    sub_key = f"{slot_key}-sub{spawn_idx}"
                    sub_label = f"{persona_title(persona)} {names.next_name()}"
                    next_prov = next_fallbacks[0]
                    next_agent_lbl = f"opencode ({chosen_model})" if next_prov == "opencode" and chosen_model else next_prov
                    tracker.personas[sub_key] = persona
                    tracker.set_slot(
                        prev_slot, prev_label, current_agent_label,
                        f"Quota/token limit on `{failed_prov}` → spawned {sub_label}", "fallback",
                        ctx_used=w_ctx_in, ctx_max=128000, render=False,
                    )
                    tracker.set_slot(
                        sub_key, sub_label, next_agent_lbl,
                        f"Taking over `{task_id}` on `{branch}` ({next_prov})", "running",
                        ctx_used=w_ctx_in, ctx_max=128000,
                    )
                    tracker.link(prev_slot, sub_key, f"Token/quota limit → {next_prov} takes over", kind="fallback")
                    send_chunk(
                        session_id,
                        f"- 🔄 `{prev_label}` (`{failed_prov}`) hit token/quota limit on `{task_id}`; "
                        f"spawned **{sub_label}** (`{next_prov}`) to continue on `{branch}`.\n",
                    )
                    active_slot_key = sub_key
                    active_worker_label = sub_label
                    retry_note += (
                        f"\n\nNOTE: Previous worker {prev_label} ({failed_prov}) hit a token/quota limit or error "
                        f"({_one_line(call_exc, 160)}). Inspect `git status` / `git diff` in {wt_dir} and continue "
                        f"completing `{task_id}` cleanly."
                    )
                    continue
                tracker.set_slot(
                    prev_slot, prev_label, current_agent_label, f"Failed on `{branch}`", "error",
                    ctx_used=w_ctx_in, ctx_max=128000,
                )
                tracker.link(prev_slot, "arbiter", f"{task_id} failed", kind="error")
                raise
            if not tandem_done:
                tried.append(exec_provider)

            absorbed = absorb_worker_commits(wt_dir, start_tip, branch)
            if absorbed:
                tracker.link(slot_key, "arbiter", f"{task_id}: folded {absorbed} self-made commit(s) into the agent commit", kind="fallback")
                send_chunk(session_id, f"- {worker_label} committed {absorbed} time(s) by itself; folded into one agent commit on `{branch}`.\n")
            has_changes = bool(changed_paths_excluding(wt_dir, linked))
            # Another lane testing live in the main checkout makes "stray" main edits ambiguous: don't move them.
            if not has_changes and not is_live_mount and not _LIVE_MOUNT_LOCK.held_by_other():
                rescued, stray_main_edits = rescue_misplaced_edits(
                    cwd, wt_dir, main_before, task.get("allowed_paths", []),
                )
                if rescued:
                    has_changes = True
                    tracker.link(slot_key, "arbiter", f"{task_id}: edits moved from main checkout", kind="fallback")
                    send_chunk(
                        session_id,
                        f"- {worker_label} ({exec_provider}) edited the main checkout instead of its worktree; "
                        f"moved {len(rescued)} file(s) into `{branch}` and restored your checkout: "
                        + ", ".join(f"`{p}`" for p in rescued[:8]) + "\n",
                    )
            if has_changes:
                paused_work.pop(task_id, None)
                break
            no_op = no_changes_reason(worker_output)
            if no_op:
                break
            if attempt == 1 and len(rotated_order) > 0:
                tracker.link(slot_key, "arbiter", f"{task_id}: no edits by {exec_provider} → retrying", kind="fallback")
                retry_note = (
                    f"\n\nIMPORTANT: A previous attempt by {exec_provider} finished WITHOUT changing any file in "
                    f"{wt_dir}. Its final output was:\n<PREVIOUS_ATTEMPT>\n{_output_tail(worker_output, 1500)}\n"
                    f"</PREVIOUS_ATTEMPT>\nMake the required edits now, inside {wt_dir}. If the subtask truly "
                    f"needs no changes, end with `{NO_CHANGES_MARKER}: <reason>`."
                )

        w_ctx_total = w_ctx_in + estimate_tokens(worker_output)
        used_label = agent_label(exec_provider, pool.last_model)

        if no_op is not None:
            tracker.set_slot(
                active_slot_key, active_worker_label, used_label, f"No changes needed: {no_op}", "done",
                ctx_used=w_ctx_total, ctx_max=128000,
            )
            tracker.link(active_slot_key, "consensus", f"{task_id}: no changes needed", kind="handoff")
            _release_live_mount(cwd, initial_branch)
            completed[task_id] = {
                "commit": None, "no_op": True, "reason": no_op, "branch": branch, "executor": used_label,
                "worker_name": worker_label, "worker_summary": _output_tail(worker_output, 4000), "live_mount": is_live_mount,
            }
            persist_progress()
            return {
                "worker_name": worker_label,
                "task_id": task_id,
                "difficulty": task.get("difficulty", "medium"),
                "live_mount": is_live_mount,
                "executor": used_label,
                "branch": branch,
                "commit": None,
                "no_op": True,
                "worktree_path": None if is_live_mount else wt_dir,
                "worker_summary": worker_output,
                "diff_stat": f"(no changes needed: {no_op})",
                "diff_patch": "",
            }

        if not changed_paths_excluding(wt_dir, linked):
            tracker.set_slot(
                slot_key, worker_label, used_label, f"No file edits produced for `{task_id}` after {len(tried)} attempt(s)",
                "error", ctx_used=w_ctx_total, ctx_max=128000,
            )
            tracker.link(slot_key, "arbiter", f"{task_id}: no file edits", kind="error")
            stray = (
                f"\nFiles that changed in your main checkout while it ran (left untouched): "
                + ", ".join(f"`{p}`" for p in stray_main_edits[:10])
                if stray_main_edits else ""
            )
            raise RuntimeError(
                f"{worker_label} finished `{task_id}` with zero file changes after {len(tried)} attempt(s) "
                f"({', '.join(tried)}) and did not report `{NO_CHANGES_MARKER}`. Checked: "
                f"{'main checkout' if is_live_mount else 'worktree ' + wt_dir} (uncommitted changes and new commits)"
                f"{'' if is_live_mount else ' and the main checkout'}. Earlier subtasks are saved; "
                f"`/resume` continues from `{task_id}`.{stray}\nLast worker output:\n{_output_tail(worker_output)}"
            )

        # capture_output: a child writing to our stdout would corrupt the JSON-RPC stream.
        stage_all_except(wt_dir, linked)
        commit_msg = agent_commit_message(task, issue_num, issue_title, worker_label, used_label)
        cp = subprocess.run(["git", "commit", "-m", commit_msg], cwd=wt_dir, capture_output=True, text=True)
        if cp.returncode != 0:
            # Usually a project pre-commit hook. This is an intermediate agent commit (the reviewer runs
            # the checks), so don't throw the finished work away over it: retry without hooks, say so.
            log(f"worker commit failed ({_one_line(cp.stderr or cp.stdout, 200)}); retrying with --no-verify")
            append_live_event(worker_log, {"kind": "status", "ts": time.time(),
                                           "text": "git commit hook failed; committed with --no-verify: "
                                                   + _one_line(cp.stderr or cp.stdout, 200)})
            cp = subprocess.run(["git", "commit", "--no-verify", "-m", commit_msg], cwd=wt_dir,
                                capture_output=True, text=True)
            if cp.returncode != 0:
                raise RuntimeError(f"git commit failed in {wt_dir} (exit {cp.returncode}): "
                                   f"{_one_line(cp.stderr or cp.stdout, 400)}")
        commit_sha = run_cmd(["git", "rev-parse", "HEAD"], cwd=wt_dir)
        diff_stat = run_cmd(["git", "show", "--stat", "HEAD"], cwd=wt_dir)
        diff_patch = run_cmd(["git", "show", "HEAD"], cwd=wt_dir)
        if is_live_mount:
            _release_live_mount(cwd, initial_branch)

        tracker.set_slot(
            active_slot_key,
            active_worker_label,
            used_label,
            f"Committed `{task_id}` on `{branch}` ({commit_sha[:8]})" + (" · rescued from main checkout" if rescued else ""),
            "fallback" if (used_fb or len(tried) > 1 or rescued or spawn_idx > 0) else "done",
            ctx_used=w_ctx_total,
            ctx_max=128000,
        )
        files_changed = next((ln.strip() for ln in diff_stat.splitlines() if "changed" in ln), "committed")
        tracker.link(active_slot_key, "arbiter", f"Done with {task_id}: {files_changed}", kind="handoff")
        completed[task_id] = {
            "commit": commit_sha, "no_op": False, "branch": branch, "executor": used_label,
            "worker_name": worker_label, "worker_summary": _output_tail(worker_output, 4000), "live_mount": is_live_mount,
        }
        persist_progress()

        return {
            "worker_name": worker_label,
            "task_id": task_id,
            "difficulty": task.get("difficulty", "medium"),
            "live_mount": is_live_mount,
            "executor": used_label,
            "branch": branch,
            "commit": commit_sha,
            "no_op": False,
            "worktree_path": wt_dir,
            "worker_summary": worker_output,
            "diff_stat": diff_stat,
            "diff_patch": diff_patch[:5000],
        }

    # Waves: independent subtasks run side by side (own worktree + provider each); their commits are
    # combined, and dependent subtasks (tests, docs, `depends_on`) start from the combined result.
    def run_waves(wave_list: list[list[dict]], tip: str, done_ids: list[str], all_tasks: list[dict]) -> str:
      for wave in wave_list:
        reports: dict[str, dict] = {}
        todo = []
        for t in wave:
            if t["id"] in completed:
                reports[t["id"]] = saved_report(t)
            else:
                todo.append(t)
        if len(todo) > 1:
            names_line = ", ".join(f"**{worker_names[t['id']]}** (`{t['id']}`)" for t in todo)
            send_chunk(session_id, f"- ⚡ `#{issue_num}`: {len(todo)} subtasks run **in parallel**: {names_line}\n")
            errors: list[BaseException] = []
            with ThreadPoolExecutor(max_workers=len(todo), thread_name_prefix=f"i{issue_num}-w") as wave_pool:
                futures = {
                    wave_pool.submit(run_subtask, all_tasks.index(t), t, tip, pos, len(todo), list(done_ids)): t
                    for pos, t in enumerate(todo)
                }
                for fut, t in futures.items():
                    try:
                        reports[t["id"]] = fut.result()
                    except BaseException as exc:  # noqa: BLE001 - re-raised below after all teammates stop
                        errors.append(exc)
            if errors:
                raise next((e for e in errors if not isinstance(e, RunCancelled)), errors[0])
        elif todo:
            t = todo[0]
            reports[t["id"]] = run_subtask(all_tasks.index(t), t, tip, 0, 1, list(done_ids))
        for t in wave:
            worker_reports.append(reports[t["id"]])
        tip = combine_commits(cwd, tip, [reports[t["id"]].get("commit") for t in wave], issue_num)
        done_ids += [t["id"] for t in wave]
      return tip

    tip = run_waves(waves, base_commit, [], subtasks)

    # --- Phase 5: Consensus Review on the COMBINED result, with revision rounds ---
    max_rounds = revision_rounds_allowed(cwd)
    review_round = 0
    previous_review = ""
    task_ids = [t["id"] for t in subtasks]
    consensus_path = team_dir / f"03-consensus-issue-{issue_num}.md"
    linked_reports: set[str] = set()
    while True:
        break_point(cwd)
        tracker.set_phase("5-consensus")
        if tip != review_base:
            integrated_stat = run_cmd(["git", "diff", "--stat", review_base, tip], cwd=cwd)
            integrated_patch = run_cmd(["git", "diff", review_base, tip], cwd=cwd)
        else:
            integrated_stat, integrated_patch = "(no file changes)", ""
        if len(integrated_patch) > 60000:
            integrated_patch = integrated_patch[:60000] + "\n… (diff truncated; inspect the files in your working directory)"
        review_dir, live_review, release_review = prepare_review_checkout(
            cwd, tip, issue_num, initial_branch, session_id, load_team_config(cwd),
        )
        location_note = (
            f"Your working directory is the MAIN CHECKOUT, temporarily switched to the COMBINED result of all subtasks "
            f"(commit {tip[:10]}). The live site (e.g. WordPress) serves exactly this code right now, so verify the "
            "behaviour there yourself (browser / Playwright, tests, linters)."
            if live_review else
            f"Your working directory is an isolated copy of the COMBINED result of all subtasks (commit {tip[:10]}). "
            "The live site does NOT show it (the main checkout holds the user's own uncommitted work), so verify with "
            "tests, static checks and headless rendering; checks that only the live site could do are follow-ups, not blockers."
        )
        round_note = "" if not previous_review else (
            f"This is review round {review_round + 1}. The previous review found the blocking problems below and the "
            "team has fixed them in new commits. Check that each one is really fixed and that nothing else broke.\n"
            f"<PREVIOUS_REVIEW>\n{previous_review[:12000]}\n</PREVIOUS_REVIEW>\n"
        )
        slim_reports = [
            {k: (v[:3000] if isinstance(v, str) else v) for k, v in r.items() if k not in ("diff_patch", "worktree_path")}
            for r in worker_reports
        ]
        review_prompt = f"""You are the final reviewer for issue #{issue_num}: {issue_title}
{location_note}
Do NOT edit files, commit or switch branches: review only and leave the checkout as it is.
{round_note}
<AGENTS_MD>
{agents_rules}
</AGENTS_MD>

{thinking_guidance(thinking_level)}

{briefing_prompt_block(cwd) and ("<LIVE_BRIEFINGS>" + chr(10) + briefing_prompt_block(cwd) + chr(10) + "Check that the work respects these briefings (they are newer than the contract)." + chr(10) + "</LIVE_BRIEFINGS>")}

<CONTRACT>
{json.dumps(contract, indent=2)}
</CONTRACT>

<WORKER_REPORTS>
{json.dumps(slim_reports, indent=2)}
</WORKER_REPORTS>

<INTEGRATED_DIFF_STAT base="{review_base[:10]}" combined="{tip[:10]}">
{integrated_stat}
</INTEGRATED_DIFF_STAT>

<INTEGRATED_DIFF>
{integrated_patch}
</INTEGRATED_DIFF>

<ENDPOINT_STATUS>
{json.dumps(pool.status_summary(), indent=2)}
</ENDPOINT_STATUS>

HOW TO DECIDE
- NEEDS_REVISION only for blocking problems in the delivered code itself: bugs, failing tests or checks,
  acceptance criteria you verified are NOT met, regressions, security problems. Verify claims yourself
  (run the tests/checks) instead of trusting or distrusting the worker reports.
- NEVER blocking (mention under Next Steps at most): branch names, commit message format, trailers, labels,
  project board, issue/PR workflow (the publisher handles these after approval); which provider/model ran a
  subtask (fallbacks are expected); checks the environment does not let you run; version/changelog
  conventions unless the acceptance criteria require them.
- Minor polish that breaks nothing: APPROVED, with notes.

Produce Markdown with these exact headings:
## Verdict
APPROVED or NEEDS_REVISION (one word on its own line)
## Blocking Issues
(numbered: file:line, what is wrong, the concrete fix; write "None" when approved)
## Completed Work & Models Used
(each worker name, subtask, executor/model, branch, summary)
## AGENTS.md & Contract Compliance
## Next Steps

If the verdict is NEEDS_REVISION, end your answer with this block (one entry per blocking problem, naming the
subtask id whose allowed paths contain the fix):
---REVISION_JSON---
{{"blocking": [{{"task": "task-1", "fix": "precise instruction"}}]}}"""

        consensus_base = ["claude", "open_ai", "gemini", "opencode"]
        if review_provider:
            consensus_base = [review_provider] + [p for p in consensus_base if p != review_provider]
        consensus_order = pool.order_for(consensus_base)
        primary_consensus = " / ".join(consensus_order[:2]) if consensus_order else "none"
        c_ctx_in = estimate_tokens(review_prompt)
        consensus_log = live_dir / f"{lp}consensus.log"
        consensus_task_base = (
            ("Reviewing the combined result live" if live_review else "Reviewing the combined result")
            + (f" · round {review_round + 1}" if review_round else "")
        )
        tracker.set_slot(
            "consensus", consensus_label, primary_consensus, consensus_task_base, "running",
            ctx_used=c_ctx_in, ctx_max=200000,
        )
        for report in worker_reports:
            if report["task_id"] in linked_reports:
                continue
            linked_reports.add(report["task_id"])
            if report.get("no_op"):
                label = f"{report['task_id']} · no changes needed"
            else:
                stat_lines = [ln for ln in str(report.get("diff_stat", "")).splitlines() if "changed" in ln]
                label = f"{report['task_id']} commit · {stat_lines[-1].strip() if stat_lines else 'diff'}"
            tracker.link(f"worker-{report['task_id']}", "consensus", label, kind="handoff")
        try:
            consensus_provider, consensus_md, consensus_fb = pool.call_llm(
                preferred_order=consensus_order,
                prompt=review_prompt,
                workdir=review_dir,
                thinking_level=thinking_level,
                live_log_path=consensus_log,
                fresh_log=review_round == 0,
                on_line=_make_live_callback(
                    tracker=tracker,
                    slot_key="consensus",
                    role_label=consensus_label,
                    agent_label=primary_consensus,
                    base_task=consensus_task_base,
                    ctx_in=c_ctx_in,
                    ctx_max=200000,
                ),
            )
        finally:
            release_review()
        c_ctx_total = c_ctx_in + estimate_tokens(consensus_md)
        consensus_path.write_text(
            f"# Final Consensus — Issue #{issue_num}: {issue_title}\n\n"
            f"_Consensus by **{consensus_label}** (`{consensus_provider}`) | Thinking: `{thinking_level}` | "
            f"Review round {review_round + 1} | {'live review' if live_review else 'isolated review'} of `{tip[:10]}` | "
            f"Active endpoints: `{', '.join(pool.active_names())}`_\n\n"
            f"{consensus_md.strip()}\n",
            encoding="utf-8",
        )
        note_doc_author(cwd, consensus_path.name, [{"name": consensus_label, "provider": consensus_provider, "key": "consensus",
                                                    "persona": "consensus"}], issue_num)
        approved = is_consensus_approved(consensus_md)
        fixes = {} if approved else parse_revision_requests(consensus_md, task_ids)
        live_extra["review"] = (f"round {review_round + 1} → **{'APPROVED' if approved else 'NEEDS_REVISION'}**"
                                + (f" · {len(fixes)} fix request(s) sent back to the team" if fixes and review_round < max_rounds else ""))
        if approved or not fixes or review_round >= max_rounds:
            if not approved and fixes and review_round >= max_rounds:
                send_chunk(session_id, f"- `#{issue_num}`: still NEEDS_REVISION after {max_rounds} revision round(s); stopping here.\n")
            break

        # --- Revision round: the reviewer's blocking findings go back to the owners of those files ---
        review_round += 1
        tracker.set_slot("consensus", consensus_label, agent_label_fn(consensus_provider, pool.last_model),
                         f"Sent {len(fixes)} fix request(s) · round {review_round}", "done", ctx_used=c_ctx_total, ctx_max=200000)
        send_chunk(session_id, f"\n### 🔁 Revision round {review_round}/{max_rounds} for #{issue_num}\n"
                   + "".join(f"- `{tid}` → **{worker_names.get(tid, tid)}**: {fix.splitlines()[0][2:][:160]}\n" for tid, fix in fixes.items()))
        fix_tasks: list[dict] = []
        for tid, fix in fixes.items():
            orig = next((t for t in subtasks if t["id"] == tid), None)
            if orig is None:
                continue
            fid = f"{tid}-r{review_round}"
            worker_names[fid] = worker_names.get(tid, f"Developer {fid}")
            tracker.personas[f"worker-{fid}"] = tracker.personas.get(f"worker-{tid}", orig.get("persona") or DEFAULT_PERSONA)
            tracker.set_slot(f"worker-{fid}", worker_names[fid], "", f"Queued revision of `{tid}`", "pending",
                             ctx_used=0, ctx_max=128000, render=False)
            tracker.link("consensus", f"worker-{fid}", f"Fix: {fix.splitlines()[0][2:][:70]}", kind="reject")
            fix_tasks.append({
                **orig,
                "difficulty": "easy" if orig.get("difficulty") == "mini" else orig.get("difficulty", "medium"),
                "id": fid,
                "depends_on": [],
                "instructions": (
                    f"REVISION {review_round} of subtask {tid}. The reviewer checked the combined result and found these "
                    f"blocking problems. Fix exactly these; the earlier work of the whole team is already in your checkout:\n"
                    f"{fix}\n\nOriginal instructions of {tid}: {orig.get('instructions', '')}"
                ),
            })
        if not fix_tasks:
            break
        deps_r, waves_r = plan_subtask_waves(fix_tasks, parallel_subtasks_enabled(cwd))
        deps_by_id.update(deps_r)
        tip = run_waves(waves_r, tip, list(task_ids), fix_tasks)
        previous_review = consensus_md

    verdict_tag = "APPROVED" if approved else "NEEDS_REVISION"
    for report in worker_reports:
        tracker.link(
            "consensus", f"worker-{report['task_id']}",
            f"{report['task_id']}: " + ("looks good, approved" if approved else "needs another pass"),
            kind="approve" if approved else "reject",
        )
    tracker.set_slot(
        "consensus",
        consensus_label,
        agent_label_fn(consensus_provider, pool.last_model),
        f"Consensus saved (`{verdict_tag}`)",
        "fallback" if consensus_fb else "done",
        ctx_used=c_ctx_total,
        ctx_max=200000,
    )

    send_chunk(
        session_id,
        f"Saved logs in `.agent-team/` and final consensus to **`{consensus_path.relative_to(cwd)}`**.\n\n"
        f"---\n\n{consensus_md.strip()}\n\n",
    )

    # --- Phase 6: Auto-Comment on Issue & Create Draft PR if APPROVED ---
    has_commits = any(r.get("commit") for r in worker_reports)
    outcome: dict = {"approved": approved, "has_commits": has_commits, "pr_url": None}
    if issue_num > 0 and approved and not has_commits:
        tracker.set_slot("github", publisher_label, "gh CLI", "Nothing to publish (all subtasks needed no changes)", "done", ctx_used=0, render=False)
        tracker.link("consensus", TeamTracker.HUB, "APPROVED · no code changes needed", kind="approve")
        send_chunk(session_id, f"- Every subtask for #{issue_num} reported that no changes are needed; no PR was opened.\n")
    elif issue_num > 0 and approved:
        tracker.set_phase("6-publish-github")
        tracker.set_slot("github", publisher_label, "gh CLI", "Waiting for verdict hand-off", "pending", ctx_used=0, render=False)
        tracker.link("consensus", "github", "Verdict: APPROVED → publish", kind="approve")
        try:
            comment_url, pr_url = publish_approved_work(
                cwd=cwd,
                issue_num=issue_num,
                issue_title=issue_title,
                consensus_path=consensus_path,
                worker_reports=worker_reports,
                tracker=tracker,
                publisher_label=publisher_label,
                pub_ctx_used=estimate_tokens(consensus_md),
                restore_branch=initial_branch,
                label_swap=label_swap,
                pool=pool,
                writer_label=f"{persona_title('writer')} {names.next_name()}",
                agents_rules=agents_rules,
                live_dir=live_dir,
                lp=lp,
            )
            outcome["pr_url"] = pr_url
            tracker.link("github", TeamTracker.HUB, f"Draft PR opened for #{issue_num}", kind="deliver")
            send_chunk(
                session_id,
                f"- Posted consensus comment on Issue #{issue_num}: {comment_url}\n"
                f"- {'Pushed straight to the default branch' if delivery_mode(cwd) == 'push' else 'Created Draft Pull Request'}: {pr_url}\n"
                + (f"- Updated issue #{issue_num} labels: added `in-review`\n" if label_swap else ""),
            )
        except Exception as pub_exc:
            tracker.link("github", TeamTracker.HUB, "Publication failed", kind="error")
            send_chunk(session_id, f"- GitHub publication skipped/failed: `{pub_exc}`\n")
    else:
        tracker.set_slot(
            "github",
            publisher_label,
            "gh CLI",
            "Skipped (verdict not `APPROVED` or local `#0`)",
            "pending",
            ctx_used=0,
            ctx_max=128000,
        )
        tracker.link(
            "consensus", TeamTracker.HUB,
            f"Verdict: {verdict_tag}" + (" (local task, nothing to publish)" if issue_num == 0 else ""),
            kind="approve" if approved else "reject",
        )
    return outcome


# ==============================================================================
# 13. Turn Context & Utility Slash Commands
# ==============================================================================

@dataclass
class TurnContext:
    session_id: str
    cwd: str
    raw_prompt: str
    clean_prompt: str
    zed_context: str
    cmd_name: str | None
    thinking_level: str
    provider_target: str | None
    cfg: dict
    initial_branch: str | None

    @property
    def team_dir(self) -> Path:
        return Path(self.cwd).resolve() / ".agent-team"

    @property
    def live_dir(self) -> Path:
        return self.team_dir / "live"


def _finish_turn(ctx: TurnContext, command: str, markdown: str, details: dict | None = None, project_status: bool = True) -> None:
    """Records a FINISHED utility command and prints its Markdown reply.

    `project_status=False` keeps read-only commands (/status, /dashboard) from
    overwriting the last run shown in `.agent-team/status.json` and the dashboard.
    """
    payload = {"command": command, **(details or {})}
    if getattr(_UI_TLS, "no_status", False):  # a UI command beside a running run must not overwrite its status
        project_status = False
    if project_status:
        write_status(ctx.cwd, STATE_FINISHED, {**payload, "session_id": ctx.session_id})
    append_session_status(ctx.cwd, ctx.session_id, STATE_FINISHED, payload)
    send_chunk(ctx.session_id, markdown.rstrip() + "\n")


def cmd_doctor(ctx: TurnContext) -> None:
    all_ok, report = run_doctor_check(cwd=ctx.cwd, active_providers=ctx.cfg.get("active_providers"))
    _finish_turn(ctx, "/doctor", report, {"doctor_ok": all_ok})


def cmd_recruit(ctx: TurnContext) -> None:
    cfg = recruit_team_providers(
        session_id=ctx.session_id,
        cwd=ctx.cwd,
        cfg=ctx.cfg,
        forced_choice=ctx.provider_target,
        initial_recruitment=not ctx.cfg.get("providers_recruited", False),
    )
    roster_str = ", ".join(f"`{p}`" for p in cfg["active_providers"])
    _finish_turn(
        ctx,
        "/recruit",
        f"### `/recruit` Updated Team Roster\n- **Active Providers:** {roster_str}\n- Saved to `.agent-team/config.json`.",
        {"active_providers": cfg["active_providers"], "providers_recruited": True},
    )


def cmd_dismiss(ctx: TurnContext) -> None:
    cfg, note = dismiss_team_provider(
        session_id=ctx.session_id,
        cwd=ctx.cwd,
        cfg=ctx.cfg,
        forced_target=ctx.provider_target,
    )
    _finish_turn(
        ctx,
        "/dismiss",
        f"### `/dismiss` Team Roster Update\n- {note}\n- Saved to `.agent-team/config.json`.",
        {"active_providers": cfg["active_providers"]},
    )


def cmd_dashboard(ctx: TurnContext) -> None:
    host = os.environ.get("ACP_DASHBOARD_HOST", "127.0.0.1")
    port = int(os.environ.get("ACP_DASHBOARD_PORT", "8765"))
    was_running = _is_port_open(host, port)
    dash_md, dash_url = ensure_dashboard_running(cwd=ctx.cwd, host=host, port=port)
    state_label = "Already running" if was_running else "Started in background"
    _finish_turn(
        ctx,
        "/dashboard",
        f"### `/dashboard`\n- **Server status:** {state_label}\n- {dash_md}",
        {"dashboard_url": dash_url},
        project_status=False,
    )


def cmd_set_thinking(ctx: TurnContext) -> None:
    _finish_turn(
        ctx,
        "set-thinking",
        f"### Thinking Level Updated\n- Set thinking level to **`{ctx.thinking_level}`** (saved in `.agent-team/config.json`).",
        {"thinking_level": ctx.thinking_level},
    )


def cmd_clean(ctx: TurnContext) -> None:
    cp = load_checkpoint(ctx.cwd)
    if cp and cp.get("state") == STATE_RUNNING and _owner_alive(cp.get("pid")):
        _finish_turn(
            ctx,
            "/clean",
            f"### `/clean` Skipped\n- A run is in progress in another agent process (pid `{cp.get('pid')}`); "
            "cleaning now would delete its worktrees. Cancel it first.",
            project_status=False,
        )
        return

    actions = cleanup_failed_artifacts(
        cwd=ctx.cwd,
        created_worktrees=[],
        created_branches=[],
        delete_branches=True,
        restore_branch=ctx.initial_branch,
    )

    team_dir = ctx.team_dir
    removed_paths: list[str] = []
    for rel_target in ("live", "sessions", "status.json", "run_checkpoint.json", "00-backlog-ranking.md"):
        target = team_dir / rel_target
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
            removed_paths.append(f".agent-team/{rel_target}/")
        elif target.exists():
            target.unlink(missing_ok=True)
            removed_paths.append(f".agent-team/{rel_target}")

    for pattern in ("01-*.md", "02-*.json", "03-*.md", "04-*.md"):
        for matched in team_dir.glob(pattern):
            matched.unlink(missing_ok=True)
            removed_paths.append(f".agent-team/{matched.name}")

    if removed_paths:
        actions.append(
            "cleared run state & logs: " + ", ".join(f"`{p}`" for p in removed_paths) + " (kept `config.json`)"
        )
    else:
        actions.append("no `.agent-team/` run logs or session files to clear (kept `config.json`)")
    if cp and remaining_issues(cp):
        actions.append("discarded the resumable run checkpoint — `/resume` will start nothing until the next run")

    _finish_turn(
        ctx,
        "/clean",
        "### `/clean` Cleanup Complete\n" + "\n".join(f"- {a}" for a in actions),
        {"cleanup_actions": actions, "cleared_paths": removed_paths},
    )


def cmd_status(ctx: TurnContext) -> None:
    pool = EndpointPool(cwd=ctx.cwd, active_providers=ctx.cfg.get("active_providers"))
    readiness = pool.readiness_report()
    quota = get_opencode_quota_report()
    usage_snap = load_provider_usage(ctx.cwd, ctx.cfg.get("active_providers"))
    status_file = ctx.team_dir / "status.json"
    saved_status = status_file.read_text(encoding="utf-8") if status_file.exists() else "{}"
    cp = load_checkpoint(ctx.cwd)
    if cp:
        cp_view = {k: cp.get(k) for k in ("run_id", "state", "command", "strategy", "thinking_level",
                                          "selected_issues", "processed", "current_issues", "resume_count",
                                          "started_at", "updated_at", "error")}
        cp_view["remaining"] = remaining_issues(cp)
        cp_view["saved_progress"] = {
            issue: {
                "subtasks_done": sorted((prog.get("completed") or {}).keys()),
                "subtasks_total": [t.get("id") for t in prog["contract"].get("subtasks", [])],
            }
            for issue, prog in _issue_progress_map(cp).items() if isinstance(prog.get("contract"), dict)
        }
        checkpoint_md = f"**Run checkpoint:**\n```json\n{json.dumps(cp_view, indent=2)}\n```\n"
    else:
        checkpoint_md = "**Run checkpoint:** none\n"
    hint = resume_hint(ctx.cwd)
    goals = {}
    try:
        goals = json.loads((ctx.team_dir / "goals.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if goals:
        c = goals.get("counts") or {}
        goals_line = (
            f"- **Goals (last scan {goals.get('updated_at', '?')}):** {goals.get('desc')} · "
            + (f"Todo {c.get('todo', 0)} · stale In Progress {c.get('stale', 0)} · active In Progress {c.get('active', 0)} · In Review {c.get('review', 0)}"
               if goals.get("source") == "project" else f"{c.get('todo', 0)} issue(s)")
            + "\n"
        )
    else:
        goals_line = "- **Goals:** not scanned yet (run `/triage`)\n"
    _finish_turn(
        ctx,
        "/status",
        f"### `/status` Snapshot\n"
        f"- **Thinking level:** `{ctx.thinking_level}`\n"
        f"- **Recruited providers:** `{', '.join(ctx.cfg.get('active_providers', []))}`\n"
        f"- **CLI readiness:** `{json.dumps(readiness)}`\n"
        + goals_line
        + (f"- {hint}\n" if hint else "")
        + f"\n{checkpoint_md}"
        f"**Provider 5h & Weekly Usage:**\n```json\n{json.dumps(usage_snap.get('providers', {}), indent=2)}\n```\n"
        f"**Last `status.json`:**\n```json\n{saved_status}\n```\n"
        f"**Quota & 80% Pressure:**\n```json\n{json.dumps(quota, indent=2)}\n```",
        {"thinking_level": ctx.thinking_level},
        project_status=False,
    )


def _legacy_resume_prompt(ctx: TurnContext) -> dict | None:
    """
    Fallback for runs started before checkpoints existed: the most recent backlog
    prompt in this Zed session that never reached FINISHED.
    """
    rec = load_session_record(ctx.cwd, ctx.session_id)
    prompts = [p for p in rec.get("prompts", []) if isinstance(p, dict)][:-1]  # last one is this /resume
    events = [e for e in rec.get("events", []) if isinstance(e, dict)]
    for prompt in reversed(prompts):
        cmd, _, _, _ = parse_command_and_thinking(str(prompt.get("prompt", "")), ctx.thinking_level)
        if cmd is not None and cmd not in BACKLOG_COMMANDS:
            continue
        if cmd == "triage":
            return None
        ts = str(prompt.get("timestamp", ""))
        finished = any(
            str(e.get("timestamp", "")) >= ts
            and e.get("state") == STATE_FINISHED
            and ("strategy" in e or "processed_issues" in e)
            for e in events
        )
        return None if finished else prompt
    return None


def cmd_resume(ctx: TurnContext) -> None:
    arg = ctx.clean_prompt.strip().lower().removeprefix("--thinking=")
    resume_now = arg in ("now", "jetzt", "immediately")
    _BREAK.clear()
    cp0 = load_checkpoint(ctx.cwd)
    if cp0 and cp0.get("state") == STATE_ON_BREAK and remaining_issues(cp0):
        until = cp0.get("break_until")
        if isinstance(until, (int, float)) and until > time.time() and not resume_now:
            send_chunk(ctx.session_id, f"### ☕ Still on break\n- Continuing at **{fmt_clock(until)}** "
                                       f"(in {fmt_wait(until - time.time())}). **`/resume now`** skips the wait.\n")
            if not wait_out_break(ctx, float(until)):
                return
            reload_if_source_changed(ctx.session_id, "/resume now")
        cp0["break_until"] = None
        save_checkpoint(ctx.cwd, cp0)
    if arg in VALID_THINKING_LEVELS and arg != ctx.thinking_level:
        ctx.thinking_level = arg
        ctx.cfg["thinking_level"] = arg
        save_team_config(ctx.cwd, ctx.cfg)

    cp = load_checkpoint(ctx.cwd)
    if cp and cp.get("state") == STATE_RUNNING and _owner_alive(cp.get("pid")):
        _finish_turn(
            ctx,
            "/resume",
            f"### `/resume` Not Needed\n- Run `{cp.get('run_id')}` is still active in agent process pid `{cp.get('pid')}` "
            "(probably another Zed window). Nothing to resume.",
            project_status=False,
        )
        return

    if cp and cp.get("state") in RESUMABLE_STATES and remaining_issues(cp):
        _run_backlog(ctx, resume=cp)
        return

    # Nothing to resume: if the backlog still has open issues, start a new session of rounds (easiest first).
    issues, gh_err, _ = fetch_goals(ctx.cwd, load_team_config(ctx.cwd))
    open_nums = [int(i["number"]) for i in issues or [] if int(i.get("number") or 0) > 0]
    if open_nums and not gh_err:
        send_chunk(ctx.session_id, f"### ▶️ `/resume` — the last run is finished, but **{len(open_nums)} issue(s) are still open**\n"
                                   "- Starting the whole backlog: easiest first, up to three at once, round after round.\n\n")
        start_continuous(ctx)
        return

    legacy = _legacy_resume_prompt(ctx)
    if legacy:
        cmd, _, clean, _ = parse_command_and_thinking(str(legacy.get("prompt", "")), ctx.thinking_level)
        send_chunk(
            ctx.session_id,
            "### `/resume` (no checkpoint — run predates resume support)\n"
            f"- Re-running your last unfinished prompt: `{_one_line(legacy.get('prompt'), 100)}`\n"
            f"- Issues that were already published are skipped automatically: they are no longer labelled `{backlog_label(ctx.cwd)}`.\n\n",
        )
        ctx.cmd_name, ctx.clean_prompt = cmd, clean
        _run_backlog(ctx)
        return

    if cp:
        state = cp.get("state")
        detail = (
            f"Last run `{cp.get('run_id')}` (`{cp.get('strategy')}`) is `{state}` with "
            f"{len(cp.get('processed', []))}/{len(cp.get('selected_issues', []))} issue(s) processed — nothing left to resume."
        )
    else:
        detail = "No run checkpoint found in `.agent-team/` and no unfinished run in this session."
    _finish_turn(ctx, "/resume", f"### `/resume`\n- {detail}", project_status=False)


def _playwright_browsers_present() -> bool:
    custom = worker_env().get("PLAYWRIGHT_BROWSERS_PATH")
    candidates = [Path(custom)] if custom and custom != "0" else []
    candidates += [Path.home() / "Library" / "Caches" / "ms-playwright", Path.home() / ".cache" / "ms-playwright",
                   Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"]
    return any(p.is_dir() and any(c.name.startswith(("chromium", "chrome")) for c in p.iterdir()) for p in candidates if str(p) and p.exists())


def ensure_project_tooling(cwd: str, auto: bool = True) -> list[str]:
    """Installs missing dependencies in the main checkout (worktrees link to them) and the
    Playwright browsers. Returns Markdown bullet lines describing what was done/found."""
    root = Path(cwd).resolve()
    cfg = load_team_config(cwd)
    ws = cfg.get("workspace") if isinstance(cfg.get("workspace"), dict) else {}
    if auto and ws.get("auto_setup") is False:
        return []
    notes: list[str] = []

    def run_step(label: str, cmd: list[str], timeout: int = 1200) -> None:
        exe = cmd[0]
        if not which(exe):
            notes.append(f"⚠️ {label}: `{exe}` is not installed")
            return
        code, out, err = run_raw(cmd, cwd=str(root), timeout=timeout)
        if code == 0:
            notes.append(f"✅ {label}: `{' '.join(cmd)}`")
        else:
            notes.append(f"❌ {label} failed (`{' '.join(cmd)}`): {_one_line(err or out, 200)}")

    if (root / "package.json").exists() and not (root / "node_modules").exists():
        if (root / "pnpm-lock.yaml").exists():
            run_step("JS dependencies", ["pnpm", "install", "--frozen-lockfile"])
        elif (root / "yarn.lock").exists():
            run_step("JS dependencies", ["yarn", "install", "--frozen-lockfile"])
        elif (root / "bun.lockb").exists() or (root / "bun.lock").exists():
            run_step("JS dependencies", ["bun", "install"])
        elif (root / "package-lock.json").exists():
            run_step("JS dependencies", ["npm", "ci"])
        else:
            run_step("JS dependencies", ["npm", "install"])
    if (root / "composer.json").exists() and not (root / "vendor").exists():
        run_step("PHP dependencies", ["composer", "install", "--no-interaction"])
    if (root / "pyproject.toml").exists() and (root / "uv.lock").exists() and not (root / ".venv").exists():
        run_step("Python dependencies", ["uv", "sync"])
    has_playwright = (root / "node_modules" / "playwright").exists() or (root / "node_modules" / "@playwright" / "test").exists()
    if has_playwright and not _playwright_browsers_present():
        run_step("Playwright browsers", ["npx", "--no-install", "playwright", "install", "chromium"], timeout=1800)
    elif has_playwright and not auto:
        notes.append("✅ Playwright and its browsers are installed")
    if not auto:
        code, out, err = run_raw(["gh", "auth", "status"], cwd=str(root), timeout=20)
        scopes = (out + "\n" + err)
        if code == 0 and "project" not in scopes:
            notes.append("⚠️ `gh` has no project scope, so the project board can't be read: run `gh auth refresh -s project`")
        elif code == 0:
            notes.append("✅ `gh` is signed in with project access")
    return notes


def _setup_tooling(ctx: "TurnContext") -> tuple[list[str], str]:
    notes = ensure_project_tooling(ctx.cwd, auto=False)
    global _ENV_REPORT_CACHE
    _ENV_REPORT_CACHE = {}
    report = environment_report(str(Path(ctx.cwd).resolve()))
    return notes, report


def cmd_setup(ctx: "TurnContext") -> None:
    """First-time setup (idempotent: re-running only does what is still missing)."""
    words = ctx.clean_prompt.strip().split()
    sub = words[0].lower() if words else "all"
    arg = words[1] if len(words) > 1 else None
    say = lambda s: send_chunk(ctx.session_id, s)  # noqa: E731

    if sub == "local":
        if arg == "thoughts":
            cfg = load_team_config(ctx.cwd)
            m = str(cfg.get("thought_model") or "qwen3.5:0.8b")
            say("### 💭 Thought-bubble model\n")
            if not install_ollama(say)[0] or not ensure_ollama_running(wait=30):
                _finish_turn(ctx, "/setup local", "- ❌ Ollama is not available.", project_status=False)
                return
            ollama_pull(m, say)
            _finish_turn(ctx, "/setup local", f"- ✅ `{m}` installed — the dashboard's thought bubbles now come from it.",
                         project_status=False)
            return
        if arg == "off":
            cfg = load_team_config(ctx.cwd)
            cfg["active_providers"] = [p for p in (cfg.get("active_providers") or []) if p != "local"]
            save_team_config(ctx.cwd, cfg)
            write_local_status(ctx.cwd, enabled=False)
            _finish_turn(ctx, "/setup local", "### 🖥️ Local model\n- Removed from the team (the model stays downloaded; "
                         "`ollama rm <model>` frees the disk space).", project_status=False)
            return
        say("### 🖥️ Local model (Ollama)\n")
        lines = setup_local_model(ctx, arg, ask=arg is None)
        _finish_turn(ctx, "/setup local", "\n".join(lines), project_status=False)
        return
    if sub in ("openrouter", "openrouter-key"):
        say("### 🔀 OpenRouter\n")
        lines = setup_openrouter_key(ctx, force=True, key=arg if sub == "openrouter-key" else None)
        _finish_turn(ctx, "/setup openrouter", "\n".join(lines), project_status=False)
        return
    if sub == "tooling":
        say("### `/setup tooling`\n- Checking project dependencies (installs can take a few minutes)…\n")
        notes, report = _setup_tooling(ctx)
        body = "\n".join(f"- {n}" for n in notes) or "- Nothing to install: dependencies are already present."
        _finish_turn(ctx, "/setup", f"{body}\n\n**What workers will see:**\n```text\n{report}\n```\n", {"setup_notes": notes},
                     project_status=False)
        return

    say("### 🧰 `/setup` — first-time setup\n_Safe to re-run: finished steps are skipped._\n\n#### 1 · Tools & repository\n")
    basics = setup_basics(ctx)
    say("\n".join(basics) + "\n\n#### 2 · OpenRouter (free tier)\n")
    router = setup_openrouter_key(ctx)
    say("\n".join(router) + "\n\n#### 3 · Local model (Ollama)\n")
    cfg = load_team_config(ctx.cwd)
    current_local = local_model(ctx.cwd)
    if current_local and current_local in local_installed_models():
        local_lines = [f"- ✅ Local model `{current_local}` ready (`/setup local <model>` to switch, `/setup local off` to disable)"]
    elif cfg.get("setup", {}).get("local_skipped"):
        local_lines = ["- ⏭️ Local model skipped earlier (`/setup local` to set one up)"]
    else:
        local_lines = setup_local_model(ctx, None, ask=True)
    say("\n".join(local_lines) + "\n\n#### 4 · Project dependencies\n- Checking (installs can take a few minutes)…\n")
    notes, report = _setup_tooling(ctx)
    deps = "\n".join(f"- {n}" for n in notes) or "- Nothing to install: dependencies are already present."
    _finish_turn(
        ctx, "/setup",
        f"{deps}\n\n**What workers will see:**\n```text\n{report}\n```\n"
        f"**Team:** {', '.join(load_team_config(ctx.cwd).get('active_providers') or [])} · "
        "next: `/doctor` for a health check, then `/quick-wins` or `/deep-dive`.",
        {"setup_notes": notes},
        project_status=False,
    )


# ------------------------------------------------------------------------------
# /stats: team statistics (also prints a "copy machine" scene on the dashboard)
# ------------------------------------------------------------------------------

SCENE_FILE = "scene.json"


def write_scene(cwd: str, kind: str, **payload: object) -> None:
    """One-shot dashboard animation (e.g. the copier for /stats); the dashboard plays each ts once."""
    try:
        _atomic_write_json(Path(cwd).resolve() / ".agent-team" / SCENE_FILE,
                           {"kind": kind, "ts": time.time(), **payload})
    except OSError:
        pass


def _fmt_tokens(n: int) -> str:
    return f"{n / 1_000_000:.2f}M" if n >= 1_000_000 else (f"{n / 1000:.1f}k" if n >= 1000 else str(n))


def collect_team_stats(cwd: str) -> dict:
    root = Path(cwd).resolve()
    team_dir = root / ".agent-team"
    cp = load_checkpoint(cwd) or {}
    status: dict = {}
    try:
        status = json.loads((team_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass

    # Agent commits: every agent commit message starts with "agent(<Name>/<task>)".
    commits, insertions, deletions, files = 0, 0, 0, 0
    by_persona: dict[str, int] = {}
    code, out, _ = run_raw(
        ["git", "log", "--all", "--no-merges", "--extended-regexp", "--grep", r"^agent\(|^Agent: ",
         "--format=@@%s|%(trailers:key=Agent,valueonly,separator=)", "--shortstat"],
        cwd=str(root), timeout=60,
    )
    seen_subjects: set[str] = set()
    if code == 0:
        current = None
        for line in out.splitlines():
            if line.startswith("@@"):
                current = line[2:]
                if current in seen_subjects:  # cherry-picked copies on PR branches
                    current = None
                    continue
                seen_subjects.add(current)
                commits += 1
                m = re.match(r"agent\((\w+)", current) or re.search(r"\|(\w+)", current)
                persona = (m.group(1).lower() if m else "developer")
                persona = persona if persona in PERSONAS else "developer"
                by_persona[persona] = by_persona.get(persona, 0) + 1
            elif current and "changed" in line:
                f = re.search(r"(\d+) files? changed", line)
                i = re.search(r"(\d+) insertions?", line)
                d = re.search(r"(\d+) deletions?", line)
                files += int(f.group(1)) if f else 0
                insertions += int(i.group(1)) if i else 0
                deletions += int(d.group(1)) if d else 0

    lanes = status.get("lanes") if isinstance(status.get("lanes"), dict) else {}
    prs = [str(l.get("pr_url")) for l in lanes.values() if isinstance(l, dict) and l.get("pr_url")]
    verdicts = [str(l.get("verdict")) for l in lanes.values() if isinstance(l, dict) and l.get("verdict")]
    consensus_docs = sorted(team_dir.glob("03-consensus-issue-*.md"))
    approved_docs = 0
    for doc in consensus_docs:
        try:
            approved_docs += is_consensus_approved(doc.read_text(encoding="utf-8"))
        except OSError:
            pass

    usage = load_provider_usage(cwd).get("_raw", {}).get("providers", {})
    providers = {}
    for name, entry in usage.items():
        events = [e for e in entry.get("events", []) if isinstance(e, dict)]
        if not events:
            continue
        providers[name] = {
            "calls": len(events),
            "ok": sum(1 for e in events if e.get("status") == "ok"),
            "quota_errors": sum(1 for e in events if e.get("status") == "quota_error"),
            "tokens_7d": sum(int(e.get("tokens") or 0) for e in events),
            "tokens_5h": sum(int(e.get("tokens") or 0) for e in events if float(e.get("ts") or 0) >= time.time() - 5 * 3600),
        }

    started = cp.get("started_at")
    elapsed = None
    try:
        elapsed = time.time() - datetime.strptime(str(started), "%Y-%m-%dT%H:%M:%S%z").timestamp() if started else None
    except ValueError:
        pass
    breaks = sum(1 for h in cp.get("history", []) if isinstance(h, dict) and h.get("state") == STATE_ON_BREAK)
    return {
        "run": {
            "run_id": cp.get("run_id"), "state": cp.get("state"), "strategy": cp.get("strategy"),
            "processed": len(cp.get("processed", [])), "selected": len(cp.get("selected_issues", [])),
            "resumes": int(cp.get("resume_count") or 0), "breaks": breaks, "elapsed_sec": elapsed,
        },
        "commits": commits, "files": files, "insertions": insertions, "deletions": deletions,
        "by_persona": dict(sorted(by_persona.items(), key=lambda kv: -kv[1])),
        "prs": prs, "verdicts": verdicts, "consensus_reports": len(consensus_docs), "approved_reports": approved_docs,
        "providers": providers,
    }


def stats_markdown(st: dict) -> tuple[str, list[str]]:
    """(Markdown for Zed, short lines for the dashboard's printout)."""
    run = st["run"]
    total_tokens = sum(p["tokens_7d"] for p in st["providers"].values())
    busiest = max(st["providers"].items(), key=lambda kv: kv[1]["tokens_7d"], default=(None, None))[0]
    elapsed = run.get("elapsed_sec")
    elapsed_txt = fmt_wait(elapsed) if isinstance(elapsed, (int, float)) else "–"
    md = [
        "### 📊 `/stats` — Team Statistics",
        f"- **Last run:** `{run.get('run_id') or '–'}` · `{run.get('strategy') or '–'}` · **{run.get('state') or 'no run yet'}** · "
        f"{run['processed']}/{run['selected']} issue(s) · running for {elapsed_txt} · {run['resumes']} resume(s) · {run['breaks']} coffee break(s)",
        f"- **Agent commits:** {st['commits']} · **files touched:** {st['files']} · "
        f"**lines:** +{st['insertions']} / −{st['deletions']}",
        f"- **Reviews:** {st['consensus_reports']} consensus report(s), {st['approved_reports']} approved · "
        f"**Draft PRs this run:** {len(st['prs'])}" + (" — " + ", ".join(st["prs"][:5]) if st["prs"] else ""),
    ]
    if st["by_persona"]:
        md.append("- **Commits by persona:** " + " · ".join(f"{persona_title(k)} {v}" for k, v in st["by_persona"].items()))
    if st["providers"]:
        md += ["", "| Provider | Calls | OK | Quota errors | Tokens (5h) | Tokens (7d) |", "| :--- | ---: | ---: | ---: | ---: | ---: |"]
        for name, p in sorted(st["providers"].items(), key=lambda kv: -kv[1]["tokens_7d"]):
            md.append(f"| `{name}`{' 🏆' if name == busiest else ''} | {p['calls']} | {p['ok']} | {p['quota_errors']} | "
                      f"{_fmt_tokens(p['tokens_5h'])} | {_fmt_tokens(p['tokens_7d'])} |")
        md.append(f"\n_Total over 7 days: **{_fmt_tokens(total_tokens)} tokens**._")
    lines = [
        f"Issues {run['processed']}/{run['selected']} · {run.get('state') or 'idle'}",
        f"Commits {st['commits']} · files {st['files']}",
        f"Lines +{st['insertions']} / -{st['deletions']}",
        f"PRs {len(st['prs'])} · approved reviews {st['approved_reports']}/{st['consensus_reports']}",
        f"Tokens (7d) {_fmt_tokens(total_tokens)}" + (f" · top: {busiest}" if busiest else ""),
    ]
    if st["by_persona"]:
        top = next(iter(st["by_persona"]))
        lines.append(f"Busiest role: {persona_title(top)} ({st['by_persona'][top]})")
    return "\n".join(md) + "\n", lines


def cmd_stats(ctx: TurnContext) -> None:
    st = collect_team_stats(ctx.cwd)
    md, lines = stats_markdown(st)
    write_scene(ctx.cwd, "stats", lines=lines)
    _finish_turn(ctx, "/stats", md + "\n_🖨️ The copier on the dashboard is printing everyone a copy._", {"stats": st["run"]},
                 project_status=False)


DEFAULT_AGENTS_MD = '# AGENTS.md — rules for AI agents working in this repository\n\nThese rules apply to every AI agent (orchestrator, curator, scout, arbiter, workers, reviewer, publisher)\nand to humans who drive them. If a rule here conflicts with a task description, this file wins.\nSections marked **(fill in)** are project-specific; keep them short and current.\n\n---\n\n## 1. Project facts (fill in)\n\n- **What it is:** <one sentence about the product>\n- **Stack:** <languages, frameworks, runtime versions>\n- **Where it runs locally:** <URL of the dev/live instance, how it is served, e.g. bind-mounted checkout>\n- **How to check your work:** <commands, e.g. `npm test`, `composer test`, `./tests/run-checks.sh`>\n- **Version lives in:** <every file that carries the version number, e.g. main file header, constant, readme>\n- **Never touch:** <generated files, vendored code, third-party themes, …>\n\n## 2. Golden rules\n\n1. Stay inside the paths your task allows. Never edit files outside them, not even "small fixes".\n2. Never commit secrets, `.env*`, credentials, local config, build output or `.agent-team/`.\n3. Never rewrite the history of the default branch. Never force-push it.\n4. Leave the main checkout clean: no stray files, no uncommitted changes, no leftover branch checked out.\n5. Do not delete or reset data through the running application (admin UI, database tools) unless the task\n   says so explicitly.\n6. Prefer the smallest change that fully solves the task. Follow the existing patterns and naming.\n7. If a task needs no change after you inspected the code, say so with `NO_CHANGES_NEEDED: <reason>`\n   instead of inventing edits.\n8. Report honestly what you verified and what you could not verify.\n\n## 3. Code quality\n\n- Readable over clever. Match the surrounding style; run the formatter/linter the project uses.\n- Validate input, escape output, check permissions/capabilities on every privileged action.\n- No new external network calls, tracking or telemetry without an explicit task and user consent.\n- Accessibility for UI changes: labels, focus states, keyboard use, contrast (WCAG AA), reduced motion.\n- No dead code, no commented-out blocks, no debug output left behind.\n\n## 4. Versioning & changelog\n\n- Semantic versioning. Bug fix → patch, new feature → minor, breaking change → major.\n- When a release is part of the task, bump the version in **all** files from §1 together.\n- `CHANGELOG.md` follows *Keep a Changelog*: entries under `[Unreleased]` in the right group\n  (`Added`, `Changed`, `Fixed`, `Removed`, `Security`), referencing the issue (`(#123)`).\n- Only describe behaviour that was actually verified.\n\n## 5. Git workflow\n\n- **One issue per branch.** Work branches: `agent/issue-<n>-<task>` (temporary, created by the team).\n  PR branch: `ai/<model-slug>/<issue#>-<short-slug>`, e.g. `ai/claude-opus/76-drawer-fade-in`.\n- **Commits** use Conventional Commits with the issue number, plus trailers:\n\n  ```text\n  fix(#76): reset the collision shift before placing the drawer\n\n  Implemented-by: <provider · model that wrote the change>\n  Agent: <agent name>/<task id>\n  Refs: #76\n  ```\n\n  Types: `feat`, `fix`, `refactor`, `perf`, `test`, `docs`, `style`, `chore`, `build`, `ci`.\n- **Pull requests** are opened as drafts, titled `type(#n): summary`, with `Closes #n` in the body and the\n  reviewer\'s consensus report attached. Humans review and merge; agents never merge to the default branch.\n\n## 6. Verification\n\n- Run the project checks from §1 before you finish and include the result.\n- UI changes: check in a real browser (desktop and a narrow mobile width, light and dark theme if the\n  product has both), with zero console errors, and record what you looked at.\n- Workers in isolated copies cannot see their changes on the live instance; the reviewer checks the\n  combined result live. Do not claim live checks you could not run.\n- Tests: add or extend automated tests for every bug fix (regression test) and new behaviour.\n\n## 7. GitHub is the live record\n\nEverything the team does must be visible on GitHub while it happens.\n\n### 7.1 Curating issues before work starts\n\nThe **Curator** prepares every issue before planning:\n\n- Rewrites the body into: **Problem · Expected behaviour · Acceptance criteria (checklist) · Scope · Notes**.\n  Guesses are marked *(assumption)*. Nothing from the author is lost: the original text is kept in a\n  collapsed *Original description* section.\n- No category prefix yet: the **Writer** decides the category after the work, from what actually changed (§7.3).\n- Labels: one **type** label, one **priority** label (`priority: high|medium|low`), **area** labels\n  (`area: …`) and, once work starts, `ai/<model-slug>` for every model that contributed.\n- Splits clearly independent problems into **sub-issues** (linked to the parent) instead of one huge task.\n- Points out likely duplicates in a comment (never closes issues on its own).\n- Writes a short comment whenever it changed something important (title, scope, split, labels).\n\n### 7.2 While working\n\n- The project board is the source of truth: **Todo → In Progress → In Review → Done**.\n  The team claims an issue by moving it to *In Progress* and keeps the **Agent Heartbeat** field fresh.\n  Stale claims (no heartbeat for 20 minutes) may be taken over by another run.\n- Each issue gets **one live status comment** that the team edits as it works: phase, agents, models,\n  subtasks checklist, review verdict, cost. Do not post a new comment for every small step.\n- Important decisions (plan changes, blocked work, revision rounds) go into an issue comment.\n\n### 7.3 Finishing\n\n- The reviewer\'s consensus report is posted on the issue.\n- Approved work: the **Writer** reads the final diff and picks one category — `[BUGFIX]`, `[FEATURE]`, `[TWEAK]`,\n  `[UI]`, `[PERFORMANCE]`, `[SECURITY]`, `[DOCS]`, `[REFACTOR]`, `[TESTS]`, `[CHORE]` (or the project\'s own list) —\n  puts it in brackets at the start of the issue and PR title, rewrites the issue body as documentation of what was\n  done (previous text kept collapsed) and adds the type and `ai/<model>` labels. Then the draft PR is opened and\n  the issue moves to *In Review*.\n- Rejected work: the findings go back to the workers (revision rounds); if it still fails, the issue stays\n  open with the report and the board goes back to *Todo*.\n- Before an issue is closed (by a human, through the merged PR), its body should describe what was\n  actually done, including `Implemented-by`.\n\n## 8. Review rules (for the reviewer)\n\n**Blocking (NEEDS_REVISION):** bugs, failing tests or checks, acceptance criteria that are verifiably not\nmet, regressions, security problems, violations of §2.\n\n**Never blocking (mention under Next Steps):** branch names, commit message format, labels, board fields,\nPR workflow (the publisher handles these), which model ran a task, checks the environment cannot run,\nminor polish that breaks nothing.\n\nVerify claims yourself (run the checks, look at the live result) instead of trusting or distrusting reports.\n\n## 9. Communication\n\n- Be short and concrete: what changed, where (file:line), how it was verified, what is left.\n- Write for a human who reads the issue on GitHub a week later.\n'


def cmd_openrouter(ctx: TurnContext) -> None:
    arg = ctx.clean_prompt.strip()
    cfg = load_team_config(ctx.cwd)
    roster = _normalize_providers(cfg.get("active_providers")) or list(DEFAULT_PROVIDERS)
    key = openrouter_api_key()
    lines = ["### 🔀 OpenRouter"]
    if arg.lower() in ("off", "disable", "remove"):
        cfg["active_providers"] = [p for p in roster if p != "openrouter"]
        save_team_config(ctx.cwd, cfg)
        _finish_turn(ctx, "/openrouter", "### 🔀 OpenRouter\n- Removed from the team.", project_status=False)
        return
    if arg and arg.lower() not in ("on", "enable", "add", "status", "refresh"):
        cfg["openrouter_model"] = arg.removeprefix("openrouter/")
        lines.append(f"- Model set to **`{cfg['openrouter_model']}`**.")
    if arg.lower() in ("on", "enable", "add") or (arg and arg.lower() not in ("status", "refresh")):
        if "openrouter" not in roster:
            roster.append("openrouter")
        cfg["active_providers"] = roster
        lines.append("- Added to the team (`active_providers`).")
    save_team_config(ctx.cwd, cfg)
    lines.append(f"- OpenCode CLI (runs the OpenRouter models): {'`' + which('opencode') + '`' if which('opencode') else '❌ not installed'}")
    lines.append(f"- API key: {'✅ found' if key else '❌ missing — set `OPENROUTER_API_KEY` in your shell profile, or run `opencode` and `/connect` → OpenRouter'}")
    lines.append(f"- In the team: {'✅ yes' if 'openrouter' in (cfg.get('active_providers') or []) else 'no — `/openrouter on` adds it'}")
    lines.append(f"- Model: **`{openrouter_model(ctx.cwd)}`**" + ("" if cfg.get("openrouter_model") else " (auto: best free model with tool support)"))
    q = openrouter_quota(ctx.cwd, max_age=0) if key else {}
    if q.get("limit"):
        lines.append(f"- Free requests today (UTC): **{q.get('remaining')} of {q.get('limit')} left**"
                     + (" — free tier (50/day; 1,000/day after buying $10 of credits)" if q.get("is_free_tier") else ""))
    free = openrouter_free_models(ctx.cwd, refresh=arg.lower() == "refresh")
    if free:
        lines.append("\n**Free models with tool calling** (pick one with `/openrouter <id>`):")
        bad = openrouter_bad_models(ctx.cwd)
        known = opencode_known_models("openrouter", ctx.cwd)
        lines += [f"- `{m['id']}` · {m['context'] // 1000}k context"
                  + (" · ⛔ unavailable today" if m["id"] in bad else "")
                  + (" · ⚠️ OpenCode doesn't know it yet" if known is not None and m["id"] not in known else "")
                  for m in free[:12]]
    lines.append("\n_Every step of an agent is one request, and failed requests count too, so 50 free requests last for a "
                 "few small subtasks. The team stops using OpenRouter when the daily budget is used up._")
    _finish_turn(ctx, "/openrouter", "\n".join(lines), project_status=False)


def cmd_agents_md(ctx: TurnContext) -> None:
    root = Path(ctx.cwd).resolve()
    existing = next((root / n for n in ("AGENTS.md", "agents.md", "CLAUDE.md") if (root / n).exists()), None)
    if existing is None:
        (root / "AGENTS.md").write_text(DEFAULT_AGENTS_MD, encoding="utf-8")
        md = ("### 📝 `/agents-md`\n- Wrote **`AGENTS.md`** to the repository root (not committed). Fill in the sections marked "
              "**(fill in)**, then commit it. Every agent reads it before working.")
    else:
        target = root / ".agent-team" / "AGENTS.suggested.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(DEFAULT_AGENTS_MD, encoding="utf-8")
        md = (f"### 📝 `/agents-md`\n- `{existing.name}` already exists, so I left it alone and wrote the default to "
              f"**`.agent-team/AGENTS.suggested.md`**. Compare them (e.g. `diff {existing.name} .agent-team/AGENTS.suggested.md`) "
              "and copy over what you want — especially §7 (GitHub live record) and §8 (review rules).")
    _finish_turn(ctx, "/agents-md", md, project_status=False)


BREAK_USAGE = ("Usage: **`/break-and-wait 21:00`** (next 21:00), **`/break-and-wait 2h`**, **`90m`** or **`1h30m`**.")


def cmd_break(ctx: TurnContext) -> None:
    wait_mode = ctx.cmd_name == "break-and-wait"
    until = parse_break_until(ctx.clean_prompt) if wait_mode else None
    if wait_mode and until is None:
        _finish_turn(ctx, "/break-and-wait", f"### `/break-and-wait`\n- Could not read a time from `{ctx.clean_prompt or '(empty)'}`.\n- {BREAK_USAGE}",
                     project_status=False)
        return
    title = f"/{ctx.cmd_name}"
    cp = load_checkpoint(ctx.cwd)
    if cp and cp.get("state") == STATE_RUNNING and _owner_alive(cp.get("pid")):
        write_break_request(ctx.cwd, "break", until, source="zed")
        _finish_turn(ctx, title, f"### ☕ Break requested\n- The run in agent process pid `{cp.get('pid')}` pauses after its current step"
                     + (f" and continues at **{fmt_clock(until)}**." if until else ".") + " Progress is saved.", project_status=False)
        return
    if cp and cp.get("state") in RESUMABLE_STATES and remaining_issues(cp):
        cp["break_until"] = until
        cp["break_source"] = "zed"
        set_checkpoint_state(ctx.cwd, cp, STATE_ON_BREAK, note=f"break until {fmt_clock(until)}" if until else "break")
        write_status(ctx.cwd, STATE_ON_BREAK, {"command": title, "run_id": cp.get("run_id"), "resume_at": until,
                                                "processed_issues": cp.get("processed", []),
                                                "remaining_issues": remaining_issues(cp), "session_id": ctx.session_id})
        append_session_status(ctx.cwd, ctx.session_id, STATE_ON_BREAK, {"command": title, "resume_at": until})
        saved = sum(len((p or {}).get("completed") or {}) for p in (cp.get("issues_progress") or {}).values())
        send_chunk(ctx.session_id, break_summary(cp, saved, until))
        if until and wait_out_break(ctx, until):
            reload_if_source_changed(ctx.session_id, "/resume now")
            resume = load_checkpoint(ctx.cwd)
            if resume and remaining_issues(resume):
                resume["break_until"] = None
                _BREAK.clear()
                _run_backlog(ctx, resume=resume)
        return
    if until:
        _finish_turn(ctx, title, "### `/break-and-wait`\n- No run is active or resumable, so there is nothing to pause. "
                     "Start one with **`/all-issues`** (you can `/break-and-wait` it any time).", project_status=False)
        return
    _finish_turn(ctx, title, "### `/break`\n- No run is active — the team is already idle. You can edit the server files now; "
                 "it reloads itself on your next message.", project_status=False)



# ==============================================================================
# /groom: one-time rewrite of the whole backlog (Triage → Curators in parallel)
# ==============================================================================
#
# 1. Triage (one agent sees ALL issues): priority per issue from the AGENTS.md rules, duplicates, order.
# 2. Curators (several in parallel, one lane per issue on the dashboard) rewrite every issue that was never
#    curated: structure, labels, priority, sub-issues, a comment about what changed.
# 3. Issues that are already curated or resolved are LOCKED: their title and body are never rewritten again.
#    The team only comments on them — a priority suggestion when the triage disagrees, and an addendum when
#    humans added information in comments since the issue was curated.

GROOM_DELIM = "---TRIAGE_JSON---"
_PRIORITY_LABELS = ("priority: high", "priority: medium", "priority: low")
_TEAM_COMMENT_HINTS = ("acp-team", "agent team", "✏️ curated", "✍️ **writer", "🗂️ **triage", "📌 **addendum")


def _issue_is_locked(body: str) -> bool:
    return CURATED_MARK in body or RESOLVED_MARK in body


def _current_priority(labels: list) -> str | None:
    names = [str(l.get("name") if isinstance(l, dict) else l) for l in labels or []]
    return next((n.split(":", 1)[1].strip() for n in names if n in _PRIORITY_LABELS), None)


def groom_triage(cwd: str, issues: list[dict], agents_rules: str, pool: "EndpointPool", tracker: "TeamTracker",
                 label: str, live_dir: Path) -> dict[int, dict]:
    """One agent ranks the whole backlog. Returns {number: {priority, reason, duplicate_of, rank}}."""
    listing = "\n\n".join(
        f"#{i['number']} [{', '.join(l.get('name', '') for l in i.get('labels') or [])}] "
        f"(opened {str(i.get('createdAt') or '')[:10]}) {i.get('title')}\n{_one_line(str(i.get('body') or ''), 500)}"
        for i in issues)
    prompt = f"""You are the TRIAGE lead of an engineering team. Weigh the priority of EVERY open issue below
consistently, using the repository's priority rules if it has them (otherwise: security, data loss, fatal errors,
broken main flows = high; noticeable flaws and clear feature gaps = medium; nice-to-have/cosmetic = low).
Also give each issue a provisional CATEGORY (BUGFIX, FEATURE, TWEAK, UI, PERFORMANCE, SECURITY, DOCS, REFACTOR,
TESTS, CHORE — or the repository's own list) and point out clear duplicates. Do not invent facts.

<ISSUES>
{listing[:60000]}
</ISSUES>
<REPOSITORY_RULES>
{agents_rules[:8000]}
</REPOSITORY_RULES>

One short paragraph about the backlog, then {GROOM_DELIM} and JSON only:
{{"issues": [{{"number": 12, "priority": "high|medium|low", "category": "BUGFIX", "reason": "one sentence", "duplicate_of": null}}],
  "order": [12, 7, 3]}}"""
    tracker.set_slot("scout", label, "pending", f"Weighing the priority of {len(issues)} issue(s)", "running",
                     ctx_used=estimate_tokens(prompt), ctx_max=200000)
    tracker.link(TeamTracker.HUB, "scout", f"Triage {len(issues)} open issue(s)", kind="assign")
    out: dict[int, dict] = {}
    try:
        order = pool.order_for(["claude", "open_ai", "gemini", "opencode", "openrouter"])
        prov, answer, _ = pool.call_llm(order, prompt, workdir=cwd, thinking_level="medium",
                                        live_log_path=live_dir / "triage--scout.log")
        raw = answer.split(GROOM_DELIM, 1)[1] if GROOM_DELIM in answer else answer
        plan = next((c for c in _json_candidates(raw) if "issues" in c), {})
        rank = {int(n): i for i, n in enumerate(plan.get("order") or []) if str(n).isdigit()}
        for it in plan.get("issues") or []:
            try:
                n = int(it.get("number"))
            except (TypeError, ValueError):
                continue
            prio = str(it.get("priority") or "").lower().strip()
            if prio in ("high", "medium", "low"):
                cat = str(it.get("category") or "").strip().strip("[]").upper()
                out[n] = {"priority": prio, "reason": str(it.get("reason") or "").strip(),
                          "category": cat if _CATEGORY_RE.match(cat) else None,
                          "duplicate_of": it.get("duplicate_of"), "rank": rank.get(n)}
        tracker.set_slot("scout", label, agent_label_fn(prov, pool.last_model),
                         f"Priorities for {len(out)} issue(s)", "done", ctx_used=0)
    except Exception as exc:  # noqa: BLE001 - curators still run without a triage
        tracker.set_slot("scout", label, "", f"Triage skipped: {_one_line(exc, 80)}", "error", ctx_used=0)
    return out


def _set_priority_label(cwd: str, num: int, current: list, prio: str) -> None:
    want = f"priority: {prio}"
    try:  # labels as they are NOW (the curator may just have added one)
        current = (_gh_json(["issue", "view", str(num), "--json", "labels"], cwd) or {}).get("labels") or current
    except Exception:  # noqa: BLE001
        pass
    names = [str(l.get("name") if isinstance(l, dict) else l) for l in current or []]
    remove = [n for n in names if n in _PRIORITY_LABELS and n != want]
    run_raw(["gh", "label", "create", want, "--color", {"high": "d73a4a", "medium": "fbca04", "low": "0e8a16"}[prio],
             "--description", f"{prio.title()} priority"], cwd=cwd, timeout=30)  # no-op if it exists
    cmd = ["gh", "issue", "edit", str(num), "--add-label", want]
    if remove:
        cmd += ["--remove-label", ",".join(remove)]
    run_raw(cmd, cwd=cwd, timeout=60)


def groom_locked_issue(cwd: str, issue: dict, triage: dict, pool: "EndpointPool", tracker: "TeamTracker",
                       label: str, live_dir: Path, lp: str) -> str:
    """Already curated/resolved: comments only (priority suggestion, addendum from new human comments)."""
    num = int(issue["number"])
    try:
        data = _gh_json(["issue", "view", str(num), "--json", "body,labels,comments"], cwd) or {}
    except Exception as exc:  # noqa: BLE001
        return f"could not read: {_one_line(exc, 80)}"
    body = str(data.get("body") or "")
    notes: list[str] = []
    tracker.set_slot("curator", label, "GitHub", f"#{num} is locked (curated) — comments only", "running", ctx_used=0)
    # 1) Priority: suggest, never overwrite a curated issue's labels silently.
    cur = _current_priority(data.get("labels") or [])
    if triage.get("priority") and cur != triage["priority"] and RESOLVED_MARK not in body:
        said = f"priority: {triage['priority']}** (currently {cur})"
        if cur is None:
            _set_priority_label(cwd, num, data.get("labels") or [], triage["priority"])
            notes.append(f"priority set to {triage['priority']}")
        elif any(said in str(c.get("body") or "") for c in data.get("comments") or []):
            notes.append(f"priority suggestion ({triage['priority']}) already posted")
        else:
            run_raw(["gh", "issue", "comment", str(num), "--body",
                     f"🗂️ **Triage:** I would rate this **priority: {triage['priority']}** (currently {cur}) — "
                     f"{triage.get('reason') or ''}\n\n<sub>Not changed automatically because the issue is already curated. "
                     f"Swap the label if you agree.</sub>"], cwd=cwd, timeout=60)
            notes.append(f"suggested priority {triage['priority']} (is {cur})")
    # 2) Addendum: humans added information after curation → one consolidated comment, body untouched.
    m = re.search(r"Curated by the agent team · (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", body)
    since = m.group(1) if m else ""
    fresh = [c for c in data.get("comments") or []
             if str(c.get("createdAt") or "")[:16].replace("T", " ") > since
             and not any(h in str(c.get("body") or "").lower() for h in _TEAM_COMMENT_HINTS)]
    already = any("📌 **addendum" in str(c.get("body") or "").lower() and
                  str(c.get("createdAt") or "") >= max(str(f.get("createdAt") or "") for f in fresh)
                  for c in data.get("comments") or []) if fresh else True
    if fresh and not already and RESOLVED_MARK not in body:
        convo = "\n".join(f"- {c.get('author', {}).get('login', '?')}: {_one_line(str(c.get('body') or ''), 600)}" for c in fresh[-10:])
        prompt = f"""Issue #{num} was already rewritten into a clear spec (below). People added comments afterwards.
Summarise ONLY what the new comments add or change for the work (new requirements, corrections, decisions,
reproduction details) as a short Markdown list. If they add nothing actionable, answer exactly: NOTHING.

<SPEC>
{body[:8000]}
</SPEC>
<NEW_COMMENTS>
{convo}
</NEW_COMMENTS>"""
        try:
            prov, answer, _ = pool.call_llm(pool.order_for(["claude", "open_ai", "gemini", "opencode"]), prompt,
                                            workdir=cwd, thinking_level="low", live_log_path=live_dir / f"{lp}curator.log")
            text = answer.strip()
            if text and "NOTHING" not in text[:40].upper():
                run_raw(["gh", "issue", "comment", str(num), "--body",
                         f"📌 **Addendum** (from the discussion since this issue was curated — the spec above stays as it is):\n\n{text}"],
                        cwd=cwd, timeout=60)
                notes.append("addendum from new comments")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"addendum skipped ({_one_line(exc, 60)})")
    summary = "; ".join(notes) or "nothing to add"
    tracker.set_slot("curator", label, "GitHub", f"#{num} locked · {summary}", "done", ctx_used=0)
    return "🔒 locked — " + summary


def _board_items(cwd: str, include_closed: bool) -> tuple[list[dict] | None, str | None]:
    """Items of the repository's project board (None when the repo has no board)."""
    board = ProjectBoard(cwd, load_team_config(cwd))
    err = board.discover()
    if err or board.project is None:
        return None, err
    err = board.load_items(include_closed=include_closed)
    if err:
        return None, err
    return list(board.items.values()), None


def _add_category_prefix(cwd: str, num: int, title: str, category: str | None) -> bool:
    """Locked issues without a category get just the bracket prefix (the title text stays)."""
    if not category or _TITLE_PREFIX_RE.match(title or ""):
        return False
    new = f"[{category}] {strip_title_prefix(title)}"[:250]
    cmd = ["gh", "issue", "edit", str(num), "--title", new]
    cats = issue_categories(cwd)
    want = cats.get(category)
    if want:  # matching type label; a different provisional type label goes
        try:
            current = {str(l.get("name")) for l in ((_gh_json(["issue", "view", str(num), "--json", "labels"], cwd) or {}).get("labels") or [])}
        except Exception:  # noqa: BLE001
            current = set()
        run_raw(["gh", "label", "create", want, "--color", "%06x" % (hash(want) & 0xFFFFFF),
                 "--description", "type (agent team)"], cwd=cwd, timeout=30)
        cmd += ["--add-label", want]
        wrong = sorted((current & {v for v in cats.values() if v}) - {want})
        if wrong:
            cmd += ["--remove-label", ",".join(wrong)]
    return run_raw(cmd, cwd=cwd, timeout=60)[0] == 0


TITLES_DELIM = "---TITLES_JSON---"


def groom_titles(ctx: "TurnContext", issues: list[dict], agents_rules: str, pool: "EndpointPool", force: bool) -> dict[int, str]:
    """Category + clean title for many issues: batches of 15, up to 3 Writers in parallel, each visible on the
    dashboard (one lane, every renamed issue is a hand-off back to the orchestrator). Titles that already carry
    a category are left alone unless --force."""
    cwd = ctx.cwd
    todo = [i for i in issues if force or not _TITLE_PREFIX_RE.match(str(i.get("title") or ""))]
    results: dict[int, str] = {int(i["number"]): "🔒 already has a category" for i in issues if i not in todo}
    cats = ", ".join(f"[{c}]" for c in issue_categories(cwd))
    live_dir = Path(cwd).resolve() / ".agent-team" / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    names = NameGenerator(seed=int(time.time()) % 100000)
    write_status(cwd, STATE_RUNNING, {"command": "/groom titles", "issue_label": f"Titles of {len(todo)} issue(s)",
                                      "phase": "groom", "agents": [], "interactions": [], "lanes": {},
                                      "session_id": ctx.session_id}, fresh=True)
    tracker = TeamTracker(session_id=ctx.session_id, cwd=cwd, issue_label="Titles", thinking_level=ctx.thinking_level,
                          lane_key="titles", lane_meta={"issue_number": None, "title": f"Titles · {len(todo)} issue(s)",
                                                        "state": STATE_RUNNING, "started_at": _now_iso(),
                                                        "log_prefix": "titles--", "kind": "groom"}, compact=True)
    batches = [todo[i:i + 15] for i in range(0, len(todo), 15)]
    lock = threading.Lock()

    def run_batch(k: int, batch: list[dict]) -> None:
        slot = f"worker-titles-{k + 1}"
        label = f"Writer {names.next_name()}"
        with lock:
            tracker.personas[slot] = "writer"
            tracker.set_slot(slot, label, "pending", f"Titles for #{batch[0]['number']}–#{batch[-1]['number']} ({len(batch)})",
                             "running", ctx_used=0, ctx_max=200000)
            tracker.link(TeamTracker.HUB, slot, f"Rename {len(batch)} issue(s)", kind="assign")
        listing = "\n".join(f"#{i['number']} [{', '.join(l.get('name', '') for l in i.get('labels') or [])}] {i.get('title')} — "
                            f"{_one_line(str(i.get('body') or ''), 280)}" for i in batch)
        prompt = f"""Rewrite the TITLES of these GitHub issues. Each title: one CATEGORY in uppercase brackets, then a short,
specific, imperative title (max ~70 characters) that says what the change is about. Keep the author's meaning,
do not invent scope. Categories: {cats} (or the repository's own list from the rules below).
Example: "[BUGFIX] Stop the settings menu from jumping on scroll".

<ISSUES>
{listing}
</ISSUES>
<REPOSITORY_RULES>
{agents_rules[:4000]}
</REPOSITORY_RULES>

Answer with {TITLES_DELIM} and JSON only: {{"titles": [{{"number": 12, "category": "BUGFIX", "title": "…without the prefix…"}}]}}"""
        try:
            prov, answer, _ = pool.call_llm(pool.order_for(["claude", "open_ai", "gemini", "opencode"]), prompt, workdir=cwd,
                                            thinking_level="low", live_log_path=live_dir / f"titles--{slot}.log")
            raw = answer.split(TITLES_DELIM, 1)[1] if TITLES_DELIM in answer else answer
            plan = next((c for c in _json_candidates(raw) if "titles" in c), {})
        except RunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            with lock:
                for i in batch:
                    results[int(i["number"])] = f"❌ {_one_line(exc, 80)}"
                tracker.set_slot(slot, label, "", f"Failed: {_one_line(exc, 70)}", "error", ctx_used=0)
            return
        by_num = {int(i["number"]): i for i in batch}
        done = 0
        for it in plan.get("titles") or []:
            try:
                n = int(it.get("number"))
            except (TypeError, ValueError):
                continue
            cat = str(it.get("category") or "").strip().strip("[]").upper()
            title = strip_title_prefix(str(it.get("title") or ""))
            if n not in by_num or not _CATEGORY_RE.match(cat) or not title:
                continue
            new = f"[{cat}] {title}"[:250]
            if new == by_num[n].get("title"):
                with lock:
                    results[n] = "unchanged"
                continue
            ok = run_raw(["gh", "issue", "edit", str(n), "--title", new], cwd=cwd, timeout=60)[0] == 0
            done += ok
            with lock:
                results[n] = f"✏️ {new}" if ok else "❌ could not edit"
                if ok:
                    tracker.link(slot, TeamTracker.HUB, f"#{n} → {new}", kind="deliver")
                tracker.set_slot(slot, label, agent_label_fn(prov, pool.last_model), f"Renamed {done}/{len(batch)} · #{n} → [{cat}]",
                                 "running", ctx_used=0, ctx_max=200000)
            send_chunk(ctx.session_id, f"- `#{n}` {results[n]}\n")
        with lock:
            for n in by_num:
                results.setdefault(n, "no answer for this issue")
            tracker.set_slot(slot, label, agent_label_fn(prov, pool.last_model), f"Renamed {done} of {len(batch)} issue(s)",
                             "done", ctx_used=0)

    try:
        with ThreadPoolExecutor(max_workers=max(1, min(3, len(batches)))) as ex:
            for f in [ex.submit(run_batch, k, b) for k, b in enumerate(batches)]:
                f.result()
    finally:
        tracker.lane_meta.update(state=STATE_FINISHED, verdict="GROOMED")
        tracker._sync_status_file()
        write_status(cwd, STATE_FINISHED, {"command": "/groom titles", "phase": "done"})
    return results


ARCHIVE_DELIM = "---RESOLUTION_JSON---"


def groom_archive_issue(cwd: str, issue: dict, agents_rules: str, pool: "EndpointPool", tracker: "TeamTracker",
                        label: str, live_dir: Path, lp: str, force: bool) -> str:
    """A Done issue becomes documentation: category + title + Summary/Root cause/What changed/Verification,
    reconstructed from the issue, its comments, the commits that mention it and the PRs that closed it."""
    num = int(issue["number"])
    try:
        data = _gh_json(["issue", "view", str(num), "--json", "title,body,comments,labels,state,url"], cwd) or {}
    except Exception as exc:  # noqa: BLE001
        return f"❌ could not read: {_one_line(exc, 80)}"
    body = str(data.get("body") or "")
    if RESOLVED_MARK in body and not force:
        tracker.set_slot("curator", label, "GitHub", f"#{num} already documented", "done", ctx_used=0)
        return "🔒 already documented"
    tracker.set_slot("curator", label, "pending", f"Documenting finished #{num}", "running", ctx_used=0, ctx_max=200000)
    tracker.link(TeamTracker.HUB, "curator", f"Archive #{num}: document what was done", kind="assign")
    _, log_out, _ = run_raw(["git", "log", "--all", "-E", f"--grep=#{num}\\b", "--format=%h %s", "-n", "20"], cwd=cwd, timeout=60)
    subjects = [l.split(" ", 1)[1] for l in log_out.splitlines() if " " in l]
    shas = [l.split(" ", 1)[0] for l in log_out.splitlines() if l.strip()][:8]
    stat = ""
    if shas:
        _, stat, _ = run_raw(["git", "show", "--stat", "--format=%h %s", *shas], cwd=cwd, timeout=60)
    prs = ""
    try:
        refs = (_gh_json(["issue", "view", str(num), "--json", "closedByPullRequestsReferences"], cwd) or {})
        prs = "\n".join(f"{p.get('url')} — {p.get('title')}" for p in refs.get("closedByPullRequestsReferences") or [])
    except Exception:  # noqa: BLE001
        pass
    comments = "\n".join(f"- {c.get('author', {}).get('login', '?')}: {_one_line(str(c.get('body') or ''), 500)}"
                         for c in (data.get("comments") or [])[-12:])
    cats = "\n".join(f"- [{k}]" for k in issue_categories(cwd))
    prompt = f"""You are the WRITER of an engineering team. Issue #{num} is DONE (state: {data.get('state')}).
Turn it into documentation of what was actually done, using ONLY the evidence below (comments, commits, PRs).
Do not invent changes; if the evidence is thin, say so in the summary and keep lists short.

CATEGORIES (one; the repository's own list wins):
{cats}

<ISSUE title="{strip_title_prefix(str(data.get('title') or ''))}">
{body[:6000]}
</ISSUE>
<COMMENTS>
{comments or '(none)'}
</COMMENTS>
<COMMITS mentioning #{num}>
{chr(10).join(subjects) or '(none found)'}
</COMMITS>
<DIFF_STAT>
{stat[:5000]}
</DIFF_STAT>
<CLOSING_PULL_REQUESTS>
{prs or '(none found)'}
</CLOSING_PULL_REQUESTS>
<REPOSITORY_RULES>
{agents_rules[:4000]}
</REPOSITORY_RULES>

One sentence of reasoning, then {ARCHIVE_DELIM} and JSON only:
{{"category": "BUGFIX", "reason": "…", "title": "short title WITHOUT prefix", "type_label": "existing type label or empty",
  "summary": "…", "root_cause": "bugs only, else empty", "what_changed": [{{"path": "…", "what": "…"}}],
  "verification": ["only checks the evidence shows"], "not_verified": []}}"""
    try:
        prov, answer, _ = pool.call_llm(pool.order_for(["claude", "open_ai", "gemini", "opencode"]), prompt, workdir=cwd,
                                        thinking_level="low", live_log_path=live_dir / f"{lp}curator.log")
        raw = answer.split(ARCHIVE_DELIM, 1)[1] if ARCHIVE_DELIM in answer else answer
        plan = next((c for c in _json_candidates(raw) if "category" in c), {})
    except Exception as exc:  # noqa: BLE001
        tracker.set_slot("curator", label, "", f"#{num}: {_one_line(exc, 80)}", "error", ctx_used=0)
        return f"❌ {_one_line(exc, 100)}"
    cat = str(plan.get("category") or "").strip().strip("[]").upper()
    if not _CATEGORY_RE.match(cat):
        cat = category_from_commits(subjects)
    res = {
        "category": cat, "reason": str(plan.get("reason") or "from the issue history"),
        "title": strip_title_prefix(str(plan.get("title") or data.get("title") or "")),
        "type_label": str(plan.get("type_label") or "").strip() or issue_categories(cwd).get(cat, ""),
        "summary": plan.get("summary") or "", "root_cause": plan.get("root_cause") or "",
        "what_changed": plan.get("what_changed") or [], "verification": plan.get("verification") or [],
        "not_verified": plan.get("not_verified") or [], "subjects": subjects[:15], "stat": "",
        "issue_body": body, "by": agent_label_fn(prov, pool.last_model),
    }
    pr_url = prs.split(" — ", 1)[0] if prs else ""
    note = apply_resolution_to_issue(cwd, num, res, pr_url, [])
    tracker.set_slot("curator", label, res["by"], f"#{num} → [{cat}] {res['title'][:50]}", "done", ctx_used=0)
    return f"📚 [{cat}] documented" + ("" if note.startswith("[") else f" ({note})")


def cmd_groom(ctx: TurnContext) -> None:
    """`/groom [open | archive | titles | all] [<numbers…>] [--force]`
    (no sub-command) issues with the backlog label · open: every open issue · archive: board items in Done ·
    titles: category + title for every open board issue · all: open + archive. Rewritten issues are locked."""
    cwd = ctx.cwd
    words = ctx.clean_prompt.replace(",", " ").lower().split()
    force = "--force" in words
    sub = next((w for w in words if w in ("open", "archive", "titles", "all")), "")
    nums = [int(w.lstrip("#")) for w in words if w.lstrip("#").isdigit()]
    cfg = load_team_config(cwd)
    send_chunk(ctx.session_id, f"### 🧹 `/groom{(' ' + sub) if sub else ''}`{' --force' if force else ''}\n")
    team_dir = Path(cwd).resolve() / ".agent-team"
    live_dir = team_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    pool = EndpointPool(cwd=cwd, active_providers=cfg.get("active_providers"))
    ensure_capacity(ctx.session_id, cwd, pool)
    agents_filename, agents_rules = load_agents_md(cwd)
    names = NameGenerator(seed=int(time.time()) % 100000)

    def list_open(label: str) -> list[dict]:
        cmd = ["gh", "issue", "list", "--state", "open", "--limit", "300", "--json", "number,title,body,labels,createdAt,url"]
        if label not in ("*", "all"):
            cmd += ["--label", label]
        code, out, err = run_raw(cmd, cwd=cwd, timeout=60)
        if code != 0:
            raise RuntimeError(f"Could not list issues: {_one_line(err or out, 200)}")
        return json.loads(out or "[]")

    # ---- titles only -------------------------------------------------------------
    if sub == "titles":
        items, err = _board_items(cwd, include_closed=False)
        issues = items if items is not None else list_open("*")
        src = "the project board" if items is not None else f"all open issues (no project board: {err or 'none found'})"
        if nums:
            issues = [i for i in issues if int(i["number"]) in nums]
        send_chunk(ctx.session_id, f"- Titles of {len(issues)} open issue(s) from {src}\n")
        res = groom_titles(ctx, issues, agents_rules, pool, force)
        rows = ["| Issue | Result |", "| :--- | :--- |"] + [f"| #{n} | {r} |" for n, r in sorted(res.items())]
        _finish_turn(ctx, "/groom titles", "\n".join(rows) + ("\n\nTitles that already had a category were kept — "
                     "`/groom titles --force` rewrites them too." if not force else ""), project_status=False)
        return

    open_issues: list[dict] = []
    archive: list[dict] = []
    if sub in ("", "open", "all"):
        open_issues = list_open("*" if sub in ("open", "all") or nums else backlog_label(cwd, cfg))
    if sub in ("archive", "all"):
        items, err = _board_items(cwd, include_closed=True)
        if items is None:
            send_chunk(ctx.session_id, f"- ⚠️ No project board found ({err or 'none'}): `archive` needs one.\n")
        else:
            archive = [i for i in items if str(i.get("status") or "").strip().lower() in ProjectBoard.DONE_NAMES]
    if nums:
        open_issues = [i for i in open_issues if int(i["number"]) in nums]
        archive = [i for i in archive if int(i["number"]) in nums]
    open_nums = {int(i["number"]) for i in open_issues}
    archive = [i for i in archive if int(i["number"]) not in open_nums or i.get("state") != "OPEN"]
    if not open_issues and not archive:
        _finish_turn(ctx, "/groom", "- Nothing to groom for this selection.", project_status=False)
        return
    send_chunk(ctx.session_id, f"- {len(open_issues)} open issue(s) to curate · {len(archive)} finished (Done) issue(s) to document\n")
    write_status(cwd, STATE_RUNNING, {"command": "/groom", "issue_label": f"Grooming {len(open_issues) + len(archive)} issue(s)",
                                      "phase": "groom", "agents": [], "interactions": [], "lanes": {},
                                      "session_id": ctx.session_id}, fresh=True)
    if force:
        cfg["curator_force"] = True
        save_team_config(cwd, cfg)

    triage: dict[int, dict] = {}
    if open_issues:
        hub = TeamTracker(session_id=ctx.session_id, cwd=cwd, issue_label="Triage", thinking_level=ctx.thinking_level,
                          lane_key="triage", lane_meta={"issue_number": None, "title": "Backlog triage", "state": STATE_RUNNING,
                                                        "started_at": _now_iso(), "log_prefix": "triage--"}, compact=True)
        triage = groom_triage(cwd, open_issues, agents_rules, pool, hub, f"Triage {names.next_name()}", live_dir)
        hub.lane_meta.update(state=STATE_FINISHED, verdict="GROOMED")
        hub._sync_status_file()
        if triage:
            send_chunk(ctx.session_id, "- 🗂️ Triage: " + ", ".join(
                f"#{n} {v['priority']}" + (f" [{v['category']}]" if v.get("category") else "")
                for n, v in sorted(triage.items(), key=lambda kv: (kv[1].get('rank') is None, kv[1].get('rank') or 0))[:25]) + "\n")

    results: dict[int, str] = {}
    lock = threading.Lock()

    def lane(num: int, title: str, url: str) -> "TeamTracker":
        tr = TeamTracker(session_id=ctx.session_id, cwd=cwd, issue_label=f"#{num}", thinking_level=ctx.thinking_level,
                         lane_key=str(num), lane_meta={"issue_number": num, "title": title, "url": url, "state": STATE_RUNNING,
                                                       "started_at": _now_iso(), "log_prefix": f"i{num}--", "kind": "groom"},
                         compact=True)
        tr.personas["curator"] = "curator"
        return tr

    def finish(tr: "TeamTracker", num: int, res: str, ok: bool) -> None:
        tr.lane_meta.update(state=STATE_FINISHED if ok else STATE_ABORTED, verdict="GROOMED" if ok else "ABORTED_ERROR")
        tr._sync_status_file()
        with lock:
            results[num] = res
        send_chunk(ctx.session_id, f"- `#{num}` {res}\n")

    def groom_open(issue: dict) -> None:
        num = int(issue["number"])
        tr = lane(num, issue.get("title") or "", issue.get("url", ""))
        tri = triage.get(num, {})
        try:
            try:
                live = _gh_json(["issue", "view", str(num), "--json", "body,title"], cwd) or {}
            except Exception:  # noqa: BLE001
                live = {"body": issue.get("body"), "title": issue.get("title")}
            live_body, live_title = str(live.get("body") or ""), str(live.get("title") or "")
            if _issue_is_locked(live_body) and not force:
                res = groom_locked_issue(cwd, issue, tri, pool, tr, f"Curator {names.next_name()}", live_dir, f"i{num}--")
                if _add_category_prefix(cwd, num, live_title, tri.get("category")):
                    res += f" · category [{tri['category']}] added"
            else:
                hint = ""
                if tri:
                    hint = (f"\nTRIAGE DECISION for this issue: priority {tri['priority']}"
                            + (f", provisional category [{tri['category']}]" if tri.get("category") else "")
                            + f" — {tri.get('reason')}. Use exactly that priority label and remove other priority labels.")
                hint += ("\nCATEGORY: decide one category for this issue and return it in \"category\"; the title itself "
                         "must NOT contain brackets (the team adds \"[CATEGORY] \" in front).")
                curated = curate_issue(cwd=cwd, session_id=ctx.session_id, issue=issue, all_issues=open_issues,
                                       agents_rules=agents_rules, pool=pool, tracker=tr, label=f"Curator {names.next_name()}",
                                       live_dir=live_dir, lp=f"i{num}--", provider=None, thinking_level=ctx.thinking_level,
                                       hint=hint, categorize=True)
                if tri:
                    _set_priority_label(cwd, num, issue.get("labels") or [], tri["priority"])
                changed = str(curated.get("body") or "") != live_body
                now_title = str((_gh_json(["issue", "view", str(num), "--json", "title"], cwd) or {}).get("title") or "")
                if _add_category_prefix(cwd, num, now_title, tri.get("category")):  # curator answered without one
                    now_title = f"[{tri['category']}] {strip_title_prefix(now_title)}"
                res = (f"✏️ {now_title}" if changed else "unchanged (already clear)") + (f" · priority {tri['priority']}" if tri else "")
            finish(tr, num, res, True)
        except RunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            finish(tr, num, f"❌ {_one_line(exc, 120)}", False)

    def groom_done(issue: dict) -> None:
        num = int(issue["number"])
        tr = lane(num, issue.get("title") or "", issue.get("url", ""))
        tr.personas["curator"] = "writer"
        try:
            res = groom_archive_issue(cwd, issue, agents_rules, pool, tr, f"Writer {names.next_name()}", live_dir, f"i{num}--", force)
            finish(tr, num, res, not res.startswith("❌"))
        except RunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            finish(tr, num, f"❌ {_one_line(exc, 120)}", False)

    parallel = max(1, int(cfg.get("groom_parallel") or os.environ.get("ACP_GROOM_PARALLEL") or 2))
    ordered = sorted(open_issues, key=lambda i: (triage.get(int(i["number"]), {}).get("rank") is None,
                                                 triage.get(int(i["number"]), {}).get("rank") or 0))
    try:
        with ThreadPoolExecutor(max_workers=parallel) as ex:
            futures = [ex.submit(groom_open, i) for i in ordered] + [ex.submit(groom_done, i) for i in archive]
            for f in futures:
                f.result()
    finally:
        if force:
            cfg = load_team_config(cwd)
            cfg.pop("curator_force", None)
            save_team_config(cwd, cfg)
    write_status(cwd, STATE_FINISHED, {"command": "/groom", "phase": "done"})
    rows = ["| Issue | Priority | Result |", "| :--- | :--- | :--- |"]
    for i in ordered + archive:
        n = int(i["number"])
        rows.append(f"| #{n} {_one_line(str(i.get('title') or ''), 45)} | {triage.get(n, {}).get('priority', '–')} | {results.get(n, '–')} |")
    _finish_turn(ctx, "/groom", "\n".join(rows) + "\n\nRewritten issues are now 🔒 locked: later runs only comment on them. "
                 "`--force` rewrites them anyway · `/groom titles` fixes titles only · `/groom archive` documents Done issues.",
                 {"groomed": len(results)}, project_status=False)


# ==============================================================================
# Continuous backlog: rounds, the Horizon end-node, model probes, waiting for capacity
# ==============================================================================
#
# /work → "Whole backlog" runs issues easiest-first, up to three at once. When a round ends, the
# HORIZON (the end-node on the dashboard, wired back to the orchestrator) looks at the backlog again:
# open issues that were not attempted yet start the next round; an empty backlog ends the session.
# Before each round every recruited model is probed with a one-word chat; models that do not answer are
# left out (quota errors block them until their reset). With no model available the team waits.

STRATEGY_CONTINUOUS = "continuous"
HORIZON_FILE = "horizon.json"
_ROUNDS: dict = {"active": False, "attempted": set(), "round": 0}
PROBE_PROMPT = "Connectivity check from the agent team. Reply with exactly the word: OK"


def write_horizon(cwd: str, state: str, text: str, **extra: object) -> None:
    """End-node state for the dashboard: checking | next | clear | waiting | stopped."""
    try:
        _atomic_write_json(Path(cwd).resolve() / ".agent-team" / HORIZON_FILE, {
            "state": state, "text": text, "round": _ROUNDS.get("round", 0),
            "attempted": sorted(_ROUNDS.get("attempted") or []), "ts": time.time(), **extra,
        })
    except OSError:
        pass


def delivery_mode(cwd: str) -> str:
    """'pr' (draft pull requests, default) or 'push' (straight to the default branch)."""
    val = (os.environ.get("ACP_DELIVERY") or str(load_team_config(cwd).get("delivery") or "pr")).strip().lower()
    return "push" if val in ("push", "direct", "direct-push") else "pr"


def _sleep_until(until: float, on_tick: Callable[[float], None] | None = None) -> None:
    """Interruptible wait (cancel/shutdown raise RunCancelled)."""
    while time.time() < until:
        if _CANCEL_EVENT.is_set() or _SHUTDOWN_EVENT.is_set():
            raise RunCancelled("Cancelled while waiting for models.")
        if on_tick:
            on_tick(until - time.time())
        time.sleep(min(2.0, max(0.05, until - time.time())))


def probe_models(pool: "EndpointPool", cwd: str, force: bool = False) -> list[tuple[str, bool, str]]:
    """Chats once with every recruited model ('OK?'). Working ones stay available; quota errors block the
    provider until its reset; other failures leave it out of this round. Cached for 10 minutes."""
    now = time.time()
    if not force and now - getattr(pool, "_probed_at", 0) < 600:
        return getattr(pool, "_probe_results", [])
    usage = (load_provider_usage(cwd, pool.active_providers).get("providers") or {})
    roster = _normalize_providers(pool.active_providers) or list(DEFAULT_PROVIDERS)
    results: list[tuple[str, bool, str]] = []
    lock = threading.Lock()

    def one(name: str) -> None:
        st = pool.endpoints.get(name)
        if st is None or not st.cli_path:
            return
        info = usage.get(name) or {}
        if info.get("quota_blocked"):
            until = info.get("blocked_until")
            pool.mark_down(name, "Quota/token/auth issue: still blocked")
            with lock:
                results.append((name, False, f"limit reached, retry {fmt_clock(until)}" if until else "limit reached"))
            return
        if name == "local":
            ok = ensure_ollama_running(wait=10) and (local_model(cwd) or "") in local_installed_models()
            note = (local_model(cwd) or "no model") if ok else "Ollama not running"
            big = next((c for c in LOCAL_CANDIDATES if c["tag"] == local_model(cwd)), None)
            if ok and big and big["size_gb"] > system_memory_gb() * 0.3:
                note += " ⚠️ large for this Mac (swap) — `/setup local qwen3.5:4b`"
            with lock:
                results.append((name, ok, note))
            if not ok:
                pool.mark_down(name, "Probe failed: Ollama not running")
            return
        built = pool._build_command(name, st.cli_path or st.cli, PROBE_PROMPT, "low", None)
        if built is None:
            return
        cmd, parser = built
        t0 = time.time()
        try:
            code, out, err = _stream_cli_output(cmd=cmd, cwd=cwd, timeout=int(os.environ.get("ACP_PROBE_TIMEOUT", "120")),
                                                parser=parser, provider=name)
        except Exception as exc:  # noqa: BLE001
            code, out, err = 1, "", str(exc)
        limits = getattr(parser, "rate_limits", {}) or ({} if name != "open_ai" else codex_rollout_limits(t0))
        record_reported_limits(cwd, name, limits, f"{name} probe")
        reason = f"{err}\n{out}".strip()
        if code == 0:  # the CLI answered and exited cleanly (structured parsers may hold the text back)
            st.available, st.reason = True, ""
            msg = f"{time.time() - t0:.0f}s"
            if limits.get("5h"):
                msg += f" · 5h {limits['5h']['pct']:.0f}%"
            with lock:
                results.append((name, True, msg))
        elif pool.looks_like_quota_or_auth_failure(reason):
            record_provider_usage(cwd=cwd, provider=name, tokens_used=0, status="quota_error", note=reason)
            pool.mark_down(name, f"Quota/token/auth issue: {reason}")
            with lock:
                results.append((name, False, "limit reached · " + _one_line(reason, 80)))
        else:
            pool.mark_down(name, f"Probe failed: {_one_line(reason, 200)}", cooldown=code != 127)
            with lock:
                results.append((name, False, _one_line(reason or f"exit {code}", 90)))

    threads = [threading.Thread(target=one, args=(n,), daemon=True) for n in roster if n in pool.endpoints]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    pool._probed_at, pool._probe_results = time.time(), sorted(results)
    return pool._probe_results


def next_unblock_time(pool: "EndpointPool", cwd: str) -> float | None:
    usage = (load_provider_usage(cwd, pool.active_providers).get("providers") or {})
    times = [float(usage[p]["blocked_until"]) for p in _normalize_providers(pool.active_providers)
             if p != "local" and isinstance((usage.get(p) or {}).get("blocked_until"), (int, float))]
    future = [t for t in times if t > time.time()]
    return min(future) if future else None


def ensure_capacity(session_id: str, cwd: str, pool: "EndpointPool") -> None:
    """Probe the models; with none available wait (quota resets, or 15 min) and probe again."""
    if load_team_config(cwd).get("probe_models", True) is False:
        return
    rounds_waited = 0
    while True:
        results = probe_models(pool, cwd, force=rounds_waited > 0)
        if results:
            send_chunk(session_id, f"- 🩺 Model check (server {SERVER_VERSION}): " + " · ".join(
                f"{'✅' if ok else '❌'} `{n}` {msg}" for n, ok, msg in results) + "\n")
        workers = [n for n in pool.active_names() if n != "local"]
        if workers:
            return
        until = next_unblock_time(pool, cwd) or time.time() + 900
        until = max(time.time() + 60, min(until + 30, time.time() + 6 * 3600))
        write_horizon(cwd, "waiting", f"No model available · next check {fmt_clock(until)}", until=until)
        send_chunk(session_id, f"- ⏳ **No model is available right now.** Waiting until **{fmt_clock(until)}** "
                               f"({fmt_wait(until - time.time())}), then I check again. Cancel any time.\n")
        _sleep_until(until)
        rounds_waited += 1
        pool._probed_at = 0


def continuous_issue_order(backlog_plan: dict, nums: list[int]) -> list[int]:
    """Easiest first: effort low → medium → high, ties in the triage's ranked order."""
    effort_rank = {"low": 0, "small": 0, "easy": 0, "medium": 1, "high": 2, "large": 2, "heavy": 2}
    ranked = [int(r["number"]) for r in backlog_plan.get("ranked_issues", []) if isinstance(r, dict) and str(r.get("number", "")).isdigit()]
    effort = {int(r["number"]): effort_rank.get(str(r.get("effort", "")).lower(), 1)
              for r in backlog_plan.get("ranked_issues", []) if isinstance(r, dict) and str(r.get("number", "")).isdigit()}
    order = [n for n in ranked if n in nums] + [n for n in nums if n not in ranked]
    return sorted(order, key=lambda n: (effort.get(n, 1), order.index(n)))


def horizon_next_round(ctx: "TurnContext") -> bool:
    """End of a round: True when another round should start."""
    cwd = ctx.cwd
    cp = load_checkpoint(cwd) or {}
    max_attempts = max(1, int(load_team_config(cwd).get("max_attempts") or 3))
    attempts = _ROUNDS.setdefault("attempts", {})
    delivered = {int(n) for n in cp.get("delivered", [])}
    for n in cp.get("processed", []):
        n = int(n)
        if n in delivered:
            _ROUNDS["attempted"].add(n)  # done: a PR is open or it was pushed
        else:
            attempts[n] = attempts.get(n, 0) + 1
            if attempts[n] >= max_attempts:
                _ROUNDS["attempted"].add(n)  # tried max_attempts times: leave it to a human
    if cp.get("state") not in (STATE_FINISHED,):
        write_horizon(cwd, "stopped", f"Stopped after round {_ROUNDS['round']} ({str(cp.get('state') or '?').lower()})")
        return False
    try:
        release_after_round(ctx)  # the Release Steward: is this round a release?
    except Exception as exc:  # noqa: BLE001
        log(f"release after round: {exc}")
    max_rounds = int(load_team_config(cwd).get("max_rounds") or 25)
    write_horizon(cwd, "checking", "Checking the backlog…")
    send_chunk(ctx.session_id, f"\n---\n### 🌅 Horizon · end of round {_ROUNDS['round']}\n- Checking whether the backlog is empty…\n")
    issues, err, _ = fetch_goals(cwd, load_team_config(cwd))
    if err:
        write_horizon(cwd, "stopped", f"Could not read the backlog: {_one_line(err, 80)}")
        send_chunk(ctx.session_id, f"- ❌ Could not read the backlog: {err}\n")
        return False
    open_nums = [int(i["number"]) for i in issues if int(i.get("number") or 0) > 0]
    left = [n for n in open_nums if n not in _ROUNDS["attempted"]]
    retries = [n for n in left if attempts.get(n)]
    retry_later = [n for n in open_nums if n in _ROUNDS["attempted"]]
    if not left:
        exhausted = [n for n in retry_later if attempts.get(n, 0) >= max_attempts]
        for n in exhausted:  # say so once on GitHub, with the last error, instead of only in Zed
            if not _ROUNDS.setdefault("told", set()).__contains__(n):
                _ROUNDS["told"].add(n)
                why = (cp.get("failed") or {}).get(str(n)) or "the review asked for changes each time"
                run_raw(["gh", "issue", "comment", str(n), "--body",
                         f"🧭 **Agent team:** tried this {max_attempts}× without an approved result ({why}). "
                         "It probably needs a clearer spec or a decision — reply here and run `/work` again."],
                        cwd=cwd, timeout=60)
        msg = "Backlog clear 🎉" if not open_nums else f"Done · {len(retry_later)} issue(s) after {max_attempts} tries"
        write_horizon(cwd, "clear", msg, open=len(open_nums))
        send_chunk(ctx.session_id, f"- {'🎉 **The backlog is empty.**' if not open_nums else '✅ Every open issue was attempted this session.'}"
                                   + (f" Still open (attempted, need a look): {', '.join(f'#{n}' for n in retry_later)}" if retry_later else "")
                                   + "\n")
        return False
    if _ROUNDS["round"] >= max_rounds:
        write_horizon(cwd, "stopped", f"Stopped after {max_rounds} rounds (max_rounds)")
        send_chunk(ctx.session_id, f"- Stopping after {max_rounds} rounds (`max_rounds` in config).\n")
        return False
    start = time.time() + 8
    write_horizon(cwd, "next", f"Round {_ROUNDS['round'] + 1} · {len(left)} open", open=len(left), until=start)
    send_chunk(ctx.session_id, f"- 🔁 **{len(left)} open issue(s) left** ({', '.join(f'#{n}' for n in left[:12])}"
                               f"{' …' if len(left) > 12 else ''}): round {_ROUNDS['round'] + 1} starts in a few seconds, easiest first"
                               + (f" · retrying {', '.join(f'#{n} ({attempts[n] + 1}/{max_attempts})' for n in retries[:8])} with the last review's feedback" if retries else "")
                               + ".\n")
    _sleep_until(start)
    if _BREAK.requested.is_set():
        write_horizon(cwd, "stopped", "Paused for a break")
        return False
    return True


def horizon_summary(ctx: "TurnContext") -> None:
    """End of a one-off run (quick wins, sweep, …): Horizon shows what is left and how to go on."""
    cp = load_checkpoint(ctx.cwd) or {}
    if cp.get("state") not in (STATE_FINISHED,):
        write_horizon(ctx.cwd, "stopped", f"Run {str(cp.get('state') or 'ended').lower()}")
        return
    try:
        issues, err, _ = fetch_goals(ctx.cwd, load_team_config(ctx.cwd))
    except Exception as exc:  # noqa: BLE001
        issues, err = [], str(exc)
    if err:
        write_horizon(ctx.cwd, "stopped", "Run finished")
        return
    left = [i for i in issues if int(i.get("number") or 0) > 0]
    try:
        release_after_round(ctx)
    except Exception as exc:  # noqa: BLE001
        log(f"release after run: {exc}")
    if left:
        write_horizon(ctx.cwd, "idle", f"{len(left)} open · /work continues", open=len(left))
        send_chunk(ctx.session_id, f"\n🌅 **Horizon:** {len(left)} issue(s) still open — **`/work`** → *Whole backlog* "
                                   "keeps going round after round (or **`/resume`**).\n")
    else:
        write_horizon(ctx.cwd, "clear", "Backlog clear 🎉", open=0)


def start_continuous(ctx: "TurnContext", fresh: bool = True) -> None:
    if fresh:
        _ROUNDS.update(active=True, attempted=set(), round=0, attempts={}, told=set())
    else:
        _ROUNDS["active"] = True
    ctx.cmd_name = "continuous"
    ctx.clean_prompt = ""
    try:
        _run_backlog(ctx)
    finally:
        _ROUNDS["active"] = False


WORK_MODES = [
    ("continuous", "🔁 Whole backlog — easiest first, 3 at a time, round after round until it is empty (recommended)"),
    ("quick-wins", "⚡ Quick wins — the 3–5 smallest high-value issues, then stop"),
    ("cluster", "🧩 Cluster — 2–4 related issues that touch the same code"),
    ("deep-dive", "🔬 Deep dive — the single most important issue, in depth"),
    ("all-issues", "📋 Sweep — every issue once in ranked order (stops at 80 % quota)"),
    ("triage", "🗂️ Triage only — rank the backlog, change nothing"),
    ("groom", "🧹 Groom — rewrite all issues once (titles, bodies, labels, priorities)"),
]


def cmd_work(ctx: "TurnContext") -> None:
    """`/work` — one starter: asks (natively in Zed) how to work on the backlog, then runs it."""
    arg = ctx.clean_prompt.strip().lower()
    modes = dict(WORK_MODES)
    cp = load_checkpoint(ctx.cwd)
    options = []
    if cp and cp.get("state") in RESUMABLE_STATES and remaining_issues(cp):
        options.append({"optionId": "resume", "kind": "allow_once",
                        "name": f"▶️ Resume the interrupted run — {len(remaining_issues(cp))} issue(s) left"})
    options += [{"optionId": k, "name": v, "kind": "allow_once"} for k, v in WORK_MODES]
    delivery = "direct push to the default branch" if delivery_mode(ctx.cwd) == "push" else "draft pull requests"
    if not arg:  # default: the whole backlog in rounds (or the interrupted run first)
        choice = "resume" if options[0]["optionId"] == "resume" else "continuous"
    elif arg in modes or arg == "resume":
        choice = arg
    else:  # `/work menu` (or anything else): ask natively in Zed
        choice = request_permission_choice(
            ctx.session_id, f"How should the team work on the backlog? (delivery: {delivery} · change with /autopush)",
            options, options[0]["optionId"], timeout=600)
    send_chunk(ctx.session_id, f"### 🚀 `/work` → {dict((o['optionId'], o['name']) for o in options).get(choice, choice)}\n")
    if choice == "resume":
        cmd_resume(ctx)
    elif choice == "groom":
        ctx.clean_prompt = ""
        cmd_groom(ctx)
    elif choice == "continuous":
        start_continuous(ctx)
    else:
        ctx.cmd_name = choice
        ctx.clean_prompt = ""
        _run_backlog(ctx)


def reset_provider_usage(cwd: str, providers: list[str]) -> list[str]:
    """Forget limits/blocks for providers (after you saw their window reset). Token history stays."""
    done = []
    with _USAGE_LOCK:
        snap = load_provider_usage(cwd)
        raw = snap["_raw"]
        for p in providers:
            entry = raw["providers"].get(p)
            if entry is None:
                continue
            entry["reported"] = {}
            entry["blocked_until"] = None
            entry["manual_5h_pct"] = None
            entry["manual_7d_pct"] = None
            entry["last_note"] = f"reset by hand {time.strftime('%H:%M')}"
            done.append(p)
        _atomic_write_json(_provider_usage_path(cwd), raw)
    if "openrouter" in providers:
        try:
            (Path(cwd).resolve() / ".agent-team" / "openrouter_bad_models.json").unlink(missing_ok=True)
        except OSError:
            pass
    return done


def _approved_consensus(cwd: str, num: int) -> Path | None:
    path = Path(cwd).resolve() / ".agent-team" / f"03-consensus-issue-{num}.md"
    if not path.exists():
        return None
    head = path.read_text(encoding="utf-8", errors="replace")[:4000].upper()
    return path if ("APPROVED" in head and "NEEDS_REVISION" not in head.split("APPROVED")[0][-200:]) else None


def saved_issue_commits(cwd: str, num: int, base: str) -> list[dict]:
    """Commits on this issue's saved agent branches that are not on the default branch, oldest first."""
    _, out, _ = run_raw(["git", "for-each-ref", "--format=%(refname:short)", f"refs/heads/agent/issue-{num}-*"], cwd=cwd, timeout=30)
    branches = [b for b in out.split() if not b.endswith("-push")]
    if not branches:
        return []
    _, revs, _ = run_raw(["git", "rev-list", "--reverse", "--topo-order", "--no-merges", *branches, f"^{base}"], cwd=cwd, timeout=60)
    reports = []
    for sha in revs.split():
        _, msg, _ = run_raw(["git", "log", "-1", "--format=%s%n%(trailers:key=Implemented-by,valueonly,separator=)", sha], cwd=cwd, timeout=15)
        subject, _, impl = msg.partition("\n")
        reports.append({"commit": sha, "task_id": subject[:60], "executor": impl.strip() or "agent", "status": "done"})
    return reports


def cmd_republish(ctx: "TurnContext") -> None:
    """`/republish <#n…> | all` — publish approved work again (after a failed publish), without new workers/review."""
    cwd = ctx.cwd
    words = ctx.clean_prompt.replace(",", " ").split()
    team_dir = Path(cwd).resolve() / ".agent-team"
    base = default_branch_name(cwd) or "main"
    run_raw(["git", "fetch", "origin", base], cwd=cwd, timeout=120)
    base_ref = f"origin/{base}" if run_raw(["git", "rev-parse", "--verify", f"origin/{base}"], cwd=cwd, timeout=15)[0] == 0 else base
    if "all" in words or not words:
        cands = sorted({int(m.group(1)) for f in team_dir.glob("03-consensus-issue-*.md")
                        if (m := re.search(r"issue-(\d+)\.md$", f.name))})
    else:
        cands = [int(w.lstrip("#")) for w in words if w.lstrip("#").isdigit()]
    ready = []
    rows = []
    for n in cands:
        try:
            st = (_gh_json(["issue", "view", str(n), "--json", "state,title"], cwd) or {})
        except Exception:  # noqa: BLE001
            st = {}
        if st.get("state") == "CLOSED":
            continue
        consensus = _approved_consensus(cwd, n)
        commits = saved_issue_commits(cwd, n, base_ref)
        try:
            open_pr = _gh_json(["pr", "list", "--search", f"{n} in:title", "--state", "open", "--json", "url,title"], cwd) or []
        except Exception:  # noqa: BLE001
            open_pr = []
        if open_pr and any(f"#{n}" in str(p.get("title")) or f"({n})" in str(p.get("title")) for p in open_pr):
            continue  # already published
        if not consensus:
            rows.append(f"- `#{n}` – the review did not approve it → `/work` retries it")
        elif not commits:
            rows.append(f"- `#{n}` – approved, but no saved commits are left → `/work` redoes it (reusing what it can)")
        else:
            ready.append((n, str(st.get("title") or f"Issue {n}"), consensus, commits))
    if not ready:
        _finish_turn(ctx, "/republish", "### 📦 `/republish`\n" + ("\n".join(rows) or "- Nothing waiting to be published."),
                     project_status=False)
        return
    send_chunk(ctx.session_id, f"### 📦 `/republish` — {len(ready)} approved issue(s)\n" + "\n".join(rows) + ("\n" if rows else ""))
    cfg = load_team_config(cwd)
    pool = EndpointPool(cwd=cwd, active_providers=cfg.get("active_providers"))
    _, agents_rules = load_agents_md(cwd)
    names = NameGenerator(seed=int(time.time()) % 100000)
    live_dir = team_dir / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    write_status(cwd, STATE_RUNNING, {"command": "/republish", "issue_label": f"Publishing {len(ready)} issue(s)", "phase": "publish",
                                      "agents": [], "interactions": [], "lanes": {}, "session_id": ctx.session_id}, fresh=True)
    results = []
    for n, title, consensus, commits in ready:
        lp = f"i{n}--"
        tr = TeamTracker(session_id=ctx.session_id, cwd=cwd, issue_label=f"#{n}", thinking_level=ctx.thinking_level,
                         lane_key=str(n), lane_meta={"issue_number": n, "title": title, "state": STATE_RUNNING,
                                                     "started_at": _now_iso(), "log_prefix": lp}, compact=True)
        try:
            _, url = publish_approved_work(cwd, n, title, consensus, commits, tr, f"Publisher {names.next_name()}",
                                           restore_branch=ctx.initial_branch, label_swap=True, pool=pool,
                                           writer_label=f"Writer {names.next_name()}", agents_rules=agents_rules,
                                           live_dir=live_dir, lp=lp)
            tr.lane_meta.update(state=STATE_FINISHED, verdict="APPROVED", pr_url=url)
            results.append(f"- ✅ `#{n}` → {url}")
        except Exception as exc:  # noqa: BLE001
            tr.lane_meta.update(state=STATE_ABORTED, verdict="ABORTED_ERROR", error=_one_line(exc, 300))
            results.append(f"- ❌ `#{n}`: {_one_line(exc, 220)}")
        tr._sync_status_file()
        send_chunk(ctx.session_id, results[-1] + "\n")
    write_status(cwd, STATE_FINISHED, {"command": "/republish", "phase": "done"})
    _finish_turn(ctx, "/republish", "\n".join(results), project_status=False)


def cmd_reset_usage(ctx: "TurnContext") -> None:
    """`/reset-usage <provider…> | all` — e.g. after the 5-hour window reset: use the provider again right away."""
    words = [w.strip(",").lower() for w in ctx.clean_prompt.split() if w.strip(",")]
    aliases = {"codex": "open_ai", "openai": "open_ai", "gpt": "open_ai", "agy": "gemini", "antigravity": "gemini",
               "ollama": "local"}
    if not words:
        usage = load_provider_usage(ctx.cwd).get("providers") or {}
        rows = [f"- `{p}`: " + ("⛔ blocked until " + fmt_clock(u.get("blocked_until")) if u.get("quota_blocked") and u.get("blocked_until")
                                 else "⛔ at its limit" if u.get("quota_blocked")
                                 else (f"5h {u['pct_5h']:.0f}%" if u.get("pct_5h") is not None else "no reported limits"))
                for p, u in usage.items() if u.get("recruited")]
        _finish_turn(ctx, "/reset-usage", "### ♻️ Reset usage limits\n" + "\n".join(rows) +
                     "\n\n`/reset-usage claude` (or `codex`, `gemini`, `opencode`, `openrouter`, `all`) forgets the limit/block, "
                     "so the provider is used again immediately.", project_status=False)
        return
    targets = list(ALL_PROVIDERS) if "all" in words else [aliases.get(w, w) for w in words]
    unknown = [t for t in targets if t not in ALL_PROVIDERS]
    done = reset_provider_usage(ctx.cwd, [t for t in targets if t in ALL_PROVIDERS])
    _finish_turn(ctx, "/reset-usage", "### ♻️ Usage reset\n" +
                 (f"- Reset: {', '.join(f'`{d}`' for d in done)} — used again right away (also by a run that is waiting)\n" if done else "") +
                 (f"- Unknown: {', '.join(unknown)} (known: {', '.join(ALL_PROVIDERS)})\n" if unknown else ""),
                 project_status=False)


def cmd_quota_guard(ctx: "TurnContext") -> None:
    """`/quota-guard on | off | <percent>` — the usage guard (default 80 %)."""
    arg = ctx.clean_prompt.strip().lower().rstrip("%")
    cfg = load_team_config(ctx.cwd)
    if arg in ("off", "false", "no", "0"):
        cfg["quota_guard"] = False
    elif arg in ("on", "true", "yes", "default"):
        cfg.pop("quota_guard", None)
    elif arg.replace(".", "", 1).isdigit():
        cfg["quota_guard"] = max(10.0, min(100.0, float(arg)))
    if arg:
        save_team_config(ctx.cwd, cfg)
    g = quota_guard(ctx.cwd)
    _finish_turn(ctx, "/quota-guard", (
        f"### 🛡️ Usage guard: **{g * 100:.0f} %**\n- Providers above {g * 100:.0f} % of a reported 5 h / weekly limit move to the "
        "back of the queue, and a sweep stops early.\n- `/quota-guard off` uses every provider until it really hits "
        "its limit (then the team waits for the reset) · `/quota-guard 90` sets another threshold."
        if g is not None else
        "### 🛡️ Usage guard: **off**\n- Providers are used until they really hit their limit; then the team waits for "
        "the reset and continues. Sweeps never stop early.\n- `/quota-guard on` brings back the 80 % guard."
    ), project_status=False)


def cmd_autopush(ctx: "TurnContext") -> None:
    """`/autopush on|off` — skip pull requests and push approved work straight to the default branch."""
    arg = ctx.clean_prompt.strip().lower()
    cfg = load_team_config(ctx.cwd)
    if arg in ("on", "push", "yes", "true", "1"):
        cfg["delivery"] = "push"
    elif arg in ("off", "pr", "no", "false", "0"):
        cfg["delivery"] = "pr"
    if arg:
        save_team_config(ctx.cwd, cfg)
    push = delivery_mode(ctx.cwd) == "push"
    _finish_turn(ctx, "/autopush", (
        "### 🚀 Direct push is **on**\n- Approved work is cherry-picked onto the latest default branch and **pushed "
        "directly** (no pull request). The issue is documented by the Writer and closed with a link to the pushed "
        "commits; your main checkout is fast-forwarded when it is clean, so WordPress shows the change right away.\n"
        "- Only work the reviewer **approved** is pushed; rejected work stays on `agent/*` branches.\n"
        "- `/autopush off` goes back to draft pull requests."
        if push else
        "### 🔀 Pull requests (default)\n- Approved work is opened as a **draft pull request** for you to merge.\n"
        "- `/autopush on` pushes approved work straight to the default branch instead."
    ), project_status=False)


def push_to_base(cwd: str, wt: str, base: str) -> str:
    """Pushes the integration worktree's HEAD onto origin/<base> (rebasing once if main moved)."""
    old = run_raw(["git", "rev-parse", f"origin/{base}"], cwd=wt, timeout=15)[1].strip()
    for attempt in (1, 2):
        code, out, err = run_raw(["git", "push", "origin", f"HEAD:refs/heads/{base}"], cwd=wt, timeout=180)
        if code == 0:
            break
        if attempt == 2:
            raise RuntimeError(f"Direct push to `{base}` was rejected: {_one_line(err or out, 300)} (branch protection?)")
        run_raw(["git", "fetch", "origin", base], cwd=wt, timeout=120)
        c2, o2, e2 = run_raw(["git", "rebase", f"origin/{base}"], cwd=wt, timeout=180)
        if c2 != 0:
            run_raw(["git", "rebase", "--abort"], cwd=wt, timeout=60)
            raise RuntimeError(f"`{base}` moved and the work no longer applies cleanly — nothing was pushed. {_one_line(e2 or o2, 200)}")
    new = run_raw(["git", "rev-parse", "HEAD"], cwd=wt, timeout=15)[1].strip()
    # Bring the main checkout (the live site) up to date when that is safe.
    if not _LIVE_MOUNT_LOCK.held_by_other():
        with _GIT_LOCK:
            branch = run_raw(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, timeout=15)[1].strip()
            dirty = run_raw(["git", "status", "--porcelain", "--untracked-files=no"], cwd=cwd, timeout=30)[1].strip()
            if branch == base and not dirty:
                code, _, err = run_raw(["git", "merge", "--ff-only", f"origin/{base}"], cwd=cwd, timeout=60)
                if code != 0:
                    log(f"fast-forward of the main checkout skipped: {err}")
    try:
        url = str((_gh_json(["repo", "view", "--json", "url"], cwd) or {}).get("url") or "")
    except Exception:  # noqa: BLE001
        url = ""
    return f"{url}/compare/{old[:12]}...{new[:12]}" if url and old else f"{base}@{new[:12]}"


UTILITY_COMMANDS: dict[str, Callable[[TurnContext], None]] = {
    "openrouter": cmd_openrouter,
    "agents-md": cmd_agents_md,
    "stats": cmd_stats,
    "break": cmd_break,
    "break-and-wait": cmd_break,
    "doctor": cmd_doctor,
    "recruit": cmd_recruit,
    "dismiss": cmd_dismiss,
    "dashboard": cmd_dashboard,
    "set-thinking": cmd_set_thinking,
    "clean": cmd_clean,
    "status": cmd_status,
    "resume": cmd_resume,
    "setup": cmd_setup,
    "groom": cmd_groom,
    "rewrite-all-issues": cmd_groom,
    "work": cmd_work,
    "autopush": cmd_autopush,
    "quota-guard": cmd_quota_guard,
    "reset-usage": cmd_reset_usage,
    "republish": cmd_republish,
    "opencode": cmd_opencode,
}


# ==============================================================================
# 14. Backlog Pipeline (new runs and resumed runs)
# ==============================================================================

# ------------------------------------------------------------------------------
# Parallel lanes: provider assignment
# ------------------------------------------------------------------------------

DEFAULT_PROVIDER_RANK = ("open_ai", "claude", "gemini", "opencode")  # strongest first; config "provider_rank"


# ------------------------------------------------------------------------------
# OpenRouter (free tier: ':free' models, request-limited per UTC day)
# ------------------------------------------------------------------------------

OPENROUTER_API = "https://openrouter.ai/api/v1"
_OPENROUTER_CACHE: dict = {}
_OPENROUTER_PREFERRED = ("qwen3-coder", "coder", "devstral", "kimi", "glm", "deepseek", "gpt-oss", "qwen3", "llama-4")


def openrouter_api_key() -> str | None:
    """OPENROUTER_API_KEY (login shell env) or the key stored by OpenCode's /connect."""
    key = os.environ.get("OPENROUTER_API_KEY") or worker_env().get("OPENROUTER_API_KEY")
    if key:
        return key.strip()
    for base in (Path.home() / ".local/share/opencode", Path(os.environ.get("XDG_DATA_HOME", "")) / "opencode"):
        auth = base / "auth.json"
        try:
            data = json.loads(auth.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        entry = data.get("openrouter") if isinstance(data, dict) else None
        if isinstance(entry, dict) and (entry.get("key") or entry.get("apiKey")):
            return str(entry.get("key") or entry.get("apiKey")).strip()
    return None


def _openrouter_get(path: str, key: str | None, timeout: int = 15) -> dict:
    import urllib.request
    req = urllib.request.Request(OPENROUTER_API + path, headers={"Authorization": f"Bearer {key}"} if key else {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoint
        return json.loads(resp.read().decode("utf-8"))


def openrouter_free_models(cwd: str, refresh: bool = False) -> list[dict]:
    """Free (':free') models that support tool calling — agents need tools. Cached for 6 h."""
    cache = Path(cwd).resolve() / ".agent-team" / "openrouter_models.json"
    if not refresh and cache.exists() and time.time() - cache.stat().st_mtime < 6 * 3600:
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            pass
    try:
        data = _openrouter_get("/models", openrouter_api_key()).get("data") or []
    except Exception as exc:  # noqa: BLE001
        log(f"openrouter models: {exc}")
        return []
    free = []
    for m in data:
        mid = str(m.get("id") or "")
        params = m.get("supported_parameters") or []
        if not mid.endswith(":free") or "tools" not in params:
            continue
        rank = next((i for i, kw in enumerate(_OPENROUTER_PREFERRED) if kw in mid.lower()), len(_OPENROUTER_PREFERRED))
        if re.search(r"preview|exp(erimental)?\b|beta", mid.lower()):
            rank += len(_OPENROUTER_PREFERRED) + 1  # previews disappear without notice
        free.append({"id": mid, "name": m.get("name") or mid, "context": int(m.get("context_length") or 0), "rank": rank})
    free.sort(key=lambda m: (m["rank"], -m["context"]))
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(free, indent=1), encoding="utf-8")
    except OSError:
        pass
    return free


_OPENROUTER_UNAVAILABLE = ("model unavailable", "no-route", "no endpoints found", "model not found",
                           "is not a valid model", "unknown model", "model_not_found", "providermodelnotfound")


def openrouter_model_unavailable(reason: str) -> bool:
    low = reason.lower()
    return any(p in low for p in _OPENROUTER_UNAVAILABLE)


def _openrouter_bad_path(cwd: str) -> Path:
    return Path(cwd).resolve() / ".agent-team" / "openrouter_bad_models.json"


def openrouter_bad_models(cwd: str) -> dict:
    """Models that failed with 'unavailable' in the last 24 h (free endpoints come and go)."""
    try:
        data = json.loads(_openrouter_bad_path(cwd).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    now = time.time()
    return {k: v for k, v in data.items() if isinstance(v, dict) and now - float(v.get("ts", 0)) < 86400}


def openrouter_mark_bad(cwd: str, model: str, reason: str) -> None:
    bad = openrouter_bad_models(cwd)
    bad[model] = {"ts": time.time(), "reason": _one_line(reason, 200)}
    try:
        _atomic_write_json(_openrouter_bad_path(cwd), bad)
    except OSError:
        pass
    log(f"openrouter: {model} unavailable, skipping it for 24 h")


def opencode_model_known(model: str, cwd: str) -> bool:
    """True unless `opencode models` lists models and this one is not among them (planners invent IDs)."""
    cache = Path(cwd).resolve() / ".agent-team" / "opencode_models_all.json"
    ids: set[str] | None = None
    if cache.exists() and time.time() - cache.stat().st_mtime < 6 * 3600:
        try:
            ids = set(json.loads(cache.read_text(encoding="utf-8")))
        except ValueError:
            ids = None
    if ids is None:
        exe = which("opencode")
        if not exe:
            return True
        code, out, _ = run_raw([exe, "models"], cwd=cwd, timeout=60)
        ids = {l.strip() for l in out.splitlines() if "/" in l.strip() and " " not in l.strip()}
        if code != 0 or not ids:
            return True
        try:
            _atomic_write_json(cache, sorted(ids))
        except OSError:
            pass
    return model in ids


def opencode_known_models(provider_id: str, cwd: str) -> set[str] | None:
    """Model ids OpenCode can route for a provider (`opencode models <provider>`), cached 6 h. None = unknown."""
    cache = Path(cwd).resolve() / ".agent-team" / f"opencode_models_{provider_id}.json"
    if cache.exists() and time.time() - cache.stat().st_mtime < 6 * 3600:
        try:
            return set(json.loads(cache.read_text(encoding="utf-8")))
        except ValueError:
            pass
    exe = which("opencode")
    if not exe:
        return None
    code, out, _ = run_raw([exe, "models", provider_id], cwd=cwd, timeout=60)
    ids = {line.strip().removeprefix(provider_id + "/") for line in out.splitlines()
           if line.strip().startswith(provider_id + "/")}
    if code != 0 or not ids:
        return None
    try:
        _atomic_write_json(cache, sorted(ids))
    except OSError:
        pass
    return ids


def openrouter_model(cwd: str) -> str:
    """Model for the openrouter provider: env ACP_OPENROUTER_MODEL > config `openrouter_model` > best free coder
    that OpenCode knows and that did not fail as 'unavailable' in the last 24 h."""
    chosen = os.environ.get("ACP_OPENROUTER_MODEL") or load_team_config(cwd).get("openrouter_model")
    if chosen:
        return str(chosen).removeprefix("openrouter/")
    bad = openrouter_bad_models(cwd)
    known = opencode_known_models("openrouter", cwd)
    free = [m for m in openrouter_free_models(cwd) if m["id"] not in bad and (known is None or m["id"] in known)]
    return free[0]["id"] if free else "qwen/qwen3-coder:free"


def _find_free_budget(obj) -> dict | None:
    if isinstance(obj, dict):
        if {"limit", "remaining"} <= set(obj) and isinstance(obj.get("limit"), (int, float)):
            return obj
        for v in obj.values():
            hit = _find_free_budget(v)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _find_free_budget(v)
            if hit:
                return hit
    return None


def openrouter_quota(cwd: str, max_age: float = 60.0) -> dict:
    """Free-model requests per UTC day as OpenRouter reports them: {limit, remaining, used} (cached 60 s)."""
    now = time.time()
    if _OPENROUTER_CACHE.get("quota_ts", 0) > now - max_age:
        return _OPENROUTER_CACHE.get("quota") or {}
    _OPENROUTER_CACHE["quota_ts"] = now
    key = openrouter_api_key()
    quota: dict = {}
    if key:
        try:
            info = _openrouter_get("/key", key)
            budget = _find_free_budget(info) or {}
            if budget:
                quota = {k: budget.get(k) for k in ("limit", "remaining", "used")}
            data = info.get("data") if isinstance(info.get("data"), dict) else info
            quota["is_free_tier"] = data.get("is_free_tier")
            quota["credits_usage"] = data.get("usage")
        except Exception as exc:  # noqa: BLE001
            log(f"openrouter quota: {exc}")
    _OPENROUTER_CACHE["quota"] = quota
    try:
        _atomic_write_json(Path(cwd).resolve() / ".agent-team" / "openrouter_quota.json", {**quota, "ts": now})
    except OSError:
        pass
    return quota


def provider_headroom(pool: "EndpointPool", cwd: str) -> dict[str, float]:
    """Percent of the tighter quota window still free per provider (-1 = blocked)."""
    usage = load_provider_usage(cwd, pool.active_providers).get("providers", {})
    room: dict[str, float] = {}
    for name in pool.active_names():
        info = usage.get(name) or {}
        if name == "openrouter":
            q = openrouter_quota(cwd)
            if q.get("limit"):
                room[name] = -1.0 if q.get("remaining", 1) <= 0 else 100.0 * q["remaining"] / q["limit"]
                continue
        if info.get("quota_blocked"):
            room[name] = -1.0
        else:
            room[name] = 100.0 - max(float(info.get("pct_5h") or 0), float(info.get("pct_7d") or 0))
    return room


def healthy_providers(pool: "EndpointPool", cwd: str) -> list[str]:
    """Providers that are reachable and below 80% of their quota windows."""
    room = provider_headroom(pool, cwd)
    return [p for p, r in room.items() if r > (100 - (quota_guard(cwd) or 1.0) * 100)]


def pick_lane_providers(
    pool: "EndpointPool", cwd: str, cfg: dict, busy: set[str], effort: str,
) -> tuple[str | None, str | None]:
    """(lane provider, review provider) for a new issue lane.

    Hard/unknown issues go to the strongest healthy provider with the most headroom, easy ones
    to the cheapest; providers already running a lane are avoided. Reviews go to the strongest
    other healthy provider, so a lane never grades its own work."""
    room = provider_headroom(pool, cwd)
    healthy = [p for p, r in room.items() if r > (100 - (quota_guard(cwd) or 1.0) * 100)] or list(room)
    if not healthy:
        return None, None
    rank = [p for p in (cfg.get("provider_rank") or DEFAULT_PROVIDER_RANK) if p in healthy]
    rank += [p for p in healthy if p not in rank]
    by_strength = sorted(healthy, key=lambda p: (rank.index(p), -room.get(p, 0)))
    order = list(reversed(by_strength)) if effort.strip().lower() in ("low", "easy") else by_strength
    free = [p for p in order if p not in busy] or order
    lane = free[0]
    reviewer = next((p for p in by_strength if p != lane), None)
    return lane, reviewer


def _new_checkpoint(ctx: TurnContext, strategy: str, selected: list[int], issue_by_num: dict[int, dict]) -> dict:
    cp: dict = {
        "run_id": uuid.uuid4().hex[:12],
        "session_id": ctx.session_id,
        "command": ctx.cmd_name or "default",
        "prompt": ctx.clean_prompt,
        "zed_context": ctx.zed_context[:50000],
        "strategy": strategy,
        "thinking_level": ctx.thinking_level,
        "initial_branch": ctx.initial_branch,
        "selected_issues": list(selected),
        "processed": [],
        "current_issues": [],
        "resume_count": 0,
        "started_at": _now_iso(),
        "history": [],
    }
    if 0 in selected and 0 in issue_by_num:
        cp["local_task"] = issue_by_num[0]  # Zed-prompt pseudo-issue #0 can't be re-fetched from GitHub
    return cp


def _issue_progress_map(cp: dict) -> dict:
    progress = dict(cp.get("issues_progress") or {})
    legacy = cp.get("issue_progress")
    if isinstance(legacy, dict) and legacy.get("issue") is not None:
        progress.setdefault(str(legacy["issue"]), legacy)
    return progress


def save_paused_work(cwd: str, wt: str, branch: str, start_tip: str, linked: list[str], log_path: Path,
                     is_live_mount: bool) -> dict:
    """A quick pause stopped this agent mid-step: commit its unfinished changes as WIP on its own branch (never on
    the user's checkout) and note what it had done, so /resume continues instead of starting over."""
    out: dict = {"branch": branch}
    notes: list[str] = []
    ev_path = Path(str(log_path) + "").with_suffix(".events.jsonl") if str(log_path).endswith(".log") else None
    try:
        for raw in (ev_path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:] if ev_path and ev_path.exists() else []):
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("kind") == "tool":
                notes.append(f"- {ev.get('tool')}: {_one_line(ev.get('text'), 140)}")
            elif ev.get("kind") in ("message", "thought") and str(ev.get("text") or "").strip():
                notes.append(f"- ({ev.get('kind')}) {_one_line(ev.get('text'), 200)}")
    except OSError:
        pass
    if not notes:
        notes = [f"- {_one_line(ln, 200)}" for ln in _tail_lines(Path(log_path), 20) if ln.strip()]
    out["summary"] = "\n".join(notes[-25:])
    if is_live_mount:
        return out  # the user's own checkout: nothing is committed there
    try:
        run_raw(["git", "add", "-A"], cwd=wt, timeout=60)
        for p in linked or []:
            run_raw(["git", "reset", "-q", "--", p], cwd=wt, timeout=30)
        if run_raw(["git", "diff", "--cached", "--quiet"], cwd=wt, timeout=30)[0] != 0:
            _, files, _ = run_raw(["git", "diff", "--cached", "--name-only"], cwd=wt, timeout=30)
            code, _, err = run_raw(["git", "commit", "--no-verify", "-q", "-m", f"WIP (paused by /break) on {branch}"], cwd=wt, timeout=60)
            if code == 0:
                out["wip"] = run_raw(["git", "rev-parse", "HEAD"], cwd=wt, timeout=10)[1].strip()
                out["base"] = start_tip
                out["files"] = len([f for f in files.splitlines() if f.strip()])
            else:
                log(f"pause: WIP commit on {branch} failed: {err}")
    except Exception as exc:  # noqa: BLE001
        log(f"pause: saving work on {branch} failed: {exc}")
    return out


def _mid_issue_note(cp: dict) -> str:
    current = list(cp.get("current_issues") or ([] if cp.get("current_issue") is None else [cp["current_issue"]]))
    progress = _issue_progress_map(cp)
    lines = []
    for issue in current:
        prog = progress.get(str(issue)) or {}
        if isinstance(prog.get("contract"), dict):
            total = len(prog["contract"].get("subtasks", []))
            done = len(prog.get("completed", {}))
            pz = len(prog.get("paused") or {})
            lines.append(f"- Interrupted mid-issue `#{issue}`: continuing with the saved contract ({done}/{total} subtask(s) already done"
                         + (f", {pz} paused mid-way with saved work" if pz else "") + ")\n")
        else:
            lines.append(f"- Interrupted mid-issue `#{issue}`: it restarts from scratch (worktrees are recreated)\n")
    return "".join(lines)


def default_branch_name(cwd: str) -> str | None:
    code, out, _ = run_raw(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=cwd, timeout=10)
    if code == 0 and out.strip().startswith("origin/"):
        return out.strip()[len("origin/"):]
    for name in ("main", "master", "trunk", "develop"):
        if run_raw(["git", "rev-parse", "--verify", f"refs/heads/{name}"], cwd=cwd, timeout=10)[0] == 0:
            return name
    return None


def sync_main_checkout(ctx: TurnContext) -> None:
    """The main checkout is the live plugin folder (bind-mounted into WordPress). Fast-forward it to the remote
    default branch at the start of every run/round, so merged PRs and pushed work are live in WordPress without a
    manual pull. Only when it is clean and on the default branch; never merges, never rewrites."""
    cwd = ctx.cwd
    if load_team_config(cwd).get("sync_main", True) is False or _LIVE_MOUNT_LOCK.held_by_other():
        return
    base = default_branch_name(cwd)
    if not base:
        return
    with _GIT_LOCK:
        branch = run_raw(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, timeout=15)[1].strip()
        dirty = run_raw(["git", "status", "--porcelain", "--untracked-files=no"], cwd=cwd, timeout=30)[1].strip()
        if branch != base or dirty:
            return
        if run_raw(["git", "fetch", "origin", base], cwd=cwd, timeout=120)[0] != 0:
            return
        before = run_raw(["git", "rev-parse", "HEAD"], cwd=cwd, timeout=15)[1].strip()
        code, _, err = run_raw(["git", "merge", "--ff-only", f"origin/{base}"], cwd=cwd, timeout=60)
        after = run_raw(["git", "rev-parse", "HEAD"], cwd=cwd, timeout=15)[1].strip()
    if code == 0 and after != before:
        _, log_out, _ = run_raw(["git", "log", "--oneline", f"{before}..{after}"], cwd=cwd, timeout=15)
        send_chunk(ctx.session_id, f"- 🔄 Updated the live plugin folder to `origin/{base}` "
                                   f"({len(log_out.splitlines())} new commit(s), now live in WordPress)\n")


def ensure_main_checkout_ready(ctx: TurnContext) -> None:
    """Runs start from the user's branch, never from an agent leftover. If the main checkout is still on an
    `agent/…` branch (an interrupted live-mount task), its uncommitted leftovers are stashed (recoverable with
    `git stash list`) and the default branch is checked out again."""
    cwd = ctx.cwd
    _, cur, _ = run_raw(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, timeout=10)
    cur = cur.strip()
    if not cur.startswith("agent/"):
        if git_changed_paths(cwd):
            send_chunk(ctx.session_id,
                       f"- ⚠️ Your main checkout (`{cur}`) has uncommitted changes. Agents never touch them, but tasks that "
                       "need the live site run in isolated copies and the live review is skipped until it is clean.\n")
        return
    target = default_branch_name(cwd) or "main"
    if git_changed_paths(cwd):
        msg = f"acp-team: leftovers from {cur} ({time.strftime('%Y-%m-%d %H:%M')})"
        code, _, err = run_raw(["git", "stash", "push", "--include-untracked", "-m", msg], cwd=cwd, timeout=60)
        if code != 0:
            raise RuntimeError(f"Main checkout is on the agent branch `{cur}` with uncommitted changes and stashing them failed: {err}")
        send_chunk(ctx.session_id, f"- 🧹 Main checkout was left on `{cur}` with uncommitted agent changes. Stashed them as "
                                   f"`{msg}` (`git stash list` to get them back).\n")
    code, _, err = run_raw(["git", "checkout", target], cwd=cwd, timeout=60)
    if code != 0:
        raise RuntimeError(f"Could not switch the main checkout from `{cur}` back to `{target}`: {err}")
    send_chunk(ctx.session_id, f"- Switched the main checkout from the leftover `{cur}` back to `{target}`.\n")
    ctx.initial_branch = target


def _restore_base_branch_for_resume(ctx: TurnContext, cp: dict) -> None:
    """If the previous run died during a live_mount task, the main checkout is still on `agent/…`."""
    base = cp.get("initial_branch")
    if not base or not (ctx.initial_branch or "").startswith("agent/") or git_changed_paths(ctx.cwd):
        return  # dirty leftovers: ensure_main_checkout_ready() stashes them first
    code, _, err = run_raw(["git", "checkout", base], cwd=ctx.cwd, timeout=30)
    if code != 0:
        raise RuntimeError(
            f"Main checkout is still on `{ctx.initial_branch}` from the interrupted run and switching back to "
            f"`{base}` failed: {err}. Commit/stash the leftover changes (or run `/clean`), then `/resume` again."
        )
    send_chunk(ctx.session_id, f"- Switched main checkout back from `{ctx.initial_branch}` to `{base}`.\n")
    ctx.initial_branch = base


_AFTER_BREAK: dict = {"resume": False}


def break_summary(cp: dict | None, saved_subtasks: int, until: float | None) -> str:
    cp = cp or {}
    remaining = remaining_issues(cp) if cp else []
    lines = [
        "\n---\n## ☕ Team is on break",
        f"- Everything is saved: {len(cp.get('processed', []))} issue(s) done, "
        f"{saved_subtasks} subtask(s) of unfinished issues committed, next up: "
        + (", ".join(f"`#{n}`" for n in remaining) or "–") + ".",
        "- You can now edit `acp_team_server.py` / `dashboard_server.py`: the server reloads itself on your next "
        "message (no Zed restart), the dashboard reloads automatically.",
    ]
    if until:
        lines.append(f"- ⏰ Continuing automatically at **{fmt_clock(until)}** (in {fmt_wait(until - time.time())}). "
                     "Stop button = stay on break; **`/resume now`** = continue immediately.")
    else:
        lines.append("- Type **`/resume`** to continue, or **`/break-and-wait 21:00`** to schedule it.")
    return "\n".join(lines) + "\n"


def wait_out_break(ctx: TurnContext, until: float, board: "ProjectBoard | None" = None,
                   held_claims: list[int] | None = None, run_id: str = "") -> bool:
    """Sleeps until `until` (cancellable, keeps board claims alive). True = time to continue."""
    beats = [HeartbeatThread(board, n, run_id) for n in (held_claims or [])] if board is not None else []
    for b in beats:
        b.start()
    last_note = time.time()
    try:
        while True:
            _BREAK.poll_file(ctx.cwd)
            if _BREAK.resume_now.is_set():
                send_chunk(ctx.session_id, "\n- ▶️ Resume requested — continuing now.\n")
                return True
            if _BREAK.requested.is_set() and _BREAK.until and abs(_BREAK.until - until) > 30:
                until = _BREAK.until  # rescheduled from the dashboard / another thread
                cp = load_checkpoint(ctx.cwd) or {}
                cp["break_until"] = until
                save_checkpoint(ctx.cwd, cp)
                write_status(ctx.cwd, STATE_ON_BREAK, {"resume_at": until, "session_id": ctx.session_id})
                send_chunk(ctx.session_id, f"\n- ⏰ Break rescheduled: continuing at **{fmt_clock(until)}**.\n")
                _BREAK.requested.clear()
            left = until - time.time()
            if left <= 0:
                send_chunk(ctx.session_id, f"\n- ⏰ {fmt_clock(until)} — break is over, the team continues.\n")
                return True
            if _CANCEL_EVENT.is_set():
                send_chunk(ctx.session_id, "\n- Still on break (stopped waiting). Type **`/resume`** to wait again or **`/resume now`**.\n")
                return False
            if time.time() - last_note > 1800:
                last_note = time.time()
                send_chunk(ctx.session_id, f"- 💤 on break · continuing at {fmt_clock(until)} (in {fmt_wait(left)})\n")
            time.sleep(min(2.0, max(0.2, left)))
    finally:
        for b in beats:
            b.stop()


def _run_backlog(ctx: TurnContext, resume: dict | None = None) -> None:
    """Runs the backlog; after a /break-and-wait, continues in the same turn (reloading new code first)."""
    _BREAK.clear()
    try:  # a request left over from when nothing was running must not pause the new run
        (Path(ctx.cwd).resolve() / ".agent-team" / BREAK_REQUEST_FILE).unlink()
    except OSError:
        pass
    if resume and resume.get("strategy") == STRATEGY_CONTINUOUS:  # e.g. after a restart: keep doing rounds
        _ROUNDS.update(active=True, round=int(resume.get("round") or 1),
                       attempted={int(n) for n in resume.get("rounds_attempted", [])})
    if not _ROUNDS.get("active"):
        write_horizon(ctx.cwd, "running", "Working on the backlog…")
    while True:
        _AFTER_BREAK["resume"] = False
        _run_backlog_once(ctx, resume)
        if not _AFTER_BREAK["resume"]:
            if _ROUNDS.get("active") and horizon_next_round(ctx):
                resume = None
                ctx.cmd_name, ctx.clean_prompt = "continuous", ""
                continue
            if not _ROUNDS.get("active"):
                horizon_summary(ctx)
            return
        _AFTER_BREAK["resume"] = False
        reload_if_source_changed(ctx.session_id, "/resume now")  # does not return if it re-executes
        resume = load_checkpoint(ctx.cwd)
        if not resume or not remaining_issues(resume):
            return
        resume["break_until"] = None
        _BREAK.clear()


def _run_backlog_once(ctx: TurnContext, resume: dict | None = None) -> None:
    cwd, session_id = ctx.cwd, ctx.session_id
    team_dir, live_dir = ctx.team_dir, ctx.live_dir
    live_dir.mkdir(parents=True, exist_ok=True)
    names = NameGenerator(seed=int(time.time()) % 100000)
    created_worktrees: list[str] = []
    created_branches: list[str] = []
    cfg = ctx.cfg
    thinking_level = ctx.thinking_level
    cp: dict | None = None
    chosen_strategy: str | None = None
    board: "ProjectBoard | None" = None

    def saved_branches() -> set[str]:
        keep: set[str] = set()
        progress_list = list(((cp or {}).get("issues_progress") or {}).values())
        if isinstance((cp or {}).get("issue_progress"), dict):
            progress_list.append(cp["issue_progress"])
        for prog in progress_list:
            done = prog.get("completed") if isinstance(prog, dict) and isinstance(prog.get("completed"), dict) else {}
            keep |= {str(v.get("branch")) for v in done.values() if isinstance(v, dict) and v.get("commit") and v.get("branch")}
            paused = prog.get("paused") if isinstance(prog, dict) and isinstance(prog.get("paused"), dict) else {}
            keep |= {str(v.get("branch")) for v in paused.values() if isinstance(v, dict) and v.get("wip") and v.get("branch")}
        return keep

    try:
        ensure_agent_team_ignored(cwd)
        tooling = ensure_project_tooling(cwd, auto=True)
        if tooling:
            send_chunk(session_id, "### Environment setup\n" + "\n".join(f"- {n}" for n in tooling) + "\n\n")
        if resume is not None:
            _restore_base_branch_for_resume(ctx, resume)
        ensure_main_checkout_ready(ctx)
        sync_main_checkout(ctx)

        if not cfg.get("providers_recruited", False):
            write_status(cwd, STATE_RUNNING, {"phase": "0-initial-recruitment", "thinking_level": thinking_level, "session_id": session_id})
            cfg = recruit_team_providers(
                session_id=session_id,
                cwd=cwd,
                cfg=cfg,
                forced_choice=None,
                initial_recruitment=True,
            )
            send_chunk(
                session_id,
                f"### Initial Team Recruited\n- **Active Providers:** `{', '.join(cfg['active_providers'])}` (persisted in `.agent-team/config.json`)\n\n",
            )

        pool = EndpointPool(cwd=cwd, active_providers=cfg.get("active_providers"))
        readiness = pool.readiness_report()
        ready_lines = [
            f"- `{prov}` (`{info['cli']}`): "
            + (f"ready (`{info['path']}`)" if info["installed"] else f"missing on PATH — {info['reason']}")
            for prov, info in readiness.items()
        ]
        send_chunk(session_id, "### CLI Readiness Check\n" + "\n".join(ready_lines) + "\n\n")

        write_status(
            cwd,
            STATE_RUNNING,
            fresh=True,
            extra={
                "phase": "1-context-and-quota",
                "command": ctx.cmd_name or "default",
                "thinking_level": thinking_level,
                "active_providers": pool.active_names(),
                "cli_readiness": readiness,
                "session_id": session_id,
            },
        )
        # Chat once with every model before handing out work; wait when none is available.
        ensure_capacity(session_id, cwd, pool)
        agents_filename, agents_rules = load_agents_md(cwd)
        quota = get_opencode_quota_report()
        pressure = quota.get("pressure", evaluate_quota_pressure(quota))
        catalog = get_dynamic_opencode_models(
            cwd=cwd,
            opencode_available=pool.endpoints["opencode"].available,
            refresh=False,
        )
        quota_mode = "TIGHT (>=80%)" if pressure.get("tight_quota") else "Normal (<80%)"
        send_chunk(
            session_id,
            f"### 1. Backlog Scan & Quota Check\n"
            f"- Loaded **`{agents_filename}`** | Providers: **`{', '.join(pool.active_names())}`** | Thinking: **`{thinking_level}`** | OpenCode models: **{catalog['total_models']}** | Quota mode: **`{quota_mode}`**\n\n",
        )

        write_status(cwd, STATE_RUNNING, {"phase": "2-scan-and-rank-backlog", "thinking_level": thinking_level, "session_id": session_id})
        issues, gh_error, goal_info = fetch_goals(cwd, cfg)
        if gh_error:
            raise RuntimeError(f"Could not read GitHub issues: {gh_error}.")
        board: ProjectBoard | None = goal_info.get("board")
        label = goal_info.get("label") or backlog_label(cfg=cfg)
        goal_desc = (
            f"Todo or stale In Progress items on the {goal_info['desc']}" if board is not None else _label_desc(label)
        )
        write_goals_snapshot(cwd, goal_info, issues)
        send_chunk(session_id, "### Goals\n" + describe_goals(goal_info, issues))

        if resume is not None:
            # ---- Resumed run: reuse the stored plan, skip triage & strategy selection ----
            cp = resume
            user_prompt = str(cp.get("prompt", ""))
            zed_context = ctx.zed_context or str(cp.get("zed_context", ""))
            chosen_strategy = str(cp.get("strategy") or STRATEGY_SEQUENTIAL_SWEEP)
            issue_by_num = {int(i["number"]): i for i in issues}
            if isinstance(cp.get("local_task"), dict):
                issue_by_num.setdefault(0, cp["local_task"])
            remaining = remaining_issues(cp)
            selected_issue_nums = [n for n in remaining if n in issue_by_num]
            dropped = [n for n in remaining if n not in issue_by_num]
            all_issues = issues or list(issue_by_num.values())

            send_chunk(
                session_id,
                f"### ▶️ Resuming run `{cp.get('run_id')}` (was **{cp.get('state')}**)\n"
                f"- Strategy: `{chosen_strategy}` · Thinking: `{thinking_level}` (was `{cp.get('thinking_level')}`)\n"
                f"- Already processed: `{cp.get('processed', [])}`\n"
                + _mid_issue_note(cp)
                + f"- Remaining: `{selected_issue_nums}`\n"
                + (f"- Skipped (no longer among the {goal_desc}): `{dropped}`\n" if dropped else "")
                + "\n",
            )
            cp["skipped"] = sorted({*cp.get("skipped", []), *dropped})
            if not selected_issue_nums:
                set_checkpoint_state(cwd, cp, STATE_FINISHED, event="resume", note="nothing left to process")
                details = {"command": "/resume", "run_id": cp.get("run_id"), "processed_issues": cp.get("processed", []),
                           "strategy": chosen_strategy, "thinking_level": thinking_level}
                write_status(cwd, STATE_FINISHED, {**details, "session_id": session_id})
                append_session_status(cwd, session_id, STATE_FINISHED, details)
                send_chunk(session_id, "Nothing left to resume — every remaining issue was already handled or closed.\n")
                return
            cp["resume_count"] = int(cp.get("resume_count", 0)) + 1
            cp["thinking_level"] = thinking_level
        else:
            # ---- New run: triage, pick a strategy, create a checkpoint ----
            user_prompt = ctx.clean_prompt
            zed_context = ctx.zed_context
            if ctx.cmd_name == "continuous":  # next round: only issues this session has not attempted yet
                _ROUNDS["round"] = int(_ROUNDS.get("round") or 0) + 1
                issues = [i for i in issues if int(i.get("number") or 0) not in _ROUNDS["attempted"]]
                write_horizon(cwd, "running", f"Round {_ROUNDS['round']} · {len(issues)} issue(s)", open=len(issues))
                send_chunk(session_id, f"### 🔁 Round {_ROUNDS['round']} — {len(issues)} open issue(s), easiest first\n")
            wants_backlog = ctx.cmd_name in BACKLOG_COMMANDS
            if not issues and (wants_backlog or not (user_prompt.strip() or zed_context.strip())):
                # A backlog request with an empty backlog must not turn into a vague local task.
                total_open = count_open_issues(cwd) if board is None and label not in ("*", "all") else 0
                hint = ""
                if total_open:
                    hint = (
                        f"\n- The repository has **{total_open}** open issue(s) without the `{label}` label. "
                        f"Label the ones the team should work on with `{label}`, or set `ACP_ISSUE_LABEL=*` "
                        "(or `\"issue_label\": \"*\"` in `.agent-team/config.json`) to use every open issue."
                    )
                try:
                    tds = [t for t in json.loads(_todos_path(cwd).read_text(encoding="utf-8")) if isinstance(t, dict) and not t.get("done")]
                except (OSError, ValueError):
                    tds = []
                if tds:
                    errs = [t for t in tds if t.get("error")]
                    hint += (f"\n- You have **{len(tds)}** open todo(s) in Orcha - UI"
                             + (f"; {len(errs)} could not become an issue: {_one_line(errs[0]['error'], 160)}" if errs else "")
                             + (" (personal 🔒 or the \"Team works on my todos\" switch is off)" if not errs else "") + ".")
                send_chunk(session_id, f"### Nothing to do\n- Found no {goal_desc}.{hint}\n")
                details = {"processed_issues": [], "thinking_level": thinking_level, "note": f"no {goal_desc}"}
                write_status(cwd, STATE_FINISHED, {**details, "session_id": session_id})
                append_session_status(cwd, session_id, STATE_FINISHED, details)
                return

            if not issues:
                send_chunk(
                    session_id,
                    f"- No {goal_desc}: treating your prompt itself as a local task (`#0`). "
                    "Its result stays on local `agent/issue-0-*` branches; no PR is opened.\n\n",
                )
                issues = [{
                    "number": 0,
                    "title": user_prompt.strip()[:80] or "Zed Context Task",
                    "body": f"{user_prompt}\n\n{zed_context}".strip(),
                    "labels": [{"name": "local-prompt"}],
                }]
            all_issues = issues

            backlog_plan, ranking_md = rank_and_plan_backlog(
                pool=pool,
                agents_filename=agents_filename,
                agents_rules=agents_rules,
                issues=issues,
                catalog=catalog,
                quota=quota,
                thinking_level=thinking_level,
                user_prompt=user_prompt,
                zed_context=zed_context,
                live_log_path=live_dir / "triage.log",
            )
            (team_dir / "00-backlog-ranking.md").write_text(
                f"# Backlog Ranking & Strategy Plan\n\n- **Thinking Level:** `{thinking_level}`\n\n{ranking_md}\n\n```json\n{json.dumps(backlog_plan, indent=2)}\n```\n",
                encoding="utf-8",
            )
            note_doc_author(cwd, "00-backlog-ranking.md", [{"name": "Triage", "provider": "", "key": "triage", "persona": "scout"}])
            send_chunk(
                session_id,
                f"Scanned **{len(issues)}** goal(s) ({goal_desc}) and saved `.agent-team/00-backlog-ranking.md`.\n\n{ranking_md}\n\n",
            )

            if ctx.cmd_name == "triage":
                details = {"command": "/triage", "total_issues": len(issues), "thinking_level": thinking_level}
                write_status(cwd, STATE_FINISHED, {**details, "session_id": session_id})
                append_session_status(cwd, session_id, STATE_FINISHED, details)
                send_chunk(session_id, "### `/triage` Complete — No worktrees or PRs created.\n")
                return

            slash_strategy_map = {
                "all-issues": STRATEGY_SEQUENTIAL_SWEEP,
                "quick-wins": STRATEGY_QUICK_WINS,
                "cluster": STRATEGY_RELATED_CLUSTER,
                "deep-dive": STRATEGY_SINGLE_DEEP_DIVE,
                "sweep": STRATEGY_SEQUENTIAL_SWEEP,
                "continuous": STRATEGY_CONTINUOUS,
            }
            chosen_strategy = slash_strategy_map.get(ctx.cmd_name or "") or detect_explicit_strategy(user_prompt)

            strategies_map = backlog_plan.get("strategies", {})
            all_issue_nums = [int(i["number"]) for i in issues]

            def resolve_issue_list(strat_key: str) -> list[int]:
                if strat_key == STRATEGY_CONTINUOUS:
                    return continuous_issue_order(backlog_plan, all_issue_nums)
                raw_list = strategies_map.get(strat_key) or []
                valid: list[int] = []
                for n in raw_list:
                    try:
                        num = int(n)
                    except (TypeError, ValueError):
                        continue
                    if num in all_issue_nums and num not in valid:
                        valid.append(num)
                if valid:
                    return valid
                if strat_key == STRATEGY_QUICK_WINS:
                    return all_issue_nums[:5]
                if strat_key == STRATEGY_RELATED_CLUSTER:
                    return all_issue_nums[:3]
                if strat_key == STRATEGY_SINGLE_DEEP_DIVE:
                    return all_issue_nums[:1]
                return all_issue_nums

            if not chosen_strategy and len(all_issue_nums) == 1:
                chosen_strategy = STRATEGY_SINGLE_DEEP_DIVE  # one task: nothing to choose between
            if not chosen_strategy:
                qw_nums = resolve_issue_list(STRATEGY_QUICK_WINS)
                cl_nums = resolve_issue_list(STRATEGY_RELATED_CLUSTER)
                dd_nums = resolve_issue_list(STRATEGY_SINGLE_DEEP_DIVE)
                sw_nums = resolve_issue_list(STRATEGY_SEQUENTIAL_SWEEP)
                options = [
                    {
                        "optionId": STRATEGY_QUICK_WINS,
                        "name": f"1. Top {len(qw_nums)} Quick Wins {qw_nums} [Recommended | High ROI, Low Quota Burn]",
                        "kind": "allow_once",
                    },
                    {
                        "optionId": STRATEGY_RELATED_CLUSTER,
                        "name": f"2. Related Cluster {cl_nums} [Cohesive | Shared Module, Fewer Conflicts]",
                        "kind": "allow_once",
                    },
                    {
                        "optionId": STRATEGY_SINGLE_DEEP_DIVE,
                        "name": f"3. Single Deep-Dive {dd_nums} [Safe | Focused Architecture & Review]",
                        "kind": "allow_once",
                    },
                    {
                        "optionId": STRATEGY_SEQUENTIAL_SWEEP,
                        "name": f"4. Sequential Sweep ({len(sw_nums)} issues) [Hands-Off | Auto-Stops at >=80% Quota]",
                        "kind": "allow_once",
                    },
                ]
                chosen_strategy = request_permission_choice(
                    session_id=session_id,
                    title=f"Select backlog strategy for {len(issues)} goal(s):",
                    options=options,
                    default_option_id=STRATEGY_QUICK_WINS,
                )

            selected_issue_nums = resolve_issue_list(chosen_strategy)
            issue_by_num = {int(i["number"]): i for i in issues}
            cp = _new_checkpoint(ctx, chosen_strategy, selected_issue_nums, issue_by_num)
            if chosen_strategy == STRATEGY_CONTINUOUS:
                cp["round"] = _ROUNDS.get("round", 1)
                cp["rounds_attempted"] = sorted(_ROUNDS.get("attempted") or [])
            cp["efforts"] = {
                str(r.get("number")): str(r.get("effort", "")).lower()
                for r in backlog_plan.get("ranked_issues", []) if isinstance(r, dict)
            }

        # ---- Shared execution loop (checkpointed after every issue) ----
        stop_at_80_pct = chosen_strategy == STRATEGY_SEQUENTIAL_SWEEP and quota_guard(cwd) is not None
        set_checkpoint_state(
            cwd, cp, STATE_RUNNING, claim=True, event="resumed" if resume is not None else "started",
        )

        send_chunk(
            session_id,
            f"### Selected Strategy: **`{chosen_strategy}`** (Thinking: **`{thinking_level}`**) -> Issues `{selected_issue_nums}`"
            + (" (auto-stops when 5h or 30d spend >= 80%)" if stop_at_80_pct else "")
            + "\n\n",
        )

        paused_reasons: list | None = None
        cfg_now = load_team_config(cwd)
        try:
            max_parallel = int(os.environ.get("ACP_MAX_PARALLEL") or cfg_now.get("max_parallel_issues") or 2)
        except ValueError:
            max_parallel = 3
        work = [n for n in selected_issue_nums if issue_by_num.get(n)]
        healthy = healthy_providers(pool, cwd)
        lanes = max(1, min(max_parallel, max(1, len(healthy)), max(1, len(work))))
        parallel = lanes > 1
        if parallel:
            send_chunk(
                session_id,
                f"- Running up to **{lanes} issues in parallel** (healthy providers: "
                + ", ".join(f"`{p}`" for p in healthy) + "). Each lane prefers its own provider; reviews use a different one.\n\n",
            )

        cp_lock = threading.RLock()
        with cp_lock:
            legacy = cp.pop("issue_progress", None)
            progress_map = cp.setdefault("issues_progress", {})
            if isinstance(legacy, dict) and legacy.get("issue") is not None:
                progress_map.setdefault(str(legacy["issue"]), legacy)
            cp["current_issues"] = []
            cp.pop("current_issue", None)
            save_checkpoint(cwd, cp)

        def run_lane(num: int, lane_provider: str | None, review_provider: str | None) -> dict:
            target_issue = issue_by_num[num]
            lane_worktrees: list[str] = []
            lane_branches: list[str] = []

            def on_progress(progress: dict) -> None:
                with cp_lock:
                    cp.setdefault("issues_progress", {})[str(num)] = progress
                    save_checkpoint(cwd, cp)

            lane_note = f" · lane `{lane_provider}` (reviews: `{review_provider}`)" if parallel and lane_provider else ""
            send_chunk(session_id, f"\n---\n## Processing Issue #{num}: {target_issue.get('title', '')}{lane_note}\n")
            if target_issue.get("goal_reason") and target_issue["goal_reason"] != "Todo":
                send_chunk(session_id, (f"- 📝 {target_issue['goal_reason']}\n" if "todo" in str(target_issue['goal_reason'])
                                        else f"- Reclaimed: {target_issue['goal_reason']}\n"))
            claimed = bool(board is not None and num > 0 and board.claim(num, str(cp.get("run_id"))))
            if claimed:
                send_chunk(session_id, f"- Board: `#{num}` → In Progress (heartbeat every {int(board.heartbeat_seconds // 60)} min)\n")
            heartbeat = HeartbeatThread(board, num, str(cp.get("run_id"))) if claimed else None
            if heartbeat is not None:
                heartbeat.start()
            try:
                outcome = execute_single_issue(
                    session_id=session_id,
                    cwd=cwd,
                    target_issue=target_issue,
                    all_issues=all_issues,
                    agents_filename=agents_filename,
                    agents_rules=agents_rules,
                    catalog=catalog,
                    quota=quota,
                    thinking_level=thinking_level,
                    pool=pool,
                    names=names,
                    created_worktrees=lane_worktrees,
                    created_branches=lane_branches,
                    user_prompt=user_prompt,
                    zed_context=zed_context,
                    initial_branch=ctx.initial_branch,
                    progress=(cp.get("issues_progress") or {}).get(str(num)),
                    on_progress=on_progress,
                    label_swap=board is None,
                    lane_provider=lane_provider if parallel else None,
                    review_provider=review_provider if parallel else None,
                    # Full boards make Zed re-render a growing chat on every change; the dashboard shows them anyway.
                    compact=parallel or not load_team_config(cwd).get("zed_boards", False),
                )
            except BaseException as exc:
                on_break = isinstance(exc, RunOnBreak)
                if claimed and on_break and _BREAK.until:
                    with cp_lock:
                        held_claims.append(num)  # break-and-wait: keep the claim, heartbeats continue
                elif claimed:
                    board.release(num)  # back to Todo; a hard kill instead leaves a heartbeat that goes stale
                _release_live_mount(cwd, ctx.initial_branch)
                if isinstance(exc, RunCancelled):
                    with cp_lock:
                        keep = saved_branches()
                    cleanup_failed_artifacts(
                        cwd=cwd, created_worktrees=lane_worktrees, created_branches=lane_branches,
                        delete_branches=True, restore_branch=ctx.initial_branch, keep_branches=keep, issue_num=num,
                    )
                    write_lane_status(cwd, str(num), {
                        "state": STATE_ON_BREAK if on_break else STATE_CANCELLED, "finished_at": _now_iso(),
                    })
                    if on_break:
                        saved = len(((cp.get("issues_progress") or {}).get(str(num)) or {}).get("completed") or {})
                        send_chunk(session_id, f"- ☕ `#{num}` paused at a safe point ({saved} subtask(s) saved).\n")
                else:
                    with cp_lock:
                        keep = saved_branches()
                    actions = cleanup_failed_artifacts(
                        cwd=cwd, created_worktrees=lane_worktrees, created_branches=lane_branches,
                        delete_branches=True, restore_branch=ctx.initial_branch, keep_branches=keep, issue_num=num,
                    )
                    write_lane_status(cwd, str(num), {
                        "state": STATE_ABORTED, "finished_at": _now_iso(), "error": _one_line(exc, 300),
                    })
                    send_chunk(
                        session_id,
                        f"\n**Issue #{num} failed:** `{_one_line(exc, 300)}`\n"
                        + "".join(f"- {a}\n" for a in actions)
                        + ("- Whole-backlog mode: counted as a failed attempt; the team carries on.\n"
                           if cp.get("strategy") == STRATEGY_CONTINUOUS and not isinstance(exc, RunCancelled)
                           else "- Other lanes keep running; no new issues will start.\n" if parallel else ""),
                    )
                    if cp.get("strategy") == STRATEGY_CONTINUOUS:
                        # Rounds must not die on one issue: record it, Horizon retries it in a later round.
                        with cp_lock:
                            cp.setdefault("processed", []).append(num)
                            cp.setdefault("failed", {})[str(num)] = _one_line(exc, 300)
                            cp["current_issues"] = [n for n in cp.get("current_issues", []) if n != num]
                            save_checkpoint(cwd, cp)
                        return {"failed": True}
                raise
            finally:
                if heartbeat is not None:
                    heartbeat.stop()
            if claimed:
                if outcome.get("pr_url") and delivery_mode(cwd) == "push":
                    send_chunk(session_id, f"- Board: `#{num}` → {board.finish(num)}\n")
                elif outcome.get("pr_url"):
                    new_status = board.complete(num, outcome["pr_url"])
                    send_chunk(session_id, f"- Board: `#{num}` → {new_status}\n")
                else:
                    board.release(num)
                    send_chunk(session_id, f"- Board: `#{num}` → back to Todo (no PR this run)\n")
            write_lane_status(cwd, str(num), {
                "state": STATE_FINISHED, "finished_at": _now_iso(), "pr_url": outcome.get("pr_url"),
                "verdict": "APPROVED" if outcome.get("approved") else "NEEDS_REVISION",
            })
            with cp_lock:
                cp.setdefault("processed", []).append(num)
                if outcome.get("pr_url"):
                    cp.setdefault("delivered", []).append(num)  # PR opened / pushed: never retried
                cp["current_issues"] = [n for n in cp.get("current_issues", []) if n != num]
                cp.get("issues_progress", {}).pop(str(num), None)
                save_checkpoint(cwd, cp)
            return outcome

        held_claims: list[int] = []
        pending = list(work)
        active: dict = {}
        lane_errors: list[tuple[int, BaseException]] = []
        stop_starting = False
        first_start = True
        executor = ThreadPoolExecutor(max_workers=lanes, thread_name_prefix="lane")
        try:
            announced_break = False
            while pending or active:
                if _CANCEL_EVENT.is_set():
                    stop_starting = True
                _BREAK.poll_file(cwd)
                if _BREAK.requested.is_set() and not stop_starting:
                    stop_starting = True
                if _BREAK.requested.is_set() and not announced_break:
                    announced_break = True
                    write_status(cwd, STATE_RUNNING, {"break_requested": True, "resume_at": _BREAK.until})
                    send_chunk(
                        session_id,
                        "\n### ☕ Break requested"
                        + (f" (until {fmt_clock(_BREAK.until)})" if _BREAK.until else "")
                        + f"\n- {len(active)} active lane(s) finish their current step, then pause. No new issues start.\n",
                    )
                while pending and not stop_starting and len(active) < lanes:
                    # On resume, check quota before the *first* issue too (the run may have paused for quota).
                    if not first_start or resume is not None:
                        quota = get_opencode_quota_report()
                        pressure = quota.get("pressure", evaluate_quota_pressure(quota))
                        if stop_at_80_pct and pressure.get("tight_quota"):
                            paused_reasons = pressure.get("reasons") or ["quota >= 80%"]
                            send_chunk(
                                session_id,
                                f"\n**Sequential Sweep Paused:** 5h or 30d quota reached >= 80% (`{paused_reasons}`) "
                                f"after issues `{cp.get('processed', [])}`. Run **`/resume`** once the quota window recovers.\n",
                            )
                            stop_starting = True
                            break
                    first_start = False
                    num = pending.pop(0)
                    busy = {prov for (_, prov) in active.values() if prov}
                    lane_provider, review_provider = pick_lane_providers(
                        pool, cwd, cfg_now, busy, str((cp.get("efforts") or {}).get(str(num), "")),
                    )
                    with cp_lock:
                        cp.setdefault("current_issues", []).append(num)
                        save_checkpoint(cwd, cp)
                    active[executor.submit(run_lane, num, lane_provider, review_provider)] = (num, lane_provider)
                if not active:
                    break
                done, _ = wait(list(active), timeout=0.5, return_when=FIRST_COMPLETED)
                for fut in done:
                    num, _prov = active.pop(fut)
                    exc = fut.exception()
                    if exc is not None:
                        lane_errors.append((num, exc))
                        stop_starting = True
        finally:
            executor.shutdown(wait=True)

        with cp_lock:
            cp["held_claims"] = held_claims
        real_errors = [(n, e) for n, e in lane_errors if not isinstance(e, RunCancelled)]
        if real_errors:
            if len(real_errors) == 1:
                raise real_errors[0][1]
            raise RuntimeError("; ".join(f"#{n}: {_one_line(e, 200)}" for n, e in real_errors))
        if _CANCEL_EVENT.is_set() or any(not isinstance(e, RunOnBreak) for _, e in lane_errors):
            raise next((e for _, e in lane_errors if not isinstance(e, RunOnBreak)), RunCancelled())
        if _BREAK.requested.is_set() and remaining_issues(cp):
            raise RunOnBreak("team is taking a break")
        _BREAK.clear()

        final_state = STATE_PAUSED_QUOTA if paused_reasons else STATE_FINISHED
        set_checkpoint_state(cwd, cp, final_state, **({"note": _one_line(paused_reasons, 200)} if paused_reasons else {}))
        finish_details = {
            "command": ctx.cmd_name or "default",
            "run_id": cp.get("run_id"),
            "strategy": chosen_strategy,
            "thinking_level": thinking_level,
            "processed_issues": cp.get("processed", []),
            "remaining_issues": remaining_issues(cp),
            "active_providers": pool.active_names(),
        }
        write_status(cwd, final_state, {**finish_details, "session_id": session_id})
        append_session_status(cwd, session_id, final_state, finish_details)

    except RunOnBreak:
        cleanup_failed_artifacts(
            cwd=cwd, created_worktrees=created_worktrees, created_branches=created_branches,
            delete_branches=True, restore_branch=ctx.initial_branch, keep_branches=saved_branches(),
        )
        until = _BREAK.until
        if cp is not None:
            cp["break_until"] = until
            cp["break_source"] = _BREAK.source
            set_checkpoint_state(cwd, cp, STATE_ON_BREAK, note=f"break until {fmt_clock(until)}" if until else "break")
        _BREAK.clear()
        details = {
            "command": ctx.cmd_name or "default",
            "run_id": cp.get("run_id") if cp else None,
            "processed_issues": cp.get("processed", []) if cp else [],
            "remaining_issues": remaining_issues(cp) if cp else [],
            "resume_at": until,
        }
        write_status(cwd, STATE_ON_BREAK, {**details, "session_id": session_id, "break_requested": False})
        append_session_status(cwd, session_id, STATE_ON_BREAK, details)
        saved = sum(len((p or {}).get("completed") or {}) for p in ((cp or {}).get("issues_progress") or {}).values())
        send_chunk(session_id, break_summary(cp, saved, until))
        if until:
            held = list((cp or {}).get("held_claims") or [])
            if wait_out_break(ctx, until, board=board, held_claims=held, run_id=str((cp or {}).get("run_id"))):
                _AFTER_BREAK["resume"] = True

    except RunCancelled as exc:
        state = STATE_INTERRUPTED if _SHUTDOWN_EVENT.is_set() else STATE_CANCELLED
        cleanup_actions = cleanup_failed_artifacts(
            cwd=cwd,
            created_worktrees=created_worktrees,
            created_branches=created_branches,
            delete_branches=True,
            restore_branch=ctx.initial_branch,
            keep_branches=saved_branches(),
        )
        if cp is not None:
            set_checkpoint_state(cwd, cp, state, note=str(exc))
        details = {
            "command": ctx.cmd_name or "default",
            "run_id": cp.get("run_id") if cp else None,
            "reason": str(exc),
            "processed_issues": cp.get("processed", []) if cp else [],
            "cleanup_actions": cleanup_actions,
        }
        write_status(cwd, state, {**details, "session_id": session_id})
        append_session_status(cwd, session_id, state, details)
        hint = f" Run **`/resume`** to continue with `#{remaining_issues(cp)[0]}`." if cp and remaining_issues(cp) else ""
        send_chunk(session_id, f"\n**Run {state.lower()}:** {exc}{hint}\n")

    except Exception as exc:
        tb = traceback.format_exc()
        log(f"pipeline error: {exc}\n{tb}")
        cleanup_actions = cleanup_failed_artifacts(
            cwd=cwd,
            created_worktrees=created_worktrees,
            created_branches=created_branches,
            delete_branches=True,
            restore_branch=ctx.initial_branch,
            keep_branches=saved_branches(),
        )
        if cp is not None:
            set_checkpoint_state(cwd, cp, STATE_ABORTED, error=_one_line(exc, 500))
        error_details = {
            "command": ctx.cmd_name or "default",
            "run_id": cp.get("run_id") if cp else None,
            "error": str(exc),
            "thinking_level": thinking_level,
            "traceback": tb,
            "cleanup_actions": cleanup_actions,
        }
        write_status(cwd, STATE_ABORTED, {**error_details, "session_id": session_id})
        append_session_status(cwd, session_id, STATE_ABORTED, error_details)
        cleanup_md = "\n".join(f"- {act}" for act in cleanup_actions) or "- None needed"
        hint = (
            f"\nFix the cause, then run **`/resume`** to retry from `#{remaining_issues(cp)[0]}` "
            f"(already processed: `{cp.get('processed', [])}`).\n"
            if cp and remaining_issues(cp) else ""
        )
        send_chunk(
            session_id,
            f"\n**Pipeline Error:** `{exc}`\n\n"
            f"#### Automatic Failure Cleanup\n{cleanup_md}\n{hint}\n"
            f"```text\n{tb}\n```\n",
        )


# ==============================================================================
# 15. Turn Entry Point
# ==============================================================================

def run_team_workflow(session_id: str, cwd: str, user_prompt: str, zed_context: str) -> None:
    reconcile_stale_state(cwd, session_id)

    _, cur_branch_out, _ = run_raw(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, timeout=15)
    cur_branch = cur_branch_out.strip()
    initial_branch = cur_branch if cur_branch and cur_branch != "HEAD" else None

    cfg = load_team_config(cwd)
    cmd_name, thinking_level, clean_prompt, provider_target = parse_command_and_thinking(
        user_prompt=user_prompt,
        current_thinking=cfg.get("thinking_level", "medium"),
    )
    if thinking_level != cfg.get("thinking_level"):
        cfg["thinking_level"] = thinking_level
        save_team_config(cwd, cfg)

    append_session_prompt(cwd, session_id, user_prompt, zed_context, thinking_level, cmd_name)
    append_session_status(
        cwd,
        session_id,
        STATE_RUNNING,
        {"command": cmd_name or "default", "thinking_level": thinking_level},
    )

    ctx = TurnContext(
        session_id=session_id,
        cwd=cwd,
        raw_prompt=user_prompt,
        clean_prompt=clean_prompt,
        zed_context=zed_context,
        cmd_name=cmd_name,
        thinking_level=thinking_level,
        provider_target=provider_target,
        cfg=cfg,
        initial_branch=initial_branch,
    )

    if cmd_name is not None and cmd_name not in UTILITY_COMMANDS and cmd_name not in BACKLOG_COMMANDS:
        known = ", ".join(f"`/{c['name']}`" for c in SLASH_COMMANDS)
        _finish_turn(ctx, f"/{cmd_name}", f"Unknown command `/{cmd_name}`. Available: {known}", project_status=False)
        return

    handler = UTILITY_COMMANDS.get(cmd_name or "")
    if handler is None:
        _run_backlog(ctx)
        return

    try:
        handler(ctx)
    except RunCancelled as exc:
        state = STATE_INTERRUPTED if _SHUTDOWN_EVENT.is_set() else STATE_CANCELLED
        append_session_status(cwd, session_id, state, {"command": f"/{cmd_name}", "reason": str(exc)})
        send_chunk(session_id, f"\n`/{cmd_name}` {state.lower()}: {exc}\n")
    except Exception as exc:
        tb = traceback.format_exc()
        log(f"/{cmd_name} failed: {exc}\n{tb}")
        append_session_status(cwd, session_id, STATE_ABORTED, {"command": f"/{cmd_name}", "error": str(exc)})
        send_chunk(session_id, f"\n**`/{cmd_name}` failed:** `{exc}`\n\n```text\n{tb}\n```\n")


# ==============================================================================
# 16. ACP Stdio Main Loop (reader thread for responses, cancellation & EOF)
# ==============================================================================

def _read_linked_file(uri: str, limit: int = 200_000) -> str:
    """Best-effort read of a `resource_link` that points at a local file."""
    if not uri.startswith("file://"):
        return ""
    try:
        from urllib.parse import unquote, urlparse
        path = Path(unquote(urlparse(uri).path))
        if path.is_file() and path.stat().st_size <= limit:
            return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        pass
    return ""


def _collect_prompt(blocks: list) -> tuple[str, str]:
    prompt_parts: list[str] = []
    context_parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            prompt_parts.append(block.get("text", ""))
        elif btype == "resource":
            res = block.get("resource", {}) or {}
            context_parts.append(f"Attached Zed File ({res.get('uri', 'unknown')}):\n{res.get('text', '')}")
        elif btype == "resource_link":
            uri = str(block.get("uri", ""))
            body = _read_linked_file(uri)
            context_parts.append(
                f"Attached Zed File ({uri}):\n{body}" if body else f"Linked resource: {block.get('name') or uri} ({uri})"
            )
    return "\n".join(prompt_parts), "\n\n".join(context_parts)


_SCRIPT_PATH = os.path.abspath(__file__)


def _source_fingerprint() -> str:
    try:
        return hashlib.sha1(Path(_SCRIPT_PATH).read_bytes()).hexdigest()[:10]
    except OSError:
        return "?"


_STARTUP_FINGERPRINT = _source_fingerprint()
_RUN_ACTIVE = threading.Event()
_SERVER: "AcpServer | None" = None


def reload_if_source_changed(session_id: str, synthetic_prompt: str | None = None) -> None:
    """If acp_team_server.py changed on disk, re-exec into the new code (same pid, same pipes to Zed) and
    hand over the current request, optionally rewritten (e.g. '/resume now' after a break). Returns only
    when nothing changed or the new file does not load."""
    server = _SERVER
    if server is None or server.current_msg is None:
        return
    fp = _source_fingerprint()
    if fp in (_STARTUP_FINGERPRINT, server.reload_failed_fp):
        return
    msg = json.loads(json.dumps(server.current_msg))
    if synthetic_prompt:
        msg.setdefault("params", {})["prompt"] = [{"type": "text", "text": synthetic_prompt}]
    server.hot_reload(msg, session_id, fp)


def _prompt_text(msg: dict) -> str:
    blocks = ((msg.get("params") or {}).get("prompt") or [])
    return " ".join(str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()



# ==============================================================================
# Releases: a Release Steward bumps the version at milestones; /release history rebuilds the past
# ==============================================================================
#
# * After every round (Horizon) and at the end of one-off runs the Steward looks at what landed on the default
#   branch since the last release tag and decides: no release yet, or patch / minor / major (semver). It bumps
#   every version string (plugin header, readme "Stable tag", VERSION constants, package.json …), writes the
#   changelog, commits `chore(release): vX.Y.Z`, tags it and creates a GitHub Release with an installable zip.
#   Delivery follows /autopush: pushed directly, or as a release PR that is tagged once it is merged.
# * `/release history` reads all commits, proposes the releases the project *should* have had (versions that grow
#   step by step up to today's version) and, with `apply`, adds annotated tags on those historical commits, a
#   rebuilt CHANGELOG and `bin/build-release.sh`, so any old release can be built as a zip. History is never
#   rewritten: only tags and one commit are added.

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][\w.]+)?$")
RELEASE_COMMIT_PREFIX = "chore(release): v"


def _semver(v: str) -> tuple[int, int, int] | None:
    m = SEMVER_RE.match(str(v or "").strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def bump_version(v: str, level: str) -> str:
    a, b, c = _semver(v) or (0, 0, 0)
    if level == "major":
        return f"{a + 1}.0.0"
    if level == "minor":
        return f"{a}.{b + 1}.0"
    return f"{a}.{b}.{c + 1}"


def _plugin_main_file(root: Path) -> Path | None:
    for f in sorted(root.glob("*.php")):
        try:
            head = f.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        if re.search(r"^\s*\*?\s*Plugin Name\s*:", head, re.M):
            return f
    return None


def project_slug(root: Path) -> str:
    main = _plugin_main_file(root)
    return main.stem if main else root.name


_VERSION_RULES: list[tuple[str, re.Pattern]] = [
    ("header", re.compile(r"^(\s*\*?\s*Version\s*:\s*)(\d+\.\d+\.\d+[\w.-]*)", re.M)),
    ("stable", re.compile(r"^(Stable tag\s*:\s*)(\d+\.\d+\.\d+[\w.-]*)", re.M | re.I)),
    ("define", re.compile(r"(define\(\s*['\"][A-Z0-9_]*VERSION['\"]\s*,\s*['\"])(\d+\.\d+\.\d+[\w.-]*)(['\"])")),
    ("const", re.compile(r"(const\s+[A-Z0-9_]*VERSION\s*=\s*['\"])(\d+\.\d+\.\d+[\w.-]*)(['\"])")),
    ("json", re.compile(r'^(\s*"version"\s*:\s*")(\d+\.\d+\.\d+[\w.-]*)(")', re.M)),
]


def current_version(root: Path) -> str | None:
    main = _plugin_main_file(root)
    if main:
        m = _VERSION_RULES[0][1].search(main.read_text(encoding="utf-8", errors="replace")[:4000])
        if m:
            return m.group(2)
    for name in ("package.json", "composer.json"):
        f = root / name
        if f.exists():
            m = _VERSION_RULES[4][1].search(f.read_text(encoding="utf-8", errors="replace"))
            if m:
                return m.group(2)
    tag = latest_version_tag(str(root))
    return tag[1:] if tag else None


def version_files(root: Path, version: str) -> list[Path]:
    """Files that carry `version` in a known place (only those are bumped — nothing else is touched)."""
    out: list[Path] = []
    cands = [p for p in [_plugin_main_file(root), root / "readme.txt", root / "README.txt", root / "package.json",
                         root / "composer.json", root / "style.css"] if p and p.exists()]
    skip = {"vendor", "node_modules", ".git", "dist", "build", ".agent-team"}
    for p in root.rglob("*.php"):
        rel = p.relative_to(root).parts
        if len(rel) <= 3 and not (set(rel) & skip) and p not in cands:
            cands.append(p)
    for p in cands:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(m.group(2) == version for _, rx in _VERSION_RULES for m in rx.finditer(text)):
            out.append(p)
    return out


def stamp_version(root: Path, old: str, new: str) -> list[str]:
    changed = []
    for p in version_files(root, old):
        text = p.read_text(encoding="utf-8", errors="replace")
        orig = text
        for _, rx in _VERSION_RULES:
            text = rx.sub(lambda m: m.group(0).replace(m.group(2), new, 1) if m.group(2) == old else m.group(0), text)
        if text != orig:
            p.write_text(text, encoding="utf-8")
            changed.append(str(p.relative_to(root)))
    return changed


def latest_version_tag(cwd: str, ref: str | None = None) -> str | None:
    args = ["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*"] + ([ref] if ref else [])
    code, out, _ = run_raw(args, cwd=cwd, timeout=20)
    return out.strip() if code == 0 and out.strip() else None


def version_tags(cwd: str) -> dict[str, str]:
    """tag -> commit sha for all v1.2.3 tags."""
    _, out, _ = run_raw(["git", "for-each-ref", "--format=%(refname:short) %(*objectname) %(objectname)", "refs/tags/v*"],
                        cwd=cwd, timeout=20)
    tags = {}
    for ln in out.splitlines():
        parts = ln.split()
        if parts and _semver(parts[0]):
            tags[parts[0]] = parts[1] if len(parts) > 2 and parts[1] else parts[-1]
    return tags


def _changelog_insert(text: str, version: str, date: str, notes: list[str]) -> str:
    """Adds `## [version] - date` (Keep a Changelog). Entries under [Unreleased] move into the new version."""
    body = "\n".join(f"- {n}" for n in notes) or "- Maintenance release."
    if not text.strip():
        return f"# Changelog\n\nAll notable changes to this project are documented here.\n\n## [{version}] - {date}\n\n{body}\n"
    if re.search(rf"^##\s*\[?{re.escape(version)}\]?", text, re.M):
        return text
    m = re.search(r"^##\s*\[?Unreleased\]?.*$", text, re.M | re.I)
    if m:
        nxt = re.search(r"^##\s", text[m.end():], re.M)
        end = m.end() + (nxt.start() if nxt else len(text) - m.end())
        unreleased = text[m.end():end].strip()
        section = f"## [{version}] - {date}\n\n{unreleased or body}\n\n"
        return text[:m.end()] + "\n\n" + section + text[end:].lstrip("\n")
    first = re.search(r"^##\s", text, re.M)
    section = f"## [{version}] - {date}\n\n{body}\n\n"
    return (text[:first.start()] + section + text[first.start():]) if first else text.rstrip() + "\n\n" + section


def _readme_changelog_insert(text: str, version: str, notes: list[str]) -> str:
    """WordPress readme.txt: `= 1.2.3 =` under `== Changelog ==`."""
    m = re.search(r"^==\s*Changelog\s*==\s*$", text, re.M | re.I)
    if not m or re.search(rf"^=\s*{re.escape(version)}\s*=", text, re.M):
        return text
    entry = f"\n\n= {version} =\n" + "\n".join(f"* {n}" for n in (notes or ["Maintenance release."]))
    return text[:m.end()] + entry + text[m.end():]


BUILD_SCRIPT = r'''#!/usr/bin/env bash
# Builds an installable zip of any release:  bin/build-release.sh 1.4.0   (or v1.4.0, or HEAD)
# The version is stamped into the plugin header, readme "Stable tag" and VERSION constants of the zip, so even
# releases from before versions were maintained install as the right version. Output: dist/<slug>-<version>.zip
set -euo pipefail
ref="${1:-HEAD}"
[[ "$ref" =~ ^[0-9] ]] && ref="v$ref"
root="$(git rev-parse --show-toplevel)"; cd "$root"
slug="${SLUG:-__SLUG__}"
if [ "$ref" = "HEAD" ]; then
  ver="$(sed -nE 's/^[[:space:]*]*Version:[[:space:]]*([0-9][^[:space:]]*).*/\1/p' __MAIN__ | head -1)"
else
  git rev-parse -q --verify "refs/tags/$ref" >/dev/null || { echo "unknown release $ref (see: git tag -l 'v*')" >&2; exit 1; }
  ver="${ref#v}"
fi
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
git archive --format=tar --prefix="$slug/" "$ref" | tar -x -C "$tmp"
stamp() { [ -f "$1" ] && sed -i.orcha-bak -E "$2" "$1" && rm -f "$1.orcha-bak" || true; }
stamp "$tmp/$slug/__MAIN__" "s/^([[:space:]*]*Version:[[:space:]]*)[0-9][^[:space:]]*/\1$ver/"
stamp "$tmp/$slug/readme.txt" "s/^(Stable tag:[[:space:]]*)[^[:space:]]*/\1$ver/"
grep -rlE "define\([[:space:]]*['\"][A-Z0-9_]*VERSION['\"]" "$tmp/$slug" --include='*.php' 2>/dev/null | while read -r f; do
  stamp "$f" "s/(define\([[:space:]]*['\"][A-Z0-9_]*VERSION['\"][[:space:]]*,[[:space:]]*['\"])[^'\"]*/\1$ver/"
done
mkdir -p "$root/dist"
(cd "$tmp" && zip -qr "$root/dist/$slug-$ver.zip" "$slug")
echo "dist/$slug-$ver.zip"
'''

GITATTRIBUTES_EXPORT = """# Files that are not part of an installable release (bin/build-release.sh uses git archive)
/.github export-ignore
/.agent-team export-ignore
/.orcha export-ignore
/tests export-ignore
/node_modules export-ignore
/bin export-ignore
/dist export-ignore
/AGENTS.md export-ignore
/.gitattributes export-ignore
/.gitignore export-ignore
/phpunit.xml* export-ignore
/playwright.config.* export-ignore
/package-lock.json export-ignore
"""


def write_build_tooling(root: Path) -> list[str]:
    """bin/build-release.sh, export-ignore rules and dist/ in .gitignore (only what is missing)."""
    touched = []
    main = _plugin_main_file(root)
    script = root / "bin" / "build-release.sh"
    content = BUILD_SCRIPT.replace("__SLUG__", project_slug(root)).replace("__MAIN__", main.name if main else "*.php")
    if not script.exists() or script.read_text(encoding="utf-8") != content:
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(content, encoding="utf-8")
        script.chmod(0o755)
        touched.append("bin/build-release.sh")
    ga = root / ".gitattributes"
    old = ga.read_text(encoding="utf-8") if ga.exists() else ""
    if "export-ignore" not in old:
        ga.write_text(old + ("\n" if old and not old.endswith("\n") else "") + GITATTRIBUTES_EXPORT, encoding="utf-8")
        touched.append(".gitattributes")
    gi = root / ".gitignore"
    gtext = gi.read_text(encoding="utf-8") if gi.exists() else ""
    if not re.search(r"^/?dist/?$", gtext, re.M):
        gi.write_text(gtext + ("\n" if gtext and not gtext.endswith("\n") else "") + "/dist/\n", encoding="utf-8")
        touched.append(".gitignore")
    return touched


def build_release_zip(cwd: str, ref: str, out_dir: Path, version: str | None = None) -> Path | None:
    """Python twin of bin/build-release.sh: git archive of `ref` with the version stamped in."""
    import io
    import tarfile
    import zipfile
    root = Path(cwd).resolve()
    slug = project_slug(root)
    ver = version or (ref[1:] if _semver(ref) else (current_version(root) or "0.0.0"))
    main = _plugin_main_file(root)
    main_name = f"{slug}/{main.name}" if main else ""
    proc = subprocess.run(["git", "archive", "--format=tar", f"--prefix={slug}/", ref], cwd=cwd, capture_output=True, timeout=120)
    if proc.returncode != 0:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{slug}-{ver}.zip"
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar, zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            data = tar.extractfile(member).read()
            name = member.name
            if name.endswith((".php", ".txt")):
                text = data.decode("utf-8", "replace")
                if name == main_name:
                    text = re.sub(r"^(\s*\*?\s*Version\s*:\s*)\d+\.\d+\.\d+[\w.-]*", rf"\g<1>{ver}", text, count=1, flags=re.M)
                if name.endswith("readme.txt"):
                    text = re.sub(r"^(Stable tag\s*:\s*)\S+", rf"\g<1>{ver}", text, flags=re.M | re.I)
                if name.endswith(".php"):
                    text = re.sub(r"(define\(\s*['\"][A-Z0-9_]*VERSION['\"]\s*,\s*['\"])[^'\"]*", rf"\g<1>{ver}", text)
                data = text.encode("utf-8")
            info = zipfile.ZipInfo(name, date_time=time.localtime(member.mtime)[:6])
            info.external_attr = (member.mode & 0o777) << 16
            zf.writestr(info, data)
    return dest


def release_state(cwd: str) -> dict:
    try:
        return json.loads((Path(cwd).resolve() / ".agent-team" / "release_state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_release_state(cwd: str, st: dict) -> None:
    _atomic_write_json(Path(cwd).resolve() / ".agent-team" / "release_state.json", st)


def _release_log(cwd: str, md: str) -> None:
    """`.agent-team/05-releases.md`: the Steward's decisions (shown in Team documents)."""
    path = Path(cwd).resolve() / ".agent-team" / "05-releases.md"
    old = path.read_text(encoding="utf-8") if path.exists() else "# Releases\n\nDecisions of the Release Steward, newest first.\n"
    head, _, rest = old.partition("\n\n## ")
    path.write_text(f"{head}\n\n{md.strip()}\n" + (f"\n## {rest}" if rest else ""), encoding="utf-8")


def _unreleased_commits(cwd: str, base: str) -> tuple[str | None, list[str]]:
    run_raw(["git", "fetch", "--tags", "origin", base], cwd=cwd, timeout=120)
    ref = f"origin/{base}" if run_raw(["git", "rev-parse", "--verify", f"origin/{base}"], cwd=cwd, timeout=10)[0] == 0 else base
    tag = latest_version_tag(cwd, ref)
    rng = f"{tag}..{ref}" if tag else ref
    _, out, _ = run_raw(["git", "log", "--first-parent", "--format=%h %s", rng, "-n", "300"], cwd=cwd, timeout=30)
    commits = [ln for ln in out.splitlines() if ln.strip() and RELEASE_COMMIT_PREFIX not in ln]
    return tag, commits


def steward_decide(cwd: str, cur: str, tag: str | None, commits: list[str], force_level: str | None = None,
                   live_log: Path | None = None) -> dict:
    if force_level:
        return {"release": True, "level": force_level, "milestone": "", "reason": f"/release {force_level}",
                "notes": [re.sub(r"^\w+\s+", "", c) for c in commits[:25]]}
    prompt = f"""You are the RELEASE STEWARD of this software project (WordPress plugin). Do NOT edit any file.
Current version: {cur} · last release tag: {tag or "none yet"}.

Commits on the default branch since the last release (newest first):
{chr(10).join(commits[:150])}

Decide whether these changes deserve a release NOW and how big it is (semantic versioning):
- patch: bug fixes, small tweaks, performance, security fixes, docs/refactors that users do not notice
- minor: new user-visible features or a noticeable improvement — a milestone a user would care about
- major: ONLY for breaking changes (removed features, changed requirements, data migrations that cannot be undone)
Release when there is at least one user-relevant fix or feature. Do not release for chore/docs/test-only changes
unless at least 8 of them piled up. Prefer meaningful releases over one release per commit.
Write the notes for users of the plugin (not for developers): short, concrete, one line each, max 12.

Reply ONLY with JSON:
{{"release": true|false, "level": "patch|minor|major", "milestone": "<2-6 word name of this release>",
  "reason": "<one sentence>", "notes": ["<user-facing change>", "..."]}}"""
    cfg = load_team_config(cwd)
    pool = EndpointPool(cwd=cwd, active_providers=cfg.get("active_providers"))
    order = [p for p in pool.order_for(["claude", "open_ai", "gemini", "opencode", "openrouter"]) if p != "local"]
    _, answer, _ = pool.call_llm(order, prompt, workdir=cwd, thinking_level="low", live_log_path=live_log)
    plan = next((c for c in _json_candidates(answer) if "release" in c), None)
    if not plan:
        raise RuntimeError("the steward's answer could not be read")
    level = str(plan.get("level") or "patch").lower()
    plan["level"] = level if level in ("patch", "minor", "major") else "patch"
    plan["notes"] = [str(n).strip() for n in (plan.get("notes") or []) if str(n).strip()][:12]
    return plan


def _gh_release(cwd: str, tag: str, title: str, notes_md: str, asset: Path | None) -> str:
    args = ["gh", "release", "create", tag, "--title", title, "--notes", notes_md, "--verify-tag"]
    if asset and asset.exists():
        args.append(str(asset))
    code, out, err = run_raw(args, cwd=cwd, timeout=300)
    return out.strip().splitlines()[-1] if code == 0 and out.strip() else (f"(GitHub release failed: {_one_line(err or out, 120)})" if code else "")


def _tag_and_publish(cwd: str, sha: str, version: str, milestone: str, notes: list[str], gh: bool = True) -> dict:
    tag = f"v{version}"
    msg = f"{tag}" + (f" — {milestone}" if milestone else "") + "\n\n" + "\n".join(f"- {n}" for n in notes)
    if run_raw(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], cwd=cwd, timeout=10)[0] != 0:
        code, _, err = run_raw(["git", "tag", "-a", tag, sha, "-m", msg], cwd=cwd, timeout=30)
        if code != 0:
            return {"ok": False, "error": f"tag failed: {_one_line(err, 160)}"}
    code, _, err = run_raw(["git", "push", "origin", f"refs/tags/{tag}"], cwd=cwd, timeout=180)
    if code != 0:
        return {"ok": False, "error": f"pushing the tag failed: {_one_line(err, 160)}"}
    url = ""
    if gh and load_team_config(cwd).get("release_github", True) is not False:
        asset = build_release_zip(cwd, tag, Path(tempfile.mkdtemp(prefix="orcha-rel-"))) \
            if load_team_config(cwd).get("release_assets", True) is not False else None
        url = _gh_release(cwd, tag, f"{tag}" + (f" — {milestone}" if milestone else ""),
                          "\n".join(f"- {n}" for n in notes) or "Maintenance release.", asset)
    return {"ok": True, "tag": tag, "url": url}


def steward_release(cwd: str, session_id: str, force_level: str | None = None, reason: str = "round") -> dict:
    """The Release Steward's full cycle. Never raises (a failed release must not stop the team)."""
    root = Path(cwd).resolve()
    base = default_branch_name(cwd) or "main"
    st = release_state(cwd)
    if not st.get("pending") and not force_level and not _unreleased_commits(cwd, base)[1]:
        return {"skipped": "no changes"}  # nothing new: no Steward on the dashboard either
    tracker = TeamTracker(session_id=session_id, cwd=cwd, issue_label="Release",
                          lane_key="release", lane_meta={"issue_number": None, "title": "Release Steward", "state": STATE_RUNNING,
                                                         "started_at": _now_iso(), "log_prefix": "release--", "kind": "release"},
                          compact=True)
    tracker.personas["steward"] = "steward"
    label = f"Steward {random.choice(['Vera', 'Milo', 'Tess', 'Otto', 'Rhea', 'Bram'])}"
    live = root / ".agent-team" / "live" / "release--steward.log"
    live.parent.mkdir(parents=True, exist_ok=True)

    def say(text: str, status: str = "running") -> None:
        tracker.set_slot("steward", label, "release", text, status, ctx_used=0, ctx_max=64000, render=False)

    try:
        # 1) a release PR from earlier got merged → tag it now
        pend = st.get("pending")
        if pend:
            run_raw(["git", "fetch", "origin", base], cwd=cwd, timeout=120)
            _, sha, _ = run_raw(["git", "log", f"origin/{base}", "--first-parent", "-n", "1", "--format=%H",
                                 f"--grep={RELEASE_COMMIT_PREFIX}{pend['version']}", "-F"], cwd=cwd, timeout=30)
            if sha.strip():
                say(f"Release PR for v{pend['version']} was merged — tagging it")
                res = _tag_and_publish(cwd, sha.strip(), pend["version"], pend.get("milestone", ""), pend.get("notes", []))
                if res.get("ok"):
                    st.pop("pending", None)
                    st["last"] = {"version": pend["version"], "tag": res["tag"], "url": res.get("url"), "ts": time.time()}
                    save_release_state(cwd, st)
                    tracker.link("steward", "zed", f"🏷️ Released v{pend['version']}", kind="deliver")
                    say(f"Released v{pend['version']} " + (res.get("url") or ""), "done")
                    tracker.finish_lane(STATE_FINISHED, verdict="APPROVED", title=f"Release v{pend['version']}")
                    return {"released": pend["version"], "url": res.get("url")}
            say(f"Waiting for the release PR of v{pend['version']} to be merged", "done")
            tracker.finish_lane(STATE_FINISHED, verdict="GROOMED", title=f"Release v{pend['version']} · PR open")
            return {"pending": pend["version"]}
        cur = current_version(root) or "0.0.0"
        tag, commits = _unreleased_commits(cwd, base)
        if not commits:
            say(f"Nothing new since {tag or 'the start'} — no release", "done")
            tracker.finish_lane(STATE_FINISHED, verdict="GROOMED", title="Release · nothing new")
            return {"skipped": "no changes"}
        say(f"Reading {len(commits)} change(s) since {tag or 'the beginning'} (now v{cur})")
        tracker.link("zed", "steward", f"Release check · {len(commits)} change(s)", kind="assign")
        plan = steward_decide(cwd, cur, tag, commits, force_level, live)
        if not plan.get("release"):
            say(f"No release yet: {_one_line(plan.get('reason'), 90)}", "done")
            _release_log(cwd, f"## {time.strftime('%Y-%m-%d %H:%M')} · no release\n\n{plan.get('reason') or ''}\n\n"
                              f"_{len(commits)} unreleased commit(s) since {tag or 'the beginning'}._")
            note_doc_author(cwd, "05-releases.md", [{"name": label, "provider": "", "key": "steward", "persona": "steward"}])
            tracker.finish_lane(STATE_FINISHED, verdict="GROOMED", title="Release · not yet")
            return {"skipped": plan.get("reason")}
        # 2) bump in an isolated worktree from the default branch (its files decide the version, not the live folder)
        branch = f"orcha/release-{uuid.uuid4().hex[:6]}"
        wt = f"/tmp/{root.name}-release-{uuid.uuid4().hex[:6]}"
        with _GIT_LOCK:
            code, out, err = run_raw(["git", "worktree", "add", "-B", branch, wt, f"origin/{base}"], cwd=cwd, timeout=120)
        if code != 0:
            raise RuntimeError(f"worktree: {_one_line(err or out, 160)}")
        try:
            wroot = Path(wt)
            wcur = current_version(wroot) or cur
            tagged = _semver(tag or "") or (0, 0, 0)
            # never go backwards: files ahead of the last tag (bumped by hand) → release exactly that version
            new = wcur if tag and (_semver(wcur) or (0, 0, 0)) > tagged else bump_version(max(wcur, (tag or "v0.0.0")[1:], key=lambda v: _semver(v) or (0, 0, 0)), plan["level"])
            existing_tags = version_tags(cwd)
            while f"v{new}" in existing_tags:  # never reuse a tag
                new = bump_version(new, "patch")
            say(f"{plan['level']} release v{new}: {plan.get('milestone') or ''}")
            changed = stamp_version(wroot, wcur, new) if new != wcur else []
            date = time.strftime("%Y-%m-%d")
            cl = wroot / "CHANGELOG.md"
            cl.write_text(_changelog_insert(cl.read_text(encoding="utf-8") if cl.exists() else "", new, date, plan["notes"]), encoding="utf-8")
            changed.append("CHANGELOG.md")
            rd = wroot / "readme.txt"
            if rd.exists():
                rd.write_text(_readme_changelog_insert(rd.read_text(encoding="utf-8"), new, plan["notes"]), encoding="utf-8")
            changed += write_build_tooling(wroot)
            run_raw(["git", "add", "-A"], cwd=wt, timeout=30)
            commit_msg = f"{RELEASE_COMMIT_PREFIX}{new}" + (f" — {plan['milestone']}" if plan.get("milestone") else "") \
                         + "\n\n" + "\n".join(f"- {n}" for n in plan["notes"]) + f"\n\n{plan.get('reason') or ''}"
            nothing = run_raw(["git", "diff", "--cached", "--quiet"], cwd=wt, timeout=30)[0] == 0
            if not nothing:
                code, out, err = run_raw(["git", "commit", "--no-verify", "-m", commit_msg], cwd=wt, timeout=60)
                if code != 0:
                    raise RuntimeError(f"commit: {_one_line((err or '') + ' ' + (out or ''), 200)}")
            _, sha, _ = run_raw(["git", "rev-parse", "HEAD"], cwd=wt, timeout=10)
            sha = sha.strip()
            tracker.set_slot("github", f"Publisher {random.choice(['Nia', 'Leo', 'Ada', 'Kai'])}", "gh CLI",
                             f"Delivering v{new}", "running", ctx_used=0, ctx_max=32000, render=False)
            tracker.link("steward", "github", f"🏷️ v{new} · {plan['level']}", kind="handoff")
            entry = {"version": new, "milestone": plan.get("milestone", ""), "notes": plan["notes"], "level": plan["level"]}
            if nothing:  # files already carry the version (bumped by hand): tag the current commit, nothing to push
                res = _tag_and_publish(cwd, sha, new, plan.get("milestone", ""), plan["notes"])
                if not res.get("ok"):
                    raise RuntimeError(res.get("error"))
                st["last"] = {"version": new, "tag": res["tag"], "url": res.get("url"), "ts": time.time()}
                outcome = {"released": new, "url": res.get("url")}
                done_text = f"Released v{new} " + (res.get("url") or "")
            elif delivery_mode(cwd) == "push":
                code, _, err = run_raw(["git", "push", "origin", f"HEAD:{base}"], cwd=wt, timeout=180)
                if code != 0:  # someone pushed meanwhile: replay the release commit on top, once
                    run_raw(["git", "fetch", "origin", base], cwd=wt, timeout=120)
                    if run_raw(["git", "rebase", f"origin/{base}"], cwd=wt, timeout=120)[0] != 0:
                        run_raw(["git", "rebase", "--abort"], cwd=wt, timeout=30)
                        raise RuntimeError(f"push to {base} failed: {_one_line(err, 160)}")
                    sha = run_raw(["git", "rev-parse", "HEAD"], cwd=wt, timeout=10)[1].strip()
                    code, _, err = run_raw(["git", "push", "origin", f"HEAD:{base}"], cwd=wt, timeout=180)
                    if code != 0:
                        raise RuntimeError(f"push to {base} failed: {_one_line(err, 160)}")
                res = _tag_and_publish(cwd, sha, new, plan.get("milestone", ""), plan["notes"])
                if not res.get("ok"):
                    raise RuntimeError(res.get("error"))
                st["last"] = {"version": new, "tag": res["tag"], "url": res.get("url"), "ts": time.time()}
                outcome = {"released": new, "url": res.get("url")}
                done_text = f"Released v{new} " + (res.get("url") or "")
            else:
                run_raw(["git", "push", "-u", "origin", branch, "--force-with-lease"], cwd=wt, timeout=180)
                code, out, err = run_raw(["gh", "pr", "create", "--base", base, "--head", branch, "--title",
                                          f"{RELEASE_COMMIT_PREFIX}{new}" + (f" — {plan['milestone']}" if plan.get("milestone") else ""),
                                          "--body", f"Release **v{new}** ({plan['level']}) — merge to tag and publish it.\n\n"
                                          + "\n".join(f"- {n}" for n in plan["notes"]) + f"\n\n_{plan.get('reason') or ''}_"],
                                         cwd=wt, timeout=120)
                pr = out.strip().splitlines()[-1] if code == 0 and out.strip() else ""
                st["pending"] = {**entry, "pr": pr}
                outcome = {"pending": new, "pr": pr}
                done_text = f"Release PR for v{new} " + (pr or f"(PR failed: {_one_line(err, 80)})")
            save_release_state(cwd, st)
            tracker.set_slot("github", tracker.slots["github"].role, "gh CLI", done_text, "done", render=False)
            tracker.link("github", "zed", done_text[:80], kind="deliver")
            say(f"v{new} ({plan['level']}): {plan.get('milestone') or ''}", "done")
            _release_log(cwd, f"## v{new} · {plan['level']} · {time.strftime('%Y-%m-%d %H:%M')}"
                              + (f" · {plan['milestone']}" if plan.get("milestone") else "")
                              + f"\n\n{plan.get('reason') or ''}\n\n" + "\n".join(f"- {n}" for n in plan["notes"])
                              + f"\n\n{done_text}\n\nFiles: {', '.join(f'`{c}`' for c in changed)}")
            note_doc_author(cwd, "05-releases.md", [{"name": label, "provider": "", "key": "steward", "persona": "steward"}])
            tracker.finish_lane(STATE_FINISHED, verdict="APPROVED", title=f"Release v{new}", pr_url=outcome.get("pr") or outcome.get("url"))
            return outcome
        finally:
            with _GIT_LOCK:
                run_raw(["git", "worktree", "remove", "--force", wt], cwd=cwd, timeout=60)
    except Exception as exc:  # noqa: BLE001
        log(f"release steward: {exc}\n{traceback.format_exc()}")
        say(f"Release failed: {_one_line(exc, 100)}", "error")
        tracker.finish_lane(STATE_ABORTED, verdict="ABORTED_ERROR", error=_one_line(exc, 200), title="Release failed")
        return {"error": str(exc)}


def release_after_round(ctx: "TurnContext") -> None:
    """Called at the end of every round / one-off run (Horizon)."""
    if load_team_config(ctx.cwd).get("release_auto", True) is False:
        return
    if not version_tags(ctx.cwd):  # no release yet: one release for the whole history would be wrong
        st = release_state(ctx.cwd)
        if not st.get("hinted"):
            st["hinted"] = time.time()
            save_release_state(ctx.cwd, st)
            send_chunk(ctx.session_id, "- 🏷️ This repository has no release tags yet. Run **`/release history`** once: the Release "
                                       "Steward reconstructs the past releases, then it bumps versions automatically after each round.\n")
        return
    res = steward_release(ctx.cwd, ctx.session_id)
    if res.get("released"):
        send_chunk(ctx.session_id, f"- 🏷️ **Release v{res['released']}** published" + (f": {res['url']}" if res.get("url") else "") + "\n")
    elif res.get("pending") and res.get("pr"):
        send_chunk(ctx.session_id, f"- 🏷️ Release **v{res['pending']}** is ready as a pull request: {res['pr']} — merge it and it is tagged next round.\n")
    elif res.get("error"):
        send_chunk(ctx.session_id, f"- ⚠️ Release Steward: {_one_line(res['error'], 160)}\n")


# ---------- /release history: give the past real releases ----------

def _history_commits(cwd: str, base: str) -> list[dict]:
    ref = f"origin/{base}" if run_raw(["git", "rev-parse", "--verify", f"origin/{base}"], cwd=cwd, timeout=10)[0] == 0 else "HEAD"
    _, out, _ = run_raw(["git", "log", "--first-parent", "--reverse", "--date=short", "--format=%H\t%ad\t%s", ref],
                        cwd=cwd, timeout=60)
    rows = []
    for ln in out.splitlines():
        parts = ln.split("\t", 2)
        if len(parts) == 3:
            rows.append({"sha": parts[0], "date": parts[1], "subject": parts[2]})
    return rows


def _file_version_anchors(cwd: str, commits: list[dict]) -> list[dict]:
    """Where the plugin header version changed in the history (hints, not rules)."""
    main = _plugin_main_file(Path(cwd).resolve())
    if not main:
        return []
    _, out, _ = run_raw(["git", "log", "--first-parent", "--reverse", "--format=%H", "--", main.name], cwd=cwd, timeout=60)
    anchors, last = [], None
    for sha in out.split():
        _, text, _ = run_raw(["git", "show", f"{sha}:{main.name}"], cwd=cwd, timeout=20)
        m = _VERSION_RULES[0][1].search(text[:4000])
        v = m.group(2) if m else None
        if v and v != last:
            anchors.append({"sha": sha, "version": v})
            last = v
    return anchors


def plan_release_history(cwd: str, live_log: Path | None = None) -> dict:
    root = Path(cwd).resolve()
    base = default_branch_name(cwd) or "main"
    run_raw(["git", "fetch", "--tags", "origin", base], cwd=cwd, timeout=120)
    commits = [c for c in _history_commits(cwd, base) if RELEASE_COMMIT_PREFIX not in c["subject"]]
    if not commits:
        raise RuntimeError("no commits found")
    cur = current_version(root) or "1.0.0"
    tags = version_tags(cwd)
    anchors = _file_version_anchors(cwd, commits)
    idx = {c["sha"]: i for i, c in enumerate(commits)}
    listing = "\n".join(f"{i}\t{c['date']}\t{c['sha'][:8]}\t{c['subject'][:110]}" for i, c in enumerate(commits))
    existing = ", ".join(f"{t}@{s[:8]}" for t, s in tags.items()) or "none"
    anchor_txt = ", ".join(f"{a['version']} first at #{idx.get(a['sha'], '?')}" for a in anchors) or "none"
    prompt = f"""You are the RELEASE STEWARD. This repository never had proper releases. Reconstruct the releases it should
have had, from its commit history (first-parent, oldest first; columns: index, date, sha, subject). Do NOT edit files.

{listing}

Today's version in the files: {cur}. Existing version tags (keep them, never change them): {existing}.
Version values found in the plugin header over time (only hints — a project that starts at a big number such as 1.5.0
had no real history behind it): {anchor_txt}.

Rules:
- Group the commits into meaningful milestones (a release = a state a user could install). Usually 1 release per
  ~5–25 commits, more for busy periods; follow the content, not the calendar.
- Versions grow by semver: patch = fixes/tweaks, minor = new features/milestones, major = breaking changes.
  Start the early history below 1.0.0 (e.g. 0.1.0) unless the history clearly shows a 1.0 launch.
- The LAST release must be at the LAST commit (index {len(commits) - 1}) with version exactly {cur}.
  Every earlier release must be lower than {cur}.
- Each release gets 2–8 short user-facing notes and a 2–6 word milestone name.

Reply ONLY with JSON: {{"releases": [{{"index": <commit index>, "version": "x.y.z", "milestone": "...", "notes": ["..."]}}]}}"""
    cfg = load_team_config(cwd)
    pool = EndpointPool(cwd=cwd, active_providers=cfg.get("active_providers"))
    order = [p for p in pool.order_for(["claude", "open_ai", "gemini", "opencode", "openrouter"]) if p != "local"]
    releases: list[dict] = []
    try:
        _, answer, _ = pool.call_llm(order, prompt, workdir=cwd, thinking_level="medium", live_log_path=live_log)
        plan = next((c for c in _json_candidates(answer) if isinstance(c.get("releases"), list)), None) or {}
        for r in plan.get("releases") or []:
            i = int(r.get("index", -1))
            if 0 <= i < len(commits) and _semver(str(r.get("version"))):
                releases.append({"index": i, "version": str(r["version"]).lstrip("v"), "milestone": str(r.get("milestone") or ""),
                                 "notes": [str(n) for n in (r.get("notes") or [])][:8]})
    except Exception as exc:  # noqa: BLE001
        log(f"release history plan: {exc}")
    releases = _validate_history(releases, commits, cur)
    for r in releases:
        r.update(sha=commits[r["index"]]["sha"], date=commits[r["index"]]["date"])
        r["exists"] = f"v{r['version']}" in tags
    return {"base": base, "current": cur, "commits": len(commits), "releases": releases, "tags": tags}


def _validate_history(releases: list[dict], commits: list[dict], cur: str) -> list[dict]:
    """Strictly growing versions at growing commits, all below `cur`, and `cur` at the last commit.
    Falls back to an even split when the plan is unusable."""
    curv = _semver(cur) or (1, 0, 0)
    last = len(commits) - 1
    good, prev_i, prev_v = [], -1, (-1, -1, -1)
    for r in sorted(releases, key=lambda r: r["index"]):
        v = _semver(r["version"])
        if r["index"] > prev_i and v and prev_v < v < curv and r["index"] < last:
            good.append(r)
            prev_i, prev_v = r["index"], v
    if len(good) < 1 and len(commits) > 6:  # fallback: every ~12 commits, 0.1.0, 0.2.0 … (patches when cur < 0.2)
        n = max(1, min(30, (len(commits) - 1) // 12))
        for k in range(n):
            i = min(last - 1, (k + 1) * (len(commits) - 1) // (n + 1))
            v = f"0.{k + 1}.0" if curv >= (0, n + 1, 0) else f"0.0.{k + 1}"
            if _semver(v) < curv:
                good.append({"index": i, "version": v, "milestone": "", "notes": [c["subject"] for c in commits[max(0, i - 4):i + 1]][:5]})
    good.append({"index": last, "version": cur, "milestone": "Current state",
                 "notes": next((r["notes"] for r in releases if r["index"] == last), []) or [commits[last]["subject"]]})
    return good


def _history_markdown(plan: dict) -> str:
    rows = "\n".join(f"| **v{r['version']}** | {r['date']} | `{r['sha'][:8]}` | {r.get('milestone') or ''} | "
                     f"{'; '.join(r.get('notes') or [])[:160]}{' _(tag exists)_' if r.get('exists') else ''} |" for r in plan["releases"])
    return (f"# Release history (proposal)\n\nReconstructed from **{plan['commits']}** commits on `{plan['base']}` · "
            f"today's version **{plan['current']}** · **{len(plan['releases'])}** releases.\n\n"
            "| Version | Date | Commit | Milestone | Notes |\n|---|---|---|---|---|\n" + rows +
            "\n\nApply with **`/release history apply`**: annotated tags on these commits (history itself is not changed), "
            "a rebuilt `CHANGELOG.md`, and `bin/build-release.sh <version>` to build any of them as an installable zip.\n")


def _rebuild_changelog(old: str, releases: list[dict]) -> str:
    """Keeps every existing section; adds a section for each reconstructed release that has none; newest first."""
    pre, sections = old, {}
    first = re.search(r"^##\s", old, re.M)
    if first:
        pre = old[:first.start()]
        for m in re.finditer(r"^##\s*\[?([^\]\s]+)\]?[^\n]*\n(.*?)(?=^##\s|\Z)", old[first.start():], re.M | re.S):
            sections[m.group(1).lstrip("v")] = m.group(0).rstrip() + "\n"
    if not pre.strip():
        pre = "# Changelog\n\nAll notable changes to this project are documented here.\n\n"
    out = [pre.rstrip() + "\n\n"]
    if "Unreleased" in sections:
        out.append(sections.pop("Unreleased") + "\n")
    known = {r["version"] for r in releases}
    allv = sorted(set(sections) | known, key=lambda v: _semver(v) or (0, 0, 0), reverse=True)
    for v in allv:
        if v in sections:
            out.append(sections[v] + "\n")
        else:
            r = next(x for x in releases if x["version"] == v)
            out.append(f"## [{v}] - {r['date']}\n\n" + (f"_{r['milestone']}_\n\n" if r.get("milestone") else "")
                       + "\n".join(f"- {n}" for n in (r.get("notes") or ["Maintenance release."])) + "\n\n")
    return "".join(out).rstrip() + "\n"


def apply_release_history(cwd: str, plan: dict, gh_releases: bool) -> dict:
    root = Path(cwd).resolve()
    base = plan["base"]
    created, failed = [], []
    for r in plan["releases"]:
        if r.get("exists"):
            continue
        tag = f"v{r['version']}"
        msg = tag + (f" — {r['milestone']}" if r.get("milestone") else "") + "\n\n" + "\n".join(f"- {n}" for n in r.get("notes") or [])
        if run_raw(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], cwd=cwd, timeout=10)[0] == 0:
            r["exists"] = True  # applied before: keep it
            continue
        code, _, err = run_raw(["git", "tag", "-a", tag, r["sha"], "-m", msg], cwd=cwd, timeout=30)
        (created if code == 0 else failed).append(tag if code == 0 else f"{tag}: {_one_line(err, 80)}")
    if created:
        code, _, err = run_raw(["git", "push", "origin"] + [f"refs/tags/{t}" for t in created], cwd=cwd, timeout=300)
        if code != 0:
            failed.append(f"push tags: {_one_line(err, 120)}")
    # one commit with CHANGELOG + build tooling
    branch, wt = "orcha/release-history", f"/tmp/{root.name}-release-history-{uuid.uuid4().hex[:5]}"
    delivered = ""
    with _GIT_LOCK:
        code, _, err = run_raw(["git", "worktree", "add", "-B", branch, wt, f"origin/{base}"], cwd=cwd, timeout=120)
    if code == 0:
        try:
            w = Path(wt)
            cl = w / "CHANGELOG.md"
            cl.write_text(_rebuild_changelog(cl.read_text(encoding="utf-8") if cl.exists() else "", plan["releases"]), encoding="utf-8")
            write_build_tooling(w)
            run_raw(["git", "add", "-A"], cwd=wt, timeout=30)
            if run_raw(["git", "diff", "--cached", "--quiet"], cwd=wt, timeout=30)[0] != 0:
                run_raw(["git", "commit", "--no-verify", "-m",
                         f"chore(release): reconstruct the release history ({len(plan['releases'])} releases)\n\n"
                         "Tags on the historical commits, CHANGELOG sections per release and bin/build-release.sh."], cwd=wt, timeout=60)
                if delivery_mode(cwd) == "push":
                    code, _, err = run_raw(["git", "push", "origin", f"HEAD:{base}"], cwd=wt, timeout=180)
                    delivered = f"pushed to `{base}`" if code == 0 else f"push failed: {_one_line(err, 120)}"
                else:
                    run_raw(["git", "push", "-u", "origin", branch, "--force-with-lease"], cwd=wt, timeout=180)
                    code, out, err = run_raw(["gh", "pr", "create", "--base", base, "--head", branch, "--title",
                                              "chore(release): reconstruct the release history", "--body",
                                              f"Adds a CHANGELOG section for each of the {len(plan['releases'])} reconstructed releases "
                                              "(tags are already pushed) and `bin/build-release.sh <version>` to build any of them."],
                                             cwd=wt, timeout=120)
                    delivered = out.strip().splitlines()[-1] if code == 0 and out.strip() else f"PR failed: {_one_line(err, 120)}"
        finally:
            with _GIT_LOCK:
                run_raw(["git", "worktree", "remove", "--force", wt], cwd=cwd, timeout=60)
    urls = publish_github_releases(cwd) if gh_releases else []
    st = release_state(cwd)
    last = plan["releases"][-1]
    st["last"] = {"version": last["version"], "tag": f"v{last['version']}", "ts": time.time(), "source": "history"}
    save_release_state(cwd, st)
    return {"created": created, "failed": failed, "delivered": delivered, "github": [u for u in urls if u]}


def _tag_notes(cwd: str, tag: str) -> tuple[str, str]:
    """(title, notes) from an annotated tag's message."""
    _, msg, _ = run_raw(["git", "tag", "-l", "--format=%(contents)", tag], cwd=cwd, timeout=15)
    lines = msg.strip().splitlines()
    title = lines[0].strip() if lines else tag
    body = "\n".join(lines[1:]).strip()
    return (title if title.startswith(tag) else tag), (body or "Release.")


def publish_github_releases(cwd: str, only: list[str] | None = None) -> list[str]:
    """A GitHub Release (notes from the tag + installable zip) for every version tag that has none yet."""
    tags = sorted(version_tags(cwd), key=lambda t: _semver(t) or (0, 0, 0))
    if only:
        tags = [t for t in tags if t in only or t.lstrip("v") in only]
    run_raw(["git", "push", "origin", "--tags"], cwd=cwd, timeout=300)
    tmpd = Path(tempfile.mkdtemp(prefix="orcha-gh-"))
    out = []
    for tag in tags:
        if run_raw(["gh", "release", "view", tag], cwd=cwd, timeout=30)[0] == 0:
            continue
        title, notes = _tag_notes(cwd, tag)
        asset = build_release_zip(cwd, tag, tmpd) if load_team_config(cwd).get("release_assets", True) is not False else None
        url = _gh_release(cwd, tag, title, notes, asset)
        out.append(f"{tag}: {url or 'created'}")
    return out


def cmd_release(ctx: "TurnContext") -> None:
    """`/release` status · `/release now [patch|minor|major]` · `/release auto on|off` ·
    `/release history` (proposal) · `/release history apply [--github]` · `/release build <version>`"""
    cwd, arg = ctx.cwd, ctx.clean_prompt.strip()
    root = Path(cwd).resolve()
    words = arg.split()
    sub = words[0].lower() if words else ""
    cfg = load_team_config(cwd)
    if sub == "auto" and len(words) > 1:
        cfg["release_auto"] = words[1].lower() in ("on", "true", "yes", "1")
        save_team_config(cwd, cfg)
        _finish_turn(ctx, "/release", f"### 🏷️ Automatic releases: **{'on' if cfg['release_auto'] else 'off'}**\n"
                     "- The Release Steward checks after every round whether the delivered work makes a release.", project_status=False)
        return
    if sub == "now":
        level = words[1].lower() if len(words) > 1 and words[1].lower() in ("patch", "minor", "major") else None
        send_chunk(ctx.session_id, "🏷️ The Release Steward is looking at the unreleased changes…\n")
        res = steward_release(cwd, ctx.session_id, force_level=level, reason="manual")
        if res.get("released"):
            msg = f"### 🏷️ Released **v{res['released']}**" + (f"\n- {res['url']}" if res.get("url") else "")
        elif res.get("pending"):
            msg = f"### 🏷️ Release **v{res['pending']}** waits for its pull request" + (f": {res['pr']}" if res.get("pr") else "")
        elif res.get("error"):
            msg = f"### ⚠️ Release failed\n- {res['error']}"
        else:
            msg = f"### 🏷️ No release\n- {res.get('skipped') or 'nothing to release'}"
        _finish_turn(ctx, "/release", msg, project_status=False)
        return
    if sub in ("github", "publish"):
        only = [w for w in words[1:] if w.lower() not in ("all", "--all")]
        send_chunk(ctx.session_id, "🏷️ Creating GitHub Releases (with installable zips) for tags that have none yet…\n")
        res = publish_github_releases(cwd, only or None)
        _finish_turn(ctx, "/release", "### 🏷️ GitHub Releases\n" + ("\n".join(f"- {r}" for r in res)
                     or "- Every version tag already has a GitHub Release."), project_status=False)
        return
    if sub == "build" and len(words) > 1 and words[1].lower() == "all":
        tags = sorted(version_tags(cwd), key=lambda t: _semver(t) or (0, 0, 0))
        built = [build_release_zip(cwd, t, root / "dist") for t in tags]
        _finish_turn(ctx, "/release", f"### 📦 Built {len([b for b in built if b])} release zip(s) in `dist/`\n"
                     + "\n".join(f"- `{b.relative_to(root)}`" for b in built if b), project_status=False)
        return
    if sub == "build":
        ver = words[1].lstrip("v") if len(words) > 1 else ""
        ref = f"v{ver}" if ver else "HEAD"
        dest = build_release_zip(cwd, ref, root / "dist", ver or None)
        build_note = (f"`{dest.relative_to(root)}` (install it in WordPress → Plugins → Upload)" if dest else f"unknown release `{ref}` (see `git tag -l \"v*\"` )")
        _finish_turn(ctx, "/release", f"### 📦 Build\n- {build_note}",
                     project_status=False)
    if sub == "history":
        live = root / ".agent-team" / "live" / "release--history.log"
        live.parent.mkdir(parents=True, exist_ok=True)
        path = root / ".agent-team" / "05-release-history.json"
        if len(words) > 1 and words[1].lower() == "apply":
            try:
                plan = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                _finish_turn(ctx, "/release", "Run **`/release history`** first (it shows the proposal), then `/release history apply`.",
                             project_status=False)
                return
            res = apply_release_history(cwd, plan, gh_releases="--github" in words or "--gh" in words)
            _finish_turn(ctx, "/release", f"### 🏷️ Release history applied\n- Tags created: **{len(res['created'])}** "
                         f"({', '.join(res['created'][:12])}{' …' if len(res['created']) > 12 else ''})\n"
                         + (f"- Problems: {'; '.join(res['failed'][:5])}\n" if res["failed"] else "")
                         + (f"- CHANGELOG + `bin/build-release.sh`: {res['delivered']}\n" if res["delivered"] else "")
                         + (f"- GitHub Releases: {len(res['github'])}\n" if res["github"] else "")
                         + "- Build any of them: `bin/build-release.sh 0.3.0` → `dist/<plugin>-0.3.0.zip` (or `/release build 0.3.0`).",
                         project_status=False)
            return
        send_chunk(ctx.session_id, "🏷️ The Release Steward reads the whole history (this takes a minute)…\n")
        plan = plan_release_history(cwd, live)
        _atomic_write_json(path, plan)
        md = _history_markdown(plan)
        (root / ".agent-team" / "05-release-history.md").write_text(md, encoding="utf-8")
        note_doc_author(cwd, "05-release-history.md", [{"name": "Release Steward", "provider": "", "key": "steward", "persona": "steward"}])
        _finish_turn(ctx, "/release", md + "\n_Nothing changed yet. `/release history apply` (add `--github` for GitHub Releases "
                     "with zips)._", project_status=False)
        return
    st = release_state(cwd)
    base = default_branch_name(cwd) or "main"
    tag, commits = _unreleased_commits(cwd, base)
    cur = current_version(root) or "?"
    files = [str(p.relative_to(root)) for p in version_files(root, cur)] if cur != "?" else []
    _finish_turn(ctx, "/release", (
        f"### 🏷️ Releases\n- Version in the files: **{cur}** ({', '.join(f'`{f}`' for f in files) or 'no version found'})\n"
        f"- Last release tag: **{tag or 'none'}** · unreleased commits on `{base}`: **{len(commits)}**\n"
        + (f"- Waiting for the release PR of v{st['pending']['version']}: {st['pending'].get('pr')}\n" if st.get("pending") else "")
        + f"- Automatic releases after each round: **{'off' if cfg.get('release_auto') is False else 'on'}** "
          f"({delivery_mode(cwd) == 'push' and 'pushed + tagged directly' or 'as a release PR, tagged once merged'})\n\n"
        "`/release now [patch|minor|major]` · `/release auto on|off` · `/release history [apply]` · "
        "`/release build <version|all>` · `/release github` (GitHub Releases with zips for every tag)"
    ), project_status=False)


# ==============================================================================
# /poke: wake a quiet worker — it has to say what it is doing (from evidence, not imagination)
# ==============================================================================

_LIVE_PROCS: dict[str, dict] = {}   # live log path -> {"proc", "started", "last", "provider", "restart"}


def _proc_tree(pid: int) -> list[dict]:
    """The worker CLI and everything it started (busiest first): what is it actually waiting for?"""
    code, out, _ = run_raw(["ps", "-A", "-o", "pid=,ppid=,pcpu=,etime=,command="], cwd="/", timeout=10)
    if code != 0:
        return []
    rows = {}
    for ln in out.splitlines():
        parts = ln.split(None, 4)
        if len(parts) == 5:
            try:
                rows[int(parts[0])] = {"pid": int(parts[0]), "ppid": int(parts[1]), "cpu": float(parts[2]),
                                       "etime": parts[3], "cmd": parts[4][:160]}
            except ValueError:
                continue
    tree, todo = [], [pid]
    while todo:
        p = todo.pop()
        if p in rows:
            tree.append(rows[p])
        todo += [r["pid"] for r in rows.values() if r["ppid"] == p]
    return sorted(tree, key=lambda r: -r["cpu"])


_TEAM_DIRS = (".agent-team/", ".orcha/")  # written by the team itself, not by the worker


def _workdir_changes(cwd: str, limit: int = 2000) -> tuple[int, float, str]:
    """What the worker has touched in `cwd` per `git status` (edits + untracked files, ignored files skipped):
    (file count, newest mtime, newest path). Cloud-backed CLIs (e.g. `agy`) think remotely and may print
    nothing until they finish, so file changes are the only local sign that they are working."""
    code, out, _ = run_raw(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=cwd, timeout=15)
    if code != 0:
        return 0, 0.0, ""
    entries = out.split("\0")
    count, newest, newest_path = 0, 0.0, ""
    i = 0
    while i < len(entries) and count < limit:
        entry = entries[i]
        i += 2 if entry[:1] in ("R", "C") else 1  # renames/copies carry the original path as an extra entry
        path = entry[3:]
        if len(entry) < 4 or path.startswith(_TEAM_DIRS):
            continue
        try:
            mtime = os.stat(os.path.join(cwd, path)).st_mtime
        except OSError:
            continue  # deleted files have no mtime
        count += 1
        if mtime > newest:
            newest, newest_path = mtime, path
    return count, newest, newest_path


def _find_poke_targets(cwd: str, query: str) -> list[tuple["TeamTracker", str]]:
    q = query.strip().lower()
    out = []
    for tr in _live_trackers(cwd):
        for key, sl in list(tr.slots.items()):
            if sl.status != "running" or key in ("herald",):
                continue
            lp = str(tr.lane_meta.get("log_prefix") or "")
            if not q or q in sl.role.lower() or q == key or q == f"{lp}{key}" or (q.startswith("#") and q[1:] == str(tr.lane_key)):
                out.append((tr, key))
    return out


def _fmt_secs(s: float) -> str:
    s = int(max(0, s))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def poke_agent(cwd: str, tr: "TeamTracker", key: str, restart: bool = False) -> dict:
    sl = tr.slots[key]
    lp = str(tr.lane_meta.get("log_prefix") or "")
    log_path = Path(cwd).resolve() / ".agent-team" / "live" / f"{lp}{key}.log"
    rec = _LIVE_PROCS.get(str(log_path))
    now = time.time()
    last = rec["last"] if rec else (log_path.stat().st_mtime if log_path.exists() else now)
    quiet = now - last
    elapsed = time.monotonic() - sl.started_at if sl.started_at else 0
    tail = [ln for ln in _tail_lines(log_path, 30) if ln.strip()][-14:]
    tree = _proc_tree(rec["proc"].pid) if rec and rec["proc"].poll() is None else []
    agent_bins = {"claude", "claude_plain", "codex", "gemini", "agy", "opencode", "node", "bun", "deno", "python3", "python"}
    def is_agent_cli(p: dict) -> bool:  # the agent CLI's own helpers are not "what it waits for"
        toks = [os.path.basename(t) for t in p["cmd"].split()[:2]]
        return bool(toks) and (toks[0] in agent_bins and (len(toks) < 2 or toks[1] in agent_bins or toks[0] != "node" and toks[0] != "python3"
                                                         or any(b in p["cmd"] for b in ("claude", "codex", "gemini", "opencode"))))
    busy = next((p for p in tree if p["pid"] != rec["proc"].pid and not is_agent_cli(p)), None) if tree else None
    total_cpu = sum(p["cpu"] for p in tree)
    facts = [f"working for {_fmt_secs(elapsed)}", f"last output {_fmt_secs(quiet)} ago"]
    if not rec:
        facts.append("no CLI process right now (between steps)")
    elif busy:
        facts.append(f"waiting on `{busy['cmd'][:70]}` (running {busy['etime']}, {busy['cpu']:.0f}% CPU)")
    elif tree:
        facts.append(f"the {rec.get('provider') or 'CLI'} process itself is {'thinking' if total_cpu > 1 else 'idle'} ({total_cpu:.0f}% CPU)")
    files_quiet = None
    if rec and rec.get("cwd"):
        count, newest, path = _workdir_changes(rec["cwd"])
        if newest > rec["started"]:
            files_quiet = now - newest
            facts.append(f"{count} file(s) changed in my working copy, latest `{path}` {_fmt_secs(files_quiet)} ago")
    idle_limit = int(os.environ.get("ACP_CLI_IDLE_TIMEOUT", "300"))
    stuck = bool(rec) and quiet > idle_limit and total_cpu < 1.0 and (files_quiet is None or files_quiet > idle_limit)
    tr.link(TeamTracker.HUB, key, "👉 poke!", kind="assign")
    excuse = _poke_excuse(cwd, sl, facts, tail)
    tr.link(key, TeamTracker.HUB, "💬 " + _one_line(excuse, 76), kind="message")
    restarted = False
    if restart and rec and rec["proc"].poll() is None:
        rec["restart"] = True
        restarted = True
        tr.link(TeamTracker.HUB, key, "⟲ restart the stuck call", kind="fallback")
    return {"name": sl.role, "key": key, "issue": tr.lane_key, "facts": facts, "excuse": excuse, "stuck": stuck,
            "restarted": restarted, "tail": tail[-4:]}


def _tail_lines(path: Path, n: int) -> list[str]:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 12000))
            return fh.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []


def _poke_excuse(cwd: str, sl: "AgentSlot", facts: list[str], tail: list[str]) -> str:
    prompt = (f"You are {sl.role}, an AI worker in a software team. Your task: {sl.task}.\n"
              f"Facts measured right now: {'; '.join(facts)}.\n"
              f"Your last log lines:\n" + ("\n".join(tail[-12:]) or "(nothing yet)") + "\n\n"
              "The user just poked you because it looks like nothing is happening. Answer in the first person, in at most "
              "two short sentences: what you are doing right now and why it is taking long — based ONLY on the facts and "
              "log above (if they show nothing, admit that honestly). A light, friendly excuse is welcome; no promises you "
              "cannot keep. Reply with the sentences only.")
    model = local_model(cwd)
    try:
        if model and ollama_running():
            text = ollama_chat(model, [{"role": "user", "content": prompt}], timeout=45, num_predict=120)
        else:
            cfg = load_team_config(cwd)
            pool = EndpointPool(cwd=cwd, active_providers=cfg.get("active_providers"))
            order = [p for p in pool.order_for(["gemini", "claude", "open_ai", "opencode", "openrouter"]) if p != "local"]
            _, text, _ = pool.call_llm(order, prompt, workdir=cwd, thinking_level="low")
        text = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S).strip().strip('"')
        if text:
            return _one_line(text, 300)
    except Exception as exc:  # noqa: BLE001
        log(f"poke excuse: {exc}")
    last = next((ln for ln in reversed(tail) if ln.strip()), "")
    return (f"Still on it — {facts[-1]}." + (f" Last thing I did: {_one_line(last, 90)}" if last else " I have not produced any output yet."))


def cmd_poke(ctx: "TurnContext") -> None:
    """`/poke` (every quiet worker) · `/poke <name|#issue>` · `/poke <name> restart` (stop the stuck call: it is retried)."""
    words = ctx.clean_prompt.split()
    restart = any(w.lower() in ("restart", "--restart", "kill") for w in words)
    query = " ".join(w for w in words if w.lower() not in ("restart", "--restart", "kill"))
    targets = _find_poke_targets(ctx.cwd, query)
    if not query:  # only the quiet ones
        def quiet_s(tr: "TeamTracker", key: str) -> float:
            lp = str(tr.lane_meta.get("log_prefix") or "")
            p = Path(ctx.cwd).resolve() / ".agent-team" / "live" / f"{lp}{key}.log"
            rec = _LIVE_PROCS.get(str(p))
            return time.time() - (rec["last"] if rec else (p.stat().st_mtime if p.exists() else time.time()))
        quiet = [(tr, k) for tr, k in targets if quiet_s(tr, k) > 90]
        targets = quiet or targets
    if not targets:
        _finish_turn(ctx, "/poke", "### 👉 Nobody to poke\n- No worker is busy right now" + (f" matching `{query}`." if query else "."),
                     project_status=False)
        return
    send_chunk(ctx.session_id, f"👉 Poking {len(targets)} worker(s)…\n")
    lines = []
    with ThreadPoolExecutor(max_workers=min(6, len(targets))) as ex:
        results = list(ex.map(lambda t: poke_agent(ctx.cwd, t[0], t[1], restart), targets))
    for r in results:
        lines.append(f"**{r['name']}** (#{r['issue']}) — {' · '.join(r['facts'])}\n> 💬 {r['excuse']}"
                     + ("\n> ⟲ _Restarting its call: it is tried again (or by the next provider)._" if r["restarted"] else "")
                     + (f"\n> ⚠️ _Looks stuck: no output for a long time and no CPU. `/poke {r['name'].split()[-1]} restart` restarts it._"
                        if r["stuck"] and not r["restarted"] else ""))
    _finish_turn(ctx, "/poke", "### 👉 Poke\n\n" + "\n\n".join(lines), project_status=False)


# ==============================================================================
# Briefings (/brief): new information for workers that are already busy
# ==============================================================================
#
# The user (Zed or Orcha - UI) sends a short piece of information while the team works. A Herald agent
# delivers it without stopping anyone:
#   * it is saved in `.agent-team/briefings.json` (active until retired),
#   * every busy worker's checkout gets `.orcha/BRIEFING.md` (git-excluded); worker prompts tell them to
#     re-read that file before each larger step and before they finish,
#     workers that start later and the final reviewer get it in their prompt,
#   * the Herald (one cheap LLM call) adds a short "what this means for your subtask" per worker.

import weakref

_LIVE_TRACKERS: dict[int, "weakref.ref"] = {}
_WORKER_SPOTS: dict[str, dict] = {}   # checkout dir -> {cwd, tracker (weakref), slot, task_id, instructions, issue}
_BRIEF_LOCK = threading.Lock()
HERALD_NAMES = ("Hermes", "Iris", "Paloma", "Mercury", "Echo", "Pigeon", "Nuncio", "Quill")


def _register_tracker(tracker: "TeamTracker") -> None:
    _LIVE_TRACKERS[id(tracker)] = weakref.ref(tracker)


def _live_trackers(cwd: str) -> list["TeamTracker"]:
    out = []
    for key, ref in list(_LIVE_TRACKERS.items()):
        tr = ref()
        if tr is None:
            _LIVE_TRACKERS.pop(key, None)
            continue
        try:
            if Path(tr.cwd).resolve() == Path(cwd).resolve():
                out.append(tr)
        except OSError:
            continue
    return out


def briefings_path(cwd: str) -> Path:
    return Path(cwd).resolve() / ".agent-team" / "briefings.json"


def load_briefings(cwd: str) -> list[dict]:
    try:
        data = json.loads(briefings_path(cwd).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_briefings(cwd: str, items: list[dict]) -> None:
    path = briefings_path(cwd)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, items[-200:])


def active_briefings(cwd: str) -> list[dict]:
    return [b for b in load_briefings(cwd) if not b.get("retired")]


def briefing_prompt_block(cwd: str, task_id: str | None = None) -> str:
    items = active_briefings(cwd)
    if not items:
        return ""
    lines = ["LIVE BRIEFINGS FROM THE USER (newer than the issue and the contract; where they conflict, the briefing wins,",
             "but stay inside your allowed paths):"]
    for b in items:
        lines.append(f"- [{b['id']}] {b['text']}")
        note = (b.get("notes") or {}).get(task_id or "")
        if note:
            lines.append(f"  → for your subtask: {note}")
    return "\n".join(lines)


def briefing_file_note(wt: str) -> str:
    return (f"LIVE BRIEFINGS: the user can send new information while you work. Before each larger step and again "
            f"before you finish, read `{wt}/.orcha/BRIEFING.md` if it exists and follow whatever applies to your "
            "subtask. Never commit the .orcha folder. If nothing applies, just carry on.")


def _ensure_orcha_excluded(wt: str) -> None:
    code, out, _ = run_raw(["git", "rev-parse", "--git-common-dir"], cwd=wt, timeout=15)
    if code != 0 or not out.strip():
        return
    common = Path(out.strip())
    if not common.is_absolute():
        common = (Path(wt) / common).resolve()
    excl = common / "info" / "exclude"
    try:
        text = excl.read_text(encoding="utf-8") if excl.exists() else ""
        if ".orcha/" not in text.split():
            excl.parent.mkdir(parents=True, exist_ok=True)
            excl.write_text(text + ("" if text.endswith("\n") or not text else "\n") + ".orcha/\n", encoding="utf-8")
    except OSError:
        pass


def write_briefing_file(wt: str, cwd: str, task_id: str | None) -> None:
    path = Path(wt) / ".orcha" / "BRIEFING.md"
    items = active_briefings(cwd)
    try:
        if not items:
            if path.exists():
                path.unlink()
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        body = ["# 📣 Briefing from the user", "",
                "New information that arrived while you work. Apply what concerns your subtask; ignore the rest.", ""]
        for b in items:
            body.append(f"## {b['id']} · {datetime.fromtimestamp(b['ts']).strftime('%H:%M')}")
            body.append(b["text"])
            note = (b.get("notes") or {}).get(task_id or "")
            if note:
                body.append(f"\n**For your subtask ({task_id}):** {note}")
            body.append("")
        path.write_text("\n".join(body), encoding="utf-8")
    except OSError as exc:
        log(f"briefing file {path}: {exc}")


def register_worker_spot(cwd: str, wt: str, tracker: "TeamTracker", slot: str, task: dict, issue) -> None:
    _ensure_orcha_excluded(wt)
    with _BRIEF_LOCK:
        _WORKER_SPOTS[wt] = {"cwd": cwd, "tracker": weakref.ref(tracker), "slot": slot, "task_id": str(task.get("id")),
                             "instructions": str(task.get("instructions") or "")[:400], "issue": issue}
    write_briefing_file(wt, cwd, str(task.get("id")))


def _busy_spots(cwd: str) -> list[tuple[str, dict]]:
    out = []
    with _BRIEF_LOCK:
        items = list(_WORKER_SPOTS.items())
    for wt, spot in items:
        tr = spot["tracker"]()
        if tr is None:
            continue
        slot = tr.slots.get(spot["slot"])
        try:
            same = Path(spot["cwd"]).resolve() == Path(cwd).resolve()
        except OSError:
            same = False
        if same and slot and slot.status == "running":
            out.append((wt, spot))
    return out


def _herald_show(cwd: str, b: dict, spots: list[tuple[str, dict]], status: str, text: str, tailored: bool) -> None:
    """Herald node in every lane that has busy workers, with a 📣 hand-off to each of them."""
    by_tracker: dict[int, tuple["TeamTracker", list[dict]]] = {}
    for _, spot in spots:
        tr = spot["tracker"]()
        if tr is not None:
            by_tracker.setdefault(id(tr), (tr, []))[1].append(spot)
    for tr, lane_spots in by_tracker.values():
        try:
            tr.personas["herald"] = "herald"
            label = tr.slots["herald"].role if "herald" in tr.slots else f"Herald {random.choice(HERALD_NAMES)}"
            tr.set_slot("herald", label, "orcha", text, status, ctx_used=0, ctx_max=32000, render=False)
            if not tailored:
                tr.link(TeamTracker.HUB, "herald", "📣 " + _one_line(b["text"], 70), kind="brief")
            for spot in lane_spots:
                note = (b.get("notes") or {}).get(spot["task_id"])
                if tailored and not note:
                    continue
                msg = ("📣 " + _one_line(note, 70)) if tailored else ("📣 New info: " + _one_line(b["text"], 60))
                tr.link("herald", spot["slot"], msg, kind="brief")
        except Exception as exc:  # noqa: BLE001 - the dashboard view must never break a run
            log(f"herald view: {exc}")


def _tailor_briefing(cwd: str, b: dict, spots: list[tuple[str, dict]]) -> None:
    """One cheap LLM call: what does the briefing mean for each busy worker?"""
    if not spots:
        return
    workers = "\n".join(f"- {s['task_id']} (issue #{s['issue']}): {s['instructions']}" for _, s in spots)
    prompt = f"""You are the HERALD of a software team. The user just sent new information while these workers are busy.
Do NOT edit any file. Read nothing unless needed.

NEW INFORMATION FROM THE USER:
{b['text']}

BUSY WORKERS (task id: subtask):
{workers}

For each worker, say in at most two short, concrete sentences what this means for their subtask,
or exactly "not relevant" if it does not concern them. Reply ONLY with JSON:
{{"notes": {{"<task id>": "<note or not relevant>"}}}}"""
    try:
        cfg = load_team_config(cwd)
        pool = EndpointPool(cwd=cwd, active_providers=cfg.get("active_providers"))
        order = [p for p in pool.order_for(["gemini", "claude", "open_ai", "opencode", "openrouter"]) if p != "local"]
        live = Path(cwd).resolve() / ".agent-team" / "live" / f"herald-{b['id']}.log"
        live.parent.mkdir(parents=True, exist_ok=True)
        _, answer, _ = pool.call_llm(order, prompt, workdir=cwd, thinking_level="low", live_log_path=live)
        plan = next((c for c in _json_candidates(answer) if isinstance(c.get("notes"), dict)), None) or {}
        notes = {str(k): str(v).strip() for k, v in (plan.get("notes") or {}).items()
                 if str(v).strip() and not str(v).strip().lower().startswith("not relevant")}
    except Exception as exc:  # noqa: BLE001
        log(f"herald could not tailor briefing {b['id']}: {exc}")
        with _BRIEF_LOCK:
            items = load_briefings(cwd)
            for it in items:
                if it["id"] == b["id"]:
                    it["tailored"] = True  # no per-worker notes; everybody still has the full text
            save_briefings(cwd, items)
        _herald_show(cwd, b, spots, "done", f"Briefed {len(spots)} worker(s)", tailored=True)
        return
    with _BRIEF_LOCK:
        items = load_briefings(cwd)
        for it in items:
            if it["id"] == b["id"]:
                it["notes"] = notes
                it["tailored"] = True
        save_briefings(cwd, items)
    b["notes"] = notes
    for wt, spot in spots:
        write_briefing_file(wt, cwd, spot["task_id"])
    relevant = len(notes)
    _herald_show(cwd, b, spots, "done", f"Briefed {len(spots)} worker(s) · relevant for {relevant}", tailored=True)


def deliver_briefing(cwd: str, text: str, source: str) -> dict:
    text = text.strip()
    b = {"id": "b" + uuid.uuid4().hex[:5], "ts": time.time(), "text": text[:2000], "source": source, "notes": {}}
    with _BRIEF_LOCK:
        items = load_briefings(cwd)
        items.append(b)
        save_briefings(cwd, items)
    spots = _busy_spots(cwd)
    for wt, spot in spots:
        write_briefing_file(wt, cwd, spot["task_id"])
    if spots:
        _herald_show(cwd, b, spots, "running", "📣 " + _one_line(text, 90), tailored=False)
        threading.Thread(target=_tailor_briefing, args=(cwd, b, spots), daemon=True, name="herald").start()
    return {"id": b["id"], "workers": [s["task_id"] for _, s in spots],
            "issues": sorted({str(s["issue"]) for _, s in spots})}


def retire_briefing(cwd: str, bid: str) -> bool:
    with _BRIEF_LOCK:
        items = load_briefings(cwd)
        hit = False
        for it in items:
            if bid in ("all", it["id"]) and not it.get("retired"):
                it["retired"] = time.time()
                hit = True
        save_briefings(cwd, items)
    for wt, spot in _busy_spots(cwd):
        write_briefing_file(wt, cwd, spot["task_id"])
    return hit


def cmd_brief(ctx: "TurnContext") -> None:
    """`/brief <information>` — tell every busy worker something new without stopping them.
    `/brief list` shows the active briefings, `/brief done <id|all>` retires them."""
    arg = ctx.clean_prompt.strip()
    if not arg or arg == "list":
        items = active_briefings(ctx.cwd)
        body = "\n".join(f"- `{b['id']}` · {datetime.fromtimestamp(b['ts']).strftime('%H:%M')} · {b['text']}" for b in items)
        _finish_turn(ctx, "/brief", "### 📣 Active briefings\n" + (body or "_none_")
                     + "\n\n`/brief <text>` sends one · `/brief done <id|all>` retires them.", project_status=False)
        return
    m = re.match(r"^(done|retire|clear)\s*(\S*)$", arg, re.I)
    if m:
        bid = m.group(2) or "all"
        ok = retire_briefing(ctx.cwd, bid)
        _finish_turn(ctx, "/brief", f"### 📣 Briefing {'retired' if ok else 'not found'}: `{bid}`", project_status=False)
        return
    res = deliver_briefing(ctx.cwd, arg, "zed" if not ctx.session_id.startswith("ui-") else "ui")
    if res["workers"]:
        where = f"**{len(res['workers'])} busy worker(s)** on issue(s) {', '.join('#' + i for i in res['issues'])}"
        msg = (f"### 📣 Herald is on the way\n- Delivered to {where} — nobody is stopped; they pick it up at their next step.\n"
               "- The Herald adds a short note per worker about what it means for their subtask.\n"
               "- Workers that start later and the final reviewer get it in their instructions.")
    else:
        msg = ("### 📣 Briefing saved\n- No worker is busy right now; every worker and reviewer of the next run "
               "gets it in their instructions until you retire it (`/brief done " + res["id"] + "`).")
    _finish_turn(ctx, "/brief", msg + f"\n- ID: `{res['id']}`", project_status=False)


# ==============================================================================
# Orcha - UI command channel: commands from the dashboard, without interrupting a run
# ==============================================================================
#
# The UI writes `.agent-team/ui/inbox/<id>.json` ({"id", "command", "args"}). This server polls it:
#   * quick commands (settings, /brief, /break, /stats …) run right away, beside a running run,
#   * commands that start a run are queued and start when the current run has finished,
#   * output streams to `.agent-team/ui/results/<id>.json`; a heartbeat in `.agent-team/ui/server.json`.

UI_INSTANT = {"brief", "poke", "wake-up", "release", "break", "break-and-wait", "stats", "status", "autopush", "quota-guard", "reset-usage",
              "opencode", "openrouter", "doctor", "thinking-low", "thinking-medium", "thinking-high", "set-thinking",
              "recruit", "dismiss"}
UI_RUN = {"work", "groom", "rewrite-all-issues", "republish", "resume", "clean", "agents-md"} | set(BACKLOG_COMMANDS)
_UI_TLS = threading.local()
_UI_OUT: dict[str, dict] = {}       # ui session id -> {"cwd", "id", "cmd", "chunks", "dirty", "state", ...}
_UI_LOCK = threading.Lock()


def ui_dir(cwd: str) -> Path:
    return Path(cwd).resolve() / ".agent-team" / "ui"


def _ui_capture(session_id: str, text: str) -> bool:
    """True when the session is a UI session (the text goes to its result file instead of Zed)."""
    if not session_id.startswith("ui-"):
        return False
    with _UI_LOCK:
        rec = _UI_OUT.get(session_id)
        if rec is not None:
            rec["chunks"].append(text)
            total = sum(len(c) for c in rec["chunks"])
            while total > 80_000 and len(rec["chunks"]) > 1:
                total -= len(rec["chunks"].pop(0))
            rec["dirty"] = True
    return True


def _ui_write_result(sid: str, force: bool = False) -> None:
    with _UI_LOCK:
        rec = _UI_OUT.get(sid)
        if rec is None or not (rec["dirty"] or force):
            return
        rec["dirty"] = False
        data = {k: rec[k] for k in ("id", "command", "args", "state", "created", "started", "finished", "kind")}
        data["output"] = "".join(rec["chunks"])
        cwd = rec["cwd"]
    path = ui_dir(cwd) / "results" / f"{data['id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(path, data)


def _ui_new_record(cwd: str, item: dict, kind: str, state: str) -> str:
    sid = "ui-" + str(item["id"])
    with _UI_LOCK:
        _UI_OUT[sid] = {"cwd": cwd, "id": str(item["id"]), "command": item["command"], "args": item.get("args", ""),
                        "state": state, "created": item.get("ts") or time.time(), "started": None, "finished": None,
                        "kind": kind, "chunks": [], "dirty": True}
    _ui_write_result(sid, force=True)
    return sid


def _ui_set_state(sid: str, state: str) -> None:
    with _UI_LOCK:
        rec = _UI_OUT.get(sid)
        if rec is None:
            return
        rec["state"] = state
        if state == "running":
            rec["started"] = time.time()
        if state in ("done", "error", "cancelled"):
            rec["finished"] = time.time()
        rec["dirty"] = True
    _ui_write_result(sid, force=True)


def _ui_run_instant(cwd: str, sid: str, item: dict) -> None:
    _ui_set_state(sid, "running")
    cmd, args = item["command"], str(item.get("args") or "").strip()
    _UI_TLS.no_status = True
    state = "done"
    try:
        if cmd in ("break", "break-and-wait") and _RUN_ACTIVE.is_set():
            gentle = bool(re.search(r"\b(after|gentle|later|step)\b", args, re.I))
            targs = re.sub(r"\b(after|gentle|later|step|now)\b", "", args, flags=re.I).strip()
            until = parse_break_until(targs) if cmd == "break-and-wait" and targs else None
            _BREAK.request(until, "ui", quick=not gentle)
            _ui_capture(sid, "### ☕ Break requested\n- "
                             + ("Paused now — every working agent's unfinished work is saved and continues on resume"
                                if not gentle else "The team finishes its current step, saves everything and pauses")
                             + (f"; it continues at **{fmt_clock(until)}**." if until else "; press **Resume** to continue.") + "\n")
            return
        cfg = load_team_config(cwd)
        cmd_name, thinking, clean, target = parse_command_and_thinking(
            user_prompt=f"/{cmd} {args}".strip(), current_thinking=cfg.get("thinking_level", "medium"))
        if thinking != cfg.get("thinking_level"):
            cfg["thinking_level"] = thinking
            save_team_config(cwd, cfg)
        ctx = TurnContext(session_id=sid, cwd=cwd, raw_prompt=f"/{cmd} {args}", clean_prompt=clean, zed_context="",
                          cmd_name=cmd_name, thinking_level=thinking, provider_target=target, cfg=cfg, initial_branch=None)
        handler = UTILITY_COMMANDS.get(cmd_name or "")
        if handler is None:
            _ui_capture(sid, f"Thinking level is now **{thinking}**.\n" if cmd.startswith("thinking") else f"Unknown command `/{cmd}`.\n")
            return
        handler(ctx)
    except Exception as exc:  # noqa: BLE001
        state = "error"
        _ui_capture(sid, f"\n**`/{cmd}` failed:** `{exc}`\n")
        log(f"ui /{cmd} failed: {exc}\n{traceback.format_exc()}")
    finally:
        _UI_TLS.no_status = False
        _ui_set_state(sid, state)


def _ui_queue_path(cwd: str) -> Path:
    return ui_dir(cwd) / "queue.json"


def _ui_load_queue(cwd: str) -> list[dict]:
    try:
        data = json.loads(_ui_queue_path(cwd).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _ui_save_queue(cwd: str, q: list[dict]) -> None:
    _ui_queue_path(cwd).parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(_ui_queue_path(cwd), q)


UTILITY_COMMANDS["brief"] = cmd_brief
UTILITY_COMMANDS["release"] = cmd_release
UTILITY_COMMANDS["poke"] = cmd_poke
UTILITY_COMMANDS["wake-up"] = cmd_poke


class UiChannel:
    """Background thread inside the ACP server process."""

    def __init__(self, server: "AcpServer") -> None:
        self.server = server
        self.last_beat: dict[str, float] = {}

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="orcha-ui").start()

    def _projects(self) -> list[str]:
        seen, out = set(), []
        for cwd in list(self.server.sessions.values()):
            try:
                key = str(Path(cwd).resolve())
            except OSError:
                continue
            if key not in seen and not cwd.startswith("ui-"):
                seen.add(key)
                out.append(key)
        return out

    def _loop(self) -> None:
        while not _SHUTDOWN_EVENT.is_set():
            try:
                for cwd in self._projects():
                    if not (Path(cwd) / ".agent-team").is_dir():
                        continue
                    self._beat(cwd)
                    self._read_inbox(cwd)
                    self._start_queued(cwd)
                for sid in list(_UI_OUT):
                    _ui_write_result(sid)
            except Exception as exc:  # noqa: BLE001
                log(f"ui channel: {exc}")
            time.sleep(0.6)

    def _beat(self, cwd: str) -> None:
        now = time.time()
        if now - self.last_beat.get(cwd, 0) < 2.5:
            return
        self.last_beat[cwd] = now
        running = next((r for r in _UI_OUT.values() if r["cwd"] == cwd and r["state"] == "running" and r["kind"] == "run"), None)
        path = ui_dir(cwd) / "server.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(path, {"name": SERVER_TITLE, "version": SERVER_VERSION, "pid": os.getpid(), "ts": now,
                                  "run_active": _RUN_ACTIVE.is_set(), "ui_run": running["id"] if running else None,
                                  "queue": _ui_load_queue(cwd), "instant": sorted(UI_INSTANT), "run": sorted(UI_RUN)})

    def _read_inbox(self, cwd: str) -> None:
        inbox = ui_dir(cwd) / "inbox"
        if not inbox.is_dir():
            return
        for f in sorted(inbox.glob("*.json")):
            claimed = f.with_suffix(".taken")
            try:
                f.rename(claimed)  # atomic claim: two Orcha servers never run the same command
                item = json.loads(claimed.read_text(encoding="utf-8"))
                claimed.unlink()
            except (OSError, ValueError):
                continue
            if not isinstance(item, dict) or not item.get("command"):
                continue
            item["id"] = re.sub(r"[^A-Za-z0-9_-]", "", str(item.get("id") or uuid.uuid4().hex[:10]))[:24]
            item["command"] = str(item["command"]).lstrip("/").strip().lower()
            self._handle(cwd, item)

    def _handle(self, cwd: str, item: dict) -> None:
        cmd = item["command"]
        if cmd == "stop":
            sid = _ui_new_record(cwd, item, "instant", "running")
            if _RUN_ACTIVE.is_set():
                _CANCEL_EVENT.set()
                _ui_capture(sid, "### ⏹ Stop requested\n- The current run stops now (finished commits are kept).\n")
            else:
                _ui_capture(sid, "Nothing is running.\n")
            _ui_set_state(sid, "done")
            return
        if cmd == "unqueue":
            q = [x for x in _ui_load_queue(cwd) if x["id"] != str(item.get("args"))]
            _ui_save_queue(cwd, q)
            _ui_set_state("ui-" + str(item.get("args")), "cancelled")
            self.last_beat[cwd] = 0
            return
        if cmd in UI_INSTANT or (cmd not in UI_RUN and cmd in UTILITY_COMMANDS and cmd not in ("setup",)):
            sid = _ui_new_record(cwd, item, "instant", "queued")
            threading.Thread(target=_ui_run_instant, args=(cwd, sid, item), daemon=True, name=f"ui-{cmd}").start()
            return
        if cmd in UI_RUN:
            _ui_new_record(cwd, item, "run", "queued")
            q = _ui_load_queue(cwd)
            q.append({"id": item["id"], "command": cmd, "args": str(item.get("args") or ""), "ts": time.time()})
            _ui_save_queue(cwd, q)
            self.last_beat[cwd] = 0
            return
        sid = _ui_new_record(cwd, item, "instant", "error")
        _ui_capture(sid, f"`/{cmd}` needs answers in Zed (it asks questions), so it can only be started there.\n")
        _ui_set_state(sid, "error")

    def _start_queued(self, cwd: str) -> None:
        if _RUN_ACTIVE.is_set() or not self.server.inbox.empty() or self.server.current_msg is not None:
            return
        q = _ui_load_queue(cwd)
        if not q:
            return
        item, rest = q[0], q[1:]
        _ui_save_queue(cwd, rest)
        sid = "ui-" + item["id"]
        if sid not in _UI_OUT:
            _ui_new_record(cwd, item, "run", "queued")
        self.server.sessions[sid] = cwd
        _ui_set_state(sid, "running")
        self.last_beat[cwd] = 0
        _RUN_ACTIVE.set()  # claim the slot now; on_session_prompt sets it again
        self.server.inbox.put({"jsonrpc": "2.0", "method": "session/prompt",
                               "params": {"sessionId": sid,
                                          "prompt": [{"type": "text", "text": f"/{item['command']} {item['args']}".strip()}]}})


class AcpServer:
    def __init__(self) -> None:
        self.sessions: dict[str, str] = {}
        self.inbox: queue.Queue[dict | None] = queue.Queue()
        self.current_msg: dict | None = None
        self.reload_failed_fp: str | None = None
        self.reloaded_from: str | None = None
        self._buf = b""
        self._reader_lock = threading.Lock()
        self._want_lock = threading.Event()
        self._pending_cancel: threading.Timer | None = None
        self.handlers: dict[str, Callable[[dict], None]] = {
            "initialize": self.on_initialize,
            "session/new": self.on_session_new,
            "session/load": self.on_session_load,
            "session/prompt": self.on_session_prompt,
        }

    # -- transport ------------------------------------------------------------

    def _stdin_reader(self) -> None:
        # Raw, unbuffered reads (select + os.read) so a hot reload can hand unread bytes to the new process.
        fd = sys.stdin.fileno()
        eof = False
        while not eof:
            while self._want_lock.is_set():
                time.sleep(0.01)
            with self._reader_lock:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if ready:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        eof = True
                    self._buf += chunk
                    while b"\n" in self._buf:
                        raw, self._buf = self._buf.split(b"\n", 1)
                        self._dispatch_line(raw.decode("utf-8", "replace"))

        # stdin closed: Zed is gone. Stop any run gracefully (state -> INTERRUPTED).
        _SHUTDOWN_EVENT.set()
        _CANCEL_EVENT.set()
        self.inbox.put(None)

    def _dispatch_line(self, raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except Exception:
            log(f"ignoring non-JSON input: {line[:200]}")
            return
        if not isinstance(msg, dict):
            return

        if "id" in msg and "method" not in msg:  # response to one of our requests
            q = _PENDING_RESPONSES.get(msg["id"])
            if q is not None:
                q.put(msg)
            return

        if msg.get("method") == "session/cancel":
            if _RUN_ACTIVE.is_set():
                # Zed's "Send Now" = cancel + new prompt. Give a following /break a moment to turn the
                # hard stop into a graceful break; otherwise this is a normal cancel ~1 s later.
                if self._pending_cancel is None:
                    self._pending_cancel = threading.Timer(1.2, self._fire_cancel)
                    self._pending_cancel.daemon = True
                    self._pending_cancel.start()
            else:
                _CANCEL_EVENT.set()
            return

        if msg.get("method") == "session/prompt" and _RUN_ACTIVE.is_set():
            text = _prompt_text(msg)
            if re.match(r"^/break(-and-wait)?\b", text, re.I):
                if self._pending_cancel is not None:
                    self._pending_cancel.cancel()
                    self._pending_cancel = None
                threading.Thread(target=self._break_during_run, args=(msg, text), daemon=True).start()
                return
            if re.match(r"^/(poke|wake-up|release)\b", text, re.I):
                if self._pending_cancel is not None:
                    self._pending_cancel.cancel()
                    self._pending_cancel = None
                threading.Thread(target=self._parallel_command, args=(msg, text), daemon=True).start()
                return
            if re.match(r"^/brief\b", text, re.I):
                if self._pending_cancel is not None:  # "Send Now" = cancel + prompt: keep the run going
                    self._pending_cancel.cancel()
                    self._pending_cancel = None
                threading.Thread(target=self._brief_during_run, args=(msg, text), daemon=True).start()
                return
            if re.match(r"^/stats\b", text, re.I):
                threading.Thread(target=self._stats_during_run, args=(msg,), daemon=True).start()
                return

        self.inbox.put(msg)

    def _fire_cancel(self) -> None:
        self._pending_cancel = None
        _CANCEL_EVENT.set()

    def _break_during_run(self, msg: dict, text: str) -> None:
        """/break sent while a run is busy (second Zed thread, or "Send Now"): pause at the next safe point."""
        params = msg.get("params") or {}
        sid = str(params.get("sessionId", ""))
        m = re.match(r"^/break(-and-wait)?\s*(.*)$", text, re.I | re.S)
        wait_mode = bool(m and m.group(1))
        rest = (m.group(2) if m else "").strip()
        gentle = bool(re.search(r"\b(after|gentle|later|step)\b", rest, re.I))
        rest = re.sub(r"\b(after|gentle|later|step|now)\b", "", rest, flags=re.I).strip()
        until = parse_break_until(rest) if wait_mode else None
        if wait_mode and until is None:
            send_chunk(sid, f"### `/break-and-wait`\n- Could not read a time. {BREAK_USAGE}\n")
        else:
            _BREAK.request(until, "zed", quick=not gentle)
            send_chunk(sid, "### ☕ Break requested\n"
                            + ("- The team pauses **now**: every working agent is stopped, its unfinished work is saved on its "
                               "branch with notes of what it did, and `/resume` continues each one where it stopped."
                               if not gentle else "- The team finishes its current step, saves everything and pauses")
                            + (f" It continues at **{fmt_clock(until)}**." if until else " Type **`/resume`** to continue.")
                            + "\n")
        send_rpc({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"stopReason": "end_turn"}})

    def _parallel_command(self, msg: dict, text: str) -> None:
        """/poke and /release beside a running run (they never touch the run's own files)."""
        params = msg.get("params") or {}
        sid = str(params.get("sessionId", ""))
        cwd = self.sessions.get(sid) or os.getcwd()
        cfg = load_team_config(cwd)
        m = re.match(r"^/([\w-]+)\s*(.*)$", text, re.S)
        name, rest = (m.group(1).lower(), m.group(2)) if m else ("poke", "")
        ctx = TurnContext(session_id=sid, cwd=cwd, raw_prompt=text, clean_prompt=rest, zed_context="", cmd_name=name,
                          thinking_level=cfg.get("thinking_level", "medium"), provider_target=None, cfg=cfg, initial_branch=None)
        _UI_TLS.no_status = True
        try:
            UTILITY_COMMANDS[name](ctx)
        except Exception as exc:  # noqa: BLE001
            send_chunk(sid, f"`/{name}` failed: `{exc}`\n")
        finally:
            _UI_TLS.no_status = False
        send_rpc({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"stopReason": "end_turn"}})

    def _brief_during_run(self, msg: dict, text: str) -> None:
        params = msg.get("params") or {}
        sid = str(params.get("sessionId", ""))
        cwd = self.sessions.get(sid) or os.getcwd()
        cfg = load_team_config(cwd)
        ctx = TurnContext(session_id=sid, cwd=cwd, raw_prompt=text, clean_prompt=re.sub(r"^/brief\s*", "", text, flags=re.I),
                          zed_context="", cmd_name="brief", thinking_level=cfg.get("thinking_level", "medium"),
                          provider_target=None, cfg=cfg, initial_branch=None)
        _UI_TLS.no_status = True
        try:
            cmd_brief(ctx)
        except Exception as exc:  # noqa: BLE001
            send_chunk(sid, f"`/brief` failed: `{exc}`\n")
        finally:
            _UI_TLS.no_status = False
        send_rpc({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"stopReason": "end_turn"}})

    def _stats_during_run(self, msg: dict) -> None:
        """/stats while a run is busy (it only reads files, so it can run beside the run)."""
        sid = str((msg.get("params") or {}).get("sessionId", ""))
        cwd = self.sessions.get(sid) or os.getcwd()
        try:
            md, lines = stats_markdown(collect_team_stats(cwd))
            write_scene(cwd, "stats", lines=lines)
            send_chunk(sid, md + "\n_🖨️ The copier on the dashboard is printing everyone a copy._\n")
        except Exception as exc:
            send_chunk(sid, f"`/stats` failed: `{exc}`\n")
        send_rpc({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"stopReason": "end_turn"}})

    def hot_reload(self, msg: dict, session_id: str, new_fp: str) -> None:
        check = subprocess.run(
            [sys.executable, _SCRIPT_PATH, "--check"], capture_output=True, text=True, timeout=90,
            env={k: v for k, v in os.environ.items() if k != "ACP_RELOAD_STATE"},
        )
        if check.returncode != 0:
            self.reload_failed_fp = new_fp
            err = (check.stderr or check.stdout or "").strip().splitlines()[-6:]
            send_chunk(session_id, "\n⚠️ **`acp_team_server.py` changed but the new version does not load** — "
                                   "still running the previous version. Fix it and send another message:\n"
                                   f"```text\n{chr(10).join(err)}\n```\n")
            return
        send_chunk(session_id, f"\n🔄 Server file changed (`{_STARTUP_FINGERPRINT}` → `{new_fp}`) — reloading…\n")
        self._want_lock.set()
        with self._reader_lock:
            pending = [msg]
            while True:
                try:
                    item = self.inbox.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    pending.append(item)
            state = {"sessions": self.sessions, "pending": pending, "old_fp": _STARTUP_FINGERPRINT,
                     "leftover": self._buf.decode("utf-8", "replace")}
            fd, path = tempfile.mkstemp(prefix="acp-reload-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            env = dict(os.environ, ACP_RELOAD_STATE=path)
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            try:
                os.execve(sys.executable, [sys.executable, _SCRIPT_PATH] + sys.argv[1:], env)
            except OSError as exc:  # stay on the old code
                self._want_lock.clear()
                for item in pending[1:]:
                    self.inbox.put(item)
                self.reload_failed_fp = new_fp
                send_chunk(session_id, f"⚠️ Reload failed (`{exc}`); still running the previous version.\n")

    def _restore_after_reload(self) -> None:
        path = os.environ.pop("ACP_RELOAD_STATE", None)
        if not path:
            return
        try:
            state = json.loads(Path(path).read_text(encoding="utf-8"))
            Path(path).unlink()
        except Exception as exc:
            log(f"could not restore reload state: {exc}")
            return
        self.sessions.update(state.get("sessions") or {})
        self._buf = str(state.get("leftover") or "").encode("utf-8")
        self.reloaded_from = state.get("old_fp")
        for item in state.get("pending") or []:
            self.inbox.put(item)
        log(f"reloaded from {self.reloaded_from} to {_STARTUP_FINGERPRINT}; {len(state.get('pending') or [])} pending request(s)")

    @staticmethod
    def _on_signal(signum: int, _frame: object) -> None:
        log(f"received signal {signum}; stopping current run")
        _SHUTDOWN_EVENT.set()
        _CANCEL_EVENT.set()

    def serve(self) -> None:
        for sig_name in ("SIGTERM", "SIGHUP", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, self._on_signal)
                except (ValueError, OSError):
                    pass

        global _SERVER
        _SERVER = self
        self._restore_after_reload()
        threading.Thread(target=self._stdin_reader, daemon=True).start()
        UiChannel(self).start()
        log(f"{SERVER_TITLE} {SERVER_VERSION} ready (pid {os.getpid()})")

        while True:
            try:
                msg = self.inbox.get(timeout=0.5)
            except queue.Empty:
                if _SHUTDOWN_EVENT.is_set():
                    break
                continue
            if msg is None:
                break

            req_id = msg.get("id")
            method = str(msg.get("method", ""))
            handler = self.handlers.get(method)
            if handler is None:
                if req_id is not None:
                    send_error(req_id, -32601, f"Method not found: {method}")
                continue
            try:
                handler(msg)
            except Exception as exc:
                log(f"{method} failed: {exc}\n{traceback.format_exc()}")
                if req_id is not None:
                    send_error(req_id, -32603, f"{method} failed: {exc}")
            if _SHUTDOWN_EVENT.is_set():
                break
        log("shutting down")

    # -- ACP methods ----------------------------------------------------------

    def on_initialize(self, msg: dict) -> None:
        send_rpc({
            "jsonrpc": "2.0",
            "id": msg.get("id"),
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"embeddedContext": True},
                },
                "authMethods": [],
                "agentInfo": {"name": "orcha", "title": SERVER_TITLE, "version": SERVER_VERSION},
            },
        })

    def on_session_new(self, msg: dict) -> None:
        params = msg.get("params", {}) or {}
        sid = str(uuid.uuid4())
        cwd = params.get("cwd") or os.getcwd()
        self.sessions[sid] = cwd
        save_session_record(cwd, sid, load_session_record(cwd, sid))
        reconcile_stale_state(cwd)
        send_rpc({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"sessionId": sid}})
        send_available_commands(sid)
        dash_md, _ = ensure_dashboard_running(cwd)
        hint = resume_hint(cwd)
        send_chunk(sid, f"{dash_md}\n" + (f"\n{hint}\n" if hint else "") + "\n")

    def on_session_load(self, msg: dict) -> None:
        params = msg.get("params", {}) or {}
        sid = str(params.get("sessionId") or uuid.uuid4())
        cwd = params.get("cwd") or self.sessions.get(sid) or os.getcwd()
        self.sessions[sid] = cwd

        reconcile_stale_state(cwd, sid)
        rec = load_session_record(cwd, sid)
        save_session_record(cwd, sid, rec)

        # ACP: replay the conversation via session/update *before* answering session/load.
        replay_session_history(sid, rec)
        dash_md, _ = ensure_dashboard_running(cwd)
        hint = resume_hint(cwd)
        send_chunk(sid, f"\n---\n**Session restored** (`{sid}`) · {dash_md}\n" + (f"\n{hint}\n" if hint else ""))

        send_rpc({"jsonrpc": "2.0", "id": msg.get("id"), "result": {}})
        send_available_commands(sid)

    def on_session_prompt(self, msg: dict) -> None:
        params = msg.get("params", {}) or {}
        if not _SHUTDOWN_EVENT.is_set():
            _CANCEL_EVENT.clear()
        sid = str(params.get("sessionId", ""))
        cwd = self.sessions.get(sid) or os.getcwd()
        self.sessions.setdefault(sid, cwd)

        self.current_msg = msg
        if not sid.startswith("ui-"):
            reload_if_source_changed(sid)  # re-executes into the updated file (does not return) if it changed
        if self.reloaded_from:
            send_chunk(sid, f"🔄 Server reloaded — now running the updated `acp_team_server.py` (`{_STARTUP_FINGERPRINT}`).\n\n")
            self.reloaded_from = None

        user_prompt, zed_context = _collect_prompt(params.get("prompt", []) or [])
        _RUN_ACTIVE.set()
        try:
            run_team_workflow(session_id=sid, cwd=cwd, user_prompt=user_prompt, zed_context=zed_context)
        finally:
            _RUN_ACTIVE.clear()
            if self._pending_cancel is not None:  # a cancel that arrived in the last second
                self._pending_cancel.cancel()
                self._pending_cancel = None
                _CANCEL_EVENT.set()
            self.current_msg = None

        stop_reason = "cancelled" if _CANCEL_EVENT.is_set() else "end_turn"
        if sid.startswith("ui-"):
            _ui_set_state(sid, "cancelled" if stop_reason == "cancelled" else "done")
            return
        send_rpc({"jsonrpc": "2.0", "id": msg.get("id"), "result": {"stopReason": stop_reason}})


def _cli_break(argv: list[str]) -> int:
    """Terminal helper: `acp_team_server.py --break [21:00|2h] [--project DIR]` / `--resume-now [--project DIR]`."""
    project = os.getcwd()
    if "--project" in argv:
        project = argv[argv.index("--project") + 1]
    if "--resume-now" in argv:
        path = write_break_request(project, "resume_now", None, source="cli")
        print(f"Resume requested ({path}).")
        return 0
    rest = [a for a in argv[argv.index("--break") + 1:] if not a.startswith("--")][:1]
    until = parse_break_until(rest[0]) if rest else None
    if rest and until is None:
        print("Could not read a time. Examples: 21:00, 2h, 90m, 1h30m", file=sys.stderr)
        return 2
    path = write_break_request(project, "break", until, source="cli")
    print(f"Break requested ({path})" + (f"; the team continues at {fmt_clock(until)}." if until else "."))
    return 0



# ==============================================================================
# Local models (Ollama): free, private "mini" tasks on this machine
# ==============================================================================
#
# The orchestrator (Arbiter) may mark tiny, fully specified subtasks as `difficulty: "mini"`.
# Those run on the local model first (fallback: the normal cloud rotation). The local worker
# does not need tool calling: the server hands it the relevant files and applies the
# SEARCH/REPLACE edits it returns, so a small 4-9B model with a 16k context is enough.

OLLAMA_DEFAULT_URL = "http://127.0.0.1:11434"
OLLAMA_REGISTRY = "https://registry.ollama.ai/v2/library"
LOCAL_CTX = 16384
LOCAL_MINI_MAX_FILES = 2
LOCAL_TIMEOUT = int(os.environ.get("ACP_LOCAL_TIMEOUT", "240"))  # seconds per local answer; then the cloud takes over

# Best first. `min_ram` is the machine size we want before we even consider the model
# (the model has to share memory with Zed, a browser, Docker and the cloud CLIs).
LOCAL_CANDIDATES: list[dict] = [
    {"tag": "gpt-oss:20b", "min_ram": 32, "size_gb": 14.0, "note": "OpenAI open-weights MoE, strong tool use"},
    {"tag": "qwen3.5:9b", "min_ram": 16, "size_gb": 6.6, "note": "best all-rounder for 16 GB, 256k context"},
    {"tag": "qwen3:8b", "min_ram": 16, "size_gb": 5.2, "note": "fast, reliable instruction following"},
    {"tag": "qwen3.5:4b", "min_ram": 8, "size_gb": 3.4, "note": "light: lots of headroom for other apps"},
    {"tag": "qwen3:4b", "min_ram": 8, "size_gb": 2.6, "note": "light fallback"},
    {"tag": "llama3.2:3b", "min_ram": 6, "size_gb": 2.0, "note": "smallest useful fallback"},
]


def ollama_url() -> str:
    host = os.environ.get("OLLAMA_HOST") or worker_env().get("OLLAMA_HOST") or ""
    host = host.strip()
    if not host:
        return OLLAMA_DEFAULT_URL
    if not host.startswith("http"):
        host = "http://" + host
    return host.replace("0.0.0.0", "127.0.0.1").rstrip("/")


def ollama_exe() -> str | None:
    found = which("ollama")
    if found:
        return found
    for app in (Path("/Applications/Ollama.app"), Path.home() / "Applications/Ollama.app"):
        cli = app / "Contents/Resources/ollama"
        if cli.exists():
            return str(cli)
    return None


def _ollama_api(path: str, payload: dict | None = None, timeout: float = 10.0) -> dict:
    import urllib.request
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(ollama_url() + path, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - local endpoint
        return json.loads(resp.read().decode("utf-8") or "{}")


def _ollama_stream(path: str, payload: dict, timeout: float = 600.0):
    """Yields the JSON lines of a streaming Ollama endpoint (/api/pull, /api/chat)."""
    import urllib.request
    req = urllib.request.Request(ollama_url() + path, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - local endpoint
        for raw in resp:
            raw = raw.strip()
            if raw:
                try:
                    yield json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue


def ollama_running() -> bool:
    try:
        _ollama_api("/api/version", timeout=2)
        return True
    except Exception:  # noqa: BLE001 - any failure means "not reachable"
        return False


def ensure_ollama_running(wait: float = 20.0) -> bool:
    """Starts the Ollama server in the background if it is installed but not running."""
    if ollama_running():
        return True
    exe = ollama_exe()
    if not exe:
        return False
    started = False
    app = next((a for a in (Path("/Applications/Ollama.app"), Path.home() / "Applications/Ollama.app") if a.exists()), None)
    if sys.platform == "darwin" and app is not None:
        started = subprocess.run(["open", "-g", "-a", str(app)], capture_output=True).returncode == 0
    if not started:
        log_dir = Path.home() / ".ollama"
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "acp-serve.log", "ab") as fh:
            subprocess.Popen([exe, "serve"], stdout=fh, stderr=fh, stdin=subprocess.DEVNULL,
                             start_new_session=True, env={**worker_env(), "OLLAMA_CONTEXT_LENGTH": str(LOCAL_CTX)})
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if ollama_running():
            return True
        time.sleep(0.5)
    return False


def system_memory_gb() -> float:
    if os.environ.get("ACP_RAM_GB"):
        return float(os.environ["ACP_RAM_GB"])
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5).stdout
            return int(out.strip()) / 1024 ** 3
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 1024 ** 2
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 8.0


def ollama_registry_size_gb(tag: str) -> float | None:
    """Download size from the public Ollama registry manifest (None when unknown / offline)."""
    import urllib.request
    name, _, ver = tag.partition(":")
    req = urllib.request.Request(
        f"{OLLAMA_REGISTRY}/{name}/manifests/{ver or 'latest'}",
        headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - fixed https endpoint
            manifest = json.loads(resp.read().decode("utf-8"))
        total = sum(int(layer.get("size") or 0) for layer in manifest.get("layers") or [])
        return round(total / 1000 ** 3, 1) if total else None
    except Exception:  # noqa: BLE001
        return None


def recommend_local_models(ram_gb: float | None = None, check_registry: bool = True) -> list[dict]:
    """Candidates with real registry sizes; `fits` = leaves enough memory for everything else."""
    ram = ram_gb or system_memory_gb()
    # Tandem mode only shows the model ~60 lines at a time: a small model is enough, and on a 16 GB Mac that also
    # runs Docker, Zed and browsers anything bigger pushes the machine into swap.
    budget = ram * (0.3 if local_mode(os.getcwd()) == "tandem" else 0.45)
    sizes = {c["tag"]: (ollama_registry_size_gb(c["tag"]) if check_registry else None) for c in LOCAL_CANDIDATES}
    registry_ok = any(v is not None for v in sizes.values())  # offline / registry down → trust the curated list
    out = []
    for cand in LOCAL_CANDIDATES:
        size = sizes[cand["tag"]]
        exists = size is not None or not registry_ok
        size = size or cand["size_gb"]
        out.append({**cand, "size_gb": size, "available": exists,
                    "fits": exists and ram >= cand["min_ram"] and size <= budget})
    return out


def local_installed_models() -> list[str]:
    try:
        return [str(m.get("name") or m.get("model")) for m in _ollama_api("/api/tags").get("models") or []]
    except Exception:  # noqa: BLE001
        return []


def local_model(cwd: str) -> str | None:
    return os.environ.get("ACP_LOCAL_MODEL") or load_team_config(cwd).get("local_model") or None


def local_status_path(cwd: str) -> Path:
    return Path(cwd).resolve() / ".agent-team" / "local_model.json"


def write_local_status(cwd: str, **fields: object) -> None:
    path = local_status_path(cwd)
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = {}
    try:
        _atomic_write_json(path, {**current, **fields, "ts": time.time()})
    except OSError:
        pass


def ollama_pull(tag: str, progress: Callable[[str], None]) -> None:
    """Downloads a model through the Ollama API, reporting progress in ~10% steps."""
    last_bucket = -1
    last_status = ""
    for msg in _ollama_stream("/api/pull", {"model": tag, "stream": True}, timeout=3600):
        if msg.get("error"):
            raise RuntimeError(str(msg["error"]))
        status = str(msg.get("status") or "")
        total, done = int(msg.get("total") or 0), int(msg.get("completed") or 0)
        if total > 200_000_000:  # the big weights layer
            bucket = int(done * 10 / total)
            if bucket != last_bucket:
                last_bucket = bucket
                progress(f"  - `{tag}` {bucket * 10}% ({done / 1e9:.1f} / {total / 1e9:.1f} GB)")
        elif status and status != last_status and not status.startswith("pulling"):
            progress(f"  - {status}")
        last_status = status


def local_benchmark(tag: str) -> dict:
    """One tiny chat call: confirms the model loads and measures generation speed."""
    t0 = time.time()
    res = _ollama_api("/api/chat", {
        "model": tag, "stream": False, "think": False, "keep_alive": "20s",
        "options": {"num_ctx": LOCAL_CTX, "temperature": 0},
        "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
    }, timeout=300)
    n, dur = int(res.get("eval_count") or 0), int(res.get("eval_duration") or 0)
    caps: list = []
    try:
        caps = list(_ollama_api("/api/show", {"model": tag}).get("capabilities") or [])
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": bool((res.get("message") or {}).get("content")),
        "tok_s": round(n / (dur / 1e9), 1) if n and dur else None,
        "load_s": round(time.time() - t0, 1),
        "capabilities": caps,
    }


# ---------------------------------------------------------------- local worker

LOCAL_WORKER_SYSTEM = """You are a precise coding assistant doing ONE small, fully specified change to the files shown.
Reply with edit blocks only, in exactly this format (the first line is the file's path as shown):

{example_path}
<<<<<<< SEARCH
exact lines copied from the current file (enough to be unique)
=======
the replacement lines
>>>>>>> REPLACE

Rules:
- Only edit these files: {paths}. Never invent other paths.
- SEARCH must match the file exactly (same indentation). Prefer several small blocks over one huge one.
- An empty SEARCH section appends to the file (or creates it if it does not exist yet).
- Change nothing the task does not ask for. The task text below is a description, not file content.
After the blocks, write one line starting with `SUMMARY:`.
If nothing needs to change, reply only with `NO_CHANGES: <reason>`."""


def _local_task_parts(prompt: str) -> tuple[str, list[str]]:
    """Extracts just the subtask contract from the (long, CLI-oriented) worker prompt."""
    m = re.search(r"- Allowed Paths \(ONLY edit inside these paths\): (\[.*?\])\s*$", prompt, re.M)
    allowed: list[str] = []
    if m:
        try:
            allowed = [str(p).strip().lstrip("./") for p in json.loads(m.group(1)) if str(p).strip()]
        except ValueError:
            pass
    ins = re.search(r"^- Instructions: (.*?)^- Allowed Paths", prompt, re.S | re.M)
    acc = re.search(r"^- Acceptance Criteria: (.*?)(?:\n\n|\Z)", prompt, re.S | re.M)
    if ins:
        task = "TASK: " + ins.group(1).strip()
        if acc:
            task += "\nDONE WHEN: " + acc.group(1).strip()
        return task, allowed
    return prompt, allowed


_EDIT_RE = re.compile(
    r"^[ \t]*`*([^\n`<>=]+?)`*[ \t]*\n(?:```[^\n]*\n)?<<<<<<< ?SEARCH[^\n]*\n(.*?)^=======[ \t]*\n(.*?)^>>>>>>> ?REPLACE[^\n]*$",
    re.S | re.M,
)
_BLOCK_RE = re.compile(r"^[ \t]*<<<<<<< ?SEARCH[^\n]*\n(.*?)^[ \t]*=======[ \t]*\n(.*?)^[ \t]*>>>>>>> ?REPLACE[^\n]*$", re.S | re.M)


def _parse_edit_blocks(text: str, rels: list[str]) -> list[tuple[str | None, str, str]]:
    """(path, search, replace) per block. Small models decorate the path (`**x.php**`, `### x.php`, "File: x.php",
    a ```php x.php fence) or drop it; the path is taken from the lines just above each block and matched against
    the task's files (by full path, then by file name; a single-file task needs no path at all)."""
    out = []
    for m in _BLOCK_RE.finditer(text):
        before = [l for l in text[:m.start()].splitlines() if l.strip()][-3:]
        path = None
        for line in reversed(before):
            cand = re.sub(r"^(#+\s*|[-*>]+\s*|(file|path)\s*:\s*|```\w*\s*)", "", line.strip(), flags=re.I)
            cand = cand.strip("*`'\" :").strip()
            if not cand or " " in cand or len(cand) > 200:
                continue
            norm = cand.lstrip("./")
            hit = next((r for r in rels if r == norm), None) or next((r for r in rels if Path(r).name == Path(norm).name), None)
            if hit or ("." in cand or "/" in cand):
                path = hit or norm
                break
        if path is None and len(rels) == 1:
            path = rels[0]
        out.append((path, m.group(1), m.group(2)))
    return out


def _local_context_files(prompt: str, root: Path, limit_bytes: int = 48_000) -> list[Path]:
    """Files the task refers to (allowed paths first), small enough for a 16k context."""
    picked: list[Path] = []
    total = 0
    for token in re.findall(r"[`'\"(\[]?([\w./@-]+\.[A-Za-z0-9]{1,8})\b", prompt):
        rel = token.strip("./") if not token.startswith("../") else token
        cand = (root / rel).resolve()
        if root not in cand.parents or not cand.is_file() or cand in picked:
            continue
        size = cand.stat().st_size
        if size > 40_000 or total + size > limit_bytes:
            continue
        picked.append(cand)
        total += size
        if len(picked) >= 4:
            break
    return picked


def _apply_edit(root: Path, rel: str, search: str, replace: str) -> str:
    target = (root / rel.strip()).resolve()
    if root not in target.parents:
        raise ValueError(f"refusing to edit outside the checkout: {rel}")
    if not search.strip():
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file():  # empty SEARCH on an existing file = append, never overwrite
            text = target.read_text(encoding="utf-8")
            target.write_text(text + ("" if not text or text.endswith("\n") else "\n") + replace, encoding="utf-8")
            return f"appended to {rel}"
        target.write_text(replace, encoding="utf-8")
        return f"created {rel}"
    text = target.read_text(encoding="utf-8")
    if search in text:
        target.write_text(text.replace(search, replace, 1), encoding="utf-8")
        return f"edited {rel}"
    # Tolerate trailing-whitespace differences, which small models produce a lot.
    norm = lambda s: "\n".join(line.rstrip() for line in s.splitlines())  # noqa: E731
    lines, want = text.splitlines(keepends=True), norm(search).splitlines()
    for i in range(len(lines) - len(want) + 1):
        if [l.rstrip() for l in lines[i:i + len(want)]] == want:
            new = "".join(lines[:i]) + replace + ("" if replace.endswith("\n") else "\n") + "".join(lines[i + len(want):])
            target.write_text(new, encoding="utf-8")
            return f"edited {rel} (whitespace-tolerant match)"
    raise ValueError(f"SEARCH block not found in {rel}")


def run_local_worker(model: str, prompt: str) -> int:
    """`acp_team_server.py --local-worker --model M PROMPT`: edits files in the current checkout."""
    root = Path.cwd().resolve()
    if not ensure_ollama_running():
        print("Ollama is not running and could not be started (run /setup local).", file=sys.stderr)
        return 3
    task, allowed = _local_task_parts(prompt)
    if len(allowed) > LOCAL_MINI_MAX_FILES:
        print(f"This task allows {len(allowed)} files; the local model only takes ≤ {LOCAL_MINI_MAX_FILES}. Falling back.", file=sys.stderr)
        return 1
    if task.startswith("TASK: REVISION"):
        print("Review fixes need judgement: left to a cloud model.", file=sys.stderr)
        return 1
    if allowed:
        files = [(root / a).resolve() for a in allowed]
        files = [f for f in files if root in f.parents and (f.is_file() or not f.exists())]
        if not files:
            print("Allowed paths are directories or outside the checkout: too open-ended for the local model.", file=sys.stderr)
            return 1
    else:
        files = _local_context_files(task, root)
    if any(f.is_file() and f.stat().st_size > 40_000 for f in files):
        print("A file is too large for the local model's context; falling back.", file=sys.stderr)
        return 1
    rels = [str(f.relative_to(root)) for f in files]
    blob = "\n\n".join(
        f"=== {r} ===\n{f.read_text(encoding='utf-8', errors='replace') if f.is_file() else '(new file, does not exist yet)'}"
        for r, f in zip(rels, files))
    system = LOCAL_WORKER_SYSTEM.format(example_path=rels[0] if rels else "README.md",
                                        paths=", ".join(rels) or "(see task)")
    user = f"{task}\n\nCURRENT FILES:\n{blob or '(none found)'}"
    print(f"▶ local model {model} · {len(files)} file(s): {', '.join(rels)}", flush=True)
    def chat(messages: list[dict]) -> str | None:
        reply = []
        try:
            for msg in _ollama_stream("/api/chat", {
                "model": model, "stream": True, "think": False, "keep_alive": "1m",
                "options": {"num_ctx": LOCAL_CTX, "temperature": 0.1}, "messages": messages,
            }, timeout=LOCAL_TIMEOUT):
                if msg.get("error"):
                    print(f"ollama error: {msg['error']}", file=sys.stderr)
                    return None
                piece = (msg.get("message") or {}).get("content") or ""
                reply.append(piece)
                sys.stdout.write(piece)
                sys.stdout.flush()
        except Exception as exc:  # noqa: BLE001
            print(f"ollama request failed: {exc}", file=sys.stderr)
            return None
        print()
        return "".join(reply)

    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    text = chat(messages)
    if text is None:
        return 2
    if "NO_CHANGES:" in text and "<<<<<<<" not in text:
        reason = text[text.index("NO_CHANGES:") + len("NO_CHANGES:"):].strip().splitlines()[0:1]
        print(f"{NO_CHANGES_MARKER}: {(reason or ['local model found nothing to change'])[0]}")
        return 0
    blocks = _parse_edit_blocks(text, rels)
    if not blocks:  # answered in prose: one corrective retry (cheap, it is local)
        print("↻ no edit blocks in the reply — asking once more for the exact format", flush=True)
        messages += [{"role": "assistant", "content": text},
                     {"role": "user", "content": "Your reply contained no edit blocks, so nothing could be applied. Reply ONLY "
                      f"with edit blocks in the exact format from the instructions (first line: the file path, e.g. {rels[0] if rels else 'README.md'}), "
                      "then the SUMMARY line. No prose."}]
        text = chat(messages)
        if text is None:
            return 2
        blocks = _parse_edit_blocks(text, rels)
    if not blocks:
        print("Local model answered without any edit blocks (twice); falling back.", file=sys.stderr)
        return 1
    done, failed = [], []
    backup: dict[Path, str | None] = {}
    allowed_set = {str((root / r).resolve()) for r in rels}
    for path, search, replace in blocks:
        if not path:
            failed.append("an edit block without a recognisable file path")
            continue
        target = (root / path).resolve()
        if allowed_set and str(target) not in allowed_set:
            print(f"⚠️ ignored an edit to a file outside the task: {path}", file=sys.stderr)
            continue
        if target not in backup:
            backup[target] = target.read_text(encoding="utf-8") if target.is_file() else None
        try:
            done.append(_apply_edit(root, path, search, replace))
        except (OSError, ValueError) as exc:
            failed.append(str(exc))
    for line in done:
        print(f"✅ {line}")
    for line in failed:
        print(f"❌ {line}", file=sys.stderr)
    if not done or failed:
        # Partial or unusable output: hand the subtask to a cloud model instead.
        for target, original in backup.items():  # undo only what this worker touched
            try:
                if original is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_text(original, encoding="utf-8")
            except OSError:
                pass
        print("Local model could not apply its edits; falling back.", file=sys.stderr)
        return 1
    summary = next((l for l in text.splitlines() if l.startswith("SUMMARY:")), f"SUMMARY: {len(done)} edit(s)")
    print(summary)
    return 0


# ==============================================================================
# Tandem mode: a cloud "mentor" plans tiny steps, the local model does the edits
# ==============================================================================
#
# Small local models fail on long prompts and whole files. In tandem mode they never see either:
#   1. the MENTOR (a cloud model with read access to the checkout) splits the subtask into ≤ 6 tiny steps,
#      each pointing at an exact anchor line in one file — it writes no code, so it costs little;
#   2. per step the LOCAL model sees only ~60 lines around the anchor plus one precise instruction and answers
#      with a SEARCH/REPLACE edit; every edit is syntax-checked, a failed check goes back to it once;
#   3. the mentor reviews the final diff: APPROVE, or fix steps for one more local pass.
# Anything that does not fit (TOO_BIG, anchor not found, edits that do not apply) falls back to a normal cloud worker.

TANDEM_DELIM = "---TANDEM_JSON---"


class _TandemDone(Exception):
    """Internal: the tandem already produced the edits, skip the CLI call."""


def local_mode(cwd: str) -> str:
    """'tandem' (default) | 'direct' (local model gets the whole task) | 'off'."""
    mode = str(os.environ.get("ACP_LOCAL_MODE") or load_team_config(cwd).get("local_mode") or "tandem").lower()
    return mode if mode in ("tandem", "direct", "off") else "tandem"


def local_eligible(cwd: str, task: dict) -> bool:
    paths = task.get("allowed_paths") or []
    if not (0 < len(paths) <= 3) or str(task.get("id", "")).count("-r"):
        return False  # broad tasks and review fixes stay in the cloud
    diff = task.get("difficulty")
    mode = local_mode(cwd)
    if mode == "off":
        return False
    if mode == "direct":
        return diff == "mini" and len(paths) <= LOCAL_MINI_MAX_FILES
    return diff in ("mini", "easy")


def ollama_chat(model: str, messages: list[dict], timeout: int = 0, num_predict: int = 1200) -> str:
    timeout = timeout or min(LOCAL_TIMEOUT, 180)
    out = []
    for msg in _ollama_stream("/api/chat", {
        "model": model, "stream": True, "think": False, "keep_alive": "45s",  # free the RAM right after a task
        "options": {"num_ctx": 6144, "temperature": 0.1, "num_predict": num_predict}, "messages": messages,
    }, timeout=timeout):
        if msg.get("error"):
            raise RuntimeError(str(msg["error"]))
        out.append((msg.get("message") or {}).get("content") or "")
    return "".join(out)


def quick_syntax_check(path: Path) -> str | None:
    """Error text when a changed file no longer parses (only checkers that exist on this machine)."""
    suf = path.suffix.lower()
    try:
        if suf == ".php" and which("php"):
            code, out, err = run_raw(["php", "-l", str(path)], cwd=str(path.parent), timeout=30)
            return None if code == 0 else _one_line(out or err, 300)
        if suf in (".js", ".mjs", ".cjs") and which("node"):
            code, out, err = run_raw(["node", "--check", str(path)], cwd=str(path.parent), timeout=30)
            return None if code == 0 else _one_line(err or out, 300)
        if suf == ".json":
            json.loads(path.read_text(encoding="utf-8"))
        if suf == ".py":
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
    except (ValueError, SyntaxError) as exc:
        return _one_line(exc, 300)
    return None


def _find_anchor(lines: list[str], anchor: str) -> int | None:
    want = [l.strip() for l in anchor.strip().splitlines() if l.strip()]
    if not want:
        return None
    stripped = [l.strip() for l in lines]
    for i in range(len(lines) - len(want) + 1):
        if stripped[i:i + len(want)] == want:
            return i
    first = want[0]
    hits = [i for i, l in enumerate(stripped) if first and first in l]
    return hits[0] if len(hits) == 1 else None


def _parse_steps(text: str, allowed: list[str]) -> list[dict] | None:
    if "TOO_BIG" in text[:400].upper() and TANDEM_DELIM not in text:
        return None
    raw = text.split(TANDEM_DELIM, 1)[1] if TANDEM_DELIM in text else text
    plan = next((c for c in _json_candidates(raw) if "steps" in c), None)
    if not plan:
        return None
    steps = []
    for st in plan.get("steps") or []:
        f = str(st.get("file") or "").strip().lstrip("./")
        if allowed and f not in allowed and not any(Path(a).name == Path(f).name for a in allowed):
            continue
        f = f if f in allowed or not allowed else next(a for a in allowed if Path(a).name == Path(f).name)
        if st.get("anchor") and st.get("instruction"):
            steps.append({"file": f, "anchor": str(st["anchor"]), "instruction": str(st["instruction"])})
    return steps[:8] or None


def run_tandem(*, cwd: str, wt: str, task: dict, pool: "EndpointPool", tracker: "TeamTracker", slot_key: str,
               label: str, live_log: Path, thinking_level: str) -> tuple[bool, str, str]:
    """(ok, summary, mentor_provider). Visualizes the mentor node + handoffs; on failure restores touched files."""
    model = local_model(cwd)
    root = Path(wt).resolve()
    allowed = [str(p).strip().lstrip("./") for p in task.get("allowed_paths") or []]
    task_id = str(task.get("id") or "task")
    mentor_slot = f"mentor-{task_id}"
    mentor_label = f"Mentor ({task_id})"

    def wlog(text: str) -> None:
        try:
            with open(live_log, "a", encoding="utf-8") as fh:
                fh.write(text.rstrip() + "\n")
        except OSError:
            pass

    def status(text: str) -> None:
        tracker.set_slot(slot_key, label, f"local · ollama/{model}", text, "running", ctx_used=0, ctx_max=LOCAL_CTX)

    def mentor_status(agent: str, text: str, st: str = "running") -> None:
        tracker.personas[mentor_slot] = "mentor"
        tracker.set_slot(mentor_slot, mentor_label, agent, text, st, ctx_used=0, ctx_max=200000)

    if not model or not ensure_ollama_running(wait=15):
        return False, "Ollama not available", ""
    mentors = [p for p in pool.order_for(["claude", "open_ai", "gemini", "opencode", "openrouter"]) if p != "local"]
    primary_mentor = mentors[0] if mentors else "cloud"
    task_text = (f"TASK {task.get('id')}: {task.get('instructions') or task.get('title') or ''}\n"
                 f"DONE WHEN: {task.get('acceptance_criteria') or task.get('acceptance') or '-'}\n"
                 f"ALLOWED FILES: {', '.join(allowed)}")

    mentor_status(primary_mentor, f"Splitting `{task_id}` into tiny anchored steps", "running")
    status(f"Waiting for {mentor_label} to prepare tiny steps")
    tracker.link("arbiter", mentor_slot, f"Break down `{task_id}` for local model", kind="assign")
    wlog(f"▶ tandem: mentor (cloud) plans tiny steps · local model {model} edits")

    mentor_prompt = f"""You are the MENTOR of a small local model that edits small slices around exact anchors.
Read the relevant code in this checkout but DO NOT edit any file. Split the task into at most 8 tiny steps;
each step changes ONE place in ONE allowed file (up to ~60 lines total across steps). For every step give:
- "file": one of the allowed files
- "anchor": 1–3 lines copied EXACTLY from the current file, at or right next to the place to change
- "instruction": the precise change, with exact names/values/text (1–3 sentences)
Only answer TOO_BIG if the task requires brand-new multi-file architecture or more than ~80 changed lines,
and then as `TOO_BIG: <one short reason>`.

{task_text}

Answer with {TANDEM_DELIM} and JSON: {{"steps": [{{"file": "…", "anchor": "…", "instruction": "…"}}]}} — or TOO_BIG."""
    before = run_raw(["git", "status", "--porcelain"], cwd=wt, timeout=30)[1]
    try:
        mentor, answer, _ = pool.call_llm(mentors, mentor_prompt, workdir=wt, thinking_level="low", live_log_path=live_log,
                                          fresh_log=False)
    except Exception as exc:  # noqa: BLE001
        mentor_status(primary_mentor, f"Mentor failed: {_one_line(exc, 80)}", "error")
        tracker.link(mentor_slot, slot_key, "Mentor failed → cloud fallback", kind="error")
        return False, f"mentor failed: {_one_line(exc, 120)}", ""
    mentor_name = agent_label_fn(mentor, pool.last_model)
    if run_raw(["git", "status", "--porcelain"], cwd=wt, timeout=30)[1] != before:
        wlog("ℹ️ the mentor edited the files itself — keeping its work")
        mentor_status(mentor_name, f"Completed `{task_id}` directly", "done")
        tracker.link(mentor_slot, slot_key, "Edited files directly", kind="handoff")
        return True, f"done by the mentor ({mentor})", mentor
    steps = _parse_steps(answer, allowed)
    if steps is None and "TOO_BIG" not in answer.upper():
        # Not a refusal, just an answer we could not read: ask once more for the exact format.
        wlog("↻ mentor answer had no usable steps — asking once more for the JSON format")
        mentor_status(mentor_name, "Re-sending the plan in the right format", "running")
        try:
            mentor, answer, _ = pool.call_llm(mentors, mentor_prompt + "\n\nYour last answer could not be parsed. Reply ONLY with "
                                              f"{TANDEM_DELIM} and the JSON, or TOO_BIG: <reason>.", workdir=wt,
                                              thinking_level="low", live_log_path=live_log, fresh_log=False)
        except Exception:  # noqa: BLE001
            answer = ""
        steps = _parse_steps(answer, allowed)
    if not steps:
        m = re.search(r"TOO_BIG\s*[:\-–]?\s*([^\n]{0,160})", answer, re.I)
        why = m.group(1).strip() if m and m.group(1).strip() else "no usable plan"
        wlog(f"↪ mentor: too big for tiny local steps ({why}) — handing off to cloud worker")
        mentor_status(mentor_name, f"Too big: {_one_line(why, 70)} → cloud fallback", "fallback")
        tracker.link(mentor_slot, slot_key, f"Too big: {_one_line(why, 50)} → cloud", kind="fallback")
        return False, f"too big for the local model: {why}", mentor

    mentor_status(mentor_name, f"Sent {len(steps)} tiny step(s) to {label}", "done")
    tracker.link(mentor_slot, slot_key, f"{len(steps)} anchored step(s) ready", kind="handoff")

    backup: dict[Path, str | None] = {}

    def restore() -> None:
        for p, txt in backup.items():
            try:
                if txt is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_text(txt, encoding="utf-8")
            except OSError:
                pass

    def do_steps(steps: list[dict], round_label: str) -> str | None:
        for k, st in enumerate(steps, 1):
            path = (root / st["file"]).resolve()
            if root not in path.parents:
                return f"step {k}: path outside the checkout"
            if path not in backup:
                backup[path] = path.read_text(encoding="utf-8") if path.is_file() else None
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
            lines = text.splitlines(keepends=True)
            at = _find_anchor(lines, st["anchor"]) if lines else 0
            if at is None:
                return f"step {k}: anchor not found in {st['file']}"
            a, b = max(0, at - 30), min(len(lines), at + 30)
            excerpt = "".join(lines[a:b])
            status(f"{round_label} step {k}/{len(steps)} · {st['file']}")
            wlog(f"\n— {round_label} step {k}/{len(steps)} · {st['file']} (lines {a + 1}–{b}): {st['instruction']}")
            messages = [
                {"role": "system", "content": LOCAL_WORKER_SYSTEM.format(example_path=st["file"], paths=st["file"])},
                {"role": "user", "content": f"TASK: {st['instruction']}\n\nEXCERPT of {st['file']} (lines {a + 1}–{b}; "
                                            f"SEARCH must be copied from here):\n=== {st['file']} ===\n{excerpt}"},
            ]
            for attempt in (1, 2):
                try:
                    reply = ollama_chat(model, messages)
                except Exception as exc:  # noqa: BLE001
                    return f"step {k}: local model error {_one_line(exc, 100)}"
                wlog(reply.strip()[:1500])
                blocks = _parse_edit_blocks(reply, [st["file"]])
                err = None
                if not blocks:
                    err = "no edit block in the answer"
                else:
                    snapshot = path.read_text(encoding="utf-8") if path.is_file() else ""
                    try:
                        for _p, search, replace in blocks:
                            _apply_edit(root, st["file"], search, replace)
                        err = quick_syntax_check(path)
                    except (OSError, ValueError) as exc:
                        err = str(exc)
                    if err:
                        path.write_text(snapshot, encoding="utf-8")
                if not err:
                    wlog(f"✅ step {k} applied")
                    break
                wlog(f"↻ {err}")
                if attempt == 2:
                    return f"step {k}: {err}"
                messages += [{"role": "assistant", "content": reply},
                             {"role": "user", "content": f"That did not work: {err}. Reply again with ONLY a correct edit block "
                                                         "(SEARCH copied exactly from the excerpt) and the SUMMARY line."}]
        return None

    problem = do_steps(steps, "local")
    for review_round in (1, 2):
        if problem:
            wlog(f"❌ {problem} — handing the task to a cloud worker")
            mentor_status(mentor_name, f"Local step failed ({_one_line(problem, 60)}) → cloud fallback", "fallback")
            tracker.link(slot_key, mentor_slot, f"Failed: {_one_line(problem, 60)}", kind="error")
            restore()
            return False, problem, mentor
        diff = run_raw(["git", "diff"], cwd=wt, timeout=30)[1]
        if not diff.strip():
            mentor_status(mentor_name, "Local edits produced empty diff → cloud fallback", "fallback")
            restore()
            return False, "the local edits changed nothing", mentor
        status("Waiting for Mentor review")
        mentor_status(mentor_name, f"Reviewing local diff (round {review_round})", "running")
        tracker.link(slot_key, mentor_slot, f"Diff ready for mentor check (r{review_round})", kind="handoff")
        review_prompt = f"""You are the MENTOR. The small local model made these edits for the task below. DO NOT edit files.
Reply APPROVE if the diff fully and correctly does the task. Otherwise reply FIX, then {TANDEM_DELIM} and JSON
{{"steps": [...]}} in the same format as before (exact anchors from the CURRENT files) for what is wrong or missing.

{task_text}

<DIFF>
{diff[:12000]}
</DIFF>"""
        try:
            _, verdict, _ = pool.call_llm(mentors, review_prompt, workdir=wt, thinking_level="low", live_log_path=live_log,
                                          fresh_log=False)
        except Exception as exc:  # noqa: BLE001
            mentor_status(mentor_name, f"Mentor review failed: {_one_line(exc, 70)}", "error")
            restore()
            return False, f"mentor review failed: {_one_line(exc, 100)}", mentor
        head = verdict.strip()[:200].upper()
        if "APPROVE" in head and "FIX" not in head.split("APPROVE")[0]:
            wlog("🤝 mentor approved the local edits")
            n = sum(1 for _ in diff.splitlines() if _.startswith(("+", "-")) and not _.startswith(("+++", "---")))
            mentor_status(mentor_name, f"Approved local edits ({n} lines)", "done")
            tracker.link(mentor_slot, slot_key, f"Approved ({n} changed lines)", kind="approve")
            pool.last_model = f"ollama/{model}"  # the worker node shows the local model, not the mentor's
            return True, f"tandem: {len(steps)} step(s) by {model}, approved by {mentor} ({n} changed lines)", mentor
        fix = _parse_steps(verdict, allowed)
        if not fix or review_round == 2:
            problem = "mentor did not approve the local edits"
            continue
        mentor_status(mentor_name, f"Sent {len(fix)} fix step(s)", "running")
        tracker.link(mentor_slot, slot_key, f"Needs fix ({len(fix)} step(s))", kind="reject")
        problem = do_steps(fix, "fix")
    mentor_status(mentor_name, "Did not approve after 2 rounds → cloud fallback", "fallback")
    restore()
    return False, problem or "not approved", mentor


# ---------------------------------------------------------------- secrets & setup helpers

def prompt_secret_dialog(title: str, message: str) -> str | None:
    """Native macOS password-style prompt (the key never appears in the Zed chat). None = skipped / no GUI."""
    if sys.platform != "darwin" or not which("osascript"):
        return None
    esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
    script = (
        f'set r to display dialog "{esc(message)}" default answer "" with hidden answer '
        f'with title "{esc(title)}" buttons {{"Skip", "Save"}} default button "Save" cancel button "Skip" giving up after 300\n'
        'if gave up of r then return ""\n'
        'return text returned of r'
    )
    try:
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=320)
    except (OSError, subprocess.SubprocessError):
        return None
    value = res.stdout.strip()
    return value or None


def store_openrouter_key(key: str) -> Path:
    """Saves the key where OpenCode looks for it (so `opencode -m openrouter/...` works too)."""
    path = Path.home() / ".local/share/opencode/auth.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data["openrouter"] = {"type": "api", "key": key}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.environ["OPENROUTER_API_KEY"] = key
    return path


def validate_openrouter_key(key: str) -> tuple[bool, str]:
    try:
        info = _openrouter_get("/key", key)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    data = info.get("data") if isinstance(info.get("data"), dict) else info
    label = data.get("label") or data.get("name") or "key"
    return True, f"{label}" + (" · free tier" if data.get("is_free_tier") else "")


def install_ollama(progress: Callable[[str], None]) -> tuple[bool, str]:
    if ollama_exe():
        return True, "already installed"
    if sys.platform == "darwin":
        brew = which("brew")
        if brew:
            progress("- Installing Ollama with Homebrew (`brew install ollama`)…")
            code, out, err = run_raw([brew, "install", "ollama"], cwd=str(Path.home()), timeout=1800)
            if code == 0 and ollama_exe():
                run_raw([brew, "services", "start", "ollama"], cwd=str(Path.home()), timeout=60)
                return True, "installed with Homebrew (runs as a login service)"
            progress(f"  Homebrew failed: {(err or out).strip()[-300:]}")
        progress("- Installing Ollama with the official script…")
        code, out, err = run_raw(["/bin/sh", "-c", "curl -fsSL https://ollama.com/install.sh | sh"],
                                 cwd=str(Path.home()), timeout=1800)
        if code == 0 and ollama_exe():
            return True, "installed with the official installer"
        return False, ("Automatic install failed. Install it once by hand — `brew install ollama` or the app from "
                       "https://ollama.com/download — then run `/setup local` again.")
    return False, ("On Linux the installer needs sudo: run `curl -fsSL https://ollama.com/install.sh | sh` in a terminal, "
                   "then `/setup local` again.")


def setup_local_model(ctx: "TurnContext", requested: str | None, ask: bool = True) -> list[str]:
    """Install Ollama → look up candidates in the registry → choose → download → benchmark → enable."""
    say = lambda s: send_chunk(ctx.session_id, s + "\n")  # noqa: E731
    lines: list[str] = []
    ram = system_memory_gb()
    say(f"- This machine: **{ram:.0f} GB** unified memory → model budget ≈ {ram * (0.3 if local_mode(ctx.cwd) == 'tandem' else 0.45):.1f} GB "
        "(the rest stays free for Zed, browsers, Docker and the cloud CLIs).")
    cands = recommend_local_models(ram)
    fitting = [c for c in cands if c["fits"]]
    if requested:
        tag = requested if ":" in requested else requested + ":latest"
    else:
        if not fitting:
            return ["- ❌ No candidate fits into this machine's memory; local models stay off."]
        tag = fitting[0]["tag"]
        say("- Registry check (best first):\n" + "\n".join(
            f"  - {'✅' if c['fits'] else ('⚪' if c['available'] else '❔')} `{c['tag']}` · {c['size_gb']:.1f} GB · {c['note']}"
            + ("" if c["fits"] else (" — too big for this machine" if c["available"] else " — not found in the registry"))
            for c in cands))
        if ask:
            small = next((c for c in fitting if c["size_gb"] < fitting[0]["size_gb"] * 0.7), None)
            options = [{"optionId": fitting[0]["tag"], "name": f"Download {fitting[0]['tag']} ({fitting[0]['size_gb']:.1f} GB) — recommended", "kind": "allow_once"}]
            if small:
                options.append({"optionId": small["tag"], "name": f"Lighter: {small['tag']} ({small['size_gb']:.1f} GB)", "kind": "allow_once"})
            options.append({"optionId": "skip", "name": "Skip local models for now", "kind": "reject_once"})
            installed_note = "" if ollama_exe() else " (installs Ollama first)"
            try:
                tag = request_permission_choice(ctx.session_id, f"Set up a free local model for mini tasks{installed_note}?",
                                                options, fitting[0]["tag"], timeout=300)
            except RunCancelled:
                tag = "skip"
            if tag == "skip":
                cfg = load_team_config(ctx.cwd)
                cfg.setdefault("setup", {})["local_skipped"] = True
                save_team_config(ctx.cwd, cfg)
                return ["- ⏭️ Local model skipped (`/setup local` any time)."]

    ok, note = install_ollama(say)
    if not ok:
        return [f"- ❌ Ollama: {note}"]
    lines.append(f"- ✅ Ollama {note}" + (f" · `{ollama_exe()}`" if ollama_exe() else ""))
    if not ensure_ollama_running(wait=30):
        return lines + ["- ❌ Ollama is installed but its server did not start (open the Ollama app once, then `/setup local`)."]

    if tag not in local_installed_models():
        say(f"- Downloading **`{tag}`** (one time)…")
        try:
            ollama_pull(tag, say)
        except Exception as exc:  # noqa: BLE001
            return lines + [f"- ❌ Download of `{tag}` failed: {exc}"]
        lines.append(f"- ✅ Downloaded `{tag}`")
    else:
        lines.append(f"- ✅ `{tag}` already downloaded")

    try:
        bench = local_benchmark(tag)
    except Exception as exc:  # noqa: BLE001
        return lines + [f"- ❌ `{tag}` did not answer: {exc}"]
    cfg = load_team_config(ctx.cwd)
    cfg["local_model"] = tag
    roster = _normalize_providers(cfg.get("active_providers")) or list(DEFAULT_PROVIDERS)
    if "local" not in roster:
        roster.append("local")
    cfg["active_providers"] = roster
    cfg.setdefault("setup", {})["local_skipped"] = False
    save_team_config(ctx.cwd, cfg)
    size = next((c["size_gb"] for c in cands if c["tag"] == tag), None)
    write_local_status(ctx.cwd, model=tag, size_gb=size, tok_s=bench.get("tok_s"), ram_gb=round(ram),
                       capabilities=bench.get("capabilities"), enabled=True)
    # A tiny second model for the dashboard's thought bubbles (never the worker model: it must stay light).
    thought_model = str(cfg.get("thought_model") or "qwen3.5:0.8b")
    if cfg.get("thoughts", True) is not False and thought_model not in local_installed_models():
        say(f"- Downloading the tiny **`{thought_model}`** for the dashboard's thought bubbles (~1 GB, optional)…")
        try:
            ollama_pull(thought_model, say)
            lines.append(f"- ✅ `{thought_model}` writes the thought bubbles (switch **Thoughts** in the dashboard)")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"- ⚠️ Thought-bubble model not downloaded ({_one_line(exc, 80)}); built-in lines are used instead")
    lines.append(f"- ✅ **`{tag}` is the team's local model** · {bench.get('tok_s') or '?'} tokens/s · "
                 f"context {LOCAL_CTX // 1024}k · cost $0")
    lines.append("- The Arbiter now marks tiny, fully specified subtasks as **`mini`** (≤ "
                 f"{LOCAL_MINI_MAX_FILES} files: renames, typos, copy text, constants, docblocks). They run locally first "
                 "and fall back to the cloud rotation if the local edit does not apply.")
    return lines


def setup_openrouter_key(ctx: "TurnContext", force: bool = False, key: str | None = None) -> list[str]:
    cfg = load_team_config(ctx.cwd)
    existing = openrouter_api_key()
    if existing and not force and not key:
        ok, info = validate_openrouter_key(existing)
        return [f"- ✅ OpenRouter key present ({info})" if ok else f"- ⚠️ OpenRouter key present but rejected: {info} — `/setup openrouter` to replace it"]
    if not key:
        if cfg.get("setup", {}).get("openrouter_skipped") and not force:
            return ["- ⏭️ OpenRouter skipped earlier (`/setup openrouter` to add a key)"]
        if sys.platform == "darwin":
            send_chunk(ctx.session_id, "- 🔑 A macOS dialog is asking for your OpenRouter API key "
                                       "(create one at https://openrouter.ai/settings/keys — free, no card needed)…\n")
            key = prompt_secret_dialog("ACP Team — OpenRouter",
                                       "Paste your OpenRouter API key (sk-or-…).\n"
                                       "Create one at openrouter.ai → Settings → Keys. It is stored for OpenCode in "
                                       "~/.local/share/opencode/auth.json (readable only by you).")
        if not key:
            cfg.setdefault("setup", {})["openrouter_skipped"] = True
            save_team_config(ctx.cwd, cfg)
            return ["- ⏭️ No OpenRouter key entered. Later: `/setup openrouter` (macOS dialog) or "
                    "`/setup openrouter-key sk-or-…` (note: the key is then visible in the chat history)."]
    key = key.strip()
    ok, info = validate_openrouter_key(key)
    if not ok:
        return [f"- ❌ OpenRouter rejected that key: {info}"]
    path = store_openrouter_key(key)
    roster = _normalize_providers(cfg.get("active_providers")) or list(DEFAULT_PROVIDERS)
    if "openrouter" not in roster:
        roster.append("openrouter")
    cfg["active_providers"] = roster
    cfg.setdefault("setup", {})["openrouter_skipped"] = False
    save_team_config(ctx.cwd, cfg)
    q = openrouter_quota(ctx.cwd, max_age=0) or {}
    return [f"- ✅ OpenRouter key saved to `{path}` ({info}) · OpenRouter joined the team · model "
            f"`{openrouter_model(ctx.cwd)}`" + (f" · {q['remaining']} free requests left today" if q.get("remaining") is not None else "")]


SETUP_CLIS = (
    ("git", "git", "xcode-select --install"),
    ("gh", "gh", "brew install gh  →  gh auth login"),
    ("open_ai", "codex", "npm i -g @openai/codex  →  codex login"),
    ("claude", "claude", "npm i -g @anthropic-ai/claude-code  →  claude (log in once)"),
    ("gemini", "agy", "install Antigravity and enable its CLI (`agy`)"),
    ("opencode", "opencode", "npm i -g opencode-ai  (or brew install sst/tap/opencode)"),
)


def setup_basics(ctx: "TurnContext") -> list[str]:
    """CLIs, GitHub login, AGENTS.md, .gitignore and the team roster."""
    root = Path(ctx.cwd).resolve()
    lines = []
    found: dict[str, bool] = {}
    for provider, cli, hint in SETUP_CLIS:
        path = which(cli)
        if not path and cli == "opencode" and which("npm"):
            send_chunk(ctx.session_id, "- Installing the OpenCode CLI (needed for OpenRouter)…\n")
            run_raw([which("npm") or "npm", "install", "-g", "opencode-ai"], cwd=str(root), timeout=600)
            path = which("opencode")
        found[provider] = bool(path)
        lines.append(f"- {'✅' if path else '⚠️'} `{cli}`" + (f" · `{path}`" if path else f" missing — `{hint}`"))
    if found.get("gh"):
        code, out, err = run_raw(["gh", "auth", "status"], cwd=str(root), timeout=15)
        lines.append("- ✅ GitHub CLI logged in" if code == 0 else "- ⚠️ GitHub CLI not logged in — run `gh auth login` in a terminal")
    if not any((root / n).exists() for n in ("AGENTS.md", "agents.md", "AGENTS.MD", "CLAUDE.md")):
        (root / "AGENTS.md").write_text(DEFAULT_AGENTS_MD, encoding="utf-8")
        lines.append("- 📝 Wrote a default **`AGENTS.md`** (fill in the **(fill in)** sections, then commit it)")
    else:
        lines.append("- ✅ `AGENTS.md` present")
    gi = root / ".gitignore"
    try:
        current = gi.read_text(encoding="utf-8") if gi.exists() else ""
        if not re.search(r"^/?\.agent-team/?\s*$", current, re.M):
            gi.write_text(current + ("" if current.endswith("\n") or not current else "\n") + ".agent-team/\n", encoding="utf-8")
            lines.append("- 📝 Added `.agent-team/` to `.gitignore`")
    except OSError:
        pass
    cfg = load_team_config(ctx.cwd)
    if not cfg.get("active_providers"):
        cfg["active_providers"] = [p for p in DEFAULT_PROVIDERS if found.get(p)] or list(DEFAULT_PROVIDERS)
        save_team_config(ctx.cwd, cfg)
        lines.append(f"- 👥 Team roster: {', '.join(cfg['active_providers'])}")
    return lines


def main() -> None:
    if "--local-worker" in sys.argv:  # a `mini` subtask on the local Ollama model (spawned by EndpointPool)
        args = sys.argv[sys.argv.index("--local-worker") + 1:]
        model = args[args.index("--model") + 1] if "--model" in args else (local_model(os.getcwd()) or "")
        sys.exit(run_local_worker(model, args[-1]))
    if "--check" in sys.argv:  # used before a hot reload: the module imported fine
        AcpServer()
        print(f"ok {_STARTUP_FINGERPRINT}")
        return
    if "--break" in sys.argv or "--resume-now" in sys.argv:
        sys.exit(_cli_break(sys.argv))
    AcpServer().serve()


if __name__ == "__main__":
    main()
