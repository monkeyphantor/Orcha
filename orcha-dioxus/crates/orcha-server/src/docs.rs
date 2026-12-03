//! Safe access to the team documents in `.agent-team/` (listing, excerpts, reading, archiving).
//!
//! Every file name that comes from a request is checked against [`is_valid_doc_name`]
//! (`^[\w.-]+\.(md|json)$`), so no path separators or traversal sequences can reach the file system.

use std::collections::BTreeMap;
use std::fs;
use std::io::Read;
use std::path::Path;
use std::sync::LazyLock;
use std::time::UNIX_EPOCH;

use orcha_core::models::{DocumentContent, DocumentInfo};
use orcha_core::state::{atomic_write_json, now_epoch, read_json, team_dir, ui_dir};
use regex::Regex;
use serde_json::{Map, Value};

/// Documents older than this are archived automatically (unless manually marked active).
pub const ARCHIVE_AFTER_DAYS: f64 = 3.0;
const EXCERPT_LIMIT: usize = 240;
const EXCERPT_HEAD_BYTES: u64 = 4000;

static DOC_NAME_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[\w.-]+\.(md|json)$").unwrap_or_else(|e| panic!("invalid DOC_NAME_RE: {e}"))
});

/// File-name patterns of the well-known team documents and their display titles.
/// A pattern with a capture group carries the issue number.
const DOC_TITLES: [(&str, &str); 7] = [
    (r"^00-backlog-ranking\.md$", "Backlog Ranking"),
    (r"^01-negotiation-issue-(\d+)\.md$", "Negotiation"),
    (r"^02-contract-issue-(\d+)\.json$", "Contract"),
    (r"^03-consensus-issue-(\d+)\.md$", "Consensus Review"),
    (r"^04-pr-body-issue-(\d+)\.md$", "Pull Request Body"),
    (r"^05-releases\.md$", "Releases"),
    (r"^05-release-history\.md$", "Release History"),
];

static DOC_TITLE_RES: LazyLock<Vec<(Regex, &'static str)>> = LazyLock::new(|| {
    DOC_TITLES
        .iter()
        .filter_map(|(pat, title)| Regex::new(pat).ok().map(|re| (re, *title)))
        .collect()
});

/// True if `name` is a plain team-document file name (no directories, `.md` or `.json`).
pub fn is_valid_doc_name(name: &str) -> bool {
    // `\w` in the regex crate is Unicode-aware like Python's; `..` alone can never match
    // because a suffix is required, and `/` or `\` are not in the allowed set.
    DOC_NAME_RE.is_match(name)
}

fn mtime_epoch(meta: &fs::Metadata) -> f64 {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn doc_title(name: &str) -> (String, Option<String>) {
    for (re, title) in DOC_TITLE_RES.iter() {
        if let Some(caps) = re.captures(name) {
            return (
                title.to_string(),
                caps.get(1).map(|m| m.as_str().to_string()),
            );
        }
    }
    let stem = Path::new(name)
        .file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or(name);
    (stem.to_string(), None)
}

fn truncate_chars(text: &str, max: usize) -> String {
    text.chars().take(max).collect()
}

/// A short plain-text preview of a document (markdown) or a contract summary (json).
pub fn doc_excerpt(path: &Path) -> String {
    if path.extension().and_then(|e| e.to_str()) == Some("json") {
        let Some(data) = read_json::<Value>(path) else {
            return String::new();
        };
        let Some(obj) = data.as_object() else {
            return String::new();
        };
        let subs = obj
            .get("subtasks")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        let parts: Vec<String> = subs
            .iter()
            .take(3)
            .map(|t| {
                let label = t
                    .get("instructions")
                    .filter(|v| !v.is_null() && v.as_str() != Some(""))
                    .or_else(|| t.get("id"))
                    .map(value_to_plain)
                    .unwrap_or_else(|| "None".to_string());
                truncate_chars(&label, 60)
            })
            .collect();
        return format!("{} subtask(s): {}", subs.len(), parts.join("; "));
    }

    let mut head = Vec::new();
    match fs::File::open(path) {
        Ok(f) => {
            if f.take(EXCERPT_HEAD_BYTES).read_to_end(&mut head).is_err() {
                return String::new();
            }
        }
        Err(_) => return String::new(),
    }
    let head = String::from_utf8_lossy(&head);
    const SKIP: [&str; 8] = [
        "#",
        "```",
        "|---",
        "- **Thinking",
        "_Consensus by",
        "{",
        "}",
        "\"",
    ];
    let mut lines: Vec<String> = Vec::new();
    let mut total = 0;
    for ln in head.lines() {
        let t = ln.trim();
        if t.is_empty() || SKIP.iter().any(|p| t.starts_with(p)) {
            continue;
        }
        let cleaned: String = t
            .chars()
            .filter(|c| !matches!(c, '*' | '_' | '`'))
            .collect();
        total += cleaned.chars().count();
        lines.push(cleaned);
        if total > EXCERPT_LIMIT {
            break;
        }
    }
    let text = lines.join(" ");
    if text.chars().count() > EXCERPT_LIMIT {
        format!("{}…", truncate_chars(&text, EXCERPT_LIMIT - 1))
    } else {
        text
    }
}

fn value_to_plain(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    }
}

/// All team documents, newest first, with authors, excerpt and archive state.
pub fn list_documents(project_dir: &Path) -> Vec<DocumentInfo> {
    list_documents_at(project_dir, now_epoch())
}

pub fn list_documents_at(project_dir: &Path, now: f64) -> Vec<DocumentInfo> {
    let tdir = team_dir(project_dir);
    let Ok(entries) = fs::read_dir(&tdir) else {
        return Vec::new();
    };
    let mut names: Vec<String> = entries
        .filter_map(Result::ok)
        .filter(|e| e.file_type().map(|t| t.is_file()).unwrap_or(false))
        .filter_map(|e| e.file_name().into_string().ok())
        .filter(|n| is_valid_doc_name(n))
        // config/status/usage json are not documents
        .filter(|n| !n.ends_with(".json") || n.starts_with("02-contract-"))
        .collect();
    names.sort();

    let meta: Map<String, Value> = read_json(&tdir.join("doc_meta.json")).unwrap_or_default();
    let manual: Map<String, Value> =
        read_json(&ui_dir(project_dir).join("doc_archive.json")).unwrap_or_default();
    let cutoff = now - ARCHIVE_AFTER_DAYS * 86_400.0;

    let mut docs: Vec<DocumentInfo> = names
        .into_iter()
        .filter_map(|name| {
            let path = tdir.join(&name);
            let st = fs::metadata(&path).ok()?;
            let (title, issue) = doc_title(&name);
            let updated_at = mtime_epoch(&st);
            let authors = meta
                .get(&name)
                .and_then(|m| m.get("authors"))
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default();
            let manual_state = manual.get(&name).and_then(Value::as_str);
            let auto = updated_at < cutoff;
            let archived =
                manual_state == Some("archived") || (auto && manual_state != Some("active"));
            Some(DocumentInfo {
                excerpt: doc_excerpt(&path),
                name,
                title,
                issue,
                size: st.len(),
                updated_at,
                authors,
                archived,
            })
        })
        .collect();
    docs.sort_by(|a, b| b.updated_at.total_cmp(&a.updated_at));
    docs
}

/// Read one document. JSON documents are pretty-printed inside a fenced code block.
pub fn read_document(project_dir: &Path, name: &str) -> Option<DocumentContent> {
    if !is_valid_doc_name(name) {
        return None;
    }
    let path = team_dir(project_dir).join(name);
    let st = fs::metadata(&path).ok().filter(fs::Metadata::is_file)?;
    let bytes = fs::read(&path).ok()?;
    let raw = String::from_utf8_lossy(&bytes).into_owned();
    let content = if name.ends_with(".json") {
        match serde_json::from_str::<Value>(&raw)
            .ok()
            .and_then(|v| serde_json::to_string_pretty(&v).ok())
        {
            Some(pretty) => format!("```json\n{pretty}\n```"),
            None => format!("```json\n{raw}\n```"),
        }
    } else {
        raw
    };
    Some(DocumentContent {
        name: name.to_string(),
        content,
        updated_at: mtime_epoch(&st),
    })
}

/// Errors of [`set_doc_archive_state`].
#[derive(Debug, PartialEq, Eq)]
pub enum ArchiveError {
    InvalidName,
    InvalidState,
    Io(String),
}

/// Mark a document as `archived` or `active` (overriding the automatic age rule).
pub fn set_doc_archive_state(
    project_dir: &Path,
    name: &str,
    state: &str,
) -> Result<(), ArchiveError> {
    if !is_valid_doc_name(name) {
        return Err(ArchiveError::InvalidName);
    }
    if !matches!(state, "archived" | "active") {
        return Err(ArchiveError::InvalidState);
    }
    let path = ui_dir(project_dir).join("doc_archive.json");
    let mut data: BTreeMap<String, Value> = read_json(&path).unwrap_or_default();
    data.insert(name.to_string(), Value::String(state.to_string()));
    atomic_write_json(&path, &data).map_err(|e| ArchiveError::Io(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    fn project() -> tempfile::TempDir {
        let dir = tempfile::tempdir().expect("tempdir");
        fs::create_dir_all(dir.path().join(".agent-team")).expect("team dir");
        dir
    }

    #[test]
    fn doc_name_validation_rejects_traversal_and_other_extensions() {
        for ok in [
            "00-backlog-ranking.md",
            "02-contract-issue-7.json",
            "a.b-c_d.md",
        ] {
            assert!(is_valid_doc_name(ok), "{ok} should be valid");
        }
        for bad in [
            "",
            "../secret.md",
            "..",
            "../../etc/passwd",
            "sub/doc.md",
            "sub\\doc.md",
            "/abs.md",
            "doc.txt",
            "doc.md.sh",
            "doc.md\n",
            "doc .md",
            "%2e%2e%2fsecret.md",
        ] {
            assert!(!is_valid_doc_name(bad), "{bad:?} should be rejected");
        }
    }

    #[test]
    fn read_document_refuses_invalid_names_and_missing_files() {
        let dir = project();
        fs::write(dir.path().join("secret.md"), "outside").expect("write");
        assert!(read_document(dir.path(), "../secret.md").is_none());
        assert!(read_document(dir.path(), "missing.md").is_none());
    }

    #[test]
    fn read_document_pretty_prints_json() {
        let dir = project();
        let tdir = dir.path().join(".agent-team");
        fs::write(tdir.join("02-contract-issue-3.json"), r#"{"a":1}"#).expect("write");
        fs::write(tdir.join("01-negotiation-issue-3.md"), "# Hi\nbody").expect("write");
        let doc = read_document(dir.path(), "02-contract-issue-3.json").expect("doc");
        assert!(doc.content.starts_with("```json\n{\n  \"a\": 1\n}"));
        let md = read_document(dir.path(), "01-negotiation-issue-3.md").expect("md");
        assert_eq!(md.content, "# Hi\nbody");
    }

    #[test]
    fn list_documents_titles_excerpts_and_archive_state() {
        let dir = project();
        let tdir = dir.path().join(".agent-team");
        fs::write(tdir.join("status.json"), "{}").expect("write");
        fs::write(tdir.join("notes.txt"), "x").expect("write");
        fs::write(
            tdir.join("03-consensus-issue-12.md"),
            "# Title\n\n**Verdict:** _approved_ `now`\n",
        )
        .expect("write");
        fs::write(
            tdir.join("02-contract-issue-12.json"),
            r#"{"subtasks":[{"id":"t1","instructions":"Do it"},{"id":"t2"}]}"#,
        )
        .expect("write");

        let now = now_epoch();
        let docs = list_documents_at(dir.path(), now);
        assert_eq!(docs.len(), 2);
        let consensus = docs
            .iter()
            .find(|d| d.name.starts_with("03-"))
            .expect("consensus");
        assert_eq!(consensus.title, "Consensus Review");
        assert_eq!(consensus.issue.as_deref(), Some("12"));
        assert_eq!(consensus.excerpt, "Verdict: approved now");
        assert!(!consensus.archived);
        let contract = docs
            .iter()
            .find(|d| d.name.starts_with("02-"))
            .expect("contract");
        assert_eq!(contract.excerpt, "2 subtask(s): Do it; t2");

        // Automatic archive after three days, manual override back to active.
        let later = now + 4.0 * 86_400.0;
        assert!(list_documents_at(dir.path(), later)
            .iter()
            .all(|d| d.archived));
        set_doc_archive_state(dir.path(), "03-consensus-issue-12.md", "active").expect("archive");
        let docs = list_documents_at(dir.path(), later);
        let consensus = docs
            .iter()
            .find(|d| d.name.starts_with("03-"))
            .expect("consensus");
        assert!(!consensus.archived);
    }

    #[test]
    fn archive_state_validates_name_and_state() {
        let dir = project();
        assert_eq!(
            set_doc_archive_state(dir.path(), "../x.md", "archived"),
            Err(ArchiveError::InvalidName)
        );
        assert_eq!(
            set_doc_archive_state(dir.path(), "x.md", "deleted"),
            Err(ArchiveError::InvalidState)
        );
        assert!(set_doc_archive_state(dir.path(), "x.md", "archived").is_ok());
    }
}
