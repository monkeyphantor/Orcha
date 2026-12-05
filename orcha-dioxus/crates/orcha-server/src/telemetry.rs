//! Project telemetry for the dashboard: status with flattened lanes, provider limits,
//! checkpoint summary, documents, Orcha UI state, GitHub info and per-agent event logs.
//!
//! Status and checkpoint are handled as raw JSON so fields written by newer team servers
//! pass through untouched (the dashboard is a reader, not the owner of these files).

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::sync::{Arc, LazyLock, Mutex};

use orcha_core::endpoints::{
    compute_window_pct, normalize_providers, Provider, ALL_PROVIDERS, FIVE_HOURS_SECS,
    SEVEN_DAYS_SECS,
};
use orcha_core::github::fetch_github_info;
use orcha_core::models::{
    GitHubInfo, LocalModelInfo, OpenRouterQuota, ProviderLimitCard, ProviderUsageFile,
    STATE_ON_BREAK, STATE_RUNNING,
};
use orcha_core::state::{
    live_dir, now_epoch, pid_alive, read_json, read_json_list, team_dir, ui_dir,
};
use regex::Regex;
use serde_json::{json, Map, Value};

use crate::docs::list_documents;

/// Upper bound of events returned by `/api/agent` in one response.
pub const MAX_AGENT_EVENTS: usize = 3000;
/// Version reported by `/api/health` and the telemetry snapshot.
pub const DASHBOARD_VERSION: &str = env!("CARGO_PKG_VERSION");
/// How many lanes (newest by start time) the network view keeps.
const MAX_SHOWN_LANES: usize = 40;
const MAX_INTERACTIONS: usize = 150;
const HORIZON_TTL_SECS: f64 = 12.0 * 3600.0;
const SERVER_BEAT_TTL_SECS: f64 = 9.0;
const RESULT_FILES_SHOWN: usize = 14;
const RESULT_FILES_WITH_OUTPUT: usize = 6;
const RESULT_FILES_KEPT: usize = 60;
const RESULT_OUTPUT_MAX: usize = 12_000;

static SLOT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[\w.-]+$").unwrap_or_else(|e| panic!("invalid SLOT_RE: {e}")));

/// True if `slot` is a safe agent slot key (used as a file stem under `.agent-team/live/`).
pub fn is_valid_slot(slot: &str) -> bool {
    SLOT_RE.is_match(slot) && slot != "." && slot != ".."
}

/// The last `max_bytes` of a text file (lossy UTF-8), or an empty string.
pub fn tail_text(path: &Path, max_bytes: u64) -> String {
    let Ok(mut fh) = fs::File::open(path) else {
        return String::new();
    };
    let Ok(size) = fh.seek(SeekFrom::End(0)) else {
        return String::new();
    };
    if fh
        .seek(SeekFrom::Start(size.saturating_sub(max_bytes)))
        .is_err()
    {
        return String::new();
    }
    let mut buf = Vec::new();
    if fh.read_to_end(&mut buf).is_err() {
        return String::new();
    }
    String::from_utf8_lossy(&buf).into_owned()
}

fn read_object(path: &Path) -> Option<Map<String, Value>> {
    match read_json::<Value>(path)? {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

fn as_f64(v: Option<&Value>) -> f64 {
    match v {
        Some(Value::Number(n)) => n.as_f64().unwrap_or(0.0),
        Some(Value::String(s)) => s.trim().parse().unwrap_or(0.0),
        _ => 0.0,
    }
}

fn as_u64(v: &Value) -> Option<u64> {
    match v {
        Value::Number(n) => n
            .as_u64()
            .or_else(|| n.as_f64().filter(|f| *f >= 0.0).map(|f| f as u64)),
        Value::String(s) => s.trim().parse().ok(),
        _ => None,
    }
}

fn str_of(v: Option<&Value>) -> String {
    match v {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

/// Parallel issues live in `status["lanes"]`; expose them as one agent list with lane-prefixed
/// keys (matching the per-issue log files) plus a `lane_list` for the network bands.
pub fn flatten_lanes(status: &mut Value) {
    let Some(obj) = status.as_object_mut() else {
        return;
    };
    let lanes = match obj.get("lanes") {
        Some(Value::Object(l)) if !l.is_empty() => l.clone(),
        _ => return,
    };
    let mut ordered: Vec<(String, Value)> = lanes.into_iter().collect();
    ordered.sort_by_key(|(_, lane)| str_of(lane.get("started_at")));
    let skip = ordered.len().saturating_sub(MAX_SHOWN_LANES);
    let shown = &ordered[skip..];

    let mut agents = Vec::new();
    let mut links = Vec::new();
    let mut lane_list = Vec::new();
    for (key, lane) in shown {
        let prefix = match lane.get("log_prefix") {
            Some(Value::String(p)) if !p.is_empty() => p.clone(),
            _ => format!("i{key}--"),
        };
        for agent in lane
            .get("agents")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
        {
            let Some(map) = agent.as_object() else {
                continue;
            };
            let agent_key = str_of(map.get("key"));
            if agent_key.is_empty() {
                continue;
            }
            let mut item = map.clone();
            item.insert("key".into(), Value::String(format!("{prefix}{agent_key}")));
            item.insert("lane".into(), Value::String(key.clone()));
            agents.push(Value::Object(item));
        }
        for link in lane
            .get("interactions")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
        {
            let Some(map) = link.as_object() else {
                continue;
            };
            let mut item = map.clone();
            item.insert("lane".into(), Value::String(key.clone()));
            for end in ["from", "to"] {
                let current = str_of(item.get(end));
                if !current.is_empty() && current != "zed" {
                    item.insert(end.into(), Value::String(format!("{prefix}{current}")));
                }
            }
            links.push(Value::Object(item));
        }
        let mut summary: Map<String, Value> = lane
            .as_object()
            .map(|m| {
                m.iter()
                    .filter(|(k, _)| k.as_str() != "agents" && k.as_str() != "interactions")
                    .map(|(k, v)| (k.clone(), v.clone()))
                    .collect()
            })
            .unwrap_or_default();
        summary.insert("key".into(), Value::String(key.clone()));
        summary.insert("prefix".into(), Value::String(prefix));
        lane_list.push(Value::Object(summary));
    }

    links.sort_by(|a, b| as_f64(a.get("ts")).total_cmp(&as_f64(b.get("ts"))));
    let links_skip = links.len().saturating_sub(MAX_INTERACTIONS);
    let links: Vec<Value> = links.into_iter().skip(links_skip).collect();

    obj.insert("agents".into(), Value::Array(agents));
    obj.insert("interactions".into(), Value::Array(links));

    if lane_list.len() == 1 {
        let only = &lane_list[0];
        obj.insert(
            "issue_label".into(),
            only.get("issue_label").cloned().unwrap_or(Value::Null),
        );
        obj.insert(
            "issue_number".into(),
            only.get("issue_number").cloned().unwrap_or(Value::Null),
        );
        if let Some(phase) = only.get("phase").filter(|p| truthy(p)) {
            obj.insert("phase".into(), phase.clone());
        }
    } else if !lane_list.is_empty() {
        let label = lane_list
            .iter()
            .map(|l| match l.get("issue_label") {
                Some(Value::String(s)) => s.clone(),
                Some(Value::Null) | None => "None".to_string(),
                Some(other) => other.to_string(),
            })
            .collect::<Vec<_>>()
            .join(" · ");
        obj.insert("issue_label".into(), Value::String(label));
        obj.insert(
            "issue_number".into(),
            lane_list[0]
                .get("issue_number")
                .cloned()
                .unwrap_or(Value::Null),
        );
        let phases: std::collections::BTreeSet<String> = lane_list
            .iter()
            .filter(|l| l.get("state").and_then(Value::as_str) == Some(STATE_RUNNING))
            .map(|l| str_of(l.get("phase")))
            .collect();
        if let Some(last) = phases.into_iter().next_back() {
            obj.insert("phase".into(), Value::String(last));
        }
    }
    obj.insert("lane_list".into(), Value::Array(lane_list));
}

fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::String(s) => !s.is_empty(),
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// The last few things an agent did (tool calls, failed steps, thoughts) for the floating icons.
pub fn recent_acts(path: &Path, limit: usize) -> Vec<Value> {
    let tail = tail_text(path, 8000);
    let lines: Vec<&str> = tail.lines().collect();
    let start = lines.len().saturating_sub(40);
    let mut out = Vec::new();
    for raw in &lines[start..] {
        let Ok(Value::Object(ev)) = serde_json::from_str::<Value>(raw) else {
            continue;
        };
        let ts = ev.get("ts").cloned().unwrap_or(Value::Null);
        match ev.get("kind").and_then(Value::as_str) {
            Some("tool") => out.push(json!({
                "kind": "tool",
                "tool": truncate(&str_of(ev.get("tool")), 40),
                "text": truncate(&str_of(ev.get("text")), 120),
                "ts": ts,
            })),
            Some("tool_result") if ev.get("ok") == Some(&Value::Bool(false)) => out.push(json!({
                "kind": "fail",
                "text": truncate(&str_of(ev.get("text")), 80),
                "ts": ts,
            })),
            Some("thought") => out.push(json!({"kind": "thought", "ts": ts})),
            _ => {}
        }
    }
    let skip = out.len().saturating_sub(limit);
    out.into_iter().skip(skip).collect()
}

fn truncate(text: &str, max: usize) -> String {
    text.chars().take(max).collect()
}

/// Normalised CLI events for one agent slot; `after` is the client's line cursor.
pub fn collect_agent_events(project_dir: &Path, slot: &str, after: usize) -> Value {
    if !is_valid_slot(slot) {
        return json!({"slot": slot, "events": [], "total": 0, "reset": true});
    }
    let ldir = live_dir(project_dir);
    let content = fs::read(ldir.join(format!("{slot}.events.jsonl")))
        .map(|b| String::from_utf8_lossy(&b).into_owned())
        .unwrap_or_default();
    let lines: Vec<&str> = content.lines().collect();
    let total = lines.len();
    let mut reset = after > total || after + MAX_AGENT_EVENTS < total;
    let start = if reset {
        total.saturating_sub(MAX_AGENT_EVENTS)
    } else {
        after
    };
    let mut events: Vec<Value> = lines[start..]
        .iter()
        .filter_map(|raw| match serde_json::from_str::<Value>(raw) {
            Ok(v @ Value::Object(_)) => Some(v),
            _ => None,
        })
        .collect();
    if lines.is_empty() {
        // Older runs / plain logs only.
        events = tail_text(&ldir.join(format!("{slot}.log")), 20_000)
            .lines()
            .filter(|ln| !ln.trim().is_empty())
            .map(|ln| json!({"kind": "message", "text": ln}))
            .collect();
        reset = true;
    }
    json!({"slot": slot, "events": events, "total": total, "reset": reset})
}

fn round1(v: f64) -> f64 {
    (v * 10.0).round() / 10.0
}

/// One limit card per provider (subscription windows, OpenRouter daily requests, local model).
pub fn collect_provider_limits(project_dir: &Path, active: &[String]) -> Vec<ProviderLimitCard> {
    collect_provider_limits_at(project_dir, active, now_epoch())
}

pub fn collect_provider_limits_at(
    project_dir: &Path,
    active: &[String],
    now: f64,
) -> Vec<ProviderLimitCard> {
    let tdir = team_dir(project_dir);
    let usage: ProviderUsageFile = read_json(&tdir.join("provider_usage.json")).unwrap_or_default();
    let is_active = |p: &str| active.iter().any(|a| a == p);
    let cutoff_5h = now - FIVE_HOURS_SECS;
    let cutoff_7d = now - SEVEN_DAYS_SECS;
    let mut cards = Vec::new();

    for &provider in ALL_PROVIDERS {
        let entry = usage.providers.get(provider);
        let last_note = entry.map(|e| e.last_note.clone()).unwrap_or_default();
        match provider {
            "local" => {
                let lm: LocalModelInfo =
                    read_json(&tdir.join("local_model.json")).unwrap_or_default();
                let Some(model) = lm.model.clone().filter(|m| !m.is_empty()) else {
                    continue;
                };
                let calls: Vec<_> = entry
                    .map(|e| {
                        e.events
                            .iter()
                            .filter(|ev| ev.ts >= now - 86_400.0)
                            .collect()
                    })
                    .unwrap_or_default();
                cards.push(ProviderLimitCard {
                    provider: provider.into(),
                    kind: Some("local".into()),
                    recruited: is_active(provider) && lm.enabled,
                    model: Some(model),
                    size_gb: lm.size_gb,
                    tok_s: lm.tok_s,
                    calls_day: Some(calls.len()),
                    tokens_day: Some(calls.iter().map(|e| e.tokens).sum()),
                    last_note,
                    ..ProviderLimitCard::default()
                });
            }
            "openrouter" => {
                let quota: Option<OpenRouterQuota> = read_json(&tdir.join("openrouter_quota.json"));
                if quota.is_none() && !is_active(provider) && entry.is_none() {
                    continue; // never configured: keep the panel tidy
                }
                let q = quota.unwrap_or_default();
                let limit = q.limit.filter(|l| *l > 0);
                let used = match (q.used, limit, q.remaining) {
                    (Some(u), _, _) => u,
                    (None, Some(l), Some(r)) => {
                        l.saturating_sub(u64::try_from(r.max(0)).unwrap_or(0))
                    }
                    _ => 0,
                };
                let pct_day =
                    limit.map_or(0.0, |l| round1((used as f64 / l as f64 * 100.0).min(100.0)));
                cards.push(ProviderLimitCard {
                    provider: provider.into(),
                    kind: Some("requests".into()),
                    recruited: is_active(provider),
                    model: Some(q.model.clone().unwrap_or_default()),
                    used_day: Some(used),
                    limit_day: limit,
                    remaining_day: q.remaining,
                    pct_day: Some(pct_day),
                    checked_at: q.checked_at.clone().or(q.ts.clone()),
                    quota_blocked: entry.is_some_and(|e| e.quota_blocked)
                        || q.remaining.is_some_and(|r| r <= 0),
                    last_note,
                    ..ProviderLimitCard::default()
                });
            }
            _ => {
                let default_entry = Default::default();
                let entry = entry.unwrap_or(&default_entry);
                let evts: Vec<_> = entry.events.iter().filter(|e| e.ts >= cutoff_7d).collect();
                let recent: Vec<_> = evts.iter().filter(|e| e.ts >= cutoff_5h).collect();
                // Only what the provider itself reported counts; token counts are informational.
                let p5 = compute_window_pct(entry, "5h", FIVE_HOURS_SECS, now);
                let p7 = compute_window_pct(entry, "7d", SEVEN_DAYS_SECS, now);
                let bu = entry.blocked_until;
                let blocked = bu.is_some_and(|b| b > now)
                    || p5.unwrap_or(0.0) >= 100.0
                    || p7.unwrap_or(0.0) >= 100.0;
                let rep = entry.reported.clone().unwrap_or_default();
                cards.push(ProviderLimitCard {
                    provider: provider.into(),
                    recruited: is_active(provider),
                    pct_5h: p5,
                    pct_7d: p7,
                    resets_5h: rep.resets_5h,
                    resets_7d: rep.resets_7d,
                    source: rep.source,
                    used_5h_tokens: Some(recent.iter().map(|e| e.tokens).sum()),
                    used_7d_tokens: Some(evts.iter().map(|e| e.tokens).sum()),
                    calls_5h: Some(recent.len()),
                    quota_blocked: blocked,
                    blocked_until: if blocked { bu } else { None },
                    last_note,
                    ..ProviderLimitCard::default()
                });
            }
        }
    }
    cards
}

fn file_mtime(path: &Path) -> std::time::SystemTime {
    fs::metadata(path)
        .and_then(|m| m.modified())
        .unwrap_or(std::time::UNIX_EPOCH)
}

/// Orcha UI state: server heartbeat, recent command results, pending inbox, briefings and todos.
pub fn orcha_snapshot(project_dir: &Path) -> Value {
    let ui = ui_dir(project_dir);
    let beat = read_object(&ui.join("server.json")).unwrap_or_default();
    let beat_ts = beat.get("ts").cloned().unwrap_or(Value::Null);
    let alive = !beat.is_empty() && now_epoch() - as_f64(beat.get("ts")) < SERVER_BEAT_TTL_SECS;

    let mut results = Vec::new();
    let rdir = ui.join("results");
    if let Ok(entries) = fs::read_dir(&rdir) {
        let mut files: Vec<PathBuf> = entries
            .filter_map(Result::ok)
            .map(|e| e.path())
            .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("json"))
            .collect();
        files.sort_by_key(|p| std::cmp::Reverse(file_mtime(p)));
        for (i, f) in files.iter().take(RESULT_FILES_SHOWN).enumerate() {
            let mut r = read_object(f).unwrap_or_default();
            let mut out = str_of(r.get("output"));
            if out.chars().count() > RESULT_OUTPUT_MAX {
                out = shorten_output(
                    &out,
                    r.get("state").and_then(Value::as_str) == Some("running"),
                );
            }
            let len = out.chars().count();
            let shown = if i < RESULT_FILES_WITH_OUTPUT {
                out
            } else {
                String::new()
            };
            r.insert("output".into(), Value::String(shown));
            r.insert("output_len".into(), json!(len));
            results.push(Value::Object(r));
        }
        // Keep the results folder bounded: only the newest files survive.
        for f in files.iter().skip(RESULT_FILES_KEPT) {
            let _ = fs::remove_file(f);
        }
    }

    let briefings: Vec<Value> =
        read_json_list::<Value>(&team_dir(project_dir).join("briefings.json"))
            .into_iter()
            .filter(Value::is_object)
            .collect();
    let briefings: Vec<Value> = briefings[briefings.len().saturating_sub(20)..].to_vec();

    let mut pending: Vec<String> = fs::read_dir(ui.join("inbox"))
        .map(|rd| {
            rd.filter_map(Result::ok)
                .map(|e| e.path())
                .filter(|p| p.extension().and_then(|e| e.to_str()) == Some("json"))
                .filter_map(|p| p.file_stem().and_then(|s| s.to_str()).map(str::to_string))
                .collect()
        })
        .unwrap_or_default();
    pending.sort();

    json!({
        "server": if alive { Value::Object(beat) } else { Value::Null },
        "server_seen": beat_ts,
        "results": results,
        "pending": pending,
        "briefings": briefings,
        "todos": read_json_list::<Value>(&ui.join("todos.json")),
    })
}

/// The team roster for the UI panel: the server's last snapshot (`ui/roster.json`, written
/// by `/roster`), or a basic list from config.json while none exists yet.
/// Port of `orcha_roster()` in dashboard/03_orcha_channel.py.
pub fn orcha_roster(project_dir: &Path) -> Value {
    let cfg_raw = read_object(&team_dir(project_dir).join("config.json")).unwrap_or_default();
    let configured: Vec<String> = cfg_raw
        .get("active_providers")
        .and_then(Value::as_array)
        .map(|a| normalize_providers(a.iter().filter_map(Value::as_str)))
        .unwrap_or_default()
        .into_iter()
        .filter(|p| ALL_PROVIDERS.contains(&p.as_str()))
        .collect();
    let active_default = configured.is_empty();
    let active = if active_default {
        ["gemini", "claude", "opencode", "open_ai"]
            .map(String::from)
            .to_vec()
    } else {
        configured
    };
    let snapshot = read_object(&ui_dir(project_dir).join("roster.json")).filter(|snap| {
        snap.get("providers")
            .and_then(Value::as_array)
            .is_some_and(|p| !p.is_empty())
    });
    if let Some(mut snap) = snapshot {
        let provs = snap
            .get_mut("providers")
            .and_then(Value::as_array_mut)
            .into_iter()
            .flatten();
        for p in provs {
            let on = p
                .get("id")
                .and_then(Value::as_str)
                .is_some_and(|id| active.iter().any(|a| a == id));
            if let Some(o) = p.as_object_mut() {
                o.insert("active".into(), json!(on));
            }
        }
        let age = (now_epoch() - as_f64(snap.get("ts"))).max(0.0);
        snap.insert("active".into(), json!(active));
        snap.insert("active_default".into(), json!(active_default));
        snap.insert("age".into(), json!(age));
        return Value::Object(snap);
    }
    let providers: Vec<Value> = ALL_PROVIDERS
        .iter()
        .map(|pid| {
            let cli = Provider::parse(pid).map_or(*pid, Provider::default_cli);
            json!({"id": pid, "label": pid, "cli": cli,
                   "installed": on_path(cli),
                   "active": active.iter().any(|a| a == pid),
                   "reason": "", "models": [], "model": "", "model_key": ""})
        })
        .collect();
    json!({"providers": providers, "active": active, "active_default": active_default,
           "disabled": cfg_raw.get("disabled_models").cloned().unwrap_or(json!([])),
           "age": Value::Null, "fallback": true})
}

/// True when `cli` is an executable file somewhere on `PATH`.
fn on_path(cli: &str) -> bool {
    std::env::var_os("PATH")
        .is_some_and(|paths| std::env::split_paths(&paths).any(|dir| dir.join(cli).is_file()))
}

fn shorten_output(out: &str, running: bool) -> String {
    let chars: Vec<char> = out.chars().collect();
    if running {
        // Live: the newest part; reopen a code block cut in half.
        let tail: String = chars[chars.len() - RESULT_OUTPUT_MAX..].iter().collect();
        let reopen = if tail.matches("```").count() % 2 == 1 {
            "```\n"
        } else {
            ""
        };
        format!("{reopen}…\n{tail}")
    } else {
        let head: String = chars[..RESULT_OUTPUT_MAX].iter().collect();
        let close = if head.matches("```").count() % 2 == 1 {
            "\n```"
        } else {
            ""
        };
        format!("{head}{close}\n\n_… (shortened)_")
    }
}

/// `gh` is slow, so repository/PR/board info is fetched off the request path and cached.
#[derive(Clone)]
pub struct GitHubCache {
    enabled: bool,
    inner: Arc<Mutex<GitHubCacheInner>>,
}

#[derive(Default)]
struct GitHubCacheInner {
    entries: HashMap<PathBuf, (f64, GitHubInfo)>,
    busy: HashSet<PathBuf>,
}

impl GitHubCache {
    /// Board columns, agent PRs and backlog counts are refreshed at most once a minute.
    pub const LIVE_TTL_SECS: f64 = 60.0;

    pub fn new() -> Self {
        Self {
            enabled: true,
            inner: Arc::new(Mutex::new(GitHubCacheInner::default())),
        }
    }

    /// A cache that never shells out (tests, offline use); always reports `disabled`.
    pub fn disabled() -> Self {
        Self {
            enabled: false,
            ..Self::new()
        }
    }

    /// The cached info for `project_dir`; starts a background refresh when stale.
    pub fn get(&self, project_dir: &Path) -> GitHubInfo {
        if !self.enabled {
            return GitHubInfo {
                status: "disabled".into(),
                ..GitHubInfo::default()
            };
        }
        let key = project_dir.to_path_buf();
        let Ok(mut inner) = self.inner.lock() else {
            return GitHubInfo {
                status: "error".into(),
                ..GitHubInfo::default()
            };
        };
        let cached = inner.entries.get(&key).cloned();
        let stale = cached
            .as_ref()
            .is_none_or(|(at, _)| now_epoch() - at > Self::LIVE_TTL_SECS);
        if stale && inner.busy.insert(key.clone()) {
            let shared = Arc::clone(&self.inner);
            std::thread::spawn(move || {
                let info = fetch_github_info(&key);
                if let Ok(mut inner) = shared.lock() {
                    inner.entries.insert(key.clone(), (now_epoch(), info));
                    inner.busy.remove(&key);
                }
            });
        }
        cached.map(|(_, info)| info).unwrap_or_else(|| GitHubInfo {
            status: "loading".into(),
            ..GitHubInfo::default()
        })
    }
}

impl Default for GitHubCache {
    fn default() -> Self {
        Self::new()
    }
}

/// Adds `remaining`, `owner_alive`, `waiting` and a compact `issue_progress`; drops heavy fields.
fn summarize_checkpoint(mut cp: Map<String, Value>, now: f64) -> Value {
    let to_nums = |v: Option<&Value>| -> Vec<u64> {
        v.and_then(Value::as_array)
            .map(|a| a.iter().filter_map(as_u64).collect())
            .unwrap_or_default()
    };
    let done: HashSet<u64> = to_nums(cp.get("processed")).into_iter().collect();
    let remaining: Vec<u64> = to_nums(cp.get("selected_issues"))
        .into_iter()
        .filter(|n| !done.contains(n))
        .collect();
    cp.insert("remaining".into(), json!(remaining));

    let pid = cp
        .get("pid")
        .and_then(as_u64)
        .and_then(|p| u32::try_from(p).ok());
    let owner_alive = pid_alive(pid);
    cp.insert("owner_alive".into(), Value::Bool(owner_alive));
    let until = cp.get("break_until").and_then(Value::as_f64);
    let waiting = cp.get("state").and_then(Value::as_str) == Some(STATE_ON_BREAK)
        && until.is_some_and(|u| u > now)
        && owner_alive;
    cp.insert("waiting".into(), Value::Bool(waiting));

    for heavy in ["zed_context", "history", "local_task"] {
        cp.remove(heavy);
    }
    let mut progress: BTreeMap<String, Value> = match cp.remove("issues_progress") {
        Some(Value::Object(m)) => m.into_iter().collect(),
        _ => BTreeMap::new(),
    };
    if let Some(Value::Object(legacy)) = cp.remove("issue_progress") {
        if let Some(issue) = legacy.get("issue").filter(|v| !v.is_null()) {
            let key = match issue {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            };
            progress.entry(key).or_insert(Value::Object(legacy));
        }
    }
    let saved: Vec<&Value> = progress
        .values()
        .filter(|p| p.get("contract").is_some_and(Value::is_object))
        .collect();
    if let Some(first) = saved.first() {
        let done: usize = saved
            .iter()
            .map(|p| match p.get("completed") {
                Some(Value::Object(m)) => m.len(),
                Some(Value::Array(a)) => a.len(),
                _ => 0,
            })
            .sum();
        let total: usize = saved
            .iter()
            .map(|p| {
                p.get("contract")
                    .and_then(|c| c.get("subtasks"))
                    .and_then(Value::as_array)
                    .map_or(0, Vec::len)
            })
            .sum();
        cp.insert(
            "issue_progress".into(),
            json!({"issue": first.get("issue").cloned().unwrap_or(Value::Null), "done": done, "total": total}),
        );
    }
    Value::Object(cp)
}

/// The full overview served by `/api/state` and streamed by `/events`.
pub fn collect_project_telemetry(project_dir: &Path, github: &GitHubCache) -> Value {
    let tdir = team_dir(project_dir);
    let ldir = live_dir(project_dir);
    let now = now_epoch();

    let mut status_map = Map::new();
    status_map.insert("state".into(), json!("IDLE"));
    status_map.insert("phase".into(), json!("waiting"));
    status_map.insert("thinking_level".into(), json!("medium"));
    status_map.insert("agents".into(), json!([]));
    status_map.extend(read_object(&tdir.join("status.json")).unwrap_or_default());
    if let Some(horizon) = read_object(&tdir.join("horizon.json")) {
        if now - as_f64(horizon.get("ts")) < HORIZON_TTL_SECS {
            // The end-node that starts the next round.
            status_map.insert("horizon".into(), Value::Object(horizon));
        }
    }

    let mut config = Map::new();
    config.insert(
        "thinking_level".into(),
        status_map
            .get("thinking_level")
            .cloned()
            .unwrap_or(json!("medium")),
    );
    config.insert("providers_recruited".into(), json!(false));
    config.insert("active_providers".into(), json!([]));
    config.extend(read_object(&tdir.join("config.json")).unwrap_or_default());

    let string_list = |v: Option<&Value>| -> Vec<String> {
        v.and_then(Value::as_array)
            .map(|a| {
                a.iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect()
            })
            .unwrap_or_default()
    };
    let mut active = string_list(config.get("active_providers"));
    if active.is_empty() {
        active = string_list(status_map.get("active_providers"));
    }

    let mut status = Value::Object(status_map);
    flatten_lanes(&mut status);

    // Latest line per agent slot, for the network's speech bubbles.
    if let Some(agents) = status.get_mut("agents").and_then(Value::as_array_mut) {
        for agent in agents.iter_mut().filter_map(Value::as_object_mut) {
            let key = str_of(agent.get("key"));
            if !is_valid_slot(&key) {
                continue;
            }
            let tail = tail_text(&ldir.join(format!("{key}.log")), 4096);
            let last = tail.lines().map(str::trim).rfind(|ln| {
                !ln.is_empty() && !["📊", "✓", "✕", "▶"].iter().any(|p| ln.starts_with(p))
            });
            if let Some(line) = last {
                agent.insert("live_line".into(), Value::String(line.to_string()));
            }
            if agent.get("status").and_then(Value::as_str) == Some("running") {
                let acts = recent_acts(&ldir.join(format!("{key}.events.jsonl")), 6);
                agent.insert("acts".into(), Value::Array(acts));
            }
        }
    }

    let checkpoint = read_object(&tdir.join("run_checkpoint.json"))
        .filter(|m| !m.is_empty())
        .map(|m| summarize_checkpoint(m, now))
        .unwrap_or(Value::Null);

    json!({
        "project_name": project_dir.file_name().and_then(|n| n.to_str()).unwrap_or_default(),
        "project_path": project_dir.to_string_lossy(),
        "team_dir_exists": tdir.exists(),
        "server_time": chrono::Local::now().format("%Y-%m-%d %H:%M:%S").to_string(),
        "server_epoch": now,
        "dashboard_version": DASHBOARD_VERSION,
        "active_providers": active,
        "provider_limits": collect_provider_limits_at(project_dir, &active, now),
        "config": config,
        "status": status,
        "checkpoint": checkpoint,
        "scene": read_object(&tdir.join("scene.json")),
        "documents": list_documents(project_dir),
        "orcha": orcha_snapshot(project_dir),
        "goals": read_object(&tdir.join("goals.json")),
        "github": github.get(project_dir),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use orcha_core::state::atomic_write_json;

    fn project() -> tempfile::TempDir {
        let dir = tempfile::tempdir().expect("tempdir");
        fs::create_dir_all(dir.path().join(".agent-team/live")).expect("live dir");
        dir
    }

    #[test]
    fn flatten_lanes_prefixes_agents_and_links() {
        let mut status = json!({
            "phase": "waiting",
            "lanes": {
                "7": {
                    "started_at": "2026-01-01T10:00:00",
                    "issue_label": "#7 Fix", "issue_number": 7, "phase": "work", "state": "RUNNING",
                    "agents": [{"key": "dev", "status": "running"}, {"status": "no-key"}],
                    "interactions": [{"from": "zed", "to": "dev", "ts": 2.0}]
                },
                "9": {
                    "started_at": "2026-01-01T09:00:00", "log_prefix": "lane9-",
                    "issue_label": "#9 Docs", "issue_number": 9, "phase": "review", "state": "RUNNING",
                    "agents": [{"key": "rev"}],
                    "interactions": [{"from": "rev", "to": "zed", "ts": 1.0}]
                }
            }
        });
        flatten_lanes(&mut status);
        let keys: Vec<&str> = status["agents"]
            .as_array()
            .expect("agents")
            .iter()
            .filter_map(|a| a["key"].as_str())
            .collect();
        assert_eq!(keys, ["lane9-rev", "i7--dev"]);
        assert_eq!(status["agents"][1]["lane"], "7");
        assert_eq!(status["interactions"][0]["from"], "lane9-rev");
        assert_eq!(status["interactions"][0]["to"], "zed");
        assert_eq!(status["interactions"][1]["from"], "zed");
        assert_eq!(status["interactions"][1]["to"], "i7--dev");
        assert_eq!(status["lane_list"][0]["prefix"], "lane9-");
        assert!(status["lane_list"][0].get("agents").is_none());
        assert_eq!(status["issue_label"], "#9 Docs · #7 Fix");
        assert_eq!(status["issue_number"], 9);
        assert_eq!(status["phase"], "work");
    }

    #[test]
    fn flatten_lanes_single_lane_and_no_lanes() {
        let mut untouched = json!({"phase": "waiting", "agents": [{"key": "a"}]});
        flatten_lanes(&mut untouched);
        assert_eq!(
            untouched,
            json!({"phase": "waiting", "agents": [{"key": "a"}]})
        );

        let mut status = json!({"phase": "waiting", "lanes": {"3": {"issue_label": "#3", "issue_number": 3, "phase": ""}}});
        flatten_lanes(&mut status);
        assert_eq!(status["issue_label"], "#3");
        assert_eq!(status["phase"], "waiting");
        assert_eq!(status["agents"], json!([]));
    }

    #[test]
    fn flatten_lanes_keeps_only_newest_forty() {
        let lanes: Map<String, Value> = (0..45)
            .map(|i| {
                (
                    format!("{i}"),
                    json!({"started_at": format!("2026-01-01T10:{i:02}:00")}),
                )
            })
            .collect();
        let mut status = json!({"lanes": lanes});
        flatten_lanes(&mut status);
        let list = status["lane_list"].as_array().expect("lane list");
        assert_eq!(list.len(), 40);
        assert_eq!(list[0]["key"], "5");
    }

    #[test]
    fn agent_events_cursor_and_reset() {
        let dir = project();
        let live = dir.path().join(".agent-team/live");
        fs::write(
            live.join("dev.events.jsonl"),
            "{\"kind\":\"tool\",\"tool\":\"Read\"}\nnot json\n[1]\n{\"kind\":\"message\",\"text\":\"hi\"}\n",
        )
        .expect("write");
        let all = collect_agent_events(dir.path(), "dev", 0);
        assert_eq!(all["total"], 4);
        assert_eq!(all["reset"], false);
        assert_eq!(all["events"].as_array().map(Vec::len), Some(2));
        let tail = collect_agent_events(dir.path(), "dev", 3);
        assert_eq!(tail["events"][0]["text"], "hi");
        let beyond = collect_agent_events(dir.path(), "dev", 99);
        assert_eq!(beyond["reset"], true);
        assert_eq!(beyond["events"].as_array().map(Vec::len), Some(2));

        let bad = collect_agent_events(dir.path(), "../dev", 0);
        assert_eq!(bad["reset"], true);
        assert_eq!(bad["events"], json!([]));
        assert!(!is_valid_slot(".."));

        fs::write(live.join("old.log"), "line one\n\nline two\n").expect("write");
        let plain = collect_agent_events(dir.path(), "old", 0);
        assert_eq!(
            plain["events"][1],
            json!({"kind": "message", "text": "line two"})
        );
        assert_eq!(plain["reset"], true);
    }

    #[test]
    fn provider_limits_cards() {
        let dir = project();
        let tdir = dir.path().join(".agent-team");
        let now = 1_000_000.0;
        atomic_write_json(
            &tdir.join("provider_usage.json"),
            &json!({"providers": {
                "claude": {
                    "events": [{"ts": now - 60.0, "tokens": 100}, {"ts": now - 6.0 * 3600.0, "tokens": 50},
                               {"ts": now - 8.0 * 86_400.0, "tokens": 999}],
                    "reported": {"pct_5h": 42.26, "ts": now - 10.0},
                    "manual_7d_pct": 100.0
                },
                "gemini": {"blocked_until": now + 30.0, "last_note": "429"}
            }}),
        )
        .expect("usage");
        atomic_write_json(
            &tdir.join("openrouter_quota.json"),
            &json!({"limit": 50, "remaining": 10}),
        )
        .expect("quota");
        atomic_write_json(
            &tdir.join("local_model.json"),
            &json!({"model": "qwen", "enabled": true}),
        )
        .expect("local");

        let cards = collect_provider_limits_at(
            dir.path(),
            &["claude".to_string(), "local".to_string()],
            now,
        );
        let card = |p: &str| cards.iter().find(|c| c.provider == p).cloned();
        let claude = card("claude").expect("claude");
        assert!(claude.recruited);
        assert_eq!(claude.pct_5h, Some(42.3));
        assert_eq!(claude.pct_7d, Some(100.0));
        assert!(claude.quota_blocked);
        assert_eq!(claude.used_5h_tokens, Some(100));
        assert_eq!(claude.used_7d_tokens, Some(150));
        assert_eq!(claude.calls_5h, Some(1));
        let gemini = card("gemini").expect("gemini");
        assert!(gemini.quota_blocked);
        assert_eq!(gemini.blocked_until, Some(now + 30.0));
        assert_eq!(gemini.last_note, "429");
        let router = card("openrouter").expect("openrouter");
        assert_eq!(router.used_day, Some(40));
        assert_eq!(router.pct_day, Some(80.0));
        assert!(!router.quota_blocked);
        let local = card("local").expect("local");
        assert!(local.recruited);
        assert_eq!(local.model.as_deref(), Some("qwen"));
        assert!(card("open_ai").is_some_and(|c| !c.quota_blocked && c.pct_5h.is_none()));
    }

    #[test]
    fn project_telemetry_merges_status_checkpoint_and_live_lines() {
        let dir = project();
        let tdir = dir.path().join(".agent-team");
        atomic_write_json(
            &tdir.join("status.json"),
            &json!({"state": "RUNNING", "agents": [{"key": "dev", "status": "running"}, {"key": "../x"}],
                    "active_providers": ["claude"]}),
        )
        .expect("status");
        fs::write(
            tdir.join("live/dev.log"),
            "first\n✓ done\nlatest thought\n▶ start\n",
        )
        .expect("log");
        fs::write(
            tdir.join("live/dev.events.jsonl"),
            "{\"kind\":\"tool\",\"tool\":\"Edit\",\"text\":\"src/main.rs\",\"ts\":1}\n",
        )
        .expect("events");
        atomic_write_json(
            &tdir.join("run_checkpoint.json"),
            &json!({"state": "RUNNING", "selected_issues": [1, 2, 3], "processed": [2],
                    "history": [{"x": 1}], "zed_context": "big",
                    "issues_progress": {"1": {"issue": 1, "completed": {"a": 1},
                                              "contract": {"subtasks": [{}, {}]}}}}),
        )
        .expect("checkpoint");

        let snap = collect_project_telemetry(dir.path(), &GitHubCache::disabled());
        assert_eq!(snap["team_dir_exists"], true);
        assert_eq!(snap["dashboard_version"], DASHBOARD_VERSION);
        assert_eq!(snap["active_providers"], json!(["claude"]));
        assert_eq!(snap["status"]["phase"], "waiting");
        assert_eq!(snap["status"]["agents"][0]["live_line"], "latest thought");
        assert_eq!(snap["status"]["agents"][0]["acts"][0]["tool"], "Edit");
        assert!(snap["status"]["agents"][1].get("live_line").is_none());
        assert_eq!(snap["checkpoint"]["remaining"], json!([1, 3]));
        assert_eq!(snap["checkpoint"]["waiting"], false);
        assert!(snap["checkpoint"].get("history").is_none());
        assert!(snap["checkpoint"].get("zed_context").is_none());
        assert_eq!(
            snap["checkpoint"]["issue_progress"],
            json!({"issue": 1, "done": 1, "total": 2})
        );
        assert_eq!(snap["github"]["status"], "disabled");
        assert_eq!(snap["config"]["thinking_level"], "medium");
    }

    #[test]
    fn orcha_snapshot_shortens_outputs_and_lists_inbox() {
        let dir = project();
        let ui = dir.path().join(".agent-team/ui");
        fs::create_dir_all(ui.join("results")).expect("results");
        fs::create_dir_all(ui.join("inbox")).expect("inbox");
        fs::write(ui.join("inbox/b.json"), "{}").expect("inbox b");
        fs::write(ui.join("inbox/a.json"), "{}").expect("inbox a");
        let long = format!("```\n{}", "x".repeat(13_000));
        atomic_write_json(
            &ui.join("results/r1.json"),
            &json!({"state": "done", "output": long}),
        )
        .expect("result");
        atomic_write_json(&ui.join("server.json"), &json!({"ts": now_epoch()})).expect("beat");

        let snap = orcha_snapshot(dir.path());
        assert_eq!(snap["pending"], json!(["a", "b"]));
        assert!(snap["server"].is_object());
        let out = snap["results"][0]["output"].as_str().expect("output");
        assert!(out.ends_with("\n```\n\n_… (shortened)_"));
        assert_eq!(snap["todos"], json!([]));
    }

    #[test]
    fn orcha_roster_normalizes_active_and_reports_default() {
        let dir = project();
        let roster = orcha_roster(dir.path());
        assert_eq!(roster["active_default"], json!(true));
        assert_eq!(
            roster["active"],
            json!(["gemini", "claude", "opencode", "open_ai"])
        );

        atomic_write_json(
            &dir.path().join(".agent-team/config.json"),
            &json!({"active_providers": ["codex"]}),
        )
        .expect("config");
        let roster = orcha_roster(dir.path());
        assert_eq!(roster["fallback"], json!(true));
        assert_eq!(roster["active"], json!(["open_ai"]));
        assert_eq!(roster["active_default"], json!(false));

        let ui = dir.path().join(".agent-team/ui");
        fs::create_dir_all(&ui).expect("ui");
        atomic_write_json(
            &ui.join("roster.json"),
            &json!({"providers": [{"id": "open_ai"}, {"id": "claude"}], "ts": now_epoch()}),
        )
        .expect("roster");
        let roster = orcha_roster(dir.path());
        assert_eq!(roster["active"], json!(["open_ai"]));
        assert_eq!(roster["active_default"], json!(false));
        assert_eq!(roster["providers"][0]["active"], json!(true));
        assert_eq!(roster["providers"][1]["active"], json!(false));
    }
}
