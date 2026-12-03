use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::models::{
    ProviderReportedLimits, ProviderUsageEntry, ProviderUsageEvent, ProviderUsageFile,
};
use crate::state::{atomic_write_json, now_epoch, read_json, team_dir, StateResult};

pub const ALL_PROVIDERS: &[&str] = &[
    "gemini",
    "claude",
    "opencode",
    "open_ai",
    "openrouter",
    "local",
];

pub const DEFAULT_PROVIDERS: &[&str] = &["gemini", "claude", "open_ai"];

pub const FIVE_HOURS_SECS: f64 = 5.0 * 3600.0;
pub const SEVEN_DAYS_SECS: f64 = 7.0 * 86_400.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Provider {
    Gemini,
    Claude,
    OpenCode,
    OpenAi,
    OpenRouter,
    Local,
}

impl Provider {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Gemini => "gemini",
            Self::Claude => "claude",
            Self::OpenCode => "opencode",
            Self::OpenAi => "open_ai",
            Self::OpenRouter => "openrouter",
            Self::Local => "local",
        }
    }

    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim().to_lowercase().replace('-', "_").as_str() {
            "gemini" | "google" | "agy" => Some(Self::Gemini),
            "claude" | "anthropic" | "claude_code" => Some(Self::Claude),
            "opencode" | "open_code" => Some(Self::OpenCode),
            "open_ai" | "openai" | "codex" => Some(Self::OpenAi),
            "openrouter" | "open_router" => Some(Self::OpenRouter),
            "local" | "ollama" => Some(Self::Local),
            _ => None,
        }
    }

    pub fn default_cli(self) -> &'static str {
        match self {
            Self::Gemini => "agy",
            Self::Claude => "claude",
            Self::OpenCode => "opencode",
            Self::OpenAi => "codex",
            Self::OpenRouter => "opencode",
            Self::Local => "ollama",
        }
    }
}

pub fn normalize_providers<I, S>(raw: I) -> Vec<String>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for item in raw {
        if let Some(p) = Provider::parse(item.as_ref()) {
            let name = p.as_str().to_string();
            if seen.insert(name.clone()) {
                out.push(name);
            }
        }
    }
    out
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ThinkingLevel {
    Low,
    Medium,
    High,
}

impl ThinkingLevel {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_lowercase().as_str() {
            "low" => Self::Low,
            "high" => Self::High,
            _ => Self::Medium,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Low => "low",
            Self::Medium => "medium",
            Self::High => "high",
        }
    }
}

pub fn thinking_guidance(level: &str) -> &'static str {
    match ThinkingLevel::parse(level) {
        ThinkingLevel::Low => {
            "THINKING LEVEL = LOW: Keep reasoning concise, direct, and fast. \
             Avoid long exploratory detours; focus on clear minimal changes."
        }
        ThinkingLevel::High => {
            "THINKING LEVEL = HIGH: Perform thorough multi-step analysis, check edge cases, \
             verify invariants and file boundaries carefully, and provide complete verification notes."
        }
        ThinkingLevel::Medium => {
            "THINKING LEVEL = MEDIUM: Balance clear reasoning with practical speed; \
             verify key assumptions and acceptance criteria without over-complicating."
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PersonaSpec {
    pub key: &'static str,
    pub title: &'static str,
    pub brief: &'static str,
}

pub const PERSONAS: &[PersonaSpec] = &[
    PersonaSpec {
        key: "developer",
        title: "Developer",
        brief: "You implement features and fixes. Keep the change minimal and idiomatic for this codebase, \
                follow existing patterns, and run the relevant build/lint/tests before you finish.",
    },
    PersonaSpec {
        key: "designer",
        title: "Designer",
        brief: "You own UI and UX: layout, styles, markup, accessibility (labels, contrast, focus, keyboard), \
                responsive behaviour and copy. Reuse the existing design tokens/components; check the result \
                in a real browser (Playwright screenshot) when a UI is involved.",
    },
    PersonaSpec {
        key: "optimizer",
        title: "Optimizer",
        brief: "You improve performance and code quality: remove duplication, simplify, fix N+1 queries, slow \
                loops and heavy assets, tighten types. Behaviour must stay identical; prove it with the existing \
                tests and mention measurable effects where you can.",
    },
    PersonaSpec {
        key: "tester",
        title: "Tester",
        brief: "You own verification: write or extend automated tests (unit, integration, e2e) that cover the \
                acceptance criteria and edge cases, run them, and fix only what the tests reveal inside your paths.",
    },
    PersonaSpec {
        key: "guardian",
        title: "Guardian",
        brief: "You own security and robustness: input validation, sanitising/escaping output, nonces/capabilities, \
                authz checks, secrets, safe error handling. Follow the platform's security APIs; never weaken checks.",
    },
    PersonaSpec {
        key: "writer",
        title: "Writer",
        brief: "You own documentation and wording: READMEs, changelogs, inline docs, translations and user-facing \
                text. Be precise and concise, and keep examples runnable.",
    },
    PersonaSpec {
        key: "integrator",
        title: "Integrator",
        brief: "You own data, configuration and plumbing: schemas and migrations, APIs and hooks, build/CI config \
                and dependencies. Keep changes backwards compatible and reversible.",
    },
    PersonaSpec {
        key: "mentor",
        title: "Mentor",
        brief: "You guide a small local model: break the task into tiny anchored steps, verify its diff, and hand off cleanly.",
    },
];

pub const DEFAULT_PERSONA: &str = "developer";

pub fn persona_spec(key: Option<&str>) -> &'static PersonaSpec {
    let want = key.unwrap_or(DEFAULT_PERSONA);
    PERSONAS
        .iter()
        .find(|p| p.key == want)
        .unwrap_or(&PERSONAS[0])
}

pub fn persona_title(persona: Option<&str>) -> &'static str {
    persona_spec(persona).title
}

pub fn persona_brief(persona: Option<&str>) -> &'static str {
    persona_spec(persona).brief
}

pub fn infer_persona(
    explicit: Option<&str>,
    instructions: &str,
    acceptance_criteria: &str,
    allowed_paths: &[String],
) -> &'static str {
    if let Some(raw) = explicit {
        let cleaned: String = raw
            .to_lowercase()
            .chars()
            .filter(|c| c.is_ascii_alphabetic())
            .collect();
        let mapped = match cleaned.as_str() {
            "security" => "guardian",
            "qa" => "tester",
            "docs" | "documentation" => "writer",
            "performance" | "refactor" => "optimizer",
            "ux" | "ui" | "frontend" => "designer",
            "backend" => "developer",
            "devops" | "data" => "integrator",
            other => other,
        };
        if let Some(spec) = PERSONAS.iter().find(|p| p.key == mapped) {
            return spec.key;
        }
    }

    let text = format!("{instructions} {acceptance_criteria}").to_lowercase();
    let hints: &[(&str, &str, &str)] = &[
        (
            "tester",
            r"(?i)\b(tests?|testing|tested|specs?|e2e|playwright|phpunit|jest|vitest|cypress|coverage|regressions?|assert\w*)\b",
            r"(?i)(^|/)(tests?|__tests__|spec|e2e)(/|$)|\.(test|spec)\.[a-z]+$|Test\.php$",
        ),
        (
            "guardian",
            r"(?i)\b(secur\w*|xss|csrf|nonces?|saniti[sz]\w*|escap\w*|injection|permissions?|capabilit\w*|authori[sz]\w*|vulnerab\w*|harden\w*)",
            r"(?i)(^|/)(security|auth)(/|$)",
        ),
        (
            "designer",
            r"(?i)\b(ui|ux|design\w*|layouts?|css|scss|\w*styl\w*|responsive|accessib\w*|a11y|icons?|colou?rs?|contrast|fonts?|typograph\w*|modals?|buttons?|dark mode|animation\w*|spacing)\b",
            r"(?i)\.(css|scss|sass|less|svg|vue|svelte)$|(^|/)(templates?|views?|components?|styles?|assets)(/|$)",
        ),
        (
            "optimizer",
            r"(?i)\b(optimi[sz]\w*|performance|perf|speed\w*|slow\w*|faster|cach\w*|refactor\w*|clean ?up|duplicat\w*|complexity|memory|n\+1|lint\w*)",
            r"^$",
        ),
        (
            "writer",
            r"(?i)\b(docs?|documentation|documented|readme|changelog|translat\w*|i18n|l10n|wording|copy ?text|typos?)\b",
            r"(?i)\.(md|mdx|rst|po|pot)$|(^|/)(docs?|languages)(/|$)|readme|changelog",
        ),
        (
            "integrator",
            r"(?i)\b(migrations?|schemas?|database|endpoints?|webhooks?|rest api|cron|config\w*|ci|pipelines?|dependenc\w*|composer|package\.json)\b",
            r"(?i)(^|/)(migrations?|\.github|config)(/|$)|(composer|package)\.json$|\.(ya?ml|sql)$",
        ),
    ];

    let mut best = DEFAULT_PERSONA;
    let mut best_score: usize = 0;

    for (persona, text_rx, path_rx) in hints {
        let text_re = match Regex::new(text_rx) {
            Ok(re) => re,
            Err(_) => continue,
        };
        let path_re = match Regex::new(path_rx) {
            Ok(re) => re,
            Err(_) => continue,
        };
        let path_hits = allowed_paths.iter().filter(|p| path_re.is_match(p)).count();
        let text_hits = text_re.find_iter(&text).count();
        let score = 2 * path_hits + text_hits;
        if score > best_score {
            best = persona;
            best_score = score;
        }
    }

    if best_score >= 2 {
        best
    } else {
        DEFAULT_PERSONA
    }
}

/// Compute effective window utilization percentage (0.0..=100.0) for a 5h or 7d window.
pub fn compute_window_pct(
    entry: &ProviderUsageEntry,
    window: &str,
    window_secs: f64,
    now: f64,
) -> Option<f64> {
    let manual = match window {
        "5h" => entry.manual_5h_pct,
        "7d" => entry.manual_7d_pct,
        _ => None,
    };
    if let Some(m) = manual {
        return Some((m * 10.0).round() / 10.0);
    }

    let rep = entry.reported.as_ref()?;
    let (pct, resets) = match window {
        "5h" => (rep.pct_5h, rep.resets_5h),
        "7d" => (rep.pct_7d, rep.resets_7d),
        _ => (None, None),
    };
    let pct_val = pct?;
    let rounded = (pct_val * 10.0).round() / 10.0;

    if let Some(reset_at) = resets {
        if reset_at > 0.0 {
            return Some(if reset_at > now { rounded } else { 0.0 });
        }
    }

    let reported_ts = rep.ts.unwrap_or(0.0);
    if now - reported_ts < window_secs {
        Some(rounded)
    } else {
        None
    }
}

/// Extract 5h/7d rate-limit utilization and reset epochs from a provider JSON object.
pub fn extract_rate_limits(obj: &Value, now: f64) -> ProviderReportedLimits {
    let mut out = ProviderReportedLimits {
        ts: Some(now),
        ..ProviderReportedLimits::default()
    };
    walk_rate_limits(obj, "", now, &mut out);
    out
}

fn walk_rate_limits(val: &Value, key: &str, now: f64, out: &mut ProviderReportedLimits) {
    match val {
        Value::Object(map) => {
            if let Some(win) = classify_window(key, map) {
                if let Some(pct) = extract_pct(map) {
                    let reset = extract_reset(map, now);
                    match win {
                        "5h" => {
                            out.pct_5h = Some(pct);
                            if reset.is_some() {
                                out.resets_5h = reset;
                            }
                        }
                        "7d" => {
                            out.pct_7d = Some(pct);
                            if reset.is_some() {
                                out.resets_7d = reset;
                            }
                        }
                        _ => {}
                    }
                }
            }
            for (k, sub) in map {
                walk_rate_limits(sub, k, now, out);
            }
        }
        Value::Array(items) => {
            for item in items {
                walk_rate_limits(item, key, now, out);
            }
        }
        _ => {}
    }
}

fn classify_window(name: &str, map: &serde_json::Map<String, Value>) -> Option<&'static str> {
    let lower = name.to_lowercase();
    if lower.contains("5h") || lower.contains("five_hour") || lower.contains("primary") {
        return Some("5h");
    }
    if lower.contains("7d")
        || lower.contains("seven_day")
        || lower.contains("weekly")
        || lower.contains("secondary")
    {
        return Some("7d");
    }
    if let Some(mins) = map
        .get("window_minutes")
        .or_else(|| map.get("windowMinutes"))
        .and_then(Value::as_f64)
    {
        if (mins - 300.0).abs() < 60.0 {
            return Some("5h");
        }
        if mins >= 6.0 * 1440.0 {
            return Some("7d");
        }
    }
    None
}

fn extract_pct(map: &serde_json::Map<String, Value>) -> Option<f64> {
    for k in [
        "used_percent",
        "usedPercent",
        "utilization",
        "percent",
        "pct",
    ] {
        if let Some(v) = map.get(k).and_then(Value::as_f64) {
            let normalized = if v <= 1.0 && k == "utilization" {
                v * 100.0
            } else {
                v
            };
            return Some(normalized.clamp(0.0, 100.0));
        }
    }
    None
}

fn extract_reset(map: &serde_json::Map<String, Value>, now: f64) -> Option<f64> {
    for k in ["resets_at", "resetsAt", "reset_at", "resetAt"] {
        if let Some(val) = map.get(k) {
            if let Some(num) = val.as_f64() {
                return Some(if num > 1e12 { num / 1000.0 } else { num });
            }
            if let Some(s) = val.as_str() {
                if let Ok(dt) = chrono::DateTime::parse_from_rfc3339(s) {
                    return Some(dt.timestamp() as f64);
                }
            }
        }
    }
    for k in ["resets_in_seconds", "reset_in_seconds", "retry_after"] {
        if let Some(secs) = map.get(k).and_then(Value::as_f64) {
            if secs > 0.0 {
                return Some(now + secs);
            }
        }
    }
    None
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct QuotaPressure {
    pub level: String,
    pub max_ratio: f64,
    pub avoid_heavy: bool,
    pub stop_sweep: bool,
}

pub fn evaluate_quota_pressure(
    pct_5h: Option<f64>,
    pct_7d: Option<f64>,
    guard_pct: f64,
) -> QuotaPressure {
    let max_pct = pct_5h.unwrap_or(0.0).max(pct_7d.unwrap_or(0.0));
    let ratio = (max_pct / 100.0).clamp(0.0, 1.0);
    let threshold = guard_pct.clamp(1.0, 100.0);

    let level = if max_pct >= 95.0 {
        "critical"
    } else if max_pct >= threshold {
        "high"
    } else if max_pct >= threshold * 0.75 {
        "elevated"
    } else {
        "ok"
    };

    QuotaPressure {
        level: level.to_string(),
        max_ratio: (ratio * 1000.0).round() / 1000.0,
        avoid_heavy: max_pct >= threshold * 0.75,
        stop_sweep: max_pct >= threshold,
    }
}

/// Infer a cooldown epoch from a CLI error message (e.g. `retry after 120s`, `try again in 15 minutes`).
pub fn blocked_until_from_error(text: &str, now: f64) -> f64 {
    let lower = text.to_lowercase();
    if let Ok(re) = Regex::new(
        r"(?:retry[- ]?after|try again in|wait)\s+(\d+)\s*(s|sec|secs|seconds|m|min|mins|minutes|h|hr|hrs|hours)?",
    ) {
        if let Some(caps) = re.captures(&lower) {
            if let Some(num) = caps.get(1).and_then(|m| m.as_str().parse::<f64>().ok()) {
                let unit = caps.get(2).map(|m| m.as_str()).unwrap_or("s");
                let mult = if unit.starts_with('h') {
                    3600.0
                } else if unit.starts_with('m') {
                    60.0
                } else {
                    1.0
                };
                return now + (num * mult).clamp(30.0, 24.0 * 3600.0);
            }
        }
    }
    now + 300.0
}

pub fn provider_usage_path(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join("provider_usage.json")
}

pub fn load_provider_usage(project_dir: &Path) -> ProviderUsageFile {
    read_json(&provider_usage_path(project_dir)).unwrap_or_default()
}

pub fn record_provider_usage(
    project_dir: &Path,
    provider: &str,
    tokens_used: u64,
    status: &str,
    note: &str,
) -> StateResult<()> {
    let path = provider_usage_path(project_dir);
    let mut usage = load_provider_usage(project_dir);
    let now = now_epoch();
    let cutoff = now - SEVEN_DAYS_SECS;

    let entry = usage.providers.entry(provider.to_string()).or_default();
    entry.events.retain(|e| e.ts >= cutoff);
    entry.events.push(ProviderUsageEvent {
        ts: now,
        tokens: tokens_used,
        status: Some(status.to_string()),
        note: if note.is_empty() {
            None
        } else {
            Some(note.to_string())
        },
    });
    if !note.is_empty() {
        entry.last_note = note.to_string();
    }
    atomic_write_json(&path, &usage)
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct EndpointState {
    pub provider: String,
    pub available: bool,
    pub blocked_until: Option<f64>,
    pub consecutive_failures: u32,
    pub last_error: Option<String>,
}

impl EndpointState {
    pub fn new(provider: impl Into<String>) -> Self {
        Self {
            provider: provider.into(),
            available: true,
            blocked_until: None,
            consecutive_failures: 0,
            last_error: None,
        }
    }

    pub fn is_usable(&self, now: f64) -> bool {
        if !self.available {
            return false;
        }
        self.blocked_until.map(|u| u <= now).unwrap_or(true)
    }
}

#[derive(Debug, Clone, Default)]
pub struct EndpointPool {
    endpoints: BTreeMap<String, EndpointState>,
    order: Vec<String>,
    cursor: usize,
}

impl EndpointPool {
    pub fn new<I, S>(providers: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: AsRef<str>,
    {
        let normalized = normalize_providers(providers);
        let mut endpoints = BTreeMap::new();
        for p in &normalized {
            endpoints.insert(p.clone(), EndpointState::new(p.clone()));
        }
        Self {
            endpoints,
            order: normalized,
            cursor: 0,
        }
    }

    pub fn providers(&self) -> &[String] {
        &self.order
    }

    pub fn get(&self, provider: &str) -> Option<&EndpointState> {
        self.endpoints.get(provider)
    }

    pub fn recruit(&mut self, provider: &str) -> Option<String> {
        let p = Provider::parse(provider)?.as_str().to_string();
        if !self.endpoints.contains_key(&p) {
            self.endpoints
                .insert(p.clone(), EndpointState::new(p.clone()));
            self.order.push(p.clone());
        } else if let Some(st) = self.endpoints.get_mut(&p) {
            st.available = true;
            st.blocked_until = None;
        }
        Some(p)
    }

    pub fn dismiss(&mut self, provider: &str) -> Option<String> {
        let p = Provider::parse(provider)?.as_str().to_string();
        if self.endpoints.remove(&p).is_some() {
            self.order.retain(|item| item != &p);
            if self.cursor >= self.order.len() {
                self.cursor = 0;
            }
            Some(p)
        } else {
            None
        }
    }

    pub fn mark_blocked(&mut self, provider: &str, until: f64, error: Option<String>) {
        if let Some(st) = self.endpoints.get_mut(provider) {
            st.blocked_until = Some(until);
            st.consecutive_failures += 1;
            st.last_error = error;
        }
    }

    pub fn mark_success(&mut self, provider: &str) {
        if let Some(st) = self.endpoints.get_mut(provider) {
            st.blocked_until = None;
            st.consecutive_failures = 0;
            st.last_error = None;
        }
    }

    pub fn next_available(&mut self, now: f64) -> Option<String> {
        let len = self.order.len();
        if len == 0 {
            return None;
        }
        for offset in 0..len {
            let idx = (self.cursor + offset) % len;
            let name = &self.order[idx];
            if self
                .endpoints
                .get(name)
                .map(|e| e.is_usable(now))
                .unwrap_or(false)
            {
                self.cursor = (idx + 1) % len;
                return Some(name.clone());
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn provider_normalization_maps_aliases_and_deduplicates() {
        let norm = normalize_providers(["codex", "claude", "open_ai", "agy", "unknown", "local"]);
        assert_eq!(norm, vec!["open_ai", "claude", "gemini", "local"]);
    }

    #[test]
    fn window_pct_respects_manual_override_and_reset_expiry() {
        let now = 1_700_000_000.0;
        let mut entry = ProviderUsageEntry {
            reported: Some(ProviderReportedLimits {
                pct_5h: Some(64.26),
                resets_5h: Some(now + 1800.0),
                pct_7d: Some(25.0),
                resets_7d: Some(now - 10.0),
                source: Some("cli".to_string()),
                ts: Some(now - 60.0),
            }),
            ..ProviderUsageEntry::default()
        };

        assert_eq!(
            compute_window_pct(&entry, "5h", FIVE_HOURS_SECS, now),
            Some(64.3)
        );
        // 7d reset timestamp already passed => 0.0
        assert_eq!(
            compute_window_pct(&entry, "7d", SEVEN_DAYS_SECS, now),
            Some(0.0)
        );

        entry.manual_5h_pct = Some(12.34);
        assert_eq!(
            compute_window_pct(&entry, "5h", FIVE_HOURS_SECS, now),
            Some(12.3)
        );
    }

    #[test]
    fn extract_rate_limits_parses_nested_windows() {
        let now = 1_700_000_000.0;
        let payload = json!({
            "rate_limits": {
                "primary": { "used_percent": 42.5, "resets_in_seconds": 3600 },
                "weekly": { "utilization": 0.85, "resets_at": now + 86400.0 }
            }
        });
        let limits = extract_rate_limits(&payload, now);
        assert_eq!(limits.pct_5h, Some(42.5));
        assert_eq!(limits.resets_5h, Some(now + 3600.0));
        assert_eq!(limits.pct_7d, Some(85.0));
        assert_eq!(limits.resets_7d, Some(now + 86400.0));
    }

    #[test]
    fn quota_pressure_and_error_cooldown() {
        let p_ok = evaluate_quota_pressure(Some(30.0), Some(40.0), 80.0);
        assert_eq!(p_ok.level, "ok");
        assert!(!p_ok.stop_sweep);

        let p_high = evaluate_quota_pressure(Some(82.0), Some(40.0), 80.0);
        assert_eq!(p_high.level, "high");
        assert!(p_high.stop_sweep);

        let now = 1_700_000_000.0;
        assert_eq!(
            blocked_until_from_error("Rate limit: try again in 15 minutes", now),
            now + 900.0
        );
        assert_eq!(
            blocked_until_from_error("429 Too Many Requests", now),
            now + 300.0
        );
    }

    #[test]
    fn endpoint_pool_rotates_and_skips_blocked_providers() {
        let now = 1_700_000_000.0;
        let mut pool = EndpointPool::new(["claude", "gemini", "codex"]);
        assert_eq!(pool.next_available(now).as_deref(), Some("claude"));
        assert_eq!(pool.next_available(now).as_deref(), Some("gemini"));

        pool.mark_blocked("open_ai", now + 600.0, Some("429".to_string()));
        // Skips open_ai and wraps to claude
        assert_eq!(pool.next_available(now).as_deref(), Some("claude"));

        pool.mark_success("open_ai");
        assert_eq!(pool.dismiss("gemini").as_deref(), Some("gemini"));
        assert_eq!(pool.recruit("local").as_deref(), Some("local"));
        assert_eq!(pool.providers(), &["claude", "open_ai", "local"]);
    }

    #[test]
    fn persona_inference_and_thinking_guidance() {
        assert_eq!(
            infer_persona(
                None,
                "Add unit tests and coverage",
                "tests pass",
                &["tests/foo.rs".to_string()]
            ),
            "tester"
        );
        assert_eq!(
            infer_persona(Some("security"), "anything", "", &[]),
            "guardian"
        );
        assert!(thinking_guidance("high").contains("THINKING LEVEL = HIGH"));
        assert!(thinking_guidance("low").contains("THINKING LEVEL = LOW"));
        assert!(thinking_guidance("unknown").contains("THINKING LEVEL = MEDIUM"));
    }
}
