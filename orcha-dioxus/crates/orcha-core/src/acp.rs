use std::collections::{BTreeMap, HashMap};
use std::io::{self, BufRead, BufReader, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};

use serde_json::{json, Value};
use uuid::Uuid;

use crate::endpoints::{normalize_providers, thinking_guidance, Provider, ThinkingLevel};
use crate::models::{
    AcpPermissionOption, BreakAction, JsonRpcError, JsonRpcId, JsonRpcResponse, SlashCommandInput,
    SlashCommandSpec, TeamConfig, STATE_IDLE, STATE_ON_BREAK,
};
use crate::state::{
    append_session_prompt, append_session_status, fmt_clock, load_checkpoint, load_session_record,
    load_status, load_team_config, parse_break_until, reconcile_stale_state, remaining_issues,
    save_session_record, save_team_config, write_break_request, BreakControl,
};

pub const SERVER_TITLE: &str = "Orcha ACP Team Server";
pub const SERVER_VERSION: &str = env!("CARGO_PKG_VERSION");

#[derive(Debug, Clone)]
pub struct TurnContext {
    pub session_id: String,
    pub cwd: PathBuf,
    pub raw_prompt: String,
    pub clean_prompt: String,
    pub zed_context: String,
    pub cmd_name: Option<String>,
    pub thinking_level: ThinkingLevel,
    pub cfg: TeamConfig,
}

pub fn slash_commands() -> Vec<SlashCommandSpec> {
    let cmd = |name: &str, desc: &str, hint: Option<&str>| SlashCommandSpec {
        name: name.to_string(),
        description: desc.to_string(),
        input: hint.map(|h| SlashCommandInput {
            hint: h.to_string(),
        }),
    };
    vec![
        cmd(
            "work",
            "Work on the backlog, easiest first, round after round",
            Some("(whole backlog) | quick-wins | cluster | deep-dive | all-issues | resume"),
        ),
        cmd(
            "status",
            "Show current Orcha team status, active providers, and checkpoint summary",
            None,
        ),
        cmd(
            "break",
            "Team takes a break after the current step (everything saved)",
            None,
        ),
        cmd(
            "break-and-wait",
            "Break after the current step, then resume at a time or after a duration",
            Some("21:00 | 2h | 90m | 1h30m"),
        ),
        cmd(
            "resume",
            "Continue the last interrupted, cancelled, or paused run",
            Some("low | medium | high"),
        ),
        cmd(
            "recruit",
            "Recruit an AI provider (open_ai/codex, gemini, claude, opencode, openrouter, local)",
            Some("<provider>"),
        ),
        cmd(
            "dismiss",
            "Dismiss an AI provider from the active team roster",
            Some("<provider>"),
        ),
        cmd(
            "thinking-low",
            "Set thinking level to Low (fast, concise reasoning)",
            None,
        ),
        cmd(
            "thinking-medium",
            "Set thinking level to Medium (balanced reasoning)",
            None,
        ),
        cmd(
            "thinking-high",
            "Set thinking level to High (deep analysis and verification)",
            None,
        ),
        cmd(
            "quota-guard",
            "Configure usage guard threshold (on | off | percentage)",
            Some("on | off | 80"),
        ),
        cmd(
            "autopush",
            "Toggle direct push to default branch instead of opening draft PRs",
            Some("on | off"),
        ),
        cmd(
            "doctor",
            "Verify CLI paths, git/gh availability, and workspace configuration",
            None,
        ),
        cmd("help", "List available Orcha slash commands", None),
    ]
}

/// Parses an optional leading `/command` and thinking level override from a user prompt.
pub fn parse_command_and_thinking(
    prompt: &str,
    default_level: &str,
) -> (Option<String>, String, ThinkingLevel) {
    let trimmed = prompt.trim();
    let mut level = ThinkingLevel::parse(default_level);

    if let Some(rest) = trimmed.strip_prefix('/') {
        let mut parts = rest.splitn(2, char::is_whitespace);
        let raw_cmd = parts.next().unwrap_or("").trim().to_lowercase();
        let arg = parts.next().unwrap_or("").trim().to_string();
        if raw_cmd == "thinking-low" {
            level = ThinkingLevel::Low;
        } else if raw_cmd == "thinking-medium" {
            level = ThinkingLevel::Medium;
        } else if raw_cmd == "thinking-high" {
            level = ThinkingLevel::High;
        }
        return (
            if raw_cmd.is_empty() {
                None
            } else {
                Some(raw_cmd)
            },
            arg,
            level,
        );
    }

    (None, trimmed.to_string(), level)
}

/// Extracts plain prompt text and embedded context blocks from an ACP `session/prompt` array.
pub fn extract_prompt_blocks(prompt_val: &Value) -> (String, String) {
    let mut text_parts = Vec::new();
    let mut ctx_parts = Vec::new();

    if let Some(arr) = prompt_val.as_array() {
        for block in arr {
            let Some(obj) = block.as_object() else {
                continue;
            };
            let btype = obj.get("type").and_then(Value::as_str).unwrap_or("");
            match btype {
                "text" => {
                    if let Some(t) = obj.get("text").and_then(Value::as_str) {
                        text_parts.push(t.to_string());
                    }
                }
                "resource" | "resource_link" => {
                    if let Some(t) = block
                        .pointer("/resource/text")
                        .or_else(|| obj.get("text"))
                        .and_then(Value::as_str)
                    {
                        ctx_parts.push(t.to_string());
                    }
                }
                _ => {}
            }
        }
    } else if let Some(s) = prompt_val.as_str() {
        text_parts.push(s.to_string());
    }

    (
        text_parts.join("\n").trim().to_string(),
        ctx_parts.join("\n\n"),
    )
}

/// Builds a JSON-RPC `session/request_permission` payload.
pub fn build_permission_request(
    req_id: i64,
    session_id: &str,
    title: &str,
    options: &[AcpPermissionOption],
) -> Value {
    json!({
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
        }
    })
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PermissionOutcome {
    Selected(String),
    Cancelled,
}

/// Parses an ACP `session/request_permission` response into a `PermissionOutcome`.
pub fn parse_permission_response(msg: &Value, default_option_id: &str) -> PermissionOutcome {
    let result = msg.get("result").unwrap_or(&Value::Null);
    if let Some(outcome) = result.get("outcome") {
        if let Some(obj) = outcome.as_object() {
            if obj.get("outcome").and_then(Value::as_str) == Some("cancelled") {
                return PermissionOutcome::Cancelled;
            }
            if let Some(opt_id) = obj.get("optionId").and_then(Value::as_str) {
                if !opt_id.is_empty() {
                    return PermissionOutcome::Selected(opt_id.to_string());
                }
            }
        } else if let Some(s) = outcome.as_str() {
            if !s.is_empty() {
                return PermissionOutcome::Selected(s.to_string());
            }
        }
    }
    if let Some(sel) = result
        .get("selectedOptionId")
        .or_else(|| result.get("optionId"))
        .and_then(Value::as_str)
    {
        if !sel.is_empty() {
            return PermissionOutcome::Selected(sel.to_string());
        }
    }
    PermissionOutcome::Selected(default_option_id.to_string())
}

pub struct AcpServer {
    sessions: HashMap<String, PathBuf>,
    break_ctrl: BreakControl,
    cancelled: AtomicBool,
    next_req_id: AtomicI64,
    pending_responses: HashMap<i64, Value>,
}

impl Default for AcpServer {
    fn default() -> Self {
        Self::new()
    }
}

impl AcpServer {
    pub fn new() -> Self {
        Self {
            sessions: HashMap::new(),
            break_ctrl: BreakControl::new(),
            cancelled: AtomicBool::new(false),
            next_req_id: AtomicI64::new(10_000),
            pending_responses: HashMap::new(),
        }
    }

    pub fn alloc_req_id(&self) -> i64 {
        self.next_req_id.fetch_add(1, Ordering::Relaxed)
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::Relaxed)
    }

    pub fn serve_stdio(&mut self) -> io::Result<()> {
        let stdin = io::stdin();
        let stdout = io::stdout();
        let reader = BufReader::new(stdin.lock());
        let mut writer = stdout.lock();
        self.serve_io(reader, &mut writer)
    }

    pub fn serve_io<R: BufRead, W: Write>(&mut self, reader: R, writer: &mut W) -> io::Result<()> {
        for line_res in reader.lines() {
            let line = line_res?;
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            let Ok(msg) = serde_json::from_str::<Value>(trimmed) else {
                continue;
            };
            if !msg.is_object() {
                continue;
            }
            self.handle_message(&msg, writer)?;
        }
        Ok(())
    }

    pub fn handle_message<W: Write>(&mut self, msg: &Value, writer: &mut W) -> io::Result<()> {
        let has_id = msg.get("id").is_some();
        let method = msg.get("method").and_then(Value::as_str);

        if has_id && method.is_none() {
            if let Some(id_num) = msg.get("id").and_then(Value::as_i64) {
                self.pending_responses.insert(id_num, msg.clone());
            }
            return Ok(());
        }

        let Some(method_name) = method else {
            return Ok(());
        };
        let req_id = msg
            .get("id")
            .and_then(|v| serde_json::from_value::<JsonRpcId>(v.clone()).ok());

        match method_name {
            "initialize" => self.on_initialize(req_id, writer),
            "session/new" => self.on_session_new(req_id, msg.get("params"), writer),
            "session/load" => self.on_session_load(req_id, msg.get("params"), writer),
            "session/prompt" => self.on_session_prompt(req_id, msg.get("params"), writer),
            "session/cancel" => {
                self.cancelled.store(true, Ordering::Relaxed);
                Ok(())
            }
            other => {
                if let Some(id) = req_id {
                    self.send_error(id, -32601, &format!("Method not found: {other}"), writer)?;
                }
                Ok(())
            }
        }
    }

    fn send_json<W: Write>(&self, payload: &Value, writer: &mut W) -> io::Result<()> {
        let line = serde_json::to_string(payload)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        writeln!(writer, "{line}")?;
        writer.flush()
    }

    fn send_result<W: Write>(
        &self,
        id: Option<JsonRpcId>,
        result: Value,
        writer: &mut W,
    ) -> io::Result<()> {
        let Some(id) = id else {
            return Ok(());
        };
        let resp = JsonRpcResponse {
            jsonrpc: "2.0".to_string(),
            id,
            result: Some(result),
            error: None,
        };
        let val = serde_json::to_value(resp)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        self.send_json(&val, writer)
    }

    fn send_error<W: Write>(
        &self,
        id: JsonRpcId,
        code: i32,
        message: &str,
        writer: &mut W,
    ) -> io::Result<()> {
        let resp = JsonRpcResponse {
            jsonrpc: "2.0".to_string(),
            id,
            result: None,
            error: Some(JsonRpcError {
                code,
                message: message.to_string(),
            }),
        };
        let val = serde_json::to_value(resp)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        self.send_json(&val, writer)
    }

    fn send_update<W: Write>(
        &self,
        session_id: &str,
        kind: &str,
        text: &str,
        writer: &mut W,
    ) -> io::Result<()> {
        if session_id.starts_with("ui-") {
            return Ok(());
        }
        self.send_json(
            &json!({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": kind,
                        "content": { "type": "text", "text": text },
                    }
                }
            }),
            writer,
        )
    }

    fn send_chunk<W: Write>(&self, session_id: &str, text: &str, writer: &mut W) -> io::Result<()> {
        self.send_update(session_id, "agent_message_chunk", text, writer)
    }

    fn send_available_commands<W: Write>(
        &self,
        session_id: &str,
        writer: &mut W,
    ) -> io::Result<()> {
        if session_id.starts_with("ui-") {
            return Ok(());
        }
        self.send_json(
            &json!({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "available_commands_update",
                        "availableCommands": slash_commands(),
                    }
                }
            }),
            writer,
        )
    }

    fn on_initialize<W: Write>(&self, id: Option<JsonRpcId>, writer: &mut W) -> io::Result<()> {
        self.send_result(
            id,
            json!({
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": true,
                    "promptCapabilities": { "embeddedContext": true },
                },
                "authMethods": [],
                "agentInfo": {
                    "name": "orcha",
                    "title": SERVER_TITLE,
                    "version": SERVER_VERSION,
                },
            }),
            writer,
        )
    }

    fn on_session_new<W: Write>(
        &mut self,
        id: Option<JsonRpcId>,
        params: Option<&Value>,
        writer: &mut W,
    ) -> io::Result<()> {
        let sid = Uuid::new_v4().to_string();
        let cwd = params
            .and_then(|p| p.get("cwd"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

        self.sessions.insert(sid.clone(), cwd.clone());
        let mut rec = load_session_record(&cwd, &sid);
        let _ = save_session_record(&cwd, &sid, &mut rec);
        let _ = reconcile_stale_state(&cwd, None);

        self.send_result(id, json!({ "sessionId": sid }), writer)?;
        self.send_available_commands(&sid, writer)?;
        self.send_chunk(
            &sid,
            &format!("**{SERVER_TITLE}** ready for `{}`.\n", cwd.display()),
            writer,
        )
    }

    fn on_session_load<W: Write>(
        &mut self,
        id: Option<JsonRpcId>,
        params: Option<&Value>,
        writer: &mut W,
    ) -> io::Result<()> {
        let sid = params
            .and_then(|p| p.get("sessionId"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(ToString::to_string)
            .unwrap_or_else(|| Uuid::new_v4().to_string());
        let cwd = params
            .and_then(|p| p.get("cwd"))
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .or_else(|| self.sessions.get(&sid).cloned())
            .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

        self.sessions.insert(sid.clone(), cwd.clone());
        let _ = reconcile_stale_state(&cwd, Some(&sid));
        let mut rec = load_session_record(&cwd, &sid);
        let _ = save_session_record(&cwd, &sid, &mut rec);

        // Replay recent prompts before answering session/load (per ACP spec).
        let start = rec.prompts.len().saturating_sub(20);
        for entry in &rec.prompts[start..] {
            self.send_update(&sid, "user_message_chunk", &entry.prompt, writer)?;
        }
        self.send_chunk(
            &sid,
            &format!("\n---\n**Session restored** (`{sid}`)\n"),
            writer,
        )?;

        self.send_result(id, json!({}), writer)?;
        self.send_available_commands(&sid, writer)
    }

    fn on_session_prompt<W: Write>(
        &mut self,
        id: Option<JsonRpcId>,
        params: Option<&Value>,
        writer: &mut W,
    ) -> io::Result<()> {
        self.cancelled.store(false, Ordering::Relaxed);
        let sid = params
            .and_then(|p| p.get("sessionId"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let cwd = self
            .sessions
            .get(&sid)
            .cloned()
            .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
        self.sessions
            .entry(sid.clone())
            .or_insert_with(|| cwd.clone());

        let prompt_val = params.and_then(|p| p.get("prompt")).unwrap_or(&Value::Null);
        let (raw_prompt, zed_context) = extract_prompt_blocks(prompt_val);
        let cfg = load_team_config(&cwd);
        let (cmd_name, clean_prompt, thinking_level) =
            parse_command_and_thinking(&raw_prompt, &cfg.thinking_level);

        let mut ctx = TurnContext {
            session_id: sid.clone(),
            cwd: cwd.clone(),
            raw_prompt: raw_prompt.clone(),
            clean_prompt,
            zed_context,
            cmd_name: cmd_name.clone(),
            thinking_level,
            cfg,
        };

        let _ = append_session_prompt(
            &cwd,
            &sid,
            &raw_prompt,
            &ctx.zed_context,
            ctx.thinking_level.as_str(),
            cmd_name.as_deref(),
        );

        let reply = self.dispatch_command(&mut ctx);
        self.send_chunk(&sid, &reply, writer)?;

        let mut details = BTreeMap::new();
        details.insert(
            "command".to_string(),
            Value::String(cmd_name.unwrap_or_else(|| "default".to_string())),
        );
        let _ = append_session_status(&cwd, &sid, STATE_IDLE, details);

        self.send_result(id, json!({ "stopReason": "end_turn" }), writer)
    }

    fn dispatch_command(&mut self, ctx: &mut TurnContext) -> String {
        match ctx.cmd_name.as_deref() {
            Some("help") => {
                let mut lines = vec!["### Orcha Commands".to_string()];
                for spec in slash_commands() {
                    lines.push(format!("- `/{}` — {}", spec.name, spec.description));
                }
                lines.join("\n") + "\n"
            }
            Some("status") => {
                let status = load_status(&ctx.cwd);
                let cp = load_checkpoint(&ctx.cwd);
                let rem = cp.as_ref().map(|c| remaining_issues(c).len()).unwrap_or(0);
                format!(
                    "### Orcha Status\n- **State:** `{}` (phase: `{}`)\n- **Thinking level:** `{}`\n- **Active providers:** {}\n- **Remaining checkpoint issues:** {}\n",
                    status.state,
                    status.phase,
                    ctx.cfg.thinking_level,
                    if ctx.cfg.active_providers.is_empty() {
                        "none".to_string()
                    } else {
                        ctx.cfg.active_providers.join(", ")
                    },
                    rem
                )
            }
            Some("thinking-low" | "thinking-medium" | "thinking-high") => {
                ctx.cfg.thinking_level = ctx.thinking_level.as_str().to_string();
                let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                format!(
                    "Thinking level set to **{}**.\n\n> {}\n",
                    ctx.thinking_level.as_str(),
                    thinking_guidance(ctx.thinking_level.as_str())
                )
            }
            Some("break") => {
                self.break_ctrl.request(None, "zed", true);
                let _ = write_break_request(&ctx.cwd, BreakAction::Break, None, "zed", true);
                "### ☕ Break requested\nTeam will pause cleanly. Use `/resume` to continue.\n"
                    .to_string()
            }
            Some("break-and-wait") => match parse_break_until(&ctx.clean_prompt) {
                Some(until) => {
                    self.break_ctrl.request(Some(until), "zed", true);
                    let _ =
                        write_break_request(&ctx.cwd, BreakAction::Break, Some(until), "zed", true);
                    format!(
                        "### ☕ Break requested\nTeam will pause and resume at **{}**.\n",
                        fmt_clock(Some(until))
                    )
                }
                None => "Could not parse break time. Examples: `21:00`, `2h`, `90m`, `1h30m`.\n"
                    .to_string(),
            },
            Some("resume") => {
                self.break_ctrl.clear();
                let _ = write_break_request(&ctx.cwd, BreakAction::ResumeNow, None, "zed", true);
                let cp = load_checkpoint(&ctx.cwd);
                match cp {
                    Some(c) if c.state == STATE_ON_BREAK || !remaining_issues(&c).is_empty() => {
                        format!(
                            "Resuming checkpoint ({} remaining issue(s)).\n",
                            remaining_issues(&c).len()
                        )
                    }
                    _ => "No paused checkpoint found; ready for new work.\n".to_string(),
                }
            }
            Some("recruit") => {
                let Some(p) = Provider::parse(&ctx.clean_prompt) else {
                    return "Unknown provider. Valid providers: `gemini`, `claude`, `opencode`, `open_ai`/`codex`, `openrouter`, `local`.\n".to_string();
                };
                let name = p.as_str().to_string();
                if !ctx.cfg.active_providers.contains(&name) {
                    ctx.cfg.active_providers.push(name.clone());
                }
                ctx.cfg.active_providers = normalize_providers(&ctx.cfg.active_providers);
                ctx.cfg.providers_recruited = true;
                let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                format!(
                    "Recruited **`{name}`**. Active roster: `{}`.\n",
                    ctx.cfg.active_providers.join(", ")
                )
            }
            Some("dismiss") => {
                let Some(p) = Provider::parse(&ctx.clean_prompt) else {
                    return "Unknown provider to dismiss.\n".to_string();
                };
                let name = p.as_str();
                ctx.cfg.active_providers.retain(|item| item != name);
                let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                format!(
                    "Dismissed **`{name}`**. Active roster: `{}`.\n",
                    ctx.cfg.active_providers.join(", ")
                )
            }
            Some("autopush") => {
                let arg = ctx.clean_prompt.trim().to_lowercase();
                match arg.as_str() {
                    "on" | "true" | "1" => {
                        ctx.cfg.autopush = Some(true);
                        let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                        "Autopush enabled.\n".to_string()
                    }
                    "off" | "false" | "0" => {
                        ctx.cfg.autopush = Some(false);
                        let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                        "Autopush disabled.\n".to_string()
                    }
                    _ => format!(
                        "Autopush is currently **{}**. Usage: `/autopush on|off`.\n",
                        if ctx.cfg.autopush.unwrap_or(false) {
                            "on"
                        } else {
                            "off"
                        }
                    ),
                }
            }
            Some("quota-guard") => {
                let arg = ctx.clean_prompt.trim().to_lowercase();
                if arg == "off" {
                    ctx.cfg.quota_guard = Some(Value::Bool(false));
                    let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                    "Quota guard disabled.\n".to_string()
                } else if arg == "on" {
                    ctx.cfg.quota_guard = Some(json!(80));
                    let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                    "Quota guard enabled at **80%**.\n".to_string()
                } else if let Ok(pct) = arg.parse::<u64>() {
                    let clamped = pct.clamp(10, 100);
                    ctx.cfg.quota_guard = Some(json!(clamped));
                    let _ = save_team_config(&ctx.cwd, &ctx.cfg);
                    format!("Quota guard set to **{clamped}%**.\n")
                } else {
                    "Usage: `/quota-guard on | off | <percent>`.\n".to_string()
                }
            }
            Some("doctor") => {
                let has_agents = ctx.cwd.join("AGENTS.md").exists();
                format!(
                    "### Orcha Doctor\n- **Workspace:** `{}`\n- **AGENTS.md:** {}\n- **Active providers:** {}\n",
                    ctx.cwd.display(),
                    if has_agents { "present" } else { "missing" },
                    if ctx.cfg.active_providers.is_empty() {
                        "none".to_string()
                    } else {
                        ctx.cfg.active_providers.join(", ")
                    }
                )
            }
            Some(other) => {
                format!(
                    "Command `/{other}` acknowledged (thinking level: `{}`).\n",
                    ctx.thinking_level.as_str()
                )
            }
            None => {
                format!(
                    "Received prompt for `{}` (thinking level: `{}`).\n",
                    ctx.cwd.display(),
                    ctx.thinking_level.as_str()
                )
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    use tempfile::tempdir;

    #[test]
    fn acp_server_handles_initialize_session_new_and_prompt() {
        let dir = tempdir().expect("tempdir");
        let input = format!(
            "{}\n{}\n",
            json!({"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}),
            json!({"jsonrpc":"2.0","id":2,"method":"session/new","params":{"cwd": dir.path().to_string_lossy()}}),
        );

        let mut server = AcpServer::new();
        let mut out = Vec::new();
        server
            .serve_io(Cursor::new(input), &mut out)
            .expect("serve_io");

        let lines: Vec<Value> = String::from_utf8(out)
            .expect("utf8")
            .lines()
            .map(|l| serde_json::from_str(l).expect("valid json"))
            .collect();

        assert_eq!(lines[0]["id"], 1);
        assert_eq!(lines[0]["result"]["protocolVersion"], 1);

        let sid = lines[1]["result"]["sessionId"]
            .as_str()
            .expect("sessionId")
            .to_string();
        assert!(!sid.is_empty());

        // Send /recruit claude and /thinking-high on the created session
        let prompt_input = format!(
            "{}\n{}\n",
            json!({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": "/recruit claude"}]
                }
            }),
            json!({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": "/thinking-high"}]
                }
            }),
        );
        let mut out2 = Vec::new();
        server
            .serve_io(Cursor::new(prompt_input), &mut out2)
            .expect("serve prompt");

        let cfg = load_team_config(dir.path());
        assert!(cfg.active_providers.contains(&"claude".to_string()));
        assert_eq!(cfg.thinking_level, "high");
    }

    #[test]
    fn permission_response_parses_selection_and_cancel() {
        let ok_msg =
            json!({"jsonrpc":"2.0","id":10,"result":{"outcome":{"optionId":"allow_once"}}});
        assert_eq!(
            parse_permission_response(&ok_msg, "fallback"),
            PermissionOutcome::Selected("allow_once".to_string())
        );

        let cancelled =
            json!({"jsonrpc":"2.0","id":10,"result":{"outcome":{"outcome":"cancelled"}}});
        assert_eq!(
            parse_permission_response(&cancelled, "fallback"),
            PermissionOutcome::Cancelled
        );
    }
}
