use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use chrono::{DateTime, Local, TimeZone};
use regex::Regex;
use serde::de::DeserializeOwned;
use serde::Serialize;
use serde_json::Value;
use thiserror::Error;

use crate::models::{
    BreakAction, BreakRequest, Checkpoint, CheckpointHistoryEntry, LaneStatus, SessionEventEntry,
    SessionPromptEntry, SessionRecord, StatusSnapshot, TeamConfig, STATE_INTERRUPTED,
    STATE_RUNNING,
};

pub const TEAM_DIR_NAME: &str = ".agent-team";
pub const BREAK_REQUEST_FILE: &str = "break_request.json";
pub const STATUS_FILE: &str = "status.json";
pub const CONFIG_FILE: &str = "config.json";
pub const CHECKPOINT_FILE: &str = "run_checkpoint.json";

static TMP_COUNTER: AtomicU64 = AtomicU64::new(0);

#[derive(Debug, Error)]
pub enum StateError {
    #[error("I/O error: {0}")]
    Io(#[from] std::io::Error),
    #[error("JSON serialization error: {0}")]
    Json(#[from] serde_json::Error),
}

pub type StateResult<T> = Result<T, StateError>;

pub fn now_epoch() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn now_iso() -> String {
    Local::now().format("%Y-%m-%dT%H:%M:%S%z").to_string()
}

pub fn resolve_project_dir(default_project: &Path, query_project: Option<&str>) -> PathBuf {
    let raw = query_project
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| default_project.to_path_buf());

    let expanded = expand_tilde(&raw);
    fs::canonicalize(&expanded).unwrap_or(expanded)
}

fn expand_tilde(path: &Path) -> PathBuf {
    if let Ok(stripped) = path.strip_prefix("~") {
        if let Some(home) = std::env::var_os("HOME") {
            return PathBuf::from(home).join(stripped);
        }
    }
    path.to_path_buf()
}

pub fn team_dir(project_dir: &Path) -> PathBuf {
    project_dir.join(TEAM_DIR_NAME)
}

pub fn live_dir(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join("live")
}

pub fn sessions_dir(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join("sessions")
}

pub fn ui_dir(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join("ui")
}

pub fn status_path(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join(STATUS_FILE)
}

pub fn config_path(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join(CONFIG_FILE)
}

pub fn checkpoint_path(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join(CHECKPOINT_FILE)
}

pub fn break_request_path(project_dir: &Path) -> PathBuf {
    team_dir(project_dir).join(BREAK_REQUEST_FILE)
}

pub fn session_file_path(project_dir: &Path, session_id: &str) -> PathBuf {
    let safe_sid: String = session_id
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect();
    sessions_dir(project_dir).join(format!("{safe_sid}.json"))
}

/// Atomically write JSON via a temp file in the same parent directory + rename.
pub fn atomic_write_json<T: Serialize + ?Sized>(path: &Path, data: &T) -> StateResult<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let file_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("state.json");
    let seq = TMP_COUNTER.fetch_add(1, Ordering::Relaxed);
    let tmp_name = format!(".{file_name}.{}.{seq}.tmp", std::process::id());
    let tmp_path = path.with_file_name(tmp_name);
    let serialized = serde_json::to_string_pretty(data)?;
    fs::write(&tmp_path, serialized)?;
    if let Err(err) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(StateError::Io(err));
    }
    Ok(())
}

/// Read and deserialize a JSON file, returning `None` if missing or invalid.
pub fn read_json<T: DeserializeOwned>(path: &Path) -> Option<T> {
    let content = fs::read_to_string(path).ok()?;
    serde_json::from_str(&content).ok()
}

/// Read a JSON array from disk, returning an empty `Vec` if missing or invalid.
pub fn read_json_list<T: DeserializeOwned>(path: &Path) -> Vec<T> {
    read_json::<Vec<T>>(path).unwrap_or_default()
}

pub fn load_team_config(project_dir: &Path) -> TeamConfig {
    read_json(&config_path(project_dir)).unwrap_or_default()
}

pub fn save_team_config(project_dir: &Path, cfg: &TeamConfig) -> StateResult<()> {
    atomic_write_json(&config_path(project_dir), cfg)
}

pub fn load_status(project_dir: &Path) -> StatusSnapshot {
    read_json(&status_path(project_dir)).unwrap_or_default()
}

pub fn write_status(
    project_dir: &Path,
    state: &str,
    extra: Option<BTreeMap<String, Value>>,
    fresh: bool,
) -> StateResult<StatusSnapshot> {
    let resolved = fs::canonicalize(project_dir).unwrap_or_else(|_| project_dir.to_path_buf());
    let path = status_path(&resolved);
    let mut snapshot = if fresh {
        StatusSnapshot::default()
    } else {
        read_json(&path).unwrap_or_default()
    };

    snapshot.project_name = resolved
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("")
        .to_string();
    snapshot.project_path = resolved.to_string_lossy().to_string();
    snapshot.state = state.to_string();
    snapshot.pid = Some(std::process::id());
    snapshot.updated_at = Some(now_iso());

    if let Some(extra_map) = extra {
        for (k, v) in extra_map {
            match k.as_str() {
                "phase" => {
                    if let Some(s) = v.as_str() {
                        snapshot.phase = s.to_string();
                    }
                }
                "thinking_level" => {
                    if let Some(s) = v.as_str() {
                        snapshot.thinking_level = s.to_string();
                    }
                }
                "interrupted_reason" => {
                    snapshot.interrupted_reason = v.as_str().map(ToString::to_string);
                }
                _ => {
                    snapshot.extra.insert(k, v);
                }
            }
        }
    }

    atomic_write_json(&path, &snapshot)?;
    Ok(snapshot)
}

pub fn write_lane_status(
    project_dir: &Path,
    lane_key: &str,
    mut lane: LaneStatus,
) -> StateResult<StatusSnapshot> {
    let resolved = fs::canonicalize(project_dir).unwrap_or_else(|_| project_dir.to_path_buf());
    let path = status_path(&resolved);
    let mut snapshot: StatusSnapshot = read_json(&path).unwrap_or_default();
    let now = now_iso();

    lane.updated_at = Some(now.clone());
    if lane.key.is_none() {
        lane.key = Some(lane_key.to_string());
    }
    snapshot.lanes.insert(lane_key.to_string(), lane);
    if snapshot.state.is_empty() || snapshot.state == crate::models::STATE_IDLE {
        snapshot.state = STATE_RUNNING.to_string();
    }
    snapshot.updated_at = Some(now);
    atomic_write_json(&path, &snapshot)?;
    Ok(snapshot)
}

pub fn load_session_record(project_dir: &Path, session_id: &str) -> SessionRecord {
    let path = session_file_path(project_dir, session_id);
    if let Some(record) = read_json::<SessionRecord>(&path) {
        return record;
    }
    let resolved = fs::canonicalize(project_dir).unwrap_or_else(|_| project_dir.to_path_buf());
    let now = now_iso();
    SessionRecord {
        session_id: session_id.to_string(),
        cwd: resolved.to_string_lossy().to_string(),
        created_at: now.clone(),
        updated_at: now,
        prompts: Vec::new(),
        events: Vec::new(),
        last_status: None,
    }
}

pub fn save_session_record(
    project_dir: &Path,
    session_id: &str,
    record: &mut SessionRecord,
) -> StateResult<()> {
    record.updated_at = now_iso();
    atomic_write_json(&session_file_path(project_dir, session_id), record)
}

pub fn append_session_prompt(
    project_dir: &Path,
    session_id: &str,
    user_prompt: &str,
    zed_context: &str,
    thinking_level: &str,
    command: Option<&str>,
) -> StateResult<SessionRecord> {
    let mut rec = load_session_record(project_dir, session_id);
    rec.prompts.push(SessionPromptEntry {
        timestamp: now_iso(),
        prompt: user_prompt.to_string(),
        command: command.unwrap_or("default").to_string(),
        has_zed_context: !zed_context.trim().is_empty(),
        thinking_level: thinking_level.to_string(),
    });
    save_session_record(project_dir, session_id, &mut rec)?;
    Ok(rec)
}

pub fn append_session_status(
    project_dir: &Path,
    session_id: &str,
    state: &str,
    details: BTreeMap<String, Value>,
) -> StateResult<SessionRecord> {
    let mut rec = load_session_record(project_dir, session_id);
    let entry = SessionEventEntry {
        timestamp: now_iso(),
        state: state.to_string(),
        pid: Some(std::process::id()),
        details,
    };
    rec.events.push(entry.clone());
    rec.last_status = Some(entry);
    save_session_record(project_dir, session_id, &mut rec)?;
    Ok(rec)
}

pub fn load_checkpoint(project_dir: &Path) -> Option<Checkpoint> {
    read_json(&checkpoint_path(project_dir))
}

/// Saves a checkpoint. Unless `claim` is true, skips writing if a different `run_id`
/// owns the checkpoint on disk.
pub fn save_checkpoint(
    project_dir: &Path,
    checkpoint: &mut Checkpoint,
    claim: bool,
) -> StateResult<bool> {
    if !claim {
        if let Some(on_disk) = load_checkpoint(project_dir) {
            if let Some(disk_run_id) = on_disk.run_id.as_deref() {
                if !disk_run_id.is_empty() && checkpoint.run_id.as_deref() != Some(disk_run_id) {
                    return Ok(false);
                }
            }
        }
    }
    checkpoint.updated_at = Some(now_iso());
    atomic_write_json(&checkpoint_path(project_dir), checkpoint)?;
    Ok(true)
}

pub fn set_checkpoint_state(
    project_dir: &Path,
    checkpoint: &mut Checkpoint,
    state: &str,
    claim: bool,
    note: Option<String>,
) -> StateResult<bool> {
    checkpoint.state = state.to_string();
    checkpoint.pid = Some(std::process::id());
    if let Some(ref n) = note {
        checkpoint.note = Some(n.clone());
    }
    checkpoint.history.push(CheckpointHistoryEntry {
        timestamp: now_iso(),
        state: state.to_string(),
        processed: checkpoint.processed.clone(),
        event: None,
        error: None,
        note,
    });
    if checkpoint.history.len() > 50 {
        let excess = checkpoint.history.len() - 50;
        checkpoint.history.drain(0..excess);
    }
    save_checkpoint(project_dir, checkpoint, claim)
}

pub fn remaining_issues(checkpoint: &Checkpoint) -> Vec<u64> {
    let done: HashSet<u64> = checkpoint.processed.iter().copied().collect();
    checkpoint
        .selected_issues
        .iter()
        .copied()
        .filter(|id| !done.contains(id))
        .collect()
}

/// Returns true if a process with `pid` is currently alive on the host OS.
pub fn pid_alive(pid: Option<u32>) -> bool {
    let Some(pid) = pid else {
        return false;
    };
    if pid == 0 {
        return false;
    }
    #[cfg(unix)]
    {
        let Ok(raw_pid) = i32::try_from(pid) else {
            return false;
        };
        // SAFETY: `kill(pid, 0)` only checks for process existence and sends no signal.
        let rc = unsafe { libc::kill(raw_pid, 0) };
        if rc == 0 {
            return true;
        }
        let err = std::io::Error::last_os_error();
        err.raw_os_error() == Some(libc::EPERM)
    }
    #[cfg(not(unix))]
    {
        let _ = pid;
        false
    }
}

/// True only if `pid` is a *different*, still-running process.
pub fn owner_alive(pid: Option<u32>) -> bool {
    let Some(pid) = pid else {
        return false;
    };
    if pid == 0 || pid == std::process::id() {
        return false;
    }
    pid_alive(Some(pid))
}

/// Turns stale `RUNNING` markers left behind by dead processes into `INTERRUPTED`.
pub fn reconcile_stale_state(project_dir: &Path, session_id: Option<&str>) -> StateResult<bool> {
    let reason = "Agent process exited mid-run (Zed closed, crash or kill).";
    let tdir = team_dir(project_dir);
    if !tdir.exists() {
        return Ok(false);
    }

    let mut changed = false;

    if let Some(mut cp) = load_checkpoint(project_dir) {
        if cp.state == STATE_RUNNING && !owner_alive(cp.pid) {
            set_checkpoint_state(
                project_dir,
                &mut cp,
                STATE_INTERRUPTED,
                false,
                Some(reason.to_string()),
            )?;
            changed = true;
        }
    }

    let sp = status_path(project_dir);
    if let Some(mut status) = read_json::<StatusSnapshot>(&sp) {
        if status.state == STATE_RUNNING && !owner_alive(status.pid) {
            status.state = STATE_INTERRUPTED.to_string();
            status.interrupted_reason = Some(reason.to_string());
            status.updated_at = Some(now_iso());
            atomic_write_json(&sp, &status)?;
            changed = true;
        }
    }

    if let Some(sid) = session_id {
        let rec = load_session_record(project_dir, sid);
        if let Some(last) = rec.last_status {
            if last.state == STATE_RUNNING && !owner_alive(last.pid) {
                let mut details = BTreeMap::new();
                if let Some(cmd) = last.details.get("command") {
                    details.insert("command".to_string(), cmd.clone());
                }
                details.insert("reason".to_string(), Value::String(reason.to_string()));
                append_session_status(project_dir, sid, STATE_INTERRUPTED, details)?;
                changed = true;
            }
        }
    }

    Ok(changed)
}

/// Parse break time specifications such as `'21:00'`, `'2h'`, `'90m'`, `'1h30m'`, `'1h30'`, `'45'`.
pub fn parse_break_until(text: &str) -> Option<f64> {
    parse_break_until_at(text, now_epoch())
}

pub fn parse_break_until_at(text: &str, now: f64) -> Option<f64> {
    let raw: String = text
        .trim()
        .to_lowercase()
        .chars()
        .filter(|c| !c.is_whitespace())
        .collect();
    if raw.is_empty() {
        return None;
    }

    let dur_hm_re = Regex::new(r"^\d+h\d+m?$").ok()?;
    let clock_hm_re = Regex::new(r"^(?:at)?(\d{1,2})[:.h](\d{2})(?:uhr)?$").ok()?;
    let clock_h_re = Regex::new(r"^(?:at)?(\d{1,2})(?:uhr|o'?clock)$").ok()?;

    if !dur_hm_re.is_match(&raw) {
        if let Some(caps) = clock_hm_re
            .captures(&raw)
            .or_else(|| clock_h_re.captures(&raw))
        {
            let hour: u32 = caps.get(1)?.as_str().parse().ok()?;
            let minute: u32 = caps
                .get(2)
                .and_then(|m| m.as_str().parse().ok())
                .unwrap_or(0);
            if hour < 24 && minute < 60 {
                let dt_now = Local.timestamp_opt(now as i64, 0).single()?;
                let date = dt_now.date_naive();
                let naive = date.and_hms_opt(hour, minute, 0)?;
                let target_dt: DateTime<Local> = Local
                    .from_local_datetime(&naive)
                    .earliest()
                    .or_else(|| Local.from_local_datetime(&naive).latest())?;
                let target = target_dt.timestamp() as f64;
                return Some(if target <= now + 30.0 {
                    target + 86_400.0
                } else {
                    target
                });
            }
        }
    }

    let dur_re = Regex::new(r"^(?:in)?(?:(\d+(?:\.\d+)?)h)?(?:(\d+)(?:m|min)?)?$").ok()?;
    if let Some(caps) = dur_re.captures(&raw) {
        let hours_part = caps.get(1);
        let mins_part = caps.get(2);
        if hours_part.is_some() || mins_part.is_some() {
            let hours: f64 = hours_part
                .and_then(|m| m.as_str().parse().ok())
                .unwrap_or(0.0);
            let mins: f64 = mins_part
                .and_then(|m| m.as_str().parse().ok())
                .unwrap_or(0.0);
            let total_minutes = hours * 60.0 + mins;
            if total_minutes > 0.0 && total_minutes <= 7.0 * 24.0 * 60.0 {
                return Some(now + total_minutes * 60.0);
            }
        }
    }

    None
}

pub fn fmt_clock(epoch: Option<f64>) -> String {
    let Some(ts) = epoch else {
        return "?".to_string();
    };
    let Some(dt) = Local.timestamp_opt(ts as i64, 0).single() else {
        return "?".to_string();
    };
    let today = Local::now().date_naive();
    if dt.date_naive() == today {
        dt.format("%H:%M").to_string()
    } else {
        dt.format("%a %H:%M").to_string()
    }
}

pub fn fmt_wait(seconds: f64) -> String {
    let minutes = (seconds / 60.0).round().max(0.0) as u64;
    if minutes >= 60 {
        format!("{} h {:02} min", minutes / 60, minutes % 60)
    } else {
        format!("{minutes} min")
    }
}

pub fn write_break_request(
    project_dir: &Path,
    action: BreakAction,
    until: Option<f64>,
    source: &str,
    quick: bool,
) -> StateResult<PathBuf> {
    let path = break_request_path(project_dir);
    let req = BreakRequest {
        action,
        until,
        source: source.to_string(),
        quick,
        requested_at: now_epoch(),
    };
    atomic_write_json(&path, &req)?;
    Ok(path)
}

#[derive(Debug, Default)]
struct BreakStateInner {
    requested: bool,
    resume_now: bool,
    until: Option<f64>,
    source: String,
    quick: bool,
}

#[derive(Debug, Default)]
pub struct BreakControl {
    inner: Mutex<BreakStateInner>,
}

impl BreakControl {
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(BreakStateInner {
                requested: false,
                resume_now: false,
                until: None,
                source: String::new(),
                quick: true,
            }),
        }
    }

    pub fn request(&self, until: Option<f64>, source: &str, quick: bool) {
        if let Ok(mut guard) = self.inner.lock() {
            guard.until = until;
            guard.source = source.to_string();
            guard.quick = quick;
            guard.requested = true;
        }
    }

    pub fn clear(&self) {
        if let Ok(mut guard) = self.inner.lock() {
            guard.until = None;
            guard.source.clear();
            guard.requested = false;
            guard.resume_now = false;
        }
    }

    pub fn is_requested(&self) -> bool {
        self.inner.lock().map(|g| g.requested).unwrap_or(false)
    }

    pub fn is_resume_now(&self) -> bool {
        self.inner.lock().map(|g| g.resume_now).unwrap_or(false)
    }

    pub fn until(&self) -> Option<f64> {
        self.inner.lock().ok().and_then(|g| g.until)
    }

    /// Reads and consumes `.agent-team/break_request.json` if present.
    pub fn poll_file(&self, project_dir: &Path) -> Option<BreakRequest> {
        let path = break_request_path(project_dir);
        if !path.exists() {
            return None;
        }
        let req = read_json::<BreakRequest>(&path);
        let _ = fs::remove_file(&path);
        if let Some(ref parsed) = req {
            match parsed.action {
                BreakAction::ResumeNow => {
                    if let Ok(mut guard) = self.inner.lock() {
                        guard.resume_now = true;
                    }
                }
                BreakAction::Break => {
                    self.request(parsed.until, &parsed.source, parsed.quick);
                }
            }
        }
        req
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::models::{AgentSlot, STATE_IDLE};
    use tempfile::tempdir;

    #[test]
    fn atomic_write_and_read_json_roundtrip() {
        let dir = tempdir().expect("tempdir");
        let file = dir.path().join("nested").join("config.json");
        let cfg = TeamConfig {
            thinking_level: "high".to_string(),
            active_providers: vec!["claude".to_string(), "gemini".to_string()],
            ..TeamConfig::default()
        };

        atomic_write_json(&file, &cfg).expect("atomic write");
        let loaded: TeamConfig = read_json(&file).expect("read json");
        assert_eq!(loaded.thinking_level, "high");
        assert_eq!(loaded.active_providers, vec!["claude", "gemini"]);

        // Ensure no leftover .tmp files remain.
        let entries: Vec<_> = fs::read_dir(file.parent().expect("parent"))
            .expect("read_dir")
            .filter_map(Result::ok)
            .collect();
        assert_eq!(entries.len(), 1);
    }

    #[test]
    fn status_and_lane_writes_preserve_fields() {
        let dir = tempdir().expect("tempdir");
        let snap = write_status(dir.path(), STATE_RUNNING, None, true).expect("write_status");
        assert_eq!(snap.state, STATE_RUNNING);
        assert_eq!(snap.pid, Some(std::process::id()));

        let lane = LaneStatus {
            state: Some(STATE_RUNNING.to_string()),
            phase: Some("working".to_string()),
            issue_number: Some(42),
            issue_label: Some("#42".to_string()),
            agents: vec![AgentSlot {
                key: "worker-1".to_string(),
                role: "Developer".to_string(),
                agent: "claude".to_string(),
                status: "running".to_string(),
                ..AgentSlot::default()
            }],
            ..LaneStatus::default()
        };
        let updated = write_lane_status(dir.path(), "42", lane).expect("write_lane");
        assert!(updated.lanes.contains_key("42"));
        assert_eq!(updated.lanes["42"].agents.len(), 1);
        assert_eq!(updated.lanes["42"].issue_number, Some(42));
    }

    #[test]
    fn checkpoint_claim_protection_prevents_clobbering() {
        let dir = tempdir().expect("tempdir");
        let mut cp1 = Checkpoint {
            run_id: Some("run-1".to_string()),
            state: STATE_RUNNING.to_string(),
            selected_issues: vec![1, 2, 3],
            processed: vec![1],
            ..Checkpoint::default()
        };
        assert!(save_checkpoint(dir.path(), &mut cp1, true).expect("save cp1"));
        assert_eq!(remaining_issues(&cp1), vec![2, 3]);

        // Different run_id without claim=true must not overwrite.
        let mut cp2 = Checkpoint {
            run_id: Some("run-2".to_string()),
            state: STATE_IDLE.to_string(),
            ..Checkpoint::default()
        };
        assert!(!save_checkpoint(dir.path(), &mut cp2, false).expect("skip cp2"));
        let disk = load_checkpoint(dir.path()).expect("load cp");
        assert_eq!(disk.run_id.as_deref(), Some("run-1"));

        // With claim=true it takes over.
        assert!(save_checkpoint(dir.path(), &mut cp2, true).expect("claim cp2"));
        let disk2 = load_checkpoint(dir.path()).expect("load cp2");
        assert_eq!(disk2.run_id.as_deref(), Some("run-2"));
    }

    #[test]
    fn reconcile_stale_state_marks_dead_pid_interrupted() {
        let dir = tempdir().expect("tempdir");
        let tdir = team_dir(dir.path());
        fs::create_dir_all(&tdir).expect("mkdir");

        // Write a status and checkpoint owned by our own PID (treated as stale between turns).
        let stale_status = StatusSnapshot {
            state: STATE_RUNNING.to_string(),
            pid: Some(std::process::id()),
            ..StatusSnapshot::default()
        };
        atomic_write_json(&status_path(dir.path()), &stale_status).expect("write status");

        let stale_cp = Checkpoint {
            run_id: Some("run-stale".to_string()),
            state: STATE_RUNNING.to_string(),
            pid: Some(std::process::id()),
            ..Checkpoint::default()
        };
        atomic_write_json(&checkpoint_path(dir.path()), &stale_cp).expect("write cp");

        let reconciled = reconcile_stale_state(dir.path(), None).expect("reconcile");
        assert!(reconciled);
        assert_eq!(load_status(dir.path()).state, STATE_INTERRUPTED);
        assert_eq!(
            load_checkpoint(dir.path()).expect("cp").state,
            STATE_INTERRUPTED
        );
    }

    #[test]
    fn parse_break_until_handles_durations_and_clock_times() {
        let base = 1_700_000_000.0;
        assert_eq!(parse_break_until_at("2h", base), Some(base + 7200.0));
        assert_eq!(parse_break_until_at("90m", base), Some(base + 5400.0));
        assert_eq!(parse_break_until_at("1h30m", base), Some(base + 5400.0));
        assert_eq!(parse_break_until_at("1.5h", base), Some(base + 5400.0));
        assert_eq!(parse_break_until_at("45", base), Some(base + 2700.0));
        assert_eq!(parse_break_until_at("", base), None);
        assert_eq!(parse_break_until_at("nonsense", base), None);
        assert_eq!(parse_break_until_at("999999m", base), None);

        let clock = parse_break_until_at("21:00", base);
        assert!(clock.is_some());
        assert!(clock.unwrap_or(0.0) > base);
    }

    #[test]
    fn break_control_writes_and_consumes_break_file() {
        let dir = tempdir().expect("tempdir");
        let path = write_break_request(dir.path(), BreakAction::Break, Some(12345.0), "ui", true)
            .expect("write break");
        assert!(path.exists());

        let ctrl = BreakControl::new();
        let req = ctrl.poll_file(dir.path()).expect("poll_file");
        assert_eq!(req.action, BreakAction::Break);
        assert_eq!(req.until, Some(12345.0));
        assert!(ctrl.is_requested());
        assert!(!path.exists());

        ctrl.clear();
        assert!(!ctrl.is_requested());

        write_break_request(dir.path(), BreakAction::ResumeNow, None, "zed", true)
            .expect("write resume");
        let req2 = ctrl.poll_file(dir.path()).expect("poll resume");
        assert_eq!(req2.action, BreakAction::ResumeNow);
        assert!(ctrl.is_resume_now());
    }

    #[test]
    fn session_record_appends_prompts_and_events() {
        let dir = tempdir().expect("tempdir");
        append_session_prompt(dir.path(), "sess-1", "/work", "", "medium", Some("work"))
            .expect("append prompt");
        let mut details = BTreeMap::new();
        details.insert("command".to_string(), Value::String("work".to_string()));
        append_session_status(dir.path(), "sess-1", STATE_RUNNING, details).expect("append status");

        let rec = load_session_record(dir.path(), "sess-1");
        assert_eq!(rec.prompts.len(), 1);
        assert_eq!(rec.prompts[0].command, "work");
        assert_eq!(rec.events.len(), 1);
        assert_eq!(
            rec.last_status.as_ref().map(|s| s.state.as_str()),
            Some(STATE_RUNNING)
        );
    }
}
