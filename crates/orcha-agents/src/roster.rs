//! Team roster for Orcha - UI: every provider the team could use (installed?,
//! on the team?, usable?) and its model choices. Port of the roster part of
//! 22_roster_and_github.py. Model lists come from the static/known lists and
//! the cache in `ui/roster.json`; live per-CLI model discovery is not ported yet.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use orcha_core::config::{
    ALL_PROVIDERS, DEFAULT_PROVIDERS, aws_credentials_present, cfg_str, disabled_models,
    known_models, local_model,
};
use orcha_core::env::which;
use orcha_core::state::{atomic_write_json, load_team_config, now_epoch, save_team_config, ui_dir};
use serde_json::{Value, json};

use crate::endpoints::normalize_providers;
use crate::invoke::{ollama_exe, openrouter_api_key};

/// (label, cli, description)
pub fn provider_info(pid: &str) -> (&'static str, &'static str, &'static str) {
    match pid {
        "claude" => ("Claude", "claude", "Anthropic Claude Code CLI"),
        "gemini" => ("Gemini", "agy", "Google Gemini / Antigravity CLI"),
        "open_ai" => ("OpenAI Codex", "codex", "OpenAI Codex CLI"),
        "opencode" => (
            "OpenCode",
            "opencode",
            "OpenCode (e.g. your OpenCode Go plan)",
        ),
        "openrouter" => (
            "OpenRouter",
            "opencode",
            "Free :free models through OpenCode",
        ),
        "local" => (
            "Local (Ollama)",
            "ollama",
            "A model on this Mac, small tasks only",
        ),
        "copilot" => (
            "GitHub Copilot",
            "copilot",
            "GitHub Copilot CLI · counts premium requests",
        ),
        "kimi" => ("Kimi", "kimi", "Moonshot Kimi CLI (Kimi K2)"),
        "bedrock" => (
            "Amazon Bedrock",
            "claude",
            "Claude Code running on your AWS account (credits)",
        ),
        "azure" => (
            "Microsoft Azure",
            "codex",
            "Codex CLI on your Azure OpenAI deployments",
        ),
        _ => ("", "", ""),
    }
}

/// Config key that pins a provider's model ("" = automatic choice).
pub fn model_key(pid: &str) -> &'static str {
    match pid {
        "opencode" => "opencode_model",
        "openrouter" => "openrouter_model",
        "local" => "local_model",
        "copilot" => "copilot_model",
        "kimi" => "kimi_model",
        "claude" => "claude_model",
        "open_ai" => "codex_model",
        "gemini" => "gemini_model",
        "bedrock" => "bedrock_model",
        "azure" => "azure_model",
        _ => "",
    }
}

static ROSTER_LOCK: Mutex<()> = Mutex::new(());

pub fn roster_path(cwd: &Path) -> PathBuf {
    ui_dir(cwd).join("roster.json")
}

fn model_tier(pid: &str) -> &'static str {
    match pid {
        "claude" => "alias",
        "azure" => "deployment",
        "local" => "local",
        "openrouter" => "free",
        _ => "",
    }
}

/// Builds the roster and writes it to `ui/roster.json` for the dashboard.
pub fn roster_snapshot(cwd: &Path, refresh: bool) -> Value {
    let cfg = load_team_config(cwd);
    let active = normalize_providers(cfg.active_providers.iter());
    let off = disabled_models(&cfg);
    let old: Value = std::fs::read_to_string(roster_path(cwd))
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_else(|| json!({}));
    let old_models: BTreeMap<String, Vec<Value>> = old["providers"]
        .as_array()
        .map(|ps| {
            ps.iter()
                .filter_map(|p| {
                    Some((
                        p["id"].as_str()?.to_string(),
                        p["models"].as_array()?.clone(),
                    ))
                })
                .collect()
        })
        .unwrap_or_default();

    let mut providers = Vec::new();
    for pid in ALL_PROVIDERS {
        let (label, cli, desc) = provider_info(pid);
        let path = if *pid == "local" {
            ollama_exe()
        } else {
            which(cli)
        };
        let mut reason = if path.is_some() {
            String::new()
        } else {
            format!("`{cli}` not found on PATH")
        };
        let mut models: Vec<Value> = old_models
            .get(*pid)
            .cloned()
            .unwrap_or_default()
            .into_iter()
            .filter(|m| m["id"].as_str().is_some_and(|s| !s.is_empty()))
            .map(|m| json!({"id": m["id"], "tier": m["tier"].as_str().unwrap_or("")}))
            .collect();
        if path.is_some() && (refresh || models.is_empty()) {
            let fresh = known_models(cwd, &cfg, pid);
            if !fresh.is_empty() {
                models = fresh
                    .into_iter()
                    .map(|id| json!({"id": id, "tier": model_tier(pid)}))
                    .collect();
            }
        }
        if path.is_some() {
            if *pid == "openrouter" && openrouter_api_key().is_none() {
                reason =
                    "no OpenRouter key yet (OPENROUTER_API_KEY or /connect in OpenCode)".into();
            }
            if *pid == "bedrock" && !aws_credentials_present(&cfg) {
                reason =
                    "no AWS credentials yet (aws configure, or /setup bedrock <region>)".into();
            }
            if *pid == "azure" && cfg_str(&cfg, "azure_endpoint").is_none() {
                reason = "not configured: /setup azure <endpoint> <key> <deployments>".into();
            }
            if *pid == "local" && local_model(&cfg).is_none() {
                reason = "pick a local model below (or run /setup local)".into();
            }
        }
        let key = model_key(pid);
        let mut cur = if *pid == "local" {
            cfg.local_model.clone().unwrap_or_default()
        } else {
            cfg_str(&cfg, key).unwrap_or("").to_string()
        };
        if *pid == "openrouter" && !cur.is_empty() && !cur.starts_with("openrouter/") {
            cur = format!("openrouter/{cur}");
        }
        let models: Vec<Value> = models
            .into_iter()
            .map(|mut m| {
                let on = !off.contains(m["id"].as_str().unwrap_or(""));
                m["on"] = json!(on);
                m
            })
            .collect();
        providers.push(json!({
            "id": pid, "label": label, "cli": cli, "desc": desc, "path": path.clone().unwrap_or_default(),
            "installed": path.is_some(), "active": active.iter().any(|a| a == pid), "reason": reason,
            "model_key": key, "model": cur, "models": models,
        }));
    }
    let disabled: BTreeSet<String> = off.into_iter().collect();
    let snap =
        json!({"providers": providers, "active": active, "disabled": disabled, "ts": now_epoch()});
    let _ = atomic_write_json(&roster_path(cwd), &snap);
    snap
}

/// Applies a roster change: `{"provider": "id", "on": true|false}` (recruits or dismisses
/// only that provider), `{"active": [...]}` (replaces the whole team),
/// `{"models": {"opencode_model": "x"}}` ("" = automatic), `{"disabled": [...]}` or
/// `{"toggle_model": "id"}`. Returns notes; unknown provider ids are refused and at
/// least one provider always stays on the team.
pub fn apply_roster(cwd: &Path, change: &Value) -> Vec<String> {
    let _g = ROSTER_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut notes = Vec::new();
    let mut cfg = load_team_config(cwd);
    if let (Some(id), Some(on)) = (change["provider"].as_str(), change["on"].as_bool()) {
        let id = normalize_providers(std::iter::once(id))
            .into_iter()
            .find(|p| ALL_PROVIDERS.contains(&p.as_str()));
        match id {
            None => notes.push("Unknown provider; nothing changed.".to_string()),
            Some(id) => {
                let mut old = normalize_providers(cfg.active_providers.iter());
                if old.is_empty() {
                    old = DEFAULT_PROVIDERS.iter().map(|s| s.to_string()).collect();
                }
                let mut new = old.clone();
                if on {
                    if !new.contains(&id) {
                        new.push(id.clone());
                    }
                } else {
                    new.retain(|p| p != &id);
                }
                if new.is_empty() {
                    notes.push(
                        "At least one provider must stay on the team; nothing changed.".to_string(),
                    );
                } else if new != old {
                    notes.push(if on {
                        format!("🤝 Recruited **{id}**")
                    } else {
                        format!("👋 Dismissed **{id}**")
                    });
                    cfg.active_providers = new;
                    cfg.providers_recruited = true;
                }
            }
        }
    }
    if let Some(list) = change["active"].as_array() {
        let new: Vec<String> = normalize_providers(list.iter().filter_map(Value::as_str))
            .into_iter()
            .filter(|p| ALL_PROVIDERS.contains(&p.as_str()))
            .collect();
        if new.is_empty() {
            notes.push("At least one provider must stay on the team; nothing changed.".to_string());
        } else {
            let old = normalize_providers(cfg.active_providers.iter());
            notes.extend(
                new.iter()
                    .filter(|p| !old.contains(p))
                    .map(|p| format!("🤝 Recruited **{p}**")),
            );
            notes.extend(
                old.iter()
                    .filter(|p| !new.contains(p))
                    .map(|p| format!("👋 Dismissed **{p}**")),
            );
            cfg.active_providers = new;
            cfg.providers_recruited = true;
        }
    }
    if let Some(models) = change["models"].as_object() {
        let valid: Vec<&str> = ALL_PROVIDERS.iter().map(|p| model_key(p)).collect();
        for (key, val) in models {
            if !valid.contains(&key.as_str()) {
                continue;
            }
            let name = key.trim_end_matches("_model");
            match val.as_str().filter(|v| !v.is_empty()) {
                Some(v) => {
                    let v = if key == "openrouter_model" {
                        v.trim_start_matches("openrouter/")
                    } else {
                        v
                    };
                    if key == "local_model" {
                        cfg.local_model = Some(v.to_string());
                    } else {
                        cfg.extra.insert(key.clone(), json!(v));
                    }
                    notes.push(format!("🎯 {name}: `{v}`"));
                }
                None => {
                    if key == "local_model" {
                        cfg.local_model = None;
                    } else {
                        cfg.extra.remove(key);
                    }
                    notes.push(format!("🎯 {name}: automatic choice"));
                }
            }
        }
    }
    let mut off: BTreeSet<String> = disabled_models(&cfg).into_iter().collect();
    if let Some(list) = change["disabled"].as_array() {
        off = list
            .iter()
            .filter_map(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .map(str::to_string)
            .collect();
    }
    if let Some(mid) = change["toggle_model"].as_str().filter(|s| !s.is_empty()) {
        if off.remove(mid) {
            notes.push(format!("✅ `{mid}` may be used again"));
        } else {
            off.insert(mid.to_string());
            notes.push(format!("🚫 `{mid}` will not be used"));
        }
    }
    cfg.extra.insert("disabled_models".into(), json!(off));
    let _ = save_team_config(cwd, &cfg);
    notes
}

/// `/roster`, `/roster refresh`, `/roster set {json}` as markdown.
pub fn roster_command(cwd: &Path, args: &str) -> String {
    let args = args.trim();
    if let Some(rest) = args.strip_prefix("set") {
        let change: Value = match serde_json::from_str(rest.trim()) {
            Ok(v) => v,
            Err(e) => return format!("Invalid roster change: `{e}`\n"),
        };
        let notes = apply_roster(cwd, &change);
        let snap = roster_snapshot(cwd, false);
        let notes = if notes.is_empty() {
            vec!["No change.".to_string()]
        } else {
            notes
        };
        let active: Vec<&str> = snap["active"]
            .as_array()
            .map(|a| a.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        return format!(
            "### 👥 Team roster updated\n{}- On the team: {}\n",
            notes.iter().map(|n| format!("- {n}\n")).collect::<String>(),
            active.join(", ")
        );
    }
    let snap = roster_snapshot(cwd, args.to_lowercase().starts_with("refresh"));
    let mut out = String::from("### 👥 Team roster\n");
    for p in snap["providers"].as_array().into_iter().flatten() {
        let active = p["active"].as_bool().unwrap_or(false);
        let installed = p["installed"].as_bool().unwrap_or(false);
        let reason = p["reason"].as_str().unwrap_or("");
        let mark = if active && installed && reason.is_empty() {
            "🟢"
        } else if active {
            "🟡"
        } else {
            "⚪"
        };
        let mut extra = String::new();
        if let Some(m) = p["model"].as_str().filter(|m| !m.is_empty()) {
            extra.push_str(&format!(" · model `{m}`"));
        }
        let models = p["models"].as_array().cloned().unwrap_or_default();
        if !models.is_empty() {
            let on = models
                .iter()
                .filter(|m| m["on"].as_bool().unwrap_or(true))
                .count();
            extra.push_str(&format!(" · {on}/{} models enabled", models.len()));
        }
        out.push_str(&format!(
            "- {mark} **{}** ({}){extra}{}\n",
            p["label"].as_str().unwrap_or(""),
            if active {
                "on the team"
            } else {
                "not on the team"
            },
            if reason.is_empty() {
                String::new()
            } else {
                format!(" — {reason}")
            }
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn roster_set_keeps_one_provider_and_toggles_models() {
        let dir = tempfile::tempdir().unwrap();
        let cwd = dir.path();
        std::fs::create_dir_all(cwd.join(".agent-team")).unwrap();
        let notes = apply_roster(cwd, &json!({"active": ["claude", "codex"]}));
        assert!(notes.iter().any(|n| n.contains("Recruited **claude**")));
        assert!(apply_roster(cwd, &json!({"active": []}))[0].contains("At least one"));
        apply_roster(
            cwd,
            &json!({"models": {"claude_model": "opus", "bogus_model": "x"}, "toggle_model": "haiku"}),
        );
        let snap = roster_snapshot(cwd, false);
        let claude = snap["providers"]
            .as_array()
            .unwrap()
            .iter()
            .find(|p| p["id"] == "claude")
            .unwrap()
            .clone();
        assert_eq!(claude["active"], json!(true));
        assert_eq!(claude["model"], json!("opus"));
        assert_eq!(snap["disabled"], json!(["haiku"]));
        assert!(roster_path(cwd).exists());
        assert!(roster_command(cwd, "set {broken").starts_with("Invalid roster change"));
        assert!(roster_command(cwd, "").contains("Team roster"));
    }

    fn active(cwd: &Path) -> Vec<String> {
        load_team_config(cwd).active_providers
    }

    #[test]
    fn roster_provider_toggle_changes_only_that_provider() {
        let dir = tempfile::tempdir().unwrap();
        let cwd = dir.path();
        std::fs::create_dir_all(cwd.join(".agent-team")).unwrap();
        apply_roster(cwd, &json!({"active": ["claude", "local"]}));
        let notes = apply_roster(cwd, &json!({"provider": "gemini", "on": true}));
        assert!(notes.iter().any(|n| n.contains("Recruited **gemini**")));
        assert_eq!(active(cwd), ["claude", "local", "gemini"]);
        let notes = apply_roster(cwd, &json!({"provider": "local", "on": false}));
        assert!(notes.iter().any(|n| n.contains("Dismissed **local**")));
        assert_eq!(active(cwd), ["claude", "gemini"]);
        assert!(load_team_config(cwd).providers_recruited);
    }

    #[test]
    fn roster_provider_recruit_does_not_need_gemini_or_claude() {
        let dir = tempfile::tempdir().unwrap();
        let cwd = dir.path();
        std::fs::create_dir_all(cwd.join(".agent-team")).unwrap();
        apply_roster(cwd, &json!({"active": ["local"]}));
        apply_roster(cwd, &json!({"provider": "opencode", "on": true}));
        assert_eq!(active(cwd), ["local", "opencode"]);
    }

    #[test]
    fn roster_provider_refuses_last_and_unknown() {
        let dir = tempfile::tempdir().unwrap();
        let cwd = dir.path();
        std::fs::create_dir_all(cwd.join(".agent-team")).unwrap();
        apply_roster(cwd, &json!({"active": ["claude"]}));
        let notes = apply_roster(cwd, &json!({"provider": "claude", "on": false}));
        assert!(notes[0].contains("At least one"));
        assert_eq!(active(cwd), ["claude"]);
        let notes = apply_roster(cwd, &json!({"provider": "nonsense", "on": true}));
        assert_eq!(notes, ["Unknown provider; nothing changed."]);
        assert_eq!(active(cwd), ["claude"]);
    }

    #[test]
    fn roster_provider_toggle_starts_from_defaults_when_no_team_saved() {
        let dir = tempfile::tempdir().unwrap();
        let cwd = dir.path();
        std::fs::create_dir_all(cwd.join(".agent-team")).unwrap();
        apply_roster(cwd, &json!({"provider": "local", "on": true}));
        assert_eq!(
            active(cwd),
            ["gemini", "claude", "opencode", "open_ai", "local"]
        );

        let fresh = tempfile::tempdir().unwrap();
        let notes = apply_roster(fresh.path(), &json!({"provider": "gemini", "on": false}));
        assert!(notes.iter().any(|n| n.contains("Dismissed **gemini**")));
        assert_eq!(active(fresh.path()), ["claude", "opencode", "open_ai"]);
    }
}
