//! Fine-grained reactive Dioxus state model consuming `orcha-core` and `orcha-server` telemetry.

use std::collections::BTreeMap;
use std::path::Path;

use dioxus::prelude::*;
use orcha_core::models::{
    AgentSlot, DocumentContent, GitHubBoardColumn, GitHubInfo, LaneSummary, NormalizedEvent,
    OrchaSnapshot, StatusSnapshot, TeamConfig, TelemetrySnapshot, STATE_ON_BREAK, STATE_RUNNING,
};
use orcha_server::docs::read_document;
use orcha_server::routes::AppState;
use orcha_server::telemetry::{collect_agent_events, collect_project_telemetry, DASHBOARD_VERSION};
use serde_json::Value;

use crate::theme::ThemeMode;

/// Canonical GitHub project board column names displayed in order.
pub const BOARD_COLUMN_NAMES: [&str; 4] = ["Todo", "In Progress", "In Review", "Done"];

/// Connection health state shown in the header.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ConnectionHealth {
    #[default]
    Connected,
    Degraded,
    Offline,
}

impl ConnectionHealth {
    pub const fn label(self) -> &'static str {
        match self {
            Self::Connected => "Live",
            Self::Degraded => "Reconnecting",
            Self::Offline => "Offline",
        }
    }

    pub const fn badge_class(self) -> &'static str {
        match self {
            Self::Connected => "badge badge--ok",
            Self::Degraded => "badge badge--warn",
            Self::Offline => "badge badge--err",
        }
    }
}

/// One agent thought bubble entry returned by `/api/thoughts`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ThoughtEntry {
    pub agent_key: String,
    pub text: String,
}

/// Status message shown after a user action (break/resume, todo, archive toggle).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ActionFeedback {
    pub message: String,
    pub is_error: bool,
}

/// Complete initial data bundle used for SSR rendering and initializing reactive signals.
#[derive(Debug, Clone, PartialEq)]
pub struct DashboardSnapshot {
    pub telemetry: TelemetrySnapshot,
    pub connection: ConnectionHealth,
    pub selected_agent: Option<String>,
    pub agent_events: Vec<NormalizedEvent>,
    pub selected_doc: Option<String>,
    pub doc_content: Option<DocumentContent>,
    pub thoughts: Vec<ThoughtEntry>,
    pub thoughts_model: Option<String>,
}

impl Default for DashboardSnapshot {
    fn default() -> Self {
        Self {
            telemetry: empty_telemetry("orcha", "."),
            connection: ConnectionHealth::Connected,
            selected_agent: None,
            agent_events: Vec::new(),
            selected_doc: None,
            doc_content: None,
            thoughts: Vec::new(),
            thoughts_model: None,
        }
    }
}

impl DashboardSnapshot {
    /// Collects a fresh snapshot directly from `orcha-server`'s `AppState`.
    pub fn collect(
        server: &AppState,
        selected_agent: Option<&str>,
        selected_doc: Option<&str>,
    ) -> Self {
        let project = &server.default_project;
        let raw = collect_project_telemetry(project, &server.github);
        let telemetry = parse_telemetry_snapshot(raw, project);

        let agent_key = selected_agent
            .map(str::to_string)
            .or_else(|| telemetry.status.agents.first().map(|a| a.key.clone()));

        let agent_events = agent_key
            .as_deref()
            .map(|slot| parse_agent_events(collect_agent_events(project, slot, 0)))
            .unwrap_or_default();

        let doc_name = selected_doc
            .map(str::to_string)
            .or_else(|| telemetry.documents.first().map(|d| d.name.clone()));

        let doc_content = doc_name
            .as_deref()
            .and_then(|name| read_document(project, name));

        let thoughts_raw = server.thoughts.collect(project, "en");
        let (thoughts_model, thoughts) = parse_thoughts_payload(&thoughts_raw);

        Self {
            telemetry,
            connection: ConnectionHealth::Connected,
            selected_agent: agent_key,
            agent_events,
            selected_doc: doc_name,
            doc_content,
            thoughts,
            thoughts_model,
        }
    }
}

/// Fine-grained reactive signals shared across dashboard components.
///
/// Splitting each panel's state into its own `Signal` ensures that editing an
/// inspector filter or toggling a document archive only re-renders the affected
/// subtree instead of the entire dashboard.
#[derive(Clone, Copy)]
pub struct UiSignals {
    pub theme: Signal<ThemeMode>,
    pub connection: Signal<ConnectionHealth>,
    pub telemetry: Signal<TelemetrySnapshot>,
    pub selected_agent: Signal<Option<String>>,
    pub agent_events: Signal<Vec<NormalizedEvent>>,
    pub event_filter_text: Signal<String>,
    pub event_filter_kind: Signal<String>,
    pub selected_doc: Signal<Option<String>>,
    pub doc_content: Signal<Option<DocumentContent>>,
    pub show_archived_docs: Signal<bool>,
    pub thoughts: Signal<Vec<ThoughtEntry>>,
    pub thoughts_model: Signal<Option<String>>,
    pub feedback: Signal<Option<ActionFeedback>>,
}

impl UiSignals {
    /// Initializes all reactive signals from an initial `DashboardSnapshot`.
    pub fn use_init(initial: DashboardSnapshot, initial_theme: ThemeMode) -> Self {
        let theme = use_signal(|| initial_theme);
        let connection = use_signal(|| initial.connection);
        let telemetry = use_signal(|| initial.telemetry);
        let selected_agent = use_signal(|| initial.selected_agent);
        let agent_events = use_signal(|| initial.agent_events);
        let event_filter_text = use_signal(String::new);
        let event_filter_kind = use_signal(|| "all".to_string());
        let selected_doc = use_signal(|| initial.selected_doc);
        let doc_content = use_signal(|| initial.doc_content);
        let show_archived_docs = use_signal(|| false);
        let thoughts = use_signal(|| initial.thoughts);
        let thoughts_model = use_signal(|| initial.thoughts_model);
        let feedback = use_signal(|| None::<ActionFeedback>);

        Self {
            theme,
            connection,
            telemetry,
            selected_agent,
            agent_events,
            event_filter_text,
            event_filter_kind,
            selected_doc,
            doc_content,
            show_archived_docs,
            thoughts,
            thoughts_model,
            feedback,
        }
    }

    /// Applies a refreshed snapshot, touching only signals whose values actually changed.
    pub fn apply_refresh(&mut self, next: DashboardSnapshot) {
        if *self.connection.peek() != next.connection {
            self.connection.set(next.connection);
        }
        if *self.telemetry.peek() != next.telemetry {
            self.telemetry.set(next.telemetry);
        }
        if *self.agent_events.peek() != next.agent_events {
            self.agent_events.set(next.agent_events);
        }
        if *self.thoughts.peek() != next.thoughts {
            self.thoughts.set(next.thoughts);
        }
        if *self.thoughts_model.peek() != next.thoughts_model {
            self.thoughts_model.set(next.thoughts_model);
        }
        if self.selected_agent.peek().is_none() && next.selected_agent.is_some() {
            self.selected_agent.set(next.selected_agent);
        }
        if self.selected_doc.peek().is_none() && next.selected_doc.is_some() {
            self.selected_doc.set(next.selected_doc);
            self.doc_content.set(next.doc_content);
        }
    }
}

/// Builds an empty `TelemetrySnapshot` for fallback or unit tests.
pub fn empty_telemetry(project_name: &str, project_path: &str) -> TelemetrySnapshot {
    TelemetrySnapshot {
        project_name: project_name.to_string(),
        project_path: project_path.to_string(),
        team_dir_exists: false,
        server_time: String::new(),
        server_epoch: 0.0,
        dashboard_version: DASHBOARD_VERSION.to_string(),
        active_providers: Vec::new(),
        provider_limits: Vec::new(),
        config: TeamConfig::default(),
        status: StatusSnapshot::default(),
        checkpoint: None,
        scene: None,
        documents: Vec::new(),
        orcha: OrchaSnapshot::default(),
        goals: None,
        github: GitHubInfo::default(),
    }
}

/// Deserializes raw JSON from `collect_project_telemetry` into a typed `TelemetrySnapshot`.
pub fn parse_telemetry_snapshot(value: Value, project: &Path) -> TelemetrySnapshot {
    serde_json::from_value::<TelemetrySnapshot>(value).unwrap_or_else(|_| {
        let name = project
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("project");
        empty_telemetry(name, &project.to_string_lossy())
    })
}

/// Extracts `NormalizedEvent` items from `/api/agent` JSON output.
pub fn parse_agent_events(value: Value) -> Vec<NormalizedEvent> {
    value
        .get("events")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|v| serde_json::from_value::<NormalizedEvent>(v.clone()).ok())
                .collect()
        })
        .unwrap_or_default()
}

/// Extracts model name and sorted `(agent_key, thought)` entries from `/api/thoughts` output.
pub fn parse_thoughts_payload(value: &Value) -> (Option<String>, Vec<ThoughtEntry>) {
    let model = value
        .get("model")
        .and_then(Value::as_str)
        .map(str::to_string);
    let mut entries: Vec<ThoughtEntry> = value
        .get("thoughts")
        .and_then(Value::as_object)
        .map(|map| {
            map.iter()
                .filter_map(|(k, v)| {
                    v.as_str().map(|t| ThoughtEntry {
                        agent_key: k.clone(),
                        text: t.to_string(),
                    })
                })
                .collect()
        })
        .unwrap_or_default();
    entries.sort_by(|a, b| a.agent_key.cmp(&b.agent_key));
    (model, entries)
}

/// Returns `true` when the team is currently on break.
pub fn is_on_break(snapshot: &TelemetrySnapshot) -> bool {
    snapshot
        .status
        .state
        .eq_ignore_ascii_case(STATE_ON_BREAK)
        || snapshot
            .checkpoint
            .as_ref()
            .and_then(|c| c.waiting)
            .unwrap_or(false)
}

/// Returns `true` when the team is actively running.
pub fn is_running(snapshot: &TelemetrySnapshot) -> bool {
    snapshot.status.state.eq_ignore_ascii_case(STATE_RUNNING)
}

/// Groups flattened agents into lanes, preserving lane summaries when present.
pub fn group_agents_by_lane(status: &StatusSnapshot) -> Vec<(Option<LaneSummary>, Vec<AgentSlot>)> {
    if status.lane_list.is_empty() {
        if status.agents.is_empty() {
            return Vec::new();
        }
        return vec![(None, status.agents.clone())];
    }

    let mut grouped: BTreeMap<String, Vec<AgentSlot>> = BTreeMap::new();
    let mut ungrouped = Vec::new();
    for agent in &status.agents {
        if let Some(lane_key) = &agent.lane {
            grouped
                .entry(lane_key.clone())
                .or_default()
                .push(agent.clone());
        } else {
            ungrouped.push(agent.clone());
        }
    }

    let mut out = Vec::new();
    for lane in &status.lane_list {
        let agents = grouped.remove(&lane.key).unwrap_or_default();
        out.push((Some(lane.clone()), agents));
    }
    for (lane_key, agents) in grouped {
        out.push((
            Some(LaneSummary {
                key: lane_key,
                ..LaneSummary::default()
            }),
            agents,
        ));
    }
    if !ungrouped.is_empty() {
        out.push((None, ungrouped));
    }
    out
}

/// Filters agent events by event kind (`"all"` matches everything) and case-insensitive substring.
pub fn filter_events<'a>(
    events: &'a [NormalizedEvent],
    kind_filter: &str,
    query: &str,
) -> Vec<&'a NormalizedEvent> {
    let q = query.trim().to_ascii_lowercase();
    let kind = kind_filter.trim().to_ascii_lowercase();
    events
        .iter()
        .filter(|ev| kind.is_empty() || kind == "all" || ev.kind.eq_ignore_ascii_case(&kind))
        .filter(|ev| {
            if q.is_empty() {
                return true;
            }
            ev.text
                .as_deref()
                .is_some_and(|t| t.to_ascii_lowercase().contains(&q))
                || ev
                    .tool
                    .as_deref()
                    .is_some_and(|t| t.to_ascii_lowercase().contains(&q))
                || ev.kind.to_ascii_lowercase().contains(&q)
        })
        .collect()
}

/// Ensures the four canonical project board columns (`Todo`, `In Progress`, `In Review`, `Done`)
/// are always rendered in order, populating items from GitHub telemetry when available.
pub fn normalized_board_columns(github: &GitHubInfo) -> Vec<GitHubBoardColumn> {
    let existing = github
        .issues
        .as_ref()
        .map(|b| b.columns.as_slice())
        .unwrap_or(&[]);

    BOARD_COLUMN_NAMES
        .iter()
        .map(|&name| {
            existing
                .iter()
                .find(|c| c.name.eq_ignore_ascii_case(name))
                .cloned()
                .unwrap_or_else(|| GitHubBoardColumn {
                    name: name.to_string(),
                    items: Vec::new(),
                    total: 0,
                })
        })
        .collect()
}

/// Formats a byte size into a compact human-readable label.
pub fn format_bytes(bytes: u64) -> String {
    if bytes >= 1024 * 1024 {
        format!("{:.1} MB", bytes as f64 / (1024.0 * 1024.0))
    } else if bytes >= 1024 {
        format!("{:.1} KB", bytes as f64 / 1024.0)
    } else {
        format!("{bytes} B")
    }
}
