#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""
Live web dashboard for the ACP multi-agent team.

Endpoints (all take `?project=/abs/path`, defaulting to --project):
  /              the dashboard page
  /events        Server-Sent Events: overview telemetry (status, network, limits, GitHub, docs)
  /api/state     the same overview as one JSON document
  /api/agent     `&slot=<key>&after=<n>`: normalised CLI events for one agent (inspector)
  /api/doc       `&name=<file>`: one team document from .agent-team/
  /api/health    version/pid, used by the ACP server to replace an outdated dashboard
"""

import argparse
import hashlib
import json
import shutil
import queue
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ALL_PROVIDERS = ("gemini", "claude", "opencode", "open_ai", "openrouter", "local")

# Fingerprint of this file. The ACP server compares it with the file on disk and
# restarts the (detached) dashboard when the code was updated.
try:
    DASHBOARD_VERSION = hashlib.sha1(Path(__file__).resolve().read_bytes()).hexdigest()[:12]
except OSError:
    DASHBOARD_VERSION = "unknown"

DOC_NAME_RE = re.compile(r"^[\w.-]+\.(md|json)$")
SLOT_RE = re.compile(r"^[\w.-]+$")
MAX_AGENT_EVENTS = 3000


def resolve_project_dir(default_project: str, query_project: str | None) -> Path:
    raw = (query_project or default_project or os.getcwd()).strip()
    return Path(raw).expanduser().resolve()


def _run(cmd: list[str], cwd: Path, timeout: int = 20) -> tuple[int, str]:
    try:
        res = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout.strip()
    except (FileNotFoundError, PermissionError):
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


TTS_WORKER_JS = r"""// Orcha - UI: Kokoro text-to-speech in a worker (served by the dashboard itself, not a blob URL)
const URLS = ["https://cdn.jsdelivr.net/npm/kokoro-js@1.2.0/dist/kokoro.web.js", "https://cdn.jsdelivr.net/npm/kokoro-js@1.2.0/+esm"];
let tts = null;
const files = {};
// Safari: ReadableStream is not async-iterable ("undefined is not a function near '...e of A...'"), but kokoro-js /
// transformers.js read downloads with `for await (const chunk of stream)`. Add the missing iterator before loading.
if (typeof ReadableStream !== "undefined" && !ReadableStream.prototype[Symbol.asyncIterator]) {
  ReadableStream.prototype.values = async function* ({ preventCancel = false } = {}) {
    const reader = this.getReader();
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) return;
        yield value;
      }
    } finally {
      if (!preventCancel) { try { await reader.cancel(); } catch (_) {} }
      try { reader.releaseLock(); } catch (_) {}
    }
  };
  ReadableStream.prototype[Symbol.asyncIterator] = ReadableStream.prototype.values;
}
self.addEventListener("error", e => self.postMessage({ type: "fatal", error: String((e && e.message) || e) }));
self.addEventListener("unhandledrejection", e => self.postMessage({ type: "fatal", error: String((e && e.reason && e.reason.message) || (e && e.reason) || e) }));
self.onmessage = async (e) => {
  const m = e.data || {};
  try {
    if (m.type === "load") {
      let lib = null, lastErr = null;
      for (const u of URLS) {
        try { lib = await import(u); self.postMessage({ type: "stage", text: "library loaded from " + u }); break; }
        catch (err) { lastErr = err; self.postMessage({ type: "stage", text: "could not import " + u + ": " + ((err && err.message) || err) }); }
      }
      if (!lib) throw lastErr || new Error("kokoro-js could not be imported");
      const K = lib.KokoroTTS || (lib.default && lib.default.KokoroTTS);
      if (!K) throw new Error("KokoroTTS not found in the library");
      const device = m.device || "wasm";
      tts = await K.from_pretrained("onnx-community/Kokoro-82M-v1.0-ONNX", {
        dtype: device === "webgpu" ? "fp32" : "q8", device,
        progress_callback: p => {
          if (!p || !p.file) return;
          if (p.status === "progress" || p.status === "done") {
            const prev = files[p.file] || {};
            const total = p.total || prev.total || 1;
            files[p.file] = { loaded: p.status === "done" ? total : (p.loaded || 0), total };
            let l = 0, t = 0;
            for (const f of Object.values(files)) { l += f.loaded; t += f.total; }
            self.postMessage({ type: "progress", progress: t ? (100 * l / t) : 0, mb: t / 1e6 });
          }
        },
      });
      self.postMessage({ type: "ready", device });
    } else if (m.type === "gen") {
      if (!tts) throw new Error("model not loaded");
      const out = await tts.generate(m.text, { voice: m.voice, speed: m.speed || 1 });
      const raw = out.audio || out.data;
      const a = raw instanceof Float32Array ? raw : new Float32Array(raw);
      self.postMessage({ type: "audio", id: m.id, audio: a, sr: out.sampling_rate || out.sampleRate || 24000 }, [a.buffer]);
    }
  } catch (err) {
    self.postMessage({ type: "error", id: m.id, phase: m.type, error: String((err && err.message) || err) });
  }
};
"""


# ------------------------------------------------------------------ Kokoro TTS, local (Orcha's moderator voice)
# Runs in its own Python environment (~/.cache/orcha-tts/venv, created on request from the UI), so the dashboard
# itself stays dependency-free and the voice works in every browser (Safari included): the browser only plays WAV.
TTS_HOME = Path(os.environ.get("ORCHA_TTS_HOME") or (Path.home() / ".cache" / "orcha-tts"))
TTS_MODELS = [
    ("kokoro-v1.0.int8.onnx", "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx"),
    ("kokoro-v1.0.onnx", "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/kokoro-v1.0.onnx"),
]
TTS_VOICES = ("voices-v1.0.bin", "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/voices-v1.0.bin")
TTS_WORKER_PY = r"""
import json, os, sys, wave
import numpy as np
from kokoro_onnx import Kokoro
k = Kokoro(os.environ["ORCHA_TTS_MODEL"], os.environ["ORCHA_TTS_VOICES"])
print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    try:
        req = json.loads(line)
    except ValueError:
        continue
    try:
        samples, sr = k.create(req["text"], voice=req["voice"], speed=float(req.get("speed") or 1.0), lang=req.get("lang") or "en-us")
        pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767).astype("<i2").tobytes()
        with wave.open(req["out"], "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(int(sr)); w.writeframes(pcm)
        print(json.dumps({"id": req["id"], "ok": True}), flush=True)
    except Exception as exc:
        print(json.dumps({"id": req["id"], "ok": False, "error": str(exc)[:300]}), flush=True)
"""


class LocalTTS:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.req_lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.lines: "queue.Queue[str]" = queue.Queue()
        self.state = {"state": "missing", "step": "", "progress": 0, "error": ""}
        self.installing = False
        if self.installed():
            self.state.update(state="ready")

    @property
    def python(self) -> Path:
        return TTS_HOME / "venv" / "bin" / "python"

    def model(self) -> Path | None:
        return next((TTS_HOME / n for n, _ in TTS_MODELS if (TTS_HOME / n).exists()), None)

    def installed(self) -> bool:
        return self.python.exists() and self.model() is not None and (TTS_HOME / TTS_VOICES[0]).exists() and (TTS_HOME / ".installed").exists()

    def status(self) -> dict:
        return {**self.state, "installed": self.installed(), "home": str(TTS_HOME)}

    def _set(self, **kw) -> None:
        self.state.update(kw)

    def _run(self, cmd: list[str], timeout: int = 900) -> tuple[int, str]:
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, str(exc)

    def _download(self, url: str, dest: Path, label: str) -> None:
        import urllib.request
        tmp = dest.with_suffix(dest.suffix + ".part")
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "orcha-ui"}), timeout=60) as resp, tmp.open("wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if total:
                    self._set(step=f"{label} · {got // 1_000_000} of {total // 1_000_000} MB", progress=round(100 * got / total))
        os.replace(tmp, dest)

    def install(self) -> bool:
        with self.lock:
            if self.installing:
                return False
            self.installing = True
        threading.Thread(target=self._install, daemon=True, name="tts-install").start()
        return True

    def _install(self) -> None:
        try:
            TTS_HOME.mkdir(parents=True, exist_ok=True)
            self._set(state="installing", error="", progress=0, step="Creating a Python environment")
            if not self.python.exists():
                uv = shutil.which("uv")
                if uv:  # uv fetches a supported Python (3.12) by itself
                    code, out = self._run([uv, "venv", "--python", "3.12", str(TTS_HOME / "venv")])
                else:
                    py = next((shutil.which(f"python3.{v}") for v in (12, 13, 11, 10) if shutil.which(f"python3.{v}")), None) or sys.executable
                    code, out = self._run([py, "-m", "venv", str(TTS_HOME / "venv")])
                if code != 0:
                    raise RuntimeError("creating the environment failed: " + out[-300:])
            self._set(step="Installing kokoro-onnx (a minute or two)", progress=10)
            uv = shutil.which("uv")
            cmd = ([uv, "pip", "install", "--python", str(self.python), "-U", "kokoro-onnx"] if uv
                   else [str(self.python), "-m", "pip", "install", "-U", "pip", "kokoro-onnx"])
            code, out = self._run(cmd, timeout=1800)
            if code != 0:
                raise RuntimeError("pip install kokoro-onnx failed: " + out[-400:])
            if not (TTS_HOME / TTS_VOICES[0]).exists():
                self._download(TTS_VOICES[1], TTS_HOME / TTS_VOICES[0], "Voices")
            if self.model() is None:
                last = None
                for name, url in TTS_MODELS:  # the small quantized model first, the full one as fallback
                    try:
                        self._download(url, TTS_HOME / name, "Voice model")
                        break
                    except Exception as exc:  # noqa: BLE001
                        last = exc
                if self.model() is None:
                    raise RuntimeError(f"downloading the model failed: {last}")
            self._set(step="Warming up the voice", progress=100)
            (TTS_HOME / ".installed").write_text(time.strftime("%Y-%m-%d %H:%M"), encoding="utf-8")
            if self.synth("Hello, I am Orcha.", "af_heart") is None:
                (TTS_HOME / ".installed").unlink(missing_ok=True)
                raise RuntimeError(self.state.get("error") or "the first test sentence failed")
            self._set(state="ready", step="", error="")
        except Exception as exc:  # noqa: BLE001
            self._set(state="error", error=str(exc)[:500], step="")
        finally:
            self.installing = False

    def _start(self) -> bool:
        if self.proc and self.proc.poll() is None:
            return True
        model = self.model()
        if not model or not self.python.exists():
            return False
        env = {**os.environ, "ORCHA_TTS_MODEL": str(model), "ORCHA_TTS_VOICES": str(TTS_HOME / TTS_VOICES[0])}
        self.proc = subprocess.Popen([str(self.python), "-u", "-c", TTS_WORKER_PY], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, env=env, bufsize=1)
        self.lines = queue.Queue()
        threading.Thread(target=lambda p=self.proc, q=self.lines: [q.put(ln) for ln in p.stdout], daemon=True).start()
        errbuf: list[str] = []
        self._err = errbuf
        threading.Thread(target=lambda p=self.proc: [errbuf.append(ln) for ln in p.stderr], daemon=True).start()
        try:
            first = self.lines.get(timeout=90)
            return '"ready"' in first
        except queue.Empty:
            return False

    def synth(self, text: str, voice: str, speed: float = 1.0) -> bytes | None:
        text = re.sub(r"\s+", " ", text).strip()[:500]
        if not text:
            return None
        voice = voice if re.match(r"^[a-z]{2}_[a-z]+$", voice or "") else "af_heart"
        out_dir = TTS_HOME / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha1(f"{voice}|{speed}|{text}".encode()).hexdigest()[:20]
        out = out_dir / f"{key}.wav"
        if out.exists():
            return out.read_bytes()
        with self.req_lock:
            if not self._start():
                self._set(error="the voice process did not start: " + "".join(getattr(self, "_err", [])[-5:])[-300:])
                return None
            req = {"id": key, "text": text, "voice": voice, "speed": speed, "lang": "en-gb" if voice.startswith("b") else "en-us", "out": str(out)}
            try:
                self.proc.stdin.write(json.dumps(req) + "\n")
                self.proc.stdin.flush()
                while True:
                    ans = json.loads(self.lines.get(timeout=60))
                    if ans.get("id") == key:
                        break
            except (OSError, ValueError, queue.Empty) as exc:
                self._set(error=f"speaking failed: {exc}")
                try:
                    self.proc.kill()
                except OSError:
                    pass
                return None
        if not ans.get("ok"):
            self._set(error=str(ans.get("error") or "")[:300])
            return None
        files = sorted(out_dir.glob("*.wav"), key=lambda f: f.stat().st_mtime)
        for f in files[:-300]:
            f.unlink(missing_ok=True)
        return out.read_bytes()


LOCAL_TTS = LocalTTS()


def _read_json_list(path: Path) -> list:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _tail_text(path: Path, max_bytes: int = 16384) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


# ==============================================================================
# GitHub repository info (cached, refreshed in the background)
# ==============================================================================

_GH_REMOTE_RE = re.compile(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
_HEARTBEAT_RE = re.compile(r"acp-heartbeat\s+(\S+)\s+host=(\S+)")
STALE_MINUTES = float(os.environ.get("ACP_STALE_MINUTES", "20"))

_Q_BOARD = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    projectsV2(first: 10) {
      nodes {
        id number title url closed
        status: field(name: "Status") { ... on ProjectV2SingleSelectField { options { name } } }
      }
    }
  }
}"""

_Q_BOARD_ITEMS = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on ProjectV2 {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          updatedAt
          status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          heartbeat: fieldValueByName(name: "Agent Heartbeat") { ... on ProjectV2ItemFieldTextValue { text } }
          content { ... on Issue { number title url state updatedAt repository { nameWithOwner } } }
        }
      }
    }
  }
}"""


def _gql(project: Path, query: str, **variables: str) -> dict | None:
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, val in variables.items():
        if val is not None:
            cmd += ["-f", f"{key}={val}"]
    code, out = _run(cmd, project, timeout=40)
    if code != 0 or not out:
        return None
    try:
        data = json.loads(out)
    except ValueError:
        return None
    return data.get("data") if isinstance(data, dict) and not data.get("errors") else None


def _heartbeat_state(text: str) -> dict | None:
    if not text:
        return None
    if text.startswith("acp-pr"):
        return {"state": "pr"}
    m = _HEARTBEAT_RE.search(text)
    if not m:
        return None
    try:
        from datetime import datetime
        age = time.time() - datetime.fromisoformat(m.group(1)).timestamp()
    except ValueError:
        return None
    mins = int(age // 60)
    ago = f"{mins}m" if mins < 120 else f"{mins // 60}h"
    if age > STALE_MINUTES * 60:
        return {"state": "stale", "ago": ago, "host": m.group(2)}
    return {"state": "alive", "ago": ago, "host": m.group(2)}


def fetch_issue_columns(project: Path, owner: str, name: str) -> dict | None:
    """Issues grouped by project-board Status (board order). None if no board is readable."""
    data = _gql(project, _Q_BOARD, owner=owner, name=name)
    nodes = ((((data or {}).get("repository") or {}).get("projectsV2") or {}).get("nodes")) or []
    boards = [n for n in nodes if not n.get("closed") and ((n.get("status") or {}).get("options"))]
    pinned = os.environ.get("ACP_PROJECT_NUMBER", "").strip()
    if pinned.isdigit():
        boards = [b for b in boards if str(b.get("number")) == pinned] or boards
    if not boards:
        return None
    board = boards[0]
    order = [o["name"] for o in board["status"]["options"]]
    columns: dict[str, list[dict]] = {name_: [] for name_ in order}
    cursor = None
    repo = f"{owner}/{name}".lower()
    for _ in range(20):
        page = _gql(project, _Q_BOARD_ITEMS, id=board["id"], cursor=cursor)
        items = ((page or {}).get("node") or {}).get("items") or {}
        for node in items.get("nodes") or []:
            content = node.get("content") or {}
            if not content.get("number") or str((content.get("repository") or {}).get("nameWithOwner", "")).lower() != repo:
                continue
            status = ((node.get("status") or {}).get("name")) or "No status"
            columns.setdefault(status, []).append({
                "number": content["number"], "title": content.get("title", ""), "url": content.get("url", ""),
                "state": content.get("state", ""), "updated_at": content.get("updatedAt") or node.get("updatedAt"),
                "heartbeat": _heartbeat_state(((node.get("heartbeat") or {}).get("text")) or ""),
            })
        info = items.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        cursor = info.get("endCursor")
    for items_ in columns.values():
        items_.sort(key=lambda i: i.get("updated_at") or "", reverse=True)
    return {
        "source": "board", "title": board.get("title"), "url": board.get("url"), "number": board.get("number"),
        "columns": [{"name": k, "items": v[:60], "total": len(v)} for k, v in columns.items()],
    }


def fetch_issue_columns_fallback(project: Path) -> dict | None:
    """Without a readable board: open / in review (label) / recently closed issues."""
    code, out = _run(["gh", "issue", "list", "--state", "all", "--limit", "80",
                      "--json", "number,title,url,state,labels,updatedAt"], project)
    if code != 0:
        return None
    groups: dict[str, list[dict]] = {"Open": [], "In Review": [], "Closed": []}
    for it in json.loads(out or "[]"):
        labels = {l.get("name") for l in it.get("labels") or []}
        key = "Closed" if it.get("state") == "CLOSED" else ("In Review" if "in-review" in labels else "Open")
        groups[key].append({"number": it["number"], "title": it.get("title", ""), "url": it.get("url", ""),
                            "state": it.get("state"), "updated_at": it.get("updatedAt"), "heartbeat": None,
                            "labels": sorted(l for l in labels if l)})
    return {"source": "issues", "columns": [{"name": k, "items": v[:60], "total": len(v)} for k, v in groups.items()]}


class GitHubInfo:
    """`gh` is slow-ish, so repo/PR/backlog info is fetched off the request path."""

    REPO_TTL = 600   # name, description, visibility
    LIVE_TTL = 60    # board columns, agent PRs and backlog counts

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[str, dict] = {}
        self._busy: set[str] = set()

    def get(self, project: Path) -> dict:
        key = str(project)
        with self._lock:
            entry = self._cache.get(key)
            stale = entry is None or time.time() - entry.get("_fetched", 0) > self.LIVE_TTL
            if stale and key not in self._busy:
                self._busy.add(key)
                threading.Thread(target=self._refresh, args=(project, dict(entry or {})), daemon=True).start()
        data = entry or {"status": "loading"}
        return {k: v for k, v in data.items() if not k.startswith("_")}

    def _refresh(self, project: Path, data: dict) -> None:
        now = time.time()
        try:
            code, remote = _run(["git", "remote", "get-url", "origin"], project, timeout=5)
            match = _GH_REMOTE_RE.search(remote) if code == 0 else None
            if match:
                data.setdefault("name_with_owner", f"{match.group(1)}/{match.group(2)}")
                data.setdefault("url", f"https://github.com/{match.group(1)}/{match.group(2)}")
            if not match and code == 0 and remote:
                data["status"] = "not-github"
                return
            if not match:
                data["status"] = "no-remote"
                return

            if now - data.get("_repo_at", 0) > self.REPO_TTL:
                code, out = _run(
                    ["gh", "repo", "view", "--json",
                     "nameWithOwner,url,description,isPrivate,defaultBranchRef,stargazerCount,homepageUrl"],
                    project,
                )
                if code == 127:
                    data["status"] = "gh-missing"
                    return
                if code != 0:
                    data["status"] = "gh-error"
                    return
                repo = json.loads(out or "{}")
                data.update({
                    "name_with_owner": repo.get("nameWithOwner") or data.get("name_with_owner"),
                    "url": repo.get("url") or data.get("url"),
                    "description": repo.get("description") or "",
                    "private": bool(repo.get("isPrivate")),
                    "default_branch": (repo.get("defaultBranchRef") or {}).get("name"),
                    "stars": repo.get("stargazerCount"),
                    "homepage": repo.get("homepageUrl") or "",
                    "_repo_at": now,
                })

            code, out = _run(
                ["gh", "pr", "list", "--state", "open", "--limit", "100",
                 "--json", "number,title,url,isDraft,headRefName,updatedAt"],
                project,
            )
            if code == 0:
                prs = [p for p in json.loads(out or "[]") if str(p.get("headRefName", "")).startswith("agent/")]
                data["agent_prs"] = sorted(prs, key=lambda p: p.get("updatedAt", ""), reverse=True)
            owner, _, name = str(data.get("name_with_owner") or "").partition("/")
            board = fetch_issue_columns(project, owner, name) if owner and name else None
            data["issues"] = board or fetch_issue_columns_fallback(project)
            if board is None and data.get("issues"):
                data["issues"]["note"] = "No readable project board: run `gh auth refresh -s project` if issues live on a board."
            for label, field in (("todo", "todo_count"), ("in-review", "in_review_count")):
                code, out = _run(
                    ["gh", "issue", "list", "--state", "open", "--label", label, "--limit", "500", "--json", "number"],
                    project,
                )
                if code == 0:
                    data[field] = len(json.loads(out or "[]"))
            data["status"] = "ok"
        except Exception as exc:  # never break the dashboard over GitHub
            data["status"] = "error"
            data["error"] = str(exc)[:200]
        finally:
            data["_fetched"] = time.time()
            with self._lock:
                self._cache[str(project)] = data
                self._busy.discard(str(project))


GITHUB = GitHubInfo()


# ==============================================================================
# Telemetry
# ==============================================================================

def collect_provider_limits(team_dir: Path, active_providers: list[str]) -> list[dict]:
    usage = _read_json(team_dir / "provider_usage.json") or {}
    raw_provs = usage.get("providers") if isinstance(usage.get("providers"), dict) else {}
    now = time.time()
    cutoff_5h, cutoff_7d = now - 5 * 3600, now - 7 * 86400
    cards: list[dict] = []
    for provider in ALL_PROVIDERS:
        entry = raw_provs.get(provider) if isinstance(raw_provs.get(provider), dict) else {}
        if provider == "local":
            lm = _read_json(team_dir / "local_model.json") or {}
            if not lm.get("model"):
                continue
            calls = [e for e in evts if float(e.get("ts", 0)) >= now - 86400]
            cards.append({
                "provider": provider, "kind": "local", "recruited": provider in active_providers and lm.get("enabled", True),
                "model": lm.get("model"), "size_gb": lm.get("size_gb"), "tok_s": lm.get("tok_s"),
                "calls_day": len(calls), "tokens_day": sum(int(e.get("tokens", 0)) for e in calls),
                "quota_blocked": False, "last_note": entry.get("last_note", ""),
            })
            continue
        if provider == "openrouter":
            q = _read_json(team_dir / "openrouter_quota.json") or {}
            if not q and provider not in active_providers and not entry:
                continue  # never configured: keep the panel tidy
            lim = q.get("limit")
            rem = q.get("remaining")
            used = q.get("used")
            if lim and rem is not None and used is None:
                used = max(0, int(lim) - int(rem))
            pct_day = round(min(100.0, (float(used or 0) / float(lim)) * 100.0), 1) if lim else 0.0
            cards.append({
                "provider": provider,
                "kind": "requests",
                "recruited": provider in active_providers,
                "model": q.get("model", ""),
                "used_day": int(used or 0),
                "limit_day": int(lim) if lim else None,
                "remaining_day": int(rem) if rem is not None else None,
                "pct_day": pct_day,
                "checked_at": q.get("checked_at") or q.get("ts"),
                "quota_blocked": bool(entry.get("quota_blocked", False)) or (rem is not None and int(rem) <= 0),
                "last_note": entry.get("last_note", ""),
            })
            continue
        evts = [e for e in (entry.get("events") or []) if isinstance(e, dict) and float(e.get("ts", 0)) >= cutoff_7d]
        used_5h = sum(int(e.get("tokens", 0)) for e in evts if float(e.get("ts", 0)) >= cutoff_5h)
        used_7d = sum(int(e.get("tokens", 0)) for e in evts)
        # Only what the provider itself reported counts (see the server); token counts are shown as info.
        rep = entry.get("reported") if isinstance(entry.get("reported"), dict) else {}

        def rpct(win: str, length: float):
            manual = entry.get(f"manual_{win}_pct")
            if manual is not None:
                return round(float(manual), 1)
            pct, resets, ts = rep.get(f"pct_{win}"), rep.get(f"resets_{win}"), float(rep.get("ts") or 0)
            if not isinstance(pct, (int, float)):
                return None
            if isinstance(resets, (int, float)) and resets > 0:
                return round(float(pct), 1) if resets > now else 0.0
            return round(float(pct), 1) if now - ts < length else None

        p5, p7 = rpct("5h", 5 * 3600), rpct("7d", 7 * 86400)
        bu = entry.get("blocked_until")
        blocked = bool(isinstance(bu, (int, float)) and bu > now) or (p5 or 0) >= 100 or (p7 or 0) >= 100
        cards.append({
            "provider": provider,
            "recruited": provider in active_providers,
            "pct_5h": p5, "pct_7d": p7,
            "resets_5h": rep.get("resets_5h"), "resets_7d": rep.get("resets_7d"),
            "source": rep.get("source"),
            "used_5h_tokens": used_5h, "used_7d_tokens": used_7d,
            "calls_5h": sum(1 for e in evts if float(e.get("ts", 0)) >= cutoff_5h),
            "quota_blocked": blocked,
            "blocked_until": bu if blocked else None,
            "last_note": entry.get("last_note", ""),
        })
    return cards


_DOC_TITLES = (
    (re.compile(r"^00-backlog-ranking\.md$"), lambda m: ("Backlog Ranking", None)),
    (re.compile(r"^01-negotiation-issue-(\d+)\.md$"), lambda m: ("Negotiation", m.group(1))),
    (re.compile(r"^02-contract-issue-(\d+)\.json$"), lambda m: ("Contract", m.group(1))),
    (re.compile(r"^03-consensus-issue-(\d+)\.md$"), lambda m: ("Consensus Review", m.group(1))),
    (re.compile(r"^04-pr-body-issue-(\d+)\.md$"), lambda m: ("Pull Request Body", m.group(1))),
    (re.compile(r"^05-releases\.md$"), lambda m: ("Releases", None)),
    (re.compile(r"^05-release-history\.md$"), lambda m: ("Release History", None)),
)


def list_documents(team_dir: Path) -> list[dict]:
    docs: list[dict] = []
    if not team_dir.is_dir():
        return docs
    for path in sorted(team_dir.iterdir()):
        if not path.is_file() or not DOC_NAME_RE.match(path.name):
            continue
        if path.suffix == ".json" and not path.name.startswith("02-contract-"):
            continue  # config/status/usage json are not documents
        title, issue = path.stem, None
        for pattern, label in _DOC_TITLES:
            m = pattern.match(path.name)
            if m:
                title, issue = label(m)
                break
        st = path.stat()
        docs.append({"name": path.name, "title": title, "issue": issue, "size": st.st_size, "updated_at": st.st_mtime})
    meta = _read_json(team_dir / "doc_meta.json") or {}
    manual = _read_json(team_dir / "ui" / "doc_archive.json") or {}
    cutoff = time.time() - ARCHIVE_AFTER_DAYS * 86400
    for d in docs:
        m = meta.get(d["name"]) or {}
        d["authors"] = m.get("authors") or []
        d["excerpt"] = _doc_excerpt(team_dir / d["name"])
        auto = d["updated_at"] < cutoff
        d["archived"] = manual.get(d["name"]) == "archived" or (auto and manual.get(d["name"]) != "active")
    docs.sort(key=lambda d: d["updated_at"], reverse=True)
    return docs


# ------------------------------------------------------------------ Orcha - UI: commands, todos, document extras
ARCHIVE_AFTER_DAYS = 3


def _doc_excerpt(path: Path, limit: int = 240) -> str:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(4000)
    except OSError:
        return ""
    if path.suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            subs = data.get("subtasks") or []
            return f"{len(subs)} subtask(s): " + "; ".join(str(t.get("instructions") or t.get("id"))[:60] for t in subs[:3])
        except (OSError, ValueError, AttributeError):
            return ""
    lines = []
    for ln in head.splitlines():
        t = ln.strip()
        if not t or t.startswith(("#", "```", "|---", "- **Thinking", "_Consensus by", "{", "}", "\"")):
            continue
        lines.append(re.sub(r"[*_`]", "", t))
        if sum(len(x) for x in lines) > limit:
            break
    text = " ".join(lines)
    return text[:limit - 1] + "…" if len(text) > limit else text


def orcha_snapshot(project_dir: Path) -> dict:
    ui = project_dir / ".agent-team" / "ui"
    beat = _read_json(ui / "server.json") or {}
    alive = bool(beat) and time.time() - float(beat.get("ts") or 0) < 9
    results = []
    rdir = ui / "results"
    if rdir.is_dir():
        files = sorted(rdir.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:14]
        for i, f in enumerate(files):
            r = _read_json(f) or {}
            out = str(r.get("output") or "")
            if len(out) > 12000:
                if r.get("state") == "running":  # live: the newest part; reopen a code block cut in half
                    out = out[-12000:]
                    out = ("```\n" if out.count("```") % 2 else "") + "…\n" + out
                else:
                    out = out[:12000]
                    out += ("\n```" if out.count("```") % 2 else "") + "\n\n_… (shortened)_"
            r["output"] = out if i < 6 else ""
            r["output_len"] = len(out)
            results.append(r)
        for f in sorted(rdir.glob("*.json"), key=lambda f: f.stat().st_mtime)[:-60]:
            try:
                f.unlink()
            except OSError:
                pass
    briefs = [b for b in _read_json_list(project_dir / ".agent-team" / "briefings.json") if isinstance(b, dict)]
    pending = sorted(f.stem for f in (ui / "inbox").glob("*.json")) if (ui / "inbox").is_dir() else []
    return {"server": beat if alive else None, "server_seen": beat.get("ts"), "results": results, "pending": pending,
            "briefings": briefs[-20:], "todos": _read_json_list(ui / "todos.json")}


def orcha_post_command(project_dir: Path, body: dict) -> dict:
    cmd = re.sub(r"[^a-z0-9-]", "", str(body.get("command") or "").lstrip("/").lower())[:32]
    if not cmd:
        return {"error": "no command"}
    args = str(body.get("args") or "")[:2000]
    cid = time.strftime("%H%M%S") + "-" + os.urandom(3).hex()
    inbox = project_dir / ".agent-team" / "ui" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    tmp = inbox / f".{cid}.tmp"
    tmp.write_text(json.dumps({"id": cid, "command": cmd, "args": args, "ts": time.time(), "source": "ui"}), encoding="utf-8")
    os.replace(tmp, inbox / f"{cid}.json")
    return {"ok": True, "id": cid}


def orcha_todos(project_dir: Path, body: dict) -> dict:
    path = project_dir / ".agent-team" / "ui" / "todos.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    todos = [t for t in _read_json_list(path) if isinstance(t, dict)]
    act, tid = str(body.get("action") or ""), str(body.get("id") or "")
    text = str(body.get("text") or "").strip()[:500]
    if act == "add" and text:
        todos.insert(0, {"id": os.urandom(4).hex(), "text": text, "done": False, "created": time.time(),
                         "tag": str(body.get("tag") or "")[:20]})
    for t in todos:
        if t["id"] != tid:
            continue
        if act == "toggle":
            t["done"] = not t.get("done")
            t["done_at"] = time.time() if t["done"] else None
        elif act == "edit" and text:
            t["text"] = text
        elif act == "tag":
            t["tag"] = str(body.get("tag") or "")[:20]
        elif act == "briefed":
            t["briefed"] = time.time()
        elif act == "local":
            t["local"] = not t.get("local")
    if act == "auto":  # the team turns open todos into backlog issues (server config)
        cfg_path = project_dir / ".agent-team" / "config.json"
        cfg = _read_json(cfg_path) or {}
        cfg["todos_to_issues"] = bool(body.get("on"))
        tmp = cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        os.replace(tmp, cfg_path)
    if act == "delete":
        todos = [t for t in todos if t["id"] != tid]
    if act == "clear-done":
        todos = [t for t in todos if not t.get("done")]
    if act == "move" and isinstance(body.get("order"), list):
        pos = {str(i): n for n, i in enumerate(body["order"])}
        todos.sort(key=lambda t: pos.get(t["id"], 9999))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(todos[:300], indent=1), encoding="utf-8")
    os.replace(tmp, path)
    return {"ok": True, "todos": todos}


def orcha_doc_archive(project_dir: Path, body: dict) -> dict:
    path = project_dir / ".agent-team" / "ui" / "doc_archive.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _read_json(path) or {}
    name = str(body.get("name") or "")
    if DOC_NAME_RE.match(name):
        data[name] = str(body.get("state") or "archived")  # archived | active (overrides the automatic rule)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    return {"ok": True}


def _iso_age(value: object) -> float:
    try:
        from datetime import datetime
        return time.time() - datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError):
        return 1e9



# ------------------------------------------------------------------ thought bubbles (tiny local model)
THOUGHT_MODELS = ("qwen3.5:0.8b", "qwen3:0.6b", "gemma3:1b", "llama3.2:1b", "qwen3.5:2b", "phi4-mini", "phi3:mini")
_THOUGHTS: dict = {"busy": False, "at": 0.0, "cache": {}, "model": None, "checked": 0.0}
_THOUGHTS_LOCK = threading.Lock()


def _ollama(path: str, payload: dict | None = None, timeout: float = 60) -> dict:
    import urllib.request
    host = (os.environ.get("OLLAMA_HOST") or "127.0.0.1:11434").replace("0.0.0.0", "127.0.0.1")
    url = (host if host.startswith("http") else "http://" + host).rstrip("/") + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - local endpoint
        return json.loads(resp.read().decode() or "{}")


def _thought_model(team_dir: Path) -> str | None:
    """A TINY installed model (never the big worker model: thoughts must not slow the machine down)."""
    cfg = _read_json(team_dir / "config.json") or {}
    if cfg.get("thoughts") is False:
        return None
    now = time.time()
    if now - _THOUGHTS["checked"] < 120:
        return _THOUGHTS["model"]
    _THOUGHTS["checked"] = now
    try:
        names = {str(m.get("name")) for m in _ollama("/api/tags", timeout=2).get("models") or []}
    except Exception:  # noqa: BLE001
        _THOUGHTS["model"] = None
        return None
    want = cfg.get("thought_model")
    _THOUGHTS["model"] = want if want in names else next((m for m in THOUGHT_MODELS if m in names), None)
    return _THOUGHTS["model"]


def _generate_thoughts(model: str, agents: list[dict], lang: str) -> None:
    lines = "\n".join(f"{i + 1}. {a['role']} ({a.get('persona') or 'agent'}): {a.get('task') or 'waiting'}"[:160]
                      for i, a in enumerate(agents))
    prompt = (f"You write tiny, funny inner thoughts for AI coworkers in a software team. For each numbered coworker "
              f"write ONE first-person thought, max 9 words, playful, about what they are doing. "
              f"{'Write in German.' if lang == 'de' else 'Write in English.'} No emojis, no quotes. "
              f"Answer with exactly one line per coworker, starting with its number.\n\n{lines}")
    try:
        res = _ollama("/api/generate", {"model": model, "prompt": prompt, "stream": False, "think": False,
                                        "keep_alive": "30s", "options": {"num_predict": 40 * len(agents) + 40, "temperature": 0.9}},
                      timeout=90)
        text = str(res.get("response") or "")
    except Exception:  # noqa: BLE001
        text = ""
    now = time.time()
    with _THOUGHTS_LOCK:
        for line in text.splitlines():
            m = re.match(r"\s*(\d+)[.):-]\s*(.+)", line)
            if m and 0 < int(m.group(1)) <= len(agents):
                thought = m.group(2).strip().strip('"').strip()[:90]
                if thought:
                    _THOUGHTS["cache"][agents[int(m.group(1)) - 1]["key"]] = {"text": thought, "ts": now}
        _THOUGHTS["busy"] = False


def collect_thoughts(project_dir: Path, lang: str = "en") -> dict:
    team_dir = Path(project_dir) / ".agent-team"
    model = _thought_model(team_dir)
    if not model:
        return {"available": False, "thoughts": {}}
    status = _read_json(team_dir / "status.json") or {}
    flatten_lanes(status)
    agents = [a for a in status.get("agents") or [] if a.get("key") and a.get("status") in ("running", "pending", "done")]
    now = time.time()
    with _THOUGHTS_LOCK:
        stale = [a for a in agents if now - (_THOUGHTS["cache"].get(a["key"]) or {}).get("ts", 0) > 120][:8]
        start = stale and not _THOUGHTS["busy"] and now - _THOUGHTS["at"] > 45  # at most one small batch per 45 s
        if start:
            _THOUGHTS["busy"], _THOUGHTS["at"] = True, now
        out = {k: v["text"] for k, v in _THOUGHTS["cache"].items() if now - v["ts"] < 600}
    if start:
        threading.Thread(target=_generate_thoughts, args=(model, stale, lang), daemon=True).start()
    return {"available": True, "model": model, "thoughts": out}

def flatten_lanes(status: dict) -> None:
    """Parallel issues live in status["lanes"]; expose them as one agent list with lane-prefixed keys
    (matching the per-issue log files) plus a lane list for the network bands."""
    lanes = status.get("lanes") if isinstance(status.get("lanes"), dict) else {}
    if not lanes:
        return
    ordered = sorted(lanes.items(), key=lambda kv: str(kv[1].get("started_at") or ""))
    # Finished lanes stay: the network folds each into a summary orb (newest 40 lanes).
    shown = ordered[-40:]
    shown.sort(key=lambda kv: str(kv[1].get("started_at") or ""))
    agents: list[dict] = []
    links: list[dict] = []
    lane_list: list[dict] = []
    for key, lane in shown:
        prefix = str(lane.get("log_prefix") or f"i{key}--")
        for agent in lane.get("agents") or []:
            if isinstance(agent, dict) and agent.get("key"):
                agents.append({**agent, "key": prefix + str(agent["key"]), "lane": key})
        for link in lane.get("interactions") or []:
            if isinstance(link, dict):
                item = {**link, "lane": key}
                for end in ("from", "to"):
                    if item.get(end) and item[end] != "zed":
                        item[end] = prefix + str(item[end])
                links.append(item)
        lane_list.append({k: v for k, v in lane.items() if k not in ("agents", "interactions")} | {"key": key, "prefix": prefix})
    status["agents"] = agents
    status["interactions"] = sorted(links, key=lambda l: float(l.get("ts") or 0))[-150:]
    status["lane_list"] = lane_list
    if len(lane_list) == 1:
        status["issue_label"] = lane_list[0].get("issue_label")
        status["issue_number"] = lane_list[0].get("issue_number")
        status["phase"] = lane_list[0].get("phase") or status.get("phase")
    elif lane_list:
        status["issue_label"] = " · ".join(str(l.get("issue_label")) for l in lane_list)
        status["issue_number"] = lane_list[0].get("issue_number")
        phases = sorted({str(l.get("phase") or "") for l in lane_list if l.get("state") == "RUNNING"})
        status["phase"] = phases[-1] if phases else status.get("phase")


def collect_project_telemetry(project_dir: Path) -> dict:
    team_dir = project_dir / ".agent-team"
    live_dir = team_dir / "live"

    status = {"state": "IDLE", "phase": "waiting", "thinking_level": "medium", "agents": []}
    status.update(_read_json(team_dir / "status.json") or {})
    horizon = _read_json(team_dir / "horizon.json") or {}
    if horizon and time.time() - float(horizon.get("ts") or 0) < 12 * 3600:
        status["horizon"] = horizon  # the end-node that starts the next round
    config = {"thinking_level": status.get("thinking_level", "medium"), "providers_recruited": False, "active_providers": []}
    config.update(_read_json(team_dir / "config.json") or {})

    active = config.get("active_providers")
    if not isinstance(active, list) or not active:
        active = status.get("active_providers") if isinstance(status.get("active_providers"), list) else []

    flatten_lanes(status)

    # Latest line per agent slot, for the network's speech bubbles.
    for agent in status.get("agents") or []:
        if not isinstance(agent, dict):
            continue
        key = str(agent.get("key") or "")
        if not SLOT_RE.match(key):
            continue
        lines = [ln.strip() for ln in _tail_text(live_dir / f"{key}.log", 4096).splitlines() if ln.strip()]
        lines = [ln for ln in lines if not ln.startswith(("📊", "✓", "✕", "▶"))]
        if lines:
            agent["live_line"] = lines[-1]
        if agent.get("status") == "running":
            agent["acts"] = _recent_acts(live_dir / f"{key}.events.jsonl")

    checkpoint = _read_json(team_dir / "run_checkpoint.json")
    if checkpoint:
        done = {int(n) for n in checkpoint.get("processed", [])}
        checkpoint["remaining"] = [int(n) for n in checkpoint.get("selected_issues", []) if int(n) not in done]
        until = checkpoint.get("break_until")
        checkpoint["owner_alive"] = _pid_alive(checkpoint.get("pid"))
        checkpoint["waiting"] = bool(
            checkpoint.get("state") == "ON_BREAK" and isinstance(until, (int, float)) and until > time.time()
            and checkpoint["owner_alive"]
        )
        for heavy in ("zed_context", "history", "local_task"):
            checkpoint.pop(heavy, None)
        progress = dict(checkpoint.pop("issues_progress", None) or {})
        legacy = checkpoint.pop("issue_progress", None)
        if isinstance(legacy, dict) and legacy.get("issue") is not None:
            progress.setdefault(str(legacy["issue"]), legacy)
        saved = [p for p in progress.values() if isinstance(p, dict) and isinstance(p.get("contract"), dict)]
        if saved:
            checkpoint["issue_progress"] = {
                "issue": saved[0].get("issue"),
                "done": sum(len(p.get("completed") or {}) for p in saved),
                "total": sum(len(p["contract"].get("subtasks", [])) for p in saved),
            }

    return {
        "project_name": project_dir.name,
        "project_path": str(project_dir),
        "team_dir_exists": team_dir.exists(),
        "server_time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "server_epoch": time.time(),
        "dashboard_version": DASHBOARD_VERSION,
        "active_providers": active,
        "provider_limits": collect_provider_limits(team_dir, active),
        "config": config,
        "status": status,
        "checkpoint": checkpoint,
        "scene": _read_json(team_dir / "scene.json"),
        "documents": list_documents(team_dir),
        "orcha": orcha_snapshot(project_dir),
        "goals": _read_json(team_dir / "goals.json"),
        "github": GITHUB.get(project_dir),
    }


def _recent_acts(path: Path, limit: int = 6) -> list[dict]:
    """The last few things an agent did (tool calls, failed steps, thoughts) for the floating icons."""
    out: list[dict] = []
    for raw in _tail_text(path, 8000).splitlines()[-40:]:
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("kind")
        if kind == "tool":
            out.append({"kind": "tool", "tool": str(ev.get("tool") or "")[:40], "text": str(ev.get("text") or "")[:120], "ts": ev.get("ts")})
        elif kind == "tool_result" and ev.get("ok") is False:
            out.append({"kind": "fail", "text": str(ev.get("text") or "")[:80], "ts": ev.get("ts")})
        elif kind == "thought":
            out.append({"kind": "thought", "ts": ev.get("ts")})
    return out[-limit:]


def collect_agent_events(project_dir: Path, slot: str, after: int) -> dict:
    """Normalised CLI events for one agent slot; `after` is the client's cursor."""
    if not SLOT_RE.match(slot):
        return {"slot": slot, "events": [], "total": 0, "reset": True}
    path = project_dir / ".agent-team" / "live" / f"{slot}.events.jsonl"
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    total = len(lines)
    reset = after > total or after < total - MAX_AGENT_EVENTS
    start = max(0, total - MAX_AGENT_EVENTS) if reset else after
    events: list[dict] = []
    for raw in lines[start:]:
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict):
            events.append(ev)
    if not lines:  # older runs / plain logs only
        plain = _tail_text(project_dir / ".agent-team" / "live" / f"{slot}.log", 20000).splitlines()
        events = [{"kind": "message", "text": ln} for ln in plain if ln.strip()]
        reset = True
    return {"slot": slot, "events": events, "total": total, "reset": reset}


def read_document(project_dir: Path, name: str) -> dict | None:
    if not DOC_NAME_RE.match(name):
        return None
    path = project_dir / ".agent-team" / name
    if not path.is_file():
        return None
    content = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".json":
        try:
            content = "```json\n" + json.dumps(json.loads(content), indent=2) + "\n```"
        except ValueError:
            content = "```json\n" + content + "\n```"
    return {"name": name, "content": content, "updated_at": path.stat().st_mtime}


def _pid_alive(pid: object) -> bool:
    try:
        os.kill(int(pid), 0)  # type: ignore[arg-type]
        return True
    except PermissionError:
        return True
    except (TypeError, ValueError, OSError):
        return False


def parse_break_until(text: str) -> float | None:
    """Same formats as /break-and-wait: '21:00', '2h', '90m', '1h30m'."""
    now = time.time()
    raw = str(text or "").strip().lower().replace(" ", "")
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", raw)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        lt = time.localtime(now)
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, int(m.group(1)), int(m.group(2)), 0, 0, 0, -1))
        return target + 86400 if target <= now + 30 else target
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+)(?:m|min)?)?", raw)
    if raw and m and (m.group(1) or m.group(2)):
        minutes = float(m.group(1) or 0) * 60 + float(m.group(2) or 0)
        if 0 < minutes <= 7 * 24 * 60:
            return now + minutes * 60
    return None


HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Orcha - UI</title>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+CiAgPGRlZnM+CiAgICA8bGluZWFyR3JhZGllbnQgaWQ9Im8tYmciIHgxPSIwIiB5MT0iMCIgeDI9IjEiIHkyPSIxIj4KICAgICAgPHN0b3Agb2Zmc2V0PSIwIiBzdG9wLWNvbG9yPSIjMGIxYTMzIi8+PHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjMGQzZjczIi8+CiAgICA8L2xpbmVhckdyYWRpZW50PgogICAgPHJhZGlhbEdyYWRpZW50IGlkPSJvLWdsb3ciIGN4PSIwLjUiIGN5PSIwLjUiIHI9IjAuNSI+CiAgICAgIDxzdG9wIG9mZnNldD0iMCIgc3RvcC1jb2xvcj0iIzdkZDNmYyIvPjxzdG9wIG9mZnNldD0iMC40NSIgc3RvcC1jb2xvcj0iIzA0YWRmZiIgc3RvcC1vcGFjaXR5PSIwLjY1Ii8+PHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjMDRhZGZmIiBzdG9wLW9wYWNpdHk9IjAiLz4KICAgIDwvcmFkaWFsR3JhZGllbnQ+CiAgPC9kZWZzPgogIDxyZWN0IHdpZHRoPSI2NCIgaGVpZ2h0PSI2NCIgcng9IjE1IiBmaWxsPSJ1cmwoI28tYmcpIi8+CiAgPHBhdGggZD0iTTYgNTIgUSAxNiA0NyAyNiA1MiBUIDQ2IDUyIFQgNjQgNTEiIGZpbGw9Im5vbmUiIHN0cm9rZT0iIzM4YmRmOCIgc3Ryb2tlLW9wYWNpdHk9Ii4zNSIgc3Ryb2tlLXdpZHRoPSIyIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KICA8IS0tIGJhdG9uOiB0aGUgZG9yc2FsIGZpbidzIHRpcCwgY29uZHVjdGluZyAtLT4KICA8cGF0aCBkPSJNMzYuNSAxNCBMNDkgNC41IiBzdHJva2U9IiNlMGYyZmUiIHN0cm9rZS13aWR0aD0iMi4yIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KICA8Y2lyY2xlIGN4PSI1MCIgY3k9IjQiIHI9IjYiIGZpbGw9InVybCgjby1nbG93KSIvPgogIDxjaXJjbGUgY3g9IjUwIiBjeT0iNCIgcj0iMS45IiBmaWxsPSIjZmZmZmZmIi8+CiAgPCEtLSBvcmNhIC0tPgogIDxwYXRoIGQ9Ik05IDQ2IEwzLjUgNDEuNSBMNyA0Ny41IEwzLjUgNTMgTDExIDQ5IFoiIGZpbGw9IiMwYTBkMTQiLz4KICA8cGF0aCBkPSJNMjkgMjkgTDM2LjUgMTMuNSBMNDAuNSAyOCBaIiBmaWxsPSIjMGEwZDE0Ii8+CiAgPHBhdGggZD0iTTEwIDQ3IEMgMTUgMzMsIDMxIDIzLjUsIDQ4IDI1IEMgNTQgMjUuNSwgNTguNSAyOC41LCA1NyAzMi41IEMgNTYgMzUsIDUyLjUgMzUuNSwgNDkgMzQuNSBDIDM5IDMyLjUsIDI5IDM2LCAyMC41IDQ1IEMgMTcuNSA0OC41LCAxMi41IDUwLCAxMCA0NyBaIiBmaWxsPSIjMGEwZDE0IiBzdHJva2U9IiMxZTNhNWYiIHN0cm9rZS13aWR0aD0iLjYiLz4KICA8cGF0aCBkPSJNMjAgNDQgQyAyOCAzNi41LCAzOSAzMy4yLCA1MC41IDM0LjQgQyA0NiAzNi41LCA0MCAzNy41LCAzNCAzOS41IEMgMjkgNDEsIDI0LjUgNDMuNSwgMjEuNSA0Ni41IFoiIGZpbGw9IiNmOGZhZmMiLz4KICA8ZWxsaXBzZSBjeD0iNDYuNSIgY3k9IjI4LjYiIHJ4PSIzLjYiIHJ5PSIxLjUiIHRyYW5zZm9ybT0icm90YXRlKC04IDQ2LjUgMjguNikiIGZpbGw9IiNmOGZhZmMiLz4KICA8cGF0aCBkPSJNMzMgMjkuNSBDIDM2IDI4LjIsIDM5IDI4LCA0MSAyOC42IiBmaWxsPSJub25lIiBzdHJva2U9IiM5NGEzYjgiIHN0cm9rZS1vcGFjaXR5PSIuNTUiIHN0cm9rZS13aWR0aD0iMS4xIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KPC9zdmc+">
  <link id="favicon" rel="icon" href="data:," />
  <script>
    // Apply the saved/OS theme before first paint (no flash).
    (function () {
      var t = null;
      try { t = localStorage.getItem("acp.theme"); } catch (e) {}
      if (!t) t = window.matchMedia && matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
      document.documentElement.dataset.theme = t;
    })();
  </script>
  <style>
    :root {
      --bg: #0b0f17;
      --panel: #121824;
      --panel-2: #182131;
      --panel-3: #1f2b3f;
      --border: #273449;
      --text: #e6edf7;
      --muted: #8b9bb4;
      --accent: #04adff;
      --accent-2: #8f6ec5;
      --pink: #f73e9a;
      --ok: #22c55e;
      --warn: #f59e0b;
      --err: #ef4444;
      --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
      padding: 20px;
    }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    button { font: inherit; color: inherit; }
    kbd {
      font-family: var(--mono); font-size: 10.5px; padding: 1px 5px; border-radius: 4px;
      background: var(--panel-2); border: 1px solid var(--border); border-bottom-width: 2px;
    }
    .panel {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px;
      margin-bottom: 16px;
    }
    .panel h3 {
      margin: 0 0 12px 0;
      font-size: 13px;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.06em;
    }
    .badge {
      padding: 6px 10px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      background: var(--panel-2);
      border: 1px solid var(--border);
      white-space: nowrap;
    }
    .chip {
      font-size: 11px; padding: 2px 8px; border-radius: 999px;
      border: 1px solid var(--border); color: var(--muted); background: var(--panel-2);
    }
    .mono { font-family: var(--mono); }
    .icon-btn {
      background: var(--panel-2); border: 1px solid var(--border); border-radius: 8px;
      padding: 5px 9px; cursor: pointer; font-size: 13px; line-height: 1.2;
    }
    .icon-btn:hover { border-color: var(--accent); }
    .icon-btn.on { border-color: rgba(34,197,94,0.6); background: rgba(34,197,94,0.12); }
    .state-running { color: var(--accent); border-color: rgba(4,173,255,0.45); }
    .state-finished { color: var(--ok); border-color: rgba(34,197,94,0.45); }
    .state-aborted_error { color: var(--err); border-color: rgba(239,68,68,0.45); }
    .state-interrupted, .state-paused_quota { color: var(--warn); border-color: rgba(245,158,11,0.45); }
    .state-cancelled, .state-idle { color: var(--muted); }

    /* ---------- Top bar ---------- */
    .topbar {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: flex-start; gap: 14px;
      background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
      padding: 16px 20px; margin-bottom: 16px;
    }
    .repo-line { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
    .repo-icon { width: 20px; height: 20px; color: var(--muted); flex: none; }
    .repo-name { font-size: 20px; font-weight: 700; color: var(--text); }
    a.repo-name:hover { color: var(--accent); text-decoration: none; }
    .repo-name .ext { font-size: 13px; color: var(--muted); margin-left: 4px; }
    .repo-desc { color: var(--muted); font-size: 13px; margin-top: 6px; max-width: 760px; }
    .repo-meta {
      display: flex; flex-wrap: wrap; gap: 14px; margin-top: 8px;
      font-family: var(--mono); font-size: 11.5px; color: var(--muted);
    }
    .provider-pill {
      padding: 2px 7px; border-radius: 6px; font-size: 11px; font-family: var(--mono);
      background: rgba(143,110,197,0.16); border: 1px solid rgba(143,110,197,0.45); color: var(--pill-fg); margin-right: 4px;
    }
    .tb-right { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }

    /* ---------- Progress & resume ---------- */
    .progress-wrap {
      background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
      padding: 14px 20px; margin-bottom: 16px;
    }
    .progress-top { display: flex; justify-content: space-between; gap: 12px; font-size: 13px; flex-wrap: wrap; }
    .progress-top .muted { color: var(--muted); }
    .bar-track { width: 100%; height: 10px; background: var(--panel-2); border-radius: 999px; overflow: hidden; margin-top: 8px; }
    .bar-track.sm { height: 7px; margin-top: 4px; }
    .bar-fill { height: 100%; width: 0%; background: linear-gradient(90deg, var(--accent), var(--accent-2)); transition: width 0.35s ease; }
    .bar-fill.ok { background: var(--ok); }
    .bar-fill.warn { background: var(--warn); }
    .bar-fill.err { background: var(--err); }
    .state-on_break { color: #c08457; border-color: rgba(192,132,87,0.5); }
    .break-ctl { display: inline-flex; align-items: center; gap: 6px; margin-left: 6px; flex-wrap: wrap; }
    .brk-btn { font: inherit; font-size: 11.5px; padding: 3px 9px; border-radius: 999px; cursor: pointer;
      border: 1px solid var(--border); background: var(--panel-2); color: var(--text); }
    .brk-btn:hover { border-color: var(--accent); }
    .brk-btn.primary { border-color: rgba(4,173,255,0.55); color: var(--accent); }
    .brk-btn[hidden], .brk-form[hidden] { display: none; }
    .brk-form { display: inline-flex; gap: 4px; align-items: center; }
    .brk-form input { width: 92px; font: inherit; font-size: 11.5px; padding: 3px 8px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--panel); color: var(--text); }
    .brk-form input.bad { border-color: #ef4444; }
    .brk-chip { font: inherit; font-size: 10.5px; padding: 2px 7px; border-radius: 999px; cursor: pointer;
      border: 1px dashed var(--border); background: transparent; color: var(--muted); }
    .brk-note { font-size: 11.5px; color: #c08457; }
    .resume-banner.on-break { border-color: rgba(192,132,87,0.45); background: color-mix(in srgb, #c08457 10%, var(--panel)); }
    .resume-banner .sub { color: var(--muted); margin-top: 4px; font-size: 12px; }
    .resume-banner {
      display: none; background: rgba(245,158,11,0.08); border: 1px solid rgba(245,158,11,0.45);
      border-radius: 12px; padding: 12px 20px; margin-bottom: 16px; font-size: 13px;
    }
    .resume-banner code { font-family: var(--mono); background: var(--panel-2); padding: 2px 6px; border-radius: 4px; }

    /* ---------- Agent Network (live interaction graph) ---------- */
    .net-wrap { position: relative; display: block; overflow: hidden; border-radius: 10px; }
    .net-head {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      margin-bottom: 12px;
    }
    .net-head h3 { margin: 0; }
    .net-legend { display: flex; flex-wrap: wrap; gap: 10px; font-size: 11px; color: var(--muted); }
    .net-legend span { display: inline-flex; align-items: center; gap: 5px; }
    .net-legend i { width: 9px; height: 9px; border-radius: 50%; display: inline-block; box-shadow: 0 0 6px currentColor; }
    .live-dot {
      display: inline-flex; align-items: center; gap: 6px;
      font-size: 11px; font-weight: 700; letter-spacing: 0.08em; color: var(--muted);
    }
    .live-dot::before {
      content: ""; width: 8px; height: 8px; border-radius: 50%; background: var(--muted);
    }
    .live-dot.on { color: var(--ok); }
    .live-dot.on::before { background: var(--ok); animation: livePulse 1.4s ease-in-out infinite; }
    @keyframes livePulse {
      0%, 100% { box-shadow: 0 0 0 0 rgba(34,197,94,0.6); }
      50% { box-shadow: 0 0 0 6px rgba(34,197,94,0); }
    }
    .net-stage {
      position: relative;
      height: clamp(520px, calc(100vh - 190px), 1150px);
      touch-action: none;
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
      background:
        radial-gradient(ellipse 60% 55% at 50% 45%, rgba(4,173,255,0.09), transparent 70%),
        radial-gradient(ellipse 40% 40% at 85% 80%, rgba(143,110,197,0.10), transparent 70%),
        var(--bg);
    }
    .net-stage svg { width: 100%; height: 100%; display: block; }
    .net-empty { fill: var(--muted); font-size: 13px; }
    .net-edge-base { fill: none; stroke: var(--edge); stroke-width: 2; stroke-dasharray: 3 6; transition: stroke 0.4s; }
    .net-edge-flow { fill: none; stroke-width: 2.6; stroke-dasharray: 7 11; stroke-linecap: round; opacity: 0; transition: opacity 0.4s; }
    .net-edge.active .net-edge-base { stroke: rgba(4,173,255,0.35); stroke-dasharray: none; }
    .net-edge.active .net-edge-flow { opacity: 1; animation: netFlow 0.9s linear infinite; }
    .net-edge.done .net-edge-base { stroke: rgba(34,197,94,0.45); stroke-dasharray: none; }
    .net-edge.error .net-edge-base { stroke: rgba(239,68,68,0.6); stroke-dasharray: none; }
    @keyframes netFlow { to { stroke-dashoffset: -18; } }
    .net-halo { fill: none; stroke-width: 2; opacity: 0; transform-box: fill-box; transform-origin: center; }
    .net-node.running .net-halo { animation: netHalo 1.8s ease-out infinite; }
    .net-node.running .net-halo.h2 { animation-delay: 0.9s; }
    @keyframes netHalo { 0% { transform: scale(1); opacity: 0.75; } 100% { transform: scale(1.65); opacity: 0; } }
    .net-ring { transition: stroke-dasharray 0.6s ease, stroke 0.4s; }
    .net-core { transition: stroke 0.3s, stroke-width 0.3s; stroke: #273449; stroke-width: 1.5; }
    .net-node.hit .net-core { stroke: var(--text); stroke-width: 4; }
    .net-node.pending { opacity: 0.55; }
    .net-node { transition: opacity 0.4s; }
    .net-node:hover .net-core { stroke: var(--accent); stroke-width: 3; }
    .net-persona circle { fill: var(--bg, #0b0f17); }
    .persona-legend { position: absolute; right: 10px; bottom: 10px; z-index: 2; padding: 7px 9px; border-radius: 9px;
      background: color-mix(in srgb, var(--panel) 88%, transparent); border: 1px solid var(--border);
      font-size: 11px; display: grid; gap: 4px; pointer-events: auto; }
    .persona-legend[hidden] { display: none; }
    .pl-title { font-size: 9.5px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; color: var(--muted); }
    .pl-item { display: flex; align-items: center; gap: 6px; color: var(--text); font-weight: 600; }
    .pl-desc { color: var(--muted); font-weight: 400; }
    .pl-icon { width: 18px; height: 18px; border-radius: 50%; display: inline-grid; place-items: center;
      border: 1.5px solid var(--pc); background: color-mix(in srgb, var(--pc) 14%, transparent); }
    .hero-persona { position: absolute; left: 2px; bottom: 2px; width: 30px; height: 30px; border-radius: 50%;
      display: grid; place-items: center; background: var(--panel); border: 2px solid var(--pc); z-index: 3;
      box-shadow: 0 2px 8px rgba(0,0,0,0.35); }
    .hero-persona[hidden] { display: none; }
    .net-band { fill: color-mix(in srgb, var(--panel) 55%, transparent); stroke: var(--border); stroke-dasharray: 4 6; }
    .net-band-title { fill: var(--text); font-size: 12px; font-weight: 700; }
    .net-band-sub { fill: var(--muted); font-size: 10.5px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .net-band-state { fill: var(--muted); font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; }
    .feed-issue-chip { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 10px; padding: 0 5px; margin-right: 5px;
      border-radius: 4px; border: 1px solid var(--border); color: var(--text-2); }
    .net-sel { fill: none; stroke: var(--text); stroke-width: 1.5; stroke-dasharray: 4 6; display: none;
      transform-box: fill-box; transform-origin: center; }
    .net-node.selected .net-sel { display: inline; animation: netSpin 9s linear infinite; }
    @keyframes netSpin { to { transform: rotate(360deg); } }
    .feed-item { cursor: pointer; }
    .feed-item:hover { background: var(--panel-2); }
    .net-label { fill: var(--text); font-size: 12px; font-weight: 700; paint-order: stroke; stroke: var(--bg); stroke-width: 4px; }
    .net-sub { fill: var(--accent); font-size: 10.5px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; paint-order: stroke; stroke: var(--bg); stroke-width: 4px; }
    .net-badge-text { fill: #0b0f17; font-size: 11px; font-weight: 800; }
    .net-bubble rect, .net-bubble path { fill: color-mix(in srgb, var(--panel) 94%, var(--accent) 6%);
      stroke: color-mix(in srgb, var(--accent) 60%, transparent); stroke-width: 1.3; }
    .net-bubble-text { fill: var(--text); font-size: 12.5px; }
    .net-packet-label rect { fill: rgba(11,15,23,0.92); stroke-width: 1; }
    .net-packet-label text { fill: #f8fafc; font-size: 10.5px; font-weight: 600; }
    .net-feed {
      height: 540px;
      overflow-y: auto;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
    }
    .feed-title {
      font-size: 12.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em;
      color: var(--accent); margin: 2px 2px 10px;
    }
    .feed-item {
      border-left: 3px solid var(--k, var(--accent));
      background: var(--panel);
      border-radius: 0 8px 8px 0;
      padding: 9px 11px;
      margin-bottom: 8px;
      font-size: 13.5px;
      line-height: 1.45;
      animation: feedIn 0.45s ease-out;
    }
    @keyframes feedIn { from { opacity: 0; transform: translateX(14px); } to { opacity: 1; transform: none; } }
    .feed-top { display: flex; justify-content: space-between; gap: 6px; }
    .feed-who { font-weight: 700; font-size: 13px; }
    .feed-arrow { color: var(--k, var(--accent)); margin: 0 4px; }
    .feed-time { color: var(--muted); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; white-space: nowrap; }
    .feed-msg { color: var(--text-2); margin-top: 4px; font-size: 13px; line-height: 1.45; word-break: break-word; }
    .feed-issue {
      font-size: 10.5px; color: var(--muted); text-align: center; margin: 10px 0 8px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }
    @media (prefers-reduced-motion: reduce) {
      .net-edge.active .net-edge-flow, .net-node.running .net-halo, .live-dot.on::before, .feed-item { animation: none; }
    }

    /* Finished lanes: agents fold into one summary orb per issue */
    .net-node { transition: opacity .6s ease; }
    .net-node.collapsed { opacity: 0; pointer-events: none; }
    .net-edge.folded { display: none; }
    .net-band.shelf { stroke-dasharray: none; fill: color-mix(in srgb, var(--panel) 35%, transparent); }
    .net-band-fold { fill: var(--accent); font-size: 11px; font-weight: 600; cursor: pointer; }
    .net-band-fold:hover { text-decoration: underline; }
    .net-summary { transition: transform .7s cubic-bezier(.3,1.2,.4,1), opacity .5s ease; }
    .net-summary.entering, .net-summary.leaving { opacity: 0; }
    .net-summary .sum-halo { fill: currentColor; opacity: .08; }
    .net-summary .sum-ring { fill: none; }
    .net-summary .sum-core { fill: var(--panel); stroke: var(--border); }
    .net-summary .sum-icon { fill: currentColor; font-size: 15px; font-weight: 800; }
    .net-summary .sum-num { fill: var(--text); font-size: 17px; font-weight: 800; font-family: var(--mono, ui-monospace, monospace); }
    .net-summary:hover .sum-halo { opacity: .2; }
    .net-summary.live .sum-halo { animation: sumLive 2.2s ease-in-out infinite; }
    .net-summary.live .sum-ring { stroke-dasharray: 6 5; animation: sumSpin 6s linear infinite; transform-origin: 0 0; }
    @keyframes sumLive { 0%, 100% { opacity: .08; } 50% { opacity: .26; } }
    @keyframes sumSpin { to { transform: rotate(360deg); } }
    .fx-off .net-summary.live .sum-halo, .fx-off .net-summary.live .sum-ring { animation: none; }
    .net-band.shelf.live { stroke: rgba(4,173,255,.35); fill: rgba(4,173,255,.04); }
    .net-band-fold.focus.on { fill: var(--accent); font-weight: 700; }
    .net-band-gh path { fill: var(--muted); transition: fill .15s; }
    .net-band-gh:hover path { fill: var(--text); }
    .net-band-gh { cursor: pointer; }
    .net-summary:hover .sum-ring { stroke-width: 5; }

    /* Horizon: the end-node */
    .horizon-icon .hz-sun { fill: #fbbf24; }
    .horizon-icon .hz-ray { stroke: #fbbf24; stroke-width: 2.2; stroke-linecap: round; }
    .horizon-icon .hz-line { stroke: var(--text); stroke-width: 2.4; stroke-linecap: round; opacity: .85; }
    .horizon-icon .hz-line.thin { stroke-width: 1.6; opacity: .45; }
    .net-node.hz-next .horizon-icon, .net-node.hz-checking .horizon-icon { animation: hz-rise 1.6s ease-in-out infinite; }
    .net-node.hz-waiting .hz-sun, .net-node.hz-waiting .hz-ray { fill: #94a3b8; stroke: #94a3b8; }
    .net-node.hz-clear .hz-sun { fill: #22c55e; } .net-node.hz-clear .hz-ray { stroke: #22c55e; }
    @keyframes hz-rise { 50% { transform: translateY(-3px); } }
    .fx-off .net-node .horizon-icon { animation: none; }

    /* layers: grid (own compositing layer) under the network */
    .net-stage > svg.grid-layer { position: absolute; inset: 0; z-index: 0; pointer-events: none; will-change: transform; }
    .net-stage > svg:not(.grid-layer) { position: relative; z-index: 1; }

    /* move-to: an agent is "picked up" */
    .net-stage.move-armed svg:not(.grid-layer) { cursor: crosshair; }
    .net-stage.move-armed .net-node, .net-stage.move-armed .net-summary { cursor: pointer; }
    .net-move-target { fill: none; stroke: var(--accent); stroke-width: 2; stroke-dasharray: 5 6; animation: net-move-target 1.6s ease-out forwards; pointer-events: none; }
    @keyframes net-move-target { from { opacity: .9; } to { opacity: 0; } }

    /* agent pop-up beside the clicked node */
    .agent-pop { position: absolute; left: 0; top: 0; z-index: 6; width: min(440px, calc(100% - 16px)); max-height: 72%;
      display: flex; flex-direction: column; background: color-mix(in srgb, var(--panel) 96%, transparent);
      border: 1px solid var(--border); border-radius: 16px; box-shadow: 0 18px 50px rgba(0,0,0,.35), 0 0 0 1px rgba(255,255,255,.03) inset;
      backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); transition: transform .18s ease-out; }
    .agent-pop[hidden] { display: none; }
    .agent-pop.pop-in { animation: pop-in .22s cubic-bezier(.3,1.4,.5,1); }
    @keyframes pop-in { from { opacity: 0; scale: .94; } }
    .agent-pop::before { content: ""; position: absolute; top: clamp(14px, var(--tail-y, 70px), calc(100% - 14px)); width: 14px; height: 14px;
      background: inherit; border: inherit; border-width: 0 0 1px 1px; transform: translateY(-50%) rotate(45deg); left: -8px; }
    .agent-pop[data-side="left"]::before { left: auto; right: -8px; transform: translateY(-50%) rotate(225deg); }
    .agent-pop .pop-body { overflow: auto; padding: 12px; display: flex; flex-direction: column; gap: 10px; border-radius: inherit; }
    .agent-pop .pop-close { position: absolute; top: 6px; right: 8px; z-index: 2; border: 0; background: transparent; color: var(--muted);
      font-size: 20px; line-height: 1; cursor: pointer; padding: 4px 8px; border-radius: 8px; }
    .agent-pop .pop-close:hover { color: var(--text); background: var(--panel-2); }
    .agent-pop .hero { margin: 0; }
    .agent-pop .insp-grid { grid-template-columns: 1fr; gap: 10px; margin: 0; }
    .agent-pop .cmd-list { max-height: 180px; }

    .net-summary .sum-label { font-size: 10.5px; }
    .net-summary .sum-num { font-size: 13px; }
    .net-summary .sum-icon { font-size: 11px; }
    .net-summary .sum-verdict { font-size: 9.5px; }
    .net-reset-pos { position: absolute; left: 12px; bottom: 12px; z-index: 4; padding: 6px 12px; border-radius: 999px;
      border: 1px solid var(--border); background: color-mix(in srgb, var(--panel) 90%, transparent); color: var(--text);
      font: inherit; font-size: 12px; cursor: pointer; box-shadow: 0 4px 14px rgba(0,0,0,.18); }
    .net-reset-pos:hover { border-color: var(--accent); }
    .net-reset-pos[hidden] { display: none; }

    /* compact hero card inside the agent pop-up */
    .agent-pop .hero { grid-template-columns: 64px minmax(0, 1fr); grid-template-areas: "av main" "ctl ctl"; gap: 6px 14px;
      padding: 14px 16px; margin: 0; align-items: start; }
    .agent-pop .hero-avatar { grid-area: av; width: 64px; height: 64px; }
    .agent-pop .hero-avatar img { width: 52px !important; height: 52px !important; inset: 6px !important; }
    .agent-pop .hero-ring { width: 64px; height: 64px; }
    .agent-pop .hero-main { grid-area: main; min-width: 0; padding-right: 18px; }
    .agent-pop .hero-eyebrow { font-size: 9.5px; line-height: 1.35; word-break: break-word; }
    .agent-pop .hero-name #hero-role { font-size: 18px; }
    .agent-pop .hero-task { font-size: 12.5px; }
    .agent-pop .hero-controls { grid-area: ctl; display: flex; justify-content: space-between; align-items: center; gap: 10px;
      border-top: 1px solid var(--border); padding-top: 8px; }
    .agent-pop .hero { overflow: visible; max-height: none; }
    .agent-pop .hero-persona { transform: scale(.62); transform-origin: bottom left; left: -4px !important; bottom: -4px !important; }
    .agent-pop .hero-dot { transform: scale(.7); }

    /* right column: global feed or the docked agent inspector */
    .net-side { height: 540px; display: flex; flex-direction: column; min-height: 0; }
    .net-side > .net-feed { height: auto !important; flex: 1; min-height: 0; }
    .net-side > [hidden] { display: none !important; }
    .feed-hint { font-size: 12.5px; color: var(--muted); margin: -4px 2px 10px; }
    .agent-dock { flex: 1; min-height: 0; display: flex; flex-direction: column; background: var(--bg); border: 1px solid var(--border);
      border-radius: 10px; overflow: hidden; }
    .agent-dock.dock-in { animation: dock-in .25s ease-out; }
    @keyframes dock-in { from { opacity: 0; transform: translateX(12px); } }
    .dock-head { position: relative; padding: 12px 12px 0; }
    .dock-close { position: absolute; top: 10px; right: 10px; z-index: 3; border: 0; background: transparent; color: var(--muted);
      font-size: 20px; line-height: 1; cursor: pointer; padding: 4px 9px; border-radius: 8px; }
    .dock-close:hover { color: var(--text); background: var(--panel-2); }
    .agent-dock .hero { grid-template-columns: 60px minmax(0, 1fr); grid-template-areas: "av main" "ctl ctl"; gap: 8px 14px;
      padding: 14px; margin: 0; align-items: start; overflow: visible; }
    .agent-dock .hero.empty { display: block; padding: 20px 12px; font-size: 13.5px; }
    .agent-dock .hero-avatar { grid-area: av; width: 60px; height: 60px; }
    .agent-dock .hero-avatar img { width: 48px !important; height: 48px !important; inset: 6px !important; }
    .agent-dock .hero-ring { width: 60px; height: 60px; }
    .agent-dock .hero-persona { transform: scale(.62); transform-origin: bottom left; left: -4px !important; bottom: -4px !important; }
    .agent-dock .hero-dot { transform: scale(.72); }
    .agent-dock .hero-main { grid-area: main; min-width: 0; padding-right: 18px; }
    .agent-dock .hero-eyebrow { font-size: 11px; line-height: 1.4; word-break: break-word; }
    .agent-dock .hero-name #hero-role { font-size: 18px; }
    .agent-dock .hero-model { font-size: 12.5px; }
    .agent-dock .hero-task { font-size: 13.5px; line-height: 1.45; }
    .agent-dock .hero-stats { gap: 6px; }
    .agent-dock .hero-stats > * { font-size: 12px; padding: 3px 8px; }
    .agent-dock .hero-controls { grid-area: ctl; display: flex; justify-content: space-between; align-items: center; gap: 8px;
      border-top: 1px solid var(--border); padding-top: 8px; font-size: 12.5px; }
    .dock-tabs { display: flex; gap: 4px; padding: 8px 12px 0; border-bottom: 1px solid var(--border); }
    .dock-tab { flex: 1; border: 0; border-bottom: 2px solid transparent; background: transparent; color: var(--muted);
      font: inherit; font-size: 13px; font-weight: 600; padding: 7px 6px 8px; cursor: pointer; white-space: nowrap; }
    .dock-tab:hover { color: var(--text); }
    .dock-tab.active { color: var(--text); border-bottom-color: var(--accent); }
    .dock-pane { display: none; flex: 1; min-height: 0; overflow: auto; padding: 12px; font-size: 13.5px; }
    .dock-pane .think-label { font-size: 14px; }
    .dock-pane .think-meta, .dock-pane .think-hint { font-size: 12.5px; }
    .dock-pane .tick { font-size: 14px; }
    .dock-pane .think-list li { font-size: 13.5px; line-height: 1.6; }
    .dock-pane .cmd-tool { font-size: 13px; }
    .dock-pane .cmd-text { font-size: 12.5px; }
    .dock-pane .cmd-result { font-size: 12px; }
    .dock-pane.active { display: block; }
    .dock-pane .subbox { border: 0; padding: 0; background: transparent; }
    .dock-pane .subbox-title { display: none; }
    .dock-pane .cmd-list { max-height: none; }
    .dock-pane .think-list { max-height: none; }
    .convo-dir { font-size: 10.5px; font-weight: 600; color: var(--k, var(--accent)); margin-right: 2px; }
    .dock-convo .feed-item { animation: none; }
    .dock-convo .convo-in { border-left-style: dashed; }
    /* docked hero: the tab counts already show tool calls and reasoning steps */
    .agent-dock .hero-stats { display: flex; flex-wrap: wrap; }
    .agent-dock .hero-stats > *:nth-child(n+3) { display: none; }
    .agent-dock .hero-controls .switch { font-size: 10.5px; }
    /* ---------- fun layer ---------- */
    :root { --limb: #8b9bb4; --limb-dark: #64748b; }
    [data-theme="light"] { --limb: #64748b; --limb-dark: #475569; }
    .fun-limb .tube { fill: none; stroke-width: 6.5; stroke-linecap: round; }
    .fun-limb .shine { fill: none; stroke: rgba(255,255,255,.38); stroke-width: 1.6; stroke-linecap: round; transform: translate(-1.2px,-1.2px); }
    .fun-orb ellipse { stroke: rgba(0,0,0,.18); stroke-width: .8; }
    .fun-orb ellipse.spec { fill: rgba(255,255,255,.65); stroke: none; }
    .fun-cup rect { fill: #f8fafc; stroke: #cbd5e1; stroke-width: 0.8; }
    .fun-cup path { stroke: #f8fafc; }
    .fun-coffee { fill: #7c4a1e; }
    .fun-paper rect { fill: #fff; stroke: #cbd5e1; stroke-width: 0.8; }
    .fun-paper line { stroke: #94a3b8; stroke-width: 1; }
    .fun-laptop .lid { fill: #c9d2de; stroke: #8b98ab; stroke-width: 1; }
    [data-theme="light"] .fun-laptop .lid { fill: #dfe5ee; stroke: #94a3b8; }
    .fun-laptop .lid-shine { fill: #fff; opacity: 0.18; }
    .fun-laptop .logo { fill: none; stroke: #64748b; stroke-width: 1.3; stroke-linejoin: round; }
    .fun-laptop .logo-dot { fill: var(--accent); }
    .fun-laptop .base { fill: #8b98ab; }
    .fun-laptop .screen { fill: #38bdf8; opacity: 0.35; }
    .fun-laptop .screen.a { fill: #7dd3fc; opacity: 0.7; } .fun-laptop .screen.b { fill: #22d3ee; opacity: 0.45; }
    .fun-stars path { fill: #fde047; }
    .fun-zzz text { fill: var(--muted); font-size: 11px; font-weight: 800; animation: fun-zzz 2.2s ease-in infinite; opacity: 0; }
    @keyframes fun-zzz { 0% { opacity: 0; transform: translate(0,0) } 30% { opacity: .9 } 100% { opacity: 0; transform: translate(8px,-14px) } }
    .fun-steam path { fill: none; stroke: rgba(226,232,240,0.55); stroke-width: 2.4; stroke-linecap: round;
      animation: fun-steam 2.4s ease-out infinite; opacity: 0; }
    .fun-steam.small path { stroke-width: 1.2; animation-duration: 1.8s; }
    @keyframes fun-steam { 0% { opacity: 0; transform: translateY(4px) } 30% { opacity: .9 } 100% { opacity: 0; transform: translateY(-10px) } }
    .fun-dust { fill: var(--muted); animation: fun-dust .6s ease-out forwards; }
    @keyframes fun-dust { from { opacity: .45; r: 2.5; } to { opacity: 0; r: 7; } }
    .fun-confetti { animation: fun-confetti 1.6s cubic-bezier(.2,.7,.3,1) forwards; }
    @keyframes fun-confetti { 0% { transform: translate(0,0) rotate(0) } 70% { opacity: 1 }
      100% { transform: translate(var(--dx), calc(var(--dy) + 120px)) rotate(var(--rot)); opacity: 0 } }
    /* props: styled like the agent avatars */
    .fun-prop .shadow { fill: #000; opacity: 0.18; filter: blur(3px); }
    .fun-prop-halo { fill: none; stroke-width: 2; opacity: 0; transform-box: fill-box; transform-origin: center;
      animation: netHalo 2.4s ease-out infinite; }
    .fun-prop-halo.h2 { animation-delay: 1.2s; }
    .fun-prop-track { fill: none; stroke: var(--border); stroke-width: 4; }
    .fun-prop-ring { fill: none; stroke-width: 4; stroke-linecap: round; transition: stroke-dasharray .6s ease;
      filter: drop-shadow(0 0 4px currentColor); }
    .fun-prop-ring.spin { transform-box: fill-box; transform-origin: center; animation: fun-spin 1.6s linear infinite; }
    @keyframes fun-spin { from { transform: rotate(-90deg) } to { transform: rotate(270deg) } }
    .fun-prop-core { stroke: var(--panel); stroke-width: 2; filter: drop-shadow(0 6px 14px rgba(0,0,0,0.35)); }
    .fun-prop-gloss { fill: #fff; opacity: 0.16; }
    .fun-prop-icon { fill: none; stroke: #fff; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round;
      filter: drop-shadow(0 1px 1px rgba(0,0,0,0.25)); }
    .fun-prop-badge { stroke: var(--panel); stroke-width: 2; fill: #475569; }
    .fun-prop-badge.on { fill: #22c55e; animation: fun-blink 1.4s ease-in-out infinite; }
    .fun-prop-badge.wait { fill: #f59e0b; }
    .fun-prop-badge.done { fill: #04adff; }
    .fun-prop-badge-text { fill: #0b0f17; font-size: 10.5px; font-weight: 800; }
    @keyframes fun-blink { 50% { opacity: .55 } }
    .fun-prop.fun-copier .sheet rect { fill: #fff; stroke: #cbd5e1; stroke-width: 1; filter: drop-shadow(0 2px 3px rgba(0,0,0,.25)); }
    .fun-prop.fun-copier .sheet line { stroke: #94a3b8; stroke-width: 1.4; stroke-linecap: round; }
    /* responsive light grid */
    :root { --grid-line: rgba(148,163,184,0.075); --grid-lit: rgba(56,189,248,0.55); }
    [data-theme="light"] { --grid-line: rgba(15,23,42,0.06); --grid-lit: rgba(2,132,199,0.42); }
    .grid-line { stroke: var(--grid-line); stroke-width: 1; }
    .grid-line-dot { fill: var(--grid-line); }
    .grid-lit { stroke: var(--grid-lit); stroke-width: 1; }
    .grid-lit-dot { fill: var(--grid-lit); filter: drop-shadow(0 0 3px var(--grid-lit)); }
    /* night sky */
    .fun-star { fill: #e2e8f0; animation: fun-twinkle 3.6s ease-in-out infinite; opacity: .2; }
    [data-theme="light"] .fun-star { fill: #94a3b8; }
    @keyframes fun-twinkle { 50% { opacity: .8 } }
    .fun-moon circle { fill: #fde68a; opacity: .75; }
    .fun-moon .bite { fill: var(--bg); opacity: 1; }
    [data-theme="light"] .fun-moon circle:not(.bite) { fill: #f59e0b; opacity: .55; }
    /* break: the graph steps back while everyone is at the machine */
    svg.scene-break .net-edge, svg.scene-break .net-band, svg.scene-break .net-band-title,
    svg.scene-break .net-band-sub { opacity: 0.18; transition: opacity .8s; }
    .fun-card { position: absolute; left: 50%; top: 16px; z-index: 3; min-width: 250px; max-width: 340px;
      transform: translate(-50%, -16px) rotate(-1.5deg); opacity: 0; pointer-events: none;
      background: #fffdf7; color: #1f2937; border-radius: 4px; padding: 12px 16px 10px;
      box-shadow: 0 10px 30px rgba(0,0,0,.35); font: 12px/1.6 ui-monospace, SFMono-Regular, Menlo, monospace;
      transition: opacity .9s ease, transform .9s ease; cursor: pointer; }
    .fun-card.show { opacity: 1; transform: translate(-50%, 0) rotate(-1.5deg); pointer-events: auto; }
    .fun-card-title { font-weight: 800; border-bottom: 1px dashed #cbd5e1; margin-bottom: 6px; padding-bottom: 4px; }
    .fun-card-foot { color: #64748b; font-size: 10.5px; margin-top: 6px; border-top: 1px dashed #cbd5e1; padding-top: 4px; }
    .net-coin .coin-pill { fill: color-mix(in srgb, var(--panel) 92%, transparent); stroke: rgba(234,179,8,0.55); stroke-width: 1; }
    .net-coin .coin-amt { fill: #facc15; font: 700 10.5px ui-monospace, SFMono-Regular, Menlo, monospace; }
    [data-theme="light"] .net-coin .coin-amt { fill: #a16207; }
    .net-coin .coin-face circle { fill: #facc15; stroke: #a16207; stroke-width: 1.2; }
    .net-coin .coin-face circle.rim { fill: none; stroke: #fde68a; stroke-width: 0.9; }
    .net-coin .coin-glyph { fill: #713f12; font-size: 10px; font-weight: 900; }
    .net-coin .coin-face { transform-box: fill-box; transform-origin: center; }
    .net-coin .coin-face.clink { animation: coin-clink .7s cubic-bezier(.3,1.6,.5,1); }
    @keyframes coin-clink { 0% { transform: translateY(0) scale(1) } 35% { transform: translateY(-7px) scale(1.25) rotateY(180deg) } 100% { transform: translateY(0) scale(1) } }

    .fx-switch { display:inline-flex; align-items:center; gap:7px; padding:5px 10px 5px 6px; border-radius:999px;
      border:1px solid var(--border); background:transparent; color:var(--muted); font:inherit; font-size:12px; cursor:pointer; }
    .fx-switch:hover { border-color: var(--accent); }
    .fx-track { position:relative; width:28px; height:16px; border-radius:999px; background:rgba(148,163,184,.35); transition:background .2s; }
    .fx-knob { position:absolute; top:2px; left:2px; width:12px; height:12px; border-radius:50%; background:#fff;
      box-shadow:0 1px 2px rgba(0,0,0,.3); transition:transform .22s cubic-bezier(.3,1.4,.5,1); }
    .fx-switch.on { color: var(--text); }
    .fx-switch.on .fx-track { background: linear-gradient(135deg,#8b5cf6,#ec4899); }
    .fx-switch.on .fx-knob { transform: translateX(12px); }
    #net-stage { position: relative; }
    .net-pause { position:absolute; inset:0; z-index:5; display:flex; align-items:center; justify-content:center;
      background:rgba(4,8,16,.55); backdrop-filter:blur(7px) saturate(.8); -webkit-backdrop-filter:blur(7px) saturate(.8);
      opacity:0; pointer-events:none; transition:opacity .45s ease; border-radius:inherit; }
    .net-pause.show { opacity:1; pointer-events:auto; }
    .np-card { display:flex; flex-direction:column; align-items:center; gap:10px; color:#f1f5f9; text-align:center; }
    .np-icon { width:84px; height:84px; border-radius:50%; display:flex; align-items:center; justify-content:center; gap:12px;
      background:rgba(255,255,255,.08); border:2px solid rgba(255,255,255,.35); box-shadow:0 10px 40px rgba(0,0,0,.45); }
    .np-icon span { width:11px; height:34px; border-radius:3px; background:#f8fafc; }
    .net-pause.show .np-icon { animation: np-breathe 3.2s ease-in-out infinite; }
    @keyframes np-breathe { 50% { transform: scale(1.05); box-shadow:0 10px 50px rgba(139,92,246,.35); } }
    .np-title { font-size:17px; font-weight:650; letter-spacing:.02em; }
    .np-sub { font-size:12.5px; color:#cbd5e1; font-family:var(--mono); }
    @media (prefers-reduced-motion: reduce) { .net-pause.show .np-icon { animation:none; } }
    .usage-free { font-size:9.5px; padding:1px 5px; border-radius:6px; background:rgba(34,197,94,.15); color:#22c55e; margin-left:4px; }
    .usage-local { display:flex; flex-wrap:wrap; gap:4px 10px; font-size:11.5px; color:var(--muted); grid-column: 2 / -1; }
    .usage-local .mono { font-family: var(--mono); color: var(--text); }
    /* Effects off = quiet: no looping CSS animations in the network (each one repaints the SVG). */
    .fx-off .net-edge.active .net-edge-flow { animation: none; stroke-dasharray: none; }
    .fx-off .net-node.running .net-halo { animation: none; opacity: .35; }
    .fx-off .net-node.selected .net-sel, .fx-off .fun-star, .fx-off .fun-prop-halo, .fx-off .fun-prop-ring.spin { animation: none; }
    .fx-off .net-typing circle, .fx-off .live-dot.on::before, .fx-off .hero-dot.running,
    .fx-off .think.live .think-orb, .fx-off .think.live .think-label { animation: none; }
    /* Animations inside hidden props (cup, zzz) still cost style work: stop them while hidden. */
    [display="none"] .fun-steam path, [display="none"] text, .fx-off .fun-steam path, .fx-off .fun-zzz text { animation: none; }
    /* interaction feedback */
    button, .icon-btn, .brk-btn, .fx-switch { transition: transform .12s ease, box-shadow .2s ease, border-color .2s; }
    button:active, .icon-btn:active, .brk-btn:active, .fx-switch:active { transform: scale(.94); }
    .fb-pulse { animation: fb-pulse .5s ease-out; }
    @keyframes fb-pulse { 0% { box-shadow: 0 0 0 0 color-mix(in srgb, var(--accent) 55%, transparent); }
                          100% { box-shadow: 0 0 0 10px transparent; } }
    .net-ripple { fill: none; stroke: var(--accent); stroke-width: 2; animation: net-ripple .6s ease-out forwards; pointer-events: none; }
    @keyframes net-ripple { from { r: 6; opacity: .9; } to { r: 46; opacity: 0; } }
    .net-node:hover .net-core { filter: brightness(1.12); }
    .net-node:active .net-body { transform: scale(.95); transform-box: fill-box; transform-origin: center; }
    .net-summary:active { opacity: .85; }
    @media (prefers-reduced-motion: reduce) { .fb-pulse, .net-ripple { animation: none; } }

    /* thought bubbles */
    .net-thought { opacity: 0; transition: opacity .45s ease; pointer-events: none; --tc: #a78bfa; }
    .net-thought.show { opacity: 1; }
    .net-thought rect, .net-thought .puff { fill: color-mix(in srgb, var(--panel) 84%, var(--tc) 16%);
      stroke: color-mix(in srgb, var(--tc) 75%, transparent); stroke-width: 1.4; }
    .net-thought text { fill: color-mix(in srgb, var(--text) 78%, var(--tc) 22%); font-size: 11.5px; font-style: italic; text-anchor: middle; }
    /* pop out of the puffs (small one first), then float gently */
    .net-thought .puff, .net-thought .th-cloud { transform-box: fill-box; transform-origin: center; }
    .net-thought.show .p1 { animation: th-puff .28s ease-out both; }
    .net-thought.show .p2 { animation: th-puff .3s .12s ease-out both; }
    .net-thought.show .th-cloud { animation: th-pop .5s .22s cubic-bezier(.3,1.5,.5,1) both, th-float 3.2s .8s ease-in-out infinite; }
    @keyframes th-puff { from { transform: scale(0); opacity: 0; } }
    @keyframes th-pop { from { transform: scale(.2); opacity: 0; } }
    @keyframes th-float { 0%, 100% { translate: 0 0; } 50% { translate: 0 -3px; } }
    .fx-off .net-thought { display: none; }
    /* window not focused: looping CSS animations pause too */
    html.blurred .net-node .net-halo, html.blurred .net-edge-flow, html.blurred .net-typing circle,
    html.blurred .fun-steam path, html.blurred .fun-zzz text { animation-play-state: paused; }

    /* ---------- Themes ---------- */
    :root {
      --text-2: #c9d6e8; --code-fg: #7dd3fc; --cmd-fg: #a5f3fc; --model-fg: #93c5fd; --pill-fg: #d8c7ff;
      --bubble-bg: rgba(12,18,30,0.95); --bubble-text: #eef4ff; --edge: #2a3a52; --ring-track: #1e293b;
      --chip-bg: rgba(11,15,23,0.55); --heading: #f8fafc; --stage-dots: rgba(139,155,180,0.14);
      --card-shadow: none; color-scheme: dark;
    }
    [data-theme="light"] {
      --bg: #f3f5f9; --panel: #ffffff; --panel-2: #f1f4f9; --panel-3: #e4eaf2; --border: #d7dfea;
      --text: #0f172a; --muted: #5b6b82; --accent: #0284c7; --accent-2: #7c3aed;
      --ok: #16a34a; --warn: #d97706; --err: #dc2626;
      --text-2: #334155; --code-fg: #0369a1; --cmd-fg: #0e7490; --model-fg: #2563eb; --pill-fg: #6d28d9;
      --bubble-bg: rgba(255,255,255,0.97); --bubble-text: #0f172a; --edge: #cbd5e1; --ring-track: #e2e8f0;
      --chip-bg: rgba(255,255,255,0.8); --heading: #0f172a; --stage-dots: rgba(100,116,139,0.2);
      --card-shadow: 0 1px 2px rgba(15,23,42,0.06), 0 4px 14px rgba(15,23,42,0.05);
      color-scheme: light;
    }
    body, .panel, .topbar, .hero, .subbox, .limit-card { transition: background-color 0.25s ease, border-color 0.25s ease, color 0.25s ease; }
    .panel, .topbar { box-shadow: var(--card-shadow); }
    [data-theme="light"] .hero { background: var(--panel-2); }
    [data-theme="light"] .net-stage {
      background:
        radial-gradient(ellipse 60% 55% at 50% 45%, rgba(2,132,199,0.07), transparent 70%),
        radial-gradient(ellipse 40% 40% at 85% 80%, rgba(124,58,237,0.06), transparent 70%),
        radial-gradient(circle, var(--stage-dots) 1px, transparent 1.3px) 0 0 / 22px 22px,
        var(--bg);
    }
    [data-theme="light"] .think-orb { box-shadow: 0 0 8px rgba(2,132,199,0.35); }
    .net-track { stroke: var(--ring-track); }
    .net-core { fill: var(--panel); }
    .net-badge-ring { stroke: var(--bg); }
    .net-msg-bubble .bg, .net-msg-bubble .bg-patch { fill: var(--bubble-bg); }
    .theme-icon { font-size: 13px; }
    .lang-select {
      background: var(--panel-2); color: var(--text); border: 1px solid var(--border); border-radius: 8px;
      padding: 5px 6px; font-size: 12px; font-weight: 700; cursor: pointer;
    }

    /* ---------- Document visualisations ---------- */
    .jw-wrap { margin: 12px 0; }
    .jw { border: 1px solid var(--border); border-radius: 12px; background: var(--panel); padding: 16px; }
    .jw-kicker { font-size: 10.5px; font-weight: 800; letter-spacing: 0.08em; text-transform: uppercase; color: var(--accent); margin-bottom: 8px; }
    .jw-head { margin-bottom: 12px; }
    .jw-head .jw-kicker { margin-bottom: 2px; }
    .jw-title { font-size: 17px; font-weight: 800; color: var(--heading); }
    .jw-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
    .jw-callout {
      border-left: 3px solid var(--accent-2); background: var(--panel-2); border-radius: 0 8px 8px 0;
      padding: 9px 12px; font-size: 13px; line-height: 1.55; margin-bottom: 14px; color: var(--text-2);
    }
    .jw-callout b { display: block; font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--accent-2); margin-bottom: 3px; }
    .jw-callout.policy { white-space: pre-wrap; }
    .jw code, .jw-wrap code { font-family: var(--mono); font-size: 12px; background: var(--panel-2); padding: 1px 5px; border-radius: 4px; color: var(--code-fg); }
    .jw-chip {
      display: inline-flex; align-items: center; gap: 4px; font-size: 11px; padding: 2px 8px; border-radius: 999px;
      border: 1px solid var(--border); background: var(--panel-2); color: var(--text-2); white-space: nowrap;
    }
    .jw-chip.diff-easy { color: var(--ok); border-color: color-mix(in srgb, var(--ok) 45%, transparent); }
    .jw-chip.diff-medium { color: var(--warn); border-color: color-mix(in srgb, var(--warn) 45%, transparent); }
    .jw-chip.diff-heavy { color: var(--err); border-color: color-mix(in srgb, var(--err) 45%, transparent); }
    .jw-chip.mount { color: var(--pink); border-color: color-mix(in srgb, var(--pink) 45%, transparent); }
    .jw-steps { list-style: none; margin: 0; padding: 0; }
    .jw-step { display: grid; grid-template-columns: 34px minmax(0, 1fr); gap: 10px; }
    .jw-rail { position: relative; display: flex; justify-content: center; }
    .jw-rail::after { content: ""; position: absolute; top: 30px; bottom: -6px; width: 2px; background: linear-gradient(var(--accent), var(--accent-2)); opacity: 0.45; }
    .jw-step:last-child .jw-rail::after { display: none; }
    .jw-num {
      width: 28px; height: 28px; border-radius: 50%; display: flex; align-items: center; justify-content: center;
      font-weight: 800; font-size: 13px; color: #fff; background: linear-gradient(135deg, var(--accent), var(--accent-2));
      box-shadow: 0 0 0 4px var(--panel);
    }
    .jw-card { border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; margin-bottom: 12px; background: var(--panel-2); }
    .jw-step-top { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 8px; }
    .jw-id { font-weight: 700; }
    .jw-builds { font-size: 11.5px; color: var(--muted); margin-left: auto; }
    .jw-label { font-size: 10.5px; font-weight: 800; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); margin: 8px 0 4px; }
    .jw-text { font-size: 13px; line-height: 1.6; color: var(--text); }
    .jw-paths { display: flex; flex-wrap: wrap; gap: 6px; }
    .jw-path { font-family: var(--mono); font-size: 11.5px; padding: 3px 8px; border-radius: 6px; background: var(--panel); border: 1px solid var(--border); }
    .jw-accept {
      display: flex; gap: 10px; margin-top: 10px; padding: 9px 11px; border-radius: 8px; font-size: 12.5px; line-height: 1.5;
      background: color-mix(in srgb, var(--ok) 9%, transparent); border: 1px solid color-mix(in srgb, var(--ok) 35%, transparent);
    }
    .jw-accept > span { color: var(--ok); font-weight: 900; }
    .jw-rungs { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
    .jw-rung {
      display: grid; grid-template-columns: 34px minmax(0, 1fr) 230px; gap: 12px; align-items: center;
      padding: 10px 12px; border-radius: 10px; background: var(--panel-2); border: 1px solid var(--border);
    }
    .jw-rank {
      width: 30px; height: 30px; border-radius: 9px; display: flex; align-items: center; justify-content: center;
      font-weight: 900; background: var(--panel-3); color: var(--text);
    }
    .jw-rung.top1 .jw-rank { background: linear-gradient(135deg, #fde68a, #f59e0b); color: #422006; }
    .jw-rung.top2 .jw-rank { background: linear-gradient(135deg, #e5e7eb, #9ca3af); color: #1f2937; }
    .jw-rung.top3 .jw-rank { background: linear-gradient(135deg, #fed7aa, #c2410c); color: #431407; }
    .jw-rung.top1 { border-color: rgba(245,158,11,0.5); }
    .jw-rung-title { font-weight: 700; font-size: 13.5px; }
    .jw-num-ref { font-family: var(--mono); color: var(--muted); font-weight: 600; }
    .jw-rung-reason { font-size: 12px; color: var(--muted); margin-top: 3px; line-height: 1.5; }
    .jw-roi { display: grid; grid-template-columns: 30px 1fr 24px; gap: 6px; align-items: center; font-size: 11px; color: var(--muted); }
    .jw-roi b { color: var(--text); font-family: var(--mono); text-align: right; }
    .jw-roi-bar { height: 7px; border-radius: 999px; background: var(--panel-3); overflow: hidden; }
    .jw-roi-bar i { display: block; height: 100%; background: linear-gradient(90deg, var(--accent), var(--ok)); border-radius: 999px; }
    .jw-rung-tags { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px; }
    @media (max-width: 800px) { .jw-rung { grid-template-columns: 34px minmax(0, 1fr); } .jw-rung-meta { grid-column: 2; } }
    .jw-strats { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 10px; }
    .jw-strat { border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; background: var(--panel-2); }
    .jw-strat-name { font-weight: 700; font-size: 12.5px; margin-bottom: 7px; }
    .jw-strat-list { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
    .jw-issue { font-family: var(--mono); font-size: 11.5px; padding: 2px 7px; border-radius: 6px; background: var(--panel); border: 1px solid var(--border); }
    .jw-arrow { color: var(--muted); font-size: 11px; }
    .jw-endpoints { display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 10px; }
    .jw-endpoint { border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; background: var(--panel-2); }
    .jw-ep-top { display: flex; align-items: center; gap: 7px; }
    .jw-ep-top i { width: 9px; height: 9px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 6px var(--ok); }
    .jw-endpoint.down .jw-ep-top i { background: var(--err); box-shadow: 0 0 6px var(--err); }
    .jw-endpoint.down { border-color: color-mix(in srgb, var(--err) 35%, var(--border)); }
    .jw-ep-top .jw-chip { margin-left: auto; font-family: var(--mono); }
    .jw-ep-state { font-size: 12px; color: var(--muted); margin-top: 5px; }
    .jw-ep-reason { font-size: 11.5px; color: var(--muted); margin-top: 5px; font-family: var(--mono); word-break: break-word; }
    .jw-quota { display: flex; flex-wrap: wrap; gap: 18px; align-items: center; }
    .jw-gauge { width: 130px; text-align: center; }
    .jw-gauge svg { width: 130px; height: 75px; }
    .jw-gauge path { fill: none; stroke-width: 9; stroke-linecap: round; }
    .jw-gauge .track { stroke: var(--panel-3); }
    .jw-gauge .fill { transition: stroke-dasharray 0.6s ease; }
    .jw-gauge-val { font-size: 18px; font-weight: 800; margin-top: -26px; }
    .jw-gauge-label { font-size: 11px; color: var(--muted); margin-top: 6px; }
    .jw-quota-info { display: flex; flex-direction: column; gap: 6px; align-items: flex-start; }
    .jw-obj { display: flex; flex-direction: column; gap: 2px; }
    .jw-row { display: grid; grid-template-columns: minmax(110px, 200px) minmax(0, 1fr); gap: 12px; padding: 6px 4px; border-bottom: 1px dashed var(--border); font-size: 13px; }
    .jw-row:last-child { border-bottom: none; }
    .jw-key { color: var(--muted); font-weight: 600; font-size: 12px; }
    .jw-nested { border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px; margin: 6px 0; background: var(--panel-2); }
    .jw-nested > summary { cursor: pointer; font-weight: 700; font-size: 12.5px; }
    .jw-nested > .jw-obj { margin-top: 6px; }
    .jw-count { font-weight: 500; color: var(--muted); font-size: 11px; margin-left: 4px; }
    .jw-null { color: var(--muted); font-style: italic; }
    .jw-bool.yes { color: var(--ok); font-weight: 800; }
    .jw-bool.no { color: var(--err); font-weight: 800; }
    .jw-numv { font-family: var(--mono); color: var(--accent); }
    .jw-chips { display: flex; flex-wrap: wrap; gap: 4px; }
    .jw-table-wrap { overflow-x: auto; }
    .jw-table { border-collapse: collapse; width: 100%; font-size: 12px; margin: 0 !important; }
    .jw-table th, .jw-table td { border: 1px solid var(--border); padding: 5px 8px; text-align: left; vertical-align: top; }
    .jw-table th { background: var(--panel-2); color: var(--muted); font-weight: 700; }
    .jw-list { display: flex; flex-direction: column; gap: 6px; }
    .jw-list-item { border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px; }
    .jw-raw { margin-top: 6px; }
    .jw-raw summary { cursor: pointer; font-size: 11.5px; color: var(--muted); }
    .jw-raw pre { margin-top: 6px; }
    .jw-verdict {
      display: flex; align-items: center; gap: 14px; padding: 14px 16px; border-radius: 12px; margin-bottom: 14px;
      border: 1px solid; font-size: 16px;
    }
    .jw-verdict .jw-kicker { margin-bottom: 0; }
    .jw-verdict.ok { border-color: color-mix(in srgb, var(--ok) 50%, transparent); background: color-mix(in srgb, var(--ok) 10%, transparent); }
    .jw-verdict.bad { border-color: color-mix(in srgb, var(--warn) 50%, transparent); background: color-mix(in srgb, var(--warn) 10%, transparent); }
    .jw-verdict-icon {
      width: 38px; height: 38px; border-radius: 50%; display: flex; align-items: center; justify-content: center;
      font-weight: 900; font-size: 18px; color: #fff;
    }
    .jw-verdict.ok .jw-verdict-icon { background: var(--ok); }
    .jw-verdict.bad .jw-verdict-icon { background: var(--warn); }
    pre.doc-raw {
      margin: 0; background: var(--bg); border: 1px solid var(--border); border-radius: 10px; padding: 14px;
      font-family: var(--mono); font-size: 12px; line-height: 1.5; white-space: pre-wrap; word-break: break-word;
      max-height: 640px; overflow: auto;
    }

    /* ---------- Overview row: provider usage + GitHub issues ---------- */
    .overview { display: grid; grid-template-columns: minmax(280px, 0.8fr) minmax(0, 2fr); gap: 16px; margin-bottom: 16px; }
    @media (max-width: 1000px) { .overview { grid-template-columns: 1fr; } }
    .overview .panel { margin-bottom: 0; padding: 14px 16px; display: flex; flex-direction: column; min-height: 0; }
    .overview h3 { margin-bottom: 10px; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
    .overview h3 a { font-size: 11px; text-transform: none; letter-spacing: 0; font-weight: 600; }
    .usage-list { display: flex; flex-direction: column; gap: 9px; }
    .usage-row { display: grid; grid-template-columns: 78px 1fr 1fr; gap: 10px; align-items: center; font-size: 12px; }
    .usage-row.muted { opacity: 0.45; }
    .usage-name { font-weight: 700; display: flex; align-items: center; gap: 6px; white-space: nowrap; }
    .usage-name i { width: 7px; height: 7px; border-radius: 50%; background: var(--muted); flex: none; }
    .usage-name i.on { background: var(--ok); box-shadow: 0 0 6px var(--ok); }
    .usage-name i.blocked { background: var(--err); box-shadow: 0 0 6px var(--err); }
    .usage-bar .meta { display: flex; justify-content: space-between; font-family: var(--mono); font-size: 10.5px; color: var(--muted); }
    .usage-bar .bar-track { height: 5px; margin-top: 3px; }
    .issue-tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
    .issue-tab {
      display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px; cursor: pointer;
      background: var(--panel-2); border: 1px solid var(--border); font-size: 12px; color: var(--muted);
    }
    .issue-tab b { color: var(--text); font-family: var(--mono); font-size: 11px; }
    .issue-tab i { width: 8px; height: 8px; border-radius: 50%; background: var(--k, var(--muted)); }
    .issue-tab.active { border-color: var(--k, var(--accent)); color: var(--text); background: rgba(255,255,255,0.04); }
    .issue-list { list-style: none; margin: 0; padding: 0; max-height: 156px; overflow: auto; display: flex; flex-direction: column; gap: 4px; }
    .issue-list li { display: flex; align-items: baseline; gap: 8px; font-size: 12.5px; padding: 5px 8px; border-radius: 7px; background: var(--panel-2); }
    .issue-list .num { font-family: var(--mono); color: var(--muted); font-size: 11.5px; flex: none; }
    .issue-list a { color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .issue-list a:hover { color: var(--accent); }
    .issue-list .hb { margin-left: auto; flex: none; font-size: 10.5px; font-family: var(--mono); padding: 1px 7px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); }
    .issue-list .hb.alive { color: var(--ok); border-color: rgba(34,197,94,0.45); }
    .issue-list .hb.stale { color: var(--warn); border-color: rgba(245,158,11,0.45); }
    .issue-list .hb.pr { color: var(--pill-fg); border-color: rgba(143,110,197,0.5); }
    .issue-list .when { margin-left: auto; flex: none; font-size: 10.5px; color: var(--muted); }
    .issue-list .hb + .when { margin-left: 6px; }

    /* ---------- Network: progress in the header, chat bubbles ---------- */
    .net-progress { display: flex; align-items: center; gap: 12px; margin: -2px 0 12px; font-size: 12.5px; color: var(--muted); flex-wrap: wrap; }
    .net-progress .bar-track { flex: 1; min-width: 160px; margin-top: 0; height: 6px; }
    .net-progress #progress-text { color: var(--text); }
    .net-msg-bubble rect.bg { stroke-width: 1.2; }
    .net-msg-bubble .from { font-size: 10px; font-weight: 800; letter-spacing: 0.02em; }
    .net-msg-bubble .body { fill: var(--bubble-text); font-size: 11.5px; }
    .net-typing rect { fill: var(--bubble-bg); stroke: rgba(139,155,180,0.5); }
    .net-typing circle { fill: var(--muted); animation: typingDot 1s ease-in-out infinite; }
    .net-typing circle:nth-child(3) { animation-delay: 0.15s; }
    .net-typing circle:nth-child(4) { animation-delay: 0.3s; }
    @keyframes typingDot { 0%, 100% { opacity: 0.25; transform: translateY(0); } 40% { opacity: 1; transform: translateY(-2px); } }

    /* Scroll panes keep their scroll: reaching the end never scrolls the page */
    /* scroll panes: edge-release (see initScrollPanes) instead of locking the page */
    .cmd-list, .think-list, .net-feed, .doc-nav, .md-view, .issue-list { overscroll-behavior: auto; }
    .edge-top { box-shadow: inset 0 3px 0 -1px color-mix(in srgb, var(--accent) 70%, transparent) !important; }
    .edge-bottom { box-shadow: inset 0 -3px 0 -1px color-mix(in srgb, var(--accent) 70%, transparent) !important; }

    /* ---------- Sound controls ---------- */
    .icon-btn.muted { opacity: 0.55; }
    footer input[type=range] { width: 90px; vertical-align: middle; accent-color: var(--accent); }

    /* ---------- Workspace ---------- */
    .workspace-header {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px;
      padding-bottom: 12px; margin-bottom: 14px; border-bottom: 1px solid var(--border);
    }
    .btn-group {
      display: inline-flex; flex-wrap: wrap; background: var(--bg); border: 1px solid var(--border);
      border-radius: 10px; padding: 4px; gap: 4px;
    }
    .view-btn {
      background: transparent; color: var(--muted); border: 1px solid transparent; border-radius: 7px;
      padding: 7px 13px; font-size: 12px; font-weight: 600; cursor: pointer;
      display: inline-flex; align-items: center; gap: 6px; transition: all 0.15s ease;
    }
    .view-btn:hover { color: var(--text); background: var(--panel-2); }
    .view-btn.active { color: var(--text); background: var(--panel-3); border-color: rgba(4,173,255,0.55); }
    .view-count {
      font-size: 10px; padding: 1px 6px; border-radius: 999px; background: var(--panel);
      border: 1px solid var(--border); color: var(--accent); font-family: var(--mono);
    }
    .ws-hint { font-size: 12px; color: var(--muted); display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
    .view-pane { display: none; }
    .view-pane.active { display: block; }

    /* ---------- Hero (selected agent) ---------- */
    .hero {
      position: relative; overflow: hidden;
      display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 22px; align-items: center;
      border: 1px solid var(--border); border-radius: 14px; padding: 22px 24px; margin-bottom: 16px;
      background: var(--panel-2);
    }
    .hero-bg {
      position: absolute; inset: 0; pointer-events: none; opacity: 0.9;
      background:
        radial-gradient(ellipse 50% 120% at 0% 50%, var(--hero-tint, rgba(4,173,255,0.22)), transparent 70%),
        radial-gradient(ellipse 40% 100% at 100% 0%, rgba(143,110,197,0.16), transparent 70%);
      transition: background 0.5s;
    }
    .hero > *:not(.hero-bg) { position: relative; }
    .hero.empty { display: block; text-align: center; color: var(--muted); padding: 34px; font-size: 13px; }
    .hero-avatar { position: relative; width: 112px; height: 112px; }
    .hero-avatar img {
      position: absolute; inset: 10px; width: 92px; height: 92px; border-radius: 50%;
      background: var(--panel); object-fit: cover;
    }
    .hero-ring { position: absolute; inset: 0; width: 112px; height: 112px; transform: rotate(-90deg); }
    .hero-ring circle { fill: none; stroke-width: 6; }
    .hero-ring .track { stroke: var(--ring-track); }
    .hero-ring .fill { stroke-linecap: round; transition: stroke-dasharray 0.6s ease, stroke 0.4s; }
    .hero-dot {
      position: absolute; right: 8px; bottom: 10px; width: 20px; height: 20px; border-radius: 50%;
      border: 3px solid var(--panel-2); background: var(--muted);
    }
    .hero-dot.running { background: var(--accent); box-shadow: 0 0 0 0 rgba(4,173,255,0.7); animation: heroPulse 1.6s infinite; }
    .hero-dot.done { background: var(--ok); }
    .hero-dot.fallback { background: var(--warn); }
    .hero-dot.error { background: var(--err); }
    @keyframes heroPulse { 70% { box-shadow: 0 0 0 10px rgba(4,173,255,0); } 100% { box-shadow: 0 0 0 0 rgba(4,173,255,0); } }
    .hero-eyebrow { font-size: 11px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; color: var(--accent); }
    .hero-name { display: flex; align-items: center; gap: 10px; margin-top: 4px; flex-wrap: wrap; }
    .hero-name #hero-role { font-size: 24px; font-weight: 800; }
    .pill {
      font-size: 11px; font-weight: 700; padding: 3px 9px; border-radius: 999px; text-transform: uppercase;
      letter-spacing: 0.05em; border: 1px solid var(--border); color: var(--muted);
    }
    .pill.running { color: var(--accent); border-color: rgba(4,173,255,0.5); background: rgba(4,173,255,0.1); }
    .pill.done { color: var(--ok); border-color: rgba(34,197,94,0.5); background: rgba(34,197,94,0.1); }
    .pill.fallback { color: var(--warn); border-color: rgba(245,158,11,0.5); background: rgba(245,158,11,0.1); }
    .pill.error { color: var(--err); border-color: rgba(239,68,68,0.5); background: rgba(239,68,68,0.1); }
    .hero-model { font-family: var(--mono); font-size: 12.5px; color: var(--model-fg); margin-top: 4px; }
    .hero-task { font-size: 13.5px; margin-top: 8px; color: var(--text); max-width: 900px; }
    .hero-stats { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
    .stat {
      font-size: 12px; padding: 5px 10px; border-radius: 8px; background: var(--chip-bg);
      border: 1px solid var(--border); font-family: var(--mono); white-space: nowrap;
    }
    .stat b { color: var(--text); font-weight: 700; }
    .stat.err b { color: var(--err); }
    .hero-controls { display: flex; flex-direction: column; align-items: flex-end; gap: 12px; }
    .hero-nav { display: flex; align-items: center; gap: 8px; font-family: var(--mono); font-size: 12px; color: var(--muted); }
    .switch { display: inline-flex; align-items: center; gap: 8px; font-size: 12px; color: var(--muted); cursor: pointer; user-select: none; }
    .switch input { display: none; }
    .switch .slider {
      width: 34px; height: 19px; border-radius: 999px; background: var(--panel-3); border: 1px solid var(--border);
      position: relative; transition: background 0.2s;
    }
    .switch .slider::after {
      content: ""; position: absolute; top: 2px; left: 2px; width: 13px; height: 13px; border-radius: 50%;
      background: var(--muted); transition: transform 0.2s, background 0.2s;
    }
    .switch input:checked + .slider { background: rgba(4,173,255,0.25); border-color: rgba(4,173,255,0.6); }
    .switch input:checked + .slider::after { transform: translateX(15px); background: var(--accent); }
    @media (max-width: 900px) {
      .hero { grid-template-columns: auto minmax(0, 1fr); }
      .hero-controls { grid-column: 1 / -1; flex-direction: row; justify-content: space-between; align-items: center; }
    }

    /* ---------- Inspector: commands + reasoning ---------- */
    .insp-grid { display: flex; flex-direction: column; gap: 14px; }
    .subbox { background: var(--bg); border: 1px solid var(--border); border-radius: 10px; padding: 12px; min-width: 0; }
    .subbox-title {
      font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; color: var(--accent);
      margin-bottom: 10px; display: flex; justify-content: space-between; align-items: center; gap: 8px;
    }
    .subbox-title .muted { color: var(--muted); font-weight: 600; letter-spacing: 0; text-transform: none; }
    .cmd-list { list-style: none; padding: 0; margin: 0; max-height: 460px; min-height: 120px; overflow: auto; }
    .cmd-empty { color: var(--muted); font-size: 12.5px; padding: 6px 4px; line-height: 1.5; }
    .cmd {
      display: grid; grid-template-columns: 26px minmax(0, 1fr) auto; gap: 8px; align-items: start;
      padding: 7px 8px; border-radius: 8px; border: 1px solid transparent; cursor: pointer;
      animation: cmdIn 0.3s ease-out;
    }
    .cmd:hover { background: var(--panel); border-color: var(--border); }
    @keyframes cmdIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
    .cmd-icon {
      width: 26px; height: 26px; border-radius: 7px; display: flex; align-items: center; justify-content: center;
      background: var(--panel-2); border: 1px solid var(--border); font-size: 12px; font-family: var(--mono); color: var(--cmd-fg);
    }
    .cmd-top { display: flex; gap: 8px; align-items: baseline; font-size: 11px; color: var(--muted); }
    .cmd-tool { font-weight: 700; color: var(--text); font-size: 11.5px; }
    .cmd-text {
      display: block; font-family: var(--mono); font-size: 12px; color: var(--cmd-fg); margin-top: 2px;
      white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .cmd.open .cmd-text { white-space: pre-wrap; word-break: break-word; }
    .cmd-result {
      display: none; margin-top: 6px; font-family: var(--mono); font-size: 11.5px; color: var(--muted);
      white-space: pre-wrap; word-break: break-word; background: var(--panel); border-radius: 6px; padding: 6px 8px;
    }
    .cmd.open .cmd-result:not(:empty) { display: block; }
    .cmd-state { font-size: 12px; width: 16px; text-align: center; margin-top: 4px; }
    .cmd.pending .cmd-state::after {
      content: ""; display: inline-block; width: 10px; height: 10px; border-radius: 50%;
      border: 2px solid rgba(4,173,255,0.3); border-top-color: var(--accent); animation: spin 0.8s linear infinite;
    }
    .cmd.ok .cmd-state::after { content: "✓"; color: var(--ok); }
    .cmd.fail .cmd-state::after { content: "✕"; color: var(--err); }
    .cmd.fail .cmd-icon { border-color: rgba(239,68,68,0.5); }
    .cmd.done-noresult .cmd-state::after { content: "·"; color: var(--muted); }
    @keyframes spin { to { transform: rotate(360deg); } }
    .cmd-divider {
      font-size: 10.5px; color: var(--muted); font-family: var(--mono); text-align: center;
      margin: 8px 0; display: flex; align-items: center; gap: 8px;
    }
    .cmd-divider::before, .cmd-divider::after { content: ""; flex: 1; border-top: 1px dashed var(--border); }
    .cmd-divider.err { color: var(--err); }

    /* Reasoning stream, in the spirit of "Thinking…" panels in AI chat apps */
    .think { border: 1px solid var(--border); border-radius: 10px; background: var(--panel); overflow: hidden; }
    .think-head {
      width: 100%; display: flex; align-items: center; gap: 10px; padding: 11px 14px;
      background: transparent; border: none; cursor: pointer; text-align: left;
    }
    .think-head:hover { background: var(--panel-2); }
    .think-orb {
      width: 14px; height: 14px; border-radius: 50%; flex: none;
      background: radial-gradient(circle at 35% 35%, #cdeeff, var(--accent) 45%, var(--accent-2));
      box-shadow: 0 0 10px rgba(4,173,255,0.5);
    }
    .think.live .think-orb { animation: orb 1.6s ease-in-out infinite; }
    @keyframes orb { 0%, 100% { transform: scale(0.8); opacity: 0.7; } 50% { transform: scale(1.1); opacity: 1; } }
    .think:not(.live) .think-orb { background: var(--panel-3); box-shadow: none; border: 1px solid var(--border); }
    .think-label { font-weight: 700; font-size: 13px; }
    .think.live .think-label {
      background: linear-gradient(90deg, var(--muted) 0%, var(--text) 45%, var(--muted) 90%);
      background-size: 200% 100%; -webkit-background-clip: text; background-clip: text; color: transparent;
      animation: shimmer 2.2s linear infinite;
    }
    @keyframes shimmer { from { background-position: 150% 0; } to { background-position: -50% 0; } }
    .think-meta { font-size: 12px; color: var(--muted); }
    .think-chev { margin-left: auto; color: var(--muted); transition: transform 0.2s; }
    .think.open .think-chev { transform: rotate(180deg); }
    .think-ticker {
      position: relative; height: 46px; overflow: hidden; border-top: 1px solid var(--border);
      padding: 0 14px;
    }
    .think-ticker:empty::after {
      content: attr(data-empty); position: absolute; left: 14px; top: 0; height: 46px; display: flex; align-items: center;
      color: var(--muted); font-size: 13px;
    }
    .think.open .think-ticker { display: none; }
    .tick {
      position: absolute; left: 14px; right: 14px; top: 0; height: 46px; display: flex; align-items: center;
      font-size: 13.5px; color: var(--text-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
      transition: transform 0.45s ease, opacity 0.45s ease;
    }
    .tick span { overflow: hidden; text-overflow: ellipsis; }
    .tick.enter { transform: translateY(70%); opacity: 0; }
    .tick.leave { transform: translateY(-70%); opacity: 0; }
    .think-body { display: none; border-top: 1px solid var(--border); }
    .think.open .think-body { display: block; }
    .think-list { list-style: none; margin: 0; padding: 10px 14px 14px 30px; max-height: 340px; overflow: auto; position: relative; }
    .think-list::before {
      content: ""; position: absolute; left: 17px; top: 14px; bottom: 14px; width: 1px; background: var(--border);
    }
    .think-list li {
      position: relative; font-size: 13px; line-height: 1.6; padding: 5px 0; color: var(--text-2); animation: cmdIn 0.3s ease-out;
    }
    .think-list li::before {
      content: ""; position: absolute; left: -17px; top: 13px; width: 7px; height: 7px; border-radius: 50%;
      background: var(--panel-3); border: 1px solid var(--border);
    }
    .think-list li.th-thought { color: var(--muted); font-style: italic; }
    .think-list li.th-error { color: #fca5a5; }
    .think-list li.th-error::before { background: var(--err); border-color: var(--err); }
    .think-list li:last-child::before { background: var(--accent); border-color: var(--accent); box-shadow: 0 0 8px var(--accent); }
    .think-list code { font-family: var(--mono); font-size: 12px; background: var(--panel-2); padding: 1px 5px; border-radius: 4px; color: var(--code-fg); font-style: normal; }
    .think-list .t { font-family: var(--mono); font-size: 10.5px; color: var(--muted); margin-right: 6px; font-style: normal; }
    .think-empty { color: var(--muted); font-size: 12.5px; padding: 14px; }

    /* ---------- Documents ---------- */
    .docs-grid { display: grid; grid-template-columns: 260px minmax(0, 1fr); gap: 14px; }
    @media (max-width: 900px) { .docs-grid { grid-template-columns: 1fr; } }
    .doc-nav { display: flex; flex-direction: column; gap: 4px; max-height: 640px; overflow: auto; }
    .doc-group { font-size: 10.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); margin: 10px 4px 4px; }
    .doc-group:first-child { margin-top: 0; }
    .doc-item {
      text-align: left; background: transparent; border: 1px solid transparent; border-radius: 8px;
      padding: 8px 10px; cursor: pointer; display: flex; flex-direction: column; gap: 2px;
    }
    .doc-item:hover { background: var(--panel-2); }
    .doc-item.active { background: rgba(4,173,255,0.1); border-color: rgba(4,173,255,0.5); }
    .doc-item .dt { font-size: 13px; font-weight: 600; }
    .doc-item .dm { font-size: 11px; color: var(--muted); font-family: var(--mono); }
    .doc-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 10px; flex-wrap: wrap; }
    .doc-head .title { font-size: 16px; font-weight: 700; }
    .doc-head .meta { font-size: 11.5px; color: var(--muted); font-family: var(--mono); margin-top: 2px; }
    .doc-actions { display: flex; gap: 6px; }

    /* Rich Markdown-Like Viewer */
    .md-view {
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px 20px;
      font-size: 13.5px;
      line-height: 1.65;
      max-height: 640px;
      overflow: auto;
      color: var(--text);
    }
    .md-view h1, .md-view h2, .md-view h3, .md-view h4 {
      color: var(--heading);
      margin: 1.1em 0 0.45em 0;
      border-bottom: 1px solid var(--border);
      padding-bottom: 4px;
    }
    .md-view h1:first-child, .md-view h2:first-child, .md-view h3:first-child { margin-top: 0; }
    .md-view ul, .md-view ol {
      margin: 6px 0 10px 0;
      padding-left: 22px;
    }
    .md-view li { margin-bottom: 4px; }
    .md-view li.task-item { list-style: none; margin-left: -18px; }
    .md-view del { color: var(--muted); }
    .md-view code {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      background: var(--panel-2);
      padding: 2px 5px;
      border-radius: 4px;
      font-size: 12px;
      color: var(--code-fg);
    }
    .md-view .code-wrap {
      position: relative;
      margin: 10px 0;
    }
    .md-view .code-lang {
      display: inline-block;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 10px;
      text-transform: uppercase;
      color: var(--muted);
      background: var(--panel-3);
      border: 1px solid var(--border);
      border-bottom: none;
      border-radius: 6px 6px 0 0;
      padding: 2px 8px;
    }
    .md-view pre {
      margin: 0;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 0 8px 8px 8px;
      padding: 12px;
      overflow: auto;
      font-size: 12px;
      line-height: 1.5;
    }
    .md-view pre code {
      background: transparent;
      padding: 0;
      color: var(--text);
    }
    .md-view table {
      width: 100%;
      border-collapse: collapse;
      margin: 12px 0;
      font-size: 12.5px;
    }
    .md-view th, .md-view td {
      border: 1px solid var(--border);
      padding: 7px 10px;
      text-align: left;
    }
    .md-view th { background: var(--panel-2); color: var(--heading); }
    .md-view blockquote {
      margin: 10px 0;
      padding: 8px 14px;
      border-left: 3px solid var(--accent-2);
      background: var(--panel);
      color: var(--muted);
      border-radius: 0 6px 6px 0;
    }
    .md-view a { color: var(--accent); }

    /* ---------- Bottom: limits + GitHub ---------- */
    .bottom-grid { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr); gap: 16px; }
    @media (max-width: 1100px) { .bottom-grid { grid-template-columns: 1fr; } }
    .grid-limits { display: grid; grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); gap: 12px; }
    .limit-card { background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
    .limit-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; font-size: 13px; font-weight: 700; }
    .limit-tag {
      font-size: 10px; font-family: var(--mono); padding: 2px 6px; border-radius: 5px;
      background: var(--panel); border: 1px solid var(--border); color: var(--muted);
    }
    .limit-tag.active { color: var(--ok); border-color: rgba(34,197,94,0.4); }
    .limit-tag.blocked { color: var(--err); border-color: rgba(239,68,68,0.5); }
    .limit-row { margin-bottom: 8px; }
    .limit-row:last-child { margin-bottom: 0; }
    .limit-meta { display: flex; justify-content: space-between; font-size: 11px; font-family: var(--mono); color: var(--muted); }
    .gh-stats { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
    .gh-stat {
      display: flex; flex-direction: column; gap: 2px; padding: 10px 12px; border-radius: 10px;
      background: var(--panel-2); border: 1px solid var(--border); min-width: 110px; color: var(--text);
    }
    .gh-stat:hover { border-color: var(--accent); text-decoration: none; }
    .gh-stat b { font-size: 20px; }
    .gh-stat span { font-size: 11px; color: var(--muted); }
    .pr-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
    .pr-list li { display: flex; gap: 8px; align-items: baseline; font-size: 13px; padding: 7px 9px; border-radius: 8px; background: var(--panel-2); }
    .pr-list .num { font-family: var(--mono); color: var(--muted); }
    .pr-list .draft { font-size: 10px; padding: 1px 6px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); }
    .pr-list .when { margin-left: auto; font-size: 11px; color: var(--muted); white-space: nowrap; }
    .gh-note { color: var(--muted); font-size: 12.5px; line-height: 1.5; }
    footer {
      display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; align-items: center;
      font-size: 11.5px; color: var(--muted); padding: 4px 4px 10px;
    }
    footer select {
      background: var(--panel-2); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 3px 6px; font-size: 11.5px;
    }
    @media (prefers-reduced-motion: reduce) {
      .tick, .cmd, .think-list li { transition: none; animation: none; }
      .think.live .think-label, .think.live .think-orb, .hero-dot.running { animation: none; }
    }

    /* ===== Orcha: canvas camera, drawer inspector ===== */
    .net-stage.panning, .net-stage.panning svg { cursor: grabbing !important; }
    .cam-ctl { position: absolute; right: 12px; top: 12px; z-index: 5; display: flex; align-items: center; gap: 2px; padding: 3px;
      border-radius: 999px; border: 1px solid var(--border); background: color-mix(in srgb, var(--panel) 88%, transparent);
      backdrop-filter: blur(8px); -webkit-backdrop-filter: blur(8px); box-shadow: 0 6px 18px rgba(0,0,0,.2);
      transition: right .32s cubic-bezier(.3,1,.4,1); }
    .cam-ctl button, .cam-ctl span { border: 0; background: transparent; color: var(--text); font: inherit; font-size: 13px;
      min-width: 30px; height: 28px; padding: 0 9px; border-radius: 999px; cursor: pointer; display: grid; place-items: center; }
    .cam-ctl span { font-size: 11.5px; color: var(--muted); min-width: 46px; }
    .cam-ctl button:hover, .cam-ctl span:hover { background: var(--panel-2); }
    .cam-ctl #cam-fit.on { color: var(--accent); }
    .cam-hint { position: absolute; left: 50%; bottom: 14px; transform: translateX(-50%); z-index: 4; pointer-events: none;
      font-size: 12px; color: var(--muted); padding: 5px 12px; border-radius: 999px; background: color-mix(in srgb, var(--panel) 85%, transparent);
      border: 1px solid var(--border); transition: opacity .6s; white-space: nowrap; }
    .cam-hint.gone { opacity: 0; }
    .net-reset-pos { left: 12px; bottom: 12px; }
    #net-feed { display: none !important; }
    .net-side { position: absolute; top: 0; right: 0; bottom: 0; height: auto !important; width: min(480px, 46%); z-index: 8;
      transform: translateX(calc(100% + 24px)); transition: transform .34s cubic-bezier(.3,1,.4,1); pointer-events: none;
      padding: 10px 10px 10px 0; }
    .net-wrap.drawer-open .net-side { transform: none; pointer-events: auto; }
    .net-wrap.drawer-open .cam-ctl { right: calc(min(480px, 46%) + 12px); }
    .net-side .agent-dock { height: 100%; border-radius: 16px; background: color-mix(in srgb, var(--panel) 94%, transparent);
      backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px); box-shadow: -18px 0 50px rgba(0,0,0,.35); border-color: color-mix(in srgb, var(--border) 70%, var(--accent) 30%); }
    .agent-dock.dock-in { animation: none; }
    .drawer-tab { position: absolute; right: 0; top: 50%; z-index: 6; transform: translateY(-50%); writing-mode: vertical-rl;
      border: 1px solid var(--border); border-right: 0; border-radius: 10px 0 0 10px; padding: 12px 6px; cursor: pointer;
      background: color-mix(in srgb, var(--panel) 90%, transparent); color: var(--text-2); font: inherit; font-size: 12px; font-weight: 600;
      transition: opacity .2s, padding .2s; }
    .drawer-tab:hover { color: var(--accent); padding-right: 9px; }
    .net-wrap.drawer-open .drawer-tab { opacity: 0; pointer-events: none; }
    @media (max-width: 760px) { .net-side { width: 100%; padding: 6px; } .net-wrap.drawer-open .cam-ctl { right: 12px; opacity: 0; } }

    /* ===================== Orcha - UI ===================== */
    .brand { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; text-decoration: none; color: inherit; }
    .brand img { width: 34px; height: 34px; border-radius: 9px; box-shadow: 0 4px 16px rgba(4,173,255,.25); }
    .brand-name { font-size: 19px; font-weight: 800; letter-spacing: -.01em; }
    .brand-sub { font-size: 11px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--accent);
      border: 1px solid color-mix(in srgb, var(--accent) 45%, transparent); border-radius: 999px; padding: 1px 8px; }
    .orcha-btn { display: inline-flex; align-items: center; gap: 7px; border: 1px solid color-mix(in srgb, var(--accent) 55%, var(--border));
      background: linear-gradient(180deg, color-mix(in srgb, var(--accent) 22%, var(--panel)), color-mix(in srgb, var(--accent) 10%, var(--panel)));
      color: var(--text); font: inherit; font-size: 13px; font-weight: 650; padding: 6px 12px; border-radius: 10px; cursor: pointer;
      transition: transform .12s, box-shadow .2s, border-color .2s; position: relative; }
    .orcha-btn:hover { box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 22%, transparent); }
    .orcha-btn:active { transform: translateY(1px); }
    .orcha-btn.ghost { background: transparent; border-color: var(--border); }
    .orcha-btn kbd, .cc-btn kbd { font: 600 10.5px ui-monospace, SFMono-Regular, Menlo, monospace; padding: 1px 5px; border-radius: 5px;
      border: 1px solid var(--border); color: var(--muted); background: var(--bg); }
    .orcha-btn.busy::after { content: ""; position: absolute; top: -3px; right: -3px; width: 9px; height: 9px; border-radius: 50%;
      background: var(--accent); box-shadow: 0 0 0 0 var(--accent); animation: cc-ping 1.6s infinite; }
    @keyframes cc-ping { 0% { box-shadow: 0 0 0 0 color-mix(in srgb, var(--accent) 70%, transparent); } 100% { box-shadow: 0 0 0 10px transparent; } }

    /* Command Center */
    .cc { position: fixed; inset: 0; z-index: 90; display: grid; place-items: center; }
    .cc[hidden] { display: none; }
    .cc-backdrop { position: absolute; inset: 0; background: rgba(3,7,18,.55); backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px);
      opacity: 0; transition: opacity .25s; }
    .cc-sheet { position: relative; width: min(1180px, calc(100vw - 32px)); height: min(820px, calc(100vh - 48px)); display: flex; flex-direction: column;
      background: color-mix(in srgb, var(--panel) 97%, transparent); border: 1px solid color-mix(in srgb, var(--border) 70%, var(--accent) 30%);
      border-radius: 20px; box-shadow: 0 30px 90px rgba(0,0,0,.5); overflow: hidden; transform: translateY(14px) scale(.98); opacity: 0;
      transition: transform .28s cubic-bezier(.3,1.3,.5,1), opacity .22s; }
    .cc.show .cc-backdrop { opacity: 1; }
    .cc.show .cc-sheet { transform: none; opacity: 1; }
    .cc-head { display: flex; align-items: center; gap: 14px; padding: 14px 18px; border-bottom: 1px solid var(--border);
      background: radial-gradient(ellipse 60% 140% at 0% 0%, color-mix(in srgb, var(--accent) 16%, transparent), transparent 70%); }
    .cc-logo { width: 38px; height: 38px; border-radius: 10px; }
    .cc-title { display: flex; flex-direction: column; gap: 3px; min-width: 0; flex: 1; }
    .cc-title b { font-size: 18px; }
    .cc-conn { font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 6px; }
    .cc-conn::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: #64748b; flex: none; }
    .cc-conn.ok::before { background: #22c55e; box-shadow: 0 0 8px #22c55e; }
    .cc-conn.busy::before { background: var(--accent); box-shadow: 0 0 8px var(--accent); animation: cc-ping 1.6s infinite; }
    .cc-conn.off { color: var(--warn, #f59e0b); }
    .cc-conn.off::before { background: #f59e0b; }
    .cc-search { width: 230px; padding: 8px 12px; border-radius: 10px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font: inherit; font-size: 13px; }
    .cc-x { border: 0; background: transparent; color: var(--muted); font-size: 26px; cursor: pointer; padding: 0 6px; line-height: 1; }
    .cc-x:hover { color: var(--text); }
    .cc-body { flex: 1; min-height: 0; display: grid; grid-template-columns: minmax(0, 1fr) 380px; }
    .cc-main { overflow: auto; padding: 16px 18px 26px; display: flex; flex-direction: column; gap: 18px; }
    .cc-activity { border-left: 1px solid var(--border); padding: 16px; overflow: auto; background: color-mix(in srgb, var(--bg) 55%, transparent); }
    .cc-sec-title { font-size: 12.5px; font-weight: 750; letter-spacing: .05em; text-transform: uppercase; color: var(--text-2); margin-bottom: 10px;
      display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }
    .cc-sec-sub { text-transform: none; letter-spacing: 0; font-weight: 500; color: var(--muted); font-size: 12.5px; }
    .card-glass { border: 1px solid color-mix(in srgb, var(--accent) 35%, var(--border)); border-radius: 16px; padding: 14px;
      background: linear-gradient(135deg, color-mix(in srgb, #fb7185 10%, var(--panel)), color-mix(in srgb, var(--accent) 8%, var(--panel))); }
    .cc-brief-row { display: flex; gap: 10px; align-items: stretch; }
    .cc-brief-row textarea, .brief-pop textarea { flex: 1; resize: vertical; min-height: 48px; border-radius: 12px; border: 1px solid var(--border);
      background: var(--bg); color: var(--text); font: inherit; font-size: 14px; padding: 10px 12px; line-height: 1.45; }
    .cc-brief-row textarea:focus, .brief-pop textarea:focus, .cc-search:focus, .todo-add input:focus { outline: none; border-color: var(--accent);
      box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 20%, transparent); }
    .cc-briefs { display: flex; flex-direction: column; gap: 6px; margin-top: 10px; }
    .cc-brief-item { border-radius: 10px; background: color-mix(in srgb, var(--bg) 70%, transparent); border: 1px solid var(--border); padding: 8px 10px; }
    .cc-brief-top { display: flex; gap: 10px; align-items: baseline; }
    .cc-brief-when { font: 11.5px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted); flex: none; }
    .cc-brief-text { flex: 1; font-size: 13.5px; }
    .cc-brief-notes { margin-top: 6px; font-size: 12.5px; color: var(--text-2); display: grid; gap: 3px; padding-left: 52px; }
    .cc-brief-notes b { color: #fb7185; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; margin-right: 4px; }
    .cc-brief-notes.muted { color: var(--muted); font-style: italic; }
    .cc-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 10px; }
    .cc-grid.small { grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); }
    .cc-card { display: grid; grid-template-columns: 40px minmax(0, 1fr) auto; gap: 12px; align-items: center; padding: 12px; border-radius: 14px;
      border: 1px solid var(--border); background: var(--panel-2, var(--panel)); transition: border-color .15s, transform .15s, box-shadow .2s; }
    .cc-card:hover { border-color: color-mix(in srgb, var(--accent) 55%, var(--border)); transform: translateY(-1px); box-shadow: 0 8px 22px rgba(0,0,0,.18); }
    .cc-card.hero { grid-column: 1 / -1; padding: 16px; background: linear-gradient(120deg, color-mix(in srgb, var(--accent) 16%, var(--panel)), var(--panel)); }
    .cc-card.hero .cc-card-icon { font-size: 30px; }
    .cc-card.hero .cc-card-title { font-size: 16px; }
    .cc-card[hidden] { display: none; }
    .cc-card-icon { font-size: 24px; text-align: center; }
    .cc-card-title { font-weight: 700; font-size: 14px; }
    .cc-card-desc { color: var(--muted); font-size: 12.5px; margin-top: 2px; line-height: 1.4; }
    .cc-btn { border: 1px solid var(--border); background: var(--panel); color: var(--text); font: inherit; font-size: 13px; font-weight: 650;
      padding: 8px 14px; border-radius: 10px; cursor: pointer; white-space: nowrap; display: inline-flex; align-items: center; gap: 7px;
      transition: border-color .15s, background .15s, transform .1s; position: relative; overflow: hidden; }
    .cc-btn:hover { border-color: var(--accent); }
    .cc-btn:active { transform: translateY(1px); }
    .cc-btn.primary { background: var(--accent); border-color: var(--accent); color: #031525; }
    .cc-btn.primary:hover { filter: brightness(1.08); }
    .cc-btn.danger { border-color: color-mix(in srgb, #ef4444 55%, var(--border)); color: #fca5a5; }
    .cc-btn.hold .hold-fill { position: absolute; inset: 0; background: color-mix(in srgb, #ef4444 35%, transparent); transform: scaleX(0); transform-origin: left; }
    .cc-btn.hold.holding .hold-fill { transform: scaleX(1); transition: transform 1.1s linear; }
    .cc-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
    .cc-chipset { display: inline-flex; flex-wrap: wrap; gap: 6px; align-items: center; color: var(--muted); font-size: 12.5px; }
    .cc-chip { border: 1px solid var(--border); background: var(--bg); color: var(--text); font: inherit; font-size: 12.5px; padding: 5px 10px;
      border-radius: 999px; cursor: pointer; }
    .cc-chip:hover { border-color: var(--accent); color: var(--accent); }
    .cc-seg { display: inline-flex; margin-top: 8px; padding: 3px; border-radius: 10px; background: var(--bg); border: 1px solid var(--border); gap: 2px; flex-wrap: wrap; }
    .cc-seg button { border: 0; background: transparent; color: var(--muted); font: inherit; font-size: 12px; padding: 4px 10px; border-radius: 7px; cursor: pointer; }
    .cc-seg button.on { background: var(--accent); color: #031525; font-weight: 700; }
    .cc-set .cc-seg { margin-top: 0; }
    .cc-check { display: inline-flex; gap: 6px; align-items: center; font-size: 12px; color: var(--muted); margin: 8px 0 0 10px; }
    .cc-input { margin-top: 8px; width: 160px; padding: 5px 9px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font: 12.5px ui-monospace, SFMono-Regular, Menlo, monospace; }
    .cc-settings { display: grid; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); gap: 10px; }
    .cc-set { display: flex; justify-content: space-between; align-items: center; gap: 14px; padding: 12px 14px; border-radius: 14px;
      border: 1px solid var(--border); background: var(--panel-2, var(--panel)); }
    .cc-set-title { font-weight: 700; font-size: 13.5px; }
    .cc-set-desc { color: var(--muted); font-size: 12px; margin-top: 2px; line-height: 1.35; }
    .cc-activity-list { display: flex; flex-direction: column; gap: 8px; }
    .cc-act { border: 1px solid var(--border); border-radius: 12px; background: var(--panel); overflow: hidden; animation: feedIn .35s ease-out; }
    .cc-act-head { display: flex; align-items: center; gap: 8px; padding: 9px 10px; cursor: pointer; font-size: 13px; }
    .cc-act-main { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; }
    .cc-act-head code { font-size: 12.5px; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .cc-act-meta { font-size: 11.5px; color: var(--muted); }
    .cc-dot { width: 22px; height: 22px; border-radius: 50%; display: grid; place-items: center; font-size: 12px; flex: none;
      background: color-mix(in srgb, var(--muted) 18%, transparent); }
    .cc-act.state-done .cc-dot { background: rgba(34,197,94,.18); color: #22c55e; }
    .cc-act.state-error .cc-dot { background: rgba(239,68,68,.18); color: #ef4444; }
    .cc-act.state-running .cc-dot { background: color-mix(in srgb, var(--accent) 20%, transparent); color: var(--accent); animation: cc-spin 1.2s linear infinite; }
    .cc-act.state-queued .cc-dot { background: rgba(245,158,11,.18); }
    @keyframes cc-spin { to { transform: rotate(360deg); } }
    .cc-act-out { border-top: 1px solid var(--border); padding: 10px 12px; max-height: 360px; overflow: auto; font-size: 13px; background: var(--bg); }
    .cc-mini { border: 1px solid var(--border); background: transparent; color: var(--muted); border-radius: 7px; font-size: 12px; padding: 2px 7px; cursor: pointer; flex: none; }
    .cc-mini:hover { color: var(--text); border-color: var(--accent); }
    .cc-mini.danger:hover { border-color: #ef4444; color: #ef4444; }
    .cc-empty { color: var(--muted); font-size: 13px; padding: 14px; text-align: center; border: 1px dashed var(--border); border-radius: 12px; }
    .cc-empty.small { padding: 6px; font-size: 12.5px; border: 0; text-align: left; }
    @media (max-width: 900px) { .cc-body { grid-template-columns: 1fr; } .cc-activity { border-left: 0; border-top: 1px solid var(--border); } .cc-search { display: none; } }

    /* quick brief popover + toasts */
    .brief-pop { position: absolute; z-index: 80; width: 420px; padding: 14px; border-radius: 16px; border: 1px solid color-mix(in srgb, #fb7185 45%, var(--border));
      background: color-mix(in srgb, var(--panel) 97%, transparent); box-shadow: 0 20px 60px rgba(0,0,0,.4); animation: pop-in .2s ease-out;
      backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); }
    .brief-pop[hidden] { display: none; }
    .brief-pop textarea { width: 100%; box-sizing: border-box; margin-top: 8px; }
    .bp-title { font-weight: 750; font-size: 14.5px; }
    .bp-sub { color: var(--muted); font-size: 12.5px; margin-top: 3px; }
    .bp-foot { display: flex; justify-content: space-between; align-items: center; margin-top: 8px; }
    .cc-toasts { position: fixed; right: 18px; bottom: 18px; z-index: 95; display: flex; flex-direction: column; gap: 8px; align-items: flex-end; pointer-events: none; }
    .cc-toast { pointer-events: auto; display: flex; gap: 10px; align-items: center; max-width: 420px; padding: 10px 14px; border-radius: 12px; font-size: 13px;
      background: color-mix(in srgb, var(--panel) 96%, transparent); border: 1px solid var(--border); box-shadow: 0 12px 30px rgba(0,0,0,.35);
      transform: translateY(12px); opacity: 0; transition: transform .3s cubic-bezier(.3,1.4,.5,1), opacity .25s; }
    .cc-toast.in { transform: none; opacity: 1; }
    .cc-toast img { width: 22px; height: 22px; border-radius: 6px; }
    .cc-toast.ok { border-color: rgba(34,197,94,.5); }
    .cc-toast.error { border-color: rgba(239,68,68,.6); }

    /* Todos */
    .todo-wrap { max-width: 900px; }
    .todo-add { display: flex; gap: 10px; }
    .todo-add input { flex: 1; padding: 11px 14px; border-radius: 12px; border: 1px solid var(--border); background: var(--bg); color: var(--text); font: inherit; font-size: 14px; }
    .todo-bar { display: flex; justify-content: space-between; align-items: center; margin: 12px 0 8px; }
    .todo-filter { display: inline-flex; padding: 3px; border-radius: 10px; background: var(--bg); border: 1px solid var(--border); gap: 2px; }
    .todo-filter button { border: 0; background: transparent; color: var(--muted); font: inherit; font-size: 12.5px; padding: 5px 12px; border-radius: 7px; cursor: pointer; }
    .todo-filter button span { margin-left: 5px; opacity: .75; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }
    .todo-filter button.on { background: var(--panel-2, var(--panel)); color: var(--text); font-weight: 650; }
    .todo-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
    .todo { display: flex; align-items: center; gap: 10px; padding: 10px 12px; border-radius: 12px; border: 1px solid var(--border); background: var(--panel-2, var(--panel));
      transition: opacity .2s, transform .2s, border-color .15s; animation: feedIn .3s ease-out; }
    .todo:hover { border-color: color-mix(in srgb, var(--accent) 45%, var(--border)); }
    .todo.dragging { opacity: .45; }
    .todo.leaving { opacity: 0; transform: translateX(20px); }
    .todo-grip { color: var(--muted); cursor: grab; font-size: 12px; letter-spacing: -2px; opacity: .5; }
    .todo-check { width: 22px; height: 22px; border-radius: 7px; border: 2px solid var(--border); background: transparent; color: #031525; font-weight: 900;
      cursor: pointer; flex: none; display: grid; place-items: center; font-size: 13px; transition: background .15s, border-color .15s; }
    .todo-check:hover { border-color: var(--accent); }
    .todo.done .todo-check { background: #22c55e; border-color: #22c55e; }
    .todo-text { flex: 1; font-size: 14px; line-height: 1.4; }
    .todo.done .todo-text { color: var(--muted); text-decoration: line-through; }
    .todo-edit { flex: 1; font: inherit; font-size: 14px; padding: 4px 8px; border-radius: 8px; border: 1px solid var(--accent); background: var(--bg); color: var(--text); }
    .todo-when { color: var(--muted); font-size: 11.5px; white-space: nowrap; }
    .todo-actions { display: flex; gap: 2px; opacity: 0; transition: opacity .15s; }
    .todo:hover .todo-actions { opacity: 1; }
    .todo-actions button { border: 0; background: transparent; color: var(--muted); cursor: pointer; font-size: 14px; padding: 3px 6px; border-radius: 7px; }
    .todo-actions button:hover { background: var(--bg); color: var(--text); }
    .todo-right { display: inline-flex; gap: 10px; align-items: center; flex-wrap: wrap; }
    .todo-tag { font-size: 11.5px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); white-space: nowrap; text-decoration: none; }
    .todo-tag.issue { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 45%, var(--border)); font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-weight: 700; }
    .todo-tag.issue:hover { background: color-mix(in srgb, var(--accent) 12%, transparent); }
    .todo-tag.next { border-style: dashed; }
    .todo-tag.err { color: #f87171; border-color: rgba(239,68,68,.5); cursor: help; }
    .todo-empty { color: var(--muted); padding: 22px; text-align: center; border: 1px dashed var(--border); border-radius: 12px; }

    /* Herald */
    .net-node.persona-herald .net-ring { stroke: #fb7185; }

    /* Documents */
    .doc-item { display: grid !important; grid-template-columns: 22px minmax(0, 1fr) auto; gap: 8px; align-items: center; text-align: left; }
    .doc-ic { font-size: 15px; }
    .doc-main { display: flex; flex-direction: column; min-width: 0; }
    .doc-main .dt { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .doc-issue { font: 600 11px ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--accent); }
    .doc-issue.big { font-size: 14px; }
    .doc-faces { display: inline-flex; flex: none; }
    .doc-faces img { width: var(--fs); height: var(--fs); border-radius: 50%; border: 2px solid var(--panel); background: var(--bg); margin-left: calc(var(--fs) * -0.35); }
    .doc-faces img:first-child { margin-left: 0; }
    .doc-folder { display: flex; align-items: center; gap: 7px; margin-top: 10px; padding: 8px 10px; border-radius: 10px; border: 1px dashed var(--border);
      background: transparent; color: var(--text-2); font: inherit; font-size: 13px; cursor: pointer; text-align: left; }
    .doc-folder .chev { transition: transform .2s; display: inline-block; }
    .doc-folder.open .chev { transform: rotate(90deg); }
    .doc-folder-body { display: flex; flex-direction: column; gap: 4px; padding-left: 10px; margin-top: 4px; border-left: 2px solid var(--border); }
    .doc-folder-body[hidden] { display: none; }
    .doc-byline { display: inline-flex; align-items: center; gap: 6px; }
    .doc-related { display: flex; flex-wrap: wrap; gap: 6px; margin: -4px 0 12px; }
    .doc-related[hidden] { display: none; }
    .doc-rel { border: 1px solid var(--border); background: var(--bg); color: var(--text-2); font: inherit; font-size: 12.5px; padding: 4px 10px; border-radius: 999px;
      cursor: pointer; text-decoration: none; }
    .doc-rel:hover { border-color: var(--accent); color: var(--accent); }
    code.doc-link { cursor: pointer; text-decoration: underline dotted; color: var(--accent); }
    a.issue-link { color: var(--accent); font-weight: 600; text-decoration: none; }
    a.issue-link:hover { text-decoration: underline; }
    .doc-hover { position: fixed; z-index: 70; width: 340px; padding: 14px; border-radius: 14px; border: 1px solid var(--border);
      background: color-mix(in srgb, var(--panel) 97%, transparent); box-shadow: 0 18px 50px rgba(0,0,0,.38); pointer-events: none;
      opacity: 0; transform: translateX(-6px); transition: opacity .18s, transform .18s; backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px); }
    .doc-hover.show { opacity: 1; transform: none; }
    .dh-head { display: flex; gap: 10px; align-items: center; }
    .dh-ic { font-size: 24px; }
    .dh-title { font-weight: 750; font-size: 14px; }
    .dh-meta { color: var(--muted); font-size: 11.5px; margin-top: 2px; }
    .dh-authors { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    .dh-author { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; }
    .dh-author img { width: 26px; height: 26px; border-radius: 50%; background: var(--bg); }
    .dh-author i { color: var(--muted); font-style: normal; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; }
    .dh-excerpt { margin-top: 10px; font-size: 12.5px; color: var(--text-2); line-height: 1.45; border-left: 3px solid color-mix(in srgb, var(--accent) 50%, transparent); padding-left: 8px; }
    .dh-explain { margin-top: 8px; font-size: 12px; color: var(--muted); line-height: 1.45; }
    .dh-rel { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 10px; }
    .dh-rel span { font-size: 11.5px; padding: 2px 8px; border-radius: 999px; border: 1px solid var(--border); color: var(--text-2); }

    /* Retro terminal */
    .crt { height: 100%; min-height: 300px; display: flex; flex-direction: column; border-radius: 14px; overflow: hidden;
      border: 1px solid color-mix(in srgb, var(--accent) 35%, #0b1220); background: #050a14;
      box-shadow: 0 0 0 4px color-mix(in srgb, var(--panel) 80%, #000), 0 0 40px color-mix(in srgb, var(--accent) 12%, transparent) inset; }
    .crt-bar { display: flex; align-items: center; gap: 6px; padding: 7px 10px; background: linear-gradient(180deg, #121a2b, #0b1220); border-bottom: 1px solid #1c2840; }
    .crt-bar i { width: 10px; height: 10px; border-radius: 50%; background: #334155; }
    .crt-bar i:nth-child(1) { background: #f87171; } .crt-bar i:nth-child(2) { background: #fbbf24; } .crt-bar i:nth-child(3) { background: #34d399; }
    .crt-title { flex: 1; text-align: center; font: 600 11.5px ui-monospace, SFMono-Regular, Menlo, monospace; color: #7dd3fc; opacity: .8; letter-spacing: .04em; }
    .crt-bar button { border: 0; background: transparent; cursor: pointer; font-size: 13px; opacity: .7; }
    .crt-bar button:hover { opacity: 1; }
    .crt-screen { position: relative; flex: 1; min-height: 0; overflow: auto; padding: 12px 14px 18px;
      font: 13px/1.55 "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace; color: #9be7ff;
      text-shadow: 0 0 6px rgba(56,189,248,.55), 0 0 1px rgba(186,230,253,.9);
      background: radial-gradient(ellipse 120% 90% at 50% 40%, #0a1a2e 0%, #050a14 70%); }
    .crt-screen::before { content: ""; position: sticky; display: block; top: 0; height: 0; pointer-events: none; }
    .crt::after { content: ""; pointer-events: none; position: absolute; }
    .crt-screen { background-image: repeating-linear-gradient(0deg, rgba(255,255,255,.028) 0 1px, transparent 1px 3px),
      radial-gradient(ellipse 120% 90% at 50% 40%, #0a1a2e 0%, #050a14 70%); }
    .crt-line { white-space: pre-wrap; word-break: break-word; }
    .crt-line.out { color: #64a8c4; text-shadow: none; font-size: 12px; }
    .crt-line.out.err { color: #fca5a5; }
    .crt-line.dim { color: #3d6b80; text-shadow: none; font-size: 12px; }
    .crt-prompt { color: #34d399; text-shadow: 0 0 6px rgba(52,211,153,.5); }
    .crt-line .crt-cmd.tool { color: #c4b5fd; text-shadow: 0 0 6px rgba(167,139,250,.45); }
    .crt-cursor { display: inline-block; width: .6em; height: 1.1em; vertical-align: -2px; background: #9be7ff; box-shadow: 0 0 8px #38bdf8; animation: crt-blink 1s steps(1) infinite; }
    @keyframes crt-blink { 50% { opacity: 0; } }
    .fx-off .crt-screen { text-shadow: none; background-image: none; background-color: #050a14; }
    [data-theme="light"] .crt { box-shadow: 0 0 0 4px #e2e8f0; }

    /* Maximised inspector */
    .dock-head-tools { position: absolute; top: 8px; right: 40px; display: flex; gap: 2px; z-index: 3; }
    .dock-head-tools button { border: 0; background: transparent; color: var(--muted); font-size: 16px; cursor: pointer; padding: 4px 8px; border-radius: 8px; }
    .dock-head-tools button:hover { color: var(--text); background: var(--panel-2); }
    .dock-panes { flex: 1; min-height: 0; display: flex; flex-direction: column; }
    .dock-max-tools { display: none; margin-left: auto; align-items: center; gap: 6px; padding-bottom: 6px; }
    .dock-max-tools select, .dock-max-tools button { font: inherit; font-size: 12px; border: 1px solid var(--border); background: var(--bg); color: var(--text-2);
      border-radius: 8px; padding: 4px 8px; cursor: pointer; }
    .dock-roster { display: none; }
    .net-wrap.drawer-max .net-side { width: 100%; padding: 10px; }
    .net-wrap.drawer-max .cam-ctl, .net-wrap.drawer-max .cam-hint, .net-wrap.drawer-max .net-reset-pos { opacity: 0; pointer-events: none; }
    .agent-dock.max { display: grid; grid-template-columns: 250px minmax(0, 1fr); grid-template-rows: auto auto minmax(0, 1fr); }
    .agent-dock.max .dock-roster { display: flex; flex-direction: column; gap: 2px; grid-row: 1 / -1; grid-column: 1; overflow: auto; padding: 12px 8px;
      border-right: 1px solid var(--border); background: color-mix(in srgb, var(--bg) 50%, transparent); }
    .agent-dock.max .dock-head, .agent-dock.max .dock-tabs, .agent-dock.max .dock-panes { grid-column: 2; }
    .agent-dock.max .dock-max-tools { display: flex; }
    .agent-dock.max .dock-tabs { align-items: flex-end; }
    .agent-dock.max .dock-panes { display: grid; grid-template-columns: 1fr; min-height: 0; }
    .agent-dock.max.split .dock-panes { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); }
    .agent-dock.max .dock-pane.second { display: block; border-left: 1px solid var(--border); }
    .agent-dock.max .dock-pane { font-size: var(--read-size, 15px); padding: 16px 22px; min-height: 0; }
    .agent-dock.max .dock-pane .think-list li, .agent-dock.max .dock-pane .think-ticker { font-size: var(--read-size, 15px); line-height: 1.7; max-width: 82ch; }
    .agent-dock.max .dock-pane .cmd-list li { font-size: calc(var(--read-size, 15px) - 1.5px); }
    .agent-dock.max .dock-pane .feed-msg { font-size: var(--read-size, 15px); }
    .agent-dock.max .dock-pane .crt-screen { font-size: calc(var(--read-size, 15px) - 1px); }
    .agent-dock.max .dock-pane[data-pane="term"] { padding: 12px; }
    .agent-dock.max .hero { padding: 16px 22px; grid-template-columns: 84px minmax(0, 1fr); }
    .agent-dock.max .hero-avatar, .agent-dock.max .hero-ring { width: 84px; height: 84px; }
    .agent-dock.max .hero-avatar img { width: 70px !important; height: 70px !important; inset: 7px !important; }
    .agent-dock.max .hero-name #hero-role { font-size: 22px; }
    .agent-dock.max .hero-task { font-size: 15px; }
    .dock-roster > * { flex: none; }
    .roster-title { font-size: 11.5px; font-weight: 750; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); padding: 2px 8px 8px; }
    .roster-lane { font-size: 11.5px; color: var(--accent); padding: 10px 8px 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-weight: 650; }
    .roster-item { display: flex; align-items: center; gap: 9px; padding: 6px 8px; border-radius: 10px; border: 1px solid transparent; background: transparent;
      color: var(--text-2); font: inherit; font-size: 13px; cursor: pointer; text-align: left; }
    .roster-item:hover { background: var(--panel-2); }
    .roster-item.on { background: color-mix(in srgb, var(--accent) 14%, transparent); border-color: color-mix(in srgb, var(--accent) 45%, transparent); color: var(--text); }
    .roster-item img { width: 28px; height: 28px; border-radius: 50%; background: var(--bg); flex: none; }
    .roster-name { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .roster-dot { width: 8px; height: 8px; border-radius: 50%; background: #475569; flex: none; }
    .roster-item.st-running .roster-dot { background: var(--accent); box-shadow: 0 0 8px var(--accent); }
    .roster-item.st-done .roster-dot { background: #22c55e; }
    .roster-item.st-error .roster-dot { background: #ef4444; }
    .roster-item.st-fallback .roster-dot { background: #f59e0b; }

    /* Orcha, the moderator */
    .net-mod .mod-halo { fill: var(--accent); opacity: .08; }
    .net-mod .mod-ring { fill: none; stroke: url(#mod-grad); stroke: var(--accent); stroke-width: 3.5; stroke-dasharray: 6 5; }
    .net-mod.speaking .mod-ring { stroke-dasharray: none; animation: none; }
    .net-mod .mod-ring { transform-box: fill-box; transform-origin: center; animation: netSpin 14s linear infinite; }
    .net-mod .mod-core { fill: #0b1a33; stroke: color-mix(in srgb, var(--accent) 50%, var(--border)); stroke-width: 1.5; }
    .net-mod .mod-waves path { fill: none; stroke: var(--accent); stroke-width: 2.2; stroke-linecap: round; }
    .net-mod .mod-mic circle { fill: var(--panel); stroke: var(--accent); stroke-width: 2; }
    .net-mod .mod-mic path { fill: none; stroke: var(--accent); stroke-width: 1.6; stroke-linecap: round; }
    .net-mod.muted .mod-mic circle { stroke: #64748b; } .net-mod.muted .mod-mic path { stroke: #64748b; }
    .net-mod.muted .mod-mic::after { content: ""; }
    .net-mod.muted image { opacity: .45; filter: grayscale(.8); }
    .net-mod.muted .mod-ring { stroke: #64748b; animation: none; }
    .net-mod .mod-bubble { transition: opacity .35s ease; pointer-events: none; }
    .net-mod .mod-bubble rect, .net-mod .mod-bubble path { fill: color-mix(in srgb, var(--panel) 94%, var(--accent) 6%); stroke: color-mix(in srgb, var(--accent) 60%, transparent); stroke-width: 1.3; }
    .net-mod .mod-bubble text { fill: var(--text); font-size: 12.5px; }
    .net-mod:hover .mod-halo { opacity: .25; }
    .fx-off .net-mod .mod-ring { animation: none; }
    .mod-state { font-size: 11.5px; padding: 1px 8px; border-radius: 999px; border: 1px solid var(--border); color: var(--muted); cursor: default; white-space: nowrap; }
    .mod-state.loading { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 50%, var(--border)); }
    .mod-state.ready { color: #22c55e; border-color: rgba(34,197,94,.5); }
    .mod-state.failed { color: #f87171; border-color: rgba(239,68,68,.5); cursor: pointer; }
    .mod-state.clickable { cursor: pointer; } .mod-state.idle { color: var(--accent); border-color: color-mix(in srgb, var(--accent) 50%, var(--border)); }
    .mod-state.clickable:hover { background: color-mix(in srgb, var(--accent) 12%, transparent); }
    #mod-voice { font: inherit; font-size: 12px; background: var(--bg); color: var(--text-2); border: 1px solid var(--border); border-radius: 6px; padding: 2px 4px; }

    /* task card + floating context icons */
    .net-bubble-head { fill: var(--accent); font-size: 12.5px; font-weight: 700; }
    .net-bubble.card rect { stroke: var(--accent); stroke-width: 1.6; filter: drop-shadow(0 4px 14px color-mix(in srgb, var(--accent) 30%, transparent)); }
    .net-act circle { fill: color-mix(in srgb, var(--panel) 90%, var(--accent) 10%); stroke: color-mix(in srgb, var(--accent) 55%, transparent); stroke-width: 1.2; }
    .net-act .act-main { font-size: 14.5px; text-anchor: middle; }
    .net-act .act-badge { font-size: 9.5px; text-anchor: middle; }
    .net-act { cursor: default; }
  </style>
</head>
<body>
  <header class="topbar">
    <div>
      <div class="brand"><img src="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+CiAgPGRlZnM+CiAgICA8bGluZWFyR3JhZGllbnQgaWQ9Im8tYmciIHgxPSIwIiB5MT0iMCIgeDI9IjEiIHkyPSIxIj4KICAgICAgPHN0b3Agb2Zmc2V0PSIwIiBzdG9wLWNvbG9yPSIjMGIxYTMzIi8+PHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjMGQzZjczIi8+CiAgICA8L2xpbmVhckdyYWRpZW50PgogICAgPHJhZGlhbEdyYWRpZW50IGlkPSJvLWdsb3ciIGN4PSIwLjUiIGN5PSIwLjUiIHI9IjAuNSI+CiAgICAgIDxzdG9wIG9mZnNldD0iMCIgc3RvcC1jb2xvcj0iIzdkZDNmYyIvPjxzdG9wIG9mZnNldD0iMC40NSIgc3RvcC1jb2xvcj0iIzA0YWRmZiIgc3RvcC1vcGFjaXR5PSIwLjY1Ii8+PHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjMDRhZGZmIiBzdG9wLW9wYWNpdHk9IjAiLz4KICAgIDwvcmFkaWFsR3JhZGllbnQ+CiAgPC9kZWZzPgogIDxyZWN0IHdpZHRoPSI2NCIgaGVpZ2h0PSI2NCIgcng9IjE1IiBmaWxsPSJ1cmwoI28tYmcpIi8+CiAgPHBhdGggZD0iTTYgNTIgUSAxNiA0NyAyNiA1MiBUIDQ2IDUyIFQgNjQgNTEiIGZpbGw9Im5vbmUiIHN0cm9rZT0iIzM4YmRmOCIgc3Ryb2tlLW9wYWNpdHk9Ii4zNSIgc3Ryb2tlLXdpZHRoPSIyIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KICA8IS0tIGJhdG9uOiB0aGUgZG9yc2FsIGZpbidzIHRpcCwgY29uZHVjdGluZyAtLT4KICA8cGF0aCBkPSJNMzYuNSAxNCBMNDkgNC41IiBzdHJva2U9IiNlMGYyZmUiIHN0cm9rZS13aWR0aD0iMi4yIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KICA8Y2lyY2xlIGN4PSI1MCIgY3k9IjQiIHI9IjYiIGZpbGw9InVybCgjby1nbG93KSIvPgogIDxjaXJjbGUgY3g9IjUwIiBjeT0iNCIgcj0iMS45IiBmaWxsPSIjZmZmZmZmIi8+CiAgPCEtLSBvcmNhIC0tPgogIDxwYXRoIGQ9Ik05IDQ2IEwzLjUgNDEuNSBMNyA0Ny41IEwzLjUgNTMgTDExIDQ5IFoiIGZpbGw9IiMwYTBkMTQiLz4KICA8cGF0aCBkPSJNMjkgMjkgTDM2LjUgMTMuNSBMNDAuNSAyOCBaIiBmaWxsPSIjMGEwZDE0Ii8+CiAgPHBhdGggZD0iTTEwIDQ3IEMgMTUgMzMsIDMxIDIzLjUsIDQ4IDI1IEMgNTQgMjUuNSwgNTguNSAyOC41LCA1NyAzMi41IEMgNTYgMzUsIDUyLjUgMzUuNSwgNDkgMzQuNSBDIDM5IDMyLjUsIDI5IDM2LCAyMC41IDQ1IEMgMTcuNSA0OC41LCAxMi41IDUwLCAxMCA0NyBaIiBmaWxsPSIjMGEwZDE0IiBzdHJva2U9IiMxZTNhNWYiIHN0cm9rZS13aWR0aD0iLjYiLz4KICA8cGF0aCBkPSJNMjAgNDQgQyAyOCAzNi41LCAzOSAzMy4yLCA1MC41IDM0LjQgQyA0NiAzNi41LCA0MCAzNy41LCAzNCAzOS41IEMgMjkgNDEsIDI0LjUgNDMuNSwgMjEuNSA0Ni41IFoiIGZpbGw9IiNmOGZhZmMiLz4KICA8ZWxsaXBzZSBjeD0iNDYuNSIgY3k9IjI4LjYiIHJ4PSIzLjYiIHJ5PSIxLjUiIHRyYW5zZm9ybT0icm90YXRlKC04IDQ2LjUgMjguNikiIGZpbGw9IiNmOGZhZmMiLz4KICA8cGF0aCBkPSJNMzMgMjkuNSBDIDM2IDI4LjIsIDM5IDI4LCA0MSAyOC42IiBmaWxsPSJub25lIiBzdHJva2U9IiM5NGEzYjgiIHN0cm9rZS1vcGFjaXR5PSIuNTUiIHN0cm9rZS13aWR0aD0iMS4xIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KPC9zdmc+" alt=""><span class="brand-name">Orcha</span><span class="brand-sub">UI</span></div>
      <div class="repo-line">
        <svg class="repo-icon" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
          <path d="M2 2.5A2.5 2.5 0 0 1 4.5 0h8.75a.75.75 0 0 1 .75.75v12.5a.75.75 0 0 1-.75.75h-2.5a.75.75 0 0 1 0-1.5h1.75v-2h-8a1 1 0 0 0-.71 1.71.75.75 0 0 1-1.06 1.06A2.49 2.49 0 0 1 2 11.5Zm10.5-1h-8a1 1 0 0 0-1 1v6.71A2.49 2.49 0 0 1 4.5 9h8ZM5 12.25a.25.25 0 0 1 .25-.25h3.5a.25.25 0 0 1 .25.25v3.25a.25.25 0 0 1-.4.2l-1.45-1.087a.25.25 0 0 0-.3 0L5.4 15.7a.25.25 0 0 1-.4-.2Z"/>
        </svg>
        <a id="repo-link" class="repo-name" data-i18n="loading.project">Loading project…</a>
        <span id="repo-vis" class="chip" hidden></span>
        <span id="run-state" class="badge state-idle">IDLE</span>
      </div>
      <div id="repo-desc" class="repo-desc"></div>
      <div class="repo-meta">
        <span id="project-path"></span>
        <span id="repo-branch"></span>
        <span id="team-row"></span>
      </div>
    </div>
    <div class="tb-right">
      <button id="brief-btn" class="orcha-btn ghost" type="button" data-brief-open>📣 <span data-i18n="orcha.brief">Brief team</span></button>
      <button id="cmd-btn" class="orcha-btn" type="button">⌘ <span data-i18n="orcha.commands">Commands</span> <kbd>⌘K</kbd></button>
      <span id="thinking-badge" class="badge">Thinking: medium</span>
      <span id="phase-badge" class="badge">Phase: –</span>
      <span id="runtime-badge" class="badge mono" hidden>⏱ 0:00</span>
      <button id="fun-btn" class="fx-switch" role="switch" aria-checked="true" data-i18n-title="fun.toggle"><span class="fx-track"><span class="fx-knob"></span></span><span class="fx-label" data-i18n="fun.label">Effects</span></button>
      <button id="thought-btn" class="fx-switch" role="switch" aria-checked="true" data-i18n-title="fx.thoughtsTip"><span class="fx-track"><span class="fx-knob"></span></span><span class="fx-label" data-i18n="fx.thoughts">Thoughts</span></button>
      <button id="gib-btn" class="fx-switch" role="switch" aria-checked="true" data-i18n-title="fx.gibTip"><span class="fx-track"><span class="fx-knob"></span></span><span class="fx-label" data-i18n="fx.gib">Voices</span></button>
      <button id="mod-btn" class="fx-switch" role="switch" aria-checked="true" data-i18n-title="fx.modTip"><span class="fx-track"><span class="fx-knob"></span></span><span class="fx-label" data-i18n="fx.mod">Moderator</span></button>
      <button id="sound-btn" class="icon-btn" data-i18n-title="sound.title">🔊</button>
      <button id="notify-btn" class="icon-btn" data-i18n-title="notify.title">🔔</button>
      <button id="theme-btn" class="icon-btn" data-i18n-title="theme.toggle"><span class="theme-icon">☀️</span></button>
      <select id="lang-select" class="lang-select" data-i18n-title="lang.toggle">
        <option value="en">EN</option>
        <option value="de">DE</option>
      </select>
      <span id="clock-badge" class="badge mono">--:--:--</span>
    </div>
  </header>

  <section class="overview">
    <div class="panel">
      <h3><span data-i18n="usage.title">Provider usage</span> <span class="mono" style="font-size:10.5px;letter-spacing:0;text-transform:none;" data-i18n="usage.windows">5h · week</span></h3>
      <div id="usage-list" class="usage-list"></div>
    </div>
    <div class="panel">
      <h3><span data-i18n="issues.title">GitHub issues</span> <span id="issues-source"></span></h3>
      <div id="issue-tabs" class="issue-tabs"></div>
      <ul id="issue-list" class="issue-list"><li class="gh-note" style="background:none" data-i18n="issues.loading">Loading issues…</li></ul>
    </div>
  </section>
  <div id="resume-banner" class="resume-banner"></div>

  <div class="panel">
    <div class="net-head">
      <div style="display:flex;align-items:center;gap:12px;">
        <h3 data-i18n="net.title">Agent network</h3>
        <span id="net-live" class="live-dot">IDLE</span>
        <span id="net-issue" style="font-size:12px;color:var(--muted);font-family:var(--mono);"></span>
        <button class="brk-btn" type="button" data-brief-open>📣 <span data-i18n="orcha.brief">Brief team</span></button>
        <div id="break-ctl" class="break-ctl">
          <button id="brk-break" class="brk-btn" hidden data-i18n="brk.break" data-i18n-title="brk.breakTip">☕ Break</button>
          <button id="brk-until" class="brk-btn" hidden data-i18n="brk.until" data-i18n-title="brk.untilTip">⏰ Break until…</button>
          <button id="brk-resume" class="brk-btn primary" hidden data-i18n="brk.resumeNow">▶ Resume now</button>
          <form id="brk-form" class="brk-form" hidden>
            <input id="brk-input" autocomplete="off" />
            <button type="button" class="brk-chip" data-v="30m">30m</button>
            <button type="button" class="brk-chip" data-v="1h">1h</button>
            <button type="button" class="brk-chip" data-v="3h">3h</button>
            <button type="submit" class="brk-btn primary" data-i18n="brk.go">Pause</button>
          </form>
          <span id="brk-note" class="brk-note"></span>
        </div>
      </div>
      <div class="net-legend">
        <span style="color:#04adff"><i style="background:#04adff"></i><span data-i18n="legend.assign">assign</span></span>
        <span style="color:#8f6ec5"><i style="background:#8f6ec5"></i><span data-i18n="legend.handoff">handoff</span></span>
        <span style="color:#22c55e"><i style="background:#22c55e"></i><span data-i18n="legend.approve">approve</span></span>
        <span style="color:#f59e0b"><i style="background:#f59e0b"></i><span data-i18n="legend.fallback">fallback</span></span>
        <span style="color:#ef4444"><i style="background:#ef4444"></i><span data-i18n="legend.reject">reject / error</span></span>
        <span style="color:#f73e9a"><i style="background:#f73e9a"></i><span data-i18n="legend.deliver">deliver</span></span>
        <span style="color:#fb7185"><i style="background:#fb7185"></i><span data-i18n="legend.brief">briefing</span></span>
      </div>
    </div>
    <div class="net-progress">
      <span id="progress-text" data-i18n="progress.waiting">Waiting for a run</span>
      <div class="bar-track"><div id="overall-bar-fill" class="bar-fill"></div></div>
      <span><span id="run-progress"></span> <a id="issue-link" target="_blank" rel="noopener"></a></span>
    </div>
    <div class="net-wrap">
      <div id="net-stage" class="net-stage"><div id="persona-legend" class="persona-legend" hidden></div></div>
      <button id="drawer-tab" class="drawer-tab" type="button" data-i18n="drawer.tab">◂ Agent inspector</button>
      <div id="net-side" class="net-side">
        <div id="net-feed" class="net-feed">
          <div class="feed-title" data-i18n="feed.title">Conversation</div>
          <div class="feed-hint" data-i18n="dock.hint">Click an agent to inspect it here.</div>
          <div id="net-feed-empty" style="color:var(--muted);font-size:12px;padding:4px;" data-i18n="feed.empty">Agent hand-offs will appear here.</div>
        </div>
        <div id="agent-dock" class="agent-dock" hidden>
          <aside id="dock-roster" class="dock-roster"></aside>
          <div class="dock-head">
            <div class="dock-head-tools"><button id="dock-poke" type="button" data-i18n-title="dock.pokeTip">👉</button><button id="dock-max" type="button" title="Maximise (F)">⤢</button></div>
            <button class="dock-close" id="dock-close" type="button" data-i18n-title="dock.close">×</button>
            <div class="dock-hero"></div>
          </div>
          <div class="dock-tabs" role="tablist">
            <button class="dock-tab active" data-pane="think" type="button"><span data-i18n="dock.think">Reasoning</span></button>
            <button class="dock-tab" data-pane="cmd" type="button"><span data-i18n="dock.cmd">Processes</span> <span class="view-count" id="dock-cmd-count">0</span></button>
            <button class="dock-tab" data-pane="convo" type="button"><span data-i18n="dock.convo">Conversations</span> <span class="view-count" id="dock-convo-count">0</span></button>
            <button class="dock-tab" data-pane="term" type="button">📟 <span data-i18n="dock.term">Terminal</span></button>
            <div class="dock-max-tools">
              <label class="muted" style="font-size:12px" data-i18n="dock.beside">Beside it:</label>
              <select id="dock-split"><option value="term" data-i18n="dock.term">Terminal</option><option value="convo" data-i18n="dock.convo">Conversations</option>
                <option value="cmd" data-i18n="dock.cmd">Processes</option><option value="think" data-i18n="dock.think">Reasoning</option><option value="none" data-i18n="dock.none">nothing</option></select>
              <button id="dock-font-dn" type="button" title="A−">A−</button><button id="dock-font-up" type="button" title="A+">A+</button>
              <button id="dock-copy" type="button" data-i18n-title="dock.copy">⧉</button><button id="dock-dl" type="button" data-i18n-title="dock.download">⤓ .md</button>
            </div>
          </div>
          <div class="dock-panes">
          <div class="dock-pane active" data-pane="think"></div>
          <div class="dock-pane" data-pane="cmd"></div>
          <div class="dock-pane" data-pane="convo"><div id="dock-convo" class="dock-convo"></div></div>
          <div class="dock-pane" data-pane="term"><div class="crt"><div class="crt-bar"><i></i><i></i><i></i><span class="crt-title">orcha · tty</span><button id="crt-sound" type="button">🔊</button></div>
            <div id="crt-screen" class="crt-screen"></div></div></div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div class="panel">
    <div class="workspace-header">
      <div class="btn-group" role="tablist">
        <button class="view-btn active" data-view="docs"><span data-i18n="ws.docs">Team documents</span> <span id="badge-docs" class="view-count">0</span></button>
        <button class="view-btn" data-view="todos"><span data-i18n="ws.todos">Todos</span> <span id="badge-todos" class="view-count">0</span></button>
      </div>
      <div class="ws-hint" data-i18n-html="ws.hint"></div>
    </div>

    <div id="view-inspector" class="view-pane" hidden>
      <div id="hero" class="hero empty" data-i18n="hero.none">No agent yet: agents appear in the network once a run starts.</div>
      <div class="insp-grid">
        <div class="subbox">
          <div class="subbox-title">
            <span data-i18n="think.title">Reasoning</span>
            <span class="muted" id="think-hint">click to expand</span>
          </div>
          <div id="think" class="think">
            <button class="think-head" id="think-head" type="button">
              <span class="think-orb"></span>
              <span class="think-label" id="think-label">Waiting for reasoning</span>
              <span class="think-meta" id="think-meta"></span>
              <span class="think-chev">▾</span>
            </button>
            <div class="think-ticker" id="think-ticker" data-i18n-empty="think.empty"></div>
            <div class="think-body"><ol class="think-list" id="think-list"></ol></div>
          </div>
        </div>
        <div class="subbox">
          <div class="subbox-title">
            <span data-i18n="cmd.title">Commands &amp; tool calls</span>
            <span class="muted" id="cmd-count">0</span>
          </div>
          <ul id="cmd-list" class="cmd-list"></ul>
        </div>
      </div>
    </div>

    <div id="view-todos" class="view-pane">
      <div class="todo-wrap">
        <form id="todo-form" class="todo-add"><input id="todo-input" autocomplete="off" data-i18n-ph="todo.ph" placeholder="Add a todo — Enter to save">
          <button class="cc-btn primary" type="submit" data-i18n="todo.add">Add</button></form>
        <div class="todo-bar">
          <div class="todo-filter"><button type="button" data-f="open"><b data-i18n="todo.open">Open</b><span>0</span></button>
            <button type="button" data-f="done"><b data-i18n="todo.done">Done</b><span>0</span></button>
            <button type="button" data-f="all"><b data-i18n="todo.all">All</b><span>0</span></button></div>
          <span class="todo-right">
            <button id="todo-auto" class="fx-switch" role="switch" aria-checked="true" type="button" data-i18n-title="todo.autoTip"><span class="fx-track"><span class="fx-knob"></span></span><span class="fx-label" data-i18n="todo.auto">Team works on my todos</span></button>
            <button id="todo-work" class="cc-btn primary" type="button" data-i18n="todo.work">▶ Work on them now</button>
            <button id="todo-clear" class="cc-chip" type="button" data-i18n="todo.clear">Clear finished</button>
          </span>
        </div>
        <ul id="todo-list" class="todo-list"></ul>
      </div>
    </div>

    <div id="view-docs" class="view-pane active">
      <div class="docs-grid">
        <nav id="doc-nav" class="doc-nav"></nav>
        <article>
          <div class="doc-head">
            <div><div class="title" id="doc-title" data-i18n="docs.noneTitle">No documents yet</div><div class="meta" id="doc-meta"></div></div>
            <div class="doc-actions">
              <button class="icon-btn" id="doc-archive" type="button">🗄️</button>
              <button class="icon-btn" id="doc-raw" type="button" data-i18n="docs.raw">Raw</button>
              <button class="icon-btn" id="doc-copy" type="button" data-i18n="docs.copy">Copy</button>
              <button class="icon-btn" id="doc-download" type="button" data-i18n="docs.download">Download</button>
            </div>
          </div>
          <div id="doc-related" class="doc-related" hidden></div>
          <div id="doc-content" class="md-view" data-i18n="docs.placeholder">Backlog rankings, negotiations, contracts and consensus reviews appear here.</div>
        </article>
      </div>
    </div>
  </div>

  <div id="cmd-center" class="cc" hidden></div>
  <div id="brief-pop" class="brief-pop" hidden></div>
  <div id="cc-toasts" class="cc-toasts"></div>
  <div id="doc-hover" class="doc-hover"></div>

  <footer>
    <span>
      <span data-i18n="footer.avatars">Avatars:</span>
      <select id="avatar-style">
        <option value="notionists-animated" data-i18n="footer.animated">Notionists (animated)</option>
        <option value="notionists">Notionists</option>
        <option value="lorelei">Lorelei</option>
        <option value="thumbs">Thumbs</option>
        <option value="initials" data-i18n="footer.initials">Initials (offline)</option>
      </select>
      · <span data-i18n-html="footer.credit"></span>
    </span>
    <span><span data-i18n="footer.modVoice">Moderator voice</span> <select id="mod-voice"></select> <span id="mod-voice-state" class="mod-state"></span> ·
      <span data-i18n="footer.volume">Volume</span> <input id="volume" type="range" min="0" max="1" step="0.05" /> · <span class="mono" id="version-label"></span></span>
  </footer>

  <script>
    const PAGE_VERSION = "__DASHBOARD_VERSION__";
    const params = new URLSearchParams(window.location.search);
    const projectParam = params.get("project");
    const projQS = projectParam ? `project=${encodeURIComponent(projectParam)}` : "";

    /* ---------- small utilities ---------- */
    function escapeHtml(str) {
      return String(str ?? "")
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }
    function fmtK(n) { n = Number(n || 0); return n >= 1000 ? (n / 1000).toFixed(1) + "k" : String(n); }
    function fmtDur(sec) {
      sec = Math.max(0, Math.round(Number(sec || 0)));
      const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
      return h ? `${h}h ${String(m).padStart(2, "0")}m` : (m ? `${m}m ${String(s).padStart(2, "0")}s` : `${s}s`);
    }
    function fmtClock(ts) { return new Date(Number(ts || 0) * 1000).toLocaleTimeString([], { hour12: false }); }
    function relTime(epochSec) {
      const d = Date.now() / 1000 - Number(epochSec || 0);
      if (d < 60) return t("time.now");
      if (d < 3600) return t("time.m", { n: Math.floor(d / 60) });
      if (d < 86400) return t("time.h", { n: Math.floor(d / 3600) });
      return t("time.d", { n: Math.floor(d / 86400) });
    }
    function parseIso(s) {  // "2026-12-01T16:53:05+0100" -> Date
      if (!s) return null;
      const d = new Date(String(s).replace(/([+-]\d{2})(\d{2})$/, "$1:$2"));
      return isNaN(d) ? null : d;
    }
    function hashSeed(str) {
      let h = 2166136261;
      const s = String(str || "agent");
      for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
      return h >>> 0;
    }
    function store(key, value) {
      try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); } catch (_) { return null; }
      return value;
    }

    /* ---------- avatars (DiceBear, with an offline initials fallback) ---------- */
    let avatarStyle = store("acp.avatarStyle") || params.get("avatars") || "notionists-animated";
    let avatarOffline = false;
    const dice = { lib: null, state: "idle", cache: new Map() };  // DiceBear Notionists drawn in the browser
    const AVATAR_BG = ["b6e3f4", "c0aede", "d1d4f9", "ffd5dc", "ffdfbf", "c4f1d9"];
    const INITIAL_PALETTES = [["#0ea5e9", "#6366f1"], ["#8b5cf6", "#ec4899"], ["#10b981", "#0ea5e9"],
                              ["#f59e0b", "#ef4444"], ["#14b8a6", "#8b5cf6"], ["#f43f5e", "#f59e0b"]];
    function personName(role) {
      const parts = String(role || "").trim().split(/\s+/);
      return parts.length > 1 ? parts.slice(1).join(" ") : (parts[0] || "Agent");
    }
    function avatarStyleKey() {
      if (avatarStyle.startsWith("notionists") && dice.lib) return avatarStyle + ":local";  // drawn here: never rate-limited
      return avatarOffline ? "initials" : avatarStyle;
    }
    const isNotionists = () => avatarStyle.startsWith("notionists");
    function initialsAvatar(seed) {
      const [c1, c2] = INITIAL_PALETTES[hashSeed(seed) % INITIAL_PALETTES.length];
      const letter = escapeHtml(personName(seed).charAt(0).toUpperCase() || "A");
      const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">` +
        `<stop offset="0" stop-color="${c1}"/><stop offset="1" stop-color="${c2}"/></linearGradient></defs>` +
        `<rect width="64" height="64" fill="url(#g)"/><text x="32" y="42" text-anchor="middle" font-family="Inter,Segoe UI,Helvetica,sans-serif" ` +
        `font-size="28" font-weight="700" fill="rgba(255,255,255,0.95)">${letter}</text></svg>`;
      return "data:image/svg+xml;charset=utf-8," + encodeURIComponent(svg);
    }
    function avatarUrl(seed) {
      if (isNotionists() && dice.state === "idle") diceLoad();
      if (isNotionists() && dice.lib) { try { return diceUri(seed, {}); } catch (_) {} }
      if (isNotionists() && dice.state === "loading") return initialsAvatar(seed);  // a second later: the real face
      if (avatarStyleKey() === "initials") return initialsAvatar(seed);
      const bg = AVATAR_BG[hashSeed(seed) % AVATAR_BG.length];
      const style = avatarStyle === "notionists-animated" ? "notionists" : avatarStyle;
      return `https://api.dicebear.com/9.x/${encodeURIComponent(style)}/svg?seed=${encodeURIComponent(seed)}&backgroundColor=${bg}`;
    }
    /* Animated Notionists: the same seed with another mouth / brows / hand gesture is the same character, so a few
       extra frames from DiceBear make it talk while it works, wave when done and point when it hands work over. */
    /* Frames are drawn in the browser by DiceBear's own Notionists package (one download, no request per frame,
       no rate limits); if that cannot load, the DiceBear web API draws them. */
    function diceLoad() {
      if (dice.state !== "idle") return;
      dice.state = "loading";
      Promise.all([import("https://cdn.jsdelivr.net/npm/@dicebear/core@9/+esm"), import("https://cdn.jsdelivr.net/npm/@dicebear/notionists@9/+esm")])
        .then(([core, style]) => {
          dice.lib = { createAvatar: core.createAvatar, style };
          dice.state = "ready";
          avatarOffline = false;
          for (const n of net.nodes.values()) { n.frames = null; n.seed = null; }  // redraw every face locally
          if (ui.data) render(ui.data);
        })
        .catch(err => {
          dice.state = "failed"; console.warn("DiceBear (local frames):", err);
          for (const n of net.nodes.values()) n.seed = null;
          if (ui.data) render(ui.data);
        });
    }
    function diceUri(seed, opts) {
      const key = seed + "|" + JSON.stringify(opts);
      let uri = dice.cache.get(key);
      if (!uri) {
        const bg = AVATAR_BG[hashSeed(seed) % AVATAR_BG.length];
        uri = dice.lib.createAvatar(dice.lib.style, { seed, backgroundColor: [bg], ...opts }).toDataUri();
        if (dice.cache.size > 900) dice.cache.clear();
        dice.cache.set(key, uri);
      }
      return uri;
    }
    function avatarFrames(seed) {
      if (!avatarStyleKey().startsWith("notionists-animated")) return null;
      const h = hashSeed(seed);
      const v = n => "variant" + String(n).padStart(2, "0");
      diceLoad();
      if (dice.lib) {
        try {
          const gest = g => diceUri(seed, { gesture: [g], gestureProbability: 100 });
          return {
            base: diceUri(seed, {}), local: true,
            talk: [diceUri(seed, { lips: [v((h % 30) + 1)] }), diceUri(seed, { lips: [v(((h + 11) % 30) + 1)] }), diceUri(seed, { lips: [v(((h + 23) % 30) + 1)] })],
            brows: diceUri(seed, { brows: [v(((h + 5) % 13) + 1)] }),
            wave: gest("waveLongArm"), point: gest("pointLongArm"), ok: gest("okLongArm"), phone: gest("handPhone"),
          };
        } catch (err) { console.warn("DiceBear frame:", err); }
      }
      const base = avatarUrl(seed);
      const gest = g => `${base}&gesture=${g}&gestureProbability=100`;
      return {
        base,
        talk: [`${base}&lips=${v((h % 30) + 1)}`, `${base}&lips=${v(((h + 11) % 30) + 1)}`, `${base}&lips=${v(((h + 23) % 30) + 1)}`],
        brows: `${base}&brows=${v(((h + 5) % 13) + 1)}`,
        wave: gest("waveLongArm"), point: gest("pointLongArm"), ok: gest("okLongArm"), phone: gest("handPhone"),
      };
    }
    function setAvatar(el, seed, isSvgImage) {
      const apply = url => isSvgImage ? el.setAttribute("href", url) : (el.src = url);
      const url = avatarUrl(seed);
      if (url.startsWith("http")) {
        el.addEventListener("error", () => { apply(initialsAvatar(seed)); }, { once: true });  // just this one face
      }
      apply(url);
    }

    /* ---------- shared UI state ---------- */
    const ui = {
      data: null,
      selected: null,
      follow: (store("acp.follow") ?? "1") === "1",
      view: "docs",
      selectedDoc: null,
      docLoadedAt: 0,
      docContent: "",
      notify: store("acp.notify") === "1",
      lastState: null,
      seenPrs: null,
      issueTab: null,
      agentStatus: null,
    };

    /* =====================================================================
       Sound: small synthesized cues (Web Audio, no files). Subtle by design:
       soft sine/triangle tones through a low-pass filter and a short echo.
       ===================================================================== */
    const sound = {
      ctx: null, master: null,
      enabled: (store("acp.sound") ?? "1") === "1",
      volume: Number(store("acp.volume") ?? "0.85"),
      last: {},
      sleeping: false,
      unlockTries: 0,
      idleT: null,
    };

    function createAudioContext() {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return null;
      const ctx = new Ctx();
      const master = ctx.createGain();
      const lp = ctx.createBiquadFilter();
      lp.type = "lowpass";
      lp.frequency.value = 4600;
      const delay = ctx.createDelay();
      delay.delayTime.value = 0.16;
      const fb = ctx.createGain();
      fb.gain.value = 0.2;
      const wet = ctx.createGain();
      wet.gain.value = 0.16;
      master.connect(lp);
      lp.connect(ctx.destination);
      lp.connect(delay);
      delay.connect(fb);
      delay.connect(wet);
      wet.connect(ctx.destination);
      sound.ctx = ctx;
      sound.master = master;
      sound.sleeping = false;
      return ctx;
    }

    function buildAudio() {
      try { if (sound.ctx) sound.ctx.close().catch(() => {}); } catch (_) {}
      return createAudioContext();
    }

    /* Safari has an extra "interrupted" state and is picky about resuming without a click, so: never auto-suspend
       there, always wait for a resume instead of dropping the sound, and rebuild the context on the next click
       when it is stuck. */
    const IS_SAFARI = /^((?!chrome|chromium|android|crios|fxios|edg).)*safari/i.test(navigator.userAgent);
    function unlockAudio() {
      if (!sound.enabled) return;
      try {
        let ctx = sound.ctx;
        if (!ctx || ctx.state === "closed" || sound.stuck) { ctx = buildAudio(); sound.stuck = false; }
        if (!ctx) return;
        if (ctx.state !== "running") ctx.resume().catch(() => {});
        // a silent 1-sample buffer inside the gesture unlocks WebKit/Safari for good
        const src = ctx.createBufferSource();
        src.buffer = ctx.createBuffer(1, 1, 22050);
        src.connect(ctx.destination);
        src.start(0);
        sound.sleeping = false;
      } catch (_) {}
    }

    function audioCtx() {
      if (!sound.enabled) return null;
      if (!sound.ctx || sound.ctx.state === "closed") {
        if (sound.hadGesture) return createAudioContext();
        return null;
      }
      return sound.ctx;
    }
    /* Resolves with a running context (or null): sounds wait for a resume instead of being lost. */
    function audioReady() {
      const ctx = audioCtx();
      if (!ctx) return Promise.resolve(null);
      if (ctx.state === "running") return Promise.resolve(ctx);
      return new Promise(resolve => {
        let done = false;
        const finish = ok => { if (done) return; done = true; if (!ok) sound.stuck = true; resolve(ok && ctx.state === "running" ? ctx : null); };
        ctx.resume().then(() => finish(true)).catch(() => finish(false));
        setTimeout(() => finish(ctx.state === "running"), 900);
      });
    }
    function withAudio(fn) {
      const ctx = sound.ctx;
      if (ctx && ctx.state === "running") { try { fn(ctx); } catch (_) {} return; }
      audioReady().then(c => { if (c) { try { fn(c); } catch (_) {} } });
    }
    document.addEventListener("visibilitychange", () => { if (!document.hidden && sound.ctx && sound.ctx.state !== "running" && sound.hadGesture) sound.ctx.resume().catch(() => {}); });
    window.addEventListener("focus", () => { if (sound.ctx && sound.ctx.state !== "running" && sound.hadGesture) sound.ctx.resume().catch(() => {}); });

    const SOUND_BOOST = 3.6;

    function scaledGain(rawGain) {
      const vol = Math.max(0, Math.min(1, Number(sound.volume ?? 0.85)));
      return Math.max(0.0005, Math.min(0.9, rawGain * vol * SOUND_BOOST));
    }

    function noise({ at = 0, dur = 0.25, gain = 0.04, from = 800, to = 3000, q = 0.8 } = {}) {
      const ctx = audioCtx();
      if (!ctx || ctx.state !== "running" || !sound.master) return;
      const t0 = ctx.currentTime + at;
      const len = Math.max(1, Math.floor(ctx.sampleRate * dur));
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const d = buf.getChannelData(0);
      for (let i = 0; i < len; i++) d[i] = Math.random() * 2 - 1;
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const bp = ctx.createBiquadFilter();
      bp.type = "bandpass";
      bp.Q.value = q;
      bp.frequency.setValueAtTime(from, t0);
      bp.frequency.exponentialRampToValueAtTime(Math.max(20, to), t0 + dur);
      const g = ctx.createGain();
      const peak = scaledGain(gain);
      g.gain.setValueAtTime(0.0005, t0);
      g.gain.exponentialRampToValueAtTime(peak, t0 + Math.max(0.005, dur * 0.25));
      g.gain.exponentialRampToValueAtTime(0.0005, t0 + dur);
      src.connect(bp);
      bp.connect(g);
      g.connect(sound.master);
      src.start(t0);
      src.stop(t0 + dur + 0.02);
    }

    function tone(freq, { at = 0, dur = 0.14, type = "sine", gain = 0.06, slide = null, attack = 0.006 } = {}) {
      const ctx = audioCtx();
      if (!ctx || ctx.state !== "running" || !sound.master) return;
      const t0 = ctx.currentTime + at;
      const osc = ctx.createOscillator();
      const g = ctx.createGain();
      osc.type = type;
      osc.frequency.setValueAtTime(freq, t0);
      if (slide) osc.frequency.exponentialRampToValueAtTime(Math.max(20, slide), t0 + dur);
      const peak = scaledGain(gain);
      g.gain.setValueAtTime(0.0005, t0);
      g.gain.exponentialRampToValueAtTime(peak, t0 + Math.max(0.003, attack));
      g.gain.exponentialRampToValueAtTime(0.0005, t0 + dur);
      osc.connect(g);
      g.connect(sound.master);
      osc.start(t0);
      osc.stop(t0 + dur + 0.05);
    }

    const SFX = {
      send: () => tone(620, { dur: 0.11, slide: 930, gain: 0.045 }),
      receive: () => { tone(1245, { dur: 0.09, gain: 0.04 }); tone(1661, { at: 0.055, dur: 0.16, gain: 0.035 }); },
      agentDone: () => { tone(784, { dur: 0.2, gain: 0.055 }); tone(1175, { at: 0.09, dur: 0.32, gain: 0.045 }); },
      agentError: () => { tone(392, { dur: 0.26, slide: 294, type: "triangle", gain: 0.06 }); },
      runFinished: () => [523.25, 659.25, 783.99, 1046.5].forEach((f, i) => tone(f, { at: i * 0.085, dur: 0.6, gain: 0.045 })),
      runFailed: () => [440, 349.23].forEach((f, i) => tone(f, { at: i * 0.16, dur: 0.42, type: "triangle", gain: 0.055 })),
      pr: () => [880, 1108.73, 1318.51, 1760].forEach((f, i) => tone(f, { at: i * 0.06, dur: 0.38, type: "triangle", gain: 0.04 })),
      click: () => tone(1500, { dur: 0.04, gain: 0.03 }),
      tap: () => { tone(1600, { dur: 0.035, gain: 0.025 }); tone(900, { at: 0.015, dur: 0.055, gain: 0.02 }); },
      hover: () => tone(2100, { dur: 0.03, gain: 0.012 }),
      select: () => { tone(988, { dur: 0.07, gain: 0.035 }); tone(1480, { at: 0.05, dur: 0.12, gain: 0.03 }); },
      toggleOn: () => { tone(660, { dur: 0.07, gain: 0.035 }); tone(990, { at: 0.06, dur: 0.12, gain: 0.03 }); },
      toggleOff: () => { tone(990, { dur: 0.07, gain: 0.035 }); tone(660, { at: 0.06, dur: 0.12, gain: 0.03 }); },
      fold: () => { noise({ dur: 0.32, from: 3200, to: 500, gain: 0.045 }); tone(520, { at: 0.2, dur: 0.12, gain: 0.025 }); },
      unfold: () => { noise({ dur: 0.32, from: 500, to: 3200, gain: 0.045 }); tone(780, { at: 0.2, dur: 0.14, gain: 0.025 }); },
      laneDone: () => [587.33, 739.99, 880, 1174.66].forEach((f, i) => tone(f, { at: i * 0.07, dur: 0.45, type: "triangle", gain: 0.035 })),
      roundStart: () => [392, 523.25, 659.25, 783.99].forEach((f, i) => tone(f, { at: i * 0.09, dur: 0.3, gain: 0.038, slide: f * 1.01 })),
      horizonClear: () => { [523.25, 659.25, 783.99, 1046.5, 1318.51].forEach((f, i) => tone(f, { at: i * 0.11, dur: 0.9, type: "triangle", gain: 0.038 })); noise({ at: 0.5, dur: 0.6, from: 2000, to: 6000, gain: 0.02, q: 0.4 }); },
      waiting: () => { tone(196, { dur: 1.4, gain: 0.045 }); tone(294, { at: 0.02, dur: 1.2, gain: 0.025 }); },
      probe: () => tone(1320, { dur: 0.05, gain: 0.025, slide: 1760 }),
      // mechanical keyboard: a short filtered click with a random pitch, and a deeper "thock" for Enter
      key: () => { const f = 2600 + Math.random() * 2200; noise({ dur: 0.022 + Math.random() * 0.012, from: f, to: f * 0.6, gain: 0.03, q: 1.8 }); },
      keyEnter: () => { noise({ dur: 0.06, from: 1100, to: 380, gain: 0.055, q: 1.1 }); tone(150, { dur: 0.05, gain: 0.02, type: "triangle" }); },
    };

    const SFX_GAP = { send: 280, receive: 280, click: 60, tap: 50, hover: 90, probe: 120, key: 26, keyEnter: 120 };

    function triggerSfx(name) {
      try { SFX[name] && SFX[name](); } catch (_) {}
      audioIdleTimer();
    }

    function playSound(name) {
      if (!sound.enabled) return;
      const now = performance.now();
      if (now - (sound.last[name] || 0) < (SFX_GAP[name] ?? 400)) return;
      sound.last[name] = now;
      withAudio(() => triggerSfx(name));
    }

    /* Chrome/Firefox: suspend after a long quiet stretch to save CPU (resuming is reliable there).
       Safari: never — resuming without a click is unreliable and was what made sounds drop out. */
    function audioIdleTimer() {
      clearTimeout(sound.idleT);
      if (IS_SAFARI) return;
      sound.idleT = setTimeout(() => {
        let speaking = false;
        try { speaking = !!mod.speaking; } catch (_) {}
        if (sound.ctx && sound.ctx.state === "running" && !speaking) {
          sound.sleeping = true;
          sound.ctx.suspend().catch(() => {});
        }
      }, 45000);
    }

    ["pointerdown", "mousedown", "pointerup", "click", "touchend", "keydown"].forEach(ev =>
      document.addEventListener(ev, () => {
        sound.hadGesture = true;
        unlockAudio();
      }, { capture: true, passive: true }));

    /* =====================================================================
       i18n: every interface string lives here (English + German).
       Agent output (messages, tasks, documents) is shown as the agents wrote it.
       ===================================================================== */
    const I18N = {
      en: {
        "lang.name": "English",
        "theme.toggle": "Switch between light and dark mode",
        "lang.toggle": "Interface language",
        "sound.title": "Sounds (subtle cues for messages, finished agents and runs) · M",
        "notify.title": "Desktop notifications when a run ends or a PR opens",
        "loading.project": "Loading project…",
        "badge.thinking": "Thinking: {v}",
        "badge.phase": "Phase: {v}",
        "repo.private": "Private", "repo.public": "Public", "repo.team": "team", "repo.open": "Open on GitHub",
        "state.RUNNING": "Running", "state.FINISHED": "Finished", "state.ABORTED_ERROR": "Failed",
        "state.INTERRUPTED": "Interrupted", "state.CANCELLED": "Cancelled", "state.PAUSED_QUOTA": "Paused (quota)", "state.IDLE": "Idle", "state.ON_BREAK": "On break",
        "brk.break": "☕ Break", "brk.until": "⏰ Break until…", "brk.resumeNow": "▶ Resume now",
        "brk.breakTip": "Finish the current step, save everything and pause (like /break)",
        "brk.untilTip": "Pause and continue automatically at a time or after a duration (like /break-and-wait)",
        "brk.go": "Pause", "brk.placeholder": "21:00 · 2h · 90m", "brk.bad": "Use 21:00, 2h, 90m or 1h30m",
        "brk.requested": "☕ Break requested — the team finishes its current step…",
        "brk.waiting": "☕ <b>Team on break</b> · continues at <b>{at}</b> (in {left}) · {done}/{total} issues done · next <code>#{next}</code>",
        "brk.idle": "☕ <b>Team on break</b> · {done}/{total} issues done · next <code>#{next}</code> · type <code>/resume</code> in Zed to continue",
        "brk.scheduled": "☕ <b>Team on break</b> until <b>{at}</b> · {done}/{total} issues done · type <code>/resume</code> in Zed to wait for it (or <code>/resume now</code>)",
        "brk.edit": "You can edit the server and dashboard files now — they reload themselves.",
        "phase.waiting": "Waiting", "phase.0": "Recruiting team", "phase.1": "Context & quota", "phase.2": "Scanning & ranking backlog",
        "phase.3": "Negotiating contract", "phase.4": "Workers executing", "phase.5": "Consensus review", "phase.6": "Publishing to GitHub",
        "usage.title": "Provider usage", "usage.windows": "5h · week", "usage.5h": "5h", "usage.week": "week",
        "issues.title": "GitHub issues", "issues.loading": "Loading issues…", "issues.prs": "Agent PRs", "issues.nothing": "Nothing here.",
        "issues.more": "… and {n} more", "issues.board": "board", "issues.link": "issues", "issues.draft": "draft",
        "issues.noRemote": "No <code>origin</code> remote.", "issues.notGithub": "The <code>origin</code> remote is not on GitHub.",
        "issues.ghMissing": "Install the GitHub CLI and run <code>gh auth login</code>.",
        "issues.ghError": "The GitHub CLI could not read this repository (check <code>gh auth status</code>).",
        "issues.failed": "Could not load issues.",
        "issues.noBoard": "No readable project board: run `gh auth refresh -s project` if your issues live on a board.",
        "hb.alive": "agent · {ago} ago", "hb.stale": "stale · {ago}", "hb.pr": "PR open",
        "fun.toggle": "Entertaining effects: animations, arms & legs, coffee break & stats copier (A)", "fun.label": "Effects", "usage.freeReq": "Free requests today", "usage.left": "{n} left", "usage.localCalls": "{n} mini task(s) today", "sum.agents": "{n} agents", "sum.shelf": "✓ Finished · {n}", "sum.hint": "Click an issue to unfold its agents and hand-offs", "sum.expand": "Click to unfold", "sum.collapse": "▴ fold", "dock.hint": "Click an agent to inspect it here.", "dock.close": "Back to the whole conversation (Esc)", "dock.think": "Reasoning", "dock.cmd": "Processes", "dock.convo": "Conversations", "dock.to": "to", "dock.from": "from", "dock.noConvo": "This agent has not talked to anyone yet.", "footer.animated": "Notionists (animated)", "move.reset": "⟲ Reset positions", "move.resetTip": "Put every agent you moved back in its place", "fx.thoughts": "Thoughts", "fx.thoughtsTip": "Little thought bubbles (written by a tiny local model)", "horizon.name": "Horizon", "horizon.sub": "next round", "horizon.round": "after round {n}", "sum.v.approved": "approved · PR", "sum.v.groomed": "rewritten", "sum.v.needs_revision": "needs revision", "sum.v.aborted_error": "failed", "sum.v.cancelled": "cancelled", "sum.v.interrupted": "interrupted", "usage.noData": "provider reports no limits", "usage.calls": "{n} call(s) in 5h", "usage.resets": "resets {at}", "usage.blocked": "limit reached · retry {at}", "fun.pausedTitle": "Team is on a break", "fun.breakroom": "Break room",
        "fun.copier": "Stats printer", "fun.until": "until {at}", "fun.openEnded": "open-ended break", "fun.soon": "brewing…",
        "fun.printing": "printing {n}/{total}", "fun.printed": "all printed ✓", "fun.statsTitle": "Team statistics",
        "net.title": "Agent network", "net.live": "Live", "net.waiting": "Waiting for the next run…",
        "legend.assign": "assign", "legend.handoff": "handoff", "legend.approve": "approve", "legend.fallback": "fallback",
        "legend.reject": "reject / error", "legend.deliver": "deliver",
        "feed.title": "Conversation", "feed.empty": "Agent hand-offs will appear here.", "feed.inspect": "Inspect {name}",
        "feed.issue": "Issue {n}", "hub.name": "Orchestrator",
        "progress.waiting": "Waiting for a run", "progress.issue": "Issue {issue} · {done}/{total} agents done ({pct}%)",
        "progress.lanes": "{n} issues in parallel · {done}/{total} agents done ({pct}%)",
        "lane.providers": "works: {provider} · reviews: {reviewer}", "hero.lane": "#{n}",
        "progress.run": "Run: {done}/{total} issues ·", "progress.openIssue": "Open issue #{n} ↗",
        "resume.text": "<strong>Run {id} is {state}</strong> · {strategy} · {done}/{total} issues done · next <code>#{next}</code>{saved} · type <code>/resume</code> in Zed to continue",
        "resume.saved": " ({done}/{total} subtasks saved)",
        "ws.inspector": "Live agent inspector", "ws.docs": "Team documents",
        "ws.hint": "Click an agent in the network to inspect it · <kbd>[</kbd><kbd>]</kbd> cycle · <kbd>F</kbd> follow · <kbd>D</kbd> documents · <kbd>M</kbd> mute · <kbd>T</kbd> theme",
        "hero.none": "No agent yet: agents appear in the network once a run starts.",
        "hero.select": "Select an agent in the network above.",
        "hero.prev": "Previous agent ([)", "hero.next": "Next agent (])", "hero.follow": "Follow active agent",
        "hero.followTitle": "Automatically inspect whichever agent is working (F)",
        "role.curator": "Curator · tidies up the GitHub issue", "persona.curator": "Curator",
        "role.mentor": "Mentor · guides the local model in tiny steps", "persona.mentor": "Mentor",
        "sum.activeShelf": "⚡ In progress · {n} folded", "todo.auto": "Team works on my todos", "todo.autoTip": "Open todos become GitHub issues in the backlog when a run or round starts (🔒 keeps one personal)", "todo.work": "▶ Work on them now", "fx.gib": "Voices", "fx.gibTip": "Agents babble Animal-Crossing-style gibberish while they talk (needs Effects)", "fx.mod": "Moderator", "fx.modTip": "Orcha tells you what the team is doing (spoken, Kokoro TTS)", "footer.modVoice": "Moderator voice", "doc.Releases": "Releases", "doc.Release History": "Release history", "persona.steward": "Steward", "role.steward": "Release Steward · decides when the work is a release and bumps the version", "dock.pokeTip": "Poke: ask this agent what it is doing (P)", "orcha.brief": "Brief team", "orcha.commands": "Commands", "legend.brief": "briefing", "ws.todos": "Todos", "todo.ph": "Add a todo — Enter to save", "todo.add": "Add", "todo.open": "Open", "todo.done": "Done", "todo.all": "All", "todo.clear": "Clear finished", "dock.term": "Terminal", "dock.beside": "Beside it:", "dock.none": "nothing", "dock.copy": "Copy transcript", "dock.download": "Download transcript", "persona.herald": "Herald", "role.herald": "Herald · brings your new information to the busy workers", "cam.in": "Zoom in", "cam.out": "Zoom out", "cam.fit": "Fit", "cam.fitTip": "Show everything (0)", "cam.hint": "Drag to pan · pinch or ⌘ + scroll to zoom · click an agent to fly to it", "drawer.tab": "◂ Agent inspector", "sum.foldActive": "▾ collapse", "sum.focusOnly": "◎ focus", "sum.showAll": "◉ show all", "sum.focusTip": "Fold every other running issue to focus on this one (click again to show all)", "sum.activeHint": "Still running — click an orb to unfold it", "sum.unfoldAll": "▴ unfold all", "sum.liveBusy": "▶ {n} working", "sum.liveWait": "… waiting", "lane.openIssue": "Open issue #{n} on GitHub",
        "coin.reported": "Cost of this agent's work: {usd} (reported by the CLI)",
        "coin.estimated": "Cost of this agent's work: about {usd} (estimated from tokens)", "hero.cost": "paid {usd}",
        "role.scout": "Scout · drafts the work contract", "role.arbiter": "Arbiter · reviews & locks the contract",
        "role.consensus": "Consensus · reviews every commit", "role.github": "Publisher · comments on the issue & opens the PR",
        "role.worker": "{persona} · implements {task}", "role.agent": "Agent",
        "persona.developer": "Developer", "persona.designer": "Designer", "persona.optimizer": "Optimizer",
        "persona.tester": "Tester", "persona.guardian": "Guardian", "persona.writer": "Writer", "persona.integrator": "Integrator",
        "persona.scout": "Scout", "persona.arbiter": "Arbiter", "persona.consensus": "Consensus", "persona.github": "Publisher",
        "pdesc.developer": "features & fixes", "pdesc.designer": "UI, UX & styles", "pdesc.optimizer": "performance & code quality",
        "pdesc.tester": "tests & verification", "pdesc.guardian": "security & validation", "pdesc.writer": "docs & wording",
        "pdesc.integrator": "data, config & APIs", "legend.title": "Team roles",
        "status.pending": "waiting", "status.running": "running", "status.done": "done", "status.fallback": "fallback", "status.error": "error",
        "stat.context": "context <b>{used}</b> / {max} ({pct}%)", "stat.tools": "🔧 <b>{n}</b> tool calls",
        "stat.steps": "💭 <b>{n}</b> reasoning steps", "stat.errors": "⚠ <b>{n}</b> errors",
        "think.title": "Reasoning", "think.expand": "click to expand", "think.collapse": "click header to collapse",
        "think.live": "Thinking", "think.done": "Reasoned for {d}", "think.doneNoTime": "Reasoning",
        "think.none": "No reasoning reported yet", "think.waiting": "Waiting for reasoning", "think.steps": "· {n} steps",
        "think.empty": "The agent's reasoning will stream here, one thought at a time.",
        "cmd.title": "Commands & tool calls", "cmd.select": "Select an agent to see its commands.",
        "cmd.plain": "This CLI runs in plain-text mode and does not report tool calls (only its final answer).",
        "cmd.none": "No tool calls yet.", "cmd.hint": "Click to expand · double-click to copy",
        "docs.none": "No documents yet.", "docs.noneTitle": "No documents yet",
        "docs.placeholder": "Backlog rankings, negotiations, contracts and consensus reviews appear here.",
        "docs.copy": "Copy", "docs.download": "Download", "docs.raw": "Raw", "docs.visual": "Visual",
        "docs.updated": "updated {when}", "docs.groupRun": "Run", "docs.groupIssue": "Issue #{n}",
        "doc.Backlog Ranking": "Backlog ranking", "doc.Negotiation": "Negotiation", "doc.Contract": "Contract",
        "doc.Consensus Review": "Consensus review", "doc.Pull Request Body": "Pull request text",
        "time.now": "just now", "time.m": "{n}m ago", "time.h": "{n}h ago", "time.d": "{n}d ago",
        "footer.avatars": "Avatars:", "footer.initials": "Initials (offline)",
        "footer.credit": "generated by <a href=\"https://www.dicebear.com\" target=\"_blank\" rel=\"noopener\">DiceBear</a> (CC0 styles)",
        "footer.volume": "Volume", "footer.version": "dashboard {v}",
        "notify.run": "{name}: run {state}", "notify.runBody": "{done}/{total} issues processed", "notify.pr": "{name}: PR #{n} opened",
        // document visualisations
        "w.contract": "Contract", "w.issue": "Issue #{n}", "w.routing": "Routing", "w.subtasks": "{n} subtasks",
        "w.step": "Step {n}", "w.buildsOn": "builds on {id}", "w.liveMount": "live mount", "w.worktree": "worktree",
        "w.paths": "Allowed paths", "w.instructions": "Instructions", "w.acceptance": "Acceptance criteria", "w.model": "model",
        "diff.easy": "easy", "diff.medium": "medium", "diff.heavy": "heavy",
        "w.ladder": "Ranking", "w.roi": "ROI", "w.effort": "effort", "w.strategies": "Strategies",
        "strat.quick_wins": "Quick wins", "strat.related_cluster": "Related cluster",
        "strat.single_deep_dive": "Single deep dive", "strat.sequential_sweep": "Sequential sweep",
        "w.endpoints": "Endpoints", "w.available": "available", "w.unavailable": "unavailable",
        "w.calls": "{ok} ok · {fail} failed", "w.quota": "Quota pressure", "w.window5h": "5-hour window", "w.window30d": "30-day window",
        "w.tight": "tight: cheap models first", "w.normal": "normal", "w.routingPolicy": "Routing policy",
        "w.source": "source", "w.noData": "no data", "w.items": "{n} items", "w.keys": "{n} fields", "w.rawJson": "Show raw JSON",
        "w.verdictApproved": "Approved", "w.verdictRevision": "Needs revision", "w.verdict": "Verdict",
      },
      de: {
        "lang.name": "Deutsch",
        "theme.toggle": "Zwischen hellem und dunklem Modus wechseln",
        "lang.toggle": "Sprache der Oberfläche",
        "sound.title": "Töne (dezente Signale für Nachrichten, fertige Agenten und Läufe) · M",
        "notify.title": "Desktop-Benachrichtigung, wenn ein Lauf endet oder ein PR geöffnet wird",
        "loading.project": "Projekt wird geladen…",
        "badge.thinking": "Denktiefe: {v}",
        "badge.phase": "Phase: {v}",
        "repo.private": "Privat", "repo.public": "Öffentlich", "repo.team": "Team", "repo.open": "Auf GitHub öffnen",
        "state.RUNNING": "Läuft", "state.FINISHED": "Fertig", "state.ABORTED_ERROR": "Fehlgeschlagen",
        "state.INTERRUPTED": "Unterbrochen", "state.CANCELLED": "Abgebrochen", "state.PAUSED_QUOTA": "Pausiert (Kontingent)", "state.IDLE": "Bereit", "state.ON_BREAK": "In der Pause",
        "brk.break": "☕ Pause", "brk.until": "⏰ Pause bis…", "brk.resumeNow": "▶ Jetzt weiter",
        "brk.breakTip": "Aktuellen Schritt abschließen, alles sichern und pausieren (wie /break)",
        "brk.untilTip": "Pausieren und automatisch zu einer Uhrzeit oder nach einer Dauer weitermachen (wie /break-and-wait)",
        "brk.go": "Pausieren", "brk.placeholder": "21:00 · 2h · 90m", "brk.bad": "Format: 21:00, 2h, 90m oder 1h30m",
        "brk.requested": "☕ Pause angefordert — das Team schließt den aktuellen Schritt ab…",
        "brk.waiting": "☕ <b>Team in der Pause</b> · weiter um <b>{at}</b> (in {left}) · {done}/{total} Issues erledigt · als Nächstes <code>#{next}</code>",
        "brk.idle": "☕ <b>Team in der Pause</b> · {done}/{total} Issues erledigt · als Nächstes <code>#{next}</code> · <code>/resume</code> in Zed tippen, um weiterzumachen",
        "brk.scheduled": "☕ <b>Team in der Pause</b> bis <b>{at}</b> · {done}/{total} Issues erledigt · <code>/resume</code> in Zed wartet darauf (oder <code>/resume now</code>)",
        "brk.edit": "Server- und Dashboard-Dateien können jetzt bearbeitet werden — sie laden sich selbst neu.",
        "phase.waiting": "Wartet", "phase.0": "Team wird rekrutiert", "phase.1": "Kontext & Kontingent", "phase.2": "Backlog scannen & bewerten",
        "phase.3": "Vertrag wird verhandelt", "phase.4": "Team setzt um", "phase.5": "Konsens-Review", "phase.6": "Veröffentlichung auf GitHub",
        "usage.title": "Anbieter-Nutzung", "usage.windows": "5 Std · Woche", "usage.5h": "5 Std", "usage.week": "Woche",
        "issues.title": "GitHub-Issues", "issues.loading": "Issues werden geladen…", "issues.prs": "Agenten-PRs", "issues.nothing": "Nichts hier.",
        "issues.more": "… und {n} weitere", "issues.board": "Board", "issues.link": "Issues", "issues.draft": "Entwurf",
        "issues.noRemote": "Kein <code>origin</code>-Remote.", "issues.notGithub": "Das <code>origin</code>-Remote liegt nicht auf GitHub.",
        "issues.ghMissing": "GitHub CLI installieren und <code>gh auth login</code> ausführen.",
        "issues.ghError": "Die GitHub CLI kann dieses Repository nicht lesen (<code>gh auth status</code> prüfen).",
        "issues.failed": "Issues konnten nicht geladen werden.",
        "issues.noBoard": "Kein lesbares Projekt-Board: `gh auth refresh -s project` ausführen, falls deine Issues auf einem Board liegen.",
        "hb.alive": "Agent · vor {ago}", "hb.stale": "verwaist · {ago}", "hb.pr": "PR offen",
        "fun.toggle": "Unterhaltungseffekte: Animationen, Arme & Beine, Kaffeepause & Statistik-Kopierer (A)", "fun.label": "Effekte", "usage.freeReq": "Freie Anfragen heute", "usage.left": "{n} übrig", "usage.localCalls": "{n} Mini-Aufgabe(n) heute", "sum.agents": "{n} Agenten", "sum.shelf": "✓ Erledigt · {n}", "sum.hint": "Issue anklicken, um Agenten und Übergaben aufzuklappen", "sum.expand": "Klicken zum Aufklappen", "sum.collapse": "▴ zuklappen", "dock.hint": "Agent anklicken, um ihn hier zu untersuchen.", "dock.close": "Zurück zur ganzen Unterhaltung (Esc)", "dock.think": "Denken", "dock.cmd": "Prozesse", "dock.convo": "Gespräche", "dock.to": "an", "dock.from": "von", "dock.noConvo": "Dieser Agent hat noch mit niemandem gesprochen.", "footer.animated": "Notionists (animiert)", "move.reset": "⟲ Positionen zurücksetzen", "move.resetTip": "Alle verschobenen Agenten an ihren Platz zurück", "fx.thoughts": "Gedanken", "fx.thoughtsTip": "Kleine Gedankenblasen (von einem winzigen lokalen Modell)", "horizon.name": "Horizont", "horizon.sub": "nächste Runde", "horizon.round": "nach Runde {n}", "sum.v.approved": "freigegeben · PR", "sum.v.groomed": "umgeschrieben", "sum.v.needs_revision": "Nacharbeit nötig", "sum.v.aborted_error": "fehlgeschlagen", "sum.v.cancelled": "abgebrochen", "sum.v.interrupted": "unterbrochen", "usage.noData": "Anbieter meldet keine Limits", "usage.calls": "{n} Aufruf(e) in 5h", "usage.resets": "Reset {at}", "usage.blocked": "Limit erreicht · erneut {at}", "fun.pausedTitle": "Das Team macht Pause", "fun.breakroom": "Pausenraum",
        "fun.copier": "Statistik-Drucker", "fun.until": "bis {at}", "fun.openEnded": "offene Pause", "fun.soon": "Kaffee läuft…",
        "fun.printing": "drucke {n}/{total}", "fun.printed": "alles gedruckt ✓", "fun.statsTitle": "Team-Statistik",
        "net.title": "Agenten-Netzwerk", "net.live": "Live", "net.waiting": "Warte auf den nächsten Lauf…",
        "legend.assign": "Zuweisung", "legend.handoff": "Übergabe", "legend.approve": "Freigabe", "legend.fallback": "Ausweichen",
        "legend.reject": "Ablehnung / Fehler", "legend.deliver": "Auslieferung",
        "feed.title": "Gesprächsverlauf", "feed.empty": "Übergaben zwischen Agenten erscheinen hier.", "feed.inspect": "{name} ansehen",
        "feed.issue": "Issue {n}", "hub.name": "Orchestrator",
        "progress.waiting": "Warte auf einen Lauf", "progress.issue": "Issue {issue} · {done}/{total} Agenten fertig ({pct} %)",
        "progress.lanes": "{n} Issues parallel · {done}/{total} Agenten fertig ({pct} %)",
        "lane.providers": "arbeitet: {provider} · prüft: {reviewer}", "hero.lane": "#{n}",
        "progress.run": "Lauf: {done}/{total} Issues ·", "progress.openIssue": "Issue #{n} öffnen ↗",
        "resume.text": "<strong>Lauf {id} ist {state}</strong> · {strategy} · {done}/{total} Issues erledigt · als Nächstes <code>#{next}</code>{saved} · in Zed <code>/resume</code> eingeben, um fortzufahren",
        "resume.saved": " ({done}/{total} Teilaufgaben gesichert)",
        "ws.inspector": "Live-Agenten-Inspektor", "ws.docs": "Team-Dokumente",
        "ws.hint": "Agent im Netzwerk anklicken, um ihn anzusehen · <kbd>[</kbd><kbd>]</kbd> wechseln · <kbd>F</kbd> folgen · <kbd>D</kbd> Dokumente · <kbd>M</kbd> stumm · <kbd>T</kbd> Design",
        "hero.none": "Noch kein Agent: Agenten erscheinen im Netzwerk, sobald ein Lauf startet.",
        "hero.select": "Wähle oben im Netzwerk einen Agenten aus.",
        "hero.prev": "Vorheriger Agent ([)", "hero.next": "Nächster Agent (])", "hero.follow": "Aktivem Agenten folgen",
        "hero.followTitle": "Automatisch den gerade arbeitenden Agenten anzeigen (F)",
        "role.curator": "Kurator · bringt das GitHub-Issue in Form", "persona.curator": "Kurator",
        "role.mentor": "Mentor · führt das lokale Modell in kleinen Schritten", "persona.mentor": "Mentor",
        "sum.activeShelf": "⚡ In Arbeit · {n} eingeklappt", "todo.auto": "Team arbeitet meine Todos ab", "todo.autoTip": "Offene Todos werden beim Start eines Laufs oder einer Runde zu GitHub-Issues im Backlog (🔒 hält eins persönlich)", "todo.work": "▶ Jetzt abarbeiten", "fx.gib": "Stimmen", "fx.gibTip": "Agenten plappern Kauderwelsch im Animal-Crossing-Stil, wenn sie reden (braucht Effekte)", "fx.mod": "Moderation", "fx.modTip": "Orcha erzählt, was das Team gerade macht (gesprochen, Kokoro-TTS)", "footer.modVoice": "Moderationsstimme", "doc.Releases": "Releases", "doc.Release History": "Release-Historie", "persona.steward": "Steward", "role.steward": "Release-Steward · entscheidet über Releases und erhöht die Version", "dock.pokeTip": "Anstupsen: fragen, was der Agent gerade tut (P)", "orcha.brief": "Team briefen", "orcha.commands": "Befehle", "legend.brief": "Briefing", "ws.todos": "Todos", "todo.ph": "Todo hinzufügen — Enter speichert", "todo.add": "Hinzufügen", "todo.open": "Offen", "todo.done": "Erledigt", "todo.all": "Alle", "todo.clear": "Erledigte entfernen", "dock.term": "Terminal", "dock.beside": "Daneben:", "dock.none": "nichts", "dock.copy": "Verlauf kopieren", "dock.download": "Verlauf herunterladen", "persona.herald": "Herold", "role.herald": "Herold · bringt deine neuen Infos zu den arbeitenden Agenten", "cam.in": "Vergrößern", "cam.out": "Verkleinern", "cam.fit": "Alles", "cam.fitTip": "Alles zeigen (0)", "cam.hint": "Ziehen zum Verschieben · Pinch oder ⌘ + Scrollen zum Zoomen · Agent anklicken fliegt hin", "drawer.tab": "◂ Agenten-Inspektor", "sum.foldActive": "▾ einklappen", "sum.focusOnly": "◎ Fokus", "sum.showAll": "◉ alle zeigen", "sum.focusTip": "Alle anderen laufenden Issues einklappen und auf dieses fokussieren (nochmal klicken zeigt alle)", "sum.activeHint": "Läuft noch — Orb anklicken zum Aufklappen", "sum.unfoldAll": "▴ alle aufklappen", "sum.liveBusy": "▶ {n} arbeiten", "sum.liveWait": "… wartet", "lane.openIssue": "Issue #{n} auf GitHub öffnen",
        "coin.reported": "Kosten dieser Arbeit: {usd} (vom CLI gemeldet)",
        "coin.estimated": "Kosten dieser Arbeit: ca. {usd} (aus Tokens geschätzt)", "hero.cost": "bezahlt {usd}",
        "role.scout": "Scout · entwirft den Arbeitsvertrag", "role.arbiter": "Arbiter · prüft & fixiert den Vertrag",
        "role.consensus": "Konsens · prüft jeden Commit", "role.github": "Publisher · kommentiert das Issue & öffnet den PR",
        "role.worker": "{persona} · setzt {task} um", "role.agent": "Agent",
        "persona.developer": "Entwickler", "persona.designer": "Designer", "persona.optimizer": "Optimierer",
        "persona.tester": "Tester", "persona.guardian": "Wächter", "persona.writer": "Redakteur", "persona.integrator": "Integrator",
        "persona.scout": "Scout", "persona.arbiter": "Arbiter", "persona.consensus": "Konsens", "persona.github": "Publisher",
        "pdesc.developer": "Features & Fixes", "pdesc.designer": "UI, UX & Styles", "pdesc.optimizer": "Performance & Codequalität",
        "pdesc.tester": "Tests & Verifikation", "pdesc.guardian": "Sicherheit & Validierung", "pdesc.writer": "Doku & Texte",
        "pdesc.integrator": "Daten, Konfiguration & APIs", "legend.title": "Team-Rollen",
        "status.pending": "wartet", "status.running": "läuft", "status.done": "fertig", "status.fallback": "Ausweichlösung", "status.error": "Fehler",
        "stat.context": "Kontext <b>{used}</b> / {max} ({pct} %)", "stat.tools": "🔧 <b>{n}</b> Tool-Aufrufe",
        "stat.steps": "💭 <b>{n}</b> Denkschritte", "stat.errors": "⚠ <b>{n}</b> Fehler",
        "think.title": "Denkprozess", "think.expand": "zum Aufklappen klicken", "think.collapse": "Kopfzeile anklicken zum Einklappen",
        "think.live": "Denkt nach", "think.done": "Nachgedacht für {d}", "think.doneNoTime": "Denkprozess",
        "think.none": "Noch keine Überlegungen gemeldet", "think.waiting": "Warte auf Überlegungen", "think.steps": "· {n} Schritte",
        "think.empty": "Die Überlegungen des Agenten erscheinen hier, ein Gedanke nach dem anderen.",
        "cmd.title": "Befehle & Tool-Aufrufe", "cmd.select": "Wähle einen Agenten, um seine Befehle zu sehen.",
        "cmd.plain": "Diese CLI läuft im Textmodus und meldet keine Tool-Aufrufe (nur ihre Endantwort).",
        "cmd.none": "Noch keine Tool-Aufrufe.", "cmd.hint": "Klicken zum Aufklappen · Doppelklick zum Kopieren",
        "docs.none": "Noch keine Dokumente.", "docs.noneTitle": "Noch keine Dokumente",
        "docs.placeholder": "Backlog-Ranglisten, Verhandlungen, Verträge und Konsens-Reviews erscheinen hier.",
        "docs.copy": "Kopieren", "docs.download": "Herunterladen", "docs.raw": "Rohtext", "docs.visual": "Visuell",
        "docs.updated": "aktualisiert {when}", "docs.groupRun": "Lauf", "docs.groupIssue": "Issue #{n}",
        "doc.Backlog Ranking": "Backlog-Rangliste", "doc.Negotiation": "Verhandlung", "doc.Contract": "Vertrag",
        "doc.Consensus Review": "Konsens-Review", "doc.Pull Request Body": "Pull-Request-Text",
        "time.now": "gerade eben", "time.m": "vor {n} Min", "time.h": "vor {n} Std", "time.d": "vor {n} T",
        "footer.avatars": "Avatare:", "footer.initials": "Initialen (offline)",
        "footer.credit": "erzeugt von <a href=\"https://www.dicebear.com\" target=\"_blank\" rel=\"noopener\">DiceBear</a> (CC0-Stile)",
        "footer.volume": "Lautstärke", "footer.version": "Dashboard {v}",
        "notify.run": "{name}: Lauf {state}", "notify.runBody": "{done}/{total} Issues bearbeitet", "notify.pr": "{name}: PR #{n} geöffnet",
        "w.contract": "Vertrag", "w.issue": "Issue #{n}", "w.routing": "Routing", "w.subtasks": "{n} Teilaufgaben",
        "w.step": "Schritt {n}", "w.buildsOn": "baut auf {id} auf", "w.liveMount": "Live-Mount", "w.worktree": "Worktree",
        "w.paths": "Erlaubte Pfade", "w.instructions": "Anweisungen", "w.acceptance": "Abnahmekriterien", "w.model": "Modell",
        "diff.easy": "leicht", "diff.medium": "mittel", "diff.heavy": "schwer",
        "w.ladder": "Rangliste", "w.roi": "ROI", "w.effort": "Aufwand", "w.strategies": "Strategien",
        "strat.quick_wins": "Schnelle Erfolge", "strat.related_cluster": "Zusammenhängende Gruppe",
        "strat.single_deep_dive": "Einzelne Tiefenanalyse", "strat.sequential_sweep": "Sequenzieller Durchlauf",
        "w.endpoints": "Endpunkte", "w.available": "verfügbar", "w.unavailable": "nicht verfügbar",
        "w.calls": "{ok} ok · {fail} fehlgeschlagen", "w.quota": "Kontingent-Druck", "w.window5h": "5-Stunden-Fenster", "w.window30d": "30-Tage-Fenster",
        "w.tight": "knapp: günstige Modelle zuerst", "w.normal": "normal", "w.routingPolicy": "Routing-Regel",
        "w.source": "Quelle", "w.noData": "keine Daten", "w.items": "{n} Einträge", "w.keys": "{n} Felder", "w.rawJson": "Rohes JSON anzeigen",
        "w.verdictApproved": "Freigegeben", "w.verdictRevision": "Überarbeitung nötig", "w.verdict": "Urteil",
      },
    };
    const LANGS = ["en", "de"];
    function storedOr(key, fallback) { try { return localStorage.getItem(key) || fallback; } catch (_) { return fallback; } }
    let lang = storedOr("acp.lang", (navigator.language || "en").toLowerCase().startsWith("de") ? "de" : "en");
    if (!LANGS.includes(lang)) lang = "en";
    function t(key, vars) {
      let s = (I18N[lang] && I18N[lang][key]) ?? I18N.en[key] ?? key;
      if (vars) s = s.replace(/\{(\w+)\}/g, (m, k) => (vars[k] ?? m));
      return s;
    }
    function applyStaticI18n() {
      document.documentElement.lang = lang;
      document.querySelectorAll("[data-i18n]").forEach(el => { el.textContent = t(el.dataset.i18n); });
      document.querySelectorAll("[data-i18n-html]").forEach(el => { el.innerHTML = t(el.dataset.i18nHtml); });
      document.querySelectorAll("[data-i18n-title]").forEach(el => { el.title = t(el.dataset.i18nTitle); });
      document.querySelectorAll("[data-i18n-empty]").forEach(el => { el.dataset.empty = t(el.dataset.i18nEmpty); });
      document.querySelectorAll("[data-i18n-ph]").forEach(el => { el.placeholder = t(el.dataset.i18nPh); });
      const cc = document.getElementById("cmd-center");
      if (cc && cc.innerHTML && typeof buildCommandCenter === "function") {
        const wasOpen = orcha.open;
        buildCommandCenter();
        document.getElementById("brief-pop").dataset.built = "";
        if (wasOpen && ui.data) renderCommandCenter(ui.data);
      }
    }
    function phaseLabel(phase) {
      const m = String(phase || "").match(/^(\d)/);
      return m ? t("phase." + m[1]) : (phase && phase !== "waiting" ? phase : t("phase.waiting"));
    }
    function stateLabel(state) { return t("state." + String(state || "IDLE").toUpperCase()); }
    /* =====================================================================
       Document visualisations: JSON inside team documents becomes visuals.
       ===================================================================== */
    function jwText(s) {
      return escapeHtml(String(s ?? "")).replace(/`([^`]{1,160})`/g, "<code>$1</code>").replace(/\n/g, "<br>");
    }
    function humanKey(k) {
      const s = String(k).replace(/_/g, " ").replace(/([a-z])([A-Z])/g, "$1 $2");
      return s.charAt(0).toUpperCase() + s.slice(1);
    }
    function balancedEnd(text, start) {
      let depth = 0, inStr = false, esc = false;
      for (let i = start; i < text.length; i++) {
        const ch = text[i];
        if (inStr) { if (esc) esc = false; else if (ch === "\\") esc = true; else if (ch === '"') inStr = false; }
        else if (ch === '"') inStr = true;
        else if (ch === "{") depth++;
        else if (ch === "}") { depth--; if (depth === 0) return i + 1; }
      }
      return -1;
    }
    function parseLooseJson(text) {
      try { return JSON.parse(text); } catch (_) {}
      try { return JSON.parse(String(text).replace(/,(\s*[}\]])/g, "$1")); } catch (_) {}
      return undefined;
    }
    function fenceLooseJson(md) {
      // Agents separate prose from JSON with marker lines and often skip the code fence.
      md = String(md || "").replace(/^\s*---(CONTRACT|BACKLOG)_JSON---\s*$/gm, "");
      return md.split(/(```[\s\S]*?```)/g).map(part => {
        if (part.startsWith("```")) return part;
        let out = "", i = 0;
        while (i < part.length) {
          const start = part.indexOf("{", i);
          if (start === -1) { out += part.slice(i); break; }
          const lineStart = part.lastIndexOf("\n", start - 1) + 1;
          const end = part.slice(lineStart, start).trim() === "" ? balancedEnd(part, start) : -1;
          const chunk = end > 0 ? part.slice(start, end) : "";
          if (chunk.length > 20 && typeof parseLooseJson(chunk) === "object") {
            out += part.slice(i, start) + "\n```json\n" + chunk + "\n```\n";
            i = end;
          } else {
            out += part.slice(i, start + 1);
            i = start + 1;
          }
        }
        return out;
      }).join("");
    }

    function jsonWidgetFromText(code) {
      const data = parseLooseJson(String(code).trim());
      if (data === undefined || data === null || typeof data !== "object") return null;
      return `<div class="jw-wrap">${renderJsonWidget(data)}
        <details class="jw-raw"><summary>${escapeHtml(t("w.rawJson"))}</summary><pre><code>${escapeHtml(JSON.stringify(data, null, 2))}</code></pre></details></div>`;
    }

    function renderJsonWidget(o) {
      if (Array.isArray(o)) return jwArray(o, 0);
      if (Array.isArray(o.subtasks)) return jwContract(o);
      if (Array.isArray(o.ranked_issues) || (o.strategies && typeof o.strategies === "object")) return jwLadder(o);
      if (o.endpoints || o.quota || o.routing_policy) return jwSnapshot(o);
      if (o.active_endpoints && o.details) return jwEndpoints(o);
      if (o.pressure || "ratio_5h" in o) return jwQuota(o);
      return `<div class="jw jw-generic">${jwObject(o, 0)}</div>`;
    }

    /* --- contract: subtasks as a chained pipeline --- */
    function jwContract(c) {
      const subs = c.subtasks || [];
      const steps = subs.map((s, i) => {
        const diff = String(s.difficulty || "medium").toLowerCase();
        const model = s.model && s.model !== "none" ? `<span class="jw-chip">${escapeHtml(t("w.model"))}: <code>${escapeHtml(s.model)}</code></span>` : "";
        const paths = (s.allowed_paths || []).map(p => {
          const isDir = /\/$/.test(p) || !/\.[a-z0-9]{1,6}$/i.test(p);
          return `<span class="jw-path">${isDir ? "📁" : "📄"} ${escapeHtml(p)}</span>`;
        }).join("");
        return `<li class="jw-step">
          <div class="jw-rail"><span class="jw-num">${i + 1}</span></div>
          <div class="jw-card">
            <div class="jw-step-top">
              <code class="jw-id">${escapeHtml(s.id || "task-" + (i + 1))}</code>
              <span class="jw-chip diff-${escapeHtml(diff)}">${escapeHtml(t("diff." + diff) || diff)}</span>
              <span class="jw-chip ${s.live_mount ? "mount" : ""}">${escapeHtml(s.live_mount ? t("w.liveMount") : t("w.worktree"))}</span>
              ${model}
              ${i > 0 ? `<span class="jw-builds">↳ ${escapeHtml(t("w.buildsOn", { id: subs[i - 1].id || "task-" + i }))}</span>` : ""}
            </div>
            <div class="jw-label">${escapeHtml(t("w.instructions"))}</div>
            <div class="jw-text">${jwText(s.instructions)}</div>
            ${paths ? `<div class="jw-label">${escapeHtml(t("w.paths"))}</div><div class="jw-paths">${paths}</div>` : ""}
            ${s.acceptance_criteria ? `<div class="jw-accept"><span>✓</span><div><div class="jw-label" style="margin:0 0 2px">${escapeHtml(t("w.acceptance"))}</div>${jwText(s.acceptance_criteria)}</div></div>` : ""}
          </div>
        </li>`;
      }).join("");
      return `<div class="jw jw-contract">
        <div class="jw-head">
          <span class="jw-kicker">${escapeHtml(t("w.contract"))}${c.issue_number !== undefined ? " · " + escapeHtml(t("w.issue", { n: c.issue_number })) : ""}</span>
          ${c.issue_title ? `<div class="jw-title">${escapeHtml(c.issue_title)}</div>` : ""}
          <div class="jw-sub">${escapeHtml(t("w.subtasks", { n: subs.length }))}</div>
        </div>
        ${c.routing_summary ? `<div class="jw-callout"><b>${escapeHtml(t("w.routing"))}</b>${jwText(c.routing_summary)}</div>` : ""}
        <ol class="jw-steps">${steps}</ol>
      </div>`;
    }

    /* --- backlog ranking: ladder + strategies --- */
    function jwLadder(plan) {
      const ranked = Array.isArray(plan.ranked_issues) ? plan.ranked_issues : [];
      const titles = {};
      ranked.forEach(r => { titles[r.number] = r.title; });
      const maxRoi = Math.max(10, ...ranked.map(r => Number(r.roi_score) || 0));
      const rows = ranked.map((r, i) => {
        const roi = Number(r.roi_score) || 0;
        const effort = String(r.effort || "").toLowerCase();
        const effortKey = effort === "low" ? "easy" : effort === "high" ? "heavy" : "medium";
        return `<li class="jw-rung ${i < 3 ? "top" + (i + 1) : ""}">
          <span class="jw-rank">${i + 1}</span>
          <div class="jw-rung-main">
            <div class="jw-rung-title"><span class="jw-num-ref">#${escapeHtml(r.number)}</span> ${escapeHtml(r.title || "")}</div>
            ${r.reason ? `<div class="jw-rung-reason">${jwText(r.reason)}</div>` : ""}
          </div>
          <div class="jw-rung-meta">
            <div class="jw-roi" title="ROI ${roi}"><span>${escapeHtml(t("w.roi"))}</span><div class="jw-roi-bar"><i style="width:${Math.min(100, roi / maxRoi * 100)}%"></i></div><b>${roi}</b></div>
            <div class="jw-rung-tags">
              ${effort ? `<span class="jw-chip diff-${effortKey}">${escapeHtml(t("w.effort"))}: ${escapeHtml(effort)}</span>` : ""}
              ${r.cluster ? `<span class="jw-chip">${escapeHtml(r.cluster)}</span>` : ""}
            </div>
          </div>
        </li>`;
      }).join("");
      const strategies = plan.strategies && typeof plan.strategies === "object" ? plan.strategies : {};
      const stratCards = Object.entries(strategies).map(([key, nums]) => {
        const list = (Array.isArray(nums) ? nums : []).map(n => `<span class="jw-issue" title="${escapeHtml(titles[n] || "")}">#${escapeHtml(n)}</span>`);
        const body = key === "sequential_sweep" ? list.join(`<span class="jw-arrow">→</span>`) : list.join("");
        return `<div class="jw-strat"><div class="jw-strat-name">${escapeHtml(t("strat." + key) === "strat." + key ? humanKey(key) : t("strat." + key))}</div><div class="jw-strat-list">${body || "–"}</div></div>`;
      }).join("");
      return `<div class="jw jw-ladder">
        ${rows ? `<div class="jw-kicker">${escapeHtml(t("w.ladder"))}</div><ol class="jw-rungs">${rows}</ol>` : ""}
        ${stratCards ? `<div class="jw-kicker" style="margin-top:14px">${escapeHtml(t("w.strategies"))}</div><div class="jw-strats">${stratCards}</div>` : ""}
      </div>`;
    }

    /* --- negotiation snapshot: endpoints, quota, routing policy --- */
    function jwSnapshot(o) {
      return `<div class="jw jw-snapshot">
        ${o.endpoints ? jwEndpoints(o.endpoints) : ""}
        ${o.quota ? jwQuota(o.quota) : ""}
        ${o.routing_policy ? `<div class="jw-callout policy"><b>${escapeHtml(t("w.routingPolicy"))}</b>${jwText(o.routing_policy)}</div>` : ""}
      </div>`;
    }
    function jwEndpoints(e) {
      const details = e.details && typeof e.details === "object" ? e.details : {};
      const cards = Object.entries(details).map(([name, d]) => `
        <div class="jw-endpoint ${d.available ? "ok" : "down"}">
          <div class="jw-ep-top"><i></i><b>${escapeHtml(name)}</b><span class="jw-chip">${escapeHtml(d.cli || "")}</span></div>
          <div class="jw-ep-state">${escapeHtml(d.available ? t("w.available") : t("w.unavailable"))} · ${escapeHtml(t("w.calls", { ok: d.succeeded ?? 0, fail: d.failed ?? 0 }))}</div>
          ${d.reason ? `<div class="jw-ep-reason" title="${escapeHtml(d.reason)}">${escapeHtml(String(d.reason).slice(0, 160))}</div>` : ""}
        </div>`).join("");
      return `<div class="jw-kicker">${escapeHtml(t("w.endpoints"))}</div><div class="jw-endpoints">${cards || escapeHtml(t("w.noData"))}</div>`;
    }
    function jwGauge(label, ratio) {
      const r = ratio === null || ratio === undefined ? null : Math.max(0, Math.min(1.2, Number(ratio)));
      const pct = r === null ? 0 : Math.min(1, r);
      const len = Math.PI * 42;
      const color = r === null ? "var(--muted)" : r >= 0.8 ? "var(--err)" : r >= 0.6 ? "var(--warn)" : "var(--ok)";
      return `<div class="jw-gauge">
        <svg viewBox="0 0 100 58"><path d="M8 52 A42 42 0 0 1 92 52" class="track"/>
          <path d="M8 52 A42 42 0 0 1 92 52" class="fill" style="stroke:${color};stroke-dasharray:${(len * pct).toFixed(1)} ${len.toFixed(1)}"/></svg>
        <div class="jw-gauge-val">${r === null ? "–" : Math.round(r * 100) + "%"}</div>
        <div class="jw-gauge-label">${escapeHtml(label)}</div>
      </div>`;
    }
    function jwQuota(q) {
      const p = q.pressure && typeof q.pressure === "object" ? q.pressure : q;
      const reasons = Array.isArray(p.reasons) ? p.reasons : [];
      return `<div class="jw-kicker" style="margin-top:12px">${escapeHtml(t("w.quota"))}</div>
        <div class="jw-quota">
          ${jwGauge(t("w.window5h"), p.ratio_5h)}
          ${jwGauge(t("w.window30d"), p.ratio_30d)}
          <div class="jw-quota-info">
            <span class="jw-chip ${p.tight_quota ? "diff-heavy" : "diff-easy"}">${escapeHtml(p.tight_quota ? t("w.tight") : t("w.normal"))}</span>
            ${q.source ? `<span class="jw-chip">${escapeHtml(t("w.source"))}: ${escapeHtml(q.source)}</span>` : ""}
            ${reasons.map(r => `<div class="jw-ep-reason">${escapeHtml(r)}</div>`).join("")}
          </div>
        </div>`;
    }

    /* --- anything else: readable fields, tables for lists of objects --- */
    function jwValue(v, depth) {
      if (v === null || v === undefined) return `<span class="jw-null">–</span>`;
      if (typeof v === "boolean") return `<span class="jw-bool ${v ? "yes" : "no"}">${v ? "✓" : "✕"}</span>`;
      if (typeof v === "number") return `<span class="jw-numv">${escapeHtml(v)}</span>`;
      if (typeof v === "string") return `<span class="jw-str">${jwText(v.length > 1200 ? v.slice(0, 1197) + "…" : v)}</span>`;
      if (Array.isArray(v)) return jwArray(v, depth + 1);
      return jwObject(v, depth + 1);
    }
    function jwArray(a, depth) {
      if (!a.length) return `<span class="jw-null">[]</span>`;
      if (a.every(x => x === null || typeof x !== "object")) {
        return `<div class="jw-chips">${a.map(x => `<span class="jw-chip">${escapeHtml(String(x))}</span>`).join("")}</div>`;
      }
      if (a.every(x => x && typeof x === "object" && !Array.isArray(x))) {
        const cols = [...new Set(a.flatMap(x => Object.keys(x)))];
        if (cols.length <= 7) {
          const cell = v => v !== null && typeof v === "object" ? escapeHtml(JSON.stringify(v).slice(0, 120)) : jwValue(v, depth);
          return `<div class="jw-table-wrap"><table class="jw-table"><thead><tr>${cols.map(c => `<th>${escapeHtml(humanKey(c))}</th>`).join("")}</tr></thead>
            <tbody>${a.map(row => `<tr>${cols.map(c => `<td>${cell(row[c])}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
        }
      }
      return `<div class="jw-list">${a.map(x => `<div class="jw-list-item">${jwValue(x, depth)}</div>`).join("")}</div>`;
    }
    function jwObject(o, depth) {
      const entries = Object.entries(o);
      if (!entries.length) return `<span class="jw-null">{}</span>`;
      const rows = entries.map(([k, v]) => {
        const nested = v && typeof v === "object" && (Array.isArray(v) ? v.some(x => x && typeof x === "object") : Object.keys(v).length);
        if (nested && !Array.isArray(v)) {
          return `<details class="jw-nested" ${depth < 1 ? "open" : ""}><summary>${escapeHtml(humanKey(k))} <span class="jw-count">${escapeHtml(t("w.keys", { n: Object.keys(v).length }))}</span></summary>${jwValue(v, depth)}</details>`;
        }
        return `<div class="jw-row"><div class="jw-key">${escapeHtml(humanKey(k))}</div><div class="jw-val">${jwValue(v, depth)}</div></div>`;
      }).join("");
      return `<div class="jw-obj">${rows}</div>`;
    }

    /* --- consensus review: verdict banner --- */
    function verdictBanner(md) {
      const m = String(md || "").match(/##\s*Verdict\s*\n+\s*([^\n#]+)/i);
      if (!m) return "";
      const line = m[1].toUpperCase();
      const approved = line.includes("APPROVED") && !line.includes("NEEDS_REVISION");
      return `<div class="jw-verdict ${approved ? "ok" : "bad"}"><span class="jw-verdict-icon">${approved ? "✓" : "↺"}</span>
        <div><div class="jw-kicker">${escapeHtml(t("w.verdict"))}</div><b>${escapeHtml(approved ? t("w.verdictApproved") : t("w.verdictRevision"))}</b></div></div>`;
    }
    /* Rich Markdown-Like Renderer */
    function renderMarkdown(md) {
      if (!md) return "<p style='color:var(--muted);'>Empty document.</p>";
      let src = String(md).replace(/\r\n/g, "\n");
      const codeBlocks = [];
      src = src.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, codeLang, code) => {
        const idx = codeBlocks.length;
        // JSON blocks become visuals (contract pipeline, ranking ladder, endpoint cards, …).
        const widget = (codeLang === "json" || (!codeLang && /^\s*[\[{]/.test(code))) ? jsonWidgetFromText(code) : null;
        const langBadge = codeLang ? `<span class="code-lang">${escapeHtml(codeLang)}</span>` : "";
        codeBlocks.push(widget || `<div class="code-wrap">${langBadge}<pre><code>${escapeHtml(code)}</code></pre></div>`);
        return `@@CODEBLOCK_${idx}@@`;
      });

      const lines = src.split("\n");
      const out = [];
      let listType = null; // "ul" | "ol" | null
      let inTable = false;

      function closeList() {
        if (listType) {
          out.push(listType === "ol" ? "</ol>" : "</ul>");
          listType = null;
        }
      }

      function inlineFmt(text) {
        let out = escapeHtml(text);
        out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
        out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
        out = out.replace(/~~([^~]+)~~/g, "<del>$1</del>");
        out = out.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, "$1<em>$2</em>");
        out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
        return out;
      }

      for (let i = 0; i < lines.length; i++) {
        const line = lines[i];
        const trimmed = line.trim();

        if (trimmed.startsWith("@@CODEBLOCK_")) {
          closeList();
          if (inTable) { out.push("</tbody></table>"); inTable = false; }
          const idx = Number(trimmed.replace(/[^0-9]/g, ""));
          out.push(codeBlocks[idx] || "");
          continue;
        }

        if (/^\|.*\|$/.test(trimmed)) {
          closeList();
          const cells = trimmed.slice(1, -1).split("|").map(c => c.trim());
          if (cells.every(c => /^:?-{2,}:?$/.test(c))) continue;
          if (!inTable) {
            inTable = true;
            out.push("<table><thead><tr>" + cells.map(c => `<th>${inlineFmt(c)}</th>`).join("") + "</tr></thead><tbody>");
          } else {
            out.push("<tr>" + cells.map(c => `<td>${inlineFmt(c)}</td>`).join("") + "</tr>");
          }
          continue;
        } else if (inTable) {
          out.push("</tbody></table>");
          inTable = false;
        }

        const taskMatch = trimmed.match(/^[-*]\s+\[( |x|X)\]\s+(.*)$/);
        if (taskMatch) {
          if (listType !== "ul") { closeList(); out.push("<ul>"); listType = "ul"; }
          const checked = taskMatch[1].toLowerCase() === "x" ? "checked disabled" : "disabled";
          out.push(`<li class="task-item"><input type="checkbox" ${checked}/> ${inlineFmt(taskMatch[2])}</li>`);
          continue;
        }

        if (/^[-*]\s+/.test(trimmed)) {
          if (listType !== "ul") { closeList(); out.push("<ul>"); listType = "ul"; }
          out.push(`<li>${inlineFmt(trimmed.replace(/^[-*]\s+/, ""))}</li>`);
          continue;
        }

        if (/^\d+\.\s+/.test(trimmed)) {
          if (listType !== "ol") { closeList(); out.push("<ol>"); listType = "ol"; }
          out.push(`<li>${inlineFmt(trimmed.replace(/^\d+\.\s+/, ""))}</li>`);
          continue;
        }

        closeList();

        if (/^#{1,4}\s+/.test(trimmed)) {
          const level = trimmed.match(/^(#{1,4})/)[1].length;
          out.push(`<h${level}>${inlineFmt(trimmed.replace(/^#{1,4}\s+/, ""))}</h${level}>`);
        } else if (/^>\s?/.test(trimmed)) {
          out.push(`<blockquote>${inlineFmt(trimmed.replace(/^>\s?/, ""))}</blockquote>`);
        } else if (/^---+$/.test(trimmed)) {
          out.push("<hr style='border:0;border-top:1px solid var(--border);margin:14px 0;'/>");
        } else if (trimmed === "") {
          out.push("");
        } else {
          out.push(`<p style="margin:6px 0;">${inlineFmt(trimmed)}</p>`);
        }
      }
      closeList();
      if (inTable) out.push("</tbody></table>");
      return out.join("\n");
    }

    /* =====================================================================
       Agent Network: persistent SVG graph, updated in place every tick so
       the CSS/rAF animations never restart when new telemetry arrives.
       ===================================================================== */
    const SVGNS = "http://www.w3.org/2000/svg";
    const NET_REDUCED = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const NET_KIND_COLORS = {
      assign: "#04adff", handoff: "#8f6ec5", approve: "#22c55e", reject: "#ef4444",
      error: "#ef4444", fallback: "#f59e0b", deliver: "#f73e9a", message: "#93c5fd", brief: "#fb7185",
    };
    const NET_STATUS_COLORS = {
      pending: "#475569", running: "#04adff", done: "#22c55e", fallback: "#f59e0b",
      error: "#ef4444", idle: "#64748b",
    };
    const NET_R = 30;
    const net = {
      ready: false, svg: null, defs: null, layers: {}, empty: null,
      nodes: new Map(), edges: new Map(), seen: new Set(), packets: [],
      width: 800, height: 440, clockOffset: 0, primed: false,
      issue: null, hubStatus: "idle", senderBusy: {}, landing: {}, globalBusy: 0,
      laneMeta: {}, laneOrder: [], laneSig: "",
      expandedLanes: new Set(), collapsedLanes: new Set((() => { try { return JSON.parse(localStorage.getItem("acp.foldedLanes") || "[]"); } catch (_) { return []; } })()), summaries: new Map(), laneCost: {},
    };

    function svgEl(tag, attrs, parent) {
      const el = document.createElementNS(SVGNS, tag);
      for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
      if (parent) parent.appendChild(el);
      return el;
    }

    function netTrunc(s, n) {
      s = String(s || "");
      return s.length > n ? s.slice(0, n - 1) + "…" : s;
    }

    function netInit() {
      const stage = document.getElementById("net-stage");
      const svg = svgEl("svg", { role: "img", "aria-label": "Live agent interaction network" });
      stage.appendChild(svg);
      const defs = svgEl("defs", {}, svg);
      const glow = svgEl("filter", { id: "net-glow", x: "-100%", y: "-100%", width: "300%", height: "300%" }, defs);
      svgEl("feGaussianBlur", { stdDeviation: "3", result: "blur" }, glow);
      const merge = svgEl("feMerge", {}, glow);
      svgEl("feMergeNode", { in: "blur" }, merge);
      svgEl("feMergeNode", { in: "SourceGraphic" }, merge);
      net.svg = svg;
      net.defs = defs;
      // Everything lives in one "world" group; the camera (pan/zoom) is a single transform on it.
      const world = net.world = svgEl("g", { class: "net-world" }, svg);
      net.layers.lanes = svgEl("g", {}, world);
      net.layers.edges = svgEl("g", {}, world);
      net.layers.packets = svgEl("g", {}, world);
      net.layers.shelf = svgEl("g", {}, world);
      net.layers.nodes = svgEl("g", {}, world);
      net.layers.bubbles = svgEl("g", {}, world);
      net.layers.acts = svgEl("g", { class: "net-acts" }, world);  // above the bubbles: icons are never hidden
      net.acts = [];
      net.empty = svgEl("text", { class: "net-empty", "text-anchor": "middle" }, svg);
      net.empty.textContent = t("net.waiting");

      const resize = () => {
        const r = stage.getBoundingClientRect();
        net.vw = Math.max(320, r.width);
        net.vh = Math.max(260, r.height);
        net.width = net.vw;                                   // world width = viewport width (layout columns)
        net.height = Math.max(net.vh, net.worldH || 0);       // world height grows with the lanes
        svg.setAttribute("viewBox", `0 0 ${net.vw} ${net.vh}`);
        net.empty.setAttribute("x", net.vw / 2);
        net.empty.setAttribute("y", net.vh / 2 + 70);
        netLayout();
        camKick();
      };
      if (window.ResizeObserver) new ResizeObserver(resize).observe(stage);
      else window.addEventListener("resize", resize);
      resize();
      initFun();
      netInitMoveTo();
      initCamera();
      initAgentPop();
      initThoughts();
      initVoices();
      net.ready = true;
      // Only render while the pane is on screen (other tabs/views, minimised window → no work at all).
      if (window.IntersectionObserver) {
        new IntersectionObserver(es => { net.visible = es.some(e => e.isIntersecting); if (net.visible) netKick(); }).observe(stage);
      }
      document.addEventListener("visibilitychange", netKick);
      const blur = () => document.documentElement.classList.toggle("blurred", !document.hasFocus());
      window.addEventListener("blur", blur);
      window.addEventListener("focus", () => { blur(); netKick(); });
      requestAnimationFrame(netLoop);
    }

    /* Frame scheduler: up to 30 fps while something moves, ~4 fps when the scene is at rest. */
    function setA(el, k, v) {
      const c = el.__a || (el.__a = {});
      if (c[k] !== v) { c[k] = v; el.setAttribute(k, v); }
    }
    function netKick() { net.kick = true; }

    /* Click an agent, then click anywhere on the grid: it walks there (glides with effects off).
       Click it again to send it back; Esc cancels. */
    function netMoveMode(on) {
      const stage = document.getElementById("net-stage");
      if (stage) stage.classList.toggle("move-armed", !!on);
    }
    function netUpdateResetBtn() {
      const btn = document.getElementById("net-reset-pos");
      if (btn) btn.hidden = ![...net.nodes.values()].some(n => n.userPos);
    }
    function netResetPositions() {
      for (const n of net.nodes.values()) n.userPos = null;
      net.moveKey = null;
      netMoveMode(false);
      netUpdateResetBtn();
      playSound(fun.enabled ? "fold" : "tap");
      netKick();
    }
    function netInitMoveTo() {
      const stage = document.getElementById("net-stage");
      const btn = document.createElement("button");
      btn.id = "net-reset-pos";
      btn.className = "net-reset-pos";
      btn.type = "button";
      btn.hidden = true;
      btn.textContent = t("move.reset");
      btn.title = t("move.resetTip");
      btn.onclick = ev => { ev.stopPropagation(); netResetPositions(); };
      stage.appendChild(btn);
      net.svg.addEventListener("click", ev => {
        if (!net.moveKey || ev.target.closest(".net-node, .net-summary, .net-band-fold")) return;
        const n = net.nodes.get(net.moveKey);
        if (!n || n.collapsed) { net.moveKey = null; netMoveMode(false); return; }
        if (cam.dragged) return;
        const wp = netToWorld(ev.clientX, ev.clientY);
        const x = Math.max(NET_R + 8, Math.min(net.width - NET_R - 8, wp.x));
        const y = Math.max(NET_R + 8, Math.min(net.height - NET_R - 30, wp.y));
        n.userPos = { x, y };
        netUpdateResetBtn();
        netRipple(ev);
        const mark = svgEl("circle", { class: "net-move-target", cx: x.toFixed(1), cy: y.toFixed(1), r: NET_R + 6 }, net.layers.bubbles);
        setTimeout(() => mark.remove(), 1600);
        playSound(fun.enabled ? "unfold" : "tap");
        netKick();
      });
      document.addEventListener("keydown", ev => {
        if (ev.key === "Escape" && net.moveKey) { net.moveKey = null; netMoveMode(false); }
      });
    }
    /* ---------- camera: drag to pan, pinch / ⌘+scroll to zoom, click an agent to fly to it ---------- */
    const cam = { x: 0, y: 0, k: 1, tx: 0, ty: 0, tk: 1, auto: true, follow: null, followK: 1.75, saved: null,
                  engaged: false, dragged: false, hintSeen: store("orcha.camHint") === "1" };
    function camKick() { netKick(); }
    function camStr() { return `translate(${cam.x.toFixed(2)},${cam.y.toFixed(2)}) scale(${cam.k.toFixed(4)})`; }
    function camMoving() { return Math.abs(cam.tx - cam.x) > 0.3 || Math.abs(cam.ty - cam.y) > 0.3 || Math.abs(cam.tk - cam.k) > 0.0005; }
    function netToWorld(cx, cy) {
      const r = net.svg.getBoundingClientRect();
      return { x: (cx - r.left - cam.x) / cam.k, y: (cy - r.top - cam.y) / cam.k };
    }
    function camDrawerW() {
      const wrap = document.querySelector(".net-wrap");
      const side = document.getElementById("net-side");
      return wrap && wrap.classList.contains("drawer-open") && side ? side.getBoundingClientRect().width : 0;
    }
    function camFit() {
      const W = net.width, H = Math.max(net.worldH || net.vh, 200), vw = net.vw, vh = net.vh;
      const k = Math.max(0.5, Math.min(1, vw / W, vh / H));
      return { k, x: (vw - W * k) / 2, y: H * k <= vh ? (vh - H * k) / 2 : 0 };
    }
    function camSetTarget(x, y, k) {
      cam.tk = Math.max(0.3, Math.min(3, k));
      cam.tx = x; cam.ty = y;
      camKick();
    }
    function camZoomAt(sx, sy, factor, instant) {
      const k = Math.max(0.3, Math.min(3, cam.tk * factor));
      const wx = (sx - cam.tx) / cam.tk, wy = (sy - cam.ty) / cam.tk;
      cam.auto = false; cam.follow = null;
      camSetTarget(sx - wx * k, sy - wy * k, k);
      if (instant) { cam.x = cam.tx; cam.y = cam.ty; cam.k = cam.tk; camApply(); }
      camUi();
    }
    function camFocus(key) {
      const n = net.nodes.get(key);
      if (!n || n.collapsed) return;
      if (!cam.follow && !cam.saved) cam.saved = { auto: cam.auto, x: cam.tx, y: cam.ty, k: cam.tk };
      cam.follow = key;
      cam.followK = Math.max(1.6, Math.min(2.2, cam.tk * 1.4));
      camKick(); camUi();
    }
    function camRelease() {
      cam.follow = null;
      const s = cam.saved; cam.saved = null;
      if (s && !s.auto) { cam.auto = false; camSetTarget(s.x, s.y, s.k); } else cam.auto = true;
      camKick(); camUi();
    }
    function camTick(f) {
      if (!net.world) return;
      if (cam.follow) {
        const n = net.nodes.get(cam.follow);
        if (!n || n.collapsed || n.x == null) cam.follow = null;
        else {
          const visW = net.vw - camDrawerW();
          // line-rider mode: a message from or to the selected agent takes the camera along its way
          const ride = net.packets.find(p => p.kind === "msg" && p.pos && !p.landed && (p.edge.a === cam.follow || p.edge.b === cam.follow));
          const k = ride ? cam.followK * 0.82 : cam.followK;
          const fx = ride ? ride.pos.x : n.x, fy = ride ? ride.pos.y : n.y;
          cam.riding = !!ride;
          cam.tk = k; cam.tx = visW / 2 - fx * k; cam.ty = net.vh / 2 + 18 - fy * k;
        }
      } else if (cam.auto) {
        const fit = camFit();
        cam.tk = fit.k; cam.tx = fit.x; cam.ty = fit.y;
      }
      const e = NET_REDUCED ? 1 : Math.min(1, (cam.riding ? 0.09 : 0.13) * f);
      cam.x += (cam.tx - cam.x) * e; cam.y += (cam.ty - cam.y) * e; cam.k += (cam.tk - cam.k) * e;
      if (!camMoving()) { cam.x = cam.tx; cam.y = cam.ty; cam.k = cam.tk; }
      camApply();
    }
    function camApply() {
      const str = camStr();
      setA(net.world, "transform", str);
      if (grid.patBase) { setA(grid.patBase, "patternTransform", str); setA(grid.patLit, "patternTransform", str); }
      if (grid.spotG) setA(grid.spotG, "transform", str);
      const z = document.getElementById("cam-zoom");
      const pct = Math.round(cam.k * 100) + "%";
      if (z && z.textContent !== pct) z.textContent = pct;
    }
    function camUi() {
      const fit = document.getElementById("cam-fit");
      if (fit) fit.classList.toggle("on", cam.auto && !cam.follow);
    }
    function initCamera() {
      const stage = document.getElementById("net-stage");
      const svg = net.svg;
      const ctl = document.createElement("div");
      ctl.className = "cam-ctl";
      ctl.innerHTML = `<button type="button" id="cam-out" title="${escapeHtml(t("cam.out"))}">−</button>`
        + `<span id="cam-zoom" class="mono">100%</span>`
        + `<button type="button" id="cam-in" title="${escapeHtml(t("cam.in"))}">+</button>`
        + `<button type="button" id="cam-fit" class="on" title="${escapeHtml(t("cam.fitTip"))}">⤢ ${escapeHtml(t("cam.fit"))}</button>`;
      stage.appendChild(ctl);
      const hint = document.createElement("div");
      hint.className = "cam-hint" + (cam.hintSeen ? " gone" : "");
      hint.textContent = t("cam.hint");
      stage.appendChild(hint);
      const seen = () => { if (!cam.hintSeen) { cam.hintSeen = true; store("orcha.camHint", "1"); hint.classList.add("gone"); } };
      const center = () => ({ x: (net.vw - camDrawerW()) / 2, y: net.vh / 2 });
      ctl.addEventListener("pointerdown", ev => ev.stopPropagation());
      document.getElementById("cam-in").onclick = () => { const c = center(); camZoomAt(c.x, c.y, 1.25); playSound("tap"); };
      document.getElementById("cam-out").onclick = () => { const c = center(); camZoomAt(c.x, c.y, 0.8); playSound("tap"); };
      document.getElementById("cam-fit").onclick = () => { cam.auto = true; cam.follow = null; cam.saved = null; camKick(); camUi(); playSound("fold"); };
      document.getElementById("cam-zoom").onclick = () => { const c = center(); camZoomAt(c.x, c.y, 1 / cam.tk); };
      // Drag on empty canvas = pan (a click without movement still works for "walk here").
      let drag = null;
      svg.addEventListener("pointerdown", ev => {
        cam.engaged = true;
        if (ev.button !== 0 && ev.button !== 1) return;
        if (ev.button === 0 && ev.target.closest(".net-node, .net-summary, .net-band-fold, .net-band-gh, a")) return;
        drag = { id: ev.pointerId, sx: ev.clientX, sy: ev.clientY, x: cam.tx, y: cam.ty, moved: false };
        cam.dragged = false;
      });
      svg.addEventListener("pointermove", ev => {
        if (!drag || ev.pointerId !== drag.id) return;
        const dx = ev.clientX - drag.sx, dy = ev.clientY - drag.sy;
        if (!drag.moved && Math.hypot(dx, dy) < 5) return;
        if (!drag.moved) { drag.moved = true; svg.setPointerCapture(ev.pointerId); stage.classList.add("panning"); seen(); }
        cam.auto = false; cam.follow = null;
        cam.tx = cam.x = drag.x + dx; cam.ty = cam.y = drag.y + dy;
        camApply(); camUi(); netKick();
      });
      const end = ev => {
        if (!drag || ev.pointerId !== drag.id) return;
        if (drag.moved) { cam.dragged = true; setTimeout(() => { cam.dragged = false; }, 0); }
        stage.classList.remove("panning");
        drag = null;
      };
      svg.addEventListener("pointerup", end);
      svg.addEventListener("pointercancel", end);
      stage.addEventListener("pointerleave", () => { cam.engaged = false; });
      // Pinch (trackpad) or ⌘/Ctrl + scroll zooms; plain scroll pans once you have clicked into the canvas,
      // otherwise it scrolls the page as usual.
      stage.addEventListener("wheel", ev => {
        const r = svg.getBoundingClientRect();
        if (ev.ctrlKey || ev.metaKey) {
          ev.preventDefault();
          camZoomAt(ev.clientX - r.left, ev.clientY - r.top, Math.exp(-ev.deltaY * (ev.deltaMode ? 0.05 : 0.0022)), true);
          seen();
          return;
        }
        if (!cam.engaged) return;
        ev.preventDefault();
        cam.auto = false; cam.follow = null;
        const m = ev.deltaMode ? 30 : 1;
        cam.tx = cam.x = cam.x - (ev.shiftKey ? ev.deltaY : ev.deltaX) * m;
        cam.ty = cam.y = cam.y - (ev.shiftKey ? 0 : ev.deltaY) * m;
        camApply(); camUi(); netKick(); seen();
      }, { passive: false });
      document.addEventListener("keydown", ev => {
        if (ev.target && /input|select|textarea/i.test(ev.target.tagName)) return;
        if (!stage.matches(":hover")) return;
        const c = center();
        if (ev.key === "+" || ev.key === "=") camZoomAt(c.x, c.y, 1.25);
        else if (ev.key === "-") camZoomAt(c.x, c.y, 0.8);
        else if (ev.key === "0") { cam.auto = true; cam.follow = null; camKick(); camUi(); }
      });
    }

    /* Click feedback inside the network: an expanding ring where the pointer hit. */
    function netRipple(ev) {
      if (!net.svg || NET_REDUCED) return;
      const wp = netToWorld(ev.clientX, ev.clientY);
      const c = svgEl("circle", { class: "net-ripple", cx: wp.x.toFixed(1), cy: wp.y.toFixed(1), r: 6 }, net.layers.bubbles);
      setTimeout(() => c.remove(), 650);
    }
    function netBusy() {
      if (net.kick || fun.enabled || net.packets.length || camMoving() || mod.speaking || net.acts.length) return true;
      for (const n of net.nodes.values()) {
        if (n.moving) return true;
        if (Math.abs((n.bubbleFull ? 1 : 0) - n.bubbleOpacity) > 0.02) return true;
        if (n.bubbleFull && n.bubbleShown < n.bubbleFull.length) return true;
      }
      return gridBusy();
    }
    function netLoop(now) {
      requestAnimationFrame(netLoop);
      if (net.visible === false || document.hidden) return;
      // Many agents on screen: 20 fps keeps motion smooth enough at a third less work.
      let visible = 0;
      for (const n of net.nodes.values()) if (!n.parked) visible++;
      // Window not focused (you are working elsewhere): 6 fps keeps it alive without costing the machine.
      const focused = document.hasFocus();
      const gap = !focused ? (netBusy() ? 166 : 1000) : netBusy() ? 1000 / (visible > 24 ? 20 : 30) : 250;
      if (now - (net.lastFrame || 0) < gap - 2) return;
      net.dtf = Math.min(4, Math.max(0.5, (now - (net.lastFrame || now - 16.7)) / 16.7));  // frames @60 Hz since last
      net.lastFrame = now;
      net.kick = false;
      netTick(now);
    }

    /* ---------- nodes ---------- */

    // Parallel issues: agent keys are prefixed per lane, e.g. "i42--worker-task-1".
    const HUBS = new Set(["zed", "horizon"]);
    const isHub = k => HUBS.has(k);
    function laneOf(key) { const i = key.indexOf("--"); return i > 0 ? key.slice(0, i + 2) : ""; }
    function roleOf(key) { const i = key.indexOf("--"); return i > 0 ? key.slice(i + 2) : key; }

    function fmtUsd(v) {
      v = Number(v || 0);
      return "$" + (v < 0.01 ? v.toFixed(3) : v < 10 ? v.toFixed(2) : v.toFixed(1));
    }

    function netColumn(fullKey) {
      const key = roleOf(fullKey);
      if (key === "zed" || key === "horizon") return 0;
      if (key === "scout" || key === "curator") return 1;
      if (key === "arbiter") return 2;
      if (key.startsWith("mentor-")) return 2.52;
      if (key === "herald") return 1.55;
      if (key === "steward") return 2;
      if (key.startsWith("worker-")) return 3.22;
      if (key === "consensus") return 4.15;
      if (key === "github") return 5;
      return 3;
    }

    function netHexPath(r) {
      const pts = [];
      for (let i = 0; i < 6; i++) {
        const a = Math.PI / 6 + (i * Math.PI) / 3;
        pts.push(`${(r * Math.cos(a)).toFixed(1)},${(r * Math.sin(a)).toFixed(1)}`);
      }
      return "M" + pts.join("L") + "Z";
    }

    // Role symbols (stroke icons on a 24×24 grid) shown in the avatar's lower-left corner.
    const PERSONA_META = {
      developer:  ["#6366f1", "M16 18l6-6-6-6M8 6l-6 6 6 6"],
      designer:   ["#ec4899", "M12 19l7-7 3 3-7 7-3-3zM18 13l-1.5-7.5L2 2l3.5 14.5L13 18l5-5zM2 2l7.6 7.6M9 11a2 2 0 1 0 4 0a2 2 0 1 0-4 0"],
      optimizer:  ["#f59e0b", "M13 2L3 14h9l-1 8 10-12h-9l1-8z"],
      tester:     ["#14b8a6", "M9 3h6M10 3v6l-5.5 9.5A2 2 0 0 0 6.2 21.5h11.6a2 2 0 0 0 1.7-3L14 9V3M7 15h10"],
      guardian:   ["#a855f7", "M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10zM9 12l2 2 4-4"],
      writer:     ["#38bdf8", "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8zM14 2v6h6M16 13H8M16 17H8"],
      integrator: ["#84cc16", "M4 6a8 3 0 1 0 16 0a8 3 0 1 0-16 0M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"],
      scout:      ["#94a3b8", "M11 3a8 8 0 1 0 0 16a8 8 0 1 0 0-16zM21 21l-4.3-4.3"],
      arbiter:    ["#eab308", "M12 3v18M7 21h10M4 7h16M7 7l-3 7a3 3 0 0 0 6 0zM17 7l-3 7a3 3 0 0 0 6 0z"],
      consensus:  ["#10b981", "M22 11.1V12a10 10 0 1 1-5.9-9.1M22 4L12 14l-3-3"],
      github:     ["#cbd5e1", "M22 2L11 13M22 2l-7 20-4-9-9-4 20-7z"],
      steward:    ["#c084fc", "M20.6 13.4l-7.2 7.2a2 2 0 0 1-2.8 0L2 12V2h10l8.6 8.6a2 2 0 0 1 0 2.8zM7 7h.01"],
      herald:     ["#fb7185", "M3 11v2a1 1 0 0 0 1 1h2l5 4V6L6 10H4a1 1 0 0 0-1 1zM15 8.5a4.5 4.5 0 0 1 0 7M18 5.5a8.5 8.5 0 0 1 0 13"],
      curator:    ["#f472b6", "M15 4V2M15 16v-2M8 9h2M20 9h2M17.8 11.8L19 13M15 9h.01M17.8 6.2L19 5M3 21l9-9M12.2 6.2L11 5"],
      mentor:     ["#38bdf8", "M12 2a7 7 0 0 1 7 7c0 2.6-1.4 4.8-3.5 6v2a1 1 0 0 1-1 1h-5a1 1 0 0 1-1-1v-2C6.4 13.8 5 11.6 5 9a7 7 0 0 1 7-7zM9 21h6"],
    };
    const WORKER_PERSONAS = ["developer", "designer", "optimizer", "tester", "guardian", "writer", "integrator"];
    function personaOf(a) {
      if (a && PERSONA_META[a.persona]) return a.persona;
      const role = roleOf(String((a && a.key) || ""));
      if (PERSONA_META[role]) return role;
      if (role.startsWith("mentor-")) return "mentor";
      if (!role.startsWith("worker-")) return null;
      const first = String((a && a.role) || "").split(" ")[0].toLowerCase();   // older runs: "Worker Max"
      return WORKER_PERSONAS.includes(first) ? first : "developer";
    }
    function personaIconSvg(persona, size) {
      const m = PERSONA_META[persona];
      if (!m) return "";
      return `<svg viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="${m[0]}" stroke-width="2.2" `
        + `stroke-linecap="round" stroke-linejoin="round"><path d="${m[1]}"/></svg>`;
    }

    function netCreateNode(key) {
      const g = svgEl("g", { class: "net-node pending" }, net.layers.nodes);
      if (!isHub(key)) {
        g.style.cursor = "pointer";
        g.addEventListener("click", ev => {
          ev.stopPropagation();
          netRipple(ev);
          // Clicking the agent that is already "picked up" sends it back to its place (or closes its pop-up).
          if (net.moveKey === key && node.userPos) { node.userPos = null; net.moveKey = null; netMoveMode(false); netUpdateResetBtn(); playSound("toggleOff"); netKick(); return; }
          if (net.moveKey === key && ui.popOpen) { net.moveKey = null; netMoveMode(false); closeAgentPop(); return; }
          playSound("select");
          selectAgent(key, true);
          net.moveKey = key;
          netMoveMode(true);
        });
        g.addEventListener("pointerenter", () => playSound("hover"));
      }
      svgEl("circle", { class: "net-sel", r: NET_R + 12 }, g);
      // "body" carries the orb (+ limbs) and bobs; labels are siblings and never move.
      const body = svgEl("g", { class: "net-body" }, g);
      const halo1 = svgEl("circle", { class: "net-halo", r: NET_R + 5 }, body);
      const halo2 = svgEl("circle", { class: "net-halo h2", r: NET_R + 5 }, body);
      svgEl("circle", { class: "net-track", r: NET_R + 5, fill: "none", "stroke-width": 4 }, body);
      const ring = svgEl("circle", {
        class: "net-ring", r: NET_R + 5, fill: "none", "stroke-width": 4,
        "stroke-linecap": "round", transform: "rotate(-90)",
      }, body);
      const core = svgEl("circle", { class: "net-core", r: NET_R, fill: "#121824" }, body);
      let img = null;
      if (key === "horizon") {
        // The end-node: a sun on the horizon line — the next round rises from here.
        var sun = svgEl("g", { class: "horizon-icon" }, body);
        svgEl("path", { class: "hz-sun", d: "M-12 4 A12 12 0 0 1 12 4 Z" }, sun);
        for (let i = 0; i < 5; i++) {
          const a = Math.PI + (i + 1) * Math.PI / 6;
          svgEl("line", { class: "hz-ray", x1: (16 * Math.cos(a)).toFixed(1), y1: (4 + 16 * Math.sin(a)).toFixed(1),
                          x2: (21 * Math.cos(a)).toFixed(1), y2: (4 + 21 * Math.sin(a)).toFixed(1) }, sun);
        }
        svgEl("line", { class: "hz-line", x1: -19, y1: 7, x2: 19, y2: 7 }, sun);
        svgEl("line", { class: "hz-line thin", x1: -13, y1: 12, x2: 13, y2: 12 }, sun);
      } else if (key === "zed") {
        var hex = svgEl("path", { d: netHexPath(15), fill: "rgba(4,173,255,0.12)", stroke: "#04adff", "stroke-width": 2.5 }, body);
        svgEl("circle", { r: 4.5, fill: "#04adff", filter: "url(#net-glow)" }, body);
      } else {
        const clipId = "netclip-" + key.replace(/[^a-z0-9_-]/gi, "_");
        const clip = svgEl("clipPath", { id: clipId }, net.defs);
        svgEl("circle", { r: NET_R - 2 }, clip);
        img = svgEl("image", {
          x: -(NET_R - 2), y: -(NET_R - 2), width: 2 * (NET_R - 2), height: 2 * (NET_R - 2),
          "clip-path": `url(#${clipId})`, preserveAspectRatio: "xMidYMid slice",
        }, body);
      }
      const badge = svgEl("g", { transform: `translate(${NET_R - 4},${-(NET_R - 4)})` }, body);
      const badgeCircle = svgEl("circle", { class: "net-badge-ring", r: 9, "stroke-width": 2 }, badge);
      const badgeText = svgEl("text", { class: "net-badge-text", "text-anchor": "middle", y: 4 }, badge);
      const coin = svgEl("g", { class: "net-coin", transform: `translate(${-(NET_R - 2)},${-(NET_R - 4)})`, display: "none" }, body);
      const coinPill = svgEl("rect", { class: "coin-pill", x: -40, y: -8.5, width: 40, height: 17, rx: 8.5 }, coin);
      const coinAmt = svgEl("text", { class: "coin-amt", x: -11, y: 3.8, "text-anchor": "end" }, coin);
      const coinFace = svgEl("g", { class: "coin-face" }, coin);
      svgEl("circle", { r: 8.5 }, coinFace);
      svgEl("circle", { class: "rim", r: 6.2 }, coinFace);
      const coinGlyph = svgEl("text", { class: "coin-glyph", y: 3.6, "text-anchor": "middle" }, coinFace);
      coinGlyph.textContent = "$";
      const coinTitle = svgEl("title", {}, coin);
      const pbadge = svgEl("g", { class: "net-persona", transform: `translate(${-(NET_R - 3)},${NET_R - 3})`, display: "none" }, body);
      const pbadgeCircle = svgEl("circle", { r: 10.5, "stroke-width": 1.8 }, pbadge);
      const pbadgeIcon = svgEl("path", {
        transform: "translate(-6.3,-6.3) scale(0.525)", fill: "none", "stroke-width": 2.6,
        "stroke-linecap": "round", "stroke-linejoin": "round",
      }, pbadge);
      const pbadgeTitle = svgEl("title", {}, pbadge);
      const lab = isHub(key) ? 0 : 11;  // room for the little legs
      const label = svgEl("text", { class: "net-label", "text-anchor": "middle", y: NET_R + 22 + lab }, g);
      const sub = svgEl("text", { class: "net-sub", "text-anchor": "middle", y: NET_R + 36 + lab }, g);
      const title = svgEl("title", {}, g);

      const bubble = svgEl("g", { class: "net-bubble", opacity: 0 }, net.layers.bubbles);
      const bubbleRect = svgEl("rect", { rx: 4, ry: 4, height: 30 }, bubble);
      const bubbleTail = svgEl("path", { d: "M-7 0 L0 9 L7 0 Z" }, bubble);
      const bubbleHead = svgEl("text", { class: "net-bubble-head", y: 17.5 }, bubble);
      const bubbleText = svgEl("text", { class: "net-bubble-text", y: 19.5 }, bubble);

      const hub = net.nodes.get("zed");
      const node = {
        key, g, body, halo1, halo2, ring, core, img, badge, badgeCircle, badgeText, label, sub, title, bubbleHead,
        pbadge, pbadgeCircle, pbadgeIcon, pbadgeTitle, persona: null,
        coin, coinPill, coinAmt, coinFace, coinTitle, cost: 0,
        bubble, bubbleRect, bubbleTail, bubbleText,
        x: hub && hub.x != null ? hub.x : null, y: hub && hub.y != null ? hub.y : null,
        tx: 0, ty: 0, status: "pending", seed: null, bubbleFull: "", bubbleT0: 0, hitUntil: 0,
        bubbleOpacity: 0,
      };
      if (key === "zed") node.hex = hex;
      else if (key === "horizon") node.sun = sun;
      else funRig(node);
      net.nodes.set(key, node);
      return node;
    }

    function netRemoveNode(key) {
      const n = net.nodes.get(key);
      if (!n) return;
      if (n.pinnedActs) { n.pinnedActs.forEach(p => p.g && p.g.remove()); n.pinnedActs = []; }
      n.g.remove();
      n.bubble.remove();
      if (n.thought) n.thought.remove();
      const clip = document.getElementById("netclip-" + key.replace(/[^a-z0-9_-]/gi, "_"));
      if (clip) clip.remove();
      net.nodes.delete(key);
    }

    const HZ_STATUS = { running: "running", checking: "running", next: "running", clear: "done", waiting: "fallback", stopped: "pending", idle: "pending" };
    const HZ_SOUND = { next: "roundStart", clear: "horizonClear", waiting: "waiting", checking: "probe" };
    function netUpdateHorizon(n, hz) {
      if (!n) return;
      const sig = hz.state + "|" + hz.text;
      const first = n.hzSig === undefined;
      if (sig !== n.hzSig) {
        n.hzSig = sig;
        if (!first && HZ_SOUND[hz.state]) playSound(HZ_SOUND[hz.state]);
        if (!first && hz.state === "clear" && typeof funConfetti === "function" && fun.enabled) funConfetti(n.x, n.y);
        n.hzSayUntil = performance.now() + (["checking", "next", "waiting"].includes(hz.state) ? 1e9 : 12000);
      }
      const say = performance.now() < (n.hzSayUntil || 0) ? (hz.text || "") : "";
      let task = hz.text || "";
      if (hz.until && hz.until * 1000 > Date.now()) task += ` · ${fmtClock(hz.until * 1000)}`;
      netUpdateNode(n, {
        status: HZ_STATUS[hz.state] || "pending", pct: 100, role: t("horizon.name"),
        agent: hz.round ? t("horizon.round", { n: hz.round }) : t("horizon.sub"), task, live: say,
      });
      n.g.classList.toggle("hz-" + hz.state, true);
      ["running", "checking", "next", "clear", "waiting", "stopped", "idle"].forEach(s => s !== hz.state && n.g.classList.remove("hz-" + s));
    }

    /* ---------- what an agent is doing: task card + floating context icons ---------- */
    const FILE_ICON = [
      [/(^|\/)(tests?|spec|__tests__)\/|\.(test|spec)\.[jt]sx?$|Test\.php$/i, "🧪", "test file"],
      [/\.php$/i, "🐘", "PHP"], [/\.(s?css|less)$/i, "🎨", "CSS"], [/\.(m?[jt]sx?|vue|svelte)$/i, "📜", "JavaScript"],
      [/\.(md|txt|rst)$/i, "📝", "text"], [/\.(json|ya?ml|toml|xml|neon)$/i, "🧾", "config"], [/\.(html?|twig|blade\.php)$/i, "🧱", "markup"],
      [/\.(png|jpe?g|gif|svg|webp|ico)$/i, "🖼️", "image"], [/\.(po|pot|mo)$/i, "🌍", "translation"], [/\.(sh|bash|zsh)$/i, "⌨️", "script"],
      [/\.sql$/i, "🗄️", "SQL"], [/(^|\/)(package(-lock)?\.json|composer\.(json|lock))$/i, "📦", "dependencies"],
    ];
    const SHELL_ICON = [
      [/\b(phpunit|pest|jest|vitest|playwright|pytest|cypress|mocha)\b|\b(npm|yarn|pnpm)( run)? test\b|\bcomposer test\b/i, "🧪", "running tests"],
      [/\b(eslint|phpcs|phpstan|psalm|stylelint|prettier|lint)\b/i, "🧹", "linting"],
      [/\b(npm|yarn|pnpm)\s+(i|install|ci|add)\b|\bcomposer (install|require|update)\b/i, "📦", "installing packages"],
      [/\b(vite|webpack|esbuild|rollup|tsc)\b|\b(npm|yarn|pnpm)( run)? build\b/i, "🏗️", "building"],
      [/\bgit\s+commit\b/i, "💾", "committing"], [/\bgit\s+push\b/i, "🚀", "pushing"],
      [/\bgit\s+(diff|log|show|blame|status)\b/i, "🌿", "looking at git history"], [/\bgit\b/i, "🌿", "git"],
      [/\b(grep|rg|ag|ack|fd|find)\b/i, "🔍", "searching"], [/\b(curl|wget|http)\b/i, "🌐", "web request"],
      [/\bwp\s/i, "🧩", "WP-CLI"], [/\bcomposer\b/i, "🎼", "Composer"], [/\bphp\b/i, "🐘", "PHP"], [/\bdocker\b/i, "🐳", "Docker"],
      [/\b(node|deno|bun)\b/i, "📜", "JavaScript"], [/\b(python3?|pip)\b/i, "🐍", "Python"],
      [/^\s*(cat|head|tail|less|ls|tree|wc|sed -n)\b/i, "📂", "reading files"], [/\b(rm|mv|cp|mkdir|touch)\b/i, "🗂️", "moving files"],
    ];
    const PERSONA_START = { developer: "🛠️", tester: "🧪", designer: "🎨", docs: "📝", security: "🛡️", performance: "⚡", writer: "✍️",
                            curator: "🧹", scout: "🧭", arbiter: "⚖️", mentor: "🎓", herald: "📣", steward: "🏷️" };
    function fileOf(text) { const m = String(text || "").match(/[\w@./-]+\.[A-Za-z0-9]{1,6}\b/); return m ? m[0] : ""; }
    function fileBadge(text) { const f = fileOf(text); const hit = f && FILE_ICON.find(([re]) => re.test(f)); return hit ? [hit[1], hit[2], f] : null; }
    /* One action → [main icon, corner badge or "", tooltip] */
    function actIcon(ev) {
      const tool = String(ev.tool || "").toLowerCase(), text = String(ev.text || "");
      if (ev.kind === "thought") return ["💭", "", L("thinking", "denkt nach")];
      if (ev.kind === "fail") return ["⚠️", "", L("a step failed", "ein Schritt schlug fehl") + (text ? ": " + text.slice(0, 60) : "")];
      const fb = fileBadge(text);
      if (/^(edit|write|multiedit|apply_patch|str_replace|create|notebookedit|patch)/.test(tool) || tool === "edit")
        return ["✏️", fb ? fb[0] : "", L("editing ", "bearbeitet ") + (fb ? fb[2] : text.slice(0, 50))];
      if (/^(read|view|open|cat)/.test(tool)) return ["📖", fb ? fb[0] : "", L("reading ", "liest ") + (fb ? fb[2] : text.slice(0, 50))];
      if (/^(grep|glob|search|find|ls)/.test(tool)) return ["🔍", "", L("searching ", "sucht ") + text.slice(0, 50)];
      if (/web|fetch|browse/.test(tool)) return ["🌐", "", L("looking something up", "schlägt etwas nach")];
      if (/todo/.test(tool)) return ["📋", "", L("planning steps", "plant Schritte")];
      if (/^(task|agent)/.test(tool)) return ["🤖", "", L("asking a helper", "fragt einen Helfer")];
      if (tool.startsWith("mcp")) return ["🔌", "", tool];
      if (/bash|shell|exec|command|run|terminal/.test(tool) || !tool) {
        const hit = SHELL_ICON.find(([re]) => re.test(text));
        return [hit ? hit[1] : "⌨️", fb && !hit ? fb[0] : "", (hit ? hit[2] : L("shell", "Shell")) + ": " + text.slice(0, 60)];
      }
      return ["⚙️", fb ? fb[0] : "", `${ev.tool}: ${text.slice(0, 50)}`];
    }
    function spawnAct(n, icon, badge, tip, delay) {
      if (!n || n.collapsed || n.parked || !net.layers.acts) return;
      // Keep a persistent rail of up to 3 recent action icons visible in normal view alongside the floating burst
      n.pinnedActs = n.pinnedActs || [];
      const sig = icon + "|" + badge + "|" + tip;
      if (!n.pinnedActs.some(p => p.sig === sig)) {
        const gPin = svgEl("g", { class: "net-act net-act-pinned", opacity: 0.96 }, net.layers.acts);
        svgEl("circle", { r: 11.5 }, gPin);
        const mPin = svgEl("text", { class: "act-main", y: 4.5, style: "font-size:12.5px" }, gPin);
        mPin.textContent = icon;
        if (badge) { const bPin = svgEl("text", { class: "act-badge", x: 8, y: 11 }, gPin); bPin.textContent = badge; }
        svgEl("title", {}, gPin).textContent = tip || "";
        n.pinnedActs.push({ sig, g: gPin, ts: performance.now() });
        while (n.pinnedActs.length > 3) {
          const old = n.pinnedActs.shift();
          if (old && old.g) old.g.remove();
        }
      }
      if (net.acts.filter(a => a.n === n).length >= 4) return;  // never a swarm
      const g = svgEl("g", { class: "net-act", opacity: 0 }, net.layers.acts);
      svgEl("circle", { r: 13 }, g);
      const main = svgEl("text", { class: "act-main", y: 5.5 }, g);
      main.textContent = icon;
      if (badge) { const b = svgEl("text", { class: "act-badge", x: 9, y: 13 }, g); b.textContent = badge; }
      svgEl("title", {}, g).textContent = tip || "";
      n.actSide = -(n.actSide || 1);
      net.acts.push({ n, g, t0: performance.now() + (delay || 0), side: n.actSide, drift: (Math.random() - 0.5) * 10, spin: (Math.random() - 0.5) * 24 });
      netKick();
    }
    function actsTick(now) {
      // Position persistent floating action icons cleanly beside each visible node in normal view
      for (const n of net.nodes.values()) {
        if (!n.pinnedActs || !n.pinnedActs.length) continue;
        if (n.collapsed || n.parked || n.x == null) {
          n.pinnedActs.forEach(p => setA(p.g, "opacity", "0"));
          continue;
        }
        const total = n.pinnedActs.length;
        n.pinnedActs.forEach((p, idx) => {
          const angle = -0.35 + (idx - (total - 1) / 2) * 0.52;
          const dist = NET_R + 18;
          const px = n.x + Math.cos(angle) * dist;
          const py = n.y + Math.sin(angle) * dist;
          const bob = NET_REDUCED ? 0 : Math.sin(now / 520 + idx * 1.4) * 1.6;
          setA(p.g, "transform", `translate(${px.toFixed(1)},${(py + bob).toFixed(1)})`);
          setA(p.g, "opacity", "0.96");
        });
      }
      const LIFE = 2700;
      net.acts = net.acts.filter(a => {
        const age = now - a.t0;
        if (age < 0) return true;
        if (age > LIFE || !net.nodes.has(a.n.key) || a.n.collapsed) { a.g.remove(); return false; }
        const p = age / LIFE;
        const pop = !NET_REDUCED && age < 320 ? 1 + 0.35 * Math.sin((age / 320) * Math.PI) * (1 - age / 320) : 1;
        const scale = Math.min(1, age / 140) * pop;
        const x = a.n.x + a.side * (NET_R + 14 + p * 16) + (NET_REDUCED ? 0 : Math.sin(age / 340) * 3) + a.drift * p;
        const y = a.n.y - 6 - p * 62;
        const op = age < 180 ? age / 180 : p > 0.62 ? Math.max(0, (1 - p) / 0.38) : 1;
        setA(a.g, "transform", `translate(${x.toFixed(1)},${y.toFixed(1)}) rotate(${((NET_REDUCED ? 0 : a.spin) * p).toFixed(1)}) scale(${scale.toFixed(3)})`);
        setA(a.g, "opacity", op.toFixed(2));
        return true;
      });
    }
    /* Called for every status update of a node: new actions → icons; a new subtask → rectangular multi-line comment. */
    function nodeActivity(n, info) {
      if (isHub(n.key)) return;
      const now = performance.now();
      const acts = Array.isArray(info.acts) ? info.acts : [];
      const newest = acts.reduce((m, a) => Math.max(m, Number(a.ts || 0)), 0);
      if (n.actSeen == null) {
        n.actSeen = newest;
        // Seed recent actions immediately so floating icons are visible in normal view on initial load
        acts.slice(-3).forEach((a, i) => {
          const [icon, badge, tip] = actIcon(a);
          spawnAct(n, icon, badge, tip, i * 120);
        });
      } else {
        const fresh = acts.filter(a => Number(a.ts || 0) > n.actSeen).slice(-3);
        fresh.forEach((a, i) => {
          if (a.kind === "thought" && now - (n.lastThoughtIcon || 0) < 8000) return;
          if (a.kind === "thought") n.lastThoughtIcon = now;
          const [icon, badge, tip] = actIcon(a);
          spawnAct(n, icon, badge, tip, i * 380);
        });
        n.actSeen = Math.max(n.actSeen, newest);
      }
      // status moments
      const prev = n.actStatus;
      n.actStatus = info.status;
      if (prev && prev !== info.status) {
        if (info.status === "done") spawnAct(n, "✅", "", L("done", "fertig"));
        if (info.status === "error") spawnAct(n, "❌", "", L("error", "Fehler"));
        if (info.status === "fallback") spawnAct(n, "🔁", "", L("switching to a backup model", "wechselt auf ein Ersatzmodell"));
      }
      // a subtask starts (or the running agent moves on to a new one) → rectangular multi-line speech bubble
      const task = String(info.task || "").replace(/\s+/g, " ").trim();
      if (info.status === "running" && task && (prev !== "running" || task !== n.taskLast)) {
        const cleanTask = task.replace(/^REVISION\s*\d*\s*[:\-–]?\s*/i, "").trim() || task;
        n.taskLines = netWrap(cleanTask, 34, 3);
        n.taskHead = n.taskLines[0] || cleanTask;
        n.taskPopAt = now;
        n.taskPopUntil = Infinity;
        spawnAct(n, PERSONA_START[n.persona] || PERSONA_START[roleOf(n.key)] || "🛠️", "", L("new task: ", "neue Aufgabe: ") + cleanTask.slice(0, 80));
        if (prev != null && fun.enabled && sound.enabled) playSound("tap");
      } else if (info.status !== "running") {
        n.taskLines = [];
        n.taskHead = "";
      }
      n.taskLast = task;
    }

    function netUpdateNode(n, info) {
      const status = info.status || "pending";
      if (!isHub(n.key)) funStatusChange(n, n.seenStatus ? n.status : null, status);
      n.seenStatus = true;
      n.status = status;
      if (n.parked && n.collapsed) return;  // folded into a finished issue's orb: nothing visible to update
      setA(n.g, "class",
        `net-node ${status}${performance.now() < n.hitUntil ? " hit" : ""}${n.key === ui.selected ? " selected" : ""}${n.collapsed ? " collapsed" : ""}`);
      const color = NET_STATUS_COLORS[status] || NET_STATUS_COLORS.pending;
      setA(n.halo1, "stroke", color);
      setA(n.halo2, "stroke", color);

      const circ = 2 * Math.PI * (NET_R + 5);
      const pct = Math.max(0, Math.min(100, Number(info.pct || 0)));
      setA(n.ring, "stroke", color);
      setA(n.ring, "stroke-dasharray", `${(circ * pct / 100).toFixed(1)} ${circ.toFixed(1)}`);

      const avatarKey = avatarStyleKey() + "|" + info.seed;
      if (n.img && avatarKey !== n.seed) {
        n.seed = avatarKey;
        n.avatarSeed = info.seed;  // the plain seed: animation frames must draw the same character
        setAvatar(n.img, info.seed, true);
      }

      const badges = { done: ["✓", "#22c55e"], fallback: ["!", "#f59e0b"], error: ["✕", "#ef4444"], running: ["•", "#04adff"] };
      const b = badges[status];
      n.badge.setAttribute("display", b ? "inline" : "none");
      if (b) {
        n.badgeCircle.setAttribute("fill", b[1]);
        n.badgeText.textContent = b[0];
      }
      if (info.persona !== n.persona) {
        n.persona = info.persona;
        const m = PERSONA_META[info.persona];
        n.pbadge.setAttribute("display", m ? "inline" : "none");
        if (m) {
          n.pbadgeCircle.setAttribute("stroke", m[0]);
          n.pbadgeIcon.setAttribute("stroke", m[0]);
          n.pbadgeIcon.setAttribute("d", m[1]);
          n.pbadgeTitle.textContent = t("persona." + info.persona);
        }
      }
      const cost = Number(info.cost || 0);
      if (cost > 0) {
        const txt = (info.costEst ? "≈" : "") + fmtUsd(cost);
        if (n.coinAmt.textContent !== txt) {
          n.coinAmt.textContent = txt;
          const w = 22 + txt.length * 6.4;
          n.coinPill.setAttribute("x", (-w).toFixed(1));
          n.coinPill.setAttribute("width", w.toFixed(1));
          n.coinTitle.textContent = t(info.costEst ? "coin.estimated" : "coin.reported", { usd: fmtUsd(cost) });
        }
        n.coin.setAttribute("display", "inline");
        if (cost - n.cost >= 0.005 && n.cost > 0) {  // clink: the agent just got paid
          n.coinFace.classList.remove("clink"); void n.coinFace.getBoundingClientRect(); n.coinFace.classList.add("clink");
          playSound("coin");
        }
        n.cost = cost;
      } else n.coin.setAttribute("display", "none");
      n.label.textContent = netTrunc(info.role, 20);
      n.sub.textContent = netTrunc(info.agent, 24);
      n.title.textContent = [info.role, info.agent, info.task].filter(Boolean).join("\n");

      nodeActivity(n, info);
      const say = n.fun && n.fun.say && performance.now() < n.fun.say.until ? n.fun.say.text : "";
      const line = say || (status === "running" || n.key === "horizon" ? netTrunc(String(info.live || "").replace(/\s+/g, " ").trim(), 40) : "");
      if (line !== n.bubbleFull) {
        n.bubbleFull = line;
        n.bubbleT0 = performance.now();
      }
    }

    function renderPersonaLegend(agents) {
      const el = document.getElementById("persona-legend");
      if (!el) return;
      const present = WORKER_PERSONAS.filter(p => agents.some(a => roleOf(String(a.key)).startsWith("worker-") && personaOf(a) === p));
      const sig = present.join(",") + "|" + lang;
      if (el.dataset.sig === sig) return;
      el.dataset.sig = sig;
      el.hidden = !present.length;
      el.innerHTML = `<div class="pl-title">${escapeHtml(t("legend.title"))}</div>` + present.map(p =>
        `<div class="pl-item" title="${escapeHtml(t("pdesc." + p))}"><span class="pl-icon" style="--pc:${PERSONA_META[p][0]}">${personaIconSvg(p, 11)}</span>`
        + `<span>${escapeHtml(t("persona." + p))}</span><span class="pl-desc">${escapeHtml(t("pdesc." + p))}</span></div>`).join("");
    }

    function netLayout() {
      const laneKeys = [...new Set([...net.nodes.keys()].filter(k => !isHub(k)).map(laneOf))]
        .sort((a, b) => (net.laneOrder.indexOf(a) + 1 || 99) - (net.laneOrder.indexOf(b) + 1 || 99));
      if (laneKeys.length > 1) { netLayoutLanes(laneKeys); return; }
      netDrawBands([]);
      netDrawSummaries({});
      for (const n of net.nodes.values()) if (n.collapsed) { n.collapsed = false; n.g.classList.remove("collapsed"); }
      const cols = new Map();
      for (const n of net.nodes.values()) {
        const c = netColumn(n.key);
        if (!cols.has(c)) cols.set(c, []);
        cols.get(c).push(n);
      }
      // Stacked nodes need ~145px each (bubble above + label below), so grow the stage
      // (and the feed next to it) instead of letting bubbles cover neighbouring labels.
      const tallest = Math.max(1, ...[...cols.values()].map(l => l.length));
      const GAP = 145, TOP = 104, BOTTOM = 78;
      const wantH = Math.max(540, TOP + BOTTOM + (tallest - 1) * GAP);
      net.worldH = wantH;
      net.height = Math.max(net.vh || 0, wantH);
      const padX = Math.min(90, net.width * 0.08);
      const usable = net.width - 2 * padX;
      const centerY = (TOP + (net.height - BOTTOM)) / 2;
      for (const [c, list] of cols) {
        if (c === 0) { const h = list.findIndex(n => n.key === "horizon"); if (h >= 0) list.splice(h, 1); }
        list.sort((a, b) => a.key.localeCompare(b.key, undefined, { numeric: true }));
        const span = GAP * (list.length - 1);
        list.forEach((n, i) => {
          n.tx = padX + (usable * c) / 5;
          n.ty = centerY - span / 2 + i * GAP;
          if (n.x == null) { n.x = n.tx; n.y = n.ty; }
        });
      }
      netPlaceHorizon();
    }

    function netPlaceHorizon() {
      const hz = net.nodes.get("horizon"), hub = net.nodes.get("zed");
      if (!hz || !hub) return;
      hz.tx = hub.tx;
      hz.ty = hub.ty + 170 <= net.height - 60 ? hub.ty + 170 : Math.max(60, hub.ty - 170);
      if (hz.x == null) { hz.x = hz.tx; hz.y = hz.ty; }
    }

    /* Finished lanes auto-collapse; in-progress lanes can also be collapsed/focused on demand. */
    const GH_MARK_PATH = "M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8Z";
    const GH_MARK_SVG = `<svg width="13" height="13" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true" style="vertical-align:-2px;margin-right:5px;opacity:.82;flex:none"><path d="${GH_MARK_PATH}"/></svg>`;

    function laneDone(lp) {
      const st = (net.laneMeta[lp] || {}).state;
      return !!st && st !== "RUNNING" && st !== "ON_BREAK";
    }
    function laneCollapsed(lp) {
      return laneDone(lp) ? !net.expandedLanes.has(lp) : net.collapsedLanes.has(lp);
    }

    function netToggleLane(lp) {
      const wasCollapsed = laneCollapsed(lp);
      if (laneDone(lp)) {
        if (wasCollapsed) net.expandedLanes.add(lp); else net.expandedLanes.delete(lp);
      } else {
        if (wasCollapsed) net.collapsedLanes.delete(lp); else net.collapsedLanes.add(lp);
        saveFoldedLanes();
      }
      playSound(wasCollapsed ? "unfold" : "fold");
      netLayout();
      netKick();
    }

    function saveFoldedLanes() { try { localStorage.setItem("acp.foldedLanes", JSON.stringify([...net.collapsedLanes])); } catch (_) {} }
    function activeLanes() { return [...new Set([...net.nodes.keys()].filter(k => !isHub(k)).map(laneOf))].filter(lp => !laneDone(lp)); }
    /* Focused = this running issue is open and every other running issue is folded. */
    function laneFocused(lp) {
      const others = activeLanes().filter(x => x !== lp);
      return others.length > 0 && !net.collapsedLanes.has(lp) && others.every(x => net.collapsedLanes.has(x));
    }
    function netFocusLane(targetLp) {
      const others = activeLanes().filter(lp => lp !== targetLp);
      const alreadyFocused = laneFocused(targetLp);
      net.collapsedLanes.delete(targetLp);
      if (alreadyFocused) {
        others.forEach(lp => net.collapsedLanes.delete(lp));
        playSound("unfold");
      } else {
        others.forEach(lp => net.collapsedLanes.add(lp));
        playSound("fold");
      }
      saveFoldedLanes();
      netLayout();
      netKick();
    }

    function netLayoutLanes(laneKeys) {
      // One horizontal band per parallel issue; the orchestrator sits left, centred on all bands.
      const GAP = 132, TOP = 30, BOTTOM = 40, BAND_GAP = 14, BAND_MIN = 210;
      const foldedKeys = laneKeys.filter(lp => laneCollapsed(lp) && !laneDone(lp));
      const doneKeys = laneKeys.filter(lp => laneCollapsed(lp) && laneDone(lp));
      laneKeys = laneKeys.filter(lp => !laneCollapsed(lp))
        .sort((a, b) => Number(laneDone(a)) - Number(laneDone(b)));  // running first, re-opened finished below
      const padX0 = Math.min(90, net.width * 0.08);
      const shelfX0 = padX0 + (net.width - 2 * padX0) / 5 - 52;
      // Compact shelf: small orbs, one caption line each.
      const CELL = 112, ROW = 104, perRow = Math.max(1, Math.floor((net.width - shelfX0 - 30) / CELL));
      const shelfHOf = n => n ? 34 + Math.ceil(n / perRow) * ROW : 0;
      const foldH = shelfHOf(foldedKeys.length), doneH = shelfHOf(doneKeys.length);
      const shelfH = foldH + doneH + (foldH && doneH ? BAND_GAP : 0);
      const bands = laneKeys.map(lp => {
        const cols = new Map();
        for (const n of net.nodes.values()) {
          if (isHub(n.key) || laneOf(n.key) !== lp) continue;
          const c = netColumn(n.key);
          if (!cols.has(c)) cols.set(c, []);
          cols.get(c).push(n);
        }
        const tallest = Math.max(1, ...[...cols.values()].map(l => l.length));
        return { lp, cols, h: Math.max(BAND_MIN, 170 + (tallest - 1) * GAP) };
      });
      const wantH = Math.max(540, TOP + BOTTOM + bands.reduce((a, b) => a + b.h, 0) + BAND_GAP * Math.max(0, bands.length - 1)
        + (shelfH ? shelfH + (bands.length ? BAND_GAP : 0) : 0));
      net.worldH = wantH;
      net.height = Math.max(net.vh || 0, wantH);
      const padX = Math.min(90, net.width * 0.08);
      const usable = net.width - 2 * padX;
      let y = TOP;
      const drawn = [];
      for (const band of bands) {
        const center = y + band.h / 2 + 10;
        for (const [c, list] of band.cols) {
          list.sort((a, b) => a.key.localeCompare(b.key, undefined, { numeric: true }));
          const span = GAP * (list.length - 1);
          list.forEach((n, i) => {
            n.tx = padX + (usable * c) / 5;
            n.ty = center - span / 2 + i * GAP;
            if (n.x == null) { n.x = n.tx; n.y = n.ty; }
          });
        }
        drawn.push({ lp: band.lp, y0: y, h: band.h });
        y += band.h + BAND_GAP;
      }
      const activeBottom = bands.length ? y - BAND_GAP : TOP;
      // Shelf with one orb per finished issue; the lane's agents walk into their orb and fade out.
      const x0 = padX + usable / 5 - 52;
      const centers = {};
      let sy = bands.length ? y : TOP;
      for (const [keys, live] of [[foldedKeys, true], [doneKeys, false]]) {
        if (!keys.length) continue;
        const y0 = sy, h = shelfHOf(keys.length);
        keys.forEach((lp, i) => {
          const cx = x0 + 18 + CELL / 2 + (i % perRow) * CELL, cy = y0 + 34 + 36 + Math.floor(i / perRow) * ROW;
          centers[lp] = { x: cx, y: cy };
        });
        drawn.push({ shelf: true, live, y0, h, count: keys.length });
        sy += h + BAND_GAP;
      }
      for (const n of net.nodes.values()) {
        const lp = isHub(n.key) ? null : laneOf(n.key);
        const col = !!(lp && centers[lp]);
        if (col) { n.tx = centers[lp].x; n.ty = centers[lp].y; if (n.x == null) { n.x = n.tx; n.y = n.ty; } }
        if (col !== !!n.collapsed) { n.collapsed = col; n.g.classList.toggle("collapsed", col); }
      }
      netDrawSummaries(centers);
      const hub = net.nodes.get("zed");
      if (hub) {
        hub.tx = padX;
        hub.ty = bands.length ? TOP + (activeBottom - TOP) / 2 : TOP + shelfH / 2;
        if (hub.x == null) { hub.x = hub.tx; hub.y = hub.ty; }
      }
      netPlaceHorizon();
      netDrawBands(drawn, x0);
    }

    const VERDICT_STYLE = {
      RUNNING: ["#04adff", "▶"], ON_BREAK: ["#c08457", "☕"],
      APPROVED: ["#22c55e", "✓"], GROOMED: ["#22c55e", "✓"], NEEDS_REVISION: ["#f59e0b", "!"],
      ABORTED_ERROR: ["#ef4444", "✕"], CANCELLED: ["#94a3b8", "■"], INTERRUPTED: ["#94a3b8", "■"],
    };

    function netDrawSummariesRefresh() {
      const centers = {};
      for (const [lp, sm] of net.summaries) {
        const m = /translate\(([-\d.]+)px, ([-\d.]+)px\)/.exec(sm.g.style.transform || "");
        if (m) centers[lp] = { x: +m[1], y: +m[2] };
      }
      netDrawSummaries(centers);
    }

    function netDrawSummaries(centers) {
      for (const [lp, s] of [...net.summaries]) {
        if (!centers[lp]) { s.g.classList.add("leaving"); setTimeout(() => s.g.remove(), 450); net.summaries.delete(lp); }
      }
      for (const [lp, c] of Object.entries(centers)) {
        const meta = net.laneMeta[lp] || {};
        let s = net.summaries.get(lp);
        if (!s) {
          const g = svgEl("g", { class: "net-summary entering" }, net.layers.shelf);
          g.style.cursor = "pointer";
          g.addEventListener("click", ev => { netRipple(ev); netToggleLane(lp); });
          g.addEventListener("pointerenter", () => playSound("hover"));
          const R = 22;
          const dots = svgEl("g", { class: "sum-dots" }, g);
          svgEl("circle", { class: "sum-halo", r: R + 7 }, g);
          const ring = svgEl("circle", { class: "sum-ring", r: R, "stroke-width": 4 }, g);
          svgEl("circle", { class: "sum-core", r: R - 4 }, g);
          const icon = svgEl("text", { class: "sum-icon", y: -10, "text-anchor": "middle" }, g);
          const num = svgEl("text", { class: "sum-num", y: 14, "text-anchor": "middle" }, g);
          const label = svgEl("text", { class: "net-label sum-label", y: R + 18, "text-anchor": "middle" }, g);
          const sub = svgEl("text", { class: "net-sub sum-verdict", y: R + 31, "text-anchor": "middle" }, g);
          const sub2 = svgEl("text", { class: "net-sub", y: R + 31, "text-anchor": "middle", display: "none" }, g);
          const title = svgEl("title", {}, g);
          s = { g, ring, dots, icon, num, label, sub, sub2, title, sig: "" };
          net.summaries.set(lp, s);
          requestAnimationFrame(() => requestAnimationFrame(() => g.classList.remove("entering")));
        }
        s.g.style.transform = `translate(${c.x.toFixed(1)}px, ${c.y.toFixed(1)}px)`;
        const members = [...net.nodes.values()].filter(n => !isHub(n.key) && laneOf(n.key) === lp);
        const verdict = meta.verdict && meta.state === "FINISHED" ? meta.verdict : meta.state;
        const [color, glyph] = VERDICT_STYLE[verdict] || ["#94a3b8", "•"];
        const cost = net.laneCost[lp] || 0;
        const live = !laneDone(lp);
        const busy = members.filter(m => m.status === "running");
        const liveCap = live ? (busy.length ? t("sum.liveBusy", { n: busy.length }) : t("sum.liveWait")) : "";
        const sig = JSON.stringify([verdict, meta.title, meta.pr_url, members.length, cost.toFixed(3), lang, liveCap]);
        if (sig === s.sig) continue;
        s.sig = sig;
        s.ring.setAttribute("stroke", color);
        s.g.style.color = color;
        s.icon.textContent = glyph;
        s.num.textContent = meta.issue_number ? "#" + meta.issue_number : "🗂️";
        s.label.textContent = netTrunc(String(meta.title || ""), 15);
        // One short caption (the ring colour already says how it ended).
        const short = { APPROVED: meta.pr_url ? "✓ PR" : "✓", GROOMED: "✓", NEEDS_REVISION: "revise", ABORTED_ERROR: "failed",
                        CANCELLED: "stopped", INTERRUPTED: "stopped" }[verdict] || String(verdict || "").toLowerCase();
        s.g.classList.toggle("live", live);
        s.sub.textContent = (live ? liveCap : short) + (cost ? " · " + fmtUsd(cost) : "");
        s.sub.style.fill = color;
        s.sub2.textContent = [t("sum.agents", { n: members.length }), cost ? fmtUsd(cost) : ""].filter(Boolean).join(" · ");
        s.title.textContent = `#${meta.issue_number} ${meta.title || ""}\n${live ? busy.map(m => "▶ " + (m.label || m.key) + ": " + (m.task || "")).join("\n") || verdict : verdict || ""}${meta.pr_url ? "\n" + meta.pr_url : ""}\n${t("sum.expand")}`;
        // One small dot per agent that worked on it, around the orb.
        s.dots.innerHTML = "";
        members.slice(0, 16).forEach((m, i, arr) => {
          const a = -Math.PI / 2 + (i / arr.length) * Math.PI * 2, r = 29;
          svgEl("circle", { r: 2.2, cx: (r * Math.cos(a)).toFixed(1), cy: (r * Math.sin(a)).toFixed(1),
                            fill: m.status === "error" ? "#ef4444" : color, opacity: 0.85 }, s.dots);
        });
      }
    }

    function netDrawBands(bands, x0 = 0) {
      const layer = net.layers.lanes;
      layer.innerHTML = "";
      const activeCount = [...new Set([...net.nodes.keys()].filter(k => !isHub(k)).map(laneOf))].filter(lp => !laneDone(lp)).length;
      for (const b of bands) {
        if (b.shelf) {
          svgEl("rect", { class: "net-band shelf" + (b.live ? " live" : ""), x: x0, y: b.y0, width: Math.max(0, net.width - x0 - 10), height: b.h, rx: 14 }, layer);
          const tt = svgEl("text", { class: "net-band-title", x: x0 + 14, y: b.y0 + 20 }, layer);
          tt.textContent = t(b.live ? "sum.activeShelf" : "sum.shelf", { n: b.count });
          const hint = svgEl("text", { class: "net-band-sub", x: x0 + 14 + (tt.getComputedTextLength ? tt.getComputedTextLength() : 160) + 14, y: b.y0 + 20 }, layer);
          hint.textContent = t(b.live ? "sum.activeHint" : "sum.hint");
          if (b.live) {
            const all = svgEl("text", { class: "net-band-fold", x: net.width - 24, y: b.y0 + 20, "text-anchor": "end" }, layer);
            all.textContent = t("sum.unfoldAll");
            all.addEventListener("click", ev => { ev.stopPropagation(); net.collapsedLanes.clear(); saveFoldedLanes(); playSound("unfold"); netLayout(); netKick(); });
          }
          continue;
        }
        const meta = net.laneMeta[b.lp] || {};
        svgEl("rect", { class: "net-band", x: x0, y: b.y0, width: Math.max(0, net.width - x0 - 10), height: b.h, rx: 14 }, layer);
        // GitHub Octicon mark before the issue/task title
        const ghA = svgEl("a", { class: "net-band-gh", href: meta.url || "#", target: "_blank" }, layer);
        if (!meta.url) ghA.addEventListener("click", ev => ev.preventDefault());
        svgEl("rect", { x: x0 + 12, y: b.y0 + 7, width: 17, height: 17, fill: "transparent" }, ghA);
        const ghG = svgEl("g", { transform: `translate(${x0 + 14}, ${b.y0 + 9}) scale(0.82)` }, ghA);
        svgEl("path", { d: GH_MARK_PATH }, ghG);
        svgEl("title", {}, ghA).textContent = meta.url ? t("lane.openIssue", { n: meta.issue_number || "" }) : "GitHub";
        const title = svgEl("text", { class: "net-band-title", x: x0 + 32, y: b.y0 + 20 }, layer);
        title.textContent = netTrunc((meta.issue_number ? `#${meta.issue_number} · ` : "") + (meta.title || ""), 58);
        {
          const sub = svgEl("text", { class: "net-band-sub", x: x0 + 14, y: b.y0 + 36 }, layer);
          sub.textContent = meta.provider ? t("lane.providers", { provider: meta.provider, reviewer: meta.reviewer || "–" }) : "";
          (net.bandSubs = net.bandSubs || {})[b.lp] = { el: sub, base: sub.textContent };
        }
        if (meta.state && meta.state !== "RUNNING") {
          const st = svgEl("text", { class: "net-band-state", x: net.width - 24, y: b.y0 + 20, "text-anchor": "end" }, layer);
          st.textContent = stateLabel(meta.state);
        }
        // Collapse/focus controls on both finished AND in-progress task lanes
        const fold = svgEl("text", { class: "net-band-fold", x: net.width - 24, y: b.y0 + 38, "text-anchor": "end" }, layer);
        fold.textContent = laneDone(b.lp) ? t("sum.collapse") : t("sum.foldActive");
        fold.addEventListener("click", ev => { ev.stopPropagation(); netToggleLane(b.lp); });
        if (!laneDone(b.lp) && activeCount > 1) {
          const fw = fold.getComputedTextLength ? fold.getComputedTextLength() : 70;
          const on = laneFocused(b.lp);
          const focus = svgEl("text", { class: "net-band-fold focus" + (on ? " on" : ""), x: net.width - 24 - fw - 18, y: b.y0 + 38, "text-anchor": "end" }, layer);
          focus.textContent = on ? t("sum.showAll") : t("sum.focusOnly");
          svgEl("title", {}, focus).textContent = t("sum.focusTip");
          focus.addEventListener("click", ev => { ev.stopPropagation(); netFocusLane(b.lp); });
        }
      }
    }

    /* ---------- edges ---------- */

    function netEnsureEdge(a, b) {
      const key = a + "→" + b;
      let e = net.edges.get(key);
      if (e) return e;
      const g = svgEl("g", { class: "net-edge" }, net.layers.edges);
      const base = svgEl("path", { class: "net-edge-base" }, g);
      const flow = svgEl("path", { class: "net-edge-flow", stroke: NET_KIND_COLORS.assign }, g);
      e = { key, a, b, g, base, flow, d: "", len: 0, state: "idle", lastAmbient: 0, color: NET_KIND_COLORS.assign, lastLinkAt: 0 };
      net.edges.set(key, e);
      return e;
    }

    /* Points along an edge from a table measured once per path shape (getPointAtLength every frame is costly). */
    function netEdgePoint(e, t) {
      if (!e.d) return null;
      if (e.lutD !== e.d) {
        e.lutD = e.d;
        e.lut = [];
        try {
          const len = e.base.getTotalLength();
          for (let i = 0; i <= 40; i++) { const q = e.base.getPointAtLength((len * i) / 40); e.lut.push([q.x, q.y]); }
        } catch (_) { e.lut = []; }
      }
      if (!e.lut.length) return null;
      const x = Math.max(0, Math.min(1, t)) * 40, i = Math.min(39, Math.floor(x)), k = x - i;
      const a = e.lut[i], b = e.lut[i + 1] || a;
      return { x: a[0] + (b[0] - a[0]) * k, y: a[1] + (b[1] - a[1]) * k };
    }

    function netPath(e) {
      const A = net.nodes.get(e.a), B = net.nodes.get(e.b);
      if (!A || !B || A.x == null || B.x == null) return "";
      const off = NET_R + 6;
      if (Math.abs(B.x - A.x) < 4) {  // hub ↔ horizon sit on top of each other: a short straight line
        const dir = B.y > A.y ? 1 : -1;
        return `M ${A.x.toFixed(1)} ${(A.y + dir * off).toFixed(1)} L ${B.x.toFixed(1)} ${(B.y - dir * (off + 18)).toFixed(1)}`;
      }
      if (B.x <= A.x + 1) {
        // Backward edge (e.g. publisher → orchestrator): sweeping arc along the bottom.
        const low = Math.min(net.height - 18, Math.max(A.y, B.y) + 150);
        return `M ${A.x.toFixed(1)} ${(A.y + off).toFixed(1)} C ${A.x.toFixed(1)} ${low.toFixed(1)}, ` +
               `${B.x.toFixed(1)} ${low.toFixed(1)}, ${B.x.toFixed(1)} ${(B.y + off).toFixed(1)}`;
      }
      const dx = (B.x - A.x) * 0.45;
      return `M ${(A.x + off).toFixed(1)} ${A.y.toFixed(1)} C ${(A.x + off + dx).toFixed(1)} ${A.y.toFixed(1)}, ` +
             `${(B.x - off - dx).toFixed(1)} ${B.y.toFixed(1)}, ${(B.x - off).toFixed(1)} ${B.y.toFixed(1)}`;
    }

    function netTopology(keys) {
      const pairs = [];
      const lanes = [...new Set(keys.filter(k => !isHub(k)).map(laneOf))];
      const hz = keys.includes("horizon");
      if (hz) pairs.push(["horizon", "zed"]);  // the end-node loops back to the orchestrator
      for (const lp of lanes) {
        const has = r => keys.includes(lp + r);
        const workers = keys.filter(k => laneOf(k) === lp && roleOf(k).startsWith("worker-"));
        if (has("curator")) pairs.push(["zed", lp + "curator"]);
        if (has("curator") && has("scout")) pairs.push([lp + "curator", lp + "scout"]);
        else if (has("scout")) pairs.push(["zed", lp + "scout"]);
        if (has("scout") && has("arbiter")) pairs.push([lp + "scout", lp + "arbiter"]);
        workers.forEach(w => {
          const suffix = roleOf(w).slice("worker-".length);
          const mKey = lp + "mentor-" + suffix;
          if (keys.includes(mKey)) {
            if (has("arbiter")) pairs.push([lp + "arbiter", mKey]);
            pairs.push([mKey, w]);
          } else if (has("arbiter")) {
            pairs.push([lp + "arbiter", w]);
          }
        });
        if (has("consensus")) {
          if (workers.length) workers.forEach(w => pairs.push([w, lp + "consensus"]));
          else if (has("arbiter")) pairs.push([lp + "arbiter", lp + "consensus"]);
        }
        if (has("consensus") && has("github")) pairs.push([lp + "consensus", lp + "github"]);
        if (has("github")) pairs.push([lp + "github", hz ? "horizon" : "zed"]);
        if (has("steward")) {
          pairs.push(["zed", lp + "steward"]);
          if (has("github")) pairs.push([lp + "steward", lp + "github"]);
        }
        if (has("herald")) {
          pairs.push(["zed", lp + "herald"]);
          workers.forEach(w => pairs.push([lp + "herald", w]));
        }
      }
      return pairs;
    }

    /* ---------- packets (messages travelling along edges) ---------- */

    function netSpawnPacket(edge, opts) {
      // Small ambient dots: context streaming along an active edge.
      if (NET_REDUCED) return;
      const g = svgEl("g", {}, net.layers.packets);
      // A soft halo circle instead of an SVG blur filter: blur filters on moving dots repaint expensively.
      svgEl("circle", { r: 6, fill: opts.color || NET_KIND_COLORS.message, opacity: 0.22 }, g);
      const dot = svgEl("circle", { r: 2.6, fill: opts.color || NET_KIND_COLORS.message }, g);
      net.packets.push({ kind: "dot", edge, g, dot, t0: performance.now(), dur: 2800 });
    }

    function netWrap(text, width, maxLines) {
      const words = String(text || "").replace(/\s+/g, " ").trim().split(" ");
      const lines = [];
      let cur = "";
      for (const w of words) {
        if ((cur + " " + w).trim().length > width) {
          if (cur) lines.push(cur);
          cur = w.length > width ? w.slice(0, width - 1) + "…" : w;
          if (lines.length === maxLines) break;
        } else {
          cur = (cur + " " + w).trim();
        }
      }
      if (lines.length < maxLines && cur) lines.push(cur);
      if (lines.length === maxLines && words.join(" ").length > lines.join(" ").length + 1) {
        lines[maxLines - 1] = lines[maxLines - 1].replace(/.{0,2}$/, "") + "…";
      }
      return lines.slice(0, maxLines);
    }

    function netSpawnMessage(edge, link, color) {
      // A chat bubble: typing dots on the sender, then the message travels and rests by the receiver.
      const now = performance.now();
      // One departure at a time (≈0.75 s apart) keeps the stage readable; a long backlog is
      // skipped (it is still listed in the conversation feed).
      const tStart = Math.max(now + (NET_REDUCED ? 0 : 900), net.senderBusy[edge.a] || 0, net.globalBusy || 0);
      if (tStart - now > 16000) return;
      net.senderBusy[edge.a] = tStart + 2600;
      net.globalBusy = tStart + 1800;

      const g = svgEl("g", { opacity: 0 }, net.layers.packets);
      const trail = svgEl("circle", { r: 10, fill: color, opacity: 0.16 }, g);
      svgEl("circle", { r: 7.5, fill: color, opacity: 0.3 }, g);
      const dot = svgEl("circle", { r: 5, fill: color }, g);
      const bubble = svgEl("g", { class: "net-msg-bubble", opacity: 0 }, net.layers.bubbles);
      const from = personName(link.from_label || link.from) || "Agent";
      const lines = netWrap(link.label || link.kind, 30, 2);
      const bw = Math.max(from.length * 6.4 + 18, ...lines.map(l => l.length * 6.5 + 20), 70);
      const bh = 22 + lines.length * 15;
      svgEl("rect", { class: "bg", width: bw, height: bh, rx: 10, stroke: color }, bubble);
      svgEl("path", { class: "bg", d: `M14 ${bh - 0.5} l6 7 l4 -7`, stroke: color, "stroke-width": 1.2 }, bubble);
      svgEl("rect", { class: "bg-patch", x: 13, y: bh - 2, width: 12, height: 3 }, bubble);
      const fromT = svgEl("text", { class: "from", x: 10, y: 15, fill: color }, bubble);
      fromT.textContent = from;
      lines.forEach((line, i) => {
        const txt = svgEl("text", { class: "body", x: 10, y: 31 + i * 15 }, bubble);
        txt.textContent = line;
      });
      let typing = null;
      if (!NET_REDUCED) {
        typing = svgEl("g", { class: "net-typing", opacity: 0 }, net.layers.bubbles);
        svgEl("rect", { width: 36, height: 18, rx: 9 }, typing);
        [10, 18, 26].forEach(x => svgEl("circle", { cx: x, cy: 9, r: 2.2 }, typing));
      }
      net.packets.push({
        kind: "msg", edge, g, dot, trail, bubble, typing, bw, bh, tStart, landed: false, slot: 0,
        travel: NET_REDUCED ? 700 : 4200, linger: NET_REDUCED ? 1500 : 3200, target: edge.b,
      });
    }

    function netStepMessage(p, now) {
      const A = net.nodes.get(p.edge.a), B = net.nodes.get(p.edge.b);
      const cleanup = () => {
        p.g.remove(); p.bubble.remove(); if (p.typing) p.typing.remove();
        if (p.landed) net.landing[p.target] = Math.max(0, (net.landing[p.target] || 1) - 1);
      };
      if (!A || !B || !net.edges.has(p.edge.key) || A.x == null) { cleanup(); return false; }
      const clampX = x => Math.max(6, Math.min(net.width - p.bw - 6, x));
      const clampY = y => Math.max(6, Math.min(net.height - p.bh - 12, y));
      if (now < p.tStart) {
        if (p.typing) {
          p.typing.setAttribute("opacity", "1");
          p.typing.setAttribute("transform", `translate(${(A.x + NET_R - 4).toFixed(1)},${(A.y - NET_R - 20).toFixed(1)})`);
        }
        return true;
      }
      if (p.typing) { p.typing.remove(); p.typing = null; }
      if (!p.sent) { p.sent = true; playSound("send"); funGesture(A, "throw", 480); }
      const prog = (now - p.tStart) / p.travel;
      const pt = prog < 1 ? netEdgePoint(p.edge, netEase(Math.max(0, prog))) : null;
      p.pos = pt;  // the camera can ride along (line-rider mode)
      if (pt) {
        const fade = prog < 0.12 ? prog / 0.12 : 1;
        p.g.setAttribute("opacity", fade.toFixed(2));
        p.g.setAttribute("transform", `translate(${pt.x.toFixed(1)},${pt.y.toFixed(1)})`);
        p.trail.setAttribute("r", (10 + 3 * Math.sin(now / 90)).toFixed(1));
        p.bubble.setAttribute("opacity", fade.toFixed(2));
        p.bubble.setAttribute("transform", `translate(${clampX(pt.x - 17).toFixed(1)},${clampY(pt.y - p.bh - 16).toFixed(1)})`);
        return true;
      }
      if (!p.landed) {
        p.landed = true;
        p.slot = net.landing[p.target] || 0;
        net.landing[p.target] = p.slot + 1;
        B.hitUntil = now + 700;
        funGesture(B, "catch", 520);
        p.g.setAttribute("opacity", "0");
        playSound("receive");
      }
      const lt = (now - p.tStart - p.travel) / p.linger;
      if (lt >= 1) { cleanup(); return false; }
      const op = lt > 0.75 ? (1 - lt) / 0.25 : 1;
      p.bubble.setAttribute("opacity", op.toFixed(2));
      // Rest beside the receiver (left of it near the right edge), never over its avatar/label.
      const onLeft = B.x + NET_R + 16 + p.bw > net.width - 6;
      const lx = clampX(onLeft ? B.x - NET_R - 16 - p.bw : B.x + NET_R + 16);
      const ly = clampY(B.y - p.bh / 2 + p.slot * (p.bh + 8));
      p.bubble.setAttribute("transform", `translate(${lx.toFixed(1)},${ly.toFixed(1)})`);
      return true;
    }

    function netHandleInteractions(list, serverNow) {
      let newestIssue = null;
      for (const link of list) {
        if (!link || !link.id || net.seen.has(link.id)) continue;
        net.seen.add(link.id);
        netPushFeed(link);
        newestIssue = link.issue || newestIssue;
        const age = serverNow - Number(link.ts || 0);
        if (age > 10 || (!net.primed && age > 4)) continue;
        if (!net.nodes.has(link.from) || !net.nodes.has(link.to)) continue;
        const edge = netEnsureEdge(link.from, link.to);
        edge.color = NET_KIND_COLORS[link.kind] || NET_KIND_COLORS.message;
        edge.lastLinkAt = performance.now();
        netSpawnMessage(edge, link, edge.color);
        funOnLink(link);
        gibOnLink(link);
      }
      net.primed = true;
    }

    /* ---------- conversation feed ---------- */

    function netPushFeed(link) {
      modOnLink(link);
      net.convo = net.convo || {};
      for (const k of new Set([link.from, link.to])) {
        if (!k) continue;
        const arr = net.convo[k] || (net.convo[k] = []);
        arr.push(link);
        if (arr.length > 120) arr.shift();
      }
      if (ui.popOpen && (link.from === ui.selected || link.to === ui.selected)) renderDockConvo();
      const feed = document.getElementById("net-feed");
      const empty = document.getElementById("net-feed-empty");
      if (empty) empty.remove();
      const title = feed.querySelector(".feed-title");
      const color = NET_KIND_COLORS[link.kind] || NET_KIND_COLORS.message;
      const when = new Date(Number(link.ts || 0) * 1000).toLocaleTimeString([], { hour12: false });
      const item = document.createElement("div");
      item.className = "feed-item";
      item.title = t("feed.inspect", { name: link.to_label || link.to });
      item.addEventListener("click", () => { if (link.to !== "zed") selectAgent(link.to, true); });
      item.style.setProperty("--k", color);
      item.innerHTML =
        `<div class="feed-top"><span class="feed-who">${escapeHtml(link.from === "zed" ? t("hub.name") : (link.from_label || link.from))}` +
        `<span class="feed-arrow">→</span>${escapeHtml(link.to === "zed" ? t("hub.name") : (link.to_label || link.to))}</span>` +
        `<span class="feed-time">${link.issue ? `<span class="feed-issue-chip">${escapeHtml(link.issue)}</span>` : ""}${escapeHtml(when)}</span></div>` +
        `<div class="feed-msg">${escapeHtml(link.label || link.kind || "")}</div>`;
      title.after(item);
      const items = feed.querySelectorAll(".feed-item, .feed-issue");
      for (let i = 60; i < items.length; i++) items[i].remove();
    }

    /* ---------- telemetry → graph ---------- */

    function netUpdate(data) {
      if (!net.ready) return;
      const st = data.status || {};
      const agents = Array.isArray(st.agents) ? st.agents : [];
      const running = String(st.state || "").toUpperCase() === "RUNNING";
      net.hubStatus = running ? "running" : (agents.length ? "done" : "idle");
      if (typeof data.server_epoch === "number") net.clockOffset = data.server_epoch - Date.now() / 1000;

      const liveEl = document.getElementById("net-live");
      liveEl.textContent = running ? t("net.live") : stateLabel(st.state);
      net.empty.textContent = t("net.waiting");
      liveEl.classList.toggle("on", running);
      const laneTags = (Array.isArray(st.lane_list) ? st.lane_list : []).map(l => "#" + l.issue_number);
      document.getElementById("net-issue").textContent =
        laneTags.length > 1 ? laneTags.join(" · ") : (st.issue_label ? `Issue ${st.issue_label}` : "");

      const laneList = Array.isArray(st.lane_list) ? st.lane_list : [];
      net.laneMeta = {};
      laneList.forEach(l => { net.laneMeta[l.prefix] = l; });
      net.laneOrder = laneList.map(l => l.prefix);
      const laneSig = JSON.stringify(laneList.map(l => [l.prefix, l.state, l.provider, l.title]));
      const lanesChanged = laneSig !== net.laneSig;
      if (lanesChanged && net.laneSig) {
        const before = net.laneStates || {};
        if (laneList.some(l => before[l.prefix] === "RUNNING" && l.state === "FINISHED")) playSound("laneDone");
      }
      net.laneStates = Object.fromEntries(laneList.map(l => [l.prefix, l.state]));
      net.laneSig = laneSig;
      const wanted = new Set(["zed", ...agents.map(a => String(a.key || "")).filter(Boolean)]);
      const horizon = st.horizon && st.horizon.state ? st.horizon : null;
      if (horizon) wanted.add("horizon");
      let changed = false;
      for (const key of [...net.nodes.keys()]) {
        if (!wanted.has(key)) { netRemoveNode(key); changed = true; }
      }
      if (!net.nodes.has("zed")) { netCreateNode("zed"); changed = true; }
      if (horizon && !net.nodes.has("horizon")) { netCreateNode("horizon"); changed = true; }
      for (const a of agents) {
        const key = String(a.key || "");
        if (key && !net.nodes.has(key)) { netCreateNode(key); changed = true; }
      }
      if (changed || lanesChanged) netLayout();

      const laneCost = {};
      let runCost = 0, runEst = false;
      for (const a of agents) {
        const c = Number(a.cost_usd || 0);
        runCost += c; runEst = runEst || (c > 0 && !!a.cost_estimated);
        const lpx = laneOf(String(a.key));
        laneCost[lpx] = (laneCost[lpx] || 0) + c;
      }
      net.laneCost = laneCost;
      if (net.summaries.size) netDrawSummariesRefresh();
      for (const [lpx, b] of Object.entries(net.bandSubs || {})) {
        if (b.el.isConnected) b.el.textContent = [b.base, laneCost[lpx] ? `💰 ${fmtUsd(laneCost[lpx])}` : ""].filter(Boolean).join(" · ");
      }
      net.runCost = { usd: runCost, est: runEst };
      if (horizon) netUpdateHorizon(net.nodes.get("horizon"), horizon);
      netUpdateNode(net.nodes.get("zed"), {
        cost: runCost, costEst: runEst,
        status: net.hubStatus === "idle" ? "pending" : (running ? "running" : "done"),
        pct: running || agents.length ? 100 : 0,
        role: t("hub.name"), agent: `ACP · ${data.project_name || ""}`,
        task: st.phase ? `Phase: ${st.phase}` : "",
        live: "",
      });
      for (const a of agents) {
        const used = Number(a.ctx_used || 0);
        const maxCtx = Math.max(1, Number(a.ctx_max || 128000));
        const pct = (a.status === "done" || a.status === "fallback") ? 100 : Math.round((used / maxCtx) * 100);
        netUpdateNode(net.nodes.get(String(a.key)), {
          status: a.status, pct, role: a.role, agent: a.agent, task: a.task,
          live: a.live_line, seed: a.role || a.key, persona: personaOf(a), acts: a.acts,
          cost: a.cost_usd, costEst: a.cost_estimated,
        });
      }
      renderPersonaLegend(agents);
      net.empty.setAttribute("display", agents.length ? "none" : "inline");

      // Edges: pipeline topology plus any ad-hoc links (errors, verdicts back to the hub).
      const keys = [...net.nodes.keys()];
      const pairs = netTopology(keys);
      const links = Array.isArray(st.interactions) ? st.interactions : [];
      for (const l of links) if (net.nodes.has(l.from) && net.nodes.has(l.to)) pairs.push([l.from, l.to]);
      const wantedEdges = new Set();
      for (const [a, b] of pairs) wantedEdges.add(netEnsureEdge(a, b).key);
      for (const [key, e] of [...net.edges]) {
        if (!wantedEdges.has(key)) { e.g.remove(); net.edges.delete(key); }
      }

      netHandleInteractions(links, Date.now() / 1000 + net.clockOffset);
      funScene(data);
      netKick();
    }

    function netEdgeState(e, now) {
      const A = net.nodes.get(e.a), B = net.nodes.get(e.b);
      const sa = A ? A.status : "pending", sb = B ? B.status : "pending";
      const finished = s => s === "done" || s === "fallback";
      if (sa === "error" || sb === "error") return "error";
      if (now - e.lastLinkAt < 2500) return "active";
      if (sb === "running" && (finished(sa) || e.a === "zed" || sa === "running")) return "active";
      if (finished(sa) && (finished(sb) || e.b === "zed")) return "done";
      return "idle";
    }

    function netEase(t) { return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2; }

    const _bubbleMeasure = { ctx: null, cache: new Map() };
    function bubbleTextWidth(text, bold) {
      const c = _bubbleMeasure;
      const ck = (bold ? "b|" : "") + text;
      if (c.cache.has(ck)) return c.cache.get(ck);
      if (!c.ctx) {
        c.ctx = document.createElement("canvas").getContext("2d");
        const ff = getComputedStyle(document.body).fontFamily || "system-ui, sans-serif";
        c.ctx.font = `12.5px ${ff}`;
      }
      const base = c.ctx.font.replace(/^(bold\s+)?/, "");
      c.ctx.font = (bold ? "bold " : "") + base;
      const w = Math.ceil(c.ctx.measureText(text + "▍").width);
      c.ctx.font = base;
      if (c.cache.size > 400) c.cache.clear();
      c.cache.set(ck, w);
      return w;
    }
    function netTick(now) {
      // Nodes glide to their slots (new ones fly out of the orchestrator).
      const f = net.dtf || 1;
      camTick(f);
      modTick(now);
      actsTick(now);
      net.frame = (net.frame || 0) + 1;
      for (const n of net.nodes.values()) {
        // Folded agents (finished issues) park inside their orb: no layout, animation or bubble work at all.
        if (n.collapsed) {
          if (!n.parked) {
            n.collapsedAt = n.collapsedAt || now;
            funMove(n);
            setA(n.g, "transform", `translate(${n.x.toFixed(1)},${n.y.toFixed(1)})`);
            if (now - n.collapsedAt > 900) { n.parked = true; n.g.style.display = "none"; n.bubble.style.display = "none"; }
          }
          continue;
        }
        if (n.parked) { n.parked = false; n.collapsedAt = 0; n.g.style.display = ""; n.bubble.style.display = ""; }
        funMove(n);
        setA(n.g, "transform", `translate(${n.x.toFixed(1)},${n.y.toFixed(1)})`);
        funAnimate(n, now);
        const hit = now < n.hitUntil;
        if (hit !== n.g.classList.contains("hit")) n.g.classList.toggle("hit", hit);

        // Rectangular multi-line speech bubble specifying subtask action at start + live status line.
        const taskLines = (n.status === "running" && Array.isArray(n.taskLines) && n.taskLines.length) ? n.taskLines : [];
        const card = taskLines.length > 0 && now < (n.taskPopUntil || 0) && n.status === "running";
        const target = (n.bubbleFull || card) && !n.collapsed ? 1 : 0;
        n.bubbleOpacity += (target - n.bubbleOpacity) * Math.min(1, 0.15 * f);
        if (Math.abs(target - n.bubbleOpacity) < 0.02) n.bubbleOpacity = target;
        setA(n.bubble, "opacity", n.bubbleOpacity.toFixed(2));
        if (n.bubbleFull || card || n.bubbleOpacity > 0.02) {
          const full = n.bubbleFull || "";
          const shown = NET_REDUCED ? full.length : Math.min(full.length, Math.floor((now - n.bubbleT0) / 22));
          n.bubbleShown = shown;
          if (n.gibT0 !== n.bubbleT0) { n.gibT0 = n.bubbleT0; n.gibShown = 0; }
          if (shown > (n.gibShown || 0) && !NET_REDUCED) { gibType(n, full, n.gibShown || 0, shown); n.gibShown = shown; }
          const typing = shown < full.length && Math.floor(now / 350) % 2 === 0;
          const text = full.slice(0, shown) + (typing ? "▍" : "");
          if (n.bubbleText.textContent !== text) n.bubbleText.textContent = text;
          const headLines = card ? taskLines.map((ln, idx) => (idx === 0 ? "▶ " + ln : ln)) : [];
          const headSig = headLines.join("\n");
          const mkey = full + "|" + headSig;
          if (n.bubbleMeasured !== mkey) {
            n.bubbleMeasured = mkey;
            const maxHeadW = headLines.reduce((m, ln) => Math.max(m, bubbleTextWidth(ln, true) + 26), 0);
            n.bubbleW = Math.max(64, full ? bubbleTextWidth(full) + 24 : 0, maxHeadW);
          }
          const headH = headLines.length ? (headLines.length * 16 + 8) : 0;
          const w = n.bubbleW, h = headH + (full ? (headLines.length ? 20 : 30) : (headLines.length ? 4 : 30));
          if (n.bubbleHeadSig !== headSig) {
            n.bubbleHeadSig = headSig;
            n.bubbleHead.innerHTML = "";
            headLines.forEach((ln, idx) => {
              const ts = svgEl("tspan", { x: String(-w / 2 + 12), y: String(17 + idx * 16) }, n.bubbleHead);
              ts.textContent = ln;
            });
          } else if (headLines.length) {
            [...n.bubbleHead.children].forEach(ts => setA(ts, "x", String(-w / 2 + 12)));
          }
          setA(n.bubbleText, "y", headLines.length ? String(headH + 13) : "19.5");
          setA(n.bubbleRect, "height", String(h));
          const age = card ? now - n.taskPopAt : 9999;
          const pop = age < 420 && !NET_REDUCED ? 1 + 0.10 * Math.sin((age / 420) * Math.PI) : 1;
          const bx = Math.max(w / 2 + 4, Math.min(net.width - w / 2 - 4, n.x));
          setA(n.bubble, "transform", `translate(${bx.toFixed(1)},${(n.y - NET_R - 16 - h).toFixed(1)}) scale(${pop.toFixed(3)})`);
          setA(n.bubbleRect, "x", String(-w / 2));
          setA(n.bubbleRect, "width", String(w));
          setA(n.bubbleText, "x", String(-w / 2 + 12));
          setA(n.bubbleTail, "transform", `translate(${(n.x - bx).toFixed(1)},${h})`);
          n.bubble.classList.toggle("card", headLines.length > 0);
        }
      }

      // Edges: recompute geometry, state and ambient "streaming" particles.
      for (const e of net.edges.values()) {
        const d = netPath(e);
        if (d !== e.d) {
          e.d = d;
          e.base.setAttribute("d", d);
          e.flow.setAttribute("d", d);
          e.len = 0;
        }
        const A = net.nodes.get(e.a), B = net.nodes.get(e.b);
        const hidden = !!((A && A.collapsed) || (B && B.collapsed));
        if (hidden !== !!e.hidden) { e.hidden = hidden; e.g.classList.toggle("folded", hidden); }
        if (hidden) continue;
        const state = netEdgeState(e, now);
        if (state !== e.state) {
          e.state = state;
          e.g.setAttribute("class", `net-edge ${state}`);
        }
        setA(e.flow, "stroke", now - e.lastLinkAt < 2500 ? e.color : NET_KIND_COLORS.assign);
        if (state === "active" && d && !NET_REDUCED && now - e.lastAmbient > (fun.enabled ? 520 : 1400)) {
          e.lastAmbient = now;
          netSpawnPacket(e, { color: now - e.lastLinkAt < 2500 ? e.color : "#7dd3fc" });
        }
      }

      // Packets travel along their edge; labelled ones flash the receiving node.
      net.packets = net.packets.filter(p => {
        if (p.kind === "msg") return netStepMessage(p, now);
        const frac = (now - p.t0) / p.dur;
        if (frac >= 1 || !p.edge.d || !net.edges.has(p.edge.key)) {
          if (frac >= 1 && p.target) {
            const tgt = net.nodes.get(p.target);
            if (tgt) tgt.hitUntil = now + 650;
          }
          p.g.remove();
          return false;
        }
        const pt = netEdgePoint(p.edge, netEase(Math.max(0, frac)));
        if (!pt) return true;
        p.g.setAttribute("transform", `translate(${pt.x.toFixed(1)},${pt.y.toFixed(1)})`);
        const fade = frac < 0.1 ? frac / 0.1 : (frac > 0.88 ? (1 - frac) / 0.12 : 1);
        p.g.setAttribute("opacity", fade.toFixed(2));
        if (p.trail) p.trail.setAttribute("r", (10 + 4 * Math.sin(now / 90)).toFixed(1));
        return true;
      });

      funTick(now);
      thoughtTick(now);
      thoughtFollow(now);
      if (avatarStyleKey().startsWith("notionists-animated")) avatarAnimTick(now);
      if (ui.popOpen) positionAgentPop(false);
    }
    /* =====================================================================
       Fun layer: little bodies for the agents (idle + walk cycle), a coffee
       machine for /break, a copier for /stats, confetti, night sky & co.
       Everything here only decorates the network; it never changes data.
       ===================================================================== */
    const fun = {
      enabled: store("acp.fun") !== "0",
      override: new Map(),           // node key -> {x, y, why}
      props: {},                     // coffee / copier / card
      lastSceneTs: null, copier: null, breakSince: 0, lastTalk: 0, lastBored: 0,
      fx: null, bg: null, nightSig: "", lastFrame: 0,
    };
    const FUN_TALK = {
      en: ["Ahh, coffee ☕", "Who broke main?", "Anyone seen my semicolon?", "Tabs or spaces?", "One more cup…",
           "Did you rebase?", "It works on my machine", "Nice weather in the repo", "Lint is happy today",
           "I dreamt of merge conflicts", "Decaf? Never.", "Ship it! …after the break"],
      de: ["Ahh, Kaffee ☕", "Wer hat main kaputt gemacht?", "Hat wer mein Semikolon gesehen?", "Tabs oder Spaces?",
           "Noch eine Tasse…", "Schon rebased?", "Bei mir läuft's", "Schönes Wetter im Repo heute",
           "Der Linter ist gut drauf", "Hab von Merge-Konflikten geträumt", "Entkoffeiniert? Niemals.", "Ship it! …nach der Pause"],
    };
    const FUN_OOPS = { en: ["Oops…", "Hmm, again", "Back to it!"], de: ["Hoppla…", "Hm, nochmal", "Zurück an die Arbeit!"] };
    const FUN_YAY = { en: ["Yay!", "Done ✓", "Nailed it"], de: ["Juhu!", "Fertig ✓", "Sitzt!"] };
    const funPick = list => list[Math.floor(Math.random() * list.length)];
    const funLines = table => table[lang] || table.en;

    // Extra sounds (same quiet engine as the rest of the dashboard).
    SFX.coffee = () => [0, 0.12, 0.27, 0.36, 0.5].forEach((at, i) =>
      tone(170 + Math.random() * 90, { at, dur: 0.12, gain: 0.022 + i * 0.002, slide: 120 }));
    SFX.copier = () => { tone(140, { dur: 0.9, type: "triangle", gain: 0.02, slide: 210 }); tone(880, { at: 0.95, dur: 0.08, gain: 0.02 }); };
    SFX.paper = () => tone(2200, { dur: 0.16, gain: 0.012, slide: 700 });
    SFX.coin = () => { tone(1568, { dur: 0.07, gain: 0.014 }); tone(2093, { at: 0.06, dur: 0.12, gain: 0.012 }); };
    SFX_GAP.coin = 400;
    SFX.pop = () => [1320, 1760, 2093].forEach((f, i) => tone(f, { at: i * 0.05, dur: 0.12, gain: 0.018 }));
    SFX_GAP.paper = 250;

    /* ---------- bodies ---------- */

    /* ---------- bodies: limbs styled like the avatar orb ---------- */

    function funShade(hex, f) {
      const h = String(hex).replace("#", "");
      const n = parseInt(h.length === 3 ? h.split("").map(c => c + c).join("") : h, 16);
      const ch = s => Math.max(0, Math.min(255, Math.round(f < 0 ? ((n >> s) & 255) * (1 + f) : ((n >> s) & 255) + (255 - ((n >> s) & 255)) * f)));
      return "#" + [16, 8, 0].map(s => ch(s).toString(16).padStart(2, "0")).join("");
    }

    function funAvatarColors(seed) {
      const i = hashSeed(String(seed || "")) % 6;
      if (avatarStyleKey() === "initials") return INITIAL_PALETTES[i % INITIAL_PALETTES.length];
      const bg = "#" + AVATAR_BG[i % AVATAR_BG.length];
      return [funShade(bg, -0.08), funShade(bg, -0.42)];
    }

    function funTheme(n) {
      if (!n.rig || !n.seed) return;
      const key = avatarStyleKey() + "|" + n.seed;
      if (n.rig.themeKey === key) return;
      n.rig.themeKey = key;
      const [c1, c2] = funAvatarColors(n.seed);
      n.rig.stops[0].setAttribute("stop-color", funShade(c1, 0.12));
      n.rig.stops[1].setAttribute("stop-color", c2);
      n.rig.orbStops[0].setAttribute("stop-color", funShade(c1, 0.45));
      n.rig.orbStops[1].setAttribute("stop-color", c1);
      n.rig.orbStops[2].setAttribute("stop-color", funShade(c2, -0.15));
    }

    function funRig(n) {
      // Limbs sit behind the orb (the ring covers the joints) and use the avatar's own colours.
      const body = n.body;
      const rig = svgEl("g", { class: "fun-rig" });
      body.insertBefore(rig, body.querySelector(".net-track"));
      const id = "limb-" + n.key.replace(/[^a-z0-9_-]/gi, "_");
      const R = NET_R;
      const lin = svgEl("linearGradient", { id, gradientUnits: "userSpaceOnUse", x1: -R, y1: -6, x2: R * 0.6, y2: R + 16 }, net.defs);
      const stops = [svgEl("stop", { offset: "0%", "stop-color": "#94a3b8" }, lin), svgEl("stop", { offset: "100%", "stop-color": "#64748b" }, lin)];
      const rad = svgEl("radialGradient", { id: id + "-orb", cx: "35%", cy: "30%", r: "70%" }, net.defs);
      const orbStops = ["#cbd5e1", "#94a3b8", "#475569"].map((c, i) => svgEl("stop", { offset: ["0%", "55%", "100%"][i], "stop-color": c }, rad));
      const tube = () => {
        const g = svgEl("g", { class: "fun-limb" }, rig);
        return { g, main: svgEl("path", { class: "tube", stroke: `url(#${id})` }, g), shine: svgEl("path", { class: "shine" }, g) };
      };
      const orb = (rx, ry) => {
        const g = svgEl("g", { class: "fun-orb" }, rig);
        svgEl("ellipse", { rx, ry, fill: `url(#${id}-orb)` }, g);
        svgEl("ellipse", { class: "spec", cx: -rx * 0.32, cy: -ry * 0.38, rx: rx * 0.34, ry: ry * 0.26 }, g);
        return g;
      };
      const parts = {
        legL: tube(), legR: tube(), armL: tube(), armR: tube(),
        footL: orb(5.6, 3.5), footR: orb(5.6, 3.5), handL: orb(3.8, 3.8), handR: orb(3.8, 3.8),
      };
      // Props held in the right hand follow the hand.
      const grip = svgEl("g", { class: "fun-grip" }, rig);
      const cup = svgEl("g", { class: "fun-cup", transform: "translate(2,-4)", display: "none" }, grip);
      svgEl("rect", { x: -5, y: 0, width: 10, height: 10, rx: 2 }, cup);
      svgEl("path", { d: "M5 2.5 q4 0 4 3 q0 3 -4 3", fill: "none", "stroke-width": 1.6 }, cup);
      svgEl("ellipse", { cx: 0, cy: 1, rx: 4.2, ry: 1.3, class: "fun-coffee" }, cup);
      const steam = svgEl("g", { class: "fun-steam small" }, cup);
      [-2, 2].forEach((x, i) => svgEl("path", { d: `M${x} -2 q-2 -4 0 -7 q2 -3 0 -7`, style: `animation-delay:${i * 0.6}s` }, steam));
      const paper = svgEl("g", { class: "fun-paper", transform: "translate(-2,-15)", display: "none" }, grip);
      svgEl("rect", { x: 0, y: 0, width: 13, height: 17, rx: 1.5 }, paper);
      [4, 7.5, 11].forEach(y => svgEl("line", { x1: 2.5, x2: 10.5, y1: y, y2: y }, paper));
      // Props on top of the orb.
      const top = svgEl("g", { class: "fun-top" }, body);
      const laptop = svgEl("g", { class: "fun-laptop", transform: `translate(0,${R + 3})`, display: "none" }, top);
      const screen = svgEl("ellipse", { class: "screen", cx: 0, cy: -19, rx: 15, ry: 4 }, laptop);
      svgEl("rect", { class: "lid", x: -16, y: -20, width: 32, height: 20, rx: 3.5 }, laptop);
      svgEl("rect", { class: "lid-shine", x: -14, y: -18.5, width: 12, height: 17, rx: 2 }, laptop);
      svgEl("path", { class: "logo", d: "M0 -14.5 L3.9 -12.25 L3.9 -7.75 L0 -5.5 L-3.9 -7.75 L-3.9 -12.25 Z" }, laptop);
      svgEl("circle", { class: "logo-dot", cx: 0, cy: -10, r: 1.3 }, laptop);
      svgEl("rect", { class: "base", x: -18, y: -0.5, width: 36, height: 3.5, rx: 1.75 }, laptop);
      const stars = svgEl("g", { class: "fun-stars", display: "none" }, top);
      for (let i = 0; i < 3; i++) svgEl("path", { d: "M0 -4 L1.2 -1.2 L4 0 L1.2 1.2 L0 4 L-1.2 1.2 L-4 0 L-1.2 -1.2 Z" }, stars);
      const zzz = svgEl("g", { class: "fun-zzz", transform: `translate(${R - 4},${-R - 6})`, display: "none" }, top);
      ["z", "z", "Z"].forEach((c, i) => {
        const tx = svgEl("text", { x: i * 7, y: -i * 7, style: `animation-delay:${i * 0.7}s` }, zzz);
        tx.textContent = c;
      });
      n.rig = { root: rig, stops, orbStops, grip, cup, paper, laptop, screen, stars, zzz, themeKey: "", ...parts };
      n.fun = {
        seed: Math.random() * 1000, phase: 0, walk: 0, dir: 1, lastX: null, lastY: null, lastT: 0, gesture: null,
        hopT0: 0, ang: 0, av: 0, tiltTarget: 0, nextLook: performance.now() + 3000 + Math.random() * 6000,
        paperT0: 0, paperHome: 0, sipNext: 0, say: null,
      };
      funTheme(n);
      funApplyVisibility(n);
    }

    function funApplyVisibility(n) {
      if (!n.rig) return;
      n.rig.root.setAttribute("display", fun.enabled ? "inline" : "none");
      if (!fun.enabled) ["cup", "paper", "laptop", "stars", "zzz"].forEach(k => n.rig[k].setAttribute("display", "none"));
    }

    function funGesture(n, kind, dur = 520) {
      if (n && n.fun && fun.enabled) n.fun.gesture = { kind, t0: performance.now(), dur };
      if (kind === "throw") avatarGesture(n, "point", 1100);   // handing work over: the avatar points
      if (kind === "catch") avatarGesture(n, "ok", 900);
    }

    function funSay(n, text, ms = 3200) {
      if (n && n.fun && fun.enabled) { n.fun.say = { text, until: performance.now() + ms }; n.bubbleT0 = performance.now(); }
    }

    function funStatusChange(n, prev, status) {
      if (!n.fun || prev == null || prev === status) return;
      if ((status === "done" || status === "fallback") && prev === "running") {
        n.fun.hopT0 = performance.now();
        avatarGesture(n, "wave", 1800);  // finished: wave
        if (Math.random() < 0.35) funSay(n, funPick(funLines(FUN_YAY)), 1800);
      }
      if (status === "error") funSay(n, funPick(funLines(FUN_OOPS)), 2200);
    }

    function funTarget(n) {
      const o = fun.enabled ? fun.override.get(n.key) : null;  // coffee break / copier win over a manual spot
      if (!o && n.userPos && !n.collapsed) return n.userPos;
      return o || { x: n.tx, y: n.ty };
    }

    function funArrived(n) {
      const o = fun.override.get(n.key);
      return !!o && n.x != null && Math.hypot(n.x - o.x, n.y - o.y) < 4;
    }

    function funMove(n) {
      // Walk at a steady pace (agents stroll instead of teleporting); small corrections ease in.
      const tgt = funTarget(n);
      if (n.x == null || NET_REDUCED) { n.x = tgt.x; n.y = tgt.y; n.moving = false; return; }
      const dx = tgt.x - n.x, dy = tgt.y - n.y, dist = Math.hypot(dx, dy);
      n.moving = dist >= 0.05;
      if (!n.moving) return;
      const f = net.dtf || 1;  // frame-rate independent (the scheduler runs at 4-30 fps)
      const cap = fun.enabled && n.key !== "zed" ? Math.max(3.3, dist * 0.05) * f : Infinity;  // long ways: run
      const step = Math.min(dist * Math.min(1, 0.12 * f), cap);
      n.x += (dx / dist) * Math.max(step, Math.min(dist, 0.4));
      n.y += (dy / dist) * Math.max(step, Math.min(dist, 0.4));
    }

    function funLimbPath(t, x1, y1, cx, cy, x2, y2) {
      const d = `M${x1.toFixed(1)} ${y1.toFixed(1)} Q${cx.toFixed(1)} ${cy.toFixed(1)} ${x2.toFixed(1)} ${y2.toFixed(1)}`;
      t.main.setAttribute("d", d);
      t.shine.setAttribute("d", d);
    }

    function funAnimate(n, now) {
      // Moves the orb's "body" group (bob, squash, weight shift) and the limbs; the avatar image alone sways
      // on a spring. Names and labels never move.
      const f = n.fun;
      if (!f || !n.body) return;
      if (!fun.enabled || NET_REDUCED) {
        if (f.applied) { n.body.removeAttribute("transform"); if (n.img) n.img.removeAttribute("transform"); f.applied = false; }
        f.lastX = n.x; f.lastY = n.y;
        return;
      }
      // Idle agents (standing, not working, no gesture) only need ~10 updates/s for breathing.
      const idle = !n.moving && f.walk < 0.02 && n.status !== "running" && !f.gesture && !f.paperT0 && now - f.hopT0 > 800
        && Math.abs(f.av) < 0.02 && !fun.override.has(n.key);
      if (idle && f.applied && (net.frame + (n.key.length % 3)) % 3 !== 0) return;
      // Working (typing) or standing agents: 15 fps is plenty; walking/hopping ones keep the full rate.
      const lively = n.moving || f.walk > 0.05 || now - f.hopT0 < 800 || !!f.gesture;
      if (!lively && f.applied && (net.frame + (n.key.length % 2)) % 2 !== 0) return;
      f.applied = true;
      funTheme(n);
      const dt = Math.max(0.3, Math.min(3, (now - (f.lastT || now - 16.7)) / 16.7));
      f.lastT = now;
      const vx = f.lastX == null ? 0 : (n.x - f.lastX) / dt;
      const vy = f.lastY == null ? 0 : (n.y - f.lastY) / dt;
      const speed = Math.hypot(vx, vy);
      f.lastX = n.x; f.lastY = n.y;
      f.walk += ((speed > 0.35 ? 1 : 0) - f.walk) * Math.min(1, 0.14 * dt);
      if (Math.abs(vx) > 0.25) f.dir = Math.sign(vx);
      if (f.walk > 0.04) {
        const before = Math.floor(f.phase / Math.PI);
        f.phase += Math.min(0.42, 0.12 + speed * 0.1) * dt;
        if (f.walk > 0.5 && Math.floor(f.phase / Math.PI) !== before) funDust(n, Math.floor(f.phase / Math.PI) % 2 ? -9 : 9);
      }
      const w = f.walk, ph = f.phase, dir = f.dir || 1, R = NET_R;
      const status = n.status;
      const override = fun.override.get(n.key);
      const atCoffee = override?.why === "coffee" && funArrived(n);

      // Body: two bounces per stride with a little squash on contact; idle = breathing + weight shift.
      const step = Math.abs(Math.sin(ph));
      let bob = -w * step * 3.4 + (1 - w) * 0.9 * Math.sin(now / 900 + f.seed);
      let squash = w * 0.045 * (1 - step);  // only while walking: rescaling the avatar every frame is costly
      const sway = (1 - w) * 1.3 * Math.sin(now / 2300 + f.seed);

      // Arms: angles in degrees (0 = hanging), the hand follows with an elbow lag.
      let armL = w * -26 * dir * Math.sin(ph) + (1 - w) * 4 * Math.sin(now / 760 + f.seed);
      let armR = w * 26 * dir * Math.sin(ph) - (1 - w) * 4 * Math.sin(now / 760 + f.seed);
      const typing = status === "running" && w < 0.5 && !override;
      n.rig.laptop.setAttribute("display", typing ? "inline" : "none");
      if (typing) {
        armL = -44 + 9 * Math.sin(now / 55 + f.seed);
        armR = 44 + 9 * Math.sin(now / 55 + f.seed + 2.2);
        if (Math.floor(now / 130) % 3 === 0) n.rig.screen.setAttribute("class", "screen " + (Math.random() < 0.5 ? "a" : "b"));
      }
      n.rig.cup.setAttribute("display", atCoffee ? "inline" : "none");
      if (atCoffee) {
        armR = 20;
        if (!f.sipNext) f.sipNext = now + 2000 + Math.random() * 5000;
        if (now > f.sipNext) { f.gesture = { kind: "sip", t0: now, dur: 1400 }; f.sipNext = now + 5000 + Math.random() * 7000; }
      }
      if (f.paperT0) {
        const home = !fun.override.has(n.key) && Math.hypot(n.x - n.tx, n.y - n.ty) < 4;
        if (home && !f.paperHome) f.paperHome = now;
        const op = f.paperHome ? Math.max(0, 1 - (now - f.paperHome) / 6500) : 1;
        n.rig.paper.setAttribute("display", op > 0 ? "inline" : "none");
        n.rig.paper.setAttribute("opacity", op.toFixed(2));
        if (op > 0) armR = -60;
        if (op <= 0) { f.paperT0 = 0; f.paperHome = 0; }
      }
      const hop = (now - f.hopT0) / 760;
      if (hop >= 0 && hop < 1) {
        const b = Math.sin(hop * Math.PI * 2);
        bob -= 13 * Math.max(0, b);
        squash += b < 0 ? 0.08 * -b : -0.05 * b;  // crouch, then stretch in the air
        armL = 120; armR = -120;
      }
      if (f.gesture) {
        const p = (now - f.gesture.t0) / f.gesture.dur;
        if (p >= 1) f.gesture = null;
        else {
          const k = Math.sin(p * Math.PI);
          if (f.gesture.kind === "throw") armR = armR * (1 - k) - 135 * k;
          else if (f.gesture.kind === "catch") { armL = armL * (1 - k) + 80 * k; armR = armR * (1 - k) - 80 * k; }
          else if (f.gesture.kind === "sip") armR = armR * (1 - k) - 105 * k;
          else if (f.gesture.kind === "stretch") { armL = armL * (1 - k) + 160 * k; armR = armR * (1 - k) - 160 * k; bob -= 2.5 * k; squash -= 0.04 * k; }
        }
      }
      const dizzy = status === "error" && !override;
      n.rig.stars.setAttribute("display", dizzy ? "inline" : "none");
      if (dizzy) {
        [...n.rig.stars.children].forEach((st, i) => {
          const a = now / 420 + (i * Math.PI * 2) / 3;
          st.setAttribute("transform", `translate(${(16 * Math.cos(a)).toFixed(1)},${(-R - 8 + 4 * Math.sin(a)).toFixed(1)})`);
        });
        armL = -14; armR = 14;
      }
      const sleepy = atCoffee && fun.breakSince && now - fun.breakSince > 150000 && f.seed % 3 < 1.6;
      n.rig.zzz.setAttribute("display", sleepy ? "inline" : "none");

      // Legs: two-segment (quadratic) legs; feet stay planted on the ground while the body bobs.
      const ground = R + 11 - bob;
      [[n.rig.legL, n.rig.footL, -9, ph], [n.rig.legR, n.rig.footR, 9, ph + Math.PI]].forEach(([leg, foot, hx, p]) => {
        const swing = Math.max(0, Math.cos(p));
        const fx = hx + dir * 7.5 * w * Math.sin(p) - sway * 0.7;
        const fy = ground - 5.5 * w * swing;
        const hipY = R - 5;
        const knee = dir * (1.6 + 4 * w * swing) + (1 - w) * Math.sign(hx) * 1.3;
        funLimbPath(leg, hx, hipY, (hx + fx) / 2 + knee, (hipY + fy) / 2 + 1.5, fx, fy);
        foot.setAttribute("transform", `translate(${(fx + dir * 1.6).toFixed(1)},${(fy + 1.2).toFixed(1)}) rotate(${(dir * 14 * w * swing).toFixed(1)})`);
      });
      const lag = 14 * w * Math.sin(ph - 0.7) * dir;
      [[n.rig.armL, n.rig.handL, -1, armL], [n.rig.armR, n.rig.handR, 1, armR]].forEach(([arm, hand, side, deg]) => {
        const sx = side * (R - 4), sy = 3;
        const rot = (vx0, vy0, a) => {
          const r = (a * Math.PI) / 180;
          return [vx0 * Math.cos(r) - vy0 * Math.sin(r), vx0 * Math.sin(r) + vy0 * Math.cos(r)];
        };
        const [hxv, hyv] = rot(side * 10, 11, deg);
        const [exv, eyv] = rot(side * 7.5, 3.5, deg - lag * side);
        const hxp = sx + hxv, hyp = sy + hyv;
        funLimbPath(arm, sx, sy, sx + exv, sy + eyv, hxp, hyp);
        hand.setAttribute("transform", `translate(${hxp.toFixed(1)},${hyp.toFixed(1)})`);
        if (side === 1) n.rig.grip.setAttribute("transform", `translate(${hxp.toFixed(1)},${hyp.toFixed(1)})`);
      });

      // Only the avatar image sways — a damped spring that leans into the movement and overshoots a little.
      // From time to time an agent that stands still turns its head: a heavy, damped spring, so the face swings
      // past the target, settles, holds a moment and swings back.
      if (w < 0.3 && !f.gesture && now > (f.nextLook || 0)) {
        if (f.tiltTarget) { f.tiltTarget = 0; f.nextLook = now + 3500 + Math.random() * 9000; }
        else {
          const big = status === "running" ? 9 : 16;
          f.tiltTarget = (Math.random() < 0.5 ? -1 : 1) * (big * (0.6 + Math.random() * 0.4));
          f.av += -Math.sign(f.tiltTarget) * 0.6;  // a tiny wind-up the other way before the swing
          f.nextLook = now + 900 + Math.random() * 1200;
        }
      } else if (w >= 0.3) f.tiltTarget = 0;
      const target = Math.max(-14, Math.min(14, vx * 3.4)) + (1 - w) * 2.4 * Math.sin(now / 1500 + f.seed) + (f.tiltTarget || 0);
      f.av += (target - f.ang) * 0.032 * dt;   // softer spring = more weight
      f.av *= Math.pow(0.9, dt);               // less damping = a visible overshoot
      f.ang += f.av * dt;
      const shift = Math.max(-2.2, Math.min(2.2, f.ang * 0.12));  // the face leans a little into the turn
      if (n.img) n.img.setAttribute("transform", `translate(${shift.toFixed(2)},${(Math.abs(f.ang) * 0.03).toFixed(2)}) rotate(${f.ang.toFixed(2)})`);
      const pivot = R + 11;
      n.body.setAttribute("transform",
        `translate(${sway.toFixed(2)},${bob.toFixed(2)}) translate(0,${pivot}) scale(${(1 + squash).toFixed(3)},${(1 - squash).toFixed(3)}) translate(0,${-pivot})`);
    }

    function funDust(n, side = 10) {
      if (!fun.fx || NET_REDUCED) return;
      const p = svgEl("circle", { class: "fun-dust", cx: (n.x + side).toFixed(1), cy: (n.y + NET_R + 14).toFixed(1), r: 2.5 }, fun.fx);
      setTimeout(() => p.remove(), 650);
    }

    function funConfetti(x, y, count = 26) {
      if (!fun.enabled || !fun.fx || NET_REDUCED) return;
      const colors = ["#f73e9a", "#04adff", "#22c55e", "#f59e0b", "#a855f7", "#fde047"];
      for (let i = 0; i < count; i++) {
        const a = -Math.PI / 2 + (Math.random() - 0.5) * 2.4;
        const v = 90 + Math.random() * 120;
        const el = svgEl("rect", { width: 5, height: 3, rx: 1, fill: colors[i % colors.length], class: "fun-confetti" }, fun.fx);
        el.style.setProperty("--dx", (Math.cos(a) * v).toFixed(0) + "px");
        el.style.setProperty("--dy", (Math.sin(a) * v).toFixed(0) + "px");
        el.style.setProperty("--rot", (Math.random() * 720 - 360).toFixed(0) + "deg");
        el.setAttribute("x", x); el.setAttribute("y", y);
        el.style.transformOrigin = `${x}px ${y}px`;
        setTimeout(() => el.remove(), 1700);
      }
      playSound("pop");
    }

    function funOnLink(link) {
      if (!fun.enabled) return;
      if (link.kind === "deliver") {
        const src = net.nodes.get(link.from) || net.nodes.get("zed");
        if (src) setTimeout(() => funConfetti(src.x, src.y - NET_R), 1900);
      }
    }

    /* ---------- props: coffee machine & copier ---------- */

    // Props are drawn like the agent avatars: halo, progress ring, gradient core, line icon, name + sub label.
    const FUN_PROP_STYLE = {
      coffee: { r: 44, c1: "#fbbf24", c2: "#b45309", ring: "#f59e0b",
        icon: "M17 8h1a4 4 0 1 1 0 8h-1M3 8h14v9a4 4 0 0 1-4 4H7a4 4 0 0 1-4-4ZM6 2v2M10 2v2M14 2v2" },
      copier: { r: 44, c1: "#38bdf8", c2: "#4f46e5", ring: "#22d3ee",
        icon: "M6 9V2h12v7M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2M6 14h12v8H6zM18 12h.01" },
    };

    function funProp(kind) {
      if (fun.props[kind]) return fun.props[kind];
      const S = FUN_PROP_STYLE[kind];
      const gid = "fun-grad-" + kind;
      if (!document.getElementById(gid)) {
        const grad = svgEl("radialGradient", { id: gid, cx: "35%", cy: "30%", r: "75%" }, net.defs);
        svgEl("stop", { offset: "0%", "stop-color": S.c1 }, grad);
        svgEl("stop", { offset: "100%", "stop-color": S.c2 }, grad);
      }
      const g = svgEl("g", { class: `fun-prop fun-${kind}`, opacity: 0 }, net.layers.props);
      const body = svgEl("g", {}, g);
      const prop = { g, body, appear: 0, want: 1, x: 0, y: 0, kind };
      const R = S.r;
      svgEl("ellipse", { class: "shadow", cx: 0, cy: R + 12, rx: R * 0.8, ry: 6 }, body);
      [0, 1].forEach(i => svgEl("circle", { class: "fun-prop-halo" + (i ? " h2" : ""), r: R + 7, stroke: S.ring }, body));
      if (kind === "copier") {  // the sheet sits behind the bubble and slides out to the left
        prop.sheet = svgEl("g", { class: "sheet", display: "none" }, body);
        svgEl("rect", { x: -11, y: -14, width: 22, height: 28, rx: 3 }, prop.sheet);
        [-7, -2, 3, 8].forEach((y, i) => svgEl("line", { x1: -6, x2: i === 3 ? 1 : 6, y1: y, y2: y }, prop.sheet));
      }
      svgEl("circle", { class: "fun-prop-track", r: R + 7 }, body);
      prop.circ = 2 * Math.PI * (R + 7);
      prop.ring = svgEl("circle", {
        class: "fun-prop-ring", r: R + 7, stroke: S.ring, color: S.ring, transform: "rotate(-90)",
        "stroke-dasharray": `0 ${prop.circ.toFixed(1)}`,
      }, body);
      svgEl("circle", { class: "fun-prop-core", r: R, fill: `url(#${gid})` }, body);
      svgEl("ellipse", { class: "fun-prop-gloss", cx: -R * 0.25, cy: -R * 0.45, rx: R * 0.55, ry: R * 0.28 }, body);
      const icon = svgEl("g", { transform: "translate(-21.6,-21.6) scale(1.8)" }, body);
      svgEl("path", { class: "fun-prop-icon", d: S.icon }, icon);
      if (kind === "coffee") {
        const steam = svgEl("g", { class: "fun-steam", transform: `translate(0,${-R - 12})` }, body);
        [-11, 0, 11].forEach((x, i) => svgEl("path", { d: `M${x} 0 q-4 -7 0 -13 q4 -6 0 -13`, style: `animation-delay:${i * 0.55}s` }, steam));
      }
      prop.badge = svgEl("g", { transform: `translate(${(R * 0.72).toFixed(1)},${(-R * 0.72).toFixed(1)})` }, body);
      prop.badgeCircle = svgEl("circle", { class: "fun-prop-badge", r: 10 }, prop.badge);
      prop.badgeText = svgEl("text", { class: "fun-prop-badge-text", "text-anchor": "middle", y: 4 }, prop.badge);
      prop.caption = svgEl("text", { class: "net-label", "text-anchor": "middle", y: R + 30 }, body);
      prop.label = svgEl("text", { class: "net-sub", "text-anchor": "middle", y: R + 44 }, body);
      fun.props[kind] = prop;
      return prop;
    }

    function funPropRing(prop, frac, spin) {
      const f = Math.max(0, Math.min(1, frac));
      prop.ring.setAttribute("stroke-dasharray", spin ? `${(prop.circ * 0.22).toFixed(1)} ${prop.circ.toFixed(1)}`
        : `${(prop.circ * f).toFixed(1)} ${prop.circ.toFixed(1)}`);
      prop.ring.classList.toggle("spin", !!spin);
    }

    function funStepProp(prop, now) {
      prop.appear += ((prop.want ? 1 : 0) - prop.appear) * (prop.want ? 0.09 : 0.14);
      const s = prop.want ? 1 - Math.pow(1 - prop.appear, 3) * Math.cos(prop.appear * 9) * 0.6 : prop.appear;
      prop.g.setAttribute("opacity", Math.min(1, prop.appear * 1.4).toFixed(2));
      prop.g.setAttribute("transform", `translate(${prop.x.toFixed(1)},${prop.y.toFixed(1)}) scale(${Math.max(0.01, s).toFixed(3)})`);
      return prop.want || prop.appear > 0.01;
    }

    function funDropProp(kind) {
      const p = fun.props[kind];
      if (p) p.want = 0;
    }

    function funWorkers() {
      return [...net.nodes.values()].filter(n => n.key !== "zed" && n.rig && !n.collapsed);
    }

    function funCoffeeSlots(count, cx, cy) {
      // Agents gather around the machine in rings.
      const out = [];
      let ring = 0, placed = 0;
      while (placed < count) {
        const r = 160 + ring * 118;
        const cap = Math.max(4, Math.floor((2 * Math.PI * r) / 128));
        const n = Math.min(cap, count - placed);
        for (let i = 0; i < n; i++) {
          const a = Math.PI * 0.62 + (i * 2 * Math.PI) / n + ring * 0.35;
          out.push({
            x: Math.max(56, Math.min(net.width - 56, cx + r * Math.cos(a))),
            y: Math.max(70, Math.min(net.height - 80, cy + r * Math.sin(a) * 0.9)),
          });
        }
        placed += n; ring++;
      }
      return out;
    }

    function funScene(data) {
      const st = data.status || {};
      const cp = data.checkpoint || {};
      const state = String(st.state || "").toUpperCase();
      const pausedNow = state === "ON_BREAK" || (cp.state === "ON_BREAK" && state !== "RUNNING");
      const onBreak = fun.enabled && pausedNow;
      const breakComing = fun.enabled && state === "RUNNING" && !!st.break_requested;
      net.svg.classList.toggle("scene-break", onBreak);
      funPauseOverlay(pausedNow && !fun.enabled, Number(cp.break_until || st.resume_at || 0) * 1000, !!cp.waiting);

      // Coffee machine: appears with the break request, the team strolls over when idle.
      for (const [key, o] of [...fun.override]) if (o.why === "coffee") fun.override.delete(key);
      if (onBreak || breakComing) {
        const m = funProp("coffee");
        m.want = 1;
        m.x = net.width * 0.56; m.y = net.height * 0.5;
        const until = Number(cp.break_until || st.resume_at || 0) * 1000;
        m.caption.textContent = t("fun.breakroom");
        m.label.textContent = until ? t("fun.until", { at: fmtClock(until) }) : (onBreak ? t("fun.openEnded") : t("fun.soon"));
        if (!fun.breakSince && onBreak) { fun.breakSince = performance.now(); fun.breakWall = Date.now(); playSound("coffee"); }
        if (until && onBreak) funPropRing(m, (until - Date.now()) / Math.max(1, until - (fun.breakWall || Date.now())), false);
        else funPropRing(m, 0, true);
        m.badgeCircle.setAttribute("class", "fun-prop-badge " + (onBreak ? "on" : "wait"));
        m.badgeText.textContent = String(funWorkers().filter(n => fun.override.get(n.key)?.why === "coffee" && funArrived(n)).length || "");
        const goers = funWorkers().filter(n => onBreak || n.status !== "running");
        const slots = funCoffeeSlots(goers.length, m.x, m.y);
        goers.sort((a, b) => a.key.localeCompare(b.key)).forEach((n, i) => {
          if (!fun.copier || !fun.copier.queue.includes(n.key)) fun.override.set(n.key, { ...slots[i], why: "coffee" });
        });
      } else {
        funDropProp("coffee");
        fun.breakSince = 0; fun.breakWall = 0;
      }

      // Copier: /stats wrote a scene; play each one once.
      const scene = data.scene;
      const serverNow = Date.now() / 1000 + net.clockOffset;
      if (scene && scene.kind === "stats") {
        if (fun.lastSceneTs == null && serverNow - scene.ts > 20) fun.lastSceneTs = scene.ts;  // old one on page load
        if (scene.ts !== fun.lastSceneTs && serverNow - scene.ts < 120) {
          fun.lastSceneTs = scene.ts;
          if (fun.enabled) funStartCopier(scene);
        }
      }
    }

    function funStartCopier(scene) {
      const c = funProp("copier");
      c.want = 1;
      c.x = net.width * 0.5; c.y = net.height - 110;
      c.caption.textContent = t("fun.copier");
      c.badgeCircle.setAttribute("class", "fun-prop-badge on");
      c.badgeText.textContent = "";
      playSound("copier");
      const queue = funWorkers().sort((a, b) => a.key.localeCompare(b.key)).map(n => n.key);
      fun.copier = { queue, total: queue.length, served: [], t0: performance.now(), printT0: 0, lines: scene.lines || [], done: false };
      c.label.textContent = t("fun.printing", { n: 0, total: queue.length });
      funPropRing(c, 0, false);
    }

    function funStepCopier(now) {
      const cp = fun.copier;
      if (!cp) return;
      const c = fun.props.copier;
      // Line up to the left of the copier, several rows if needed.
      const headX = c.x - 104, headY = c.y - 4;
      const perRow = Math.max(1, Math.floor((headX - 56) / 108) + 1);
      cp.queue.forEach((key, i) => {
        const row = Math.floor(i / perRow), col = i % perRow;
        fun.override.set(key, { x: headX - col * 108, y: headY - row * 128, why: "copier" });
      });
      const head = cp.queue.length ? net.nodes.get(cp.queue[0]) : null;
      if (cp.queue.length && !head) { cp.queue.shift(); return; }
      if (head && funArrived(head)) {
        if (!cp.printT0) { cp.printT0 = now; playSound("copier"); }
        const p = (now - cp.printT0) / 1100;
        c.sheet.setAttribute("display", "inline");
        funPropRing(c, (cp.served.length + Math.min(1, p)) / Math.max(1, cp.total), false);
        c.sheet.setAttribute("transform", `translate(${(-20 - 52 * netEase(Math.min(1, p))).toFixed(1)},${(8 * Math.min(1, p)).toFixed(1)}) rotate(${(-8 * Math.min(1, p)).toFixed(1)})`);
        if (p >= 1) {
          c.sheet.setAttribute("display", "none");
          head.fun.paperT0 = now; head.fun.paperHome = 0;
          funGesture(head, "catch", 450);
          playSound("paper");
          cp.queue.shift();
          cp.served.push(head.key);
          c.label.textContent = t("fun.printing", { n: cp.served.length, total: cp.total });
          fun.override.delete(head.key);
          cp.printT0 = 0;
        }
      } else if (!cp.queue.length) {
        if (!cp.done) {
          cp.done = true; cp.doneAt = now;
          if (!cp.served.length) { c.sheet.setAttribute("display", "inline"); c.sheet.setAttribute("transform", "translate(-72,8) rotate(-8)"); playSound("paper"); }
          c.label.textContent = t("fun.printed");
          funPropRing(c, 1, false);
          funShowCard(cp.lines);
        }
        if (now - cp.doneAt > 2600) {
          c.badgeCircle.setAttribute("class", "fun-prop-badge done");
          c.sheet.setAttribute("display", "none");
          funDropProp("copier");
          fun.copier = null;
        }
      }
    }

    function funShowCard(lines) {
      const stage = document.getElementById("net-stage");
      let card = document.getElementById("fun-card");
      if (!card) {
        card = document.createElement("div");
        card.id = "fun-card";
        card.className = "fun-card";
        card.addEventListener("click", () => card.classList.remove("show"));
        stage.appendChild(card);
      }
      card.innerHTML = `<div class="fun-card-title">🖨️ ${escapeHtml(t("fun.statsTitle"))}</div>`
        + (lines || []).map(l => `<div class="fun-card-line">${escapeHtml(l)}</div>`).join("")
        + `<div class="fun-card-foot">${escapeHtml(new Date().toLocaleString(lang === "de" ? "de-AT" : undefined))}</div>`;
      card.classList.remove("show");
      void card.offsetWidth;
      card.classList.add("show");
      clearTimeout(fun.cardTimer);
      fun.cardTimer = setTimeout(() => card.classList.remove("show"), 15000);
    }

    /* ---------- ambience ---------- */

    function funNight() {
      if (!fun.bg) return;
      const h = new Date().getHours();
      const night = fun.enabled && (h >= 21 || h < 6);
      const sig = night + "|" + Math.round(net.width) + "x" + Math.round(net.height);
      if (sig === fun.nightSig) return;
      fun.nightSig = sig;
      fun.bg.innerHTML = "";
      if (!night) return;
      const moon = svgEl("g", { class: "fun-moon", transform: `translate(${Math.min(170, net.width * 0.15)},40)` }, fun.bg);
      svgEl("circle", { r: 15 }, moon);
      svgEl("circle", { class: "bite", cx: 7, cy: -5, r: 13 }, moon);
      for (let i = 0; i < 26; i++) {
        svgEl("circle", {
          class: "fun-star", cx: (Math.random() * net.width).toFixed(0), cy: (Math.random() * net.height * 0.9).toFixed(0),
          r: (0.6 + Math.random() * 1.1).toFixed(1), style: `animation-delay:${(Math.random() * 4).toFixed(1)}s`,
        }, fun.bg);
      }
    }

    function funAmbient(now, data) {
      if (!fun.enabled) return;
      const nodes = funWorkers();
      // Break small talk.
      const talkers = nodes.filter(n => fun.override.get(n.key)?.why === "coffee" && funArrived(n));
      if (talkers.length && now - fun.lastTalk > 7000 + Math.random() * 4000) {
        fun.lastTalk = now;
        const n = funPick(talkers);
        funSay(n, funPick(funLines(FUN_TALK)), 3400);
        if (Math.random() < 0.4) playSound("coffee");
      }
      // Bored agents stretch while others work.
      const idle = nodes.filter(n => (n.status === "done" || n.status === "pending") && !fun.override.has(n.key));
      if (idle.length && now - fun.lastBored > 14000 + Math.random() * 12000) {
        fun.lastBored = now;
        funGesture(funPick(idle), "stretch", 1400);
      }
    }

    function funTick(now) {
      gridTick(now);
      for (const kind of Object.keys(fun.props)) {
        const p = fun.props[kind];
        if (!funStepProp(p, now)) { p.g.remove(); delete fun.props[kind]; }
      }
      if (fun.copier && fun.props.copier) funStepCopier(now);
      funAmbient(now);
      if (now - fun.lastFrame > 30000) { fun.lastFrame = now; funNight(); }
      const hub = net.nodes.get("zed");
      if (hub && hub.hex) setA(hub.hex, "transform", fun.enabled && hub.status === "running" ? `rotate(${((now / 40) % 360).toFixed(1)})` : "");
    }

    /* ---------- plain pause sign (effects off) ---------- */
    function funPauseOverlay(show, until, waiting) {
      const stage = document.getElementById("net-stage");
      if (!stage) return;
      let ov = document.getElementById("net-pause");
      if (!ov) {
        ov = document.createElement("div");
        ov.id = "net-pause";
        ov.className = "net-pause";
        ov.innerHTML = '<div class="np-card"><div class="np-icon"><span></span><span></span></div>' +
          '<div class="np-title"></div><div class="np-sub"></div><button class="brk-btn primary np-resume" hidden></button></div>';
        ov.querySelector(".np-resume").addEventListener("click", () => postBreak("resume_now"));
        stage.appendChild(ov);
      }
      ov.classList.toggle("show", show);
      if (!show) return;
      ov.querySelector(".np-title").textContent = t("fun.pausedTitle");
      ov.querySelector(".np-sub").textContent = until ? t("fun.until", { at: fmtClock(until) }) : t("fun.openEnded");
      const rb = ov.querySelector(".np-resume");
      rb.textContent = t("brk.resumeNow");
      rb.hidden = !waiting;
    }

    function funSyncSwitch() {
      const btn = document.getElementById("fun-btn");
      if (!btn) return;
      btn.classList.toggle("on", fun.enabled);
      btn.setAttribute("aria-checked", fun.enabled ? "true" : "false");
    }


    /* ---------- thought bubbles: short inner monologue, written by a tiny local model (or canned lines) ---------- */
    const THOUGHT_CANNED = {
      en: { developer: ["Just one more semicolon…", "This function is judging me", "Who named this variable?", "Refactor later. Probably."],
            tester: ["What if I click it twice?", "Edge cases are my cardio", "Green is my favourite colour", "Trust, but verify"],
            designer: ["Needs more whitespace", "Is that 2px off?", "Rounded corners fix everything", "Contrast, my old friend"],
            optimizer: ["This loop feels slow", "Cache all the things", "O(n²)? Not on my watch", "Milliseconds matter"],
            guardian: ["Escaped. Sanitised. Nonced.", "Who left this door open?", "Trust no input", "Capabilities first"],
            writer: ["Fewer words, more meaning", "Oxford comma: yes", "Changelog poetry time", "Explaining it to future me"],
            any: ["Hmm…", "I should hydrate", "Almost there", "Big brain moment", "Was that a bug or a feature?", "Coffee soon?"] },
      de: { developer: ["Nur noch ein Semikolon…", "Diese Funktion verurteilt mich", "Wer hat das so benannt?", "Später refactoren. Vielleicht."],
            tester: ["Was, wenn ich zweimal klicke?", "Grenzfälle sind mein Cardio", "Grün ist meine Lieblingsfarbe", "Vertrauen ist gut, Test ist besser"],
            designer: ["Braucht mehr Weißraum", "Sind das 2 px zu viel?", "Runde Ecken retten alles", "Kontrast, alter Freund"],
            optimizer: ["Diese Schleife fühlt sich langsam an", "Alles cachen!", "O(n²)? Nicht mit mir", "Millisekunden zählen"],
            guardian: ["Escaped. Sanitized. Nonce.", "Wer hat die Tür offen gelassen?", "Traue keiner Eingabe", "Erst Berechtigungen prüfen"],
            writer: ["Weniger Worte, mehr Sinn", "Changelog-Poesie", "Für mein zukünftiges Ich erklärt", "Ein Komma zu viel?"],
            any: ["Hmm…", "Ich sollte was trinken", "Fast geschafft", "Geistesblitz!", "Bug oder Feature?", "Bald Kaffee?"] },
    };
    const thoughts = { enabled: (store("acp.thoughts") ?? "1") === "1", data: {}, available: false, fetchedAt: 0, nextAt: 0 };

    function setThoughts(on) {
      thoughts.enabled = on;
      store("acp.thoughts", on ? "1" : "0");
      const b = document.getElementById("thought-btn");
      if (b) { b.classList.toggle("on", on); b.setAttribute("aria-checked", on ? "true" : "false"); }
      playSound(on ? "toggleOn" : "toggleOff");
      if (!on) for (const n of net.nodes.values()) if (n.thought) n.thought.classList.remove("show");
    }

    async function fetchThoughts() {
      thoughts.fetchedAt = Date.now();
      try {
        const res = await fetch(`/api/thoughts?${projQS}&lang=${lang}`, { cache: "no-store" });
        const d = await res.json();
        thoughts.available = !!d.available;
        thoughts.data = d.thoughts || {};
      } catch (_) { thoughts.available = false; }
    }

    function thoughtFor(n) {
      const fresh = thoughts.data[n.key];
      if (fresh && fresh !== n.lastThought) return fresh;
      const pool = THOUGHT_CANNED[lang] || THOUGHT_CANNED.en;
      const list = (pool[n.persona] || []).concat(pool.any);
      return list[Math.floor(Math.random() * list.length)];
    }

    function thoughtTick(now) {
      if (!thoughts.enabled || !fun.enabled || NET_REDUCED || !net.ready) return;
      if (Date.now() - thoughts.fetchedAt > 30000) fetchThoughts();
      if (now < thoughts.nextAt) return;
      thoughts.nextAt = now + 7000 + Math.random() * 9000;
      const cands = [...net.nodes.values()].filter(n => !isHub(n.key) && !n.collapsed && !n.parked && n.x != null
        && n.bubbleOpacity < 0.05 && n.status !== "error");
      if (!cands.length) return;
      const n = cands[Math.floor(Math.random() * cands.length)];
      const text = thoughtFor(n);
      if (!text) return;
      n.lastThought = text;
      if (!n.thought) {
        n.thought = svgEl("g", { class: "net-thought" }, net.layers.bubbles);
        n.thought.__owner = n.key;
        n.thoughtIn = svgEl("g", { class: "th-in" }, n.thought);
        n.thoughtPuffs = [svgEl("circle", { class: "puff p1", r: 2.6 }, n.thoughtIn), svgEl("circle", { class: "puff p2", r: 4.4 }, n.thoughtIn)];
        n.thoughtCloud = svgEl("g", { class: "th-cloud" }, n.thoughtIn);
        n.thoughtRect = svgEl("rect", { rx: 14, ry: 14, height: 28 }, n.thoughtCloud);
        n.thoughtText = svgEl("text", { y: 18.5 }, n.thoughtCloud);
      }
      const label = netTrunc(text, 44);
      n.thoughtText.textContent = label;
      n.thoughtW = Math.min(310, 24 + label.length * 6.3);
      n.thoughtRect.setAttribute("x", -n.thoughtW / 2); n.thoughtRect.setAttribute("width", n.thoughtW);
      n.thoughtText.setAttribute("x", 0);
      // The bubble takes the agent's colour (persona, otherwise its status).
      const pc = (PERSONA_META[n.persona] || [])[0] || NET_STATUS_COLORS[n.status] || "#04adff";
      n.thought.style.setProperty("--tc", pc);
      n.thoughtSide = null;  // orientation is decided in thoughtFollow (it can change while the agent walks)
      n.thoughtUntil = now + 5600;
      n.thought.classList.remove("show"); void n.thought.getBBox; n.thought.classList.add("show");
      playSound("hover");
    }

    function thoughtFollow(now) {
      // Orphans (agent removed or re-created) never float around on their own.
      for (const el of net.layers.bubbles.querySelectorAll(".net-thought")) {
        const owner = el.__owner && net.nodes.get(el.__owner);
        if (!owner || owner.thought !== el) el.remove();
      }
      // Visible part of the world (the bubble turns away from the screen edges and the inspector drawer).
      const vx0 = -cam.x / cam.k, vx1 = (net.vw - camDrawerW() - cam.x) / cam.k, vy0 = -cam.y / cam.k;
      for (const n of net.nodes.values()) {
        if (!n.thought) continue;
        if (now > (n.thoughtUntil || 0) || n.collapsed || n.parked || n.bubbleOpacity > 0.05 || n.x == null) {
          n.thought.classList.remove("show"); continue;
        }
        const w = n.thoughtW || 120;
        // Prefer up-right; flip left near the right edge, below near the top.
        let sx = n.thoughtSide ? n.thoughtSide[0] : 1, sy = n.thoughtSide ? n.thoughtSide[1] : -1;
        if (n.x + 22 + w > vx1 - 6) sx = -1; else if (n.x - 22 - w < vx0 + 6) sx = 1;
        if (n.y - NET_R - 74 < vy0 + 4) sy = 1; else if (sy === 1 && n.y - NET_R - 74 > vy0 + 40) sy = -1;
        n.thoughtSide = [sx, sy];
        const cx = n.x + sx * (w / 2 + 16), cy = sy < 0 ? n.y - NET_R - 62 : n.y + NET_R + 34;
        setA(n.thought, "transform", `translate(${cx.toFixed(0)},${cy.toFixed(0)})`);
        // Little puffs lead from the agent's head to the cloud's nearest corner.
        const hx = n.x + sx * 14 - cx, hy = n.y + sy * (NET_R - 2) - cy;
        const kx = -sx * (w / 2 - 16), ky = sy < 0 ? 28 : 0;
        const [p1, p2] = n.thoughtPuffs;
        setA(p1, "cx", (hx + (kx - hx) * 0.3).toFixed(1)); setA(p1, "cy", (hy + (ky - hy) * 0.3).toFixed(1));
        setA(p2, "cx", (hx + (kx - hx) * 0.65).toFixed(1)); setA(p2, "cy", (hy + (ky - hy) * 0.65).toFixed(1));
        setA(n.thoughtCloud, "style", `transform-origin:${sx > 0 ? "0%" : "100%"} ${sy < 0 ? "100%" : "0%"}`);
      }
    }

    function initThoughts() {
      const b = document.getElementById("thought-btn");
      if (!b) return;
      b.classList.toggle("on", thoughts.enabled);
      b.setAttribute("aria-checked", thoughts.enabled ? "true" : "false");
      b.addEventListener("click", ev => { ev.stopPropagation(); setThoughts(!thoughts.enabled); feedbackPulse(b); });
    }


    /* ---------- animated avatars (Notionists frames) ---------- */
    function avatarAnimTick(now) {
      if (dice.state === "idle") diceLoad();
      for (const n of net.nodes.values()) {
        if (!n.img || isHub(n.key) || n.parked || !n.seed) continue;
        const fr = n.frames && n.frames.seed === n.seed && n.frames.style === avatarStyleKey() ? n.frames : null;
        if (!fr) {
          if (dice.state === "loading") continue;  // wait a moment for the local frames
          const f = avatarFrames(n.avatarSeed || String(n.seed).split("|").slice(1).join("|"));
          n.frames = f ? { ...f, seed: n.seed, style: avatarStyleKey(), bad: new Set() } : { seed: n.seed, style: avatarStyleKey(), none: true };
          if (f && !f.local) {  // web API only: fetch frames lazily, one at a time, and stop at the first refusal (429)
            n.frames.lazy = true;
          }
          continue;
        }
        if (fr.none) continue;
        const ok = u => {
          if (!u || fr.bad.has(u)) return false;
          if (!fr.lazy) return true;
          fr.loaded = fr.loaded || new Set();
          if (fr.loaded.has(u)) return true;
          if (!dice.throttled && !fr.pending) {
            fr.pending = true;
            const im = new Image();
            im.onload = () => { fr.loaded.add(u); fr.pending = false; };
            im.onerror = () => { fr.bad.add(u); fr.pending = false; dice.throttled = true; setTimeout(() => { dice.throttled = false; }, 60000); };
            im.src = u;
          }
          return false;
        };
        let url = fr.base;
        if (fun.enabled && !NET_REDUCED) {
          const g = n.avatarGesture && now < n.avatarGesture.until ? n.avatarGesture.kind : null;
          if (g && ok(fr[g])) url = fr[g];
          else if (n.status === "running" && n.bubbleFull && n.bubbleShown < n.bubbleFull.length) {
            const u = fr.talk[Math.floor(now / 170) % fr.talk.length];  // talking while its words appear
            if (ok(u)) url = u;
          } else if (n.status === "running" && Math.floor(now / 2600 + n.key.length) % 5 === 0 && ok(fr.brows)) url = fr.brows;
          else if (n.status === "pending" && Math.floor(now / 9000 + n.key.length) % 6 === 0 && ok(fr.phone)) url = fr.phone;
        }
        setA(n.img, "href", url);
      }
    }
    function avatarGesture(n, kind, ms) { if (n) n.avatarGesture = { kind, until: performance.now() + ms }; }

    function setFun(on) {
      fun.enabled = on;
      playSound(on ? "toggleOn" : "toggleOff");
      const fb = document.getElementById("fun-btn");
      if (fb) feedbackPulse(fb);
      document.documentElement.classList.toggle("fx-off", !on);
      netKick();
      store("acp.fun", on ? "1" : "0");
      funSyncSwitch();
      for (const n of net.nodes.values()) funApplyVisibility(n);
      if (!on) {
        fun.override.clear();
        fun.copier = null;
        Object.keys(fun.props).forEach(funDropProp);
        net.svg && net.svg.classList.remove("scene-break");
      }
      fun.nightSig = "";
      funNight();
      if (ui.data) render(ui.data);
    }

    /* ---------- responsive light grid (part of the stage design, always on) ---------- */

    const grid = { cell: 0, spots: [], mx: 0, my: 0, tx: null, ty: null, pointerOn: 0, el: null };

    function initGrid() {
      // The grid lives in its own SVG layer behind the network: moving agents then no longer force the
      // (masked, glowing) grid to be repainted under them on every frame.
      const stage0 = document.getElementById("net-stage");
      const gsvg = svgEl("svg", { class: "grid-layer", "aria-hidden": "true" });
      stage0.insertBefore(gsvg, net.svg);
      const defs = svgEl("defs", {}, gsvg);
      const mk = (id, cls) => {
        const p = svgEl("pattern", { id, patternUnits: "userSpaceOnUse", width: 32, height: 32 }, defs);
        svgEl("path", { class: cls, d: "M32 0H0V32", fill: "none" }, p);
        svgEl("circle", { class: cls + "-dot", cx: 0, cy: 0, r: 1.3 }, p);
        return p;
      };
      grid.patBase = mk("fun-grid", "grid-line");
      grid.patLit = mk("fun-grid-lit", "grid-lit");
      const spot = svgEl("radialGradient", { id: "fun-spot" }, defs);
      svgEl("stop", { offset: "0%", "stop-color": "#fff", "stop-opacity": 1 }, spot);
      svgEl("stop", { offset: "55%", "stop-color": "#fff", "stop-opacity": 0.35 }, spot);
      svgEl("stop", { offset: "100%", "stop-color": "#fff", "stop-opacity": 0 }, spot);
      const mask = svgEl("mask", { id: "fun-grid-mask", maskUnits: "userSpaceOnUse" }, defs);
      grid.maskRect = svgEl("rect", { x: 0, y: 0, fill: "#000" }, mask);
      grid.mask = svgEl("g", {}, mask);
      grid.el = svgEl("g", { class: "fun-grid" }, gsvg);
      grid.base = svgEl("rect", { x: 0, y: 0, fill: "url(#fun-grid)" }, grid.el);
      grid.lit = svgEl("rect", { x: 0, y: 0, fill: "url(#fun-grid-lit)", mask: "url(#fun-grid-mask)" }, grid.el);
      grid.pointer = svgEl("circle", { r: 230, fill: "url(#fun-spot)", opacity: 0 }, grid.mask);
      grid.spotG = svgEl("g", {}, grid.mask);  // spots at agents: world coordinates, moved by the camera
      grid.ambient = svgEl("circle", { r: 320, fill: "url(#fun-spot)", opacity: 0.5 }, grid.mask);
      const stage = document.getElementById("net-stage");
      stage.addEventListener("pointermove", e => {
        const r = stage.getBoundingClientRect();
        grid.tx = e.clientX - r.left; grid.ty = e.clientY - r.top; grid.pointerOn = 1; netKick();
        if (!grid.seen) { grid.seen = true; grid.mx = grid.tx; grid.my = grid.ty; }
      });
      stage.addEventListener("pointerleave", () => { grid.pointerOn = 0; netKick(); });
    }

    function gridBusy() {
      return grid.tx != null && (Math.abs(grid.tx - grid.mx) > 0.5 || Math.abs(grid.ty - grid.my) > 0.5 || Math.abs(grid.pointerOn - (grid.op || 0)) > 0.01);
    }

    function gridTick(now) {
      if (!grid.el) return;
      const w = net.width, h = net.height;
      const cell = w < 700 ? 24 : (w < 1100 ? 28 : 32);  // denser grid on narrow screens
      if (cell !== grid.cell || grid.w !== w || grid.h !== h) {
        grid.cell = cell; grid.w = w; grid.h = h;
        for (const p of [grid.patBase, grid.patLit]) {
          p.setAttribute("width", cell); p.setAttribute("height", cell);
          p.firstChild.setAttribute("d", `M${cell} 0H0V${cell}`);
        }
        for (const r of [grid.base, grid.lit, grid.maskRect]) { r.setAttribute("width", w); r.setAttribute("height", h); }
      }
      // Every attribute change under the mask repaints the whole stage, so: write only real changes,
      // and with effects off the grid is static (no drifting glow, no pulsing spots).
      const f = net.dtf || 1, live = fun.enabled && !NET_REDUCED;
      if (grid.tx != null) {  // the spotlight eases after the cursor
        const k = NET_REDUCED ? 1 : Math.min(1, 0.14 * f);
        grid.mx += (grid.tx - grid.mx) * k;
        grid.my += (grid.ty - grid.my) * k;
        if (Math.abs(grid.tx - grid.mx) < 0.5 && Math.abs(grid.ty - grid.my) < 0.5) { grid.mx = grid.tx; grid.my = grid.ty; }
      }
      grid.op = grid.op == null ? 0 : grid.op + (grid.pointerOn - grid.op) * Math.min(1, 0.08 * f);
      if (Math.abs(grid.pointerOn - grid.op) < 0.01) grid.op = grid.pointerOn;
      setA(grid.pointer, "opacity", grid.op.toFixed(2));
      if (grid.op > 0) { setA(grid.pointer, "cx", grid.mx.toFixed(0)); setA(grid.pointer, "cy", grid.my.toFixed(0)); }
      // Glow and spots change slowly: 4 updates/s is invisible to the eye but saves ~85% of the stage repaints.
      if (now - (grid.slowAt || 0) < 250) return;
      grid.slowAt = now;
      const tt = live ? now / 9000 : 0.8;  // slow drifting glow (effects on only)
      setA(grid.ambient, "cx", (w * (0.5 + 0.34 * Math.sin(tt))).toFixed(0));
      setA(grid.ambient, "cy", (h * (0.5 + 0.3 * Math.sin(tt * 1.7 + 1))).toFixed(0));
      const active = [...net.nodes.values()].filter(n => n.status === "running" && n.x != null);  // working agents light it up
      while (grid.spots.length < active.length) grid.spots.push(svgEl("circle", { r: 150, fill: "url(#fun-spot)" }, grid.spotG));
      grid.spots.forEach((c, i) => {
        const n = active[i];
        setA(c, "display", n ? "inline" : "none");
        if (n) {
          setA(c, "cx", n.x.toFixed(0)); setA(c, "cy", n.y.toFixed(0));
          setA(c, "opacity", live ? (0.65 + 0.15 * Math.sin(now / 1400 + i)).toFixed(2) : "0.7");
        }
      });
    }


    function initFun() {
      document.documentElement.classList.toggle("fx-off", !fun.enabled);
      initGrid();
      fun.bg = svgEl("g", { class: "fun-bg" });
      net.world.insertBefore(fun.bg, net.layers.lanes);
      net.layers.props = svgEl("g", {});
      net.world.insertBefore(net.layers.props, net.layers.nodes);
      fun.fx = svgEl("g", { class: "fun-fx" });
      net.world.insertBefore(fun.fx, net.layers.nodes);
      const btn = document.getElementById("fun-btn");
      if (btn) {
        funSyncSwitch();
        btn.addEventListener("click", () => setFun(!fun.enabled));
      }
      document.addEventListener("keydown", e => {
        if (e.target && /input|select|textarea/i.test(e.target.tagName)) return;
        if (!e.metaKey && !e.ctrlKey && !e.altKey && (e.key === "a" || e.key === "A")) setFun(!fun.enabled);
      });
      funNight();
    }

    /* ---------- interaction feedback: every button answers with a sound and a short pulse ---------- */
    function feedbackPulse(el) {
      el.classList.remove("fb-pulse");
      void el.offsetWidth;  // restart the animation
      el.classList.add("fb-pulse");
    }
    document.addEventListener("click", ev => {
      const b = ev.target.closest("button, .icon-btn, .brk-btn, .doc-item, .issue-tab, select, .usage-row, .feed-item");
      if (!b || b.id === "sound-btn" || b.id === "fun-btn") return;
      feedbackPulse(b);
      playSound("tap");
    }, true);
    document.addEventListener("pointerover", ev => {
      const b = ev.target.closest("button, .icon-btn, .brk-btn");
      if (b && !b.contains(ev.relatedTarget)) playSound("hover");
    });

    /* =====================================================================
       Inspector: hero card, tool calls and reasoning for the selected agent
       ===================================================================== */
    const ROLE_INFO = {
      curator: ["Curator", "tidies up the GitHub issue"],
      herald: ["Herald", "brings your new information to the busy workers"],
      steward: ["Steward", "decides when the work is a release and bumps the version"],
      scout: ["Scout", "drafts the work contract"],
      arbiter: ["Arbiter", "reviews & locks the contract"],
      consensus: ["Consensus", "reviews every commit"],
      github: ["Publisher", "comments on the issue & opens the PR"],
    };
    const STATUS_COLORS = { pending: "#475569", running: "#04adff", done: "#22c55e", fallback: "#f59e0b", error: "#ef4444" };
    const insp = { slot: null, cursor: 0, tools: [], toolById: new Map(), errors: 0, thoughtCount: 0,
                   plain: false, firstTs: null, lastTs: null, usage: null, inflight: false };
    const think = { sentences: [], shown: -1, lastSwap: 0, open: store("acp.thinkOpen") === "1" };

    function st_lanes(data) {
      const lanes = ((data || {}).status || {}).lane_list;
      return Array.isArray(lanes) ? lanes.length : 0;
    }
    function agentsOf(data) {
      const st = (data || {}).status || {};
      return Array.isArray(st.agents) ? st.agents.filter(a => a && a.key) : [];
    }

    function pickFollowTarget(agents) {
      const running = agents.filter(a => a.status === "running");
      if (running.length) return running[running.length - 1].key;
      const touched = agents.filter(a => a.status && a.status !== "pending");
      return touched.length ? touched[touched.length - 1].key : (agents[0] || {}).key || null;
    }

    function setFollow(on) {
      ui.follow = on;
      store("acp.follow", on ? "1" : "0");
      const toggleEl = document.getElementById("follow-toggle");
      if (toggleEl) toggleEl.checked = on;
      if (on && ui.data) render(ui.data);
    }

    function selectAgent(key, manual) {
      if (manual) setFollow(false);
      if (!key || key === "zed") return;
      if (manual) openAgentPop();
      if (manual) camFocus(key);
      if (key !== ui.selected) {
        ui.selected = key;
        try { history.replaceState(null, "", "#" + encodeURIComponent(key)); } catch (_) {}
        resetInspector();
        fetchAgent();
        if (ui.popOpen) renderDockConvo();
      }
      if (ui.data) { renderHero(ui.data); netUpdate(ui.data); }
    }

    function cycleAgent(step) {
      const agents = agentsOf(ui.data);
      if (!agents.length) return;
      const idx = Math.max(0, agents.findIndex(a => a.key === ui.selected));
      selectAgent(agents[(idx + step + agents.length) % agents.length].key, true);
    }

    function resetInspector() {
      if (typeof termReset === "function") termReset();
      Object.assign(insp, { slot: ui.selected, cursor: 0, tools: [], toolById: new Map(), errors: 0, thoughtCount: 0,
                            plain: false, firstTs: null, lastTs: null, usage: null });
      think.sentences = []; think.shown = -1; think.lastSwap = 0;
      document.getElementById("cmd-list").innerHTML = "";
      document.getElementById("think-list").innerHTML = "";
      document.getElementById("think-ticker").innerHTML = "";
      renderInspectorMeta();
    }

    function buildHero() {
      const hero = document.getElementById("hero");
      hero.className = "hero";
      hero.innerHTML = `
        <div class="hero-bg"></div>
        <div class="hero-avatar">
          <img id="hero-img" alt="" />
          <svg class="hero-ring" viewBox="0 0 112 112"><circle class="track" cx="56" cy="56" r="52"/><circle class="fill" id="hero-ring-fill" cx="56" cy="56" r="52"/></svg>
          <span id="hero-dot" class="hero-dot"></span>
          <span id="hero-persona" class="hero-persona" hidden></span>
        </div>
        <div class="hero-main">
          <div class="hero-eyebrow" id="hero-eyebrow"></div>
          <div class="hero-name"><span id="hero-role"></span><span id="hero-status" class="pill"></span></div>
          <div class="hero-model" id="hero-model"></div>
          <div class="hero-task" id="hero-task"></div>
          <div class="hero-stats" id="hero-stats"></div>
        </div>
        <div class="hero-controls">
          <div class="hero-nav">
            <button class="icon-btn" id="hero-prev" type="button" title="${escapeHtml(t("hero.prev"))}">‹</button>
            <span id="hero-pos"></span>
            <button class="icon-btn" id="hero-next" type="button" title="${escapeHtml(t("hero.next"))}">›</button>
          </div>
          <label class="switch" title="${escapeHtml(t("hero.followTitle"))}">
            <input type="checkbox" id="follow-toggle" /><span class="slider"></span><span>${escapeHtml(t("hero.follow"))}</span>
          </label>
        </div>`;
      document.getElementById("hero-prev").onclick = () => cycleAgent(-1);
      document.getElementById("hero-next").onclick = () => cycleAgent(1);
      const toggleEl = document.getElementById("follow-toggle");
      toggleEl.checked = ui.follow;
      toggleEl.onchange = () => setFollow(toggleEl.checked);
      hero.dataset.avatar = "";
    }

    function renderHero(data) {
      const hero = document.getElementById("hero");
      const agents = agentsOf(data);
      const a = agents.find(x => x.key === ui.selected);
      if (!a) {
        hero.className = "hero empty";
        hero.textContent = agents.length ? t("hero.select") : t("hero.none");
        return;
      }
      if (!document.getElementById("hero-img")) buildHero();
      const seed = a.role || a.key;
      const avatarKey = avatarStyleKey() + "|" + seed;
      if (hero.dataset.avatar !== avatarKey) {
        hero.dataset.avatar = avatarKey;
        setAvatar(document.getElementById("hero-img"), seed, false);
      }
      const status = a.status || "pending";
      const color = STATUS_COLORS[status] || STATUS_COLORS.pending;
      hero.style.setProperty("--hero-tint", color + "38");
      const role = roleOf(a.key);
      const persona = personaOf(a);
      const pEl = document.getElementById("hero-persona");
      pEl.hidden = !persona;
      if (persona && pEl.dataset.p !== persona) {
        pEl.dataset.p = persona;
        pEl.style.setProperty("--pc", PERSONA_META[persona][0]);
        pEl.innerHTML = personaIconSvg(persona, 15);
        pEl.title = t("persona." + persona);
      }
      document.getElementById("hero-eyebrow").textContent = (role.startsWith("worker-")
        ? t("role.worker", { persona: t("persona." + persona), task: role.slice(7) })
        : role.startsWith("mentor-")
        ? t("role.mentor")
        : (ROLE_INFO[role] ? t("role." + role) : t("role.agent")))
        + (a.lane !== undefined && (st_lanes(data) > 1) ? " · " + t("hero.lane", { n: a.lane }) : "")
        + (Number(a.cost_usd) > 0 ? " · 💰 " + t("hero.cost", { usd: (a.cost_estimated ? "≈" : "") + fmtUsd(a.cost_usd) }) : "");
      document.getElementById("hero-role").textContent = a.role || a.key;
      const pill = document.getElementById("hero-status");
      pill.className = "pill " + status;
      pill.textContent = t("status." + status);
      document.getElementById("hero-dot").className = "hero-dot " + status;
      document.getElementById("hero-model").textContent = a.agent || "";
      document.getElementById("hero-task").innerHTML = inlineLite(a.task || "");

      const used = Number(a.ctx_used || 0), maxCtx = Math.max(1, Number(a.ctx_max || 128000));
      const pct = Math.min(100, Math.round(used / maxCtx * 100));
      const circ = 2 * Math.PI * 52;
      const ring = document.getElementById("hero-ring-fill");
      ring.setAttribute("stroke", color);
      ring.setAttribute("stroke-dasharray", `${(circ * pct / 100).toFixed(1)} ${circ.toFixed(1)}`);

      const elapsed = (a.elapsed_sec !== undefined && a.elapsed_sec !== null) ? fmtDur(a.elapsed_sec) : "–";
      const stats = [
        ["", `⏱ <b>${elapsed}</b>`],
        ["", t("stat.context", { used: fmtK(used), max: fmtK(maxCtx), pct })],
        ["", t("stat.tools", { n: insp.tools.length })],
        ["", t("stat.steps", { n: insp.thoughtCount })],
      ];
      if (insp.errors) stats.push(["err", t("stat.errors", { n: insp.errors })]);
      document.getElementById("hero-stats").innerHTML = stats
        .map(([cls, html]) => `<span class="stat ${cls}">${html}</span>`)
        .join("");
      const idx = agents.findIndex(x => x.key === a.key);
      document.getElementById("hero-pos").textContent = `${idx + 1} / ${agents.length}`;
      const toggleEl = document.getElementById("follow-toggle");
      if (toggleEl) toggleEl.checked = ui.follow;
    }

    /* --- tool calls --- */
    const TOOL_ICONS = [
      [/^(bash|shell|exec|command|run)/i, "›_"], [/read|view|cat|open/i, "📄"], [/edit|write|patch|apply|multiedit/i, "✎"],
      [/grep|glob|search|find|rg|list|ls/i, "🔍"], [/web|fetch|http|url/i, "🌐"], [/^mcp/i, "🔌"], [/task|agent/i, "🧩"],
      [/todo|plan/i, "☑"],
    ];
    function toolIcon(name) {
      for (const [re, icon] of TOOL_ICONS) if (re.test(String(name || ""))) return icon;
      return "🔧";
    }

    function addTool(ev) {
      const list = document.getElementById("cmd-list");
      const empty = list.querySelector(".cmd-empty");
      if (empty) empty.remove();
      const li = document.createElement("li");
      li.className = "cmd pending";
      li.innerHTML =
        `<span class="cmd-icon">${escapeHtml(toolIcon(ev.tool))}</span>` +
        `<div style="min-width:0"><div class="cmd-top"><span class="cmd-tool">${escapeHtml(ev.tool || "tool")}</span>` +
        `<span>${escapeHtml(fmtClock(ev.ts))}</span></div>` +
        `<code class="cmd-text">${escapeHtml(ev.text || "")}</code><div class="cmd-result"></div></div>` +
        `<span class="cmd-state"></span>`;
      li.title = t("cmd.hint");
      li.addEventListener("click", () => li.classList.toggle("open"));
      li.addEventListener("dblclick", () => { try { navigator.clipboard.writeText(ev.text || ""); } catch (_) {} });
      const tool = { ev, li, done: false };
      insp.tools.push(tool);
      if (ev.id) insp.toolById.set(ev.id, tool);
      appendScrolled(list, li);
    }

    function addToolResult(ev) {
      let tool = ev.id ? insp.toolById.get(ev.id) : null;
      if (!tool) tool = [...insp.tools].reverse().find(x => !x.done);
      if (!tool) return;
      tool.done = true;
      tool.li.classList.remove("pending");
      tool.li.classList.add(ev.ok === false ? "fail" : "ok");
      tool.li.querySelector(".cmd-result").textContent = ev.text || "";
    }

    function addDivider(text, isError) {
      const list = document.getElementById("cmd-list");
      const div = document.createElement("li");
      div.className = "cmd-divider" + (isError ? " err" : "");
      div.textContent = text;
      appendScrolled(list, div);
    }

    function appendScrolled(container, el) {
      const nearBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 60;
      container.appendChild(el);
      if (nearBottom) container.scrollTop = container.scrollHeight;
    }

    /* --- reasoning --- */
    function cleanProse(text) {
      return String(text || "")
        .replace(/```[\s\S]*?```/g, " ⟨code⟩ ")
        .replace(/^\s*\*\*([^*\n]{1,60})\*\*\s*\n?/gm, "$1: ")   // codex-style "**Title**" lead-ins
        .replace(/^\s{0,3}#{1,6}\s*/gm, "")
        .replace(/\*\*|__/g, "")
        .replace(/^\s*[-*•]\s+/gm, "")
        .replace(/^\s*\d+[.)]\s+/gm, "")
        .replace(/^\s*>\s?/gm, "");
    }
    function looksLikeCode(line) {
      const ln = line.trim();
      if (!ln) return true;
      if (/^[{}\[\]",|`]/.test(ln) || /^[-=_*]{3,}$/.test(ln)) return true;
      const symbols = (ln.match(/[{}()[\];=<>$|\\]/g) || []).length;
      return symbols / ln.length > 0.12;
    }
    function toSentences(text) {
      const out = [];
      for (const line of cleanProse(text).split(/\n+/)) {
        if (looksLikeCode(line)) continue;
        // Split only at ". " followed by a capital/quote, so `time.time()` or v1.2 stay intact.
        const parts = line.replace(/([.!?])\s+(?=[A-Z"'(\[`])/g, "$1\u0001").split("\u0001");
        for (let p of parts) {
          p = p.trim();
          if (p.length > 2) out.push(p.length > 240 ? p.slice(0, 237) + "…" : p);
        }
      }
      return out;
    }
    function inlineLite(text) {
      return escapeHtml(text).replace(/`([^`]{1,120})`/g, "<code>$1</code>");
    }

    function addReasoning(ev) {
      const kind = ev.kind === "error" ? "error" : (ev.kind === "thought" ? "thought" : "message");
      const sentences = kind === "error" ? [String(ev.text || "")] : toSentences(ev.text);
      if (!sentences.length) return;
      insp.thoughtCount += 1;
      const list = document.getElementById("think-list");
      const li = document.createElement("li");
      li.className = "th-" + kind;
      let body = sentences.join(" ");
      if (body.length > 900) body = body.slice(0, 897) + "…";
      li.innerHTML = `<span class="t">${escapeHtml(fmtClock(ev.ts))}</span>${inlineLite(body)}`;
      appendScrolled(list, li);
      think.sentences.push(...sentences);
    }

    function swapTicker(text) {
      const ticker = document.getElementById("think-ticker");
      const old = ticker.querySelector(".tick:not(.leave)");
      const el = document.createElement("div");
      el.className = "tick enter";
      el.innerHTML = `<span>${inlineLite(text)}</span>`;
      ticker.appendChild(el);
      requestAnimationFrame(() => requestAnimationFrame(() => el.classList.remove("enter")));
      if (old) {
        old.classList.add("leave");
        setTimeout(() => old.remove(), 500);
      }
    }

    function tickReasoning() {
      const now = performance.now();
      const last = think.sentences.length - 1;
      if (think.shown < last && now - think.lastSwap > 1500) {
        let next = think.shown + 1;
        if (last - next > 6) next = last - 3;      // fell behind: skip ahead, keep the flow readable
        think.shown = next;
        think.lastSwap = now;
        swapTicker(think.sentences[next]);
      }
    }
    setInterval(tickReasoning, 250);

    function renderInspectorMeta() {
      const agent = agentsOf(ui.data).find(a => a.key === ui.selected);
      const running = agent && agent.status === "running";
      const thinkEl = document.getElementById("think");
      thinkEl.classList.toggle("live", !!running);
      thinkEl.classList.toggle("open", think.open);
      const span = insp.firstTs && insp.lastTs ? fmtDur(insp.lastTs - insp.firstTs) : "";
      const label = document.getElementById("think-label");
      if (running) label.textContent = t("think.live");
      else if (insp.thoughtCount) label.textContent = span ? t("think.done", { d: span }) : t("think.doneNoTime");
      else label.textContent = ui.selected ? t("think.none") : t("think.waiting");
      document.getElementById("think-meta").textContent = insp.thoughtCount ? t("think.steps", { n: insp.thoughtCount }) : "";
      document.getElementById("think-hint").textContent = think.open ? t("think.collapse") : t("think.expand");

      const list = document.getElementById("cmd-list");
      document.getElementById("cmd-count").textContent = String(insp.tools.length);
      if (!insp.tools.length && !list.querySelector(".cmd-empty") && !list.children.length) {
        const li = document.createElement("li");
        li.className = "cmd-empty";
        li.textContent = !ui.selected ? t("cmd.select") : insp.plain ? t("cmd.plain") : t("cmd.none");
        list.appendChild(li);
      }
      if (ui.data) renderHero(ui.data);
    }

    function ingest(events) {
      for (const ev of events) {
        const ts = Number(ev.ts || 0);
        if (ts) { insp.firstTs = insp.firstTs ?? ts; insp.lastTs = ts; }
        switch (ev.kind) {
          case "tool": addTool(ev); termPush(ev, false); break;
          case "tool_result": addToolResult(ev); termPush(ev, true); break;
          case "thought": case "message": addReasoning(ev); break;
          case "error": insp.errors += 1; addReasoning(ev); addDivider(String(ev.text || "error").slice(0, 90), true); break;
          case "usage": insp.usage = ev; break;
          case "status":
            if (String(ev.text || "").includes("plain-text mode")) insp.plain = true;
            if (String(ev.text || "").startsWith("▶")) addDivider(String(ev.text).replace("▶ ", "").replace(" · plain-text mode", ""));
            break;
          default: break;
        }
      }
      if (events.length) {
        for (const t of insp.tools) if (!t.done && t !== insp.tools[insp.tools.length - 1]) {
          t.done = true; t.li.classList.remove("pending"); t.li.classList.add("done-noresult");
        }
        const empty = document.querySelector("#cmd-list .cmd-empty");
        if (empty && insp.tools.length) empty.remove();
      }
    }

    async function fetchAgent() {
      const slot = ui.selected;
      if (!slot || insp.inflight || !ui.popOpen) return;
      insp.inflight = true;
      try {
        const res = await fetch(`/api/agent?${projQS}&slot=${encodeURIComponent(slot)}&after=${insp.cursor}`, { cache: "no-store" });
        const data = await res.json();
        if (slot !== ui.selected) return;
        if (data.reset && insp.cursor) resetInspector();
        ingest(Array.isArray(data.events) ? data.events : []);
        insp.cursor = Number(data.total || 0);
        const agent = agentsOf(ui.data).find(a => a.key === slot);
        if (agent && agent.status !== "running") {
          for (const t of insp.tools) if (!t.done) { t.done = true; t.li.classList.remove("pending"); t.li.classList.add("done-noresult"); }
        }
        renderInspectorMeta();
      } catch (_) {
        /* dashboard restarting; try again next tick */
      } finally {
        insp.inflight = false;
      }
    }
    setInterval(fetchAgent, 1000);

    document.getElementById("think-head").addEventListener("click", () => {
      think.open = !think.open;
      store("acp.thinkOpen", think.open ? "1" : "0");
      renderInspectorMeta();
      if (think.open) { const l = document.getElementById("think-list"); l.scrollTop = l.scrollHeight; }
    });

    /* =====================================================================
       Documents
       ===================================================================== */
    async function loadDoc(docs) {
      const meta = docs.find(d => d.name === ui.selectedDoc);
      if (!meta || meta.updated_at <= ui.docLoadedAt) return;
      ui.docLoadedAt = meta.updated_at;
      try {
        const res = await fetch(`/api/doc?${projQS}&name=${encodeURIComponent(meta.name)}`, { cache: "no-store" });
        const doc = await res.json();
        if (doc.error) return;
        ui.docContent = doc.content || "";
        ui.docMeta = meta;
        renderDocBody();
      } catch (_) { ui.docLoadedAt = 0; }
    }

    document.getElementById("doc-raw").onclick = () => { ui.docRaw = !ui.docRaw; renderDocBody(); };
    document.getElementById("doc-copy").onclick = () => { try { navigator.clipboard.writeText(ui.docContent); } catch (_) {} };
    document.getElementById("doc-download").onclick = () => {
      if (!ui.selectedDoc) return;
      const blob = new Blob([ui.docContent], { type: "text/markdown" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = ui.selectedDoc.replace(/\.json$/, ".md");
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    };

    /* =====================================================================
       Header, progress, limits, GitHub, tab title, notifications
       ===================================================================== */
    function switchView(view) {
      ui.view = view;
      document.querySelectorAll(".view-btn").forEach(b => b.classList.toggle("active", b.dataset.view === view));
      document.querySelectorAll(".view-pane").forEach(p => p.classList.toggle("active", p.id === "view-" + view));
      if (view === "docs" && ui.data) { ui.docLoadedAt = 0; loadDoc(ui.data.documents || []); }
      if (view === "inspector") { openAgentPop(); return; }
    }

    /* ---------- agent inspector, docked in the right column (tabs: reasoning · processes · conversations) ---------- */
    function initAgentPop() {
      const dock = document.getElementById("agent-dock");
      dock.querySelector(".dock-hero").appendChild(document.getElementById("hero"));
      const boxes = document.querySelectorAll("#view-inspector .insp-grid > .subbox");
      if (boxes[0]) dock.querySelector('.dock-pane[data-pane="think"]').appendChild(boxes[0]);
      if (boxes[1]) dock.querySelector('.dock-pane[data-pane="cmd"]').appendChild(boxes[1]);
      dock.querySelectorAll(".dock-tab").forEach(tab => tab.addEventListener("click", () => dockTab(tab.dataset.pane)));
      document.getElementById("drawer-tab").onclick = () => {
        const agents = agentsOf(ui.data || {});
        const key = ui.selected && net.nodes.has(ui.selected) ? ui.selected
          : ((agents.find(a => a.status === "running") || agents[0]) || {}).key;
        if (key) selectAgent(key, true); else openAgentPop();
        playSound("unfold");
      };
      initScrollPanes();
      document.getElementById("dock-close").onclick = ev => { ev.stopPropagation(); closeAgentPop(); };
      document.addEventListener("keydown", ev => { if (ev.key === "Escape") closeAgentPop(); });
      // keep the Processes tab count in step with the command list
      const cmdList = document.getElementById("cmd-list");
      if (cmdList) new MutationObserver(() => {
        document.getElementById("dock-cmd-count").textContent = cmdList.querySelectorAll("li:not(.cmd-empty)").length;
      }).observe(cmdList, { childList: true });
    }
    /* Scroll panes: a pane keeps the scroll gesture that started in it (no accidental page jump when it hits its
       end), but a NEW gesture at the end scrolls the page — no hard lock, and a short glow shows the edge. */
    function initScrollPanes() {
      const scrollable = el => {
        for (let e = el; e && e !== document.body; e = e.parentElement) {
          if (e.id === "net-stage") return null;
          if (e.scrollHeight > e.clientHeight + 2) {
            const oy = getComputedStyle(e).overflowY;
            if (oy === "auto" || oy === "scroll") return e;
          }
        }
        return null;
      };
      document.addEventListener("wheel", ev => {
        if (ev.ctrlKey || Math.abs(ev.deltaX) > Math.abs(ev.deltaY)) return;
        const el = scrollable(ev.target);
        if (!el) return;
        const now = performance.now();
        const down = ev.deltaY > 0;
        const atEnd = down ? el.scrollTop + el.clientHeight >= el.scrollHeight - 1 : el.scrollTop <= 0;
        if (!atEnd) { el.__wheelAt = now; return; }
        if (now - (el.__wheelAt || 0) < 320) {   // same gesture (or its momentum) that scrolled the pane
          ev.preventDefault();
          el.__wheelAt = now;
          const cls = down ? "edge-bottom" : "edge-top";
          if (!el.classList.contains(cls)) { el.classList.add(cls); setTimeout(() => el.classList.remove(cls), 420); }
        }
      }, { passive: false, capture: true });
    }

    function dockTab(pane) {
      ui.dockPane = pane;
      document.querySelectorAll("#agent-dock .dock-tab").forEach(t => t.classList.toggle("active", t.dataset.pane === pane));
      document.querySelectorAll("#agent-dock .dock-pane").forEach(p => p.classList.toggle("active", p.dataset.pane === pane));
      if (pane === "convo") renderDockConvo();
      if (typeof applySplit === "function") applySplit();
      if (pane === "term") { termCursor(); termPump(); }
    }
    function openAgentPop() {
      const dock = document.getElementById("agent-dock");
      if (!dock) return;
      ui.popOpen = true;
      dock.hidden = false;
      document.querySelector(".net-wrap").classList.add("drawer-open");
      if (ui.selected) camFocus(ui.selected);
      dock.classList.remove("dock-in"); void dock.offsetWidth; dock.classList.add("dock-in");
      dockTab(ui.dockPane || "think");
      renderDockConvo();
      fetchAgent();
    }
    function closeAgentPop() {
      const dock = document.getElementById("agent-dock");
      if (!dock || dock.hidden) return;
      ui.popOpen = false;
      document.querySelector(".net-wrap").classList.remove("drawer-open");
      setTimeout(() => { if (!ui.popOpen) dock.hidden = true; }, 320);
      camRelease();
      if (typeof termStop === "function") termStop();
      playSound("toggleOff");
    }
    function positionAgentPop() {}
    /* This agent's own conversations: whom it talked to and who talked to it. */
    function renderDockConvo() {
      const box = document.getElementById("dock-convo");
      if (!box || !ui.selected) return;
      const key = ui.selected, list = (net.convo && net.convo[key]) || [];
      document.getElementById("dock-convo-count").textContent = list.length;
      if (ui.dockPane !== "convo" && box.dataset.key === key && box.dataset.n == list.length) return;
      box.dataset.key = key; box.dataset.n = list.length;
      if (!list.length) { box.innerHTML = `<div class="feed-hint">${escapeHtml(t("dock.noConvo"))}</div>`; return; }
      const name = k => k === "zed" ? t("hub.name") : (((net.nodes.get(k) || {}).label || {}).textContent || k.replace(/^.*--/, ""));
      box.innerHTML = list.slice().reverse().map(l => {
        const out = l.from === key, other = out ? l.to : l.from;
        const color = NET_KIND_COLORS[l.kind] || NET_KIND_COLORS.message;
        const when = new Date(Number(l.ts || 0) * 1000).toLocaleTimeString([], { hour12: false });
        const otherLabel = other === "zed" ? t("hub.name") : (out ? (l.to_label || name(other)) : (l.from_label || name(other)));
        return `<div class="feed-item convo-${out ? "out" : "in"}" data-other="${escapeHtml(other)}" style="--k:${color}">
          <div class="feed-top"><span class="feed-who"><span class="convo-dir">${out ? "↗ " + escapeHtml(t("dock.to")) : "↙ " + escapeHtml(t("dock.from"))}</span> ${escapeHtml(otherLabel)}</span>
          <span class="feed-time">${escapeHtml(when)}</span></div>
          <div class="feed-msg">${escapeHtml(l.label || l.kind || "")}</div></div>`;
      }).join("");
      box.querySelectorAll(".feed-item").forEach(el => el.addEventListener("click", () => {
        const o = el.dataset.other;
        if (o && o !== "zed" && net.nodes.has(o)) { selectAgent(o, true); }
      }));
    }
    document.querySelectorAll(".view-btn").forEach(b => b.onclick = () => switchView(b.dataset.view));

    function renderHeader(data) {
      const gh = data.github || {};
      const st = data.status || {};
      const link = document.getElementById("repo-link");
      if (gh.url) {
        link.href = gh.url;
        link.target = "_blank";
        link.rel = "noopener";
        link.innerHTML = `${escapeHtml(gh.name_with_owner || data.project_name)}<span class="ext">↗</span>`;
        link.title = t("repo.open");
      } else {
        link.removeAttribute("href");
        link.textContent = data.project_name || "Project";
      }
      const vis = document.getElementById("repo-vis");
      vis.hidden = gh.private === undefined;
      vis.textContent = gh.private ? t("repo.private") : t("repo.public");
      document.getElementById("repo-desc").textContent = gh.description || "";
      document.getElementById("project-path").textContent = data.project_path || "";
      document.getElementById("repo-branch").textContent = gh.default_branch ? `⎇ ${gh.default_branch}` : "";
      const providers = Array.isArray(data.active_providers) ? data.active_providers : [];
      document.getElementById("team-row").innerHTML = providers.length
        ? t("repo.team") + " " + providers.map(p => `<span class="provider-pill">${escapeHtml(p)}</span>`).join("") : "";

      const state = String(st.state || "IDLE").toUpperCase();
      const stateEl = document.getElementById("run-state");
      stateEl.textContent = stateLabel(state);
      stateEl.className = "badge state-" + state.toLowerCase();
      const cfg = data.config || {};
      document.getElementById("thinking-badge").textContent = t("badge.thinking", { v: cfg.thinking_level || st.thinking_level || "medium" });
      document.getElementById("phase-badge").textContent = t("badge.phase", { v: phaseLabel(st.phase) });
      document.getElementById("clock-badge").textContent = (data.server_time || "").slice(11);
      const started = parseIso((data.checkpoint || {}).started_at);
      const rt = document.getElementById("runtime-badge");
      rt.hidden = !(state === "RUNNING" && started);
      if (!rt.hidden) rt.textContent = "⏱ " + fmtDur((Date.now() - started.getTime()) / 1000);
      document.getElementById("version-label").textContent = t("footer.version", { v: data.dashboard_version || "" });
    }

    function fmtClock(ms) {
      ms = Number(ms || 0);
      if (!ms) return "";
      if (ms < 1e11) ms *= 1000;  // the server writes epoch seconds (time.time()), JS wants milliseconds
      const d = new Date(ms);
      const same = d.toDateString() === new Date().toDateString();
      return d.toLocaleTimeString(lang === "de" ? "de-AT" : undefined, { hour: "2-digit", minute: "2-digit" })
        + (same ? "" : " (" + d.toLocaleDateString(lang === "de" ? "de-AT" : undefined, { weekday: "short" }) + ")");
    }
    const brk = { pendingSince: 0, formOpen: false };
    async function postBreak(action, until) {
      const proj = new URLSearchParams(location.search).get("project");
      const res = await fetch("/api/break" + (proj ? "?project=" + encodeURIComponent(proj) : ""), {
        method: "POST", headers: { "Content-Type": "application/json", "X-ACP-Dashboard": "1" },
        body: JSON.stringify({ action, until: until || null }),
      });
      return res.json().catch(() => ({ ok: false }));
    }
    function renderBreakControls(data) {
      const st = data.status || {};
      const cp = data.checkpoint || {};
      const running = String(st.state || "").toUpperCase() === "RUNNING";
      const requested = running && (st.break_requested || (brk.pendingSince && Date.now() - brk.pendingSince < 8000));
      const show = (id, on) => { document.getElementById(id).hidden = !on; };
      show("brk-break", running && !requested && !brk.formOpen);
      show("brk-until", running && !requested && !brk.formOpen);
      show("brk-form", running && !requested && brk.formOpen);
      show("brk-resume", !!cp.waiting);
      if (!running) brk.pendingSince = 0;
      document.getElementById("brk-note").textContent = requested ? t("brk.requested") : "";
    }
    function initBreakControls() {
      const b = document.getElementById("brk-break"), u = document.getElementById("brk-until");
      const f = document.getElementById("brk-form"), inp = document.getElementById("brk-input");
      b.addEventListener("click", async () => { brk.pendingSince = Date.now(); renderBreakControls(ui.data || {}); await postBreak("break"); });
      u.addEventListener("click", () => { brk.formOpen = true; renderBreakControls(ui.data || {}); inp.placeholder = t("brk.placeholder"); inp.focus(); });
      f.querySelectorAll(".brk-chip").forEach(c => c.addEventListener("click", () => { inp.value = c.dataset.v; inp.classList.remove("bad"); }));
      f.addEventListener("submit", async ev => {
        ev.preventDefault();
        const r = await postBreak("break", inp.value.trim());
        if (!r.ok) { inp.classList.add("bad"); inp.title = t("brk.bad"); return; }
        inp.classList.remove("bad"); brk.formOpen = false; brk.pendingSince = Date.now(); renderBreakControls(ui.data || {});
      });
      inp.addEventListener("keydown", ev => { if (ev.key === "Escape") { brk.formOpen = false; renderBreakControls(ui.data || {}); } });
      document.getElementById("brk-resume").addEventListener("click", () => postBreak("resume_now"));
    }

    function renderProgress(data) {
      const st = data.status || {};
      const agents = agentsOf(data);
      const done = agents.filter(a => a.status === "done" || a.status === "fallback").length;
      const pct = agents.length ? Math.round(done / agents.length * 100) : 0;
      const issue = st.issue_number ?? (String(st.issue_label || "").replace("#", "") || null);
      const laneCount = st_lanes(data);
      document.getElementById("progress-text").textContent = !agents.length ? t("progress.waiting")
        : laneCount > 1 ? t("progress.lanes", { n: laneCount, done, total: agents.length, pct })
        : t("progress.issue", { issue: st.issue_label || "#" + issue, done, total: agents.length, pct });
      document.getElementById("overall-bar-fill").style.width = pct + "%";
      const cp = data.checkpoint;
      document.getElementById("run-progress").textContent = cp && Array.isArray(cp.selected_issues)
        ? t("progress.run", { done: (cp.processed || []).length, total: cp.selected_issues.length }) : "";
      const link = document.getElementById("issue-link");
      const gh = data.github || {};
      if (gh.url && Number(issue) > 0) {
        link.href = `${gh.url}/issues/${Number(issue)}`;
        link.textContent = t("progress.openIssue", { n: Number(issue) });
      } else {
        link.removeAttribute("href");
        link.textContent = "";
      }

      const banner = document.getElementById("resume-banner");
      const resumable = ["ABORTED_ERROR", "CANCELLED", "INTERRUPTED", "PAUSED_QUOTA"];
      banner.classList.toggle("on-break", !!(cp && cp.state === "ON_BREAK"));
      if (cp && cp.state === "ON_BREAK" && Array.isArray(cp.remaining) && cp.remaining.length) {
        const until = Number(cp.break_until || 0) * 1000;
        const args = { done: (cp.processed || []).length, total: (cp.selected_issues || []).length, next: escapeHtml(cp.remaining[0]),
                       at: until ? fmtClock(until) : "", left: until ? fmtDur(Math.max(0, (until - Date.now()) / 1000)) : "" };
        const key = cp.waiting ? "brk.waiting" : (until > Date.now() ? "brk.scheduled" : "brk.idle");
        banner.style.display = "block";
        banner.innerHTML = t(key, args) + `<div class="sub">${escapeHtml(t("brk.edit"))}</div>`;
      } else if (cp && resumable.includes(cp.state) && Array.isArray(cp.remaining) && cp.remaining.length) {
        const prog = cp.issue_progress;
        banner.style.display = "block";
        banner.innerHTML =
          t("resume.text", {
            id: escapeHtml(cp.run_id || ""), state: escapeHtml(stateLabel(cp.state)),
            strategy: escapeHtml(t("strat." + cp.strategy) === "strat." + cp.strategy ? (cp.strategy || "") : t("strat." + cp.strategy)),
            done: (cp.processed || []).length, total: (cp.selected_issues || []).length, next: escapeHtml(cp.remaining[0]),
            saved: prog ? t("resume.saved", { done: prog.done, total: prog.total }) : "",
          }) +
          (cp.error ? `<div style="color:var(--muted);margin-top:6px;">${escapeHtml(cp.error)}</div>` : "");
      } else {
        banner.style.display = "none";
      }
    }

    function usageClass(pct, blocked) { return blocked || pct >= 95 ? "err" : (pct >= 80 ? "warn" : "ok"); }
    function renderUsage(limits) {
      const list = document.getElementById("usage-list");
      const items = (Array.isArray(limits) ? limits : []).slice().sort((x, y) => Number(y.recruited) - Number(x.recruited));
      const sig = JSON.stringify(items) + lang;
      if (list.dataset.sig === sig) return;
      list.dataset.sig = sig;
      const bar = (label, used, pct, resets, blocked) => pct == null ? `
        <div class="usage-bar nodata" title="${t("usage.noData")} · ${fmtK(used)} tokens">
          <div class="meta"><span>${label}</span><span>–</span></div>
          <div class="bar-track"></div>
        </div>` : `
        <div class="usage-bar" title="${label}: ${pct.toFixed(0)}%${resets ? " · " + t("usage.resets", { at: fmtClock(resets * 1000) }) : ""} · ${fmtK(used)} tokens">
          <div class="meta"><span>${label}</span><span>${pct.toFixed(0)}%</span></div>
          <div class="bar-track"><div class="bar-fill ${usageClass(pct, blocked)}" style="width:${Math.min(100, pct)}%"></div></div>
        </div>`;
      list.innerHTML = items.map(it => it.kind === "local" ? `
        <div class="usage-row ${it.recruited ? "" : "muted"}" title="${escapeHtml(it.model || "")}">
          <span class="usage-name"><i class="${it.recruited ? "on" : ""}"></i>local <small class="usage-free">$0</small></span>
          <div class="usage-local">
            <span class="mono">${escapeHtml(it.model || "")}</span>
            <span>${it.tok_s ? it.tok_s + " tok/s" : ""}${it.size_gb ? " · " + it.size_gb + " GB" : ""}</span>
            <span>${t("usage.localCalls", { n: it.calls_day || 0 })}</span>
          </div>
        </div>` : it.kind === "requests" ? `
        <div class="usage-row ${it.recruited ? "" : "muted"}" title="${escapeHtml(it.model || it.last_note || "")}">
          <span class="usage-name"><i class="${it.quota_blocked ? "blocked" : (it.recruited ? "on" : "")}"></i>${escapeHtml(it.provider)}</span>
          <div class="usage-bar" style="grid-column:2/-1" title="${t("usage.freeReq")}: ${it.used_day} / ${it.limit_day ?? "?"}">
            <div class="meta"><span>${t("usage.freeReq")}</span><span>${it.remaining_day == null ? "?" : t("usage.left", { n: it.remaining_day })}</span></div>
            <div class="bar-track"><div class="bar-fill ${usageClass(Number(it.pct_day || 0), it.quota_blocked)}" style="width:${Math.min(100, Number(it.pct_day || 0))}%"></div></div>
          </div>
        </div>` : `
        <div class="usage-row ${it.recruited ? "" : "muted"}" title="${escapeHtml(it.last_note || "")}">
          <span class="usage-name"><i class="${it.quota_blocked ? "blocked" : (it.recruited ? "on" : "")}"></i>${escapeHtml(it.provider)}</span>
          ${it.quota_blocked && it.blocked_until ? `<div class="usage-local" style="color:var(--err,#ef4444)">${t("usage.blocked", { at: fmtClock(it.blocked_until * 1000) })}</div>` :
            it.pct_5h == null && it.pct_7d == null ? `<div class="usage-local"><span>${t("usage.noData")}</span><span>${t("usage.calls", { n: it.calls_5h || 0 })}</span></div>` :
            bar(t("usage.5h"), it.used_5h_tokens, it.pct_5h, it.resets_5h, it.quota_blocked) + bar(t("usage.week"), it.used_7d_tokens, it.pct_7d, it.resets_7d, it.quota_blocked)}
        </div>`).join("");
    }

    const COLUMN_COLORS = [
      [/todo|to do|open|backlog/i, "#94a3b8"], [/progress|doing|wip/i, "#04adff"], [/review/i, "#8f6ec5"],
      [/done|closed|merged/i, "#22c55e"], [/block/i, "#ef4444"],
    ];
    function columnColor(name) {
      for (const [re, c] of COLUMN_COLORS) if (re.test(name)) return c;
      return "#64748b";
    }
    function renderIssues(gh) {
      const tabsEl = document.getElementById("issue-tabs");
      const listEl = document.getElementById("issue-list");
      const srcEl = document.getElementById("issues-source");
      const issues = gh.issues;
      const prs = Array.isArray(gh.agent_prs) ? gh.agent_prs : [];
      const sig = JSON.stringify([issues, prs, ui.issueTab, gh.status, lang]);
      if (listEl.dataset.sig === sig) return;
      listEl.dataset.sig = sig;
      if (!issues) {
        const notes = {
          loading: t("issues.loading"), "no-remote": t("issues.noRemote"), "not-github": t("issues.notGithub"),
          "gh-missing": t("issues.ghMissing"), "gh-error": t("issues.ghError"),
        };
        tabsEl.innerHTML = "";
        srcEl.innerHTML = "";
        listEl.innerHTML = `<li class="gh-note" style="background:none">${notes[gh.status] || t("issues.failed")}</li>`;
        return;
      }
      srcEl.innerHTML = issues.source === "board" && issues.url
        ? `<a href="${escapeHtml(issues.url)}" target="_blank" rel="noopener">${escapeHtml(issues.title || t("issues.board"))} ↗</a>`
        : (gh.url ? `<a href="${escapeHtml(gh.url)}/issues" target="_blank" rel="noopener">${escapeHtml(t("issues.link"))} ↗</a>` : "");
      const columns = (issues.columns || []).filter(c => c.total || /todo|progress|review|done|open|closed/i.test(c.name));
      const tabs = columns.map(c => ({ key: c.name, label: c.name, total: c.total, color: columnColor(c.name) }));
      tabs.push({ key: "__prs", label: t("issues.prs"), total: prs.length, color: "#f73e9a" });
      if (!ui.issueTab || !tabs.some(tab => tab.key === ui.issueTab)) {
        const prog = tabs.find(tab => /progress/i.test(tab.key) && tab.total);
        ui.issueTab = (prog || tabs.find(tab => tab.total) || tabs[0]).key;
      }
      tabsEl.innerHTML = tabs.map(tab => `
        <button class="issue-tab ${tab.key === ui.issueTab ? "active" : ""}" style="--k:${tab.color}" data-tab="${escapeHtml(tab.key)}" type="button">
          <i></i>${escapeHtml(tab.label)} <b>${tab.total}</b></button>`).join("");
      tabsEl.querySelectorAll(".issue-tab").forEach(btn => btn.onclick = () => { ui.issueTab = btn.dataset.tab; playSound("click"); renderIssues(gh); });

      let rows;
      if (ui.issueTab === "__prs") {
        rows = prs.map(p => `<li><span class="num">#${escapeHtml(p.number)}</span>
          <a href="${escapeHtml(p.url)}" target="_blank" rel="noopener" title="${escapeHtml(p.title)}">${escapeHtml(p.title)}</a>
          ${p.isDraft ? `<span class="hb">${escapeHtml(t("issues.draft"))}</span>` : ""}<span class="when">${escapeHtml(relTime(Date.parse(p.updatedAt) / 1000))}</span></li>`);
      } else {
        const col = columns.find(c => c.name === ui.issueTab) || { items: [] };
        rows = col.items.map(i => `<li>${GH_MARK_SVG}<span class="num">#${escapeHtml(i.number)}</span>
          <a href="${escapeHtml(i.url)}" target="_blank" rel="noopener" title="${escapeHtml(i.title)}">${escapeHtml(i.title)}</a>
          ${i.heartbeat ? `<span class="hb ${escapeHtml(i.heartbeat.state)}" title="${escapeHtml(i.heartbeat.host || "")}">${escapeHtml(i.heartbeat.state === "pr" ? t("hb.pr") : t("hb." + i.heartbeat.state, { ago: i.heartbeat.ago || "" }))}</span>` : ""}
          <span class="when">${i.updated_at ? escapeHtml(relTime(Date.parse(i.updated_at) / 1000)) : ""}</span></li>`);
        if (col.total > col.items.length) rows.push(`<li class="gh-note" style="background:none">${escapeHtml(t("issues.more", { n: col.total - col.items.length }))}</li>`);
      }
      listEl.innerHTML = rows.length ? rows.join("") : `<li class="gh-note" style="background:none">${escapeHtml(t("issues.nothing"))}</li>`;
      if (issues.note) listEl.insertAdjacentHTML("beforeend", `<li class="gh-note" style="background:none">${escapeHtml(t("issues.noBoard"))}</li>`);
    }

    function updateTabMeta(data) {
      const st = String((data.status || {}).state || "IDLE").toUpperCase();
      const gh = data.github || {};
      const name = (gh.name_with_owner || data.project_name || "Agent Team").split("/").pop();
      const agents = agentsOf(data);
      const done = agents.filter(a => a.status === "done" || a.status === "fallback").length;
      document.title = st === "RUNNING" ? `● ${done}/${agents.length} · ${name}` : `${name} · ${stateLabel(st)}`;
      const colors = { RUNNING: "#04adff", FINISHED: "#22c55e", ABORTED_ERROR: "#ef4444", INTERRUPTED: "#f59e0b", PAUSED_QUOTA: "#f59e0b" };
      const c = colors[st] || "#64748b";
      const icon = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><circle cx="16" cy="16" r="12" fill="${c}"/>` +
                   `<circle cx="16" cy="16" r="15" fill="none" stroke="${c}" stroke-opacity="0.4" stroke-width="2"/></svg>`;
      document.getElementById("favicon").href = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(icon);
    }

    function notify(title, body) {
      if (!ui.notify || !("Notification" in window) || Notification.permission !== "granted") return;
      try { new Notification(title, { body, tag: "acp-team-" + title }); } catch (_) {}
    }
    function checkSounds(data) {
      const statuses = {};
      for (const a of agentsOf(data)) statuses[a.key] = a.status;
      if (ui.agentStatus) {
        for (const [key, st] of Object.entries(statuses)) {
          const prev = ui.agentStatus[key];
          if (prev === st || prev === undefined) continue;
          if (st === "done" || st === "fallback") playSound("agentDone");
          else if (st === "error") playSound("agentError");
        }
      }
      ui.agentStatus = statuses;
    }
    function checkNotifications(data) {
      const st = String((data.status || {}).state || "IDLE").toUpperCase();
      const name = ((data.github || {}).name_with_owner || data.project_name || "").split("/").pop();
      if (ui.lastState === "RUNNING" && st !== "RUNNING") {
        const cp = data.checkpoint || {};
        notify(t("notify.run", { name, state: stateLabel(st) }),
               cp.selected_issues ? t("notify.runBody", { done: (cp.processed || []).length, total: cp.selected_issues.length }) : "");
        playSound(st === "FINISHED" ? "runFinished" : "runFailed");
      }
      ui.lastState = st;
      const prs = ((data.github || {}).agent_prs || []).map(p => p.number);
      if (ui.seenPrs) {
        for (const p of (data.github || {}).agent_prs || []) {
          if (!ui.seenPrs.has(p.number)) { notify(t("notify.pr", { name, n: p.number }), p.title); playSound("pr"); }
        }
      }
      if ((data.github || {}).status === "ok") ui.seenPrs = new Set(prs);
    }
    const notifyBtn = document.getElementById("notify-btn");
    notifyBtn.classList.toggle("on", ui.notify);
    notifyBtn.onclick = async () => {
      if (!ui.notify && "Notification" in window && Notification.permission !== "granted") {
        try { await Notification.requestPermission(); } catch (_) {}
      }
      ui.notify = !ui.notify && "Notification" in window && Notification.permission === "granted";
      store("acp.notify", ui.notify ? "1" : "0");
      notifyBtn.classList.toggle("on", ui.notify);
    };

    const soundBtn = document.getElementById("sound-btn");
    function syncSoundBtn() {
      soundBtn.textContent = sound.enabled ? "🔊" : "🔇";
      soundBtn.classList.toggle("muted", !sound.enabled);
    }
    syncSoundBtn();
    soundBtn.onclick = () => {
      const next = !sound.enabled;
      sound.enabled = next;
      store("acp.sound", next ? "1" : "0");
      if (next) {
        sound.hadGesture = true;
        unlockAudio();
      }
      feedbackPulse(soundBtn);
      syncSoundBtn();
      if (next) {
        const ctx = sound.ctx;
        if (ctx && ctx.state === "suspended") {
          ctx.resume().then(() => playSound("agentDone")).catch(() => playSound("agentDone"));
        } else {
          playSound("agentDone");
        }
      }
    };
    const volume = document.getElementById("volume");
    volume.value = String(sound.volume);
    volume.oninput = () => { sound.volume = Number(volume.value); store("acp.volume", volume.value); };
    volume.onchange = () => playSound("receive");

    const themeBtn = document.getElementById("theme-btn");
    function currentTheme() { return document.documentElement.dataset.theme === "light" ? "light" : "dark"; }
    function syncThemeBtn() { themeBtn.querySelector(".theme-icon").textContent = currentTheme() === "light" ? "🌙" : "☀️"; }
    function toggleTheme() {
      const next = currentTheme() === "light" ? "dark" : "light";
      document.documentElement.dataset.theme = next;
      store("acp.theme", next);
      syncThemeBtn();
      playSound("click");
    }
    themeBtn.onclick = toggleTheme;
    syncThemeBtn();

    const langSelect = document.getElementById("lang-select");
    langSelect.value = lang;
    function setLanguage(next) {
      lang = LANGS.includes(next) ? next : "en";
      store("acp.lang", lang);
      langSelect.value = lang;
      applyStaticI18n();
      document.querySelectorAll("[data-sig]").forEach(el => { delete el.dataset.sig; });
      const hero = document.getElementById("hero");
      hero.className = "hero empty"; hero.innerHTML = "";          // rebuilt with translated controls
      document.querySelectorAll("#cmd-list .cmd-empty").forEach(el => el.remove());
      if (ui.docMeta) renderDocBody();
      if (ui.data) render(ui.data);
    }
    langSelect.onchange = () => setLanguage(langSelect.value);

    const avatarSelect = document.getElementById("avatar-style");
    avatarSelect.value = avatarStyle;
    avatarSelect.onchange = () => {
      avatarStyle = avatarSelect.value;
      avatarOffline = false;
      store("acp.avatarStyle", avatarStyle);
      if (ui.data) render(ui.data);
    };

    document.addEventListener("keydown", e => {
      if (e.target && /input|select|textarea/i.test(e.target.tagName)) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "[") cycleAgent(-1);
      else if (e.key === "]") cycleAgent(1);
      else if (e.key === "f" || e.key === "F") setFollow(!ui.follow);
      else if (e.key === "d" || e.key === "D") switchView("docs");
      else if (e.key === "m" || e.key === "M") soundBtn.click();
      else if (e.key === "t" || e.key === "T") toggleTheme();
    });

    /* =====================================================================
       Main render
       ===================================================================== */
    function render(data) {
      ui.data = data;
      const agents = agentsOf(data);
      if (!ui.selected && location.hash.length > 1) ui.selected = decodeURIComponent(location.hash.slice(1));
      if (ui.follow || !agents.some(a => a.key === ui.selected)) {
        const target = ui.follow ? pickFollowTarget(agents) : (agents[0] || {}).key;
        if (target && target !== ui.selected) {
          ui.selected = target;
          resetInspector();
          fetchAgent();
        }
      }
      renderHeader(data);
      renderProgress(data);
      renderBreakControls(data);
      renderHero(data);
      renderInspectorMeta();
      renderUsage(data.provider_limits);
      renderIssues(data.github || {});
      renderDocsNav(Array.isArray(data.documents) ? data.documents : []);
      if (ui.view === "docs") loadDoc(data.documents || []);
      renderOrcha(data);
      modOnData(data);
      updateTabMeta(data);
      checkNotifications(data);
      checkSounds(data);
      netUpdate(data);
    }

    /* voices */
    /* =====================================================================
       Voices: Animal-Crossing-style gibberish for the agents + Orcha, the spoken moderator
       ===================================================================== */
    const gib = { enabled: (store("orcha.gib") ?? "1") === "1", until: new Map(), duck: 1 };
    const GIB_FORMANTS = { a: [800, 1150], e: [430, 2050], i: [300, 2350], o: [480, 830], u: [340, 740] };
    const GIB_VOWEL_OF = (() => {
      const m = {}, cons = "bcdfghjklmnpqrstvwxyz";
      for (const v of "aeiou") m[v] = v;
      [...cons].forEach((c, i) => { m[c] = "aeiou"[(i * 3) % 5]; });
      Object.assign(m, { "ä": "e", "ö": "o", "ü": "u", "y": "i" });
      return m;
    })();
    function gibVoice(n) {
      if (n.gibVoice) return n.gibVoice;
      const h = hashSeed(String(n.key).replace(/^.*--/, "") + "|" + ((n.label && n.label.textContent) || ""));
      // every agent gets its own pitch and a bit of its own rhythm
      return (n.gibVoice = { f0: 165 + (h % 280), syl: 0.052 + ((h >> 4) % 5) * 0.004, bright: 5 + ((h >> 7) % 5) });
    }
    function gibCtx(needFocus) {
      if (!gib.enabled || !sound.enabled || !fun.enabled || NET_REDUCED || document.hidden) return null;
      // visible is enough: you often watch Orcha while typing in Zed
      const ctx = audioCtx();
      if (!ctx || !sound.master) return null;
      if (ctx.state !== "running") { audioReady(); return null; }  // wake it; the next syllables play
      return ctx;
    }
    function gibSpeakers(now) { let c = 0; for (const t of gib.until.values()) if (t > now) c++; return c; }
    function gibSyllable(n, ch, at, mul) {
      const ctx = gibCtx(false);
      if (!ctx) return;
      const c = String(ch || "").toLowerCase();
      const vowel = GIB_VOWEL_OF[c];
      if (!vowel) return;
      const v = gibVoice(n), t0 = ctx.currentTime + (at || 0), dur = v.syl + 0.01;
      const f = v.f0 * (mul || 1) * (0.93 + Math.random() * 0.14);
      const osc = ctx.createOscillator();
      osc.type = "sawtooth";
      osc.frequency.setValueAtTime(f * 1.07, t0);
      osc.frequency.exponentialRampToValueAtTime(f, t0 + dur * 0.7);
      const g = ctx.createGain();
      const peak = scaledGain(0.085) * gib.duck;
      g.gain.setValueAtTime(0.0001, t0);
      g.gain.exponentialRampToValueAtTime(peak, t0 + 0.007);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
      for (const [fq, q] of [[GIB_FORMANTS[vowel][0], v.bright], [GIB_FORMANTS[vowel][1], v.bright + 3]]) {
        const bp = ctx.createBiquadFilter();
        bp.type = "bandpass"; bp.frequency.value = fq; bp.Q.value = q;
        osc.connect(bp); bp.connect(g);
      }
      g.connect(sound.master);
      osc.start(t0); osc.stop(t0 + dur + 0.02);
      if (!"aeiouäöü".includes(c)) noise({ at: at || 0, dur: 0.012, from: 2500 + (c.charCodeAt(0) % 7) * 500, to: 1800, gain: 0.022 * gib.duck, q: 1.4 });
      audioIdleTimer();
    }
    /* A whole phrase (a message one agent sends another). */
    function gibSay(n, text) {
      if (!n || isHub(n.key) || !gibCtx(true)) return;
      const now = performance.now();
      if (gibSpeakers(now) >= 2 && !((gib.until.get(n.key) || 0) > now)) return;
      const s = String(text || "").replace(/[`*_#>📣💬👉🏷️⟲✓]/gu, "").trim().slice(0, 48);
      const v = gibVoice(n), question = /\?\s*$/.test(s);
      let t = 0;
      for (let i = 0; i < s.length; i += 2) {
        const ch = s[i];
        if (ch === " ") { t += 0.03; continue; }
        if (/[.,!?;:—–-]/.test(ch)) { t += 0.13; continue; }
        const mul = (question && i > s.length * 0.7 ? 1.2 : 1) * (1 + 0.07 * Math.sin(i * 0.9));
        gibSyllable(n, ch, t, mul);
        t += v.syl;
      }
      gib.until.set(n.key, now + t * 1000 + 120);
    }
    /* In sync with a speech bubble's typewriter: one syllable per two revealed letters. */
    function gibType(n, full, from, to) {
      const now = performance.now();
      if (isHub(n.key) || !gibCtx(true)) return;
      if (gibSpeakers(now) >= 2 && !((gib.until.get(n.key) || 0) > now)) return;
      for (let i = from; i < to; i++) {
        if (i % 2 || now - (n.gibLast || 0) < 38) continue;
        n.gibLast = now;
        gibSyllable(n, full[i], 0, 1 + 0.06 * Math.sin(i));
      }
      gib.until.set(n.key, now + 160);
    }
    function gibOnLink(link) {
      if (!link || link.from === "zed") return;
      gibSay(net.nodes.get(link.from), link.label || "");
    }

    /* ---------- the moderator ---------- */
    const KOKORO_URLS = ["https://cdn.jsdelivr.net/npm/kokoro-js@1.2.0/dist/kokoro.web.js", "https://cdn.jsdelivr.net/npm/kokoro-js@1.2.0/+esm"];
    const MOD_VOICES = [
      ["kokoro:af_heart", "Kokoro · Heart (US)"], ["kokoro:af_bella", "Kokoro · Bella (US)"], ["kokoro:am_michael", "Kokoro · Michael (US)"],
      ["kokoro:am_fenrir", "Kokoro · Fenrir (US)"], ["kokoro:bf_emma", "Kokoro · Emma (UK)"], ["kokoro:bm_george", "Kokoro · George (UK)"],
      ["kokoro:bm_fable", "Kokoro · Fable (UK)"], ["system", "System voice"],
    ];
    const mod = {
      enabled: (store("orcha.mod") ?? "1") === "1", voice: store("orcha.modVoice") || "kokoro:af_heart",
      queue: [], speaking: false, lastEnd: 0, lastStart: 0, lastDur: 0, prev: null, worker: null, ready: false, loading: false,
      failed: false, req: 0, pending: new Map(), env: null, playStart: 0, dur: 0, text: "", shownUntil: 0, nextIdle: 0,
      awayAt: 0, awayDone: 0, greeted: false, g: null, x: null, y: null, src: null, utter: null,
    };

    function modState(state, detail) {
      mod.state = state; mod.stateDetail = detail || "";
      const el = document.getElementById("mod-voice-state");
      if (!el) return;
      const txt = { idle: L("⬇ Install Kokoro voice (one-time)", "⬇ Kokoro-Stimme installieren (einmalig)"),
                    loading: L("Installing Kokoro", "Installiere Kokoro") + (detail ? " · " + detail : "…"),
                    ready: "Kokoro ✓" + (detail ? " · " + detail : ""),
                    failed: L("Kokoro failed · retry", "Kokoro fehlgeschlagen · erneut"),
                    system: L("system voice", "Systemstimme") }[state] || state;
      el.textContent = txt;
      el.className = "mod-state " + state;
      el.title = state === "failed" ? (detail || "") + "\n" + L("Click to try again", "Klicken für einen neuen Versuch")
        : state === "idle" ? L("Installs Kokoro locally (~/.cache/orcha-tts, about 400 MB incl. Python packages). The voice then runs on your Mac and works in every browser.",
                               "Installiert Kokoro lokal (~/.cache/orcha-tts, ca. 400 MB inkl. Python-Paketen). Die Stimme läuft dann auf deinem Mac und in jedem Browser.") : "";
      el.classList.toggle("clickable", state === "idle" || state === "failed");
    }
    function modWorker(force) {
      if (force && mod.worker) { try { mod.worker.terminate(); } catch (_) {} mod.worker = null; }
      if (force) { mod.failed = false; mod.ready = false; }
      if (mod.worker || mod.failed) return mod.worker;
      try {
        mod.worker = new Worker("/orcha-tts-worker.js", { type: "module" });
      } catch (err) {
        mod.failed = true; modState("failed", String((err && err.message) || err)); return null;
      }
      mod.loading = true; mod.loadStart = performance.now();
      modState("loading");
      let toasted = 0;
      const fail = why => {
        if (mod.ready) return;
        mod.failed = true; mod.loading = false;
        modState("failed", why);
        console.warn("Kokoro TTS:", why);
        toast(L("Kokoro could not load: ", "Kokoro konnte nicht laden: ") + String(why).slice(0, 140), "error");
        for (const [id, cb] of mod.pending) { cb({ type: "error" }); mod.pending.delete(id); }
      };
      mod.worker.onerror = ev => { if (ev && ev.preventDefault) ev.preventDefault(); fail((ev && ev.message) || L("the voice worker could not start", "der Sprach-Worker konnte nicht starten")); };
      mod.worker.onmessage = e => {
        const m = e.data || {};
        if (m.type === "stage") console.info("Kokoro:", m.text);
        else if (m.type === "progress") {
          modState("loading", `${Math.round(m.progress)} %${m.mb > 1 ? ` · ${Math.round(m.mb)} MB` : ""}`);
          if (performance.now() - toasted > 8000 && m.progress < 99) { toasted = performance.now(); toast(L(`Loading Orcha's voice… ${Math.round(m.progress)} % (only once)`, `Lade Orchas Stimme… ${Math.round(m.progress)} % (nur einmal)`), "info"); }
        } else if (m.type === "ready") {
          mod.ready = true; mod.loading = false;
          modState("ready", m.device === "webgpu" ? "WebGPU" : "");
          toast(L("Orcha's voice is ready 🎙️", "Orchas Stimme ist bereit 🎙️"), "ok");
          if (mod.sampleAfterLoad && mod.enabled) { mod.sampleAfterLoad = false; modSample(); }
        } else if (m.type === "fatal") fail(m.error);
        else if (m.type === "error" && (m.phase === "load" || !mod.ready)) fail(m.error);
        else if (m.type === "audio" || m.type === "error") {
          const cb = mod.pending.get(m.id);
          if (m.type === "error") console.warn("Kokoro generate:", m.error);
          if (cb) { mod.pending.delete(m.id); cb(m); }
        }
      };
      mod.worker.postMessage({ type: "load", device: (navigator.gpu && store("orcha.ttsDevice") === "webgpu") ? "webgpu" : "wasm" });
      return mod.worker;
    }
    function modSample() {
      if (mod.speaking) modStop();
      mod.lastEnd = 0;
      const name = (MOD_VOICES.find(v => v[0] === mod.voice) || ["", ""])[1].replace(/^Kokoro · /, "").replace(/ \(.*\)$/, "");
      modTalk(mod.voice.startsWith("kokoro:") && lang !== "de" ? L(`Hi, this is ${name}. This is how Orcha sounds now.`, `Hallo, hier ist ${name}.`)
                                                               : L("This is the system voice.", "Das ist die Systemstimme."));
    }
    /* Local Kokoro (served by Orcha - UI itself) */
    async function ttsStatus() {
      try { mod.local = await (await fetch("/api/tts-status")).json(); } catch (_) { mod.local = null; }
      const l = mod.local || {};
      if (lang === "de" || mod.voice === "system") modState("system");
      else if (l.installed) modState("ready", L("local", "lokal"));
      else if (l.state === "installing") modState("loading", `${l.step || ""}${l.progress ? " · " + l.progress + " %" : ""}`);
      else if (l.state === "error") modState("failed", l.error);
      else modState("idle");
      return l;
    }
    async function ttsInstall() {
      try {
        await fetch("/api/tts-install" + (projQS ? "?" + projQS : ""), { method: "POST", headers: { "X-ACP-Dashboard": "1", "Content-Type": "application/json" }, body: "{}" });
      } catch (_) {}
      toast(L("Installing Orcha's Kokoro voice on your Mac — this takes a few minutes, once.", "Orchas Kokoro-Stimme wird auf deinem Mac installiert — dauert einmalig ein paar Minuten."), "info");
      const poll = async () => {
        const l = await ttsStatus();
        if (l.state === "installing") return setTimeout(poll, 1500);
        if (l.installed) { toast(L("Orcha's voice is ready 🎙️", "Orchas Stimme ist bereit 🎙️"), "ok"); if (mod.enabled) modSample(); }
        else if (l.state === "error") toast(L("Kokoro install failed: ", "Kokoro-Installation fehlgeschlagen: ") + String(l.error || "").slice(0, 160), "error");
      };
      setTimeout(poll, 1200);
    }
    async function localTts(text, voice) {
      const ctx = await audioReady();
      if (!ctx) return null;
      try {
        const res = await fetch(`/api/tts?voice=${encodeURIComponent(voice)}&text=${encodeURIComponent(text)}`);
        if (!res.ok) { const e = await res.json().catch(() => ({})); console.warn("Kokoro (local):", e.error); return null; }
        const buf = await ctx.decodeAudioData(await res.arrayBuffer());
        return { buf };
      } catch (err) { console.warn("Kokoro (local):", err); return null; }
    }
    function kokoroGen(text, voice) {
      return new Promise(resolve => {
        const w = modWorker();
        if (!w || !mod.ready || mod.failed) return resolve(null);
        const id = ++mod.req;
        const timer = setTimeout(() => { mod.pending.delete(id); resolve(null); }, 20000);
        mod.pending.set(id, m => { clearTimeout(timer); resolve(m.type === "audio" ? m : null); });
        w.postMessage({ type: "gen", id, text, voice });
      });
    }
    function systemVoice() {
      const vs = (window.speechSynthesis && speechSynthesis.getVoices()) || [];
      const want = lang === "de" ? "de" : "en";
      const mine = vs.filter(v => (v.lang || "").toLowerCase().startsWith(want));
      const rank = v => (/premium|enhanced|siri/i.test(v.name) ? 0 : /google|natural|neural/i.test(v.name) ? 1 : 2) + (v.localService ? 0 : 0.5);
      return mine.sort((a, b) => rank(a) - rank(b))[0] || null;
    }

    function modClean(text) {
      return String(text || "").replace(/[`*_>]/g, "").replace(/#(\d+)/g, (_, n) => L(`issue ${n}`, `Issue ${n}`))
        .replace(/\p{Extended_Pictographic}/gu, "").replace(/\s+/g, " ").trim();
    }
    async function modSpeak(text) {
      text = modClean(text);
      if (!text) return;
      mod.speaking = true; mod.text = text; mod.lastStart = performance.now(); mod.shownUntil = 0;
      gib.duck = 0.3;
      const done = () => {
        mod.speaking = false; mod.src = null; mod.utter = null; mod.env = null;
        mod.lastEnd = performance.now(); mod.lastDur = (mod.lastEnd - mod.lastStart) / 1000;
        mod.shownUntil = mod.lastEnd + 2200;
        gib.duck = 1; netKick(); audioIdleTimer();
      };
      const useKokoro = mod.voice.startsWith("kokoro:") && lang !== "de" && mod.local && mod.local.installed;
      const ctx = audioCtx();
      if (useKokoro && ctx) {
        const out = await localTts(text, mod.voice.slice(7));
        if (out && out.buf && mod.enabled) {
          const buf = out.buf, data = buf.getChannelData(0);
          const env = [], step = Math.max(1, Math.floor(buf.sampleRate / 30));  // loudness at 30 fps for the animation
          for (let i = 0; i < data.length; i += step) {
            let s = 0; for (let j = i; j < Math.min(data.length, i + step); j++) s += data[j] * data[j];
            env.push(Math.min(1, Math.sqrt(s / step) * 5));
          }
          const src = ctx.createBufferSource(), g = ctx.createGain();
          g.gain.value = Math.max(0.08, Math.min(2.2, Number(sound.volume ?? 0.85) * 2.2));
          src.buffer = buf; src.connect(g); g.connect(sound.ctx.destination);
          mod.env = env; mod.dur = buf.duration; mod.playStart = sound.ctx.currentTime; mod.src = src;
          mod.lastStart = performance.now();
          src.onended = done;
          src.start();
          return;
        }
      }
      if (window.speechSynthesis && sound.enabled) {
        const u = new SpeechSynthesisUtterance(text);
        const v = systemVoice();
        if (v) u.voice = v;
        u.lang = lang === "de" ? "de-DE" : "en-US";
        u.rate = 1.02; u.pitch = 1.0; u.volume = Math.max(0.1, Math.min(1, Number(sound.volume ?? 0.85)));
        mod.dur = Math.max(1.2, text.split(" ").length / 2.7);
        mod.lastStart = performance.now();
        u.onend = done; u.onerror = done;
        mod.utter = u;
        speechSynthesis.cancel();
        speechSynthesis.speak(u);
        return;
      }
      // no audio at all (sound off): show the line only
      mod.dur = Math.max(1.5, text.split(" ").length / 2.7);
      setTimeout(done, mod.dur * 1000);
    }
    function modStop() {
      try { if (mod.src) mod.src.stop(); } catch (_) {}
      try { if (window.speechSynthesis) speechSynthesis.cancel(); } catch (_) {}
      mod.speaking = false; gib.duck = 1;
    }

    /* ---------- what to say: events from the data, merged and paced like a person would ---------- */
    const firstName = role => String(role || "").trim().split(/\s+/).slice(-1)[0] || role;
    function joinNames(list) {
      const u = [...new Set(list)];
      const and = L(" and ", " und ");
      return u.length <= 1 ? (u[0] || "") : u.slice(0, -1).join(", ") + and + u[u.length - 1];
    }
    function modEvent(group, pri, item, render) {
      const now = performance.now();
      let ev = mod.queue.find(e => e.group === group);
      if (!ev) { ev = { group, pri, items: [], render, first: now }; mod.queue.push(ev); }
      ev.items.push(item);
      ev.last = now;
      ev.pri = Math.max(ev.pri, pri);
    }
    const pick = arr => arr[Math.floor(Math.random() * arr.length)];
    function laneName(lp, meta) {
      meta = meta || net.laneMeta[lp] || {};
      return meta.issue_number ? `#${meta.issue_number}` : (meta.title || L("the task", "der Aufgabe"));
    }
    function modOnData(data) {
      const st = data.status || {};
      const agents = agentsOf(data);
      const now = {
        state: String(st.state || "IDLE").toUpperCase(),
        agents: Object.fromEntries(agents.map(a => [a.key, { status: a.status, role: a.role, persona: a.persona }])),
        lanes: Object.fromEntries(Object.entries(net.laneMeta || {}).map(([k, m]) => [k, { state: m.state, verdict: m.verdict, title: m.title, n: m.issue_number, pr: m.pr_url, kind: m.kind }])),
        horizon: (st.horizon || {}).state, hz: st.horizon || {},
      };
      const prev = mod.prev;
      mod.prev = now;
      if (!prev) return;  // the first snapshot is history, not news
      if (document.hidden) { if (!mod.awayAt) mod.awayAt = Date.now(); }
      if (prev.state !== now.state) {
        if (now.state === "RUNNING") modEvent("run", 3, 1, () => pick([L("We're live! The team is getting to work.", "Es geht los! Das Team legt los."),
          L("And we're off. Let's see what the team makes of the backlog.", "Und los geht's. Mal sehen, was das Team aus dem Backlog macht.")]));
        if (now.state === "ON_BREAK") modEvent("run", 3, 1, () => L("Coffee break. Everything is saved, the team will pick up right where it stopped.", "Kaffeepause. Alles ist gespeichert, das Team macht genau dort weiter."));
        if (prev.state === "RUNNING" && (now.state === "FINISHED" || now.state === "IDLE")) modEvent("run", 2, 1, () => L("That's a wrap for this run.", "Das war's für diesen Lauf."));
        if (now.state === "ABORTED" || now.state === "ABORTED_ERROR") modEvent("run", 3, 1, () => L("Hm, the run stopped with an error. Have a look at the Orchestrator.", "Hm, der Lauf ist mit einem Fehler stehen geblieben. Schau mal beim Orchestrator."));
      }
      for (const [lp, l] of Object.entries(now.lanes)) {
        const p = prev.lanes[lp];
        if (!p && l.state === "RUNNING" && l.kind !== "release") {
          modEvent("lanes", 2, lp, items => {
            if (items.length > 1) return L(`New on the table: ${items.length} issues at once — ${joinNames(items.map(x => laneName(x)))}.`,
                                           `Neu auf dem Tisch: ${items.length} Issues gleichzeitig — ${joinNames(items.map(x => laneName(x)))}.`);
            const t = String(l.title || "").split(/\s+/).slice(0, 9).join(" ");
            return pick([L(`Next up, ${laneName(lp)}: ${t}.`, `Als Nächstes ${laneName(lp)}: ${t}.`), L(`The team takes on ${laneName(lp)} — ${t}.`, `Das Team nimmt sich ${laneName(lp)} vor — ${t}.`)]);
          });
        }
        if (p && p.state === "RUNNING" && l.state !== "RUNNING") {
          // the issue is over: its small news ("X started", "Y finished") is stale now
          mod.queue = mod.queue.filter(e => !(e.pri <= 1 && e.group.endsWith(lp)));
          if (l.kind === "release" && l.verdict === "APPROVED") modEvent("rel", 3, lp, () => L(`${l.title}! A new version is out.`, `${l.title}! Eine neue Version ist draußen.`));
          else if (l.verdict === "APPROVED") modEvent("approved", 3, lp, items => items.length > 1
            ? L(`Good news: ${joinNames(items.map(x => laneName(x)))} are approved.`, `Gute Nachrichten: ${joinNames(items.map(x => laneName(x)))} sind freigegeben.`)
            : pick([L(`${laneName(lp)} is approved${l.pr ? " — the pull request is open" : ""}.`, `${laneName(lp)} ist freigegeben${l.pr ? " — der Pull-Request ist offen" : ""}.`),
                    L(`Nice. ${laneName(lp)} passed the review.`, `Schön. ${laneName(lp)} hat die Prüfung bestanden.`)]));
          else if (l.verdict === "NEEDS_REVISION") modEvent("revise", 2, lp, () => L(`The reviewer sends ${laneName(lp)} back for another round.`, `Die Prüfung schickt ${laneName(lp)} in eine weitere Runde.`));
          else if (l.verdict === "ABORTED_ERROR") modEvent("failed", 3, lp, () => L(`${laneName(lp)} ran into trouble and stopped.`, `${laneName(lp)} hatte Probleme und wurde gestoppt.`));
        }
      }
      for (const [key, a] of Object.entries(now.agents)) {
        const p = prev.agents[key];
        const role = roleOf(key), lp = laneOf(key);
        if ((!p || p.status !== "running") && a.status === "running") {
          if (role.startsWith("worker-")) modEvent("start" + lp, 1, firstName(a.role), items => items.length > 1
            ? L(`${joinNames(items)} start working on ${laneName(lp)}.`, `${joinNames(items)} beginnen mit ${laneName(lp)}.`)
            : pick([L(`${a.role} picks up a task on ${laneName(lp)}.`, `${a.role} übernimmt eine Aufgabe bei ${laneName(lp)}.`), L(`${items[0]} gets going on ${laneName(lp)}.`, `${items[0]} legt bei ${laneName(lp)} los.`)]));
          else if (role === "consensus") modEvent("cons" + lp, 2, 1, () => L(`${a.role} now reviews the combined work on ${laneName(lp)}.`, `${a.role} prüft jetzt die gesamte Arbeit an ${laneName(lp)}.`));
          else if (role === "scout") modEvent("scout" + lp, 1, 1, () => L(`${a.role} reads ${laneName(lp)} and drafts a plan.`, `${a.role} liest ${laneName(lp)} und entwirft einen Plan.`));
          else if (role === "herald") modEvent("herald", 3, 1, () => L("News from you: the Herald is telling everyone, without stopping them.", "Neuigkeiten von dir: der Herold sagt es allen, ohne sie aufzuhalten."));
          else if (role === "steward") modEvent("steward", 1, 1, () => L("The Release Steward checks whether this is worth a new version.", "Der Release-Steward prüft, ob das eine neue Version wert ist."));
        }
        if (p && p.status === "running" && a.status === "done" && role.startsWith("worker-"))
          modEvent("done" + lp, 1, firstName(a.role), items => items.length > 1
            ? L(`${joinNames(items)} finished their parts on ${laneName(lp)}.`, `${joinNames(items)} sind mit ihren Teilen an ${laneName(lp)} fertig.`)
            : pick([L(`${items[0]} is done with their part.`, `${items[0]} ist mit dem eigenen Teil fertig.`), L(`${a.role} just finished.`, `${a.role} ist gerade fertig geworden.`)]));
        if (p && p.status !== "error" && a.status === "error")
          modEvent("err" + key, 3, 1, () => pick([L(`Ouch — ${a.role} hit an error.`, `Autsch — ${a.role} hatte einen Fehler.`), L(`${a.role} ran into a problem.`, `${a.role} ist auf ein Problem gestoßen.`)]));
        if (p && p.status === "running" && a.status === "fallback")
          modEvent("fb" + key, 1, 1, () => L(`${a.role} switches to a backup model.`, `${a.role} wechselt auf ein Ersatzmodell.`));
      }
      if (prev.horizon !== now.horizon) {
        if (now.horizon === "next") modEvent("hz", 2, 1, () => L(`End of the round. ${now.hz.open ? now.hz.open + " issues are still open, so" : "So"} the next round starts in a moment.`,
                                                                  `Rundenende. ${now.hz.open ? now.hz.open + " Issues sind noch offen, also" : "Also"} startet gleich die nächste Runde.`));
        if (now.horizon === "clear") modEvent("hz", 3, 1, () => L("The backlog is empty. Great work, everyone!", "Der Backlog ist leer. Großartige Arbeit, alle zusammen!"));
      }
    }
    function modOnLink(link) {
      if (!mod.prev) return;
      const lbl = String(link.label || "");
      if (lbl.startsWith("💬") && link.to === "zed") {
        const n = net.nodes.get(link.from);
        const who = (n && n.label && n.label.textContent) || link.from_label || "";
        modEvent("poke" + link.from, 3, 1, () => L(`${who} says: ${lbl.replace(/^💬\s*/, "")}`, `${who} sagt: ${lbl.replace(/^💬\s*/, "")}`));
      }
    }
    function modStatusLine() {
      const agents = agentsOf(ui.data || {}).filter(a => a.status === "running" && !isHub(a.key));
      if (!agents.length) return null;
      const lanes = new Set(agents.map(a => laneOf(a.key)));
      return L(`Right now ${agents.length} ${agents.length === 1 ? "agent is" : "agents are"} working on ${joinNames([...lanes].map(lp => laneName(lp)))}.`,
               `Gerade ${agents.length === 1 ? "arbeitet ein Agent" : `arbeiten ${agents.length} Agenten`} an ${joinNames([...lanes].map(lp => laneName(lp)))}.`);
    }
    function modIdleLine() {
      const agents = agentsOf(ui.data || {}).filter(a => a.status === "running" && !isHub(a.key));
      if (!agents.length) return null;
      const longest = agents.slice().sort((a, b) => (b.elapsed_sec || 0) - (a.elapsed_sec || 0))[0];
      const mins = Math.round((longest.elapsed_sec || 0) / 60);
      const lanes = new Set(agents.map(a => laneOf(a.key)));
      return pick([
        L(`Meanwhile: ${agents.length} agents are busy on ${lanes.size} ${lanes.size === 1 ? "issue" : "issues"}.${mins >= 2 ? ` ${longest.role} has been at it for ${mins} minutes.` : ""}`,
          `Zwischenstand: ${agents.length} Agenten arbeiten an ${lanes.size} ${lanes.size === 1 ? "Issue" : "Issues"}.${mins >= 2 ? ` ${longest.role} ist seit ${mins} Minuten dran.` : ""}`),
        L(`Quiet moment. ${joinNames(agents.slice(0, 3).map(a => firstName(a.role)))} ${agents.length > 1 ? "are" : "is"} still heads down.`,
          `Ruhige Phase. ${joinNames(agents.slice(0, 3).map(a => firstName(a.role)))} ${agents.length > 1 ? "sind" : "ist"} noch konzentriert bei der Sache.`),
      ]);
    }
    /* Pacing: wait for a burst to settle, breathe between lines (longer after a long line), let chatty news wait
       for a real lull, drop news that went stale, and fill long silences with a short status. */
    function modPump() {
      if (!mod.enabled || mod.speaking) return;
      const now = performance.now();
      if (document.hidden) return;
      if (mod.local && mod.local.state === "installing" && mod.voice.startsWith("kokoro:") && lang !== "de") return;  // wait for the real voice
      if (mod.awayAt && Date.now() - mod.awayAt > 60000) {
        mod.queue = mod.queue.filter(e => e.pri >= 3);
        const line = modIdleLine();
        if (line) modEvent("back", 3, 1, () => L("Welcome back! ", "Willkommen zurück! ") + line);
      }
      mod.awayAt = 0;
      const maxAge = { 1: 25000, 2: 60000, 3: 150000 };
      mod.queue = mod.queue.filter(e => now - e.last < (maxAge[e.pri] || 60000));
      if (!mod.greeted && mod.prev && sound.hadGesture) {
        mod.greeted = true;
        const line = modStatusLine();
        modEvent("hello", 3, 1, () => L("Hi, I'm Orcha, your moderator. ", "Hallo, ich bin Orcha, eure Moderation. ") +
          (line || L("Everything is quiet right now — I'll tell you when something happens.", "Gerade ist alles ruhig — ich melde mich, wenn etwas passiert.")));
      }
      const breath = 1300 + mod.lastDur * 260 + (mod.breathJitter ?? (mod.breathJitter = Math.random() * 1600));
      if (now - mod.lastEnd < breath) return;
      const ripe = mod.queue.filter(e => now - e.last > (e.pri >= 3 ? 600 : 1800));
      ripe.sort((a, b) => b.pri - a.pri || a.first - b.first);
      let ev = ripe[0];
      if (ev && ev.pri <= 1 && now - mod.lastEnd < (mod.lull ?? (mod.lull = 7000 + Math.random() * 6000))) ev = null;
      if (!ev) {
        if (!mod.queue.length && mod.prev && mod.prev.state === "RUNNING" && now > mod.nextIdle && now - mod.lastEnd > 45000) {
          mod.nextIdle = now + 55000 + Math.random() * 50000;
          const line = modIdleLine();
          if (line) { modTalk(line); }
        }
        return;
      }
      mod.queue = mod.queue.filter(e => e !== ev);
      modTalk(ev.render(ev.items));
    }
    function modTalk(text) {
      if (!text) return;
      mod.breathJitter = Math.random() * 1600;
      mod.lull = 7000 + Math.random() * 6000;
      if (!mod.nextIdle) mod.nextIdle = performance.now() + 60000;
      modSpeak(text);
      netKick();
    }

    /* ---------- Orcha on the canvas, next to the Orchestrator ---------- */
    function modBuildNode() {
      const g = svgEl("g", { class: "net-mod" + (mod.enabled ? "" : " muted") }, net.layers.mod);
      g.style.cursor = "pointer";
      const clip = svgEl("clipPath", { id: "mod-clip" }, net.defs);
      svgEl("circle", { r: 27 }, clip);
      mod.halo = svgEl("circle", { class: "mod-halo", r: 44 }, g);
      mod.ring = svgEl("circle", { class: "mod-ring", r: 35 }, g);
      svgEl("circle", { class: "mod-core", r: 31 }, g);
      mod.img = svgEl("image", { href: ORCHA_ICON, x: -27, y: -27, width: 54, height: 54, "clip-path": "url(#mod-clip)" }, g);
      mod.waves = svgEl("g", { class: "mod-waves" }, g);
      [0, 1, 2].forEach(i => svgEl("path", { d: `M ${40 + i * 8} -${10 + i * 5} Q ${46 + i * 9} 0 ${40 + i * 8} ${10 + i * 5}` }, mod.waves));
      const mic = svgEl("g", { class: "mod-mic", transform: "translate(-25,24)" }, g);
      svgEl("circle", { r: 11 }, mic);
      svgEl("path", { d: "M0 -6 a2.6 2.6 0 0 1 2.6 2.6 v3 a2.6 2.6 0 0 1 -5.2 0 v-3 A2.6 2.6 0 0 1 0 -6z M-4.6 0 a4.6 4.6 0 0 0 9.2 0 M0 4.6 v2.6" }, mic);
      mod.label = svgEl("text", { class: "net-label", y: 52, "text-anchor": "middle" }, g);
      mod.sub = svgEl("text", { class: "net-sub", y: 66, "text-anchor": "middle" }, g);
      mod.bubble = svgEl("g", { class: "mod-bubble" }, g);
      mod.bubbleRect = svgEl("rect", { rx: 12, ry: 12 }, mod.bubble);
      mod.bubbleTail = svgEl("path", { d: "M-7 0 L0 9 L7 0 Z" }, mod.bubble);
      mod.bubbleText = svgEl("text", {}, mod.bubble);
      const tip = svgEl("title", {}, g);
      g.addEventListener("click", ev => { ev.stopPropagation(); setModerator(!mod.enabled); });
      g.addEventListener("pointerenter", () => { tip.textContent = mod.enabled ? L("Orcha, your moderator — click to mute", "Orcha, eure Moderation — klicken zum Stummschalten") : L("Orcha is muted — click to unmute", "Orcha ist stumm — klicken zum Einschalten"); });
      mod.g = g;
    }
    function modTick(now) {
      if (!net.layers.mod) return;
      if (!mod.g) modBuildNode();
      const hub = net.nodes.get("zed"), hz = net.nodes.get("horizon");
      if (!hub || hub.x == null) { mod.g.style.display = "none"; return; }
      mod.g.style.display = "";
      // stand above the Orchestrator (or below Horizon when there is no room)
      let tx = hub.x, ty = hub.y - 168;
      if (ty < 70) ty = (hz && hz.x != null ? hz.y : hub.y) + 165;
      if (mod.x == null) { mod.x = tx; mod.y = ty; }
      const f = net.dtf || 1;
      mod.x += (tx - mod.x) * Math.min(1, 0.12 * f); mod.y += (ty - mod.y) * Math.min(1, 0.12 * f);
      // loudness → ring, halo and sound waves
      let amp = 0;
      if (mod.speaking) {
        if (mod.env && sound.ctx) amp = mod.env[Math.max(0, Math.floor((sound.ctx.currentTime - mod.playStart) * 30))] || 0;
        else amp = 0.35 + 0.35 * Math.abs(Math.sin(now / 95)) * Math.abs(Math.sin(now / 410));
      }
      mod.amp = (mod.amp || 0) + (amp - (mod.amp || 0)) * 0.45;
      const bob = mod.speaking && fun.enabled ? Math.sin(now / 160) * 1.6 * mod.amp : 0;
      setA(mod.g, "transform", `translate(${mod.x.toFixed(1)},${(mod.y + bob).toFixed(1)})`);
      setA(mod.halo, "opacity", (0.08 + mod.amp * 0.35).toFixed(2));
      setA(mod.halo, "r", (40 + mod.amp * 9).toFixed(1));
      setA(mod.waves, "opacity", (mod.amp * 1.2).toFixed(2));
      setA(mod.img, "transform", mod.speaking && fun.enabled ? `rotate(${(Math.sin(now / 520) * 4).toFixed(1)})` : "");
      mod.g.classList.toggle("muted", !mod.enabled);
      mod.g.classList.toggle("speaking", mod.speaking);
      if (mod.label.textContent !== "Orcha") mod.label.textContent = "Orcha";
      const subText = !mod.enabled ? L("muted · click to unmute", "stumm · klicken") : mod.speaking ? L("speaking", "spricht")
        : (mod.loading ? L("warming up the voice…", "Stimme lädt…") : L("moderator · listening", "Moderation · hört zu"));
      if (mod.sub.textContent !== subText) mod.sub.textContent = subText;
      // bubble: the words appear as they are spoken
      const show = false;  // spoken only: a text bubble would run ahead of the (slightly delayed) voice
      setA(mod.bubble, "opacity", show ? "1" : "0");
      if (show) {
        const words = mod.text.split(" ");
        const prog = mod.speaking ? Math.min(1, (now - mod.lastStart) / 1000 / Math.max(0.5, mod.dur || 1)) : 1;
        const shownWords = Math.max(1, Math.ceil(words.length * Math.min(1, prog * 1.08)));
        const key = mod.text + "|" + shownWords;
        if (mod.bubbleKey !== key) {
          mod.bubbleKey = key;
          const lines = netWrap(words.slice(0, shownWords).join(" "), 38, 4);
          const wMax = Math.max(...netWrap(mod.text, 38, 4).map(l => l.length)) * 6.6 + 24;
          const h = lines.length * 15 + 14;
          mod.bubbleText.innerHTML = "";
          lines.forEach((l, i) => { const ts = svgEl("tspan", { x: -wMax / 2 + 12, y: -h - 44 + 20 + i * 15 }, mod.bubbleText); ts.textContent = l; });
          setA(mod.bubbleRect, "x", (-wMax / 2).toFixed(0)); setA(mod.bubbleRect, "y", (-h - 44).toFixed(0));
          setA(mod.bubbleRect, "width", wMax.toFixed(0)); setA(mod.bubbleRect, "height", h.toFixed(0));
          setA(mod.bubbleTail, "transform", `translate(0,${-44})`);
        }
      }
    }

    function setModerator(on) {
      mod.enabled = on;
      store("orcha.mod", on ? "1" : "0");
      const b = document.getElementById("mod-btn");
      if (b) { b.classList.toggle("on", on); b.setAttribute("aria-checked", on ? "true" : "false"); }
      if (!on) { modStop(); mod.queue = []; }
      else {
        mod.lastEnd = performance.now() - 5000;
        const line = modStatusLine();
        modTalk(line ? L("I'm back. ", "Bin wieder da. ") + line : L("Orcha here. I'll tell you what the team is up to.", "Orcha hier. Ich erzähle euch, was das Team macht."));
      }
      playSound(on ? "toggleOn" : "toggleOff");
      netKick();
    }
    function setGibberish(on) {
      gib.enabled = on;
      store("orcha.gib", on ? "1" : "0");
      const b = document.getElementById("gib-btn");
      if (b) { b.classList.toggle("on", on); b.setAttribute("aria-checked", on ? "true" : "false"); }
      playSound(on ? "toggleOn" : "toggleOff");
      if (on) { const n = [...net.nodes.values()].find(x => !isHub(x.key) && !x.collapsed); if (n) setTimeout(() => gibSay(n, L("Hello there, how are you?", "Hallo du, wie geht's?")), 250); }
    }
    function initVoices() {
      net.layers.mod = svgEl("g", { class: "net-mod-layer" });
      net.world.insertBefore(net.layers.mod, net.layers.bubbles);
      for (const [id, on, fn] of [["mod-btn", mod.enabled, setModerator], ["gib-btn", gib.enabled, setGibberish]]) {
        const b = document.getElementById(id);
        if (!b) continue;
        b.classList.toggle("on", on); b.setAttribute("aria-checked", on ? "true" : "false");
        b.addEventListener("click", ev => { ev.stopPropagation(); fn(!(id === "mod-btn" ? mod.enabled : gib.enabled)); feedbackPulse(b); });
      }
      const sel = document.getElementById("mod-voice");
      if (sel) {
        sel.innerHTML = MOD_VOICES.map(([v, l]) => `<option value="${v}">${escapeHtml(l)}</option>`).join("");
        sel.value = mod.voice;
        sel.onchange = () => {
          mod.voice = sel.value; store("orcha.modVoice", mod.voice);
          if (!mod.enabled) setModerator(true);
          ttsStatus().then(l => {
            if (mod.voice.startsWith("kokoro:") && lang !== "de" && !l.installed) {
              toast(L("Kokoro is not installed yet — click “⬇ Install Kokoro voice” next to the voice picker.", "Kokoro ist noch nicht installiert — klicke „⬇ Kokoro-Stimme installieren“ neben der Stimmauswahl."), "info");
              return;
            }
            modSample();
          });
        };
      }
      const stEl = document.getElementById("mod-voice-state");
      if (stEl) {
        stEl.onclick = () => { if (mod.state === "failed" || mod.state === "idle") ttsInstall(); };
        ttsStatus().then(l => { if (l && l.state === "installing") ttsInstall(); });
      }
      if (window.speechSynthesis) speechSynthesis.getVoices();  // Safari/Chrome load the list lazily
      setInterval(modPump, 400);
    }

    const ORCHA_ICON = "data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA2NCA2NCI+CiAgPGRlZnM+CiAgICA8bGluZWFyR3JhZGllbnQgaWQ9Im8tYmciIHgxPSIwIiB5MT0iMCIgeDI9IjEiIHkyPSIxIj4KICAgICAgPHN0b3Agb2Zmc2V0PSIwIiBzdG9wLWNvbG9yPSIjMGIxYTMzIi8+PHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjMGQzZjczIi8+CiAgICA8L2xpbmVhckdyYWRpZW50PgogICAgPHJhZGlhbEdyYWRpZW50IGlkPSJvLWdsb3ciIGN4PSIwLjUiIGN5PSIwLjUiIHI9IjAuNSI+CiAgICAgIDxzdG9wIG9mZnNldD0iMCIgc3RvcC1jb2xvcj0iIzdkZDNmYyIvPjxzdG9wIG9mZnNldD0iMC40NSIgc3RvcC1jb2xvcj0iIzA0YWRmZiIgc3RvcC1vcGFjaXR5PSIwLjY1Ii8+PHN0b3Agb2Zmc2V0PSIxIiBzdG9wLWNvbG9yPSIjMDRhZGZmIiBzdG9wLW9wYWNpdHk9IjAiLz4KICAgIDwvcmFkaWFsR3JhZGllbnQ+CiAgPC9kZWZzPgogIDxyZWN0IHdpZHRoPSI2NCIgaGVpZ2h0PSI2NCIgcng9IjE1IiBmaWxsPSJ1cmwoI28tYmcpIi8+CiAgPHBhdGggZD0iTTYgNTIgUSAxNiA0NyAyNiA1MiBUIDQ2IDUyIFQgNjQgNTEiIGZpbGw9Im5vbmUiIHN0cm9rZT0iIzM4YmRmOCIgc3Ryb2tlLW9wYWNpdHk9Ii4zNSIgc3Ryb2tlLXdpZHRoPSIyIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KICA8IS0tIGJhdG9uOiB0aGUgZG9yc2FsIGZpbidzIHRpcCwgY29uZHVjdGluZyAtLT4KICA8cGF0aCBkPSJNMzYuNSAxNCBMNDkgNC41IiBzdHJva2U9IiNlMGYyZmUiIHN0cm9rZS13aWR0aD0iMi4yIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KICA8Y2lyY2xlIGN4PSI1MCIgY3k9IjQiIHI9IjYiIGZpbGw9InVybCgjby1nbG93KSIvPgogIDxjaXJjbGUgY3g9IjUwIiBjeT0iNCIgcj0iMS45IiBmaWxsPSIjZmZmZmZmIi8+CiAgPCEtLSBvcmNhIC0tPgogIDxwYXRoIGQ9Ik05IDQ2IEwzLjUgNDEuNSBMNyA0Ny41IEwzLjUgNTMgTDExIDQ5IFoiIGZpbGw9IiMwYTBkMTQiLz4KICA8cGF0aCBkPSJNMjkgMjkgTDM2LjUgMTMuNSBMNDAuNSAyOCBaIiBmaWxsPSIjMGEwZDE0Ii8+CiAgPHBhdGggZD0iTTEwIDQ3IEMgMTUgMzMsIDMxIDIzLjUsIDQ4IDI1IEMgNTQgMjUuNSwgNTguNSAyOC41LCA1NyAzMi41IEMgNTYgMzUsIDUyLjUgMzUuNSwgNDkgMzQuNSBDIDM5IDMyLjUsIDI5IDM2LCAyMC41IDQ1IEMgMTcuNSA0OC41LCAxMi41IDUwLCAxMCA0NyBaIiBmaWxsPSIjMGEwZDE0IiBzdHJva2U9IiMxZTNhNWYiIHN0cm9rZS13aWR0aD0iLjYiLz4KICA8cGF0aCBkPSJNMjAgNDQgQyAyOCAzNi41LCAzOSAzMy4yLCA1MC41IDM0LjQgQyA0NiAzNi41LCA0MCAzNy41LCAzNCAzOS41IEMgMjkgNDEsIDI0LjUgNDMuNSwgMjEuNSA0Ni41IFoiIGZpbGw9IiNmOGZhZmMiLz4KICA8ZWxsaXBzZSBjeD0iNDYuNSIgY3k9IjI4LjYiIHJ4PSIzLjYiIHJ5PSIxLjUiIHRyYW5zZm9ybT0icm90YXRlKC04IDQ2LjUgMjguNikiIGZpbGw9IiNmOGZhZmMiLz4KICA8cGF0aCBkPSJNMzMgMjkuNSBDIDM2IDI4LjIsIDM5IDI4LCA0MSAyOC42IiBmaWxsPSJub25lIiBzdHJva2U9IiM5NGEzYjgiIHN0cm9rZS1vcGFjaXR5PSIuNTUiIHN0cm9rZS13aWR0aD0iMS4xIiBzdHJva2UtbGluZWNhcD0icm91bmQiLz4KPC9zdmc+";
    /* =====================================================================
       Orcha - UI: Command Center, briefings, todos, terminal, maximised inspector, documents
       ===================================================================== */
    const L = (en, de) => (lang === "de" ? de : en);
    const orcha = { open: false, seen: {}, expanded: new Set(), lastResults: {}, todoFilter: store("orcha.todoFilter") || "open",
                    docFolder: { archive: store("orcha.archiveOpen") === "1" } };

    async function orchaPost(path, body) {
      try {
        const res = await fetch(path + (projQS ? "?" + projQS : ""), {
          method: "POST", headers: { "Content-Type": "application/json", "X-ACP-Dashboard": "1" }, body: JSON.stringify(body || {}),
        });
        return await res.json();
      } catch (_) { return { error: "offline" }; }
    }
    async function runCommand(command, args, label) {
      const r = await orchaPost("/api/command", { command, args: args || "" });
      if (r && r.ok) {
        orcha.seen[r.id] = "sent";
        orcha.expanded.add(r.id);
        playSound("send");
        toast(L("Sent", "Gesendet") + ": " + (label || "/" + command + (args ? " " + args : "")), "info");
      } else toast(L("Could not send the command", "Befehl konnte nicht gesendet werden"), "error");
      return r;
    }

    /* ---------- commands shown in the Command Center ---------- */
    const CC_START = [
      { cmd: "work", icon: "🌊", en: ["Work on the backlog", "Easiest first, round after round, until the backlog is empty"],
        de: ["Backlog abarbeiten", "Leichteste zuerst, Runde um Runde, bis der Backlog leer ist"], hero: true },
      { cmd: "quick-wins", icon: "⚡", en: ["Quick wins", "3–5 small issues with a high payoff"], de: ["Schnelle Erfolge", "3–5 kleine Issues mit großem Nutzen"] },
      { cmd: "deep-dive", icon: "🔬", en: ["Deep dive", "The single most impactful issue, in depth"], de: ["Tiefgang", "Das wichtigste Issue, gründlich"] },
      { cmd: "cluster", icon: "🧩", en: ["Cluster", "A group of related issues together"], de: ["Cluster", "Zusammenhängende Issues gemeinsam"] },
      { cmd: "all-issues", icon: "📋", en: ["All issues", "Every open todo issue, one after another"], de: ["Alle Issues", "Alle offenen Issues nacheinander"] },
      { cmd: "triage", icon: "🗂️", en: ["Triage", "Rank the backlog, change nothing"], de: ["Triage", "Backlog ordnen, nichts ändern"] },
      { cmd: "resume", icon: "▶️", en: ["Resume", "Continue where the last run stopped"], de: ["Fortsetzen", "Dort weitermachen, wo der letzte Lauf stoppte"] },
      { cmd: "republish", icon: "📦", en: ["Republish", "Publish approved work whose publishing failed"], de: ["Neu veröffentlichen", "Freigegebene Arbeit erneut veröffentlichen"],
        input: { ph: "all · 76 77", def: "all" } },
      { cmd: "groom", icon: "✨", en: ["Groom issues", "Rewrite issues once: category, title, body, labels"], de: ["Issues pflegen", "Issues einmal überarbeiten: Kategorie, Titel, Text, Labels"],
        seg: ["", "open", "archive", "titles", "all"], segLabel: { "": L("backlog", "Backlog") }, force: true },
    ];
    const CC_RELEASE = [
      { cmd: "release", icon: "🏷️", en: ["Release now", "The Steward checks the unreleased work and bumps the version (or you pick the size)"],
        de: ["Jetzt veröffentlichen", "Der Steward prüft die unveröffentlichte Arbeit und erhöht die Version (oder du wählst die Größe)"],
        seg: ["now", "now patch", "now minor", "now major"], segLabel: { "now": L("Steward decides", "Steward entscheidet"), "now patch": "patch", "now minor": "minor", "now major": "major" } },
      { cmd: "release", icon: "🕰️", en: ["Rebuild the release history", "Reads every commit and proposes the releases the project should have had"],
        de: ["Release-Historie rekonstruieren", "Liest alle Commits und schlägt die Releases vor, die es hätte geben sollen"],
        seg: ["history", "history apply", "history apply --github"], segLabel: { "history": L("preview", "Vorschau"), "history apply": L("apply", "übernehmen"), "history apply --github": L("apply + GitHub Releases", "übernehmen + GitHub-Releases") } },
      { cmd: "release", icon: "📦", en: ["Build a release zip", "Installable plugin zip of any version (dist/…zip)"], de: ["Release-Zip bauen", "Installierbares Plugin-Zip jeder Version (dist/…zip)"],
        prefix: "build", input: { ph: "1.4.0 · all", def: "" } },
      { cmd: "release", icon: "🚀", en: ["GitHub Releases", "Publish a GitHub Release with an installable zip for every version tag that has none yet"],
        de: ["GitHub-Releases", "Für jede Versions-Markierung ohne Release ein GitHub-Release mit installierbarem Zip anlegen"], prefix: "github" },
    ];
    const CC_INFO = [
      { cmd: "recruit", icon: "➕", en: ["Recruit provider", "Add a provider (open_ai, claude, gemini, opencode, all) to the active team"],
        de: ["Anbieter rekrutieren", "Anbieter (open_ai, claude, gemini, opencode, all) zum Team hinzufügen"],
        input: { ph: "open_ai · claude · gemini · opencode · all", def: "all" } },
      { cmd: "dismiss", icon: "➖", en: ["Dismiss provider", "Remove a provider from the active team roster"],
        de: ["Anbieter entlassen", "Anbieter aus dem aktiven Team entfernen"],
        input: { ph: "gemini · claude · opencode · open_ai", def: "" } },
      { cmd: "status", icon: "📍", en: ["Status", "Run, team, thinking level, quota"], de: ["Status", "Lauf, Team, Denkstufe, Kontingent"] },
      { cmd: "stats", icon: "📊", en: ["Statistics", "Issues, commits, lines, PRs, tokens"], de: ["Statistik", "Issues, Commits, Zeilen, PRs, Tokens"] },
      { cmd: "doctor", icon: "🩺", en: ["Doctor", "Check CLIs, GitHub login, AGENTS.md"], de: ["Diagnose", "CLIs, GitHub-Login, AGENTS.md prüfen"] },
    ];

    function ccConfig() { return (ui.data && ui.data.config) || {}; }
    function ccRunActive() {
      const o = (ui.data && ui.data.orcha) || {};
      return !!(o.server && o.server.run_active);
    }

    function buildCommandCenter() {
      const cc = document.getElementById("cmd-center");
      cc.innerHTML = `
        <div class="cc-backdrop" data-close></div>
        <div class="cc-sheet" role="dialog" aria-modal="true">
          <header class="cc-head">
            <img class="cc-logo" src="${ORCHA_ICON}" alt="">
            <div class="cc-title"><b>${escapeHtml(L("Command Center", "Kommandozentrale"))}</b>
              <span id="cc-conn" class="cc-conn"></span></div>
            <input id="cc-search" class="cc-search" type="search" placeholder="${escapeHtml(L("Filter commands…", "Befehle filtern…"))}" autocomplete="off">
            <button class="cc-x" data-close type="button" aria-label="close">×</button>
          </header>
          <div class="cc-body">
            <main class="cc-main">
              <section class="cc-brief card-glass">
                <div class="cc-sec-title">📣 ${escapeHtml(L("Brief the team", "Team briefen"))}
                  <span class="cc-sec-sub">${escapeHtml(L("A Herald brings new information to every busy worker — nobody is stopped.",
                    "Ein Herold bringt neue Infos zu allen arbeitenden Agenten — niemand wird unterbrochen."))}</span></div>
                <div class="cc-brief-row">
                  <textarea id="cc-brief-text" rows="2" placeholder="${escapeHtml(L("e.g. Use the new colour tokens from tokens.css for every button", "z. B. Für alle Buttons die neuen Farb-Tokens aus tokens.css verwenden"))}"></textarea>
                  <button id="cc-brief-send" class="cc-btn primary" type="button">📣 ${escapeHtml(L("Send", "Senden"))}<kbd>⌘↵</kbd></button>
                </div>
                <div id="cc-briefs" class="cc-briefs"></div>
              </section>
              <section class="cc-sec" data-sec="start">
                <div class="cc-sec-title">🚀 ${escapeHtml(L("Start work", "Arbeit starten"))} <span id="cc-start-note" class="cc-sec-sub"></span></div>
                <div class="cc-grid" id="cc-start"></div>
              </section>
              <section class="cc-sec" data-sec="control">
                <div class="cc-sec-title">🎛️ ${escapeHtml(L("Run control", "Laufsteuerung"))}</div>
                <div class="cc-row" id="cc-control"></div>
              </section>
              <section class="cc-sec" data-sec="release">
                <div class="cc-sec-title">🏷️ ${escapeHtml(L("Versions & releases", "Versionen & Releases"))} <span id="cc-rel-note" class="cc-sec-sub"></span></div>
                <div class="cc-grid" id="cc-release"></div>
              </section>
              <section class="cc-sec" data-sec="roster">
                <div class="cc-sec-title">🤖 ${escapeHtml(L("Team Roster & Models (/recruit · /dismiss)", "Team & Modelle (/recruit · /dismiss)"))}
                  <span class="cc-sec-sub">${escapeHtml(L("Select or deselect providers and models used by the team", "Verwendete Anbieter und Modelle an- oder abwählen"))}</span></div>
                <div class="cc-settings" id="cc-roster"></div>
              </section>
              <section class="cc-sec" data-sec="settings">
                <div class="cc-sec-title">⚙️ ${escapeHtml(L("Settings", "Einstellungen"))} <span class="cc-sec-sub">${escapeHtml(L("Applied right away, even during a run", "Wirken sofort, auch während eines Laufs"))}</span></div>
                <div class="cc-settings" id="cc-settings"></div>
              </section>
              <section class="cc-sec" data-sec="info">
                <div class="cc-sec-title">🔎 ${escapeHtml(L("Information", "Information"))}</div>
                <div class="cc-grid small" id="cc-info"></div>
              </section>
            </main>
            <aside class="cc-activity">
              <div class="cc-sec-title">🧾 ${escapeHtml(L("Activity", "Aktivität"))}</div>
              <div id="cc-activity-list" class="cc-activity-list"></div>
            </aside>
          </div>
        </div>`;
      cc.querySelectorAll("[data-close]").forEach(el => el.addEventListener("click", closeCommandCenter));
      const card = (c, small) => {
        const [title, desc] = c[lang] || c.en;
        const seg = c.seg ? `<div class="cc-seg" data-seg>${c.seg.map((v, i) => `<button type="button" class="${i === 0 ? "on" : ""}" data-v="${escapeHtml(v)}">${escapeHtml((c.segLabel && c.segLabel[v]) || v)}</button>`).join("")}</div>` : "";
        const force = c.force ? `<label class="cc-check"><input type="checkbox" data-force> --force</label>` : "";
        const input = c.input ? `<input class="cc-input" data-arg placeholder="${escapeHtml(c.input.ph)}" value="${escapeHtml(c.input.def || "")}">` : "";
        return `<div class="cc-card${c.hero ? " hero" : ""}${small ? " small" : ""}" data-cmd="${c.cmd}" data-search="${escapeHtml((title + " " + desc + " " + c.cmd).toLowerCase())}">
          <div class="cc-card-icon">${c.icon}</div>
          <div class="cc-card-text"><div class="cc-card-title">${escapeHtml(title)}</div><div class="cc-card-desc">${escapeHtml(desc)}</div>${seg}${input}${force}</div>
          <button class="cc-btn${c.hero ? " primary" : ""} cc-go" type="button"></button></div>`;
      };
      document.getElementById("cc-start").innerHTML = CC_START.map(c => card(c)).join("");
      document.getElementById("cc-info").innerHTML = CC_INFO.map(c => card(c, true)).join("");
      document.getElementById("cc-release").innerHTML = CC_RELEASE.map(c => card(c)).join("");
      cc.querySelectorAll(".cc-seg").forEach(seg => seg.addEventListener("click", ev => {
        const b = ev.target.closest("button"); if (!b) return;
        seg.querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b)); playSound("tap");
      }));
      cc.querySelectorAll(".cc-card .cc-go").forEach(btn => btn.addEventListener("click", () => {
        const cardEl = btn.closest(".cc-card"), cmd = cardEl.dataset.cmd;
        const seg = cardEl.querySelector(".cc-seg button.on"), force = cardEl.querySelector("[data-force]");
        const arg = cardEl.querySelector("[data-arg]");
        const def = CC_START.concat(CC_RELEASE, CC_INFO).find(c => c.cmd === cmd && cardEl.querySelector(".cc-card-icon").textContent === c.icon) || {};
        const args = [def.prefix || "", seg ? seg.dataset.v : "", arg ? arg.value.trim() : "", force && force.checked ? "--force" : ""].filter(Boolean).join(" ");
        feedbackPulse(btn);
        runCommand(cmd, args);
      }));
      // run control
      document.getElementById("cc-control").innerHTML = `
        <button class="cc-btn" data-ctl="break" type="button" title="${escapeHtml(L("Stops every working agent right away; each one's unfinished work is saved and continues on resume", "Stoppt alle arbeitenden Agenten sofort; ihre unfertige Arbeit wird gespeichert und beim Fortsetzen weitergeführt"))}">☕ ${escapeHtml(L("Pause now (work is saved)", "Jetzt pausieren (Arbeit wird gesichert)"))}</button>
        <button class="cc-chip" data-ctl="break-after" type="button">${escapeHtml(L("…or after the current step", "…oder nach dem aktuellen Schritt"))}</button>
        <div class="cc-chipset"><span>⏰ ${escapeHtml(L("Break until", "Pause bis"))}</span>
          ${["30m", "1h", "2h", "21:00"].map(v => `<button class="cc-chip" data-until="${v}" type="button">${v}</button>`).join("")}</div>
        <button class="cc-btn" data-ctl="resume" type="button">▶ ${escapeHtml(L("Resume", "Fortsetzen"))}</button>
        <button class="cc-btn" data-ctl="poke" type="button" title="${escapeHtml(L("Every worker that has been quiet for a while says what it is doing", "Jeder länger stille Agent sagt, was er gerade tut"))}">👉 ${escapeHtml(L("Poke quiet workers", "Stille Agenten anstupsen"))}</button>
        <button class="cc-btn danger hold" data-ctl="stop" type="button"><span class="hold-fill"></span>⏹ ${escapeHtml(L("Hold to stop the run", "Halten zum Stoppen"))}</button>`;
      cc.querySelector('[data-ctl="break"]').onclick = e => { feedbackPulse(e.currentTarget); runCommand("break", "", L("☕ Pause now", "☕ Jetzt pausieren")); };
      cc.querySelector('[data-ctl="break-after"]').onclick = e => { feedbackPulse(e.currentTarget); runCommand("break", "after", L("☕ Pause after this step", "☕ Pause nach diesem Schritt")); };
      cc.querySelector('[data-ctl="resume"]').onclick = e => { feedbackPulse(e.currentTarget); postBreak("resume_now"); runCommand("resume"); };
      cc.querySelector('[data-ctl="poke"]').onclick = e => { feedbackPulse(e.currentTarget); runCommand("poke", "", "👉 " + L("Poke quiet workers", "Stille Agenten anstupsen")); };
      cc.querySelectorAll("[data-until]").forEach(b => b.onclick = () => { feedbackPulse(b); runCommand("break-and-wait", b.dataset.until); });
      holdButton(cc.querySelector('[data-ctl="stop"]'), () => runCommand("stop", "", L("Stop the run", "Lauf stoppen")));
      // brief
      const send = () => {
        const ta = document.getElementById("cc-brief-text");
        const text = ta.value.trim();
        if (!text) { ta.focus(); return; }
        runCommand("brief", text, "📣 " + text.slice(0, 60));
        ta.value = "";
      };
      document.getElementById("cc-brief-send").onclick = send;
      document.getElementById("cc-brief-text").addEventListener("keydown", ev => { if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) { ev.preventDefault(); send(); } });
      document.getElementById("cc-search").addEventListener("input", ev => {
        const q = ev.target.value.trim().toLowerCase();
        cc.querySelectorAll(".cc-card").forEach(c => c.hidden = !!q && !c.dataset.search.includes(q));
      });
      cc.addEventListener("keydown", ev => { if (ev.key === "Escape") { ev.stopPropagation(); closeCommandCenter(); } });
    }

    function holdButton(btn, fire) {
      let timer = null;
      const start = () => { btn.classList.add("holding"); timer = setTimeout(() => { btn.classList.remove("holding"); feedbackPulse(btn); fire(); }, 1100); };
      const stop = () => { btn.classList.remove("holding"); clearTimeout(timer); };
      btn.addEventListener("pointerdown", start);
      ["pointerup", "pointerleave", "pointercancel"].forEach(e => btn.addEventListener(e, stop));
    }

    function renderRosterPanel() {
      const box = document.getElementById("cc-roster");
      if (!box) return;
      const cfg = ccConfig();
      const act = Array.isArray(ui.data && ui.data.active_providers) ? ui.data.active_providers : [];
      const limits = Array.isArray(ui.data && ui.data.provider_limits) ? ui.data.provider_limits : [];
      const limitMap = Object.fromEntries(limits.map(it => [it.provider, it]));
      const catalog = [
        { id: "claude", name: "Claude", desc: L("Anthropic Claude CLI", "Anthropic Claude CLI") },
        { id: "open_ai", name: "OpenAI (Codex)", desc: L("OpenAI Codex CLI", "OpenAI Codex CLI") },
        { id: "gemini", name: "Gemini (agy)", desc: L("Google Gemini CLI", "Google Gemini CLI") },
        { id: "opencode", name: "OpenCode", desc: cfg.opencode_model || L("OpenCode Go / configured models", "OpenCode Go / konfigurierte Modelle") },
        { id: "openrouter", name: "OpenRouter", desc: (limitMap.openrouter && limitMap.openrouter.model) || cfg.openrouter_model || L("Free :free models via OpenRouter", "Kostenlose :free-Modelle über OpenRouter") },
        { id: "local", name: "Local (Ollama)", desc: (limitMap.local && limitMap.local.model) || cfg.local_model || L("Local Ollama model for mini subtasks", "Lokales Ollama-Modell für Mini-Aufgaben") },
      ];
      const sig = JSON.stringify([act, cfg.opencode_model, cfg.openrouter_model, cfg.local_model, limits.map(l => [l.provider, l.model, l.recruited]), lang]);
      if (box.dataset.sig === sig) return;
      box.dataset.sig = sig;
      box.innerHTML = catalog.map(m => {
        const on = act.includes(m.id);
        const disableOff = on && act.length <= 1;
        return `<div class="cc-set">
          <div>
            <div class="cc-set-title">${escapeHtml(m.name)} <span class="chip">${on ? escapeHtml(L("Recruited", "Aktiv")) : escapeHtml(L("Dismissed", "Inaktiv"))}</span></div>
            <div class="cc-set-desc mono">${escapeHtml(m.desc)}</div>
          </div>
          <button class="fx-switch ${on ? "on" : ""}" role="switch" aria-checked="${on}" data-roster-prov="${escapeHtml(m.id)}" ${disableOff ? "disabled" : ""} type="button"
            title="${escapeHtml(on ? "/dismiss " + m.id : "/recruit " + m.id)}">
            <span class="fx-track"><span class="fx-knob"></span></span>
          </button>
        </div>`;
      }).join("") + `<div class="cc-set" style="grid-column:1/-1">
        <div>
          <div class="cc-set-title">${escapeHtml(L("Quick Roster Actions", "Schnellaktionen"))}</div>
          <div class="cc-set-desc">${escapeHtml(L("Recruit all default providers at once or set a specific OpenCode / OpenRouter model", "Alle Standard-Anbieter rekrutieren oder bestimmtes Modell setzen"))}</div>
        </div>
        <div class="cc-chipset">
          <button class="cc-btn primary" type="button" id="cc-recruit-all">➕ /recruit all</button>
          <input class="cc-input" id="cc-model-id-input" placeholder="opencode-go/... or model:free" style="width:210px">
          <button class="cc-btn" type="button" id="cc-apply-model">${escapeHtml(L("Set model", "Modell setzen"))}</button>
        </div>
      </div>`;
      box.querySelectorAll("[data-roster-prov]").forEach(btn => {
        btn.onclick = () => {
          const prov = btn.dataset.rosterProv;
          const currentlyOn = btn.classList.contains("on");
          if (currentlyOn && act.length <= 1) {
            toast(L("At least one provider must remain active.", "Mindestens ein Anbieter muss aktiv bleiben."), "error");
            return;
          }
          btn.classList.toggle("on", !currentlyOn);
          btn.setAttribute("aria-checked", String(!currentlyOn));
          playSound(!currentlyOn ? "toggleOn" : "toggleOff");
          if (!currentlyOn) {
            if (prov === "openrouter") runCommand("openrouter", "on", "/recruit openrouter");
            else runCommand("recruit", prov, "/recruit " + prov);
          } else {
            if (prov === "openrouter") runCommand("openrouter", "off", "/dismiss openrouter");
            else if (prov === "local") runCommand("setup", "local off", "/dismiss local");
            else runCommand("dismiss", prov, "/dismiss " + prov);
          }
        };
      });
      const recAll = document.getElementById("cc-recruit-all");
      if (recAll) recAll.onclick = () => { feedbackPulse(recAll); runCommand("recruit", "all", "/recruit all"); };
      const applyModel = document.getElementById("cc-apply-model");
      if (applyModel) applyModel.onclick = () => {
        const val = (document.getElementById("cc-model-id-input").value || "").trim();
        if (!val) return;
        feedbackPulse(applyModel);
        if (val.endsWith(":free") || val.startsWith("openrouter/")) {
          runCommand("openrouter", val.replace(/^openrouter\//, ""), "/openrouter " + val);
        } else {
          runCommand("opencode", val, "/opencode " + val);
        }
      };
    }

    function renderSettings() {
      renderRosterPanel();
      const box = document.getElementById("cc-settings");
      if (!box) return;
      const cfg = ccConfig(), act = (ui.data && ui.data.active_providers) || [];
      const qg = cfg.quota_guard === false ? "off" : (cfg.quota_guard == null || cfg.quota_guard === true ? "80" : String(Math.round(Number(cfg.quota_guard) <= 1 ? Number(cfg.quota_guard) * 100 : Number(cfg.quota_guard))));
      const th = cfg.thinking_level || "medium";
      const sig = JSON.stringify([cfg.delivery, qg, th, cfg.opencode_paygo, cfg.release_auto, act, lang]);
      if (box.dataset.sig === sig) return;
      box.dataset.sig = sig;
      const toggle = (id, on, title, desc) => `<div class="cc-set"><div><div class="cc-set-title">${escapeHtml(title)}</div><div class="cc-set-desc">${escapeHtml(desc)}</div></div>
        <button class="fx-switch ${on ? "on" : ""}" role="switch" aria-checked="${on}" data-set="${id}" type="button"><span class="fx-track"><span class="fx-knob"></span></span></button></div>`;
      const seg = (id, val, opts, title, desc) => `<div class="cc-set"><div><div class="cc-set-title">${escapeHtml(title)}</div><div class="cc-set-desc">${escapeHtml(desc)}</div></div>
        <div class="cc-seg" data-setseg="${id}">${opts.map(([v, l]) => `<button type="button" class="${v === val ? "on" : ""}" data-v="${v}">${escapeHtml(l)}</button>`).join("")}</div></div>`;
      box.innerHTML =
        toggle("autopush", cfg.delivery === "push", L("Push straight to main", "Direkt auf main pushen"),
               L("Approved work is pushed directly instead of opening a pull request", "Freigegebene Arbeit wird direkt gepusht statt als Pull-Request"))
        + seg("thinking", th, [["low", L("low", "niedrig")], ["medium", L("medium", "mittel")], ["high", L("high", "hoch")]],
              L("Thinking level", "Denkstufe"), L("How deeply the agents reason", "Wie gründlich die Agenten nachdenken"))
        + seg("quota", qg, [["off", L("off", "aus")], ["80", "80 %"], ["90", "90 %"], ["95", "95 %"]],
              L("Usage guard", "Nutzungsschutz"), L("Avoid providers above this share of their limit", "Anbieter über diesem Anteil ihres Limits meiden"))
        + toggle("relauto", cfg.release_auto !== false, L("Automatic releases", "Automatische Releases"),
               L("After each round the Release Steward decides whether to bump the version and publish", "Nach jeder Runde entscheidet der Release-Steward über Versionssprung und Veröffentlichung"))
        + toggle("paygo", !!cfg.opencode_paygo, L("OpenCode pay-as-you-go", "OpenCode Pay-as-you-go"),
               L("Off = only your OpenCode Go subscription models are ever used (recommended)", "Aus = nur Modelle deines OpenCode-Go-Abos (empfohlen)"))
        + toggle("openrouter", act.includes("openrouter"), "OpenRouter", L("Free :free models as an extra provider", "Kostenlose :free-Modelle als zusätzlicher Anbieter"))
        + `<div class="cc-set"><div><div class="cc-set-title">${escapeHtml(L("Reset usage", "Nutzung zurücksetzen"))}</div>
             <div class="cc-set-desc">${escapeHtml(L("After a provider's window reset, use it again right away", "Nach dem Reset eines Anbieters sofort wieder nutzen"))}</div></div>
           <div class="cc-chipset">${act.concat(["all"]).map(p => `<button class="cc-chip" data-reset="${escapeHtml(p)}" type="button">${escapeHtml(p)}</button>`).join("")}</div></div>`;
      box.querySelectorAll("[data-set]").forEach(b => b.onclick = () => {
        const on = !b.classList.contains("on");
        b.classList.toggle("on", on); b.setAttribute("aria-checked", on); playSound(on ? "toggleOn" : "toggleOff");
        const id = b.dataset.set;
        if (id === "autopush") runCommand("autopush", on ? "on" : "off");
        if (id === "paygo") runCommand("opencode", on ? "paygo on" : "paygo off");
        if (id === "openrouter") runCommand("openrouter", on ? "on" : "off");
        if (id === "relauto") runCommand("release", on ? "auto on" : "auto off");
      });
      box.querySelectorAll("[data-setseg]").forEach(seg => seg.addEventListener("click", ev => {
        const b = ev.target.closest("button"); if (!b) return;
        seg.querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b)); playSound("tap");
        if (seg.dataset.setseg === "thinking") runCommand("thinking-" + b.dataset.v);
        if (seg.dataset.setseg === "quota") runCommand("quota-guard", b.dataset.v);
      }));
      box.querySelectorAll("[data-reset]").forEach(b => b.onclick = () => { feedbackPulse(b); runCommand("reset-usage", b.dataset.reset); });
    }

    const CC_STATE = { queued: ["⏳", "queued"], running: ["◌", "running"], done: ["✓", "done"], error: ["!", "error"], cancelled: ["–", "cancelled"] };
    function renderActivity(o) {
      const list = document.getElementById("cc-activity-list");
      if (!list) return;
      const results = (o.results || []).slice().sort((a, b) => (b.created || 0) - (a.created || 0));
      const pend = (o.pending || []).filter(id => !results.some(r => r.id === id));
      const sig = JSON.stringify([results.map(r => [r.id, r.state, r.output_len]), pend, [...orcha.expanded], lang]);
      if (list.dataset.sig === sig) return;
      list.dataset.sig = sig;
      const stateName = s => ({ queued: L("queued — starts after the current run", "eingereiht — startet nach dem Lauf"), running: L("running", "läuft"),
                                done: L("done", "fertig"), error: L("failed", "fehlgeschlagen"), cancelled: L("cancelled", "abgebrochen") })[s] || s;
      list.innerHTML = pend.map(id => `<div class="cc-act state-queued"><div class="cc-act-head"><span class="cc-dot">✉️</span><b>${escapeHtml(L("Waiting for Orcha - Server…", "Wartet auf Orcha - Server…"))}</b></div></div>`).join("")
        + (results.length ? results.map(r => {
          const [ic] = CC_STATE[r.state] || ["•"];
          const open = orcha.expanded.has(r.id);
          const when = r.created ? fmtClock(r.created) : "";
          const isInstantQueued = r.state === "queued" && r.kind === "instant";
          return `<div class="cc-act state-${escapeHtml(r.state)}${open ? " open" : ""}" data-id="${escapeHtml(r.id)}">
            <div class="cc-act-head"><span class="cc-dot">${ic}</span>
              <span class="cc-act-main"><code>/${escapeHtml(r.command)}${r.args ? " " + escapeHtml(String(r.args).slice(0, 60)) : ""}</code>
              <span class="cc-act-meta">${escapeHtml(isInstantQueued ? L("starting…", "startet…") : stateName(r.state))} · ${escapeHtml(when)}</span></span>
              ${r.state === "queued" && r.kind === "run" ? `<button class="cc-mini" data-unqueue="${escapeHtml(r.id)}" type="button">✕</button>` : ""}
              ${r.state === "running" && r.kind === "run" ? `<button class="cc-mini danger" data-stoprun type="button">⏹</button>` : ""}</div>
            ${open && r.output ? `<div class="cc-act-out md-view">${renderMarkdown(r.output)}</div>` : ""}
          </div>`;
        }).join("") : `<div class="cc-empty">${escapeHtml(L("Commands you start here show up with their live output.", "Hier gestartete Befehle erscheinen mit ihrer Live-Ausgabe."))}</div>`);
      list.querySelectorAll(".cc-act-head").forEach(h => h.onclick = ev => {
        if (ev.target.closest("button")) return;
        const id = h.parentElement.dataset.id; if (!id) return;
        if (orcha.expanded.has(id)) orcha.expanded.delete(id); else orcha.expanded.add(id);
        list.dataset.sig = ""; renderActivity(o); playSound("tap");
      });
      list.querySelectorAll("[data-unqueue]").forEach(b => b.onclick = () => runCommand("unqueue", b.dataset.unqueue, L("Removed from the queue", "Aus der Warteschlange entfernt")));
      list.querySelectorAll("[data-stoprun]").forEach(b => b.onclick = () => runCommand("stop", "", L("Stop the run", "Lauf stoppen")));
    }

    function renderBriefs(o, boxId) {
      const box = document.getElementById(boxId);
      if (!box) return;
      const items = (o.briefings || []).filter(b => !b.retired).slice().reverse();
      const sig = JSON.stringify([items.map(b => [b.id, Object.keys(b.notes || {}).length, b.tailored]), lang]);
      if (box.dataset.sig === sig) return;
      box.dataset.sig = sig;
      box.innerHTML = items.length ? items.map(b => {
        const notes = Object.entries(b.notes || {});
        return `<div class="cc-brief-item"><div class="cc-brief-top"><span class="cc-brief-when">${escapeHtml(fmtClock(b.ts))}</span>
          <span class="cc-brief-text">${escapeHtml(b.text)}</span>
          <button class="cc-mini" data-retire="${escapeHtml(b.id)}" type="button" title="${escapeHtml(L("Done — stop telling the workers", "Erledigt — nicht mehr weitergeben"))}">✓</button></div>
          ${notes.length ? `<div class="cc-brief-notes">${notes.map(([k, v]) => `<div><b>${escapeHtml(k)}</b> ${escapeHtml(v)}</div>`).join("")}</div>`
            : (b.tailored ? "" : `<div class="cc-brief-notes muted">${escapeHtml(L("Herald is reading the workers' tasks…", "Herold liest die Aufgaben der Agenten…"))}</div>`)}</div>`;
      }).join("") : `<div class="cc-empty small">${escapeHtml(L("No active briefings.", "Keine aktiven Briefings."))}</div>`;
      box.querySelectorAll("[data-retire]").forEach(b => b.onclick = () => runCommand("brief", "done " + b.dataset.retire, L("Briefing retired", "Briefing erledigt")));
    }

    function renderCommandCenter(data) {
      const o = data.orcha || {};
      const conn = document.getElementById("cc-conn");
      if (conn) {
        const s = o.server;
        conn.className = "cc-conn " + (s ? (s.run_active ? "busy" : "ok") : "off");
        conn.textContent = s ? `${s.name || "Orcha - Server"} ${s.version || ""} · ${s.run_active ? L("run in progress", "Lauf aktiv") : L("idle", "bereit")}`
          : L("Orcha - Server not connected — open an Orcha thread in Zed; commands wait until it connects",
              "Orcha - Server nicht verbunden — Orcha-Thread in Zed öffnen; Befehle warten bis dahin");
      }
      const running = ccRunActive();
      document.querySelectorAll("#cc-start .cc-go").forEach(b => { b.textContent = running ? L("Queue", "Einreihen") : L("Start", "Starten"); });
      document.querySelectorAll("#cc-info .cc-go").forEach(b => {
        const cmd = b.closest(".cc-card")?.dataset.cmd;
        b.textContent = cmd === "recruit" ? L("Recruit", "Rekrutieren") : cmd === "dismiss" ? L("Dismiss", "Entlassen") : L("Show", "Zeigen");
      });
      document.querySelectorAll("#cc-release .cc-go").forEach(b => { b.textContent = L("Go", "Los"); });
      const note = document.getElementById("cc-start-note");
      if (note) note.textContent = running ? L("A run is in progress: new work is queued and starts right after it — nothing is interrupted.",
                                              "Ein Lauf ist aktiv: Neue Arbeit wird eingereiht und startet danach — nichts wird unterbrochen.") : "";
      renderSettings();
      renderActivity(o);
      renderBriefs(o, "cc-briefs");
      renderBriefs(o, "bp-briefs");
      // toasts for finished commands while the Command Center is closed
      for (const r of o.results || []) {
        const before = orcha.lastResults[r.id];
        if (before && before !== r.state && (r.state === "done" || r.state === "error")) {
          if (!orcha.open) {
            const first = String(r.output || "").split("\n").map(x => x.replace(/^[#\-*\s]+/, "").trim()).find(Boolean) || "";
            toast(`/${r.command}: ${first.slice(0, 90)}`, r.state === "error" ? "error" : "ok", () => { orcha.expanded.add(r.id); openCommandCenter(); });
          }
          playSound(r.state === "error" ? "agentError" : "receive");
        }
        orcha.lastResults[r.id] = r.state;
      }
      const btn = document.getElementById("cmd-btn");
      if (btn) {
        const busy = (o.results || []).some(r => r.state === "running" || r.state === "queued") || (o.pending || []).length;
        btn.classList.toggle("busy", !!busy);
      }
    }

    function openCommandCenter() {
      const cc = document.getElementById("cmd-center");
      orcha.open = true;
      cc.hidden = false;
      requestAnimationFrame(() => cc.classList.add("show"));
      if (ui.data) renderCommandCenter(ui.data);
      playSound("unfold");
      setTimeout(() => document.getElementById("cc-brief-text").focus({ preventScroll: true }), 120);
    }
    function closeCommandCenter() {
      const cc = document.getElementById("cmd-center");
      if (!orcha.open) return;
      orcha.open = false;
      cc.classList.remove("show");
      setTimeout(() => { if (!orcha.open) cc.hidden = true; }, 260);
      playSound("fold");
    }

    /* ---------- quick brief popover (network header / topbar) ---------- */
    function toggleBriefPop(anchor) {
      const pop = document.getElementById("brief-pop");
      if (!pop.hidden) { pop.hidden = true; return; }
      const r = anchor.getBoundingClientRect();
      pop.style.top = (r.bottom + window.scrollY + 8) + "px";
      pop.style.left = Math.max(12, Math.min(window.innerWidth - 440, r.right - 420)) + "px";
      pop.hidden = false;
      playSound("unfold");
      document.getElementById("bp-text").focus();
    }
    function initBriefPop() {
      const pop = document.getElementById("brief-pop");
      pop.innerHTML = `<div class="bp-title">📣 ${escapeHtml(L("Brief the busy workers", "Arbeitende Agenten briefen"))}</div>
        <div class="bp-sub">${escapeHtml(L("New information or a change — the Herald delivers it, nobody is interrupted.", "Neue Info oder Änderung — der Herold überbringt sie, niemand wird unterbrochen."))}</div>
        <textarea id="bp-text" rows="3"></textarea>
        <div class="bp-foot"><span class="muted">⌘↵</span><button id="bp-send" class="cc-btn primary" type="button">📣 ${escapeHtml(L("Send", "Senden"))}</button></div>
        <div id="bp-briefs" class="cc-briefs"></div>`;
      const send = () => {
        const ta = document.getElementById("bp-text"), text = ta.value.trim();
        if (!text) return;
        runCommand("brief", text, "📣 " + text.slice(0, 60));
        ta.value = ""; pop.hidden = true;
      };
      document.getElementById("bp-send").onclick = send;
      document.getElementById("bp-text").addEventListener("keydown", ev => {
        if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) { ev.preventDefault(); send(); }
        if (ev.key === "Escape") pop.hidden = true;
      });
      document.addEventListener("pointerdown", ev => { if (!pop.hidden && !pop.contains(ev.target) && !ev.target.closest("[data-brief-open]")) pop.hidden = true; });
      document.querySelectorAll("[data-brief-open]").forEach(b => b.addEventListener("click", ev => { ev.stopPropagation(); toggleBriefPop(b); }));
    }

    /* ---------- toasts ---------- */
    function toast(text, kind, onClick) {
      const box = document.getElementById("cc-toasts");
      if (!box) return;
      const el = document.createElement("div");
      el.className = "cc-toast " + (kind || "info");
      el.innerHTML = `<img src="${ORCHA_ICON}" alt=""><span>${escapeHtml(text)}</span>`;
      if (onClick) { el.style.cursor = "pointer"; el.onclick = () => { onClick(); el.remove(); }; }
      box.appendChild(el);
      requestAnimationFrame(() => el.classList.add("in"));
      setTimeout(() => { el.classList.remove("in"); setTimeout(() => el.remove(), 400); }, kind === "error" ? 7000 : 4200);
      while (box.children.length > 4) box.firstChild.remove();
    }

    /* =====================================================================
       Todos
       ===================================================================== */
    function renderTodos(data) {
      const todos = ((data.orcha || {}).todos || []);
      const open = todos.filter(x => !x.done).length;
      const badge = document.getElementById("badge-todos");
      if (badge) badge.textContent = String(open);
      const list = document.getElementById("todo-list");
      if (!list) return;
      const f = orcha.todoFilter;
      const shown = todos.filter(x => f === "all" || (f === "done" ? x.done : !x.done));
      const sig = JSON.stringify([shown, f, lang, orcha.editing, todoAuto()]);
      const sw = document.getElementById("todo-auto");
      if (sw) { sw.classList.toggle("on", todoAuto()); sw.setAttribute("aria-checked", todoAuto() ? "true" : "false"); }
      if (list.dataset.sig === sig) return;
      list.dataset.sig = sig;
      document.querySelectorAll(".todo-filter button").forEach(b => {
        b.classList.toggle("on", b.dataset.f === f);
        const n = b.dataset.f === "open" ? open : b.dataset.f === "done" ? todos.length - open : todos.length;
        b.querySelector("span").textContent = n;
      });
      list.innerHTML = shown.length ? shown.map(x => `
        <li class="todo ${x.done ? "done" : ""}" draggable="${f !== "done"}" data-id="${escapeHtml(x.id)}">
          <span class="todo-grip" title="${escapeHtml(L("Drag to reorder", "Ziehen zum Sortieren"))}">⋮⋮</span>
          <button class="todo-check" type="button" aria-label="done">${x.done ? "✓" : ""}</button>
          ${orcha.editing === x.id ? `<input class="todo-edit" value="${escapeHtml(x.text)}">`
            : `<span class="todo-text">${inlineLite(escapeHtml(x.text))}</span>`}
          ${x.briefed ? `<span class="todo-tag brief" title="${escapeHtml(L("Sent to the team", "An das Team gesendet"))}">📣</span>` : ""}
          ${x.issue ? `<a class="todo-tag issue" target="_blank" rel="noopener" href="${escapeHtml(x.issue_url || "#")}" title="${escapeHtml(L("The team works on this issue", "Das Team arbeitet an diesem Issue"))}">#${escapeHtml(x.issue)}</a>`
            : x.error && !x.done ? `<span class="todo-tag err" title="${escapeHtml(x.error)}">⚠️ ${escapeHtml(L("could not become an issue", "kein Issue möglich"))}</span>`
            : x.local ? `<span class="todo-tag local" title="${escapeHtml(L("Personal — the team does not work on it", "Persönlich — das Team arbeitet nicht daran"))}">🔒 ${escapeHtml(L("personal", "persönlich"))}</span>`
            : (!x.done && todoAuto() ? `<span class="todo-tag next" title="${escapeHtml(L("Becomes a GitHub issue in the backlog when the next run or round starts", "Wird beim nächsten Lauf oder der nächsten Runde ein GitHub-Issue im Backlog"))}">→ ${escapeHtml(L("next run", "nächster Lauf"))}</span>` : "")}
          <span class="todo-when">${escapeHtml(relTime(x.created))}</span>
          <span class="todo-actions">
            ${x.done || x.issue ? "" : `<button type="button" data-act="local" title="${escapeHtml(x.local ? L("Give it to the team", "Ans Team geben") : L("Keep it personal (the team ignores it)", "Persönlich behalten (das Team ignoriert es)"))}">${x.local ? "👥" : "🔒"}</button>`}
            ${x.done ? "" : `<button type="button" data-act="brief" title="${escapeHtml(L("Brief the busy workers with this", "Arbeitende Agenten damit briefen"))}">📣</button>`}
            <button type="button" data-act="edit" title="${escapeHtml(L("Edit", "Bearbeiten"))}">✎</button>
            <button type="button" data-act="delete" title="${escapeHtml(L("Delete", "Löschen"))}">✕</button></span>
        </li>`).join("") : `<li class="todo-empty">${escapeHtml(f === "done" ? L("Nothing finished yet.", "Noch nichts erledigt.") : L("All clear. Add a todo above — for you or to brief the team with later.", "Alles erledigt. Oben ein Todo hinzufügen — für dich oder zum späteren Briefen des Teams."))}</li>`;
      const editInput = list.querySelector(".todo-edit");
      if (editInput) {
        editInput.focus(); editInput.select();
        const save = () => { const v = editInput.value.trim(); const id = orcha.editing; orcha.editing = null; if (v) todoAct({ action: "edit", id, text: v }); else { list.dataset.sig = ""; renderTodos(ui.data); } };
        editInput.addEventListener("keydown", ev => { if (ev.key === "Enter") save(); if (ev.key === "Escape") { orcha.editing = null; list.dataset.sig = ""; renderTodos(ui.data); } });
        editInput.addEventListener("blur", save);
      }
      list.querySelectorAll(".todo").forEach(li => {
        const id = li.dataset.id;
        li.querySelector(".todo-check").onclick = () => { todoAct({ action: "toggle", id }); playSound(li.classList.contains("done") ? "toggleOff" : "agentDone"); };
        const txt = li.querySelector(".todo-text");
        if (txt) txt.ondblclick = () => { orcha.editing = id; list.dataset.sig = ""; renderTodos(ui.data); };
        li.querySelectorAll("[data-act]").forEach(b => b.onclick = () => {
          const act = b.dataset.act, item = todos.find(x => x.id === id);
          if (act === "delete") { li.classList.add("leaving"); setTimeout(() => todoAct({ action: "delete", id }), 220); playSound("fold"); }
          if (act === "edit") { orcha.editing = id; list.dataset.sig = ""; renderTodos(ui.data); }
          if (act === "local") { todoAct({ action: "local", id }); playSound("tap"); }
          if (act === "brief" && item) { runCommand("brief", item.text, "📣 " + item.text.slice(0, 60)); todoAct({ action: "briefed", id }); }
        });
        li.addEventListener("dragstart", ev => { li.classList.add("dragging"); ev.dataTransfer.effectAllowed = "move"; });
        li.addEventListener("dragend", () => {
          li.classList.remove("dragging");
          const order = [...list.querySelectorAll(".todo")].map(x => x.dataset.id);
          const rest = todos.map(x => x.id).filter(x => !order.includes(x));
          todoAct({ action: "move", order: order.concat(rest) });
        });
      });
      list.ondragover = ev => {
        ev.preventDefault();
        const dragging = list.querySelector(".dragging"); if (!dragging) return;
        const after = [...list.querySelectorAll(".todo:not(.dragging)")].find(el => ev.clientY < el.getBoundingClientRect().top + el.offsetHeight / 2);
        if (after) list.insertBefore(dragging, after); else list.appendChild(dragging);
      };
    }
    function todoAuto() { return ((ui.data && ui.data.config) || {}).todos_to_issues !== false; }
    async function todoAct(body) {
      const r = await orchaPost("/api/todos", body);
      if (r && r.todos && ui.data) { ui.data.orcha = ui.data.orcha || {}; ui.data.orcha.todos = r.todos; document.getElementById("todo-list").dataset.sig = ""; renderTodos(ui.data); }
    }
    function initTodos() {
      const form = document.getElementById("todo-form");
      form.onsubmit = ev => {
        ev.preventDefault();
        const inp = document.getElementById("todo-input"), text = inp.value.trim();
        if (!text) return;
        inp.value = "";
        todoAct({ action: "add", text });
        playSound("tap");
      };
      document.querySelectorAll(".todo-filter button").forEach(b => b.onclick = () => {
        orcha.todoFilter = b.dataset.f; store("orcha.todoFilter", b.dataset.f);
        document.getElementById("todo-list").dataset.sig = ""; if (ui.data) renderTodos(ui.data); playSound("tap");
      });
      document.getElementById("todo-clear").onclick = () => todoAct({ action: "clear-done" });
      document.getElementById("todo-auto").onclick = ev => {
        const on = !todoAuto();
        if (ui.data) { ui.data.config = ui.data.config || {}; ui.data.config.todos_to_issues = on; }
        todoAct({ action: "auto", on }); playSound(on ? "toggleOn" : "toggleOff"); feedbackPulse(ev.currentTarget);
      };
      document.getElementById("todo-work").onclick = ev => {
        feedbackPulse(ev.currentTarget);
        runCommand("work", "", L("▶ Team works on the backlog (incl. your todos)", "▶ Team arbeitet den Backlog ab (inkl. deiner Todos)"));
      };
    }

    /* =====================================================================
       Retro terminal: what the selected agent types into its shell, live
       ===================================================================== */
    const term = { key: null, queue: [], busy: false, lines: 0, soundOn: store("orcha.termSound") !== "0", liveSince: 0 };
    function termScreen() { return document.getElementById("crt-screen"); }
    function termVisible() {
      const pane = document.querySelector('#agent-dock .dock-pane[data-pane="term"]');
      return ui.popOpen && pane && (pane.classList.contains("active") || pane.classList.contains("second"));
    }
    function termPrompt() {
      const n = net.nodes.get(ui.selected);
      const who = ((n && n.label && n.label.textContent) || "agent").split(" ").pop().toLowerCase();
      return `${who}@orcha:~$ `;
    }
    function termReset() {
      term.key = ui.selected; term.queue = []; term.busy = false; term.lines = 0; term.liveSince = Date.now() / 1000 + 1.5;
      const s = termScreen();
      if (s) s.innerHTML = `<div class="crt-line dim">${escapeHtml(L("Orcha terminal · watching ", "Orcha-Terminal · beobachte "))}${escapeHtml(termPrompt().split("@")[0])}</div>`;
      termCursor();
    }
    function termStop() { term.queue = []; }
    function termCursor() {
      const s = termScreen(); if (!s) return;
      let cur = s.querySelector(".crt-cursor-line");
      if (!cur) { cur = document.createElement("div"); cur.className = "crt-line crt-cursor-line"; }
      cur.innerHTML = `<span class="crt-prompt">${escapeHtml(termPrompt())}</span><span class="crt-cursor"></span>`;
      s.appendChild(cur);
      s.scrollTop = s.scrollHeight;
    }
    function termShellish(ev) {
      const tool = String(ev.tool || ev.name || "").toLowerCase();
      const text = String(ev.text || "").trim();
      if (!text) return null;
      if (/bash|shell|exec|command|run/.test(tool) || !tool) return { cmd: text.replace(/^\$\s*/, ""), shell: true };
      return { cmd: `${ev.tool || "tool"} ${text}`, shell: false };
    }
    function termPush(ev, isResult) {
      if (ui.selected !== term.key) termReset();
      const live = Number(ev.ts || 0) >= term.liveSince;
      if (isResult) term.queue.push({ out: String(ev.text || "").trim(), ok: ev.ok !== false, live });
      else { const c = termShellish(ev); if (c) term.queue.push({ ...c, live }); }
      termPump();
    }
    function termAppend(html, cls) {
      const s = termScreen(); if (!s) return null;
      const el = document.createElement("div");
      el.className = "crt-line " + (cls || "");
      el.innerHTML = html;
      const cur = s.querySelector(".crt-cursor-line");
      s.insertBefore(el, cur || null);
      term.lines++;
      while (s.children.length > 400) s.removeChild(s.firstChild);
      s.scrollTop = s.scrollHeight;
      return el;
    }
    function termPump() {
      if (term.busy) return;
      const item = term.queue.shift();
      if (!item) { termCursor(); return; }
      if (item.out !== undefined) {
        const lines = item.out.split("\n").slice(0, 14);
        lines.forEach(l => termAppend(escapeHtml(l.slice(0, 220)) || "&nbsp;", item.ok ? "out" : "out err"));
        if (item.out.split("\n").length > 14) termAppend("…", "out dim");
        return termPump();
      }
      const typing = item.live && termVisible() && fun.enabled !== false && !NET_REDUCED;
      const prompt = `<span class="crt-prompt">${escapeHtml(termPrompt())}</span>`;
      if (!typing) { termAppend(prompt + `<span class="${item.shell ? "crt-cmd" : "crt-cmd tool"}">${escapeHtml(item.cmd.slice(0, 400))}</span>`); return termPump(); }
      term.busy = true;
      const cur = termScreen().querySelector(".crt-cursor-line");
      if (cur) cur.remove();
      const el = termAppend(prompt + `<span class="${item.shell ? "crt-cmd" : "crt-cmd tool"}"></span><span class="crt-cursor"></span>`);
      const span = el.querySelector(".crt-cmd"), text = item.cmd.slice(0, 400);
      let i = 0;
      // A human-ish rhythm: quick bursts, short pauses after spaces and symbols; long commands speed up.
      const speed = text.length > 120 ? 12 : text.length > 60 ? 22 : 38;
      const step = () => {
        if (!termVisible() || term.key !== ui.selected) { span.textContent = text; el.querySelector(".crt-cursor")?.remove(); term.busy = false; return termPump(); }
        const burst = text.length > 120 ? 3 : 1;
        for (let b = 0; b < burst && i < text.length; b++) span.textContent += text[i++];
        if (term.soundOn) playSound("key");
        const ch = text[i - 1] || "";
        termScreen().scrollTop = termScreen().scrollHeight;
        if (i < text.length) return setTimeout(step, speed * (/[\s|&;]/.test(ch) ? 2.6 : 0.6 + Math.random() * 0.9));
        setTimeout(() => {
          if (term.soundOn) playSound("keyEnter");
          el.querySelector(".crt-cursor")?.remove();
          term.busy = false;
          termPump();
        }, 260);
      };
      setTimeout(step, 180);
    }
    function initTerminal() {
      const btn = document.getElementById("crt-sound");
      const sync = () => { btn.textContent = term.soundOn ? "🔊" : "🔇"; btn.classList.toggle("on", term.soundOn); };
      btn.onclick = () => { term.soundOn = !term.soundOn; store("orcha.termSound", term.soundOn ? "1" : "0"); sync(); playSound("tap"); };
      sync();
    }

    /* =====================================================================
       Maximised inspector: fills the network pane, roster on the left, split view, reading controls
       ===================================================================== */
    const dockMax = { on: false, split: store("orcha.split") || "term", size: Number(store("orcha.readSize") || 15) };
    function setDockMax(on) {
      dockMax.on = on;
      const wrap = document.querySelector(".net-wrap"), dock = document.getElementById("agent-dock");
      wrap.classList.toggle("drawer-max", on);
      dock.classList.toggle("max", on);
      document.getElementById("dock-max").textContent = on ? "⤡" : "⤢";
      document.getElementById("dock-max").title = on ? L("Back to the side panel (F)", "Zurück zur Seitenleiste (F)") : L("Maximise for reading (F)", "Maximieren zum Lesen (F)");
      dock.style.setProperty("--read-size", dockMax.size + "px");
      applySplit();
      renderRoster();
      playSound(on ? "unfold" : "fold");
      if (on && ui.selected) cam.follow = null;  // the network is hidden behind it: no camera work
      else if (ui.selected && ui.popOpen) camFocus(ui.selected);
    }
    function applySplit() {
      const dock = document.getElementById("agent-dock");
      const active = ui.dockPane || "think";
      const want = dockMax.split === active ? (active === "think" ? "term" : "think") : dockMax.split;
      const second = dockMax.on && dockMax.split !== "none" ? want : null;
      dock.classList.toggle("split", !!second);
      dock.querySelectorAll(".dock-pane").forEach(p => p.classList.toggle("second", p.dataset.pane === second));
      const sel = document.getElementById("dock-split");
      if (sel) sel.value = dockMax.split;
      if (second === "convo") renderDockConvo();
    }
    function renderRoster() {
      const box = document.getElementById("dock-roster");
      if (!box || !dockMax.on) return;
      const agents = agentsOf(ui.data || {});
      const sig = JSON.stringify([agents.map(a => [a.key, a.status, a.role]), ui.selected, avatarStyleKey()]);
      if (box.dataset.sig === sig) return;
      box.dataset.sig = sig;
      const byLane = new Map();
      for (const a of agents) { const lp = laneOf(a.key); if (!byLane.has(lp)) byLane.set(lp, []); byLane.get(lp).push(a); }
      box.innerHTML = `<div class="roster-title">${escapeHtml(L("Team", "Team"))}</div>` + [...byLane.entries()].map(([lp, list]) => {
        const meta = net.laneMeta[lp] || {};
        return (lp ? `<div class="roster-lane">${meta.issue_number ? "#" + meta.issue_number + " · " : ""}${escapeHtml(netTrunc(meta.title || "", 26))}</div>` : "")
          + list.map(a => `<button class="roster-item ${a.key === ui.selected ? "on" : ""} st-${escapeHtml(a.status)}" data-key="${escapeHtml(a.key)}" type="button">
              <img src="${escapeHtml(avatarUrl(a.role || a.key))}" alt=""><span class="roster-name">${escapeHtml(a.role || a.key)}</span><i class="roster-dot"></i></button>`).join("");
      }).join("");
      box.querySelectorAll(".roster-item").forEach(b => b.onclick = () => { selectAgent(b.dataset.key, true); playSound("select"); });
    }
    function transcriptText() {
      const n = net.nodes.get(ui.selected);
      const name = (n && n.label && n.label.textContent) || ui.selected;
      const items = [...document.querySelectorAll("#think-list li")].map(li => "- " + li.textContent.trim());
      const cmds = [...document.querySelectorAll("#cmd-list li:not(.cmd-empty)")].map(li => "- `" + li.textContent.trim().replace(/\s+/g, " ") + "`");
      return `# ${name}\n\n## ${L("Reasoning", "Denken")}\n${items.join("\n")}\n\n## ${L("Processes", "Prozesse")}\n${cmds.join("\n")}\n`;
    }
    function initDockMax() {
      document.getElementById("dock-max").onclick = ev => { ev.stopPropagation(); setDockMax(!dockMax.on); };
      document.getElementById("dock-poke").onclick = ev => {
        ev.stopPropagation();
        const a = agentsOf(ui.data || {}).find(x => x.key === ui.selected);
        if (!a) return;
        if (a.status !== "running") { toast(L(`${a.role} is not working right now`, `${a.role} arbeitet gerade nicht`), "info"); return; }
        feedbackPulse(ev.currentTarget);
        runCommand("poke", a.role, "👉 " + a.role);
      };
      document.getElementById("dock-split").onchange = ev => { dockMax.split = ev.target.value; store("orcha.split", dockMax.split); applySplit(); playSound("tap"); };
      const size = d => { dockMax.size = Math.max(13, Math.min(20, dockMax.size + d)); store("orcha.readSize", String(dockMax.size));
        document.getElementById("agent-dock").style.setProperty("--read-size", dockMax.size + "px"); playSound("tap"); };
      document.getElementById("dock-font-dn").onclick = () => size(-1);
      document.getElementById("dock-font-up").onclick = () => size(1);
      document.getElementById("dock-copy").onclick = ev => { try { navigator.clipboard.writeText(transcriptText()); } catch (_) {} feedbackPulse(ev.currentTarget); toast(L("Transcript copied", "Verlauf kopiert"), "ok"); };
      document.getElementById("dock-dl").onclick = () => {
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([transcriptText()], { type: "text/markdown" }));
        a.download = (ui.selected || "agent").replace(/[^\w-]+/g, "_") + ".md"; a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 1000);
      };
      document.addEventListener("keydown", ev => {
        if (!ui.popOpen || (ev.target && /input|select|textarea/i.test(ev.target.tagName))) return;
        if (ev.key === "f" || ev.key === "F") { ev.preventDefault(); ev.stopImmediatePropagation(); setDockMax(!dockMax.on); }
        if ((ev.key === "p" || ev.key === "P") && !ev.metaKey && !ev.ctrlKey) { ev.preventDefault(); ev.stopImmediatePropagation(); document.getElementById("dock-poke").click(); }
        if (dockMax.on && (ev.key === "ArrowDown" || ev.key === "ArrowRight")) { ev.preventDefault(); cycleAgent(1); }
        if (dockMax.on && (ev.key === "ArrowUp" || ev.key === "ArrowLeft")) { ev.preventDefault(); cycleAgent(-1); }
      }, true);
      // Esc: leave the maximised view first, then close
      document.addEventListener("keydown", ev => {
        if (ev.key === "Escape" && dockMax.on && ui.popOpen && !orcha.open) { ev.stopImmediatePropagation(); setDockMax(false); }
      }, true);
    }

    /* =====================================================================
       Documents: archive folder, newest first, authors (face + name), related docs, hover cards
       ===================================================================== */
    const DOC_ICON = { "Releases": "🏷️", "Release History": "🕰️", "Backlog Ranking": "🗂️", "Negotiation": "🤝", "Contract": "📜", "Consensus Review": "⚖️", "Pull Request Body": "📦" };
    function docAuthorsHtml(d, size) {
      const as = (d.authors || []).filter(a => a.name);
      if (!as.length) return "";
      return `<span class="doc-faces" style="--fs:${size || 22}px">${as.map(a => `<img src="${escapeHtml(avatarUrl(a.name))}" alt="" title="${escapeHtml(a.name + (a.provider ? " · " + a.provider : ""))}">`).join("")}</span>`;
    }
    function renderDocsNav(docs) {
      document.getElementById("badge-docs").textContent = String(docs.filter(d => !d.archived).length);
      const nav = document.getElementById("doc-nav");
      if (!docs.length) { nav.innerHTML = `<div class="gh-note">${escapeHtml(t("docs.none"))}</div>`; return; }
      if (!ui.selectedDoc || !docs.some(d => d.name === ui.selectedDoc)) ui.selectedDoc = (docs.find(d => !d.archived) || docs[0]).name;
      const sig = JSON.stringify(docs.map(d => [d.name, Math.floor(d.updated_at / 30), d.archived, (d.authors || []).length])) + ui.selectedDoc + lang + orcha.docFolder.archive + avatarStyleKey();
      if (nav.dataset.sig === sig) return;
      nav.dataset.sig = sig;
      const item = d => `<button class="doc-item ${d.name === ui.selectedDoc ? "active" : ""}" data-doc="${escapeHtml(d.name)}" type="button">
          <span class="doc-ic">${DOC_ICON[d.title] || "📄"}</span>
          <span class="doc-main"><span class="dt">${escapeHtml(t("doc." + d.title))}${d.issue ? ` <span class="doc-issue">#${escapeHtml(d.issue)}</span>` : ""}</span>
            <span class="dm">${escapeHtml(relTime(d.updated_at))}${(d.authors || [])[0] ? " · " + escapeHtml(d.authors[0].name) : ""}</span></span>
          ${docAuthorsHtml(d, 22)}</button>`;
      const current = docs.filter(d => !d.archived), arch = docs.filter(d => d.archived);
      nav.innerHTML = (current.length ? current.map(item).join("") : `<div class="gh-note">${escapeHtml(L("Everything is archived.", "Alles archiviert."))}</div>`)
        + (arch.length ? `<button class="doc-folder ${orcha.docFolder.archive ? "open" : ""}" type="button"><span class="chev">▸</span> 🗄️ ${escapeHtml(L("Archive", "Archiv"))} <span class="view-count">${arch.length}</span></button>
            <div class="doc-folder-body" ${orcha.docFolder.archive ? "" : "hidden"}>${arch.map(item).join("")}</div>` : "");
      const f = nav.querySelector(".doc-folder");
      if (f) f.onclick = () => { orcha.docFolder.archive = !orcha.docFolder.archive; store("orcha.archiveOpen", orcha.docFolder.archive ? "1" : "0"); nav.dataset.sig = ""; renderDocsNav(docs); playSound(orcha.docFolder.archive ? "unfold" : "fold"); };
      nav.querySelectorAll(".doc-item").forEach(btn => {
        btn.onclick = () => { ui.selectedDoc = btn.dataset.doc; ui.docLoadedAt = 0; nav.dataset.sig = ""; renderDocsNav(docs); loadDoc(docs); playSound("tap"); };
        btn.addEventListener("pointerenter", () => docHover(btn, docs.find(d => d.name === btn.dataset.doc), docs));
        btn.addEventListener("pointerleave", () => docHover(null));
      });
    }
    let docHoverT = null;
    function docHover(btn, d, docs) {
      const card = document.getElementById("doc-hover");
      clearTimeout(docHoverT);
      if (!btn || !d) { docHoverT = setTimeout(() => card.classList.remove("show"), 120); return; }
      docHoverT = setTimeout(() => {
        const related = docs.filter(x => x.issue && x.issue === d.issue && x.name !== d.name);
        const gh = (ui.data && ui.data.github) || {};
        card.innerHTML = `<div class="dh-head"><span class="dh-ic">${DOC_ICON[d.title] || "📄"}</span><div><div class="dh-title">${escapeHtml(t("doc." + d.title))}${d.issue ? " · #" + escapeHtml(d.issue) : ""}</div>
            <div class="dh-meta">${escapeHtml(new Date(d.updated_at * 1000).toLocaleString(lang === "de" ? "de-AT" : undefined))} · ${fmtK(d.size)}B${d.archived ? " · " + escapeHtml(L("archived", "archiviert")) : ""}</div></div></div>
          ${(d.authors || []).filter(a => a.name).length ? `<div class="dh-authors">${d.authors.filter(a => a.name).map(a => `<span class="dh-author"><img src="${escapeHtml(avatarUrl(a.name))}" alt=""><b>${escapeHtml(a.name)}</b>${a.provider ? `<i>${escapeHtml(a.provider)}</i>` : ""}</span>`).join("")}</div>` : ""}
          ${d.excerpt ? `<div class="dh-excerpt">${escapeHtml(d.excerpt)}</div>` : ""}
          <div class="dh-explain">${escapeHtml(docExplain(d.title))}</div>
          ${related.length || (d.issue && gh.url) ? `<div class="dh-rel">${related.map(r => `<span>${DOC_ICON[r.title] || "📄"} ${escapeHtml(t("doc." + r.title))}</span>`).join("")}${d.issue && gh.url ? `<span>🐙 ${escapeHtml(L("Issue", "Issue"))} #${escapeHtml(d.issue)}</span>` : ""}</div>` : ""}`;
        const r = btn.getBoundingClientRect();
        card.style.top = Math.min(window.innerHeight - 260, Math.max(10, r.top)) + "px";
        card.style.left = (r.right + 12) + "px";
        card.classList.add("show");
      }, 260);
    }
    function docExplain(title) {
      return ({
        "Backlog Ranking": L("The triage: every open issue ranked by value and effort, with the order the team works in.", "Die Triage: alle offenen Issues nach Nutzen und Aufwand geordnet, in Arbeitsreihenfolge."),
        "Negotiation": L("Scout and Arbiter negotiate the plan: what to change, who does it, which model, which files.", "Scout und Arbiter verhandeln den Plan: was, wer, welches Modell, welche Dateien."),
        "Contract": L("The locked work contract: subtasks, allowed paths and acceptance criteria per worker.", "Der fixierte Arbeitsvertrag: Teilaufgaben, erlaubte Pfade und Abnahmekriterien."),
        "Consensus Review": L("The final review of the combined work: APPROVED, or what has to be fixed.", "Die Abschlussprüfung der gesamten Arbeit: FREIGEGEBEN oder was zu korrigieren ist."),
        "Pull Request Body": L("What was delivered: summary, root cause, changes, verification and commits.", "Was geliefert wurde: Zusammenfassung, Ursache, Änderungen, Prüfung und Commits."),
        "Releases": L("The Release Steward's decisions: which version, why, and what changed for users.", "Die Entscheidungen des Release-Stewards: welche Version, warum und was sich für Nutzer ändert."),
        "Release History": L("The reconstructed past releases of the project (apply with /release history apply).", "Die rekonstruierten früheren Releases (übernehmen mit /release history apply)."),
      })[title] || "";
    }
    function renderDocBody() {
      const meta = ui.docMeta;
      if (!meta) return;
      document.getElementById("doc-title").innerHTML = `${DOC_ICON[meta.title] || "📄"} ${escapeHtml(t("doc." + meta.title))}${meta.issue ? ` <span class="doc-issue big">#${escapeHtml(meta.issue)}</span>` : ""}`;
      const authors = (meta.authors || []).filter(a => a.name);
      document.getElementById("doc-meta").innerHTML = (authors.length ? `<span class="doc-byline">${docAuthorsHtml(meta, 24)} ${escapeHtml(L("by", "von"))} ${authors.map(a => `<b>${escapeHtml(a.name)}</b>`).join(" & ")}</span> · ` : "")
        + `${escapeHtml(meta.name)} · ${escapeHtml(t("docs.updated", { when: relTime(meta.updated_at) }))}`;
      const rawBtn = document.getElementById("doc-raw");
      rawBtn.textContent = ui.docRaw ? t("docs.visual") : t("docs.raw");
      rawBtn.classList.toggle("on", !!ui.docRaw);
      const arch = document.getElementById("doc-archive");
      arch.textContent = meta.archived ? "📤 " + L("Unarchive", "Zurückholen") : "🗄️ " + L("Archive", "Archivieren");
      // related: the other documents of the same issue + GitHub issue / PR
      const docs = (ui.data && ui.data.documents) || [];
      const gh = (ui.data && ui.data.github) || {};
      const rel = docs.filter(x => meta.issue && x.issue === meta.issue && x.name !== meta.name)
        .sort((a, b) => a.name.localeCompare(b.name));
      const lane = Object.values(net.laneMeta || {}).find(m => String(m.issue_number) === String(meta.issue)) || {};
      const relBox = document.getElementById("doc-related");
      relBox.innerHTML = rel.map(r => `<button class="doc-rel" data-doc="${escapeHtml(r.name)}" type="button">${DOC_ICON[r.title] || "📄"} ${escapeHtml(t("doc." + r.title))}</button>`).join("")
        + (meta.issue && gh.url ? `<a class="doc-rel ext" target="_blank" rel="noopener" href="${escapeHtml(gh.url)}/issues/${escapeHtml(meta.issue)}">🐙 ${escapeHtml(L("Issue", "Issue"))} #${escapeHtml(meta.issue)} ↗</a>` : "")
        + (lane.pr_url ? `<a class="doc-rel ext" target="_blank" rel="noopener" href="${escapeHtml(lane.pr_url)}">🔀 ${escapeHtml(L("Pull request", "Pull-Request"))} ↗</a>` : "");
      relBox.hidden = !relBox.innerHTML;
      relBox.querySelectorAll("[data-doc]").forEach(b => b.onclick = () => { ui.selectedDoc = b.dataset.doc; ui.docLoadedAt = 0; document.getElementById("doc-nav").dataset.sig = ""; renderDocsNav(docs); loadDoc(docs); });
      const box = document.getElementById("doc-content");
      if (ui.docRaw) { box.innerHTML = `<pre class="doc-raw">${escapeHtml(ui.docContent)}</pre>`; return; }
      const banner = meta.title === "Consensus Review" ? verdictBanner(ui.docContent) : "";
      box.innerHTML = banner + renderMarkdown(fenceLooseJson(ui.docContent));
      // interlinks: #123 → GitHub issue, other team documents → open them here
      if (gh.url) linkifyIssues(box, gh.url);
      box.querySelectorAll("code").forEach(c => {
        const name = c.textContent.replace(/^\.agent-team\//, "");
        const d = docs.find(x => x.name === name);
        if (d) { c.classList.add("doc-link"); c.title = L("Open this document", "Dokument öffnen"); c.onclick = () => { ui.selectedDoc = d.name; ui.docLoadedAt = 0; document.getElementById("doc-nav").dataset.sig = ""; renderDocsNav(docs); loadDoc(docs); }; }
      });
    }
    function linkifyIssues(root, repoUrl) {
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, { acceptNode: n => n.parentElement.closest("a, code, pre") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT });
      const nodes = [];
      while (walker.nextNode()) if (/#\d+/.test(walker.currentNode.nodeValue)) nodes.push(walker.currentNode);
      for (const node of nodes) {
        const frag = document.createDocumentFragment();
        node.nodeValue.split(/(#\d+)/).forEach(part => {
          if (/^#\d+$/.test(part)) {
            const a = document.createElement("a");
            a.href = `${repoUrl}/issues/${part.slice(1)}`; a.target = "_blank"; a.rel = "noopener"; a.className = "issue-link"; a.textContent = part;
            frag.appendChild(a);
          } else frag.appendChild(document.createTextNode(part));
        });
        node.parentNode.replaceChild(frag, node);
      }
    }

    /* ---------- init ---------- */
    function initOrcha() {
      buildCommandCenter();
      initBriefPop();
      initTodos();
      initTerminal();
      initDockMax();
      document.getElementById("cmd-btn").onclick = () => (orcha.open ? closeCommandCenter() : openCommandCenter());
      document.addEventListener("keydown", ev => {
        if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") { ev.preventDefault(); orcha.open ? closeCommandCenter() : openCommandCenter(); }
      });
      document.getElementById("doc-archive").onclick = async () => {
        const m = ui.docMeta; if (!m) return;
        await orchaPost("/api/doc-archive", { name: m.name, state: m.archived ? "active" : "archived" });
        m.archived = !m.archived; renderDocBody(); playSound(m.archived ? "fold" : "unfold");
        toast(m.archived ? L("Moved to the archive", "Ins Archiv verschoben") : L("Back from the archive", "Aus dem Archiv geholt"), "ok");
      };
    }
    function renderOrcha(data) {
      renderCommandCenter(data);
      renderTodos(data);
      renderRoster();
    }

    applyStaticI18n();
    netInit();
    initBreakControls();
    initOrcha();
    const es = new EventSource(projQS ? `/events?${projQS}` : "/events");
    es.onmessage = ev => {
      try {
        const data = JSON.parse(ev.data);
        // The dashboard was restarted with newer code: reload to pick up the new page.
        if (data.dashboard_version && data.dashboard_version !== PAGE_VERSION) { location.reload(); return; }
        render(data);
      } catch (e) {
        console.error(e);
      }
    };
  </script>
</body>
</html>
"""


def make_handler(default_project: str):
    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send_json(self, payload: object, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            proj_dir = resolve_project_dir(default_project, qs.get("project", [None])[0])

            if parsed.path == "/":
                body = HTML_PAGE.replace("__DASHBOARD_VERSION__", DASHBOARD_VERSION).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/health":
                self._send_json({
                    "ok": True,
                    "version": DASHBOARD_VERSION,
                    "pid": os.getpid(),
                    "default_project": str(Path(default_project).resolve()),
                })
                return

            if parsed.path == "/api/state":
                self._send_json(collect_project_telemetry(proj_dir))
                return

            if parsed.path == "/api/agent":
                slot = qs.get("slot", [""])[0]
                try:
                    after = max(0, int(qs.get("after", ["0"])[0]))
                except ValueError:
                    after = 0
                self._send_json(collect_agent_events(proj_dir, slot, after))
                return

            if parsed.path == "/api/tts-status":
                self._send_json(LOCAL_TTS.status())
                return
            if parsed.path == "/api/tts":
                qs_t = parse_qs(parsed.query)
                wav = LOCAL_TTS.synth(qs_t.get("text", [""])[0], qs_t.get("voice", ["af_heart"])[0],
                                      float(qs_t.get("speed", ["1"])[0] or 1)) if LOCAL_TTS.installed() else None
                if not wav:
                    self._send_json({"error": LOCAL_TTS.state.get("error") or "not installed"}, 503)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(wav)
                return
            if parsed.path == "/orcha-tts-worker.js":
                body = TTS_WORKER_JS.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/thoughts":
                self._send_json(collect_thoughts(proj_dir, qs.get("lang", ["en"])[0]))
                return

            if parsed.path == "/api/doc":
                doc = read_document(proj_dir, qs.get("name", [""])[0])
                self._send_json(doc or {"error": "not found"}, 200 if doc else 404)
                return

            if parsed.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                try:
                    while True:
                        snap = collect_project_telemetry(proj_dir)
                        self.wfile.write(f"data: {json.dumps(snap)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                        st_name = str(((snap.get("status") or {}).get("state") or "IDLE")).upper()
                        time.sleep(1.0 if st_name == "RUNNING" else 2.5)
                except (BrokenPipeError, ConnectionResetError):
                    return

            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            # Custom header => browsers must preflight cross-site requests, which we never answer: CSRF-safe.
            routes = ("/api/break", "/api/command", "/api/todos", "/api/doc-archive", "/api/tts-install")
            if parsed.path not in routes or self.headers.get("X-ACP-Dashboard") != "1":
                self._send_json({"error": "not found"}, 404)
                return
            qs = parse_qs(parsed.query)
            proj_dir = resolve_project_dir(default_project, qs.get("project", [None])[0])
            try:
                length = min(16384, int(self.headers.get("Content-Length") or 0))
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                body = {}
            if parsed.path == "/api/tts-install":
                self._send_json({"started": LOCAL_TTS.install(), **LOCAL_TTS.status()})
                return
            if parsed.path == "/api/command":
                self._send_json(orcha_post_command(Path(proj_dir), body))
                return
            if parsed.path == "/api/todos":
                self._send_json(orcha_todos(Path(proj_dir), body))
                return
            if parsed.path == "/api/doc-archive":
                self._send_json(orcha_doc_archive(Path(proj_dir), body))
                return
            action = str(body.get("action") or "break")
            if action not in ("break", "resume_now"):
                self._send_json({"error": "unknown action"}, 400)
                return
            until = None
            if action == "break" and body.get("until"):
                until = parse_break_until(str(body["until"]))
                if until is None:
                    self._send_json({"error": "bad time", "hint": "21:00, 2h, 90m, 1h30m"}, 400)
                    return
            team_dir = Path(proj_dir) / ".agent-team"
            team_dir.mkdir(parents=True, exist_ok=True)
            tmp = team_dir / "break_request.json.tmp"
            tmp.write_text(json.dumps({"action": action, "until": until, "source": "dashboard",
                                       "requested_at": time.time()}), encoding="utf-8")
            os.replace(tmp, team_dir / "break_request.json")
            self._send_json({"ok": True, "action": action, "until": until})

    return DashboardHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Live Orcha - UI (ACP agent team dashboard)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--project",
        default=os.getcwd(),
        help="Default project directory to monitor (can also pass ?project=/path in browser)",
    )
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.project))
    server.daemon_threads = True
    print(
        f"ACP Team Dashboard {DASHBOARD_VERSION} running at http://{args.host}:{args.port} "
        f"(project: {Path(args.project).resolve()})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
