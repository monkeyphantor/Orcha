"""Orcha - Server · team roster, /github, /memory registration

Part of the Orcha server (loaded in order into one namespace by acp_team_server.py).
"""

# --- Roster panel (Orcha UI): providers + models, selectable without the interactive /recruit and /dismiss ----------

PROVIDER_INFO = {
    "claude": ("Claude", "claude", "Anthropic Claude Code CLI"),
    "gemini": ("Gemini", "agy", "Google Gemini / Antigravity CLI"),
    "open_ai": ("OpenAI Codex", "codex", "OpenAI Codex CLI"),
    "opencode": ("OpenCode", "opencode", "OpenCode (e.g. your OpenCode Go plan)"),
    "openrouter": ("OpenRouter", "opencode", "Free :free models through OpenCode"),
    "local": ("Local (Ollama)", "ollama", "A model on this Mac, small tasks only"),
    "copilot": ("GitHub Copilot", "copilot", "GitHub Copilot CLI · counts premium requests"),
    "kimi": ("Kimi", "kimi", "Moonshot Kimi CLI (Kimi K2)"),
    "bedrock": ("Amazon Bedrock", "claude", "Claude Code running on your AWS account (credits)"),
    "azure": ("Microsoft Azure", "codex", "Codex CLI on your Azure OpenAI deployments"),
}
ROSTER_MODEL_KEYS = {"opencode": "opencode_model", "openrouter": "openrouter_model", "local": "local_model",
                     "copilot": "copilot_model", "kimi": "kimi_model", "claude": "claude_model", "open_ai": "codex_model",
                     "gemini": "gemini_model", "bedrock": "bedrock_model", "azure": "azure_model"}
_ROSTER_LOCK = threading.Lock()


def roster_path(cwd: str) -> Path:
    return ui_dir(cwd) / "roster.json"


def roster_snapshot(cwd: str, refresh: bool = False) -> dict:
    """Every provider the team could use: installed?, active?, usable? and its model choices. Written to
    `.agent-team/ui/roster.json` for the dashboard. Model lists are cached there (refresh re-reads them)."""
    cfg = load_team_config(cwd)
    active = _normalize_providers(cfg.get("active_providers"))
    off = disabled_models(cwd)
    try:
        old = json.loads(roster_path(cwd).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    old_models = {p.get("id"): p.get("models") or [] for p in old.get("providers") or [] if isinstance(p, dict)}
    providers = []
    for pid in ALL_PROVIDERS:
        label, cli, desc = PROVIDER_INFO.get(pid, (pid, pid, ""))
        path = ollama_exe() if pid == "local" else which(cli)
        reason = "" if path else f"`{cli}` not found on PATH"
        models = [{"id": m["id"], "tier": m.get("tier", "")} for m in old_models.get(pid, []) if isinstance(m, dict) and m.get("id")]
        if path and (refresh or not models):
            try:
                if pid == "opencode":
                    raw = get_dynamic_opencode_models(cwd, True, refresh=refresh, include_disabled=True)["models"]
                    models = [{"id": m["id"], "tier": m.get("tier_hint", "")} for m in raw]
                elif pid == "openrouter" and openrouter_api_key():
                    models = [{"id": "openrouter/" + m["id"], "tier": "free"} for m in openrouter_free_models(cwd, refresh=refresh)[:40]]
                elif pid == "local":
                    models = [{"id": m, "tier": "local"} for m in local_installed_models()]
                elif pid == "copilot":
                    models = [{"id": m, "tier": f"×{copilot_premium_multiplier(m):g}"} for m in copilot_models(refresh)]
                elif pid == "kimi":
                    models = [{"id": m, "tier": "default" if m == kimi_models()[1] else ""} for m in kimi_models()[0]]
                elif pid == "claude":
                    models = [{"id": m, "tier": "alias"} for m in CLAUDE_MODELS]
                elif pid == "open_ai":
                    models = [{"id": m, "tier": ""} for m in codex_models()]
                elif pid == "bedrock":
                    models = [{"id": m, "tier": bedrock_region(cwd)} for m in bedrock_models(cwd, refresh)]
                elif pid == "azure":
                    models = [{"id": str(d), "tier": "deployment"} for d in load_team_config(cwd).get("azure_deployments") or []]
            except Exception as exc:  # noqa: BLE001
                log(f"roster models {pid}: {exc}")
        if pid == "openrouter" and path and not openrouter_api_key():
            reason = "no OpenRouter key yet (OPENROUTER_API_KEY or /connect in OpenCode)"
        if pid == "bedrock" and path and not aws_credentials_present(cwd):
            reason = "no AWS credentials yet (aws configure, or /setup bedrock <region>)"
        if pid == "azure" and path and not load_team_config(cwd).get("azure_endpoint"):
            reason = "not configured: /setup azure <endpoint> <key> <deployments>"
        if pid == "local" and path and not local_model(cwd):
            reason = "pick a local model below (or run /setup local)"
        key = ROSTER_MODEL_KEYS.get(pid, "")
        cur = str(cfg.get(key) or "") if key else ""
        if pid == "openrouter" and cur and not cur.startswith("openrouter/"):
            cur = "openrouter/" + cur
        providers.append({
            "id": pid, "label": label, "cli": cli, "desc": desc, "path": path or "", "installed": bool(path),
            "active": pid in active, "reason": reason, "model_key": key, "model": cur,
            "models": [{**m, "on": m["id"] not in off} for m in models],
        })
    snap = {"providers": providers, "active": active, "disabled": sorted(off), "ts": time.time()}
    try:
        rp = roster_path(cwd)
        rp.parent.mkdir(parents=True, exist_ok=True)
        tmp = rp.with_suffix(".tmp")
        tmp.write_text(json.dumps(snap, indent=1), encoding="utf-8")
        os.replace(tmp, rp)
    except OSError:
        pass
    return snap


def apply_roster(cwd: str, change: dict) -> list[str]:
    """Applies a roster change from the UI: {"provider": "id", "on": bool}, {"active": [...]},
    {"models": {"opencode_model": "x"}} ("" = automatic), {"disabled": [...]} or {"toggle_model": "id"}.
    Returns notes; at least one provider always stays active."""
    notes: list[str] = []
    with _ROSTER_LOCK:
        cfg = load_team_config(cwd)
        if "provider" in change and isinstance(change.get("on"), bool):
            ids = [p for p in _normalize_providers([change["provider"]]) if p in ALL_PROVIDERS]
            if not ids:
                notes.append("Unknown provider; nothing changed.")
            else:
                pid, old = ids[0], _normalize_providers(cfg.get("active_providers"))
                if change["on"] and pid not in old:
                    cfg["active_providers"] = old + [pid]
                    cfg["providers_recruited"] = True
                    notes.append(f"🤝 Recruited **{pid}**")
                elif not change["on"] and pid in old:
                    if len(old) <= 1:
                        notes.append("At least one provider must stay on the team; nothing changed.")
                    else:
                        cfg["active_providers"] = [p for p in old if p != pid]
                        cfg["providers_recruited"] = True
                        notes.append(f"👋 Dismissed **{pid}**")
        if isinstance(change.get("active"), list):
            new = [p for p in _normalize_providers(change["active"]) if p in ALL_PROVIDERS]
            if not new:
                notes.append("At least one provider must stay on the team; nothing changed.")
            else:
                old = _normalize_providers(cfg.get("active_providers"))
                cfg["active_providers"] = new
                cfg["providers_recruited"] = True
                notes += [f"🤝 Recruited **{p}**" for p in new if p not in old]
                notes += [f"👋 Dismissed **{p}**" for p in old if p not in new]
        if isinstance(change.get("models"), dict):
            for key, val in change["models"].items():
                if key not in ROSTER_MODEL_KEYS.values():
                    continue
                if val:
                    cfg[key] = str(val).removeprefix("openrouter/") if key == "openrouter_model" else str(val)
                    notes.append(f"🎯 {key.replace('_model', '')}: `{cfg[key]}`")
                else:
                    cfg.pop(key, None)
                    notes.append(f"🎯 {key.replace('_model', '')}: automatic choice")
        off = {str(x) for x in (cfg.get("disabled_models") or [])}
        if isinstance(change.get("disabled"), list):
            off = {str(x) for x in change["disabled"] if str(x).strip()}
        if change.get("toggle_model"):
            mid = str(change["toggle_model"])
            if mid in off:
                off.discard(mid)
                notes.append(f"✅ `{mid}` may be used again")
            else:
                off.add(mid)
                notes.append(f"🚫 `{mid}` will not be used")
        cfg["disabled_models"] = sorted(off)
        save_team_config(cwd, cfg)
    return notes


def cmd_roster(ctx: TurnContext) -> None:
    """/roster — the team's providers and models (the Orcha UI panel uses it). `/roster refresh` re-reads the
    model lists; `/roster set {json}` applies a change (see apply_roster)."""
    arg = (ctx.raw_prompt or "").strip()
    arg = re.sub(r"^/roster\b", "", arg).strip()
    m = re.match(r"^set\s+(\{.*\})\s*$", arg, re.S)
    if m:
        try:
            change = json.loads(m.group(1))
        except ValueError as exc:
            send_chunk(ctx.session_id, f"Invalid roster change: `{exc}`\n")
            return
        notes = apply_roster(ctx.cwd, change)
        snap = roster_snapshot(ctx.cwd)
        send_chunk(ctx.session_id, "### 👥 Team roster updated\n" + "".join(f"- {n}\n" for n in notes or ["No change."])
                   + f"- On the team: {', '.join(snap['active'])}\n")
        return
    snap = roster_snapshot(ctx.cwd, refresh=arg.lower().startswith("refresh"))
    lines = ["### 👥 Team roster\n"]
    for p in snap["providers"]:
        mark = "🟢" if p["active"] and p["installed"] and not p["reason"] else ("🟡" if p["active"] else "⚪")
        extra = f" · model `{p['model']}`" if p["model"] else ""
        n_on = sum(1 for x in p["models"] if x["on"])
        extra += f" · {n_on}/{len(p['models'])} models enabled" if p["models"] else ""
        lines.append(f"- {mark} **{p['label']}** ({'on the team' if p['active'] else 'not on the team'}){extra}"
                     + (f" — {p['reason']}" if p["reason"] else "") + "\n")
    send_chunk(ctx.session_id, "".join(lines))


UTILITY_COMMANDS["roster"] = cmd_roster


def github_connect(cwd: str, name: str | None = None, public: bool = False, say: Callable[[str], None] | None = None) -> list[str]:
    """Puts a local repository on GitHub: links an existing repository (`owner/name` that exists) or creates a new
    one (private by default), pushes the branches and tags, then pushes the local todo record as issues."""
    say = say or (lambda _s: None)
    notes = ensure_git_repo(cwd)
    url = git_remote_url(cwd)
    if url:
        if "github" not in url.lower():
            return notes + [f"⚠️ This repository already has a remote that is not on GitHub (`{url}`); nothing changed."]
        notes.append(f"✅ Already connected to GitHub: `{url}`")
    else:
        if not which("gh"):
            return notes + ["❌ The GitHub CLI `gh` is not installed (`brew install gh`, then `gh auth login`)."]
        if run_raw(["gh", "auth", "status"], cwd=cwd, timeout=20)[0] != 0:
            return notes + ["❌ The GitHub CLI is not logged in — run `gh auth login` in a terminal, then try again."]
        target = (name or Path(cwd).resolve().name).strip()
        exists = "/" in target and run_raw(["gh", "repo", "view", target, "--json", "url"], cwd=cwd, timeout=30)[0] == 0
        if exists:
            say(f"- Linking the existing repository `{target}`…\n")
            _, js, _ = run_raw(["gh", "repo", "view", target, "--json", "url,sshUrl", "--jq", ".url"], cwd=cwd, timeout=30)
            run_raw(["git", "remote", "add", "origin", js.strip() + ".git"], cwd=cwd, timeout=15)
            base = default_branch_name(cwd) or "main"
            code, out, err = run_raw(["git", "push", "-u", "origin", base], cwd=cwd, timeout=300)
            if code != 0:
                notes.append(f"⚠️ Linked `{target}`, but pushing `{base}` failed: {_one_line(err or out, 160)} "
                             "(does the remote already have other history? merge it yourself, then run `/work`).")
            else:
                notes.append(f"🔗 Linked **{target}** and pushed `{base}`")
        else:
            say(f"- Creating a {'public' if public else 'private'} GitHub repository `{target}`…\n")
            code, out, err = run_raw(["gh", "repo", "create", target, "--public" if public else "--private",
                                      "--source", ".", "--remote", "origin", "--push"], cwd=cwd, timeout=300)
            if code != 0:
                return notes + [f"❌ Creating the GitHub repository failed: {_one_line(err or out, 200)}"]
            notes.append(f"🐙 Created **{'public' if public else 'private'}** GitHub repository: {out.strip().splitlines()[-1] if out.strip() else target}")
        run_raw(["git", "push", "origin", "--tags"], cwd=cwd, timeout=300)
    _REPO_MODE_CACHE.pop(str(Path(cwd).resolve()), None)
    if repo_mode(cwd, fresh=True) != "github":
        return notes + ["⚠️ Still treated as a local repository (check `repo_mode` in .agent-team/config.json)."]
    say("- Pushing the local todo record as issues…\n")
    pushed = push_todo_record(cwd, load_team_config(cwd))
    notes += pushed or ["📝 No local todos to push."]
    try:
        _atomic_write_json(Path(cwd).resolve() / ".agent-team" / "repo_mode.json",
                           {"mode": "github", "at": time.time(), "remote": git_remote_url(cwd)})
    except OSError:
        pass
    return notes


def cmd_github(ctx: "TurnContext") -> None:
    """/github — where this repository lives. `/github connect [owner/name] [--public]` puts a local repository on
    GitHub (and pushes the todo record); `/github push-todos` pushes todos that have no issue yet."""
    words = (ctx.clean_prompt or "").split()
    sub = words[0].lower() if words else "status"
    say = lambda s: send_chunk(ctx.session_id, s)  # noqa: E731
    if sub == "connect":
        rest = [w for w in words[1:] if not w.startswith("--")]
        say("### 🐙 Connect GitHub\n")
        notes = github_connect(ctx.cwd, rest[0] if rest else None, public="--public" in words, say=say)
        _finish_turn(ctx, "/github connect", "\n".join(f"- {n}" for n in notes), project_status=False)
        return
    if sub == "init":
        notes = ensure_git_repo(ctx.cwd)
        _finish_turn(ctx, "/github init", "\n".join(f"- {n}" for n in notes) or "- ✅ Already a git repository.", project_status=False)
        return
    if sub in ("push-todos", "push"):
        if is_local_repo(ctx.cwd):
            _finish_turn(ctx, "/github push-todos", "- 🏠 This repository is local; `/github connect` first.", project_status=False)
            return
        notes = push_todo_record(ctx.cwd, load_team_config(ctx.cwd))
        _finish_turn(ctx, "/github push-todos", "\n".join(f"- {n}" for n in notes) or "- Nothing to push.", project_status=False)
        return
    mode = repo_mode(ctx.cwd, fresh=True)
    todos = _load_todo_list(ctx.cwd)
    counts: dict[str, int] = {}
    for t in todos:
        if not t.get("local"):
            counts[todo_status(t)] = counts.get(todo_status(t), 0) + 1
    lines = [f"- Mode: **{'GitHub' if mode == 'github' else 'local repository'}**"
             + (f" · `{git_remote_url(ctx.cwd)}`" if git_remote_url(ctx.cwd) else " (no remote)"),
             "- Todo record: " + (", ".join(f"{n} {s}" for s, n in counts.items()) or "empty")]
    if mode == "local":
        lines.append("- `/github connect` creates a private GitHub repository (or `/github connect owner/name` links an "
                     "existing one) and pushes the todo record as issues.")
    _finish_turn(ctx, "/github", "\n".join(lines), project_status=False)


UTILITY_COMMANDS["github"] = cmd_github
UTILITY_COMMANDS["memory"] = cmd_memory


