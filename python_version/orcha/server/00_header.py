"""Orcha - Server · header

Part of the Orcha server. All files in orcha/server/ are loaded in order into ONE namespace by
acp_team_server.py (no imports between them): names defined in earlier files are simply available.
"""

import base64
import binascii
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
    "premium request",  # GitHub Copilot: monthly allowance used up
    "not logged in", "please log in", "kimi login",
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

ALL_PROVIDERS = ("gemini", "claude", "opencode", "open_ai", "openrouter", "local", "copilot", "kimi", "bedrock", "azure")
DEFAULT_PROVIDERS = ["gemini", "claude", "opencode", "open_ai"]

STRATEGY_QUICK_WINS = "quick_wins"
STRATEGY_RELATED_CLUSTER = "related_cluster"
STRATEGY_SINGLE_DEEP_DIVE = "single_deep_dive"
STRATEGY_SEQUENTIAL_SWEEP = "sequential_sweep"

VALID_THINKING_LEVELS = ("low", "medium", "high")

SERVER_NAME = "Orcha"  # (sic) orca + orchestra: the team conductor
SERVER_TITLE = "Orcha - Server"
SERVER_VERSION = "3.6.1"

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
    {"name": "recruit", "description": "Recruit an AI provider (open_ai/codex, gemini, claude, opencode, copilot, kimi, openrouter, local) to the team"},
    {"name": "dismiss", "description": "Dismiss a provider (open_ai/codex, gemini, claude, opencode) from the active team"},
    {"name": "github", "description": "Where the repo lives: `/github connect` puts a local repository on GitHub and pushes your todo record"},
    {"name": "mcp", "description": "🔌 MCP servers for the agents: `/mcp add <name> <preset|json>`, `/mcp test <name>`, toggle, remove (Orcha - UI has a page)"},
    {"name": "ship", "description": "🚢 Push work that was merged locally (delivery: local-first) and close its issues"},
    {"name": "race", "description": "🏁 Orca Race: a tiny, token-light benchmark — Lone Orca vs the team on the same 3 tasks (`/race solo team`)"},
    {"name": "solo", "description": "🐋 Lone Orca: ONE agent works through the whole backlog in one branch, keeping its context (fast, no team review)"},
    {"name": "memory", "description": "The team's project memory: `/memory add <fact>`, `/memory forget <words>`, `/memory clear`"},
    {"name": "roster", "description": "Show the team's providers and models (the Orcha UI has a panel to pick them)"},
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


