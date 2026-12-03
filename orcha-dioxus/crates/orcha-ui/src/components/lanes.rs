//! Active work lanes and interactive agent cards with click-to-inspect selection.

use dioxus::prelude::*;
use orcha_core::models::{AgentSlot, StatusSnapshot};

use crate::state::group_agents_by_lane;
use crate::theme::status_badge_class;

/// Props for [`LanesPanel`].
#[derive(Props, Clone, PartialEq)]
pub struct LanesPanelProps {
    pub status: StatusSnapshot,
    pub server_epoch: f64,
    pub selected_agent: Option<String>,
    #[props(default)]
    pub on_select_agent: Option<EventHandler<String>>,
}

fn agent_display_name(agent: &AgentSlot) -> String {
    agent
        .persona
        .as_deref()
        .filter(|p| !p.trim().is_empty())
        .map(str::to_string)
        .or_else(|| (!agent.role.trim().is_empty()).then(|| agent.role.clone()))
        .unwrap_or_else(|| agent.key.clone())
}

/// Active work lanes and agent cards section.
#[component]
pub fn LanesPanel(props: LanesPanelProps) -> Element {
    let groups = group_agents_by_lane(&props.status);
    let total_agents = props.status.agents.len();
    let active_count = props
        .status
        .agents
        .iter()
        .filter(|a| a.status.eq_ignore_ascii_case("running"))
        .count();

    rsx! {
        section {
            id: "lanes",
            class: "panel",
            aria_labelledby: "lanes-heading",
            div { class: "panel-header",
                div {
                    h2 { id: "lanes-heading", class: "panel-title", "Active Lanes & Agents" }
                    p { class: "panel-subtitle",
                        "Select any agent card to inspect its live event stream."
                    }
                }
                span { class: "badge badge--accent",
                    "{active_count} running / {total_agents} total"
                }
            }

            div { class: "panel-body",
                if groups.is_empty() {
                    div { class: "empty-state",
                        "No active lanes or agents yet. Start a run to watch live team activity."
                    }
                } else {
                    div { class: "lane-list",
                        for (lane_opt, agents) in groups {
                            div {
                                class: "lane-group",
                                key: "{lane_opt.as_ref().map(|l| l.key.as_str()).unwrap_or(\"default\")}",
                                if let Some(lane) = lane_opt {
                                    div { class: "lane-header",
                                        h3 { class: "lane-title",
                                            {lane.issue_label.clone().unwrap_or_else(|| format!("Lane {}", lane.key))}
                                        }
                                        div { class: "agent-meta",
                                            if let Some(phase) = lane.phase.as_deref().filter(|p| !p.is_empty()) {
                                                span { class: "badge badge--violet", "{phase}" }
                                            }
                                            if let Some(state) = lane.state.as_deref().filter(|s| !s.is_empty()) {
                                                span { class: "{status_badge_class(state)}", "{state}" }
                                            }
                                        }
                                    }
                                }

                                div { class: "agent-grid",
                                    for agent in agents {
                                        {
                                            let key = agent.key.clone();
                                            let select_key = key.clone();
                                            let is_selected = props.selected_agent.as_deref() == Some(key.as_str());
                                            let display_name = agent_display_name(&agent);
                                            let badge_cls = status_badge_class(&agent.status);
                                            let elapsed = agent.elapsed_str(props.server_epoch);
                                            let card_cls = if is_selected {
                                                "agent-card is-selected"
                                            } else {
                                                "agent-card"
                                            };
                                            let model_label = agent
                                                .model
                                                .as_deref()
                                                .filter(|m| !m.is_empty())
                                                .or_else(|| (!agent.agent.is_empty()).then_some(agent.agent.as_str()));

                                            rsx! {
                                                button {
                                                    key: "{key}",
                                                    r#type: "button",
                                                    class: "{card_cls}",
                                                    aria_pressed: if is_selected { "true" } else { "false" },
                                                    aria_label: "Inspect agent {display_name}, status {agent.status}",
                                                    onclick: move |_| {
                                                        if let Some(handler) = props.on_select_agent {
                                                            handler.call(select_key.clone());
                                                        }
                                                    },
                                                    div { class: "agent-card-top",
                                                        span { class: "agent-name", "{display_name}" }
                                                        span { class: "{badge_cls}", "{agent.status}" }
                                                    }
                                                    if !agent.role.is_empty() && agent.role != display_name {
                                                        span { class: "agent-role", "{agent.role}" }
                                                    }
                                                    p { class: "agent-task", "{agent.task}" }
                                                    if let Some(line) = agent.live_line.as_deref().filter(|l| !l.is_empty()) {
                                                        p { class: "agent-live-line", title: "{line}", "{line}" }
                                                    }
                                                    div { class: "agent-meta",
                                                        if let Some(model) = model_label {
                                                            span { class: "badge badge--violet", "{model}" }
                                                        }
                                                        span { "Elapsed: {elapsed}" }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
