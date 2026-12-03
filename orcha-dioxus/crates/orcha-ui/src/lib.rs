//! Modular Dioxus SSR/LiveView UI and unified Axum router for the Orcha dashboard.

pub mod components;
pub mod state;
pub mod theme;

use std::sync::Arc;
use std::time::Duration;

use axum::extract::{Query, State, WebSocketUpgrade};
use axum::http::{header, HeaderValue};
use axum::response::{Html, IntoResponse, Response};
use axum::routing::get;
use axum::Router;
use dioxus::prelude::*;
use dioxus_liveview::LiveViewPool;
use orcha_server::commands::{request_break, update_todos, BreakBody, TodoBody};
use orcha_server::docs::{read_document, set_doc_archive_state};
use orcha_server::routes::{router as api_router, AppState, ProjectQuery};
use orcha_server::telemetry::collect_agent_events;
use serde_json::json;

use crate::components::{
    BoardPanel, DocsPanel, Header, InspectorPanel, LanesPanel, TelemetryPanel,
};
use crate::state::{
    is_on_break, is_running, parse_agent_events, ActionFeedback, DashboardSnapshot, UiSignals,
};
use crate::theme::{ThemeMode, STYLESHEET};

/// Shared handle to `orcha-server` [`AppState`] that satisfies Dioxus `Props` bounds (`Clone + PartialEq`).
#[derive(Clone)]
pub struct ServerContext(pub Arc<AppState>);

impl PartialEq for ServerContext {
    fn eq(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0)
    }
}

/// Shared state for the unified UI + API Axum router.
#[derive(Clone)]
struct UiRouterState {
    server: AppState,
    liveview: LiveViewPool,
}

/// Props for the root [`DashboardApp`] Dioxus component.
#[derive(Props, Clone, PartialEq)]
pub struct DashboardAppProps {
    pub initial: DashboardSnapshot,
    #[props(default)]
    pub initial_theme: ThemeMode,
    #[props(default)]
    pub server: Option<ServerContext>,
}

/// Root Dioxus application component rendering all Orcha dashboard sections.
#[component]
pub fn DashboardApp(props: DashboardAppProps) -> Element {
    let mut ui = UiSignals::use_init(props.initial.clone(), props.initial_theme);

    let poll_server = props.server.clone();
    use_future(move || {
        let server = poll_server.clone();
        async move {
            let Some(ctx) = server else {
                return;
            };
            loop {
                let delay = if is_running(&ui.telemetry.peek()) {
                    Duration::from_millis(1500)
                } else {
                    Duration::from_millis(3000)
                };
                tokio::time::sleep(delay).await;

                let app_state = ctx.0.clone();
                let sel_agent = ui.selected_agent.peek().clone();
                let sel_doc = ui.selected_doc.peek().clone();
                let refreshed = tokio::task::spawn_blocking(move || {
                    DashboardSnapshot::collect(
                        &app_state,
                        sel_agent.as_deref(),
                        sel_doc.as_deref(),
                    )
                })
                .await;

                if let Ok(next) = refreshed {
                    ui.apply_refresh(next);
                }
            }
        }
    });

    let theme = *ui.theme.read();
    let connection = *ui.connection.read();
    let telemetry = ui.telemetry.read().clone();
    let selected_agent = ui.selected_agent.read().clone();
    let agent_events = ui.agent_events.read().clone();
    let filter_text = ui.event_filter_text.read().clone();
    let filter_kind = ui.event_filter_kind.read().clone();
    let selected_doc = ui.selected_doc.read().clone();
    let doc_content = ui.doc_content.read().clone();
    let show_archived = *ui.show_archived_docs.read();
    let thoughts = ui.thoughts.read().clone();
    let thoughts_model = ui.thoughts_model.read().clone();
    let feedback = ui.feedback.read().clone();

    let on_break = is_on_break(&telemetry);
    let server_online = telemetry
        .orcha
        .server
        .as_ref()
        .and_then(|s| s.get("alive").and_then(serde_json::Value::as_bool))
        .unwrap_or_else(|| telemetry.orcha.server.is_some())
        || is_running(&telemetry);

    let break_server = props.server.clone();
    let on_toggle_break = move |resume: bool| {
        let Some(ctx) = break_server.clone() else {
            return;
        };
        let mut ui = ui;
        spawn(async move {
            let action = if resume { "resume_now" } else { "break" };
            let app_state = ctx.0.clone();
            let result = tokio::task::spawn_blocking(move || {
                let body = BreakBody {
                    action: Some(action.to_string()),
                    until: None,
                };
                let res = request_break(&app_state.default_project, &body);
                let snap = DashboardSnapshot::collect(&app_state, None, None);
                (res, snap)
            })
            .await;

            match result {
                Ok((Ok(Ok(_)), snap)) => {
                    ui.apply_refresh(snap);
                    ui.feedback.set(Some(ActionFeedback {
                        message: if resume {
                            "Resume requested for the team.".to_string()
                        } else {
                            "Break requested for the team.".to_string()
                        },
                        is_error: false,
                    }));
                }
                Ok((Ok(Err(err)), _)) => {
                    ui.feedback.set(Some(ActionFeedback {
                        message: format!("Break request rejected: {err}"),
                        is_error: true,
                    }));
                }
                Ok((Err(err), _)) => {
                    ui.feedback.set(Some(ActionFeedback {
                        message: format!("Break request failed: {}", err.0),
                        is_error: true,
                    }));
                }
                Err(err) => {
                    ui.feedback.set(Some(ActionFeedback {
                        message: format!("Task error: {err}"),
                        is_error: true,
                    }));
                }
            }
        });
    };

    let agent_server = props.server.clone();
    let on_select_agent = move |slot: String| {
        ui.selected_agent.set(Some(slot.clone()));
        let Some(ctx) = agent_server.clone() else {
            return;
        };
        let mut ui = ui;
        spawn(async move {
            let project = ctx.0.default_project.clone();
            let events = tokio::task::spawn_blocking(move || {
                parse_agent_events(collect_agent_events(&project, &slot, 0))
            })
            .await;
            if let Ok(evs) = events {
                ui.agent_events.set(evs);
            }
        });
    };

    let add_todo_server = props.server.clone();
    let on_add_todo = move |(text, tag): (String, String)| {
        let Some(ctx) = add_todo_server.clone() else {
            return;
        };
        let mut ui = ui;
        spawn(async move {
            let app_state = ctx.0.clone();
            let result = tokio::task::spawn_blocking(move || {
                let body = TodoBody {
                    action: Some("add".to_string()),
                    text: Some(json!(text)),
                    tag: Some(json!(tag)),
                    ..TodoBody::default()
                };
                let res = update_todos(&app_state.default_project, &body);
                let snap = DashboardSnapshot::collect(&app_state, None, None);
                (res, snap)
            })
            .await;
            match result {
                Ok((Ok(_), snap)) => {
                    ui.apply_refresh(snap);
                    ui.feedback.set(Some(ActionFeedback {
                        message: "Todo added.".to_string(),
                        is_error: false,
                    }));
                }
                Ok((Err(err), _)) => {
                    ui.feedback.set(Some(ActionFeedback {
                        message: format!("Could not add todo: {}", err.0),
                        is_error: true,
                    }));
                }
                Err(err) => {
                    ui.feedback.set(Some(ActionFeedback {
                        message: format!("Task error: {err}"),
                        is_error: true,
                    }));
                }
            }
        });
    };

    let toggle_todo_server = props.server.clone();
    let on_toggle_todo = move |id: String| {
        let Some(ctx) = toggle_todo_server.clone() else {
            return;
        };
        let mut ui = ui;
        spawn(async move {
            let app_state = ctx.0.clone();
            let result = tokio::task::spawn_blocking(move || {
                let body = TodoBody {
                    action: Some("toggle".to_string()),
                    id: Some(json!(id)),
                    ..TodoBody::default()
                };
                let _ = update_todos(&app_state.default_project, &body);
                DashboardSnapshot::collect(&app_state, None, None)
            })
            .await;
            if let Ok(snap) = result {
                ui.apply_refresh(snap);
            }
        });
    };

    let delete_todo_server = props.server.clone();
    let on_delete_todo = move |id: String| {
        let Some(ctx) = delete_todo_server.clone() else {
            return;
        };
        let mut ui = ui;
        spawn(async move {
            let app_state = ctx.0.clone();
            let result = tokio::task::spawn_blocking(move || {
                let body = TodoBody {
                    action: Some("delete".to_string()),
                    id: Some(json!(id)),
                    ..TodoBody::default()
                };
                let _ = update_todos(&app_state.default_project, &body);
                DashboardSnapshot::collect(&app_state, None, None)
            })
            .await;
            if let Ok(snap) = result {
                ui.apply_refresh(snap);
            }
        });
    };

    let doc_server = props.server.clone();
    let on_select_doc = move |name: String| {
        ui.selected_doc.set(Some(name.clone()));
        let Some(ctx) = doc_server.clone() else {
            return;
        };
        let mut ui = ui;
        spawn(async move {
            let project = ctx.0.default_project.clone();
            let loaded = tokio::task::spawn_blocking(move || read_document(&project, &name)).await;
            if let Ok(content) = loaded {
                ui.doc_content.set(content);
            }
        });
    };

    let archive_server = props.server.clone();
    let on_set_archive = move |(name, archived): (String, bool)| {
        let Some(ctx) = archive_server.clone() else {
            return;
        };
        let mut ui = ui;
        spawn(async move {
            let state_str = if archived { "archived" } else { "active" };
            let app_state = ctx.0.clone();
            let name_for_snap = name.clone();
            let result = tokio::task::spawn_blocking(move || {
                let res = set_doc_archive_state(&app_state.default_project, &name, state_str);
                let snap = DashboardSnapshot::collect(&app_state, None, Some(&name_for_snap));
                (res, snap)
            })
            .await;
            match result {
                Ok((Ok(()), snap)) => {
                    ui.apply_refresh(snap);
                    ui.feedback.set(Some(ActionFeedback {
                        message: if archived {
                            "Document archived.".to_string()
                        } else {
                            "Document restored to active.".to_string()
                        },
                        is_error: false,
                    }));
                }
                Ok((Err(err), _)) => {
                    ui.feedback.set(Some(ActionFeedback {
                        message: format!("Could not update archive state: {err:?}"),
                        is_error: true,
                    }));
                }
                Err(err) => {
                    ui.feedback.set(Some(ActionFeedback {
                        message: format!("Task error: {err}"),
                        is_error: true,
                    }));
                }
            }
        });
    };

    rsx! {
        div { class: "app-shell", "data-theme": "{theme.as_attr()}",
            a { class: "skip-link", href: "#main-content", "Skip to main content" }

            Header {
                project_name: telemetry.project_name.clone(),
                project_path: telemetry.project_path.clone(),
                run_state: telemetry.status.state.clone(),
                phase: telemetry.status.phase.clone(),
                version: telemetry.dashboard_version.clone(),
                connection,
                theme,
                on_break,
                on_toggle_theme: move |_| {
                    let next = ui.theme.read().toggle();
                    ui.theme.set(next);
                },
                on_toggle_break,
            }

            main { id: "main-content", class: "dashboard-main",
                if let Some(fb) = feedback {
                    div {
                        class: if fb.is_error { "feedback-banner feedback-banner--err" } else { "feedback-banner" },
                        role: "status",
                        aria_live: "polite",
                        "{fb.message}"
                    }
                }

                div { class: "grid-two-col",
                    LanesPanel {
                        status: telemetry.status.clone(),
                        server_epoch: telemetry.server_epoch,
                        selected_agent: selected_agent.clone(),
                        on_select_agent,
                    }

                    InspectorPanel {
                        selected_agent,
                        events: agent_events,
                        filter_text,
                        filter_kind,
                        on_filter_text: move |val| ui.event_filter_text.set(val),
                        on_filter_kind: move |val| ui.event_filter_kind.set(val),
                    }
                }

                BoardPanel {
                    github: telemetry.github.clone(),
                    todos: telemetry.orcha.todos.clone(),
                    on_add_todo,
                    on_toggle_todo,
                    on_delete_todo,
                }

                DocsPanel {
                    documents: telemetry.documents.clone(),
                    selected_doc,
                    doc_content,
                    show_archived,
                    on_select_doc,
                    on_toggle_show_archived: move |_| {
                        let next = !*ui.show_archived_docs.read();
                        ui.show_archived_docs.set(next);
                    },
                    on_set_archive,
                }

                TelemetryPanel {
                    provider_limits: telemetry.provider_limits.clone(),
                    active_providers: telemetry.active_providers.clone(),
                    thoughts,
                    thoughts_model,
                    server_online,
                }
            }

            footer { class: "app-footer",
                "Orcha Dashboard v{telemetry.dashboard_version} · Rust + Dioxus LiveView"
            }
        }
    }
}

/// Renders the initial SSR HTML document with the stylesheet and LiveView WebSocket bootstrap.
pub fn render_index_html(initial: DashboardSnapshot, theme: ThemeMode, ws_url: &str) -> String {
    let title = if initial.telemetry.project_name.is_empty() {
        "Orcha Dashboard".to_string()
    } else {
        format!("{} — Orcha Dashboard", initial.telemetry.project_name)
    };
    let body = dioxus_ssr::render_element(rsx! {
        DashboardApp {
            initial,
            initial_theme: theme,
        }
    });
    let glue = dioxus_liveview::interpreter_glue(ws_url);
    format!(
        "<!DOCTYPE html>\n\
         <html lang=\"en\" data-theme=\"{theme_attr}\">\n\
         <head>\n\
           <meta charset=\"utf-8\">\n\
           <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n\
           <title>{title}</title>\n\
           <link rel=\"stylesheet\" href=\"/assets/styles.css\">\n\
         </head>\n\
         <body>\n\
           <div id=\"main\">{body}</div>\n\
           {glue}\n\
         </body>\n\
         </html>\n",
        theme_attr = theme.as_attr(),
    )
}

/// Builds the unified Axum router serving the Dioxus SSR/LiveView UI, static CSS,
/// and all `orcha-server` `/api/*` + `/events` routes on a single port.
pub fn router(server: AppState) -> Router {
    let ui_state = UiRouterState {
        server: server.clone(),
        liveview: LiveViewPool::new(),
    };

    let ui_routes = Router::new()
        .route("/", get(index_handler))
        .route("/assets/styles.css", get(styles_handler))
        .route("/ws", get(liveview_ws_handler))
        .with_state(ui_state);

    ui_routes.merge(api_router(server))
}

async fn index_handler(
    State(ui): State<UiRouterState>,
    Query(q): Query<ProjectQuery>,
) -> Response {
    let mut app_state = ui.server.clone();
    if let Some(project) = q.project.as_deref() {
        app_state.default_project =
            orcha_core::state::resolve_project_dir(&app_state.default_project, Some(project));
    }
    let snapshot = tokio::task::spawn_blocking(move || {
        DashboardSnapshot::collect(&app_state, None, None)
    })
    .await
    .unwrap_or_default();

    let html = render_index_html(snapshot, ThemeMode::Dark, "/ws");
    let mut res = Html(html).into_response();
    res.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    res
}

async fn styles_handler() -> Response {
    (
        [
            (header::CONTENT_TYPE, "text/css; charset=utf-8"),
            (header::CACHE_CONTROL, "public, max-age=300"),
        ],
        STYLESHEET,
    )
        .into_response()
}

async fn liveview_ws_handler(
    ws: WebSocketUpgrade,
    State(ui): State<UiRouterState>,
) -> impl IntoResponse {
    let server = ui.server.clone();
    let view = ui.liveview.clone();
    ws.on_upgrade(move |socket| async move {
        let initial = {
            let s = server.clone();
            tokio::task::spawn_blocking(move || DashboardSnapshot::collect(&s, None, None))
                .await
                .unwrap_or_default()
        };
        let ctx = ServerContext(Arc::new(server));
        let _ = view
            .launch_with_props(
                dioxus_liveview::axum_socket(socket),
                DashboardApp,
                DashboardAppProps {
                    initial,
                    initial_theme: ThemeMode::Dark,
                    server: Some(ctx),
                },
            )
            .await;
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use axum::http::{Request, StatusCode};
    use http_body_util::BodyExt;
    use orcha_core::models::{
        AgentSlot, DocumentContent, DocumentInfo, GitHubBoardColumn, GitHubBoardColumns,
        GitHubInfo, GitHubIssueItem, LaneSummary, NormalizedEvent, OrchaSnapshot,
        ProviderLimitCard, StatusSnapshot, TodoItem,
    };
    use orcha_server::telemetry::GitHubCache;
    use orcha_server::thoughts::ThoughtsService;
    use tower::ServiceExt;

    use crate::state::ThoughtEntry;

    fn sample_snapshot() -> DashboardSnapshot {
        let mut telemetry = state::empty_telemetry("orcha-demo", "/tmp/orcha-demo");
        telemetry.team_dir_exists = true;
        telemetry.server_epoch = 1_700_000_120.0;
        telemetry.active_providers = vec!["claude".into(), "gemini".into()];
        telemetry.status = StatusSnapshot {
            state: "RUNNING".into(),
            phase: "IMPLEMENTATION".into(),
            lane_list: vec![LaneSummary {
                key: "issue-2".into(),
                issue_label: Some("Issue #2: Dioxus UI".into()),
                phase: Some("IMPLEMENTATION".into()),
                state: Some("RUNNING".into()),
                ..LaneSummary::default()
            }],
            agents: vec![AgentSlot {
                key: "dev-1".into(),
                agent: "claude".into(),
                role: "Designer".into(),
                persona: Some("Designer Joseph".into()),
                task: "Build modular Dioxus UI".into(),
                status: "running".into(),
                started_at: Some(1_700_000_000.0),
                model: Some("claude-sonnet-4".into()),
                lane: Some("issue-2".into()),
                live_line: Some("Compiling orcha-ui".into()),
                ..AgentSlot::default()
            }],
            ..StatusSnapshot::default()
        };
        telemetry.github = GitHubInfo {
            status: "ok".into(),
            name_with_owner: Some("owner/orcha".into()),
            issues: Some(GitHubBoardColumns {
                columns: vec![GitHubBoardColumn {
                    name: "In Progress".into(),
                    total: 1,
                    items: vec![GitHubIssueItem {
                        number: 2,
                        title: "Migrate dashboard to Dioxus".into(),
                        url: "https://github.com/owner/orcha/issues/2".into(),
                        ..GitHubIssueItem::default()
                    }],
                }],
                ..GitHubBoardColumns::default()
            }),
            ..GitHubInfo::default()
        };
        telemetry.orcha = OrchaSnapshot {
            server: Some(json!({"alive": true})),
            todos: vec![TodoItem {
                id: "t1".into(),
                text: "Verify WCAG AA contrast".into(),
                done: false,
                tag: "ui".into(),
                ..TodoItem::default()
            }],
            ..OrchaSnapshot::default()
        };
        telemetry.documents = vec![DocumentInfo {
            name: "01-negotiation-issue-2.md".into(),
            title: "Negotiation".into(),
            issue: Some("2".into()),
            size: 2048,
            updated_at: 1_700_000_050.0,
            authors: Vec::new(),
            excerpt: "Agreed on Dioxus SSR/LiveView".into(),
            archived: false,
        }];
        telemetry.provider_limits = vec![ProviderLimitCard {
            provider: "claude".into(),
            recruited: true,
            pct_5h: Some(42.0),
            pct_7d: Some(18.0),
            pct_day: Some(25.0),
            model: Some("claude-sonnet-4".into()),
            last_note: "Healthy".into(),
            ..ProviderLimitCard::default()
        }];

        DashboardSnapshot {
            telemetry,
            connection: state::ConnectionHealth::Connected,
            selected_agent: Some("dev-1".into()),
            agent_events: vec![NormalizedEvent {
                ts: Some(1_700_000_060.0),
                kind: "tool".into(),
                text: Some("cargo test".into()),
                tool: Some("run_command".into()),
                ok: Some(true),
                ..NormalizedEvent::default()
            }],
            selected_doc: Some("01-negotiation-issue-2.md".into()),
            doc_content: Some(DocumentContent {
                name: "01-negotiation-issue-2.md".into(),
                content: "# Negotiation\nAll subtasks agreed.".into(),
                updated_at: 1_700_000_050.0,
            }),
            thoughts: vec![ThoughtEntry {
                agent_key: "dev-1".into(),
                text: "Checking semantic landmarks and keyboard focus.".into(),
            }],
            thoughts_model: Some("qwen2.5:3b".into()),
        }
    }

    #[test]
    fn root_app_renders_valid_accessible_html() {
        let html = dioxus_ssr::render_element(rsx! {
            DashboardApp {
                initial: sample_snapshot(),
                initial_theme: ThemeMode::Dark,
            }
        });
        assert!(html.contains("<header"));
        assert!(html.contains("<nav"));
        assert!(html.contains("<main"));
        assert!(html.contains("<section"));
        assert!(html.contains("<footer"));
        assert!(html.contains("data-theme=\"dark\""));
        assert!(html.contains("Skip to main content"));
        assert!(html.contains("orcha-demo"));
        assert!(html.contains("Designer Joseph"));
        assert!(html.contains("Migrate dashboard to Dioxus"));
        assert!(html.contains("01-negotiation-issue-2.md"));
        assert!(html.contains("Checking semantic landmarks"));
    }

    #[test]
    fn header_component_renders_landmarks_and_controls() {
        let html = dioxus_ssr::render_element(rsx! {
            Header {
                project_name: "Orcha".to_string(),
                project_path: "/workspace/orcha".to_string(),
                run_state: "RUNNING".to_string(),
                phase: "REVIEW".to_string(),
                version: "2.0.0".to_string(),
                connection: state::ConnectionHealth::Connected,
                theme: ThemeMode::Light,
                on_break: false,
            }
        });
        assert!(html.contains("<header"));
        assert!(html.contains("<nav"));
        assert!(html.contains("aria-label=\"Dashboard sections\""));
        assert!(html.contains("aria-label=\"Switch to dark theme\""));
        assert!(html.contains("aria-label=\"Take a break\""));
        assert!(html.contains("Live"));
    }

    #[test]
    fn lanes_component_renders_lanes_and_agent_cards() {
        let snap = sample_snapshot();
        let html = dioxus_ssr::render_element(rsx! {
            LanesPanel {
                status: snap.telemetry.status,
                server_epoch: snap.telemetry.server_epoch,
                selected_agent: Some("dev-1".to_string()),
            }
        });
        assert!(html.contains("<section"));
        assert!(html.contains("id=\"lanes\""));
        assert!(html.contains("Designer Joseph"));
        assert!(html.contains("claude-sonnet-4"));
        assert!(html.contains("aria-pressed=\"true\""));
    }

    #[test]
    fn inspector_component_renders_labels_and_events() {
        let snap = sample_snapshot();
        let html = dioxus_ssr::render_element(rsx! {
            InspectorPanel {
                selected_agent: snap.selected_agent,
                events: snap.agent_events,
                filter_text: String::new(),
                filter_kind: "all".to_string(),
            }
        });
        assert!(html.contains("<section"));
        assert!(html.contains("id=\"inspector\""));
        assert!(html.contains("for=\"event-search\""));
        assert!(html.contains("for=\"event-kind-filter\""));
        assert!(html.contains("run_command: cargo test"));
    }

    #[test]
    fn board_component_renders_four_columns_and_todo_form() {
        let snap = sample_snapshot();
        let html = dioxus_ssr::render_element(rsx! {
            BoardPanel {
                github: snap.telemetry.github,
                todos: snap.telemetry.orcha.todos,
            }
        });
        assert!(html.contains("Todo"));
        assert!(html.contains("In Progress"));
        assert!(html.contains("In Review"));
        assert!(html.contains("Done"));
        assert!(html.contains("for=\"quick-todo-text\""));
        assert!(html.contains("Verify WCAG AA contrast"));
    }

    #[test]
    fn docs_component_renders_list_viewer_and_archive_toggle() {
        let snap = sample_snapshot();
        let html = dioxus_ssr::render_element(rsx! {
            DocsPanel {
                documents: snap.telemetry.documents,
                selected_doc: snap.selected_doc,
                doc_content: snap.doc_content,
                show_archived: false,
            }
        });
        assert!(html.contains("id=\"docs\""));
        assert!(html.contains("01-negotiation-issue-2.md"));
        assert!(html.contains("All subtasks agreed."));
        assert!(html.contains("Archive document"));
    }

    #[test]
    fn telemetry_component_renders_progressbars_and_thoughts() {
        let snap = sample_snapshot();
        let html = dioxus_ssr::render_element(rsx! {
            TelemetryPanel {
                provider_limits: snap.telemetry.provider_limits,
                active_providers: snap.telemetry.active_providers,
                thoughts: snap.thoughts,
                thoughts_model: snap.thoughts_model,
                server_online: true,
            }
        });
        assert!(html.contains("id=\"telemetry\""));
        assert!(html.contains("role=\"progressbar\""));
        assert!(html.contains("aria-valuenow=\"42\""));
        assert!(html.contains("qwen2.5:3b"));
        assert!(html.contains("Checking semantic landmarks"));
    }

    #[tokio::test]
    async fn unified_router_serves_ui_css_and_api_routes() {
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::create_dir_all(dir.path().join(".agent-team/live")).expect("team dir");
        let state = AppState {
            default_project: dir.path().to_path_buf(),
            github: GitHubCache::disabled(),
            thoughts: ThoughtsService::disabled(),
            tts_home: dir.path().join("no-tts"),
        };
        let app = router(state);

        let res = app
            .clone()
            .oneshot(Request::get("/").body(Body::empty()).expect("req"))
            .await
            .expect("res");
        assert_eq!(res.status(), StatusCode::OK);
        let body = res.into_body().collect().await.expect("body").to_bytes();
        let html = String::from_utf8_lossy(&body);
        assert!(html.contains("<!DOCTYPE html>"));
        assert!(html.contains("/assets/styles.css"));
        assert!(html.contains("<main"));

        let res = app
            .clone()
            .oneshot(
                Request::get("/assets/styles.css")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("res");
        assert_eq!(res.status(), StatusCode::OK);
        let css = res.into_body().collect().await.expect("css").to_bytes();
        let css_text = String::from_utf8_lossy(&css);
        assert!(css_text.contains("[data-theme=\"light\"]"));
        assert!(css_text.contains("prefers-reduced-motion: reduce"));

        let res = app
            .oneshot(
                Request::get("/api/health")
                    .body(Body::empty())
                    .expect("req"),
            )
            .await
            .expect("res");
        assert_eq!(res.status(), StatusCode::OK);
    }
}
