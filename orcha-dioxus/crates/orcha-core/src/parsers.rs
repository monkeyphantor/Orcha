use std::collections::HashSet;

use serde_json::{Map, Value};

use crate::models::NormalizedEvent;

pub fn one_line(text: &str, limit: usize) -> String {
    let flat: String = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() <= limit {
        flat
    } else if limit == 0 {
        String::new()
    } else {
        let mut out: String = flat.chars().take(limit - 1).collect();
        out.push('…');
        out
    }
}

pub fn short_value(value: &Value, limit: usize) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(s) => one_line(s, limit),
        Value::Bool(b) => b.to_string(),
        Value::Number(n) => n.to_string(),
        Value::Array(_) | Value::Object(_) => one_line(&value.to_string(), limit),
    }
}

pub fn tool_summary(input: &Value) -> String {
    if let Some(obj) = input.as_object() {
        const KEYS: &[&str] = &[
            "command",
            "cmd",
            "file_path",
            "filePath",
            "path",
            "pattern",
            "url",
            "query",
            "description",
            "prompt",
        ];
        for key in KEYS {
            if let Some(val) = obj.get(*key) {
                if !val.is_null() {
                    if let Some(arr) = val.as_array() {
                        let joined = arr
                            .iter()
                            .map(|v| match v {
                                Value::String(s) => s.clone(),
                                other => other.to_string(),
                            })
                            .collect::<Vec<_>>()
                            .join(" ");
                        if !joined.trim().is_empty() {
                            return one_line(&joined, 220);
                        }
                    } else {
                        let s = short_value(val, 220);
                        if !s.is_empty() {
                            return s;
                        }
                    }
                }
            }
        }
    }
    short_value(input, 220)
}

pub fn content_text(content: &Value) -> String {
    match content {
        Value::String(s) => s.clone(),
        Value::Array(items) => items
            .iter()
            .map(|c| {
                c.as_object()
                    .and_then(|o| o.get("text"))
                    .and_then(Value::as_str)
                    .map(ToString::to_string)
                    .unwrap_or_else(|| match c {
                        Value::String(s) => s.clone(),
                        other => other.to_string(),
                    })
            })
            .collect::<Vec<_>>()
            .join("\n"),
        Value::Null => String::new(),
        other => other.to_string(),
    }
}

/// Find the first plausible model id in a CLI JSON event (`model`, `modelID`, `model_id`, `modelId`).
pub fn find_model_name(obj: &Value) -> Option<String> {
    find_model_name_depth(obj, 0)
}

fn find_model_name_depth(obj: &Value, depth: usize) -> Option<String> {
    if depth > 3 {
        return None;
    }
    let map = obj.as_object()?;
    for key in ["model", "modelID", "model_id", "modelId"] {
        if let Some(val) = map.get(key).and_then(Value::as_str) {
            if val.len() > 2 && val.len() < 80 && !val.starts_with('<') && !val.starts_with('{') {
                let provider = map
                    .get("providerID")
                    .or_else(|| map.get("provider_id"))
                    .and_then(Value::as_str);
                return Some(match provider {
                    Some(p) if !p.is_empty() && !val.contains('/') => format!("{p}/{val}"),
                    _ => val.to_string(),
                });
            }
        }
    }
    for val in map.values() {
        if val.is_object() {
            if let Some(found) = find_model_name_depth(val, depth + 1) {
                return Some(found);
            }
        }
    }
    None
}

pub fn event_summary(event: &NormalizedEvent) -> String {
    match event.kind.as_str() {
        "tool" => format!(
            "🔧 {} · {}",
            event.tool.as_deref().unwrap_or("tool"),
            event.text.as_deref().unwrap_or("")
        ),
        "tool_result" => {
            let icon = if event.ok.unwrap_or(true) {
                "✓"
            } else {
                "✕"
            };
            format!("{icon} {}", event.text.as_deref().unwrap_or(""))
                .trim_end()
                .to_string()
        }
        "thought" => format!("💭 {}", one_line(event.text.as_deref().unwrap_or(""), 300)),
        "usage" => format!(
            "📊 context {} · output {} tokens",
            event.context.unwrap_or(0),
            event.output.unwrap_or(0)
        ),
        "error" => format!("⚠️ {}", event.text.as_deref().unwrap_or("")),
        _ => event.text.clone().unwrap_or_default(),
    }
}

fn deep_text_fallback(raw_lines: &[String]) -> String {
    fn walk(v: &Value, key: &str, found: &mut Vec<String>, seen: &mut HashSet<String>) {
        match v {
            Value::Object(map) => {
                for (k, sub) in map {
                    walk(sub, k, found, seen);
                }
            }
            Value::Array(arr) => {
                for sub in arr {
                    walk(sub, key, found, seen);
                }
            }
            Value::String(s)
                if matches!(
                    key,
                    "text" | "result" | "message" | "content" | "last_agent_message"
                ) =>
            {
                let trimmed = s.trim();
                if !trimmed.is_empty() && seen.insert(trimmed.to_string()) {
                    found.push(trimmed.to_string());
                }
            }
            _ => {}
        }
    }

    let mut found = Vec::new();
    let mut seen = HashSet::new();
    for raw in raw_lines {
        if let Ok(val) = serde_json::from_str::<Value>(raw) {
            walk(&val, "", &mut found, &mut seen);
        }
    }
    found.join("\n\n")
}

pub trait OutputParser {
    fn feed(&mut self, line: &str) -> Vec<NormalizedEvent>;
    fn feed_stderr(&mut self, line: &str) -> Vec<NormalizedEvent>;
    fn final_text(&self) -> String;
    fn model(&self) -> Option<&str>;
    fn usage_total(&self) -> u64;
    fn context_tokens(&self) -> u64;
}

#[derive(Debug, Default)]
pub struct PlainOutputParser {
    raw_lines: Vec<String>,
    usage_total: u64,
    context_tokens: u64,
    model: Option<String>,
}

impl PlainOutputParser {
    pub fn new() -> Self {
        Self::default()
    }
}

impl OutputParser for PlainOutputParser {
    fn feed(&mut self, line: &str) -> Vec<NormalizedEvent> {
        self.raw_lines.push(line.to_string());
        let text = line.trim();
        if text.is_empty() {
            return Vec::new();
        }
        if text.starts_with("$ ") || text.starts_with("> ") {
            let cmd = text.trim_start_matches(['$', '>', ' ']);
            return vec![NormalizedEvent {
                kind: "tool".to_string(),
                tool: Some("shell".to_string()),
                text: Some(one_line(cmd, 220)),
                ..NormalizedEvent::default()
            }];
        }
        vec![NormalizedEvent {
            kind: "message".to_string(),
            text: Some(text.to_string()),
            ..NormalizedEvent::default()
        }]
    }

    fn feed_stderr(&mut self, line: &str) -> Vec<NormalizedEvent> {
        self.raw_lines.push(line.to_string());
        let text = line.trim();
        if text.is_empty() {
            return Vec::new();
        }
        vec![NormalizedEvent {
            kind: "log".to_string(),
            text: Some(text.to_string()),
            ..NormalizedEvent::default()
        }]
    }

    fn final_text(&self) -> String {
        self.raw_lines.join("\n").trim().to_string()
    }

    fn model(&self) -> Option<&str> {
        self.model.as_deref()
    }

    fn usage_total(&self) -> u64 {
        self.usage_total
    }

    fn context_tokens(&self) -> u64 {
        self.context_tokens
    }
}

#[derive(Debug, Default)]
struct JsonlBase {
    raw_lines: Vec<String>,
    usage_total: u64,
    context_tokens: u64,
    model: Option<String>,
}

enum ParsedLine {
    NonJson(Box<NormalizedEvent>),
    Json {
        events: Vec<NormalizedEvent>,
        object: Option<Map<String, Value>>,
    },
}

impl JsonlBase {
    fn parse_line(&mut self, line: &str) -> ParsedLine {
        self.raw_lines.push(line.to_string());
        let text = line.trim();
        if text.is_empty() {
            return ParsedLine::Json {
                events: Vec::new(),
                object: None,
            };
        }
        let val: Value = match serde_json::from_str(text) {
            Ok(v) => v,
            Err(_) => {
                return ParsedLine::NonJson(Box::new(NormalizedEvent {
                    kind: "log".to_string(),
                    text: Some(one_line(text, 300)),
                    ..NormalizedEvent::default()
                }));
            }
        };
        let mut events = Vec::new();
        if self.model.is_none() {
            if let Some(found) = find_model_name(&val) {
                self.model = Some(found.clone());
                events.push(NormalizedEvent {
                    kind: "status".to_string(),
                    text: Some(format!("Model: {found}")),
                    model: Some(found),
                    ..NormalizedEvent::default()
                });
            }
        }
        let object = match val {
            Value::Object(map) => Some(map),
            _ => None,
        };
        ParsedLine::Json { events, object }
    }

    fn feed_stderr(&mut self, line: &str) -> Vec<NormalizedEvent> {
        self.raw_lines.push(line.to_string());
        let text = line.trim();
        if text.is_empty() {
            return Vec::new();
        }
        vec![NormalizedEvent {
            kind: "log".to_string(),
            text: Some(text.to_string()),
            ..NormalizedEvent::default()
        }]
    }
}

/// Generic JSONL parser for CLIs emitting arbitrary JSON lines.
#[derive(Debug, Default)]
pub struct GenericJsonLinesParser {
    base: JsonlBase,
    texts: Vec<String>,
}

impl GenericJsonLinesParser {
    pub fn new() -> Self {
        Self::default()
    }
}

impl OutputParser for GenericJsonLinesParser {
    fn feed(&mut self, line: &str) -> Vec<NormalizedEvent> {
        let (mut events, maybe_obj) = match self.base.parse_line(line) {
            ParsedLine::Json { events, object } => (events, object),
            ParsedLine::NonJson(log_ev) => return vec![*log_ev],
        };
        let Some(obj) = maybe_obj else {
            return events;
        };

        if let Some(text) = obj
            .get("text")
            .or_else(|| obj.get("message"))
            .or_else(|| obj.get("result"))
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            self.texts.push(text.to_string());
            events.push(NormalizedEvent {
                kind: "message".to_string(),
                text: Some(text.to_string()),
                ..NormalizedEvent::default()
            });
        } else if let Some(err) = obj.get("error") {
            events.push(NormalizedEvent {
                kind: "error".to_string(),
                text: Some(short_value(err, 300)),
                ..NormalizedEvent::default()
            });
        }

        events
    }

    fn feed_stderr(&mut self, line: &str) -> Vec<NormalizedEvent> {
        self.base.feed_stderr(line)
    }

    fn final_text(&self) -> String {
        let joined = self.texts.join("\n\n");
        if !joined.trim().is_empty() {
            joined.trim().to_string()
        } else {
            deep_text_fallback(&self.base.raw_lines)
        }
    }

    fn model(&self) -> Option<&str> {
        self.base.model.as_deref()
    }

    fn usage_total(&self) -> u64 {
        self.base.usage_total
    }

    fn context_tokens(&self) -> u64 {
        self.base.context_tokens
    }
}

/// Parser for Claude Code `--output-format stream-json` output.
#[derive(Debug, Default)]
pub struct ClaudeStreamParser {
    base: JsonlBase,
    texts: Vec<String>,
    result: Option<String>,
}

impl ClaudeStreamParser {
    pub fn new() -> Self {
        Self::default()
    }
}

impl OutputParser for ClaudeStreamParser {
    fn feed(&mut self, line: &str) -> Vec<NormalizedEvent> {
        let (mut events, maybe_obj) = match self.base.parse_line(line) {
            ParsedLine::Json { events, object } => (events, object),
            ParsedLine::NonJson(log_ev) => return vec![*log_ev],
        };
        let Some(obj) = maybe_obj else {
            return events;
        };

        let kind = obj.get("type").and_then(Value::as_str).unwrap_or("");
        match kind {
            "system" if obj.get("subtype").and_then(Value::as_str) == Some("init") => {
                let model = obj.get("model").and_then(Value::as_str).unwrap_or("?");
                events.push(NormalizedEvent {
                    kind: "status".to_string(),
                    text: Some(format!("Session started · model {model}")),
                    ..NormalizedEvent::default()
                });
            }
            "assistant" => {
                if let Some(msg) = obj.get("message").and_then(Value::as_object) {
                    if let Some(blocks) = msg.get("content").and_then(Value::as_array) {
                        for block in blocks {
                            let Some(bmap) = block.as_object() else {
                                continue;
                            };
                            match bmap.get("type").and_then(Value::as_str).unwrap_or("") {
                                "text" => {
                                    if let Some(t) = bmap.get("text").and_then(Value::as_str) {
                                        if !t.trim().is_empty() {
                                            self.texts.push(t.to_string());
                                            events.push(NormalizedEvent {
                                                kind: "message".to_string(),
                                                text: Some(t.trim().to_string()),
                                                ..NormalizedEvent::default()
                                            });
                                        }
                                    }
                                }
                                "thinking" => {
                                    if let Some(t) = bmap.get("thinking").and_then(Value::as_str) {
                                        if !t.trim().is_empty() {
                                            events.push(NormalizedEvent {
                                                kind: "thought".to_string(),
                                                text: Some(t.trim().to_string()),
                                                ..NormalizedEvent::default()
                                            });
                                        }
                                    }
                                }
                                "tool_use" => {
                                    let id = bmap
                                        .get("id")
                                        .and_then(Value::as_str)
                                        .map(ToString::to_string);
                                    let tool = bmap
                                        .get("name")
                                        .and_then(Value::as_str)
                                        .unwrap_or("tool")
                                        .to_string();
                                    let summary =
                                        bmap.get("input").map(tool_summary).unwrap_or_default();
                                    events.push(NormalizedEvent {
                                        kind: "tool".to_string(),
                                        id,
                                        tool: Some(tool),
                                        text: Some(summary),
                                        ..NormalizedEvent::default()
                                    });
                                }
                                _ => {}
                            }
                        }
                    }

                    if let Some(usage) = msg.get("usage").and_then(Value::as_object) {
                        let ctx = u64_field(usage, "input_tokens")
                            + u64_field(usage, "cache_read_input_tokens")
                            + u64_field(usage, "cache_creation_input_tokens");
                        if ctx > 0 {
                            self.base.context_tokens = ctx;
                            events.push(NormalizedEvent {
                                kind: "usage".to_string(),
                                context: Some(ctx),
                                output: Some(u64_field(usage, "output_tokens")),
                                ..NormalizedEvent::default()
                            });
                        }
                    }
                }
            }
            "user" => {
                if let Some(blocks) = obj
                    .get("message")
                    .and_then(Value::as_object)
                    .and_then(|m| m.get("content"))
                    .and_then(Value::as_array)
                {
                    for block in blocks {
                        let Some(bmap) = block.as_object() else {
                            continue;
                        };
                        if bmap.get("type").and_then(Value::as_str) == Some("tool_result") {
                            let id = bmap
                                .get("tool_use_id")
                                .and_then(Value::as_str)
                                .map(ToString::to_string);
                            let is_err = bmap
                                .get("is_error")
                                .and_then(Value::as_bool)
                                .unwrap_or(false);
                            let txt = bmap
                                .get("content")
                                .map(content_text)
                                .map(|s| one_line(&s, 240))
                                .unwrap_or_default();
                            events.push(NormalizedEvent {
                                kind: "tool_result".to_string(),
                                id,
                                ok: Some(!is_err),
                                text: Some(txt),
                                ..NormalizedEvent::default()
                            });
                        }
                    }
                }
            }
            "result" => {
                self.result = obj
                    .get("result")
                    .and_then(Value::as_str)
                    .map(ToString::to_string);
                if let Some(usage) = obj.get("usage").and_then(Value::as_object) {
                    self.base.usage_total = u64_field(usage, "input_tokens")
                        + u64_field(usage, "output_tokens")
                        + u64_field(usage, "cache_read_input_tokens")
                        + u64_field(usage, "cache_creation_input_tokens");
                }
                if obj
                    .get("is_error")
                    .and_then(Value::as_bool)
                    .unwrap_or(false)
                {
                    let err_txt = self
                        .result
                        .as_deref()
                        .or_else(|| obj.get("subtype").and_then(Value::as_str))
                        .unwrap_or("error");
                    events.push(NormalizedEvent {
                        kind: "error".to_string(),
                        text: Some(one_line(err_txt, 300)),
                        ..NormalizedEvent::default()
                    });
                }
                let turns = obj
                    .get("num_turns")
                    .map(|v| v.to_string())
                    .unwrap_or_else(|| "?".to_string());
                let cost = obj.get("total_cost_usd").and_then(Value::as_f64);
                let cost_suffix = cost.map(|c| format!(" · ${c:.3}")).unwrap_or_default();
                events.push(NormalizedEvent {
                    kind: "status".to_string(),
                    text: Some(format!("Finished · {turns} turns{cost_suffix}")),
                    ..NormalizedEvent::default()
                });
                if let Some(c) = cost {
                    events.push(NormalizedEvent {
                        kind: "cost".to_string(),
                        usd: Some(c),
                        is_final: Some(true),
                        ..NormalizedEvent::default()
                    });
                }
            }
            _ => {}
        }

        events
    }

    fn feed_stderr(&mut self, line: &str) -> Vec<NormalizedEvent> {
        self.base.feed_stderr(line)
    }

    fn final_text(&self) -> String {
        if let Some(ref res) = self.result {
            if !res.trim().is_empty() {
                return res.trim().to_string();
            }
        }
        let joined = self.texts.join("\n\n");
        if !joined.trim().is_empty() {
            joined.trim().to_string()
        } else {
            deep_text_fallback(&self.base.raw_lines)
        }
    }

    fn model(&self) -> Option<&str> {
        self.base.model.as_deref()
    }

    fn usage_total(&self) -> u64 {
        self.base.usage_total
    }

    fn context_tokens(&self) -> u64 {
        self.base.context_tokens
    }
}

/// Parser for OpenAI Codex CLI `--json` event streams (modern `item.*` and legacy `msg.*`).
#[derive(Debug, Default)]
pub struct CodexJsonParser {
    base: JsonlBase,
    messages: Vec<String>,
    started_cmds: HashSet<String>,
}

impl CodexJsonParser {
    pub fn new() -> Self {
        Self::default()
    }
}

impl OutputParser for CodexJsonParser {
    fn feed(&mut self, line: &str) -> Vec<NormalizedEvent> {
        let (mut events, maybe_obj) = match self.base.parse_line(line) {
            ParsedLine::Json { events, object } => (events, object),
            ParsedLine::NonJson(log_ev) => return vec![*log_ev],
        };
        let Some(obj) = maybe_obj else {
            return events;
        };

        let etype = obj.get("type").and_then(Value::as_str).unwrap_or("");
        match etype {
            "item.started" | "item.updated" | "item.completed" => {
                if let Some(item) = obj.get("item").and_then(Value::as_object) {
                    let itype = item.get("type").and_then(Value::as_str).unwrap_or("");
                    let iid = item
                        .get("id")
                        .and_then(Value::as_str)
                        .map(ToString::to_string);
                    let done = etype == "item.completed";
                    match itype {
                        "command_execution" | "commandExecution" => {
                            let id_key = iid.clone().unwrap_or_default();
                            if (!done || !self.started_cmds.contains(&id_key))
                                && self.started_cmds.insert(id_key)
                            {
                                let cmd = item
                                    .get("command")
                                    .map(|v| short_value(v, 220))
                                    .unwrap_or_default();
                                events.push(NormalizedEvent {
                                    kind: "tool".to_string(),
                                    id: iid.clone(),
                                    tool: Some("shell".to_string()),
                                    text: Some(cmd),
                                    ..NormalizedEvent::default()
                                });
                            }
                            if done {
                                let code = item
                                    .get("exit_code")
                                    .or_else(|| item.get("exitCode"))
                                    .and_then(Value::as_i64);
                                let out = item
                                    .get("aggregated_output")
                                    .or_else(|| item.get("aggregatedOutput"))
                                    .map(|v| short_value(v, 240))
                                    .unwrap_or_default();
                                events.push(NormalizedEvent {
                                    kind: "tool_result".to_string(),
                                    id: iid,
                                    ok: Some(matches!(code, None | Some(0))),
                                    text: Some(out),
                                    ..NormalizedEvent::default()
                                });
                            }
                        }
                        "reasoning" if done => {
                            if let Some(t) = item.get("text").and_then(Value::as_str) {
                                if !t.trim().is_empty() {
                                    events.push(NormalizedEvent {
                                        kind: "thought".to_string(),
                                        text: Some(t.trim().to_string()),
                                        ..NormalizedEvent::default()
                                    });
                                }
                            }
                        }
                        "agent_message" | "assistant_message" | "agentMessage" if done => {
                            if let Some(t) = item.get("text").and_then(Value::as_str) {
                                if !t.trim().is_empty() {
                                    self.messages.push(t.to_string());
                                    events.push(NormalizedEvent {
                                        kind: "message".to_string(),
                                        text: Some(t.trim().to_string()),
                                        ..NormalizedEvent::default()
                                    });
                                }
                            }
                        }
                        "file_change" | "fileChange" if done => {
                            let desc = item
                                .get("changes")
                                .and_then(Value::as_array)
                                .map(|arr| {
                                    arr.iter()
                                        .filter_map(Value::as_object)
                                        .map(|c| {
                                            format!(
                                                "{} {}",
                                                c.get("kind")
                                                    .and_then(Value::as_str)
                                                    .unwrap_or("edit"),
                                                c.get("path")
                                                    .and_then(Value::as_str)
                                                    .unwrap_or("?")
                                            )
                                        })
                                        .collect::<Vec<_>>()
                                        .join(", ")
                                })
                                .filter(|s| !s.is_empty())
                                .unwrap_or_else(|| "file change".to_string());
                            events.push(NormalizedEvent {
                                kind: "tool".to_string(),
                                id: iid.clone(),
                                tool: Some("edit".to_string()),
                                text: Some(one_line(&desc, 220)),
                                ..NormalizedEvent::default()
                            });
                            events.push(NormalizedEvent {
                                kind: "tool_result".to_string(),
                                id: iid,
                                ok: Some(
                                    item.get("status").and_then(Value::as_str) != Some("failed"),
                                ),
                                text: Some(String::new()),
                                ..NormalizedEvent::default()
                            });
                        }
                        "mcp_tool_call" | "mcpToolCall" if done => {
                            let server = item.get("server").and_then(Value::as_str).unwrap_or("?");
                            let tool = item.get("tool").and_then(Value::as_str).unwrap_or("");
                            let args = item
                                .get("arguments")
                                .map(|v| short_value(v, 180))
                                .unwrap_or_default();
                            events.push(NormalizedEvent {
                                kind: "tool".to_string(),
                                id: iid,
                                tool: Some(format!("mcp:{server}")),
                                text: Some(one_line(&format!("{tool} {args}"), 220)),
                                ..NormalizedEvent::default()
                            });
                        }
                        "web_search" | "webSearch" if done => {
                            let q = item
                                .get("query")
                                .map(|v| short_value(v, 220))
                                .unwrap_or_default();
                            events.push(NormalizedEvent {
                                kind: "tool".to_string(),
                                id: iid,
                                tool: Some("web_search".to_string()),
                                text: Some(q),
                                ..NormalizedEvent::default()
                            });
                        }
                        "todo_list" | "todoList" if done => {
                            if let Some(items) = item.get("items").and_then(Value::as_array) {
                                let todo = items
                                    .iter()
                                    .filter_map(|t| t.get("text").and_then(Value::as_str))
                                    .collect::<Vec<_>>()
                                    .join("; ");
                                if !todo.is_empty() {
                                    events.push(NormalizedEvent {
                                        kind: "thought".to_string(),
                                        text: Some(format!("Plan: {todo}")),
                                        ..NormalizedEvent::default()
                                    });
                                }
                            }
                        }
                        _ => {}
                    }
                }
            }
            "turn.completed" => {
                if let Some(usage) = obj.get("usage").and_then(Value::as_object) {
                    let ctx = u64_field(usage, "input_tokens");
                    let out = u64_field(usage, "output_tokens");
                    if ctx > 0 {
                        self.base.context_tokens = ctx;
                    }
                    self.base.usage_total += ctx + out;
                    events.push(NormalizedEvent {
                        kind: "usage".to_string(),
                        context: Some(ctx),
                        output: Some(out),
                        ..NormalizedEvent::default()
                    });
                }
            }
            "turn.failed" | "error" => {
                let err_val = obj
                    .get("error")
                    .and_then(|e| e.get("message").or(Some(e)))
                    .or_else(|| obj.get("message"));
                let text = err_val
                    .map(|v| short_value(v, 300))
                    .unwrap_or_else(|| short_value(&Value::Object(obj.clone()), 300));
                events.push(NormalizedEvent {
                    kind: "error".to_string(),
                    text: Some(text),
                    ..NormalizedEvent::default()
                });
            }
            _ => {
                if let Some(m) = obj.get("msg").and_then(Value::as_object) {
                    let mt = m.get("type").and_then(Value::as_str).unwrap_or("");
                    match mt {
                        "agent_reasoning" | "agent_reasoning_raw_content" => {
                            if let Some(t) = m.get("text").and_then(Value::as_str) {
                                events.push(NormalizedEvent {
                                    kind: "thought".to_string(),
                                    text: Some(t.trim().to_string()),
                                    ..NormalizedEvent::default()
                                });
                            }
                        }
                        "agent_message" => {
                            if let Some(t) = m.get("message").and_then(Value::as_str) {
                                self.messages.push(t.to_string());
                                events.push(NormalizedEvent {
                                    kind: "message".to_string(),
                                    text: Some(t.trim().to_string()),
                                    ..NormalizedEvent::default()
                                });
                            }
                        }
                        "exec_command_begin" => {
                            let cmd = match m.get("command") {
                                Some(Value::Array(arr)) => arr
                                    .iter()
                                    .map(|v| short_value(v, 100))
                                    .collect::<Vec<_>>()
                                    .join(" "),
                                Some(other) => short_value(other, 220),
                                None => String::new(),
                            };
                            events.push(NormalizedEvent {
                                kind: "tool".to_string(),
                                id: m
                                    .get("call_id")
                                    .and_then(Value::as_str)
                                    .map(ToString::to_string),
                                tool: Some("shell".to_string()),
                                text: Some(one_line(&cmd, 220)),
                                ..NormalizedEvent::default()
                            });
                        }
                        "exec_command_end" => {
                            let code = m.get("exit_code").and_then(Value::as_i64);
                            let out = m
                                .get("aggregated_output")
                                .or_else(|| m.get("stdout"))
                                .map(|v| short_value(v, 240))
                                .unwrap_or_default();
                            events.push(NormalizedEvent {
                                kind: "tool_result".to_string(),
                                id: m
                                    .get("call_id")
                                    .and_then(Value::as_str)
                                    .map(ToString::to_string),
                                ok: Some(matches!(code, None | Some(0))),
                                text: Some(out),
                                ..NormalizedEvent::default()
                            });
                        }
                        "patch_apply_begin" => {
                            let paths = m
                                .get("changes")
                                .and_then(Value::as_object)
                                .map(|c| c.keys().cloned().collect::<Vec<_>>().join(", "))
                                .unwrap_or_default();
                            events.push(NormalizedEvent {
                                kind: "tool".to_string(),
                                id: m
                                    .get("call_id")
                                    .and_then(Value::as_str)
                                    .map(ToString::to_string),
                                tool: Some("edit".to_string()),
                                text: Some(one_line(&paths, 220)),
                                ..NormalizedEvent::default()
                            });
                        }
                        "task_complete" => {
                            if let Some(last) = m.get("last_agent_message").and_then(Value::as_str)
                            {
                                self.messages.push(last.to_string());
                            }
                        }
                        "error" => {
                            let msg = m
                                .get("message")
                                .map(|v| short_value(v, 300))
                                .unwrap_or_default();
                            events.push(NormalizedEvent {
                                kind: "error".to_string(),
                                text: Some(msg),
                                ..NormalizedEvent::default()
                            });
                        }
                        _ => {}
                    }
                }
            }
        }

        events
    }

    fn feed_stderr(&mut self, line: &str) -> Vec<NormalizedEvent> {
        self.base.feed_stderr(line)
    }

    fn final_text(&self) -> String {
        if let Some(last) = self.messages.last() {
            if !last.trim().is_empty() {
                return last.trim().to_string();
            }
        }
        deep_text_fallback(&self.base.raw_lines)
    }

    fn model(&self) -> Option<&str> {
        self.base.model.as_deref()
    }

    fn usage_total(&self) -> u64 {
        self.base.usage_total
    }

    fn context_tokens(&self) -> u64 {
        self.base.context_tokens
    }
}

/// Parser for OpenCode CLI `--format json` streams.
#[derive(Debug, Default)]
pub struct OpenCodeJsonParser {
    base: JsonlBase,
    texts: Vec<String>,
}

impl OpenCodeJsonParser {
    pub fn new() -> Self {
        Self::default()
    }
}

impl OutputParser for OpenCodeJsonParser {
    fn feed(&mut self, line: &str) -> Vec<NormalizedEvent> {
        let (mut events, maybe_obj) = match self.base.parse_line(line) {
            ParsedLine::Json { events, object } => (events, object),
            ParsedLine::NonJson(log_ev) => return vec![*log_ev],
        };
        let Some(obj) = maybe_obj else {
            return events;
        };

        let etype = obj.get("type").and_then(Value::as_str).unwrap_or("");
        let part = obj.get("part").and_then(Value::as_object);
        match etype {
            "tool_use" => {
                if let Some(p) = part {
                    let state = p.get("state").and_then(Value::as_object);
                    let cid = p
                        .get("callID")
                        .or_else(|| p.get("id"))
                        .and_then(Value::as_str)
                        .map(ToString::to_string);
                    let tool = p
                        .get("tool")
                        .and_then(Value::as_str)
                        .unwrap_or("tool")
                        .to_string();
                    let summary = state
                        .and_then(|s| s.get("title").and_then(Value::as_str))
                        .map(|t| one_line(t, 220))
                        .unwrap_or_else(|| {
                            state
                                .and_then(|s| s.get("input"))
                                .map(tool_summary)
                                .unwrap_or_default()
                        });
                    events.push(NormalizedEvent {
                        kind: "tool".to_string(),
                        id: cid.clone(),
                        tool: Some(tool),
                        text: Some(summary),
                        ..NormalizedEvent::default()
                    });
                    if let Some(status) =
                        state.and_then(|s| s.get("status")).and_then(Value::as_str)
                    {
                        if status == "completed" || status == "error" {
                            let out = state
                                .and_then(|s| s.get("output").or_else(|| s.get("error")))
                                .map(|v| short_value(v, 240))
                                .unwrap_or_default();
                            events.push(NormalizedEvent {
                                kind: "tool_result".to_string(),
                                id: cid,
                                ok: Some(status == "completed"),
                                text: Some(out),
                                ..NormalizedEvent::default()
                            });
                        }
                    }
                }
            }
            "text" => {
                if let Some(t) = part.and_then(|p| p.get("text")).and_then(Value::as_str) {
                    if !t.trim().is_empty() {
                        self.texts.push(t.to_string());
                        events.push(NormalizedEvent {
                            kind: "message".to_string(),
                            text: Some(t.trim().to_string()),
                            ..NormalizedEvent::default()
                        });
                    }
                }
            }
            "reasoning" => {
                if let Some(t) = part.and_then(|p| p.get("text")).and_then(Value::as_str) {
                    if !t.trim().is_empty() {
                        events.push(NormalizedEvent {
                            kind: "thought".to_string(),
                            text: Some(t.trim().to_string()),
                            ..NormalizedEvent::default()
                        });
                    }
                }
            }
            "step_finish" => {
                if let Some(p) = part {
                    if let Some(tokens) = p.get("tokens").and_then(Value::as_object) {
                        let cache_read = tokens
                            .get("cache")
                            .and_then(Value::as_object)
                            .map(|c| u64_field(c, "read"))
                            .unwrap_or(0);
                        let ctx = u64_field(tokens, "input") + cache_read;
                        let out = u64_field(tokens, "output") + u64_field(tokens, "reasoning");
                        if ctx > 0 || out > 0 {
                            if ctx > 0 {
                                self.base.context_tokens = ctx;
                            }
                            self.base.usage_total += ctx + out;
                            events.push(NormalizedEvent {
                                kind: "usage".to_string(),
                                context: Some(ctx),
                                output: Some(out),
                                ..NormalizedEvent::default()
                            });
                        }
                    }
                    if let Some(cost) = p.get("cost").and_then(Value::as_f64) {
                        events.push(NormalizedEvent {
                            kind: "cost".to_string(),
                            usd: Some(cost),
                            delta: Some(true),
                            ..NormalizedEvent::default()
                        });
                    }
                }
            }
            "error" => {
                let err_text = obj
                    .get("error")
                    .map(|e| {
                        if let Some(map) = e.as_object() {
                            map.get("data")
                                .and_then(Value::as_object)
                                .and_then(|d| d.get("message"))
                                .or_else(|| map.get("name"))
                                .map(|v| short_value(v, 300))
                                .unwrap_or_else(|| short_value(e, 300))
                        } else {
                            short_value(e, 300)
                        }
                    })
                    .unwrap_or_else(|| short_value(&Value::Object(obj.clone()), 300));
                events.push(NormalizedEvent {
                    kind: "error".to_string(),
                    text: Some(err_text),
                    ..NormalizedEvent::default()
                });
            }
            _ => {}
        }

        events
    }

    fn feed_stderr(&mut self, line: &str) -> Vec<NormalizedEvent> {
        self.base.feed_stderr(line)
    }

    fn final_text(&self) -> String {
        let joined = self.texts.join("\n\n");
        if !joined.trim().is_empty() {
            joined.trim().to_string()
        } else {
            deep_text_fallback(&self.base.raw_lines)
        }
    }

    fn model(&self) -> Option<&str> {
        self.base.model.as_deref()
    }

    fn usage_total(&self) -> u64 {
        self.base.usage_total
    }

    fn context_tokens(&self) -> u64 {
        self.base.context_tokens
    }
}

fn u64_field(map: &Map<String, Value>, key: &str) -> u64 {
    map.get(key).and_then(Value::as_u64).unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn claude_stream_parser_extracts_model_tools_usage_and_result() {
        let mut p = ClaudeStreamParser::new();

        let evs1 = p.feed(r#"{"type":"system","subtype":"init","model":"claude-sonnet-4-5"}"#);
        assert_eq!(p.model(), Some("claude-sonnet-4-5"));
        assert!(evs1
            .iter()
            .any(|e| e.kind == "status" && e.model.as_deref() == Some("claude-sonnet-4-5")));

        let evs2 = p.feed(
            r#"{"type":"assistant","message":{"content":[{"type":"thinking","thinking":"Checking files"},{"type":"tool_use","id":"t1","name":"Bash","input":{"command":"cargo test"}},{"type":"text","text":"Running tests."}],"usage":{"input_tokens":1000,"cache_read_input_tokens":500,"output_tokens":200}}}"#,
        );
        assert!(evs2.iter().any(|e| e.kind == "thought"));
        assert!(evs2.iter().any(|e| e.kind == "tool"
            && e.tool.as_deref() == Some("Bash")
            && e.text.as_deref() == Some("cargo test")));
        assert!(evs2
            .iter()
            .any(|e| e.kind == "message" && e.text.as_deref() == Some("Running tests.")));
        assert_eq!(p.context_tokens(), 1500);

        let evs3 = p.feed(
            r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t1","is_error":false,"content":"ok"}]}}"#,
        );
        assert_eq!(evs3.len(), 1);
        assert_eq!(evs3[0].kind, "tool_result");
        assert_eq!(evs3[0].ok, Some(true));

        let evs4 = p.feed(
            r#"{"type":"result","result":"All tests passed.","num_turns":2,"total_cost_usd":0.042,"usage":{"input_tokens":1500,"output_tokens":300}}"#,
        );
        assert!(evs4
            .iter()
            .any(|e| e.kind == "cost" && e.is_final == Some(true)));
        assert_eq!(p.usage_total(), 1800);
        assert_eq!(p.final_text(), "All tests passed.");
    }

    #[test]
    fn codex_json_parser_handles_modern_and_legacy_events() {
        let mut p = CodexJsonParser::new();

        let e1 = p.feed(r#"{"type":"item.started","item":{"id":"c1","type":"command_execution","command":"git status"}}"#);
        assert!(e1
            .iter()
            .any(|e| e.kind == "tool" && e.tool.as_deref() == Some("shell")));

        let e2 = p.feed(r#"{"type":"item.completed","item":{"id":"c1","type":"command_execution","command":"git status","exit_code":0,"aggregated_output":"clean"}}"#);
        assert_eq!(e2.len(), 1);
        assert_eq!(e2[0].kind, "tool_result");
        assert_eq!(e2[0].ok, Some(true));

        let e3 = p.feed(
            r#"{"type":"item.completed","item":{"id":"m1","type":"agent_message","text":"Done!"}}"#,
        );
        assert_eq!(e3[0].kind, "message");
        assert_eq!(p.final_text(), "Done!");

        let e4 =
            p.feed(r#"{"type":"turn.completed","usage":{"input_tokens":400,"output_tokens":100}}"#);
        assert_eq!(e4[0].kind, "usage");
        assert_eq!(p.usage_total(), 500);

        // Legacy format check
        let e5 = p
            .feed(r#"{"msg":{"type":"exec_command_begin","call_id":"x1","command":["ls","-la"]}}"#);
        assert_eq!(e5[0].kind, "tool");
        assert_eq!(e5[0].text.as_deref(), Some("ls -la"));
    }

    #[test]
    fn opencode_json_parser_extracts_provider_model_and_steps() {
        let mut p = OpenCodeJsonParser::new();

        let e1 = p.feed(r#"{"type":"tool_use","providerID":"opencode-go","modelID":"qwen-3","part":{"callID":"p1","tool":"read","state":{"title":"Read Cargo.toml","status":"completed","output":"ok"}}}"#);
        assert_eq!(p.model(), Some("opencode-go/qwen-3"));
        assert!(e1.iter().any(|e| e.kind == "tool"));
        assert!(e1
            .iter()
            .any(|e| e.kind == "tool_result" && e.ok == Some(true)));

        let e2 = p.feed(r#"{"type":"text","part":{"text":"Updated config."}}"#);
        assert_eq!(e2[0].kind, "message");
        assert_eq!(p.final_text(), "Updated config.");

        let e3 = p.feed(r#"{"type":"step_finish","part":{"tokens":{"input":300,"output":50,"reasoning":20,"cache":{"read":100}},"cost":0.005}}"#);
        assert!(e3
            .iter()
            .any(|e| e.kind == "usage" && e.context == Some(400) && e.output == Some(70)));
        assert!(e3.iter().any(|e| e.kind == "cost" && e.delta == Some(true)));
    }

    #[test]
    fn generic_jsonl_parser_handles_non_json_gracefully() {
        let mut p = GenericJsonLinesParser::new();
        let e1 = p.feed("plain log line");
        assert_eq!(e1.len(), 1);
        assert_eq!(e1[0].kind, "log");

        let e2 = p.feed(r#"{"model":"gemini-2.5-pro","text":"Hello world"}"#);
        assert_eq!(p.model(), Some("gemini-2.5-pro"));
        assert!(e2
            .iter()
            .any(|e| e.kind == "message" && e.text.as_deref() == Some("Hello world")));
        assert_eq!(p.final_text(), "Hello world");
    }
}
