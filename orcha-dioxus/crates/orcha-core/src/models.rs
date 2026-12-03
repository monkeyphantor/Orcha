use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const STATE_IDLE: &str = "IDLE";
pub const STATE_RUNNING: &str = "RUNNING";
pub const STATE_INTERRUPTED: &str = "INTERRUPTED";
pub const STATE_ON_BREAK: &str = "ON_BREAK";
pub const STATE_COMPLETED: &str = "COMPLETED";
pub const STATE_FAILED: &str = "FAILED";
pub const STATE_CANCELLED: &str = "CANCELLED";

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct RecentAct {
    pub kind: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ts: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct AgentSlot {
    pub key: String,
    pub role: String,
    pub agent: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub persona: Option<String>,
    pub task: String,
    pub status: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub lane: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub started_at: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub finished_at: Option<f64>,
    pub ctx_used: u64,
    pub ctx_max: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub live_line: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub acts: Option<Vec<RecentAct>>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

impl Default for AgentSlot {
    fn default() -> Self {
        Self {
            key: String::new(),
            role: String::new(),
            agent: String::new(),
            persona: None,
            task: "Idle".to_string(),
            status: "pending".to_string(),
            lane: None,
            model: None,
            started_at: None,
            finished_at: None,
            ctx_used: 0,
            ctx_max: 128_000,
            live_line: None,
            acts: None,
            extra: BTreeMap::new(),
        }
    }
}

impl AgentSlot {
    pub fn elapsed_seconds(&self, now: f64) -> Option<f64> {
        let start = self.started_at?;
        let end = self.finished_at.unwrap_or(now);
        Some((end - start).max(0.0))
    }

    pub fn elapsed_str(&self, now: f64) -> String {
        match self.elapsed_seconds(now) {
            Some(secs) => format!("{secs:.1}s"),
            None => "—".to_string(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct InteractionLink {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub from: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub to: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub lane: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ts: Option<f64>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct LaneStatus {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub key: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub state: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub phase: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue_number: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue_label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub log_prefix: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    pub agents: Vec<AgentSlot>,
    pub interactions: Vec<InteractionLink>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct LaneSummary {
    pub key: String,
    pub prefix: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub state: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub phase: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue_number: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue_label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct HorizonInfo {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ts: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct StatusSnapshot {
    pub project_name: String,
    pub project_path: String,
    pub state: String,
    pub phase: String,
    pub thinking_level: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pid: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub interrupted_reason: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue_label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue_number: Option<u64>,
    pub active_providers: Vec<String>,
    pub agents: Vec<AgentSlot>,
    pub interactions: Vec<InteractionLink>,
    pub lanes: BTreeMap<String, LaneStatus>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub lane_list: Vec<LaneSummary>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub horizon: Option<HorizonInfo>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

impl Default for StatusSnapshot {
    fn default() -> Self {
        Self {
            project_name: String::new(),
            project_path: String::new(),
            state: STATE_IDLE.to_string(),
            phase: "waiting".to_string(),
            thinking_level: "medium".to_string(),
            pid: None,
            updated_at: None,
            interrupted_reason: None,
            issue_label: None,
            issue_number: None,
            active_providers: Vec::new(),
            agents: Vec::new(),
            interactions: Vec::new(),
            lanes: BTreeMap::new(),
            lane_list: Vec::new(),
            horizon: None,
            extra: BTreeMap::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct CheckpointHistoryEntry {
    pub timestamp: String,
    pub state: String,
    pub processed: Vec<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub event: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct IssueProgressSummary {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue: Option<u64>,
    pub done: usize,
    pub total: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct Checkpoint {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub run_id: Option<String>,
    pub state: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pid: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    pub selected_issues: Vec<u64>,
    pub processed: Vec<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub remaining: Option<Vec<u64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub break_until: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub owner_alive: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub waiting: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue_progress: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issues_progress: Option<BTreeMap<String, Value>>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub history: Vec<CheckpointHistoryEntry>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct SessionPromptEntry {
    pub timestamp: String,
    pub prompt: String,
    pub command: String,
    pub has_zed_context: bool,
    pub thinking_level: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct SessionEventEntry {
    pub timestamp: String,
    pub state: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pid: Option<u32>,
    #[serde(flatten)]
    pub details: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct SessionRecord {
    pub session_id: String,
    pub cwd: String,
    pub created_at: String,
    pub updated_at: String,
    pub prompts: Vec<SessionPromptEntry>,
    pub events: Vec<SessionEventEntry>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_status: Option<SessionEventEntry>,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum BreakAction {
    Break,
    ResumeNow,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct BreakRequest {
    pub action: BreakAction,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub until: Option<f64>,
    pub source: String,
    #[serde(default = "default_true")]
    pub quick: bool,
    pub requested_at: f64,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct TodoItem {
    pub id: String,
    pub text: String,
    pub done: bool,
    pub created: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub done_at: Option<f64>,
    pub tag: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub briefed: Option<f64>,
    #[serde(default)]
    pub local: bool,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct TeamConfig {
    pub thinking_level: String,
    pub providers_recruited: bool,
    pub active_providers: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub quota_guard: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub autopush: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub todos_to_issues: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub thoughts: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub thought_model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub local_model: Option<String>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

impl Default for TeamConfig {
    fn default() -> Self {
        Self {
            thinking_level: "medium".to_string(),
            providers_recruited: false,
            active_providers: Vec::new(),
            quota_guard: None,
            autopush: None,
            todos_to_issues: None,
            thoughts: None,
            thought_model: None,
            local_model: None,
            extra: BTreeMap::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct ProviderUsageEvent {
    pub ts: f64,
    pub tokens: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub status: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct ProviderReportedLimits {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pct_5h: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pct_7d: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub resets_5h: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub resets_7d: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ts: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct ProviderUsageEntry {
    pub events: Vec<ProviderUsageEvent>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reported: Option<ProviderReportedLimits>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub manual_5h_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub manual_7d_pct: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub blocked_until: Option<f64>,
    #[serde(default)]
    pub quota_blocked: bool,
    #[serde(default)]
    pub last_note: String,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct ProviderUsageFile {
    pub providers: BTreeMap<String, ProviderUsageEntry>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct LocalModelInfo {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub size_gb: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tok_s: Option<f64>,
    #[serde(default = "default_true")]
    pub enabled: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct OpenRouterQuota {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub limit: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub remaining: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub used: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub checked_at: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ts: Option<Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct ProviderLimitCard {
    pub provider: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    pub recruited: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub size_gb: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tok_s: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub calls_day: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tokens_day: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub used_day: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub limit_day: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub remaining_day: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pct_day: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub checked_at: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pct_5h: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pct_7d: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub resets_5h: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub resets_7d: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub used_5h_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub used_7d_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub calls_5h: Option<usize>,
    pub quota_blocked: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub blocked_until: Option<f64>,
    pub last_note: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct HeartbeatState {
    pub state: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ago: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub host: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct GitHubIssueItem {
    pub number: u64,
    pub title: String,
    pub url: String,
    pub state: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub heartbeat: Option<HeartbeatState>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub labels: Option<Vec<String>>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct GitHubBoardColumn {
    pub name: String,
    pub items: Vec<GitHubIssueItem>,
    pub total: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct GitHubBoardColumns {
    pub source: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub number: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
    pub columns: Vec<GitHubBoardColumn>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct AgentPr {
    pub number: u64,
    pub title: String,
    pub url: String,
    #[serde(rename = "isDraft")]
    pub is_draft: bool,
    #[serde(rename = "headRefName")]
    pub head_ref_name: String,
    #[serde(rename = "updatedAt")]
    pub updated_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct GitHubInfo {
    pub status: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name_with_owner: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub url: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub private: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub default_branch: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub stars: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub homepage: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agent_prs: Option<Vec<AgentPr>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issues: Option<GitHubBoardColumns>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub todo_count: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub in_review_count: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct DocumentInfo {
    pub name: String,
    pub title: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub issue: Option<String>,
    pub size: u64,
    pub updated_at: f64,
    pub authors: Vec<Value>,
    pub excerpt: String,
    pub archived: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DocumentContent {
    pub name: String,
    pub content: String,
    pub updated_at: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct UiCommandEntry {
    pub id: String,
    pub command: String,
    pub args: String,
    pub ts: f64,
    pub source: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct OrchaSnapshot {
    pub server: Option<Value>,
    pub server_seen: Option<f64>,
    pub results: Vec<Value>,
    pub pending: Vec<String>,
    pub briefings: Vec<Value>,
    pub todos: Vec<TodoItem>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct TelemetrySnapshot {
    pub project_name: String,
    pub project_path: String,
    pub team_dir_exists: bool,
    pub server_time: String,
    pub server_epoch: f64,
    pub dashboard_version: String,
    pub active_providers: Vec<String>,
    pub provider_limits: Vec<ProviderLimitCard>,
    pub config: TeamConfig,
    pub status: StatusSnapshot,
    pub checkpoint: Option<Checkpoint>,
    pub scene: Option<Value>,
    pub documents: Vec<DocumentInfo>,
    pub orcha: OrchaSnapshot,
    pub goals: Option<Value>,
    pub github: GitHubInfo,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
#[serde(default)]
pub struct NormalizedEvent {
    pub kind: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ok: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub context: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub output: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub usd: Option<f64>,
    #[serde(rename = "final", skip_serializing_if = "Option::is_none")]
    pub is_final: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub delta: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ts: Option<f64>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq, Hash)]
#[serde(untagged)]
pub enum JsonRpcId {
    Number(i64),
    String(String),
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct JsonRpcRequest {
    pub jsonrpc: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub id: Option<JsonRpcId>,
    pub method: String,
    #[serde(default)]
    pub params: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct JsonRpcError {
    pub code: i32,
    pub message: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct JsonRpcResponse {
    pub jsonrpc: String,
    pub id: JsonRpcId,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<JsonRpcError>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct JsonRpcNotification {
    pub jsonrpc: String,
    pub method: String,
    pub params: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct AcpPermissionOption {
    #[serde(rename = "optionId")]
    pub option_id: String,
    pub name: String,
    pub kind: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SlashCommandInput {
    pub hint: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct SlashCommandSpec {
    pub name: String,
    pub description: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub input: Option<SlashCommandInput>,
}
