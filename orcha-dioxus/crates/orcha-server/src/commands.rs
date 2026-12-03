//! Write-side actions of the dashboard: queue slash commands for the team server,
//! edit the todo list, and request a break. All input is validated and size-limited.

use std::collections::HashMap;
use std::path::Path;

use orcha_core::models::BreakAction;
use orcha_core::state::{
    atomic_write_json, config_path, now_epoch, parse_break_until, read_json, read_json_list,
    ui_dir, write_break_request, StateError,
};
use serde::Deserialize;
use serde_json::{json, Map, Value};

const MAX_COMMAND_LEN: usize = 32;
const MAX_ARGS_LEN: usize = 2000;
const MAX_TODO_TEXT: usize = 500;
const MAX_TAG_LEN: usize = 20;
const MAX_TODOS: usize = 300;

/// Hard error of a write action (bad input is reported in the JSON body instead).
#[derive(Debug)]
pub struct CommandError(pub String);

impl From<StateError> for CommandError {
    fn from(err: StateError) -> Self {
        Self(err.to_string())
    }
}

fn random_hex(bytes: usize) -> String {
    uuid::Uuid::new_v4().simple().to_string()[..bytes * 2].to_string()
}

fn truncate(text: &str, max: usize) -> String {
    text.chars().take(max).collect()
}

/// `POST /api/command` body.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct CommandBody {
    pub command: Option<Value>,
    pub args: Option<Value>,
}

fn value_text(v: Option<&Value>) -> String {
    match v {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

/// Normalises a slash command name: lower-case `[a-z0-9-]`, at most 32 chars.
pub fn sanitize_command(raw: &str) -> String {
    let cleaned: String = raw
        .trim_start_matches('/')
        .to_lowercase()
        .chars()
        .filter(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == '-')
        .collect();
    truncate(&cleaned, MAX_COMMAND_LEN)
}

/// Drops a command into `.agent-team/ui/inbox/` for the team server to pick up.
pub fn post_command(project_dir: &Path, body: &CommandBody) -> Result<Value, CommandError> {
    let cmd = sanitize_command(&value_text(body.command.as_ref()));
    if cmd.is_empty() {
        return Ok(json!({"error": "no command"}));
    }
    let args = truncate(&value_text(body.args.as_ref()), MAX_ARGS_LEN);
    let cid = format!(
        "{}-{}",
        chrono::Local::now().format("%H%M%S"),
        random_hex(3)
    );
    let path = ui_dir(project_dir)
        .join("inbox")
        .join(format!("{cid}.json"));
    atomic_write_json(
        &path,
        &json!({"id": cid, "command": cmd, "args": args, "ts": now_epoch(), "source": "ui"}),
    )?;
    Ok(json!({"ok": true, "id": cid}))
}

/// `POST /api/todos` body.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct TodoBody {
    pub action: Option<String>,
    pub id: Option<Value>,
    pub text: Option<Value>,
    pub tag: Option<Value>,
    pub on: Option<Value>,
    pub order: Option<Vec<Value>>,
}

fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// Applies one todo action (`add`, `toggle`, `edit`, `tag`, `briefed`, `local`, `delete`,
/// `clear-done`, `move`, `auto`) and returns the updated list.
pub fn update_todos(project_dir: &Path, body: &TodoBody) -> Result<Value, CommandError> {
    let path = ui_dir(project_dir).join("todos.json");
    let mut todos: Vec<Map<String, Value>> = read_json_list::<Value>(&path)
        .into_iter()
        .filter_map(|t| match t {
            Value::Object(m) => Some(m),
            _ => None,
        })
        .collect();
    let act = body.action.as_deref().unwrap_or_default();
    let tid = value_text(body.id.as_ref());
    let text = truncate(value_text(body.text.as_ref()).trim(), MAX_TODO_TEXT);
    let tag = truncate(&value_text(body.tag.as_ref()), MAX_TAG_LEN);
    let now = now_epoch();
    let id_of = |t: &Map<String, Value>| value_text(t.get("id"));

    if act == "add" && !text.is_empty() {
        let mut item = Map::new();
        item.insert("id".into(), json!(random_hex(4)));
        item.insert("text".into(), json!(text));
        item.insert("done".into(), json!(false));
        item.insert("created".into(), json!(now));
        item.insert("tag".into(), json!(tag));
        todos.insert(0, item);
    }
    if !tid.is_empty() {
        for t in todos.iter_mut().filter(|t| id_of(t) == tid) {
            match act {
                "toggle" => {
                    let done = !truthy(t.get("done"));
                    t.insert("done".into(), json!(done));
                    t.insert(
                        "done_at".into(),
                        if done { json!(now) } else { Value::Null },
                    );
                }
                "edit" if !text.is_empty() => {
                    t.insert("text".into(), json!(text));
                }
                "tag" => {
                    t.insert("tag".into(), json!(tag));
                }
                "briefed" => {
                    t.insert("briefed".into(), json!(now));
                }
                "local" => {
                    let local = !truthy(t.get("local"));
                    t.insert("local".into(), json!(local));
                }
                _ => {}
            }
        }
    }
    match act {
        "auto" => {
            // The team turns open todos into backlog issues (server config).
            let cfg_path = config_path(project_dir);
            let mut cfg: Map<String, Value> = read_json(&cfg_path).unwrap_or_default();
            cfg.insert("todos_to_issues".into(), json!(truthy(body.on.as_ref())));
            atomic_write_json(&cfg_path, &cfg)?;
        }
        "delete" => todos.retain(|t| id_of(t) != tid),
        "clear-done" => todos.retain(|t| !truthy(t.get("done"))),
        "move" => {
            if let Some(order) = &body.order {
                let pos: HashMap<String, usize> = order
                    .iter()
                    .enumerate()
                    .map(|(n, id)| (value_text(Some(id)), n))
                    .collect();
                todos.sort_by_key(|t| pos.get(&id_of(t)).copied().unwrap_or(9999));
            }
        }
        _ => {}
    }
    todos.truncate(MAX_TODOS);
    atomic_write_json(&path, &todos)?;
    Ok(json!({"ok": true, "todos": todos}))
}

/// `POST /api/break` body.
#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct BreakBody {
    pub action: Option<String>,
    pub until: Option<Value>,
}

/// Outcome of a break request: `Err` carries a client error payload (HTTP 400).
pub fn request_break(
    project_dir: &Path,
    body: &BreakBody,
) -> Result<Result<Value, Value>, CommandError> {
    let action = match body.action.as_deref().unwrap_or("break") {
        "break" => BreakAction::Break,
        "resume_now" => BreakAction::ResumeNow,
        _ => return Ok(Err(json!({"error": "unknown action"}))),
    };
    let mut until = None;
    if action == BreakAction::Break && truthy(body.until.as_ref()) {
        match parse_break_until(&value_text(body.until.as_ref())) {
            Some(ts) => until = Some(ts),
            None => {
                return Ok(Err(
                    json!({"error": "bad time", "hint": "21:00, 2h, 90m, 1h30m"}),
                ))
            }
        }
    }
    write_break_request(project_dir, action, until, "dashboard", true)?;
    Ok(Ok(json!({"ok": true, "action": action, "until": until})))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn body(v: Value) -> TodoBody {
        serde_json::from_value(v).expect("todo body")
    }

    #[test]
    fn command_names_are_sanitized() {
        assert_eq!(sanitize_command("/Break-And-Wait"), "break-and-wait");
        assert_eq!(sanitize_command("../../rm -rf"), "rm-rf");
        assert_eq!(sanitize_command(&"a".repeat(50)).len(), 32);
        assert_eq!(sanitize_command("!!!"), "");
    }

    #[test]
    fn post_command_writes_inbox_file() {
        let dir = tempfile::tempdir().expect("tempdir");
        let res = post_command(
            dir.path(),
            &CommandBody {
                command: Some(json!("/Status")),
                args: Some(json!("x".repeat(3000))),
            },
        )
        .expect("post");
        let id = res["id"].as_str().expect("id");
        let saved: Value =
            read_json(&ui_dir(dir.path()).join("inbox").join(format!("{id}.json"))).expect("saved");
        assert_eq!(saved["command"], "status");
        assert_eq!(saved["args"].as_str().map(str::len), Some(2000));
        let empty = post_command(dir.path(), &CommandBody::default()).expect("empty");
        assert_eq!(empty["error"], "no command");
    }

    #[test]
    fn todo_actions_roundtrip() {
        let dir = tempfile::tempdir().expect("tempdir");
        let p = dir.path();
        update_todos(
            p,
            &body(json!({"action": "add", "text": "  first  ", "tag": "ui"})),
        )
        .expect("add");
        let res = update_todos(p, &body(json!({"action": "add", "text": "second"}))).expect("add");
        let todos = res["todos"].as_array().expect("todos");
        assert_eq!(todos.len(), 2);
        assert_eq!(todos[1]["text"], "first");
        let first_id = todos[1]["id"].as_str().expect("id").to_string();
        let second_id = todos[0]["id"].as_str().expect("id").to_string();

        let res =
            update_todos(p, &body(json!({"action": "toggle", "id": first_id}))).expect("toggle");
        assert_eq!(res["todos"][1]["done"], true);
        let res = update_todos(
            p,
            &body(json!({"action": "move", "order": [first_id, second_id]})),
        )
        .expect("move");
        assert_eq!(res["todos"][0]["text"], "first");
        let res = update_todos(p, &body(json!({"action": "clear-done"}))).expect("clear");
        assert_eq!(res["todos"].as_array().map(Vec::len), Some(1));
        let res =
            update_todos(p, &body(json!({"action": "delete", "id": second_id}))).expect("delete");
        assert_eq!(res["todos"], json!([]));

        update_todos(p, &body(json!({"action": "auto", "on": true}))).expect("auto");
        let cfg: Value = read_json(&config_path(p)).expect("config");
        assert_eq!(cfg["todos_to_issues"], true);
    }

    #[test]
    fn break_requests_validate_action_and_time() {
        let dir = tempfile::tempdir().expect("tempdir");
        let bad = request_break(
            dir.path(),
            &BreakBody {
                action: Some("explode".into()),
                until: None,
            },
        )
        .expect("io");
        assert!(bad.is_err());
        let bad_time = request_break(
            dir.path(),
            &BreakBody {
                action: None,
                until: Some(json!("soon")),
            },
        )
        .expect("io");
        assert_eq!(
            bad_time.err().map(|v| v["error"].clone()),
            Some(json!("bad time"))
        );
        let ok = request_break(
            dir.path(),
            &BreakBody {
                action: None,
                until: Some(json!("2h")),
            },
        )
        .expect("io")
        .expect("ok");
        assert_eq!(ok["action"], "break");
        assert!(ok["until"].as_f64().is_some_and(|u| u > now_epoch()));
    }
}
