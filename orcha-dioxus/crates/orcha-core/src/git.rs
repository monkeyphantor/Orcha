use std::collections::HashSet;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;

use thiserror::Error;

#[derive(Debug, Error)]
pub enum GitError {
    #[error("failed to execute git: {0}")]
    Io(#[from] std::io::Error),
    #[error("git command failed: {0}")]
    CommandFailed(String),
}

pub type GitResult<T> = Result<T, GitError>;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WorktreeEntry {
    pub path: PathBuf,
    pub branch: Option<String>,
    pub head: Option<String>,
    pub detached: bool,
}

fn run_git(repo_root: &Path, args: &[&str]) -> GitResult<(i32, String, String)> {
    let out = Command::new("git")
        .args(args)
        .current_dir(repo_root)
        .output()?;
    let code = out.status.code().unwrap_or(-1);
    let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
    Ok((code, stdout, stderr))
}

pub fn issue_branch_name(issue_num: u64, task_id: &str) -> String {
    let slug = sanitize_slug(task_id);
    if slug.is_empty() {
        format!("agent/issue-{issue_num}")
    } else {
        format!("agent/issue-{issue_num}-{slug}")
    }
}

pub fn pr_branch_name(model_slug: &str, issue_num: u64, short_slug: &str) -> String {
    let m = sanitize_slug(model_slug);
    let s = sanitize_slug(short_slug);
    let model_part = if m.is_empty() { "agent" } else { &m };
    let slug_part = if s.is_empty() { "work" } else { &s };
    format!("ai/{model_part}/{issue_num}-{slug_part}")
}

fn sanitize_slug(raw: &str) -> String {
    let mut out = String::new();
    let mut prev_dash = false;
    for c in raw.trim().to_lowercase().chars() {
        if c.is_ascii_alphanumeric() {
            out.push(c);
            prev_dash = false;
        } else if !prev_dash && !out.is_empty() {
            out.push('-');
            prev_dash = true;
        }
    }
    out.trim_matches('-').to_string()
}

pub fn matches_issue_branch(branch: &str, issue_num: Option<u64>) -> bool {
    let name = branch.trim();
    if !name.starts_with("agent/") {
        return false;
    }
    let Some(num) = issue_num else {
        return true;
    };
    let prefix = format!("agent/issue-{num}");
    name == prefix || name.starts_with(&format!("{prefix}-"))
}

pub fn parse_worktree_porcelain(output: &str) -> Vec<WorktreeEntry> {
    let mut entries = Vec::new();
    let mut current: Option<WorktreeEntry> = None;

    for line in output.lines().chain(std::iter::once("")) {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            if let Some(entry) = current.take() {
                entries.push(entry);
            }
            continue;
        }
        if let Some(path_str) = trimmed.strip_prefix("worktree ") {
            if let Some(entry) = current.take() {
                entries.push(entry);
            }
            current = Some(WorktreeEntry {
                path: PathBuf::from(path_str.trim()),
                branch: None,
                head: None,
                detached: false,
            });
        } else if let Some(entry) = current.as_mut() {
            if let Some(head) = trimmed.strip_prefix("HEAD ") {
                entry.head = Some(head.trim().to_string());
            } else if let Some(branch) = trimmed.strip_prefix("branch refs/heads/") {
                entry.branch = Some(branch.trim().to_string());
            } else if trimmed == "detached" {
                entry.detached = true;
            }
        }
    }
    entries
}

pub fn list_worktrees(repo_root: &Path) -> GitResult<Vec<WorktreeEntry>> {
    let (code, stdout, stderr) = run_git(repo_root, &["worktree", "list", "--porcelain"])?;
    if code != 0 {
        return Err(GitError::CommandFailed(stderr));
    }
    Ok(parse_worktree_porcelain(&stdout))
}

pub fn active_worktree_branches(repo_root: &Path) -> HashSet<String> {
    list_worktrees(repo_root)
        .unwrap_or_default()
        .into_iter()
        .filter_map(|e| e.branch)
        .collect()
}

pub fn current_branch(repo_root: &Path) -> Option<String> {
    let (code, stdout, _) = run_git(repo_root, &["rev-parse", "--abbrev-ref", "HEAD"]).ok()?;
    if code == 0 && !stdout.is_empty() {
        Some(stdout)
    } else {
        None
    }
}

pub fn branch_exists(repo_root: &Path, branch: &str) -> bool {
    let ref_name = format!("refs/heads/{branch}");
    run_git(repo_root, &["show-ref", "--verify", "--quiet", &ref_name])
        .map(|(code, _, _)| code == 0)
        .unwrap_or(false)
}

pub fn unique_branch_name(
    repo_root: &Path,
    base_branch: &str,
    keep_branches: &HashSet<String>,
    suffix: &str,
) -> String {
    if keep_branches.contains(base_branch) || !branch_exists(repo_root, base_branch) {
        return base_branch.to_string();
    }
    let mut candidate = format!("{base_branch}-{suffix}");
    let mut idx: u32 = 2;
    while branch_exists(repo_root, &candidate) {
        candidate = format!("{base_branch}-{suffix}-{idx}");
        idx += 1;
    }
    candidate
}

/// Removes any secondary worktrees that still hold `branch` checked out.
pub fn free_branch(repo_root: &Path, branch: &str) -> GitResult<Vec<PathBuf>> {
    let entries = list_worktrees(repo_root)?;
    let main_real = fs::canonicalize(repo_root).unwrap_or_else(|_| repo_root.to_path_buf());
    let mut removed = Vec::new();

    for entry in entries {
        if entry.branch.as_deref() != Some(branch) {
            continue;
        }
        let wt_real = fs::canonicalize(&entry.path).unwrap_or_else(|_| entry.path.clone());
        if wt_real == main_real {
            continue;
        }
        let wt_str = entry.path.to_string_lossy().to_string();
        let _ = run_git(repo_root, &["worktree", "remove", "--force", &wt_str]);
        if entry.path.exists() {
            let _ = fs::remove_dir_all(&entry.path);
        }
        removed.push(entry.path);
    }

    if !removed.is_empty() {
        let _ = run_git(repo_root, &["worktree", "prune"]);
    }
    Ok(removed)
}

/// Verifies `start_ref`, clears any stale worktree/branch attachment, and creates a worktree.
pub fn add_worktree_safely(
    repo_root: &Path,
    branch: &str,
    wt_dir: &Path,
    start_ref: &str,
) -> GitResult<()> {
    let commit_spec = format!("{start_ref}^{{commit}}");
    let (rev_code, _, rev_err) = run_git(repo_root, &["rev-parse", "--verify", &commit_spec])?;
    if rev_code != 0 {
        return Err(GitError::CommandFailed(format!(
            "invalid start commit `{start_ref}`: {rev_err}"
        )));
    }

    let wt_str = wt_dir.to_string_lossy().to_string();
    let _ = run_git(repo_root, &["worktree", "remove", "--force", &wt_str]);
    let _ = free_branch(repo_root, branch);
    if wt_dir.exists() {
        let _ = fs::remove_dir_all(wt_dir);
    }
    let _ = run_git(repo_root, &["worktree", "prune"]);

    let (code, stdout, stderr) = run_git(
        repo_root,
        &["worktree", "add", "-B", branch, &wt_str, start_ref],
    )?;
    if code == 0 {
        return Ok(());
    }

    let first_err = if !stderr.is_empty() { stderr } else { stdout };
    let _ = run_git(repo_root, &["worktree", "prune"]);
    let (code2, stdout2, stderr2) = run_git(
        repo_root,
        &["worktree", "add", "-B", branch, &wt_str, start_ref],
    )?;
    if code2 == 0 {
        return Ok(());
    }
    let second_err = if !stderr2.is_empty() {
        stderr2
    } else {
        stdout2
    };
    Err(GitError::CommandFailed(format!(
        "`git worktree add -B {branch} {wt_str} {start_ref}` failed (exit {code2}): {first_err} | retry: {second_err}"
    )))
}

pub fn cleanup_failed_artifacts(
    repo_root: &Path,
    created_worktrees: &[PathBuf],
    created_branches: &[String],
    delete_branches: bool,
    keep_branches: &HashSet<String>,
    issue_num: Option<u64>,
) -> Vec<String> {
    let mut actions = Vec::new();
    let main_real = fs::canonicalize(repo_root).unwrap_or_else(|_| repo_root.to_path_buf());

    for wt in created_worktrees {
        let wt_real = fs::canonicalize(wt).unwrap_or_else(|_| wt.clone());
        if wt_real == main_real {
            continue;
        }
        let wt_str = wt.to_string_lossy().to_string();
        let _ = run_git(repo_root, &["worktree", "remove", "--force", &wt_str]);
        if wt.exists() {
            let _ = fs::remove_dir_all(wt);
        }
        actions.push(format!("removed worktree `{wt_str}`"));
    }

    let _ = run_git(repo_root, &["worktree", "prune"]);
    actions.push("pruned git worktrees".to_string());

    if delete_branches {
        let active = active_worktree_branches(repo_root);
        let mut seen = HashSet::new();
        for branch in created_branches {
            if !seen.insert(branch.clone()) || !matches_issue_branch(branch, issue_num) {
                continue;
            }
            if keep_branches.contains(branch) {
                actions.push(format!("kept branch `{branch}` (saved for /resume)"));
                continue;
            }
            if active.contains(branch) {
                actions.push(format!("kept branch `{branch}` (checked out in worktree)"));
                continue;
            }
            if let Ok((0, _, _)) = run_git(repo_root, &["branch", "-D", branch]) {
                actions.push(format!("deleted branch `{branch}`"));
            }
        }
    }

    actions
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn branch_naming_and_issue_matching() {
        assert_eq!(issue_branch_name(42, "task_1"), "agent/issue-42-task-1");
        assert_eq!(
            pr_branch_name("Claude Opus", 76, "Drawer Fade In!"),
            "ai/claude-opus/76-drawer-fade-in"
        );
        assert!(matches_issue_branch("agent/issue-42-task-1", Some(42)));
        assert!(matches_issue_branch("agent/issue-42", Some(42)));
        assert!(!matches_issue_branch("agent/issue-420-task-1", Some(42)));
        assert!(!matches_issue_branch("main", None));
        assert!(matches_issue_branch("agent/issue-7-fix", None));
    }

    #[test]
    fn porcelain_worktree_parser_extracts_paths_and_branches() {
        let sample = "\
worktree /repo/main
HEAD 1111111111111111111111111111111111111111
branch refs/heads/main

worktree /tmp/repo-agent-issue-2-task-1
HEAD 2222222222222222222222222222222222222222
branch refs/heads/agent/issue-2-task-1

worktree /tmp/detached-wt
HEAD 3333333333333333333333333333333333333333
detached
";
        let parsed = parse_worktree_porcelain(sample);
        assert_eq!(parsed.len(), 3);
        assert_eq!(parsed[0].branch.as_deref(), Some("main"));
        assert_eq!(parsed[1].branch.as_deref(), Some("agent/issue-2-task-1"));
        assert!(parsed[2].detached);
        assert!(parsed[2].branch.is_none());
    }
}
