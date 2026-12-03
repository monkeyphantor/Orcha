//! Axum HTTP router: JSON API and the `/events` Server-Sent Events stream.
//!
//! Every endpoint accepts `?project=/abs/path` (default: `--project`). State-changing `POST`
//! routes require the `X-ACP-Dashboard: 1` header: browsers must preflight such cross-site
//! requests, which this server never answers, so they are CSRF-safe.

use std::convert::Infallible;
use std::path::PathBuf;
use std::time::Duration;

use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use futures_util::stream::{self, Stream};
use orcha_core::state::resolve_project_dir;
use serde::de::DeserializeOwned;
use serde::Deserialize;
use serde_json::{json, Value};

use crate::commands::{self, BreakBody, CommandBody, TodoBody};
use crate::docs::{read_document, set_doc_archive_state, ArchiveError};
use crate::telemetry::{
    collect_agent_events, collect_project_telemetry, GitHubCache, DASHBOARD_VERSION,
};
use crate::thoughts::{tts_status, ThoughtsService};

/// Largest accepted `POST` body.
pub const MAX_BODY_BYTES: usize = 16 * 1024;
/// Header that every state-changing request must carry.
pub const CSRF_HEADER: &str = "x-acp-dashboard";
const MAX_QUERY_PATH_LEN: usize = 4096;
const MAX_LANG_LEN: usize = 8;

/// Shared server state.
#[derive(Clone)]
pub struct AppState {
    pub default_project: PathBuf,
    pub github: GitHubCache,
    pub thoughts: ThoughtsService,
    pub tts_home: PathBuf,
}

impl AppState {
    pub fn new(default_project: PathBuf) -> Self {
        Self {
            default_project,
            github: GitHubCache::new(),
            thoughts: ThoughtsService::new(),
            tts_home: crate::thoughts::tts_home(),
        }
    }

    fn project(&self, query: Option<&str>) -> Result<PathBuf, ApiError> {
        if query.is_some_and(|q| q.len() > MAX_QUERY_PATH_LEN || q.contains('\0')) {
            return Err(ApiError::bad_request("invalid project path"));
        }
        Ok(resolve_project_dir(&self.default_project, query))
    }
}

/// JSON error response: `{"error": "..."}` with a status code.
#[derive(Debug)]
pub struct ApiError {
    status: StatusCode,
    body: Value,
}

impl ApiError {
    fn new(status: StatusCode, message: &str) -> Self {
        Self {
            status,
            body: json!({"error": message}),
        }
    }

    fn bad_request(message: &str) -> Self {
        Self::new(StatusCode::BAD_REQUEST, message)
    }

    fn not_found() -> Self {
        Self::new(StatusCode::NOT_FOUND, "not found")
    }

    fn internal(message: impl std::fmt::Display) -> Self {
        Self {
            status: StatusCode::INTERNAL_SERVER_ERROR,
            body: json!({"error": message.to_string()}),
        }
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        no_store((self.status, Json(self.body)).into_response())
    }
}

type ApiResult = Result<Response, ApiError>;

fn no_store(mut res: Response) -> Response {
    res.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    res
}

fn ok_json(value: Value) -> ApiResult {
    Ok(no_store(Json(value).into_response()))
}

/// Runs blocking file-system / subprocess work off the async runtime.
async fn blocking<T, F>(f: F) -> Result<T, ApiError>
where
    F: FnOnce() -> T + Send + 'static,
    T: Send + 'static,
{
    tokio::task::spawn_blocking(f)
        .await
        .map_err(ApiError::internal)
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct ProjectQuery {
    pub project: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct AgentQuery {
    pub project: Option<String>,
    pub slot: String,
    pub after: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct DocQuery {
    pub project: Option<String>,
    pub name: String,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct ThoughtsQuery {
    pub project: Option<String>,
    pub lang: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct DocArchiveBody {
    pub name: String,
    pub state: Option<String>,
}

/// Build the router for `state`.
pub fn router(state: AppState) -> Router {
    Router::new()
        .route("/api/health", get(health))
        .route("/api/state", get(api_state))
        .route("/api/agent", get(api_agent))
        .route("/api/doc", get(api_doc))
        .route("/api/thoughts", get(api_thoughts))
        .route("/api/tts-status", get(api_tts_status))
        .route("/api/doc-archive", post(api_doc_archive))
        .route("/api/command", post(api_command))
        .route("/api/todos", post(api_todos))
        .route("/api/break", post(api_break))
        .route("/events", get(events))
        .fallback(|| async { ApiError::not_found() })
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .with_state(state)
}

async fn health(State(state): State<AppState>) -> ApiResult {
    let default = state.project(None)?;
    ok_json(json!({
        "ok": true,
        "version": DASHBOARD_VERSION,
        "pid": std::process::id(),
        "default_project": default.to_string_lossy(),
    }))
}

async fn api_state(State(state): State<AppState>, Query(q): Query<ProjectQuery>) -> ApiResult {
    let project = state.project(q.project.as_deref())?;
    let github = state.github.clone();
    ok_json(blocking(move || collect_project_telemetry(&project, &github)).await?)
}

async fn api_agent(State(state): State<AppState>, Query(q): Query<AgentQuery>) -> ApiResult {
    let project = state.project(q.project.as_deref())?;
    // Like the Python dashboard: a missing or malformed cursor means "from the start".
    let after = q
        .after
        .as_deref()
        .and_then(|a| a.trim().parse::<i64>().ok())
        .map_or(0, |a| usize::try_from(a.max(0)).unwrap_or(usize::MAX));
    let slot = q.slot;
    ok_json(blocking(move || collect_agent_events(&project, &slot, after)).await?)
}

async fn api_doc(State(state): State<AppState>, Query(q): Query<DocQuery>) -> ApiResult {
    let project = state.project(q.project.as_deref())?;
    let name = q.name;
    match blocking(move || read_document(&project, &name)).await? {
        Some(doc) => ok_json(json!(doc)),
        None => Err(ApiError::not_found()),
    }
}

async fn api_thoughts(State(state): State<AppState>, Query(q): Query<ThoughtsQuery>) -> ApiResult {
    let project = state.project(q.project.as_deref())?;
    let lang = q.lang.unwrap_or_else(|| "en".into());
    if lang.len() > MAX_LANG_LEN || !lang.chars().all(|c| c.is_ascii_alphabetic() || c == '-') {
        return Err(ApiError::bad_request("invalid lang"));
    }
    let service = state.thoughts.clone();
    ok_json(blocking(move || service.collect(&project, &lang)).await?)
}

async fn api_tts_status(State(state): State<AppState>) -> ApiResult {
    ok_json(tts_status(&state.tts_home))
}

fn require_csrf_header(headers: &HeaderMap) -> Result<(), ApiError> {
    match headers.get(CSRF_HEADER) {
        Some(v) if v.as_bytes() == b"1" => Ok(()),
        // Same answer as an unknown route: do not reveal the API to cross-site probes.
        _ => Err(ApiError::not_found()),
    }
}

fn parse_body<T: DeserializeOwned + Default>(body: &Bytes) -> Result<T, ApiError> {
    if body.iter().all(u8::is_ascii_whitespace) {
        return Ok(T::default());
    }
    serde_json::from_slice(body).map_err(|_| ApiError::bad_request("invalid JSON body"))
}

fn post_prologue<T: DeserializeOwned + Default>(
    state: &AppState,
    q: &ProjectQuery,
    headers: &HeaderMap,
    body: &Bytes,
) -> Result<(PathBuf, T), ApiError> {
    require_csrf_header(headers)?;
    let project = state.project(q.project.as_deref())?;
    Ok((project, parse_body(body)?))
}

async fn api_command(
    State(state): State<AppState>,
    Query(q): Query<ProjectQuery>,
    headers: HeaderMap,
    body: Bytes,
) -> ApiResult {
    let (project, body): (PathBuf, CommandBody) = post_prologue(&state, &q, &headers, &body)?;
    let res = blocking(move || commands::post_command(&project, &body)).await?;
    ok_json(res.map_err(|e| ApiError::internal(e.0))?)
}

async fn api_todos(
    State(state): State<AppState>,
    Query(q): Query<ProjectQuery>,
    headers: HeaderMap,
    body: Bytes,
) -> ApiResult {
    let (project, body): (PathBuf, TodoBody) = post_prologue(&state, &q, &headers, &body)?;
    let res = blocking(move || commands::update_todos(&project, &body)).await?;
    ok_json(res.map_err(|e| ApiError::internal(e.0))?)
}

async fn api_break(
    State(state): State<AppState>,
    Query(q): Query<ProjectQuery>,
    headers: HeaderMap,
    body: Bytes,
) -> ApiResult {
    let (project, body): (PathBuf, BreakBody) = post_prologue(&state, &q, &headers, &body)?;
    match blocking(move || commands::request_break(&project, &body)).await? {
        Ok(Ok(v)) => ok_json(v),
        Ok(Err(client_err)) => Err(ApiError {
            status: StatusCode::BAD_REQUEST,
            body: client_err,
        }),
        Err(e) => Err(ApiError::internal(e.0)),
    }
}

async fn api_doc_archive(
    State(state): State<AppState>,
    Query(q): Query<ProjectQuery>,
    headers: HeaderMap,
    body: Bytes,
) -> ApiResult {
    let (project, body): (PathBuf, DocArchiveBody) = post_prologue(&state, &q, &headers, &body)?;
    let doc_state = body.state.unwrap_or_else(|| "archived".into());
    let name = body.name;
    match blocking(move || set_doc_archive_state(&project, &name, &doc_state)).await? {
        Ok(()) => ok_json(json!({"ok": true})),
        Err(ArchiveError::InvalidName) => Err(ApiError::bad_request("invalid document name")),
        Err(ArchiveError::InvalidState) => {
            Err(ApiError::bad_request("state must be archived or active"))
        }
        Err(ArchiveError::Io(e)) => Err(ApiError::internal(e)),
    }
}

/// Seconds between two SSE snapshots: faster while the team is running.
pub fn sse_interval(snapshot: &Value) -> Duration {
    let running = snapshot
        .get("status")
        .and_then(|s| s.get("state"))
        .and_then(Value::as_str)
        .is_some_and(|s| s.eq_ignore_ascii_case("RUNNING"));
    Duration::from_millis(if running { 1000 } else { 2500 })
}

fn snapshot_stream(
    project: PathBuf,
    github: GitHubCache,
) -> impl Stream<Item = Result<Event, Infallible>> {
    stream::unfold(
        (project, github, None::<Duration>),
        |(project, github, wait)| async move {
            if let Some(wait) = wait {
                tokio::time::sleep(wait).await;
            }
            let (p, g) = (project.clone(), github.clone());
            let snap = tokio::task::spawn_blocking(move || collect_project_telemetry(&p, &g))
                .await
                .unwrap_or_else(|e| json!({"error": e.to_string()}));
            let next = sse_interval(&snap);
            let event = Event::default().data(snap.to_string());
            Some((Ok(event), (project, github, Some(next))))
        },
    )
}

async fn events(
    State(state): State<AppState>,
    Query(q): Query<ProjectQuery>,
) -> Result<Response, ApiError> {
    let project = state.project(q.project.as_deref())?;
    let sse =
        Sse::new(snapshot_stream(project, state.github.clone())).keep_alive(KeepAlive::default());
    let mut res = sse.into_response();
    res.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-cache"));
    Ok(res)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use axum::http::Request;
    use http_body_util::BodyExt;
    use std::path::Path;
    use tower::ServiceExt;

    fn test_state(dir: &Path) -> AppState {
        AppState {
            default_project: dir.to_path_buf(),
            github: GitHubCache::disabled(),
            thoughts: ThoughtsService::disabled(),
            tts_home: dir.join("no-tts"),
        }
    }

    fn project() -> tempfile::TempDir {
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::create_dir_all(dir.path().join(".agent-team/live")).expect("team dir");
        dir
    }

    async fn send(app: Router, req: Request<Body>) -> (StatusCode, Value) {
        let res = app.oneshot(req).await.expect("response");
        let status = res.status();
        let bytes = res.into_body().collect().await.expect("body").to_bytes();
        (
            status,
            serde_json::from_slice(&bytes).unwrap_or(Value::Null),
        )
    }

    fn get_req(uri: &str) -> Request<Body> {
        Request::get(uri).body(Body::empty()).expect("request")
    }

    fn post_req(uri: &str, body: &str, csrf: bool) -> Request<Body> {
        let mut b = Request::post(uri).header("content-type", "application/json");
        if csrf {
            b = b.header("X-ACP-Dashboard", "1");
        }
        b.body(Body::from(body.to_string())).expect("request")
    }

    #[tokio::test]
    async fn health_and_state() {
        let dir = project();
        let app = router(test_state(dir.path()));
        let (status, body) = send(app.clone(), get_req("/api/health")).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["ok"], true);
        assert_eq!(body["version"], DASHBOARD_VERSION);

        let (status, body) = send(app, get_req("/api/state")).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["status"]["state"], "IDLE");
        assert_eq!(body["team_dir_exists"], true);
    }

    #[tokio::test]
    async fn doc_route_blocks_traversal() {
        let dir = project();
        std::fs::write(
            dir.path().join(".agent-team/01-negotiation-issue-1.md"),
            "hello",
        )
        .expect("doc");
        std::fs::write(dir.path().join("secret.md"), "secret").expect("secret");
        let app = router(test_state(dir.path()));
        let (status, body) = send(
            app.clone(),
            get_req("/api/doc?name=01-negotiation-issue-1.md"),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["content"], "hello");
        for uri in [
            "/api/doc?name=..%2Fsecret.md",
            "/api/doc?name=..",
            "/api/doc",
        ] {
            let (status, body) = send(app.clone(), get_req(uri)).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{uri}");
            assert_eq!(body["error"], "not found");
        }
    }

    #[tokio::test]
    async fn agent_route_validates_slot_and_cursor() {
        let dir = project();
        std::fs::write(
            dir.path().join(".agent-team/live/dev.events.jsonl"),
            "{\"kind\":\"x\"}\n",
        )
        .expect("events");
        let app = router(test_state(dir.path()));
        let (_, body) = send(app.clone(), get_req("/api/agent?slot=dev&after=abc")).await;
        assert_eq!(body["total"], 1);
        assert_eq!(body["events"][0]["kind"], "x");
        let (_, body) = send(app.clone(), get_req("/api/agent?slot=dev&after=-5")).await;
        assert_eq!(body["reset"], false);
        let (_, body) = send(app, get_req("/api/agent?slot=..%2F..%2Fetc")).await;
        assert_eq!(body["reset"], true);
        assert_eq!(body["events"], json!([]));
    }

    #[tokio::test]
    async fn post_routes_require_csrf_header_and_valid_json() {
        let dir = project();
        let app = router(test_state(dir.path()));
        let (status, _) = send(
            app.clone(),
            post_req("/api/command", r#"{"command":"status"}"#, false),
        )
        .await;
        assert_eq!(status, StatusCode::NOT_FOUND);
        let (status, _) = send(app.clone(), post_req("/api/command", "{not json", true)).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (status, body) = send(
            app.clone(),
            post_req("/api/command", r#"{"command":"/status"}"#, true),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["ok"], true);
        let big = format!(r#"{{"args":"{}"}}"#, "x".repeat(MAX_BODY_BYTES));
        let (status, _) = send(app, post_req("/api/command", &big, true)).await;
        assert_eq!(status, StatusCode::PAYLOAD_TOO_LARGE);
    }

    #[tokio::test]
    async fn todos_doc_archive_and_break_routes() {
        let dir = project();
        let app = router(test_state(dir.path()));
        let (status, body) = send(
            app.clone(),
            post_req("/api/todos", r#"{"action":"add","text":"x"}"#, true),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["todos"][0]["text"], "x");

        let (status, _) = send(
            app.clone(),
            post_req(
                "/api/doc-archive",
                r#"{"name":"../a.md","state":"archived"}"#,
                true,
            ),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (status, _) = send(
            app.clone(),
            post_req("/api/doc-archive", r#"{"name":"a.md"}"#, true),
        )
        .await;
        assert_eq!(status, StatusCode::OK);

        let (status, body) = send(
            app.clone(),
            post_req("/api/break", r#"{"until":"never"}"#, true),
        )
        .await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        assert_eq!(body["error"], "bad time");
        let (status, body) = send(
            app,
            post_req("/api/break", r#"{"action":"resume_now"}"#, true),
        )
        .await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["action"], "resume_now");
        assert!(dir.path().join(".agent-team/break_request.json").exists());
    }

    #[tokio::test]
    async fn thoughts_tts_and_unknown_routes() {
        let dir = project();
        let app = router(test_state(dir.path()));
        let (status, body) = send(app.clone(), get_req("/api/thoughts?lang=de")).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body["available"], false);
        let (status, _) = send(app.clone(), get_req("/api/thoughts?lang=%3Cscript%3E")).await;
        assert_eq!(status, StatusCode::BAD_REQUEST);
        let (_, body) = send(app.clone(), get_req("/api/tts-status")).await;
        assert_eq!(body["installed"], false);
        let (status, _) = send(app, get_req("/nope")).await;
        assert_eq!(status, StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn events_stream_sends_a_snapshot() {
        let dir = project();
        let app = router(test_state(dir.path()));
        let res = app.oneshot(get_req("/events")).await.expect("response");
        assert_eq!(res.status(), StatusCode::OK);
        assert_eq!(
            res.headers()
                .get(header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok()),
            Some("text/event-stream")
        );
        let mut body = res.into_body();
        let frame = body.frame().await.expect("frame").expect("ok frame");
        let data = frame.into_data().expect("data frame");
        let text = String::from_utf8_lossy(&data);
        assert!(text.starts_with("data: {"), "{text}");
        assert!(text.contains("\"dashboard_version\""));
    }

    #[test]
    fn sse_interval_depends_on_state() {
        assert_eq!(
            sse_interval(&json!({"status": {"state": "running"}})),
            Duration::from_millis(1000)
        );
        assert_eq!(
            sse_interval(&json!({"status": {"state": "IDLE"}})),
            Duration::from_millis(2500)
        );
    }
}
