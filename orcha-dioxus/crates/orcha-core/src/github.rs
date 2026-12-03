use std::collections::BTreeMap;
use std::path::Path;
use std::process::Command;

use chrono::DateTime;
use regex::Regex;
use serde_json::Value;

use crate::models::{
    AgentPr, GitHubBoardColumn, GitHubBoardColumns, GitHubInfo, GitHubIssueItem, HeartbeatState,
};
use crate::state::now_epoch;

const DEFAULT_STALE_MINUTES: f64 = 20.0;

const Q_BOARD: &str = r#"
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    projectsV2(first: 10) {
      nodes {
        id number title url closed
        status: field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
      }
    }
  }
}"#;

const Q_BOARD_ITEMS: &str = r#"
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on ProjectV2 {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          updatedAt
          status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          heartbeat: fieldValueByName(name: "Agent Heartbeat") { ... on ProjectV2ItemFieldTextValue { text } }
          content { ... on Issue { number title url state updatedAt repository { nameWithOwner } } }
        }
      }
    }
  }
}"#;

const M_UPDATE_STATUS: &str = r#"
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(
    input: {
      projectId: $projectId
      itemId: $itemId
      fieldId: $fieldId
      value: { singleSelectOptionId: $optionId }
    }
  ) {
    projectV2Item { id }
  }
}"#;

fn run_cmd(cmd: &str, args: &[&str], cwd: &Path) -> (i32, String) {
    match Command::new(cmd).args(args).current_dir(cwd).output() {
        Ok(out) => (
            out.status.code().unwrap_or(-1),
            String::from_utf8_lossy(&out.stdout).trim().to_string(),
        ),
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => (127, String::new()),
        Err(_) => (1, String::new()),
    }
}

pub fn parse_github_remote(remote: &str) -> Option<(String, String)> {
    let re = Regex::new(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(?:\.git)?/?$").ok()?;
    let caps = re.captures(remote.trim())?;
    let owner = caps.get(1)?.as_str().to_string();
    let name = caps.get(2)?.as_str().to_string();
    Some((owner, name))
}

pub fn parse_heartbeat_state(text: &str, now: f64, stale_minutes: f64) -> Option<HeartbeatState> {
    if text.trim().is_empty() {
        return None;
    }
    if text.starts_with("acp-pr") {
        return Some(HeartbeatState {
            state: "pr".to_string(),
            ago: None,
            host: None,
        });
    }
    let re = Regex::new(r"acp-heartbeat\s+(\S+)\s+host=(\S+)").ok()?;
    let caps = re.captures(text)?;
    let ts_str = caps.get(1)?.as_str();
    let host = caps.get(2)?.as_str().to_string();
    let dt = DateTime::parse_from_rfc3339(ts_str).ok()?;
    let age = (now - dt.timestamp() as f64).max(0.0);
    let mins = (age / 60.0) as u64;
    let ago = if mins < 120 {
        format!("{mins}m")
    } else {
        format!("{}h", mins / 60)
    };
    let state = if age > stale_minutes * 60.0 {
        "stale"
    } else {
        "alive"
    };
    Some(HeartbeatState {
        state: state.to_string(),
        ago: Some(ago),
        host: Some(host),
    })
}

pub fn run_graphql(project_dir: &Path, query: &str, variables: &[(&str, &str)]) -> Option<Value> {
    let mut args = vec![
        "api".to_string(),
        "graphql".to_string(),
        "-f".to_string(),
        format!("query={query}"),
    ];
    for (k, v) in variables {
        args.push("-f".to_string());
        args.push(format!("{k}={v}"));
    }
    let arg_refs: Vec<&str> = args.iter().map(String::as_str).collect();
    let (code, out) = run_cmd("gh", &arg_refs, project_dir);
    if code != 0 || out.is_empty() {
        return None;
    }
    let parsed: Value = serde_json::from_str(&out).ok()?;
    if parsed.get("errors").is_some() {
        return None;
    }
    parsed.get("data").cloned()
}

pub fn fetch_issue_columns(
    project_dir: &Path,
    owner: &str,
    name: &str,
) -> Option<GitHubBoardColumns> {
    let data = run_graphql(project_dir, Q_BOARD, &[("owner", owner), ("name", name)])?;
    let nodes = data
        .pointer("/repository/projectsV2/nodes")
        .and_then(Value::as_array)?;

    let mut boards: Vec<&Value> = nodes
        .iter()
        .filter(|n| {
            !n.get("closed").and_then(Value::as_bool).unwrap_or(false)
                && n.pointer("/status/options")
                    .and_then(Value::as_array)
                    .map(|o| !o.is_empty())
                    .unwrap_or(false)
        })
        .collect();

    if let Ok(pinned) = std::env::var("ACP_PROJECT_NUMBER") {
        let trimmed = pinned.trim();
        if !trimmed.is_empty() && trimmed.chars().all(|c| c.is_ascii_digit()) {
            let matching: Vec<&Value> = boards
                .iter()
                .copied()
                .filter(|b| {
                    b.get("number")
                        .and_then(Value::as_u64)
                        .map(|n| n.to_string() == trimmed)
                        .unwrap_or(false)
                })
                .collect();
            if !matching.is_empty() {
                boards = matching;
            }
        }
    }

    let board = *boards.first()?;
    let board_id = board.get("id").and_then(Value::as_str)?;
    let order: Vec<String> = board
        .pointer("/status/options")
        .and_then(Value::as_array)?
        .iter()
        .filter_map(|o| {
            o.get("name")
                .and_then(Value::as_str)
                .map(ToString::to_string)
        })
        .collect();

    let mut columns: BTreeMap<String, Vec<GitHubIssueItem>> = BTreeMap::new();
    for col in &order {
        columns.insert(col.clone(), Vec::new());
    }

    let repo_lower = format!("{owner}/{name}").to_lowercase();
    let stale_mins = std::env::var("ACP_STALE_MINUTES")
        .ok()
        .and_then(|v| v.parse::<f64>().ok())
        .unwrap_or(DEFAULT_STALE_MINUTES);
    let now = now_epoch();

    let mut cursor: Option<String> = None;
    for _ in 0..20 {
        let mut vars = vec![("id", board_id)];
        if let Some(ref c) = cursor {
            vars.push(("cursor", c.as_str()));
        }
        let Some(page) = run_graphql(project_dir, Q_BOARD_ITEMS, &vars) else {
            break;
        };
        let Some(items) = page.pointer("/node/items") else {
            break;
        };
        if let Some(item_nodes) = items.get("nodes").and_then(Value::as_array) {
            for node in item_nodes {
                let Some(content) = node.get("content").and_then(Value::as_object) else {
                    continue;
                };
                let Some(number) = content.get("number").and_then(Value::as_u64) else {
                    continue;
                };
                let item_repo = content
                    .get("repository")
                    .and_then(|r| r.get("nameWithOwner"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_lowercase();
                if item_repo != repo_lower {
                    continue;
                }
                let status_name = node
                    .pointer("/status/name")
                    .and_then(Value::as_str)
                    .unwrap_or("No status")
                    .to_string();
                let hb_text = node
                    .pointer("/heartbeat/text")
                    .and_then(Value::as_str)
                    .unwrap_or("");
                let updated_at = content
                    .get("updatedAt")
                    .or_else(|| node.get("updatedAt"))
                    .and_then(Value::as_str)
                    .map(ToString::to_string);

                columns
                    .entry(status_name)
                    .or_default()
                    .push(GitHubIssueItem {
                        number,
                        title: content
                            .get("title")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string(),
                        url: content
                            .get("url")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string(),
                        state: content
                            .get("state")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string(),
                        updated_at,
                        heartbeat: parse_heartbeat_state(hb_text, now, stale_mins),
                        labels: None,
                    });
            }
        }
        let has_next = items
            .pointer("/pageInfo/hasNextPage")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if !has_next {
            break;
        }
        cursor = items
            .pointer("/pageInfo/endCursor")
            .and_then(Value::as_str)
            .map(ToString::to_string);
    }

    let mut ordered_cols = Vec::new();
    let mut seen_names = std::collections::HashSet::new();
    let extra_keys: Vec<String> = columns.keys().cloned().collect();
    for col_name in order.into_iter().chain(extra_keys) {
        if !seen_names.insert(col_name.clone()) {
            continue;
        }
        if let Some(mut items) = columns.remove(&col_name) {
            items.sort_by(|a, b| b.updated_at.cmp(&a.updated_at));
            let total = items.len();
            items.truncate(60);
            ordered_cols.push(GitHubBoardColumn {
                name: col_name,
                items,
                total,
            });
        }
    }

    Some(GitHubBoardColumns {
        source: "board".to_string(),
        title: board
            .get("title")
            .and_then(Value::as_str)
            .map(ToString::to_string),
        url: board
            .get("url")
            .and_then(Value::as_str)
            .map(ToString::to_string),
        number: board.get("number").and_then(Value::as_u64),
        note: None,
        columns: ordered_cols,
    })
}

pub fn fetch_issue_columns_fallback(project_dir: &Path) -> Option<GitHubBoardColumns> {
    let (code, out) = run_cmd(
        "gh",
        &[
            "issue",
            "list",
            "--state",
            "all",
            "--limit",
            "80",
            "--json",
            "number,title,url,state,labels,updatedAt",
        ],
        project_dir,
    );
    if code != 0 {
        return None;
    }
    let items: Vec<Value> = serde_json::from_str(&out).ok()?;
    let mut open = Vec::new();
    let mut in_review = Vec::new();
    let mut closed = Vec::new();

    for it in items {
        let Some(number) = it.get("number").and_then(Value::as_u64) else {
            continue;
        };
        let mut labels: Vec<String> = it
            .get("labels")
            .and_then(Value::as_array)
            .map(|arr| {
                arr.iter()
                    .filter_map(|l| {
                        l.get("name")
                            .and_then(Value::as_str)
                            .map(ToString::to_string)
                    })
                    .collect()
            })
            .unwrap_or_default();
        labels.sort();
        let state = it
            .get("state")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let entry = GitHubIssueItem {
            number,
            title: it
                .get("title")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            url: it
                .get("url")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            state: state.clone(),
            updated_at: it
                .get("updatedAt")
                .and_then(Value::as_str)
                .map(ToString::to_string),
            heartbeat: None,
            labels: Some(labels.clone()),
        };
        if state == "CLOSED" {
            closed.push(entry);
        } else if labels.iter().any(|l| l == "in-review") {
            in_review.push(entry);
        } else {
            open.push(entry);
        }
    }

    let make_col = |name: &str, mut list: Vec<GitHubIssueItem>| {
        let total = list.len();
        list.truncate(60);
        GitHubBoardColumn {
            name: name.to_string(),
            items: list,
            total,
        }
    };

    Some(GitHubBoardColumns {
        source: "issues".to_string(),
        title: None,
        url: None,
        number: None,
        note: None,
        columns: vec![
            make_col("Open", open),
            make_col("In Review", in_review),
            make_col("Closed", closed),
        ],
    })
}

pub fn update_issue_status(
    project_dir: &Path,
    project_id: &str,
    item_id: &str,
    field_id: &str,
    option_id: &str,
) -> bool {
    run_graphql(
        project_dir,
        M_UPDATE_STATUS,
        &[
            ("projectId", project_id),
            ("itemId", item_id),
            ("fieldId", field_id),
            ("optionId", option_id),
        ],
    )
    .is_some()
}

pub fn fetch_github_info(project_dir: &Path) -> GitHubInfo {
    let mut info = GitHubInfo::default();
    let (code, remote) = run_cmd("git", &["remote", "get-url", "origin"], project_dir);
    let parsed = if code == 0 {
        parse_github_remote(&remote)
    } else {
        None
    };

    let Some((owner, name)) = parsed else {
        info.status = if code == 0 && !remote.is_empty() {
            "not-github".to_string()
        } else {
            "no-remote".to_string()
        };
        return info;
    };

    info.name_with_owner = Some(format!("{owner}/{name}"));
    info.url = Some(format!("https://github.com/{owner}/{name}"));

    let (repo_code, repo_out) = run_cmd(
        "gh",
        &[
            "repo",
            "view",
            "--json",
            "nameWithOwner,url,description,isPrivate,defaultBranchRef,stargazerCount,homepageUrl",
        ],
        project_dir,
    );
    if repo_code == 127 {
        info.status = "gh-missing".to_string();
        return info;
    }
    if repo_code != 0 {
        info.status = "gh-error".to_string();
        return info;
    }
    if let Ok(repo) = serde_json::from_str::<Value>(&repo_out) {
        if let Some(nwo) = repo.get("nameWithOwner").and_then(Value::as_str) {
            info.name_with_owner = Some(nwo.to_string());
        }
        if let Some(url) = repo.get("url").and_then(Value::as_str) {
            info.url = Some(url.to_string());
        }
        info.description = Some(
            repo.get("description")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
        );
        info.private = repo.get("isPrivate").and_then(Value::as_bool);
        info.default_branch = repo
            .pointer("/defaultBranchRef/name")
            .and_then(Value::as_str)
            .map(ToString::to_string);
        info.stars = repo.get("stargazerCount").and_then(Value::as_u64);
        info.homepage = Some(
            repo.get("homepageUrl")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
        );
    }

    let (pr_code, pr_out) = run_cmd(
        "gh",
        &[
            "pr",
            "list",
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,title,url,isDraft,headRefName,updatedAt",
        ],
        project_dir,
    );
    if pr_code == 0 {
        if let Ok(mut prs) = serde_json::from_str::<Vec<AgentPr>>(&pr_out) {
            prs.retain(|p| {
                p.head_ref_name.starts_with("agent/") || p.head_ref_name.starts_with("ai/")
            });
            prs.sort_by(|a, b| b.updated_at.cmp(&a.updated_at));
            info.agent_prs = Some(prs);
        }
    }

    let board = fetch_issue_columns(project_dir, &owner, &name);
    if let Some(b) = board {
        info.issues = Some(b);
    } else if let Some(mut fb) = fetch_issue_columns_fallback(project_dir) {
        fb.note = Some(
            "No readable project board: run `gh auth refresh -s project` if issues live on a board."
                .to_string(),
        );
        info.issues = Some(fb);
    }

    for (label, target) in [
        ("todo", &mut info.todo_count),
        ("in-review", &mut info.in_review_count),
    ] {
        let (c, o) = run_cmd(
            "gh",
            &[
                "issue", "list", "--state", "open", "--label", label, "--limit", "500", "--json",
                "number",
            ],
            project_dir,
        );
        if c == 0 {
            if let Ok(list) = serde_json::from_str::<Vec<Value>>(&o) {
                *target = Some(list.len());
            }
        }
    }

    info.status = "ok".to_string();
    info
}

#[derive(Debug, Clone)]
pub struct LiveStatusSubtask {
    pub id: String,
    pub label: String,
    pub done: bool,
    pub agent: Option<String>,
}

#[derive(Debug, Clone)]
pub struct LiveStatusComment<'a> {
    pub issue_number: u64,
    pub phase: &'a str,
    pub models: &'a [String],
    pub subtasks: &'a [LiveStatusSubtask],
    pub review_verdict: Option<&'a str>,
    pub cost_usd: Option<f64>,
}

pub fn format_live_status_comment(status: &LiveStatusComment<'_>) -> String {
    let mut lines = Vec::new();
    lines.push(format!(
        "<!-- orcha-live-status:issue-{} -->",
        status.issue_number
    ));
    lines.push(format!(
        "### Orcha Live Status — Issue #{}",
        status.issue_number
    ));
    lines.push(format!("- **Phase:** `{}`", status.phase));
    if !status.models.is_empty() {
        lines.push(format!("- **Models:** {}", status.models.join(", ")));
    }
    if let Some(verdict) = status.review_verdict {
        lines.push(format!("- **Review verdict:** **{verdict}**"));
    }
    if let Some(cost) = status.cost_usd {
        lines.push(format!("- **Estimated cost:** `${cost:.3}`"));
    }
    if !status.subtasks.is_empty() {
        lines.push(String::new());
        lines.push("#### Subtasks".to_string());
        for st in status.subtasks {
            let mark = if st.done { "x" } else { " " };
            let agent_part = st
                .agent
                .as_deref()
                .map(|a| format!(" _({a})_"))
                .unwrap_or_default();
            lines.push(format!(
                "- [{mark}] `{}`: {}{}",
                st.id, st.label, agent_part
            ));
        }
    }
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_github_remote_supports_ssh_and_https() {
        assert_eq!(
            parse_github_remote("git@github.com:org/orcha.git"),
            Some(("org".to_string(), "orcha".to_string()))
        );
        assert_eq!(
            parse_github_remote("https://github.com/my-org/my-repo"),
            Some(("my-org".to_string(), "my-repo".to_string()))
        );
        assert_eq!(parse_github_remote("https://gitlab.com/org/repo.git"), None);
    }

    #[test]
    fn parse_heartbeat_state_detects_pr_alive_and_stale() {
        let pr = parse_heartbeat_state("acp-pr #12", 1_700_000_000.0, 20.0).expect("pr");
        assert_eq!(pr.state, "pr");

        let alive = parse_heartbeat_state(
            "acp-heartbeat 2026-12-03T04:00:00+00:00 host=macbook",
            DateTime::parse_from_rfc3339("2026-12-03T04:05:00+00:00")
                .expect("dt")
                .timestamp() as f64,
            20.0,
        )
        .expect("alive");
        assert_eq!(alive.state, "alive");
        assert_eq!(alive.ago.as_deref(), Some("5m"));
        assert_eq!(alive.host.as_deref(), Some("macbook"));

        let stale = parse_heartbeat_state(
            "acp-heartbeat 2026-12-03T03:00:00+00:00 host=macbook",
            DateTime::parse_from_rfc3339("2026-12-03T04:05:00+00:00")
                .expect("dt")
                .timestamp() as f64,
            20.0,
        )
        .expect("stale");
        assert_eq!(stale.state, "stale");
    }

    #[test]
    fn format_live_status_comment_renders_markdown_checklist() {
        let models = vec!["claude".to_string(), "gemini".to_string()];
        let subtasks = vec![
            LiveStatusSubtask {
                id: "task-1".to_string(),
                label: "Core crates".to_string(),
                done: true,
                agent: Some("Developer".to_string()),
            },
            LiveStatusSubtask {
                id: "task-2".to_string(),
                label: "UI".to_string(),
                done: false,
                agent: None,
            },
        ];
        let md = format_live_status_comment(&LiveStatusComment {
            issue_number: 2,
            phase: "working",
            models: &models,
            subtasks: &subtasks,
            review_verdict: Some("APPROVED"),
            cost_usd: Some(0.125),
        });
        assert!(md.contains("orcha-live-status:issue-2"));
        assert!(md.contains("- [x] `task-1`: Core crates _(Developer)_"));
        assert!(md.contains("- [ ] `task-2`: UI"));
        assert!(md.contains("**APPROVED**"));
        assert!(md.contains("$0.125"));
    }
}
