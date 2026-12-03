use std::collections::BTreeMap;
use std::fs;
use std::path::Path;

use axum::body::Body;
use axum::http::{header, Method, Request, StatusCode};
use dioxus::prelude::*;
use http_body_util::BodyExt;
use orcha_core::models::{
    AgentSlot, BreakAction, Checkpoint, DocumentContent, DocumentInfo, GitHubBoardColumn,
    GitHubBoardColumns, GitHubInfo, GitHubIssueItem, LaneStatus, LaneSummary, NormalizedEvent,
    OrchaSnapshot, ProviderLimitCard, StatusSnapshot, TodoItem, STATE_COMPLETED, STATE_RUNNING,
};
use orcha_core::parsers::{
    ClaudeStreamParser, CodexJsonParser, GenericJsonLinesParser, OpenCodeJsonParser, OutputParser,
    PlainOutputParser,
};
use orcha_core::state::{
    break_request_path, live_dir, load_checkpoint, load_status, read_json_list, remaining_issues,
    save_checkpoint, set_checkpoint_state, team_dir, ui_dir, write_break_request,
    write_lane_status, write_status, BreakControl,
};
use orcha_server::commands::{update_todos, TodoBody};
use orcha_server::routes::{router as api_router, AppState, CSRF_HEADER};
use orcha_ui::state::{empty_telemetry, ConnectionHealth, DashboardSnapshot, ThoughtEntry};
use orcha_ui::theme::ThemeMode;
use orcha_ui::{render_index_html, router as ui_router, DashboardApp};
use serde_json::{json, Value};
use tempfile::tempdir;
use tower::ServiceExt;

async fn body_json(resp: axum::response::Response) -> Value {
    let bytes = resp
        .into_body()
        .collect()
        .await
        .expect("collect response body")
        .to_bytes();
    serde_json::from_slice(&bytes).expect("valid JSON response")
}

async fn body_string(resp: axum::response::Response) -> String {
    let bytes = resp
        .into_body()
        .collect()
        .await
        .expect("collect response body")
        .to_bytes();
    String::from_utf8(bytes.to_vec()).expect("valid UTF-8 response")
}

fn post_json(uri: &str, payload: &Value, with_csrf: bool) -> Request<Body> {
    let mut builder = Request::builder()
        .method(Method::POST)
        .uri(uri)
        .header(header::CONTENT_TYPE, "application/json");
    if with_csrf {
        builder = builder.header(CSRF_HEADER, "1");
    }
    builder
        .body(Body::from(payload.to_string()))
        .expect("build POST request")
}

// ---------------------------------------------------------------------------
// 1. State persistence round-trip (status, lanes, checkpoints, break files, todos)
// ---------------------------------------------------------------------------

#[test]
fn state_persistence_round_trip_status_lanes_checkpoints_break_and_todos() {
    let dir = tempdir().expect("create temp project dir");
    let project = dir.path();

    // Status write + load
    let mut extra = BTreeMap::new();
    extra.insert("phase".to_string(), json!("IMPLEMENTATION"));
    extra.insert("thinking_level".to_string(), json!("medium"));
    let written = write_status(project, STATE_RUNNING, Some(extra), true).expect("write status");
    assert_eq!(written.state, STATE_RUNNING);
    assert_eq!(written.phase, "IMPLEMENTATION");

    let loaded_status = load_status(project);
    assert_eq!(loaded_status.state, STATE_RUNNING);
    assert_eq!(loaded_status.phase, "IMPLEMENTATION");
    assert_eq!(loaded_status.thinking_level, "medium");
    assert!(loaded_status.pid.is_some());
    assert!(loaded_status.updated_at.is_some());

    // Lane status write + load
    let lane = LaneStatus {
        state: Some(STATE_RUNNING.to_string()),
        phase: Some("TESTING".to_string()),
        issue_number: Some(2),
        issue_label: Some("Issue #2: Dioxus rewrite".to_string()),
        ..LaneStatus::default()
    };
    write_lane_status(project, "issue-2", lane).expect("write lane status");
    let with_lane = load_status(project);
    let stored_lane = with_lane
        .lanes
        .get("issue-2")
        .expect("issue-2 lane persisted");
    assert_eq!(stored_lane.key.as_deref(), Some("issue-2"));
    assert_eq!(stored_lane.phase.as_deref(), Some("TESTING"));
    assert_eq!(stored_lane.issue_number, Some(2));
    assert_eq!(
        stored_lane.issue_label.as_deref(),
        Some("Issue #2: Dioxus rewrite")
    );

    // Checkpoint save, ownership protection, state update, and remaining_issues
    let mut cp = Checkpoint {
        run_id: Some("run-alpha".to_string()),
        state: STATE_RUNNING.to_string(),
        selected_issues: vec![2, 5, 8],
        processed: vec![2],
        ..Checkpoint::default()
    };
    assert!(save_checkpoint(project, &mut cp, true).expect("claim checkpoint"));
    assert_eq!(remaining_issues(&cp), vec![5, 8]);

    // A different run_id cannot overwrite without claim=true
    let mut rival = Checkpoint {
        run_id: Some("run-beta".to_string()),
        state: STATE_COMPLETED.to_string(),
        ..Checkpoint::default()
    };
    assert!(!save_checkpoint(project, &mut rival, false).expect("non-claim rejected"));

    // Owner updates checkpoint state and records history
    assert!(set_checkpoint_state(
        project,
        &mut cp,
        STATE_COMPLETED,
        false,
        Some("All subtasks verified".to_string()),
    )
    .expect("update checkpoint state"));
    let loaded_cp = load_checkpoint(project).expect("checkpoint present on disk");
    assert_eq!(loaded_cp.run_id.as_deref(), Some("run-alpha"));
    assert_eq!(loaded_cp.state, STATE_COMPLETED);
    assert_eq!(loaded_cp.note.as_deref(), Some("All subtasks verified"));
    assert_eq!(loaded_cp.history.len(), 1);
    assert_eq!(remaining_issues(&loaded_cp), vec![5, 8]);

    // Break file write + BreakControl poll (consumes file)
    let break_until = 1_900_000_000.0;
    let break_path = write_break_request(
        project,
        BreakAction::Break,
        Some(break_until),
        "dashboard",
        true,
    )
    .expect("write break request");
    assert_eq!(break_path, break_request_path(project));
    assert!(break_path.exists());

    let control = BreakControl::new();
    let polled = control
        .poll_file(project)
        .expect("poll consumes break file");
    assert_eq!(polled.action, BreakAction::Break);
    assert_eq!(polled.until, Some(break_until));
    assert!(control.is_requested());
    assert_eq!(control.until(), Some(break_until));
    assert!(!break_path.exists(), "break file should be removed after poll");

    write_break_request(project, BreakAction::ResumeNow, None, "dashboard", false)
        .expect("write resume_now request");
    let resumed = control
        .poll_file(project)
        .expect("poll consumes resume_now file");
    assert_eq!(resumed.action, BreakAction::ResumeNow);
    assert!(control.is_resume_now());

    // Todos persistence round-trip via commands::update_todos + disk verification
    let added = update_todos(
        project,
        &TodoBody {
            action: Some("add".to_string()),
            text: Some(json!("Run clippy on workspace")),
            tag: Some(json!("qa")),
            ..TodoBody::default()
        },
    )
    .expect("add todo");
    assert_eq!(added["ok"], json!(true));
    let todo_id = added["todos"][0]["id"]
        .as_str()
        .expect("todo id")
        .to_string();

    let toggled = update_todos(
        project,
        &TodoBody {
            action: Some("toggle".to_string()),
            id: Some(json!(todo_id)),
            ..TodoBody::default()
        },
    )
    .expect("toggle todo");
    assert_eq!(toggled["todos"][0]["done"], json!(true));

    let todos_path = ui_dir(project).join("todos.json");
    let persisted: Vec<TodoItem> = read_json_list(&todos_path);
    assert_eq!(persisted.len(), 1);
    assert_eq!(persisted[0].text, "Run clippy on workspace");
    assert_eq!(persisted[0].tag, "qa");
    assert!(persisted[0].done);
}

// ---------------------------------------------------------------------------
// 2. CLI stream parser normalization (Claude, Codex, OpenCode, malformed lines)
// ---------------------------------------------------------------------------

#[test]
fn cli_parsers_normalize_claude_codex_opencode_and_malformed_lines() {
    // Claude stream-json parser
    let mut claude = ClaudeStreamParser::new();
    let c1 = claude.feed(r#"{"type":"system","subtype":"init","model":"claude-sonnet-4-5"}"#);
    assert_eq!(claude.model(), Some("claude-sonnet-4-5"));
    assert!(c1.iter().any(|e| e.kind == "status"));

    let c2 = claude.feed(
        r#"{"type":"assistant","message":{"content":[{"type":"thinking","thinking":"Inspecting workspace"},{"type":"tool_use","id":"t1","name":"Bash","input":{"command":"cargo test --workspace"}},{"type":"text","text":"Running workspace tests."}],"usage":{"input_tokens":800,"cache_read_input_tokens":200,"output_tokens":150}}}"#,
    );
    assert!(c2.iter().any(|e| e.kind == "thought"));
    assert!(c2.iter().any(|e| e.kind == "tool"
        && e.tool.as_deref() == Some("Bash")
        && e.text.as_deref() == Some("cargo test --workspace")));
    assert!(c2
        .iter()
        .any(|e| e.kind == "message" && e.text.as_deref() == Some("Running workspace tests.")));
    assert_eq!(claude.context_tokens(), 1000);

    let c3 = claude.feed(
        r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"t1","is_error":false,"content":"ok"}]}}"#,
    );
    assert!(c3
        .iter()
        .any(|e| e.kind == "tool_result" && e.ok == Some(true)));

    let c_bad = claude.feed("{not-valid-json");
    assert_eq!(c_bad.len(), 1);
    assert_eq!(c_bad[0].kind, "log");

    let c4 = claude.feed(
        r#"{"type":"result","result":"Workspace green.","num_turns":1,"total_cost_usd":0.02,"usage":{"input_tokens":1000,"output_tokens":200}}"#,
    );
    assert!(c4
        .iter()
        .any(|e| e.kind == "cost" && e.is_final == Some(true)));
    assert_eq!(claude.usage_total(), 1200);
    assert_eq!(claude.final_text(), "Workspace green.");

    // Codex JSONL parser
    let mut codex = CodexJsonParser::new();
    let x1 = codex.feed(
        r#"{"type":"item.started","item":{"id":"cmd-1","type":"command_execution","command":"git status"}}"#,
    );
    assert!(x1
        .iter()
        .any(|e| e.kind == "tool" && e.tool.as_deref() == Some("shell")));

    let x2 = codex.feed(
        r#"{"type":"item.completed","item":{"id":"cmd-1","type":"command_execution","command":"git status","exit_code":0,"aggregated_output":"clean"}}"#,
    );
    assert!(x2
        .iter()
        .any(|e| e.kind == "tool_result" && e.ok == Some(true)));

    let x3 = codex.feed(
        r#"{"type":"item.completed","item":{"id":"msg-1","type":"agent_message","text":"Codex verified."}}"#,
    );
    assert!(x3
        .iter()
        .any(|e| e.kind == "message" && e.text.as_deref() == Some("Codex verified.")));

    let x4 = codex
        .feed(r#"{"type":"turn.completed","usage":{"input_tokens":350,"output_tokens":150}}"#);
    assert!(x4.iter().any(|e| e.kind == "usage"));
    assert_eq!(codex.usage_total(), 500);
    assert_eq!(codex.final_text(), "Codex verified.");

    let x_bad = codex.feed("truncated line without braces");
    assert_eq!(x_bad.len(), 1);
    assert_eq!(x_bad[0].kind, "log");

    // OpenCode JSONL parser
    let mut opencode = OpenCodeJsonParser::new();
    let o1 = opencode.feed(
        r#"{"type":"tool_use","providerID":"opencode-go","modelID":"qwen-3","part":{"callID":"p1","tool":"read","state":{"title":"Read Cargo.toml","status":"completed","output":"ok"}}}"#,
    );
    assert_eq!(opencode.model(), Some("opencode-go/qwen-3"));
    assert!(o1.iter().any(|e| e.kind == "tool"));
    assert!(o1
        .iter()
        .any(|e| e.kind == "tool_result" && e.ok == Some(true)));

    let o2 = opencode.feed(r#"{"type":"text","part":{"text":"OpenCode done."}}"#);
    assert!(o2
        .iter()
        .any(|e| e.kind == "message" && e.text.as_deref() == Some("OpenCode done.")));
    assert_eq!(opencode.final_text(), "OpenCode done.");

    let o3 = opencode.feed(
        r#"{"type":"step_finish","part":{"tokens":{"input":250,"output":40,"reasoning":10,"cache":{"read":50}},"cost":0.004}}"#,
    );
    assert!(o3
        .iter()
        .any(|e| e.kind == "usage" && e.context == Some(300) && e.output == Some(50)));
    assert!(o3.iter().any(|e| e.kind == "cost" && e.delta == Some(true)));

    let o_bad = opencode.feed("<<<malformed>>>");
    assert_eq!(o_bad.len(), 1);
    assert_eq!(o_bad[0].kind, "log");

    // Generic & plain parsers on malformed/empty/shell lines
    let mut generic = GenericJsonLinesParser::new();
    assert!(generic.feed("   ").is_empty());
    let g_bad = generic.feed("plain stderr-like warning");
    assert_eq!(g_bad[0].kind, "log");

    let mut plain = PlainOutputParser::new();
    let p_cmd = plain.feed("$ cargo clippy --workspace");
    assert_eq!(p_cmd[0].kind, "tool");
    assert_eq!(p_cmd[0].tool.as_deref(), Some("shell"));
}

// ---------------------------------------------------------------------------
// 3. Live Axum router tests (tower::ServiceExt::oneshot)
// ---------------------------------------------------------------------------

fn seed_project_dir(project: &Path) {
    let tdir = team_dir(project);
    let ldir = live_dir(project);
    fs::create_dir_all(&ldir).expect("create live dir");

    write_status(project, STATE_RUNNING, None, true).expect("write initial status");
    write_lane_status(
        project,
        "issue-2",
        LaneStatus {
            state: Some(STATE_RUNNING.to_string()),
            phase: Some("TESTING".to_string()),
            issue_number: Some(2),
            issue_label: Some("Issue #2".to_string()),
            ..LaneStatus::default()
        },
    )
    .expect("write initial lane");

    // Seed agent live event log
    let events_file = ldir.join("dev-1.events.jsonl");
    let lines = [
        json!({"ts": 1_700_000_010.0, "kind": "thought", "text": "Checking workspace"}).to_string(),
        json!({"ts": 1_700_000_012.0, "kind": "tool", "tool": "Bash", "text": "cargo test"})
            .to_string(),
        json!({"ts": 1_700_000_015.0, "kind": "tool_result", "ok": true, "text": "passed"})
            .to_string(),
    ]
    .join("\n");
    fs::write(events_file, format!("{lines}\n")).expect("write events jsonl");

    // Seed a valid team document + a secret file outside `.agent-team/`
    fs::write(
        tdir.join("01-negotiation-issue-2.md"),
        "# Negotiation\nWorkspace crates aligned.\n",
    )
    .expect("write team doc");
    fs::write(project.join("secret.md"), "TOP SECRET").expect("write outside file");
}

#[tokio::test]
async fn axum_router_serves_all_core_endpoints_and_blocks_path_traversal() {
    let dir = tempdir().expect("tempdir");
    let project = dir.path();
    seed_project_dir(project);

    let app = api_router(AppState::new(project.to_path_buf()));

    // GET /api/health
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/health")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let health = body_json(resp).await;
    assert_eq!(health["ok"], json!(true));
    assert!(health["version"].is_string());

    // GET /api/state
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/state")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let state = body_json(resp).await;
    assert_eq!(state["team_dir_exists"], json!(true));
    assert_eq!(state["status"]["state"], json!(STATE_RUNNING));
    let docs = state["documents"].as_array().expect("documents array");
    assert!(docs
        .iter()
        .any(|d| d["name"] == json!("01-negotiation-issue-2.md")));

    // GET /api/agent (full + cursor pagination)
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/agent?slot=dev-1&after=0")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let agent_all = body_json(resp).await;
    assert_eq!(agent_all["slot"], json!("dev-1"));
    assert_eq!(agent_all["total"], json!(3));
    assert_eq!(agent_all["events"].as_array().unwrap().len(), 3);

    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/agent?slot=dev-1&after=2")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let agent_tail = body_json(resp).await;
    assert_eq!(agent_tail["events"].as_array().unwrap().len(), 1);
    assert_eq!(agent_tail["events"][0]["kind"], json!("tool_result"));

    // GET /api/doc (valid document)
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/api/doc?name=01-negotiation-issue-2.md")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let doc = body_json(resp).await;
    assert_eq!(doc["name"], json!("01-negotiation-issue-2.md"));
    assert!(doc["content"]
        .as_str()
        .unwrap()
        .contains("Workspace crates aligned."));

    // GET /api/doc (reject path traversal attempts)
    for malicious in [
        "../secret.md",
        "..%2Fsecret.md",
        "../../etc/passwd",
        "sub/../01-negotiation-issue-2.md",
    ] {
        let resp = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri(format!("/api/doc?name={malicious}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(
            resp.status(),
            StatusCode::NOT_FOUND,
            "path traversal candidate {malicious} must be rejected"
        );
    }

    // POST /api/todos without CSRF header is rejected
    let resp = app
        .clone()
        .oneshot(post_json(
            "/api/todos",
            &json!({"action": "add", "text": "Blocked without CSRF"}),
            false,
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);

    // POST /api/todos with CSRF header succeeds and persists
    let resp = app
        .clone()
        .oneshot(post_json(
            "/api/todos",
            &json!({"action": "add", "text": "Ship workspace", "tag": "release"}),
            true,
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let todos_body = body_json(resp).await;
    assert_eq!(todos_body["ok"], json!(true));
    assert_eq!(todos_body["todos"][0]["text"], json!("Ship workspace"));
    assert_eq!(todos_body["todos"][0]["tag"], json!("release"));

    // POST /api/command without CSRF header is rejected
    let resp = app
        .clone()
        .oneshot(post_json(
            "/api/command",
            &json!({"command": "/status", "args": ""}),
            false,
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);

    // POST /api/command with CSRF header queues inbox JSON file
    let resp = app
        .clone()
        .oneshot(post_json(
            "/api/command",
            &json!({"command": "/Review!", "args": "issue 2"}),
            true,
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let cmd_body = body_json(resp).await;
    assert_eq!(cmd_body["ok"], json!(true));
    let cmd_id = cmd_body["id"].as_str().expect("command id");
    let inbox_file = ui_dir(project).join("inbox").join(format!("{cmd_id}.json"));
    assert!(inbox_file.exists(), "queued command file should exist");
    let queued: Value =
        serde_json::from_str(&fs::read_to_string(&inbox_file).unwrap()).expect("valid inbox json");
    assert_eq!(queued["command"], json!("review"));
    assert_eq!(queued["args"], json!("issue 2"));
}

#[tokio::test]
async fn unified_ui_router_serves_ssr_html_stylesheet_and_api_together() {
    let dir = tempdir().expect("tempdir");
    seed_project_dir(dir.path());

    let app = ui_router(AppState::new(dir.path().to_path_buf()));

    let index_resp = app
        .clone()
        .oneshot(Request::builder().uri("/").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(index_resp.status(), StatusCode::OK);
    let html = body_string(index_resp).await;
    assert!(html.contains("<!DOCTYPE html>"));
    assert!(html.contains("<main id=\"main-content\""));
    assert!(html.contains("01-negotiation-issue-2.md"));

    let css_resp = app
        .clone()
        .oneshot(
            Request::builder()
                .uri("/assets/styles.css")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(css_resp.status(), StatusCode::OK);
    assert!(body_string(css_resp).await.contains(":root"));

    let health_resp = app
        .oneshot(
            Request::builder()
                .uri("/api/health")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(health_resp.status(), StatusCode::OK);
}

// ---------------------------------------------------------------------------
// 4. Dioxus UI SSR rendering with realistic mock telemetry state
// ---------------------------------------------------------------------------

fn realistic_mock_snapshot() -> DashboardSnapshot {
    let mut telemetry = empty_telemetry("orcha-workspace", "/workspace/orcha");
    telemetry.team_dir_exists = true;
    telemetry.server_epoch = 1_700_000_240.0;
    telemetry.active_providers = vec!["claude".into(), "codex".into(), "gemini".into()];
    telemetry.status = StatusSnapshot {
        state: STATE_RUNNING.into(),
        phase: "VERIFICATION".into(),
        lane_list: vec![
            LaneSummary {
                key: "issue-2".into(),
                issue_label: Some("Issue #2: Dioxus Rust Rewrite".into()),
                phase: Some("VERIFICATION".into()),
                state: Some(STATE_RUNNING.into()),
                ..LaneSummary::default()
            },
            LaneSummary {
                key: "issue-7".into(),
                issue_label: Some("Issue #7: Telemetry Gauges".into()),
                phase: Some("REVIEW".into()),
                state: Some(STATE_RUNNING.into()),
                ..LaneSummary::default()
            },
        ],
        agents: vec![
            AgentSlot {
                key: "dev-1".into(),
                agent: "claude".into(),
                role: "Developer".into(),
                persona: Some("Developer Dennis".into()),
                task: "Implement orcha-core and orcha-server".into(),
                status: "done".into(),
                started_at: Some(1_700_000_000.0),
                finished_at: Some(1_700_000_120.0),
                model: Some("claude-sonnet-4-5".into()),
                lane: Some("issue-2".into()),
                live_line: Some("All unit tests passing".into()),
                ..AgentSlot::default()
            },
            AgentSlot {
                key: "qa-1".into(),
                agent: "gemini".into(),
                role: "Tester".into(),
                persona: Some("Tester Brian".into()),
                task: "Run cross-crate integration tests".into(),
                status: "running".into(),
                started_at: Some(1_700_000_150.0),
                model: Some("gemini-2.5-pro".into()),
                lane: Some("issue-2".into()),
                live_line: Some("cargo test --workspace".into()),
                ..AgentSlot::default()
            },
        ],
        ..StatusSnapshot::default()
    };
    telemetry.github = GitHubInfo {
        status: "ok".into(),
        name_with_owner: Some("monkeyphantor/Orcha".into()),
        issues: Some(GitHubBoardColumns {
            columns: vec![
                GitHubBoardColumn {
                    name: "Todo".into(),
                    total: 1,
                    items: vec![GitHubIssueItem {
                        number: 10,
                        title: "Add release workflow".into(),
                        url: "https://github.com/monkeyphantor/Orcha/issues/10".into(),
                        ..GitHubIssueItem::default()
                    }],
                },
                GitHubBoardColumn {
                    name: "In Progress".into(),
                    total: 1,
                    items: vec![GitHubIssueItem {
                        number: 2,
                        title: "Rewrite Orcha in Rust + Dioxus".into(),
                        url: "https://github.com/monkeyphantor/Orcha/issues/2".into(),
                        ..GitHubIssueItem::default()
                    }],
                },
                GitHubBoardColumn {
                    name: "In Review".into(),
                    total: 1,
                    items: vec![GitHubIssueItem {
                        number: 7,
                        title: "Telemetry quota gauges".into(),
                        url: "https://github.com/monkeyphantor/Orcha/issues/7".into(),
                        ..GitHubIssueItem::default()
                    }],
                },
                GitHubBoardColumn {
                    name: "Done".into(),
                    total: 1,
                    items: vec![GitHubIssueItem {
                        number: 1,
                        title: "Bootstrap repository rules".into(),
                        url: "https://github.com/monkeyphantor/Orcha/issues/1".into(),
                        ..GitHubIssueItem::default()
                    }],
                },
            ],
            ..GitHubBoardColumns::default()
        }),
        ..GitHubInfo::default()
    };
    telemetry.orcha = OrchaSnapshot {
        server: Some(json!({"alive": true})),
        todos: vec![TodoItem {
            id: "todo-1".into(),
            text: "Verify clippy --workspace --all-targets".into(),
            done: false,
            tag: "qa".into(),
            ..TodoItem::default()
        }],
        ..OrchaSnapshot::default()
    };
    telemetry.documents = vec![DocumentInfo {
        name: "01-negotiation-issue-2.md".into(),
        title: "Negotiation".into(),
        issue: Some("2".into()),
        size: 1840,
        updated_at: 1_700_000_100.0,
        authors: vec!["Developer Dennis".into(), "Designer Joseph".into()],
        excerpt: "Three-crate Cargo workspace with integration suite.".into(),
        archived: false,
    }];
    telemetry.provider_limits = vec![
        ProviderLimitCard {
            provider: "claude".into(),
            recruited: true,
            pct_5h: Some(64.0),
            pct_7d: Some(28.0),
            pct_day: Some(35.0),
            model: Some("claude-sonnet-4-5".into()),
            last_note: "Nominal".into(),
            ..ProviderLimitCard::default()
        },
        ProviderLimitCard {
            provider: "gemini".into(),
            recruited: true,
            pct_5h: Some(22.0),
            pct_7d: Some(11.0),
            pct_day: Some(15.0),
            model: Some("gemini-2.5-pro".into()),
            last_note: "Nominal".into(),
            ..ProviderLimitCard::default()
        },
    ];

    DashboardSnapshot {
        telemetry,
        connection: ConnectionHealth::Connected,
        selected_agent: Some("qa-1".into()),
        agent_events: vec![NormalizedEvent {
            ts: Some(1_700_000_200.0),
            kind: "tool".into(),
            tool: Some("Bash".into()),
            text: Some("cargo test --workspace".into()),
            ok: Some(true),
            ..NormalizedEvent::default()
        }],
        selected_doc: Some("01-negotiation-issue-2.md".into()),
        doc_content: Some(DocumentContent {
            name: "01-negotiation-issue-2.md".into(),
            content: "# Negotiation\nWorkspace integration verified.".into(),
            updated_at: 1_700_000_100.0,
        }),
        thoughts: vec![ThoughtEntry {
            agent_key: "qa-1".into(),
            text: "Validating SSR landmarks and telemetry gauges.".into(),
        }],
        thoughts_model: Some("qwen2.5:3b".into()),
    }
}

#[test]
fn dioxus_ssr_renders_full_dashboard_landmarks_lanes_board_and_telemetry() {
    let snap = realistic_mock_snapshot();

    // Direct component SSR
    let fragment = dioxus_ssr::render_element(rsx! {
        DashboardApp {
            initial: snap.clone(),
            initial_theme: ThemeMode::Dark,
        }
    });

    // Landmarks & accessibility
    assert!(fragment.contains("<header"));
    assert!(fragment.contains("<nav"));
    assert!(fragment.contains("<main"));
    assert!(fragment.contains("<section"));
    assert!(fragment.contains("<footer"));
    assert!(fragment.contains("Skip to main content"));
    assert!(fragment.contains("data-theme=\"dark\""));

    // Lane cards & agent slots
    assert!(fragment.contains("id=\"lanes\""));
    assert!(fragment.contains("Issue #2: Dioxus Rust Rewrite"));
    assert!(fragment.contains("Issue #7: Telemetry Gauges"));
    assert!(fragment.contains("Developer Dennis"));
    assert!(fragment.contains("Tester Brian"));
    assert!(fragment.contains("claude-sonnet-4-5"));
    assert!(fragment.contains("gemini-2.5-pro"));

    // Board columns & issues + todos
    assert!(fragment.contains("Todo"));
    assert!(fragment.contains("In Progress"));
    assert!(fragment.contains("In Review"));
    assert!(fragment.contains("Done"));
    assert!(fragment.contains("Rewrite Orcha in Rust + Dioxus"));
    assert!(fragment.contains("Telemetry quota gauges"));
    assert!(fragment.contains("Verify clippy --workspace --all-targets"));

    // Telemetry gauges & thoughts
    assert!(fragment.contains("id=\"telemetry\""));
    assert!(fragment.contains("role=\"progressbar\""));
    assert!(fragment.contains("aria-valuenow=\"64\""));
    assert!(fragment.contains("aria-valuenow=\"22\""));
    assert!(fragment.contains("Validating SSR landmarks and telemetry gauges."));

    // Full HTML document wrapper with stylesheet & LiveView glue
    let document = render_index_html(snap, ThemeMode::Light, "/ws");
    assert!(document.contains("<!DOCTYPE html>"));
    assert!(document.contains("orcha-workspace — Orcha Dashboard"));
    assert!(document.contains("/assets/styles.css"));
    assert!(document.contains("data-theme=\"light\""));
}
