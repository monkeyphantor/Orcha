"""Orcha - UI · orcha channel

Part of the dashboard server; loaded in order into one namespace by dashboard_server.py.
"""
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
            "briefings": briefs[-20:], "todos": _read_json_list(ui / "todos.json"), "repo": repo_info(project_dir),
            "mcp": _read_json(ui / "mcp.json"),
            "extensions": _read_json(ui / "extensions.json"),
            "questions": [q for q in _read_json_list(ui / "questions.json") if q.get("answer") is None and time.time() - float(q.get("ts") or 0) < 3600]}


def orcha_answer_question(project_dir: Path, body: dict) -> dict:
    """An answer from the question card: text (or a chosen option) and optional images (base64)."""
    path = project_dir / ".agent-team" / "ui" / "questions.json"
    qs = _read_json_list(path)
    q = next((x for x in qs if x.get("id") == body.get("id")), None)
    if q is None:
        return {"ok": False, "error": "unknown question"}
    if q.get("answer") is not None:
        return {"ok": False, "error": "already answered"}
    images = []
    up = project_dir / ".agent-team" / "uploads"
    for img in (body.get("images") or [])[:3]:
        try:
            mime = str(img.get("mime") or "image/png")
            ext = {"image/jpeg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp"}.get(mime, "png")
            up.mkdir(parents=True, exist_ok=True)
            f = up / f"answer-{uuid.uuid4().hex[:6]}.{ext}"
            f.write_bytes(base64.b64decode(str(img.get("data") or "")))
            images.append(str(f))
        except (ValueError, OSError):
            continue
    answer = str(body.get("answer") or "").strip() or (q.get("recommended") if not images else "(see the attached image)")
    q.update(answer=answer[:4000], images=images, source="ui")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(qs), encoding="utf-8")
    os.replace(tmp, path)
    return {"ok": True}


_REPO_INFO: dict[str, tuple[float, dict]] = {}


def repo_info(project_dir: Path) -> dict:
    """Local repository or GitHub (same rule as Orcha - Server), cached for 20 s."""
    key = str(project_dir)
    hit = _REPO_INFO.get(key)
    if hit and time.time() - hit[0] < 20:
        return hit[1]
    cfg = _read_json(project_dir / ".agent-team" / "config.json") or {}
    try:
        p = subprocess.run(["git", "remote", "get-url", "origin"], cwd=str(project_dir), capture_output=True, text=True, timeout=5)
        url = p.stdout.strip() if p.returncode == 0 else ""
        git = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=str(project_dir), capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        url, git = "", False
    forced = str(cfg.get("repo_mode") or "auto").lower()
    other = re.search(r"gitlab|bitbucket|codeberg|gitea|forgejo|dev\.azure|visualstudio\.com|sr\.ht", url.lower())
    mode = forced if forced in ("local", "github") else ("github" if url and shutil.which("gh") and not other else "local")
    web = ""
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
    if m:
        web = "https://github.com/" + m.group(1)
    info = {"mode": mode, "remote": url, "web": web, "git": git}
    _REPO_INFO[key] = (time.time(), info)
    return info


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


ROSTER_FALLBACK = [("claude", "Claude", "claude"), ("gemini", "Gemini", "agy"), ("open_ai", "OpenAI Codex", "codex"),
                   ("opencode", "OpenCode", "opencode"), ("openrouter", "OpenRouter", "opencode"), ("local", "Local (Ollama)", "ollama"),
                   ("copilot", "GitHub Copilot", "copilot"), ("kimi", "Kimi", "kimi"), ("bedrock", "Amazon Bedrock", "claude"),
                   ("azure", "Microsoft Azure", "codex")]


def orcha_roster(project_dir: Path) -> dict:
    """The team roster for the UI panel: the server's last snapshot (ui/roster.json, written by /roster), or a
    basic list from config.json while the server has not written one yet."""
    team = project_dir / ".agent-team"
    snap = _read_json(team / "ui" / "roster.json")
    cfg = _read_json(team / "config.json") or {}
    aliases = {"codex": "open_ai", "github-copilot": "copilot", "gh-copilot": "copilot",
               "moonshot": "kimi", "kimi-cli": "kimi", "kimi-code": "kimi"}
    raw = cfg.get("active_providers")
    active: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        name = str(item).strip().lower()
        name = aliases.get(name, name)
        if name in ALL_PROVIDERS and name not in active:
            active.append(name)
    active_default = not active
    if active_default:
        active = ["gemini", "claude", "opencode", "open_ai"]
    if isinstance(snap, dict) and snap.get("providers"):
        # config.json is the truth for "on the team" (it may have changed after the snapshot)
        for p in snap["providers"]:
            p["active"] = p.get("id") in active
        snap["active"] = active
        snap["active_default"] = active_default
        snap["age"] = max(0.0, time.time() - float(snap.get("ts") or 0))
        return snap
    return {"providers": [{"id": pid, "label": label, "cli": cli, "installed": bool(shutil.which(cli)), "active": pid in active,
                           "reason": "", "models": [], "model": "", "model_key": ""} for pid, label, cli in ROSTER_FALLBACK],
            "active": active, "active_default": active_default, "disabled": cfg.get("disabled_models") or [], "age": None,
            "fallback": True}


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
            t["status"] = "done" if t["done"] else "todo"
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


