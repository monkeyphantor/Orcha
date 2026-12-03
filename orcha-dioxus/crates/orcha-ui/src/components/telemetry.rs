//! Provider quota/rate-limit gauges, endpoint health badges, and thoughts/activity feed.

use dioxus::prelude::*;
use orcha_core::models::ProviderLimitCard;

use crate::state::ThoughtEntry;
use crate::theme::{meter_fill_class, status_badge_class};

/// Props for [`TelemetryPanel`].
#[derive(Props, Clone, PartialEq)]
pub struct TelemetryPanelProps {
    pub provider_limits: Vec<ProviderLimitCard>,
    pub active_providers: Vec<String>,
    pub thoughts: Vec<ThoughtEntry>,
    pub thoughts_model: Option<String>,
    pub server_online: bool,
}

fn clamp_pct(v: f64) -> f64 {
    v.clamp(0.0, 100.0)
}

/// Telemetry section showing provider quota gauges, endpoint health badges, and thoughts feed.
#[component]
pub fn TelemetryPanel(props: TelemetryPanelProps) -> Element {
    let server_badge = if props.server_online {
        ("badge badge--ok", "Team server online")
    } else {
        ("badge badge--warn", "Team server idle")
    };

    rsx! {
        section {
            id: "telemetry",
            class: "panel",
            aria_labelledby: "telemetry-heading",
            div { class: "panel-header",
                div {
                    h2 { id: "telemetry-heading", class: "panel-title", "Telemetry, Quotas & Thoughts" }
                    p { class: "panel-subtitle",
                        "Provider rate-limit windows, endpoint health, and live agent inner thoughts."
                    }
                }
                div { class: "agent-meta",
                    span { class: "{server_badge.0}", "{server_badge.1}" }
                    span { class: "badge badge--accent",
                        "{props.active_providers.len()} active provider(s)"
                    }
                }
            }

            div { class: "panel-body",
                div { class: "telemetry-grid",
                    div {
                        h3 { class: "panel-title", "Provider Quotas & Health" }
                        if props.provider_limits.is_empty() {
                            div { class: "empty-state",
                                "No provider quota telemetry recorded yet."
                            }
                        } else {
                            div { class: "quota-grid",
                                for card in props.provider_limits.iter().cloned() {
                                    {
                                        let health_text = if card.quota_blocked {
                                            "Blocked"
                                        } else if card.recruited {
                                            "Healthy"
                                        } else {
                                            "Standby"
                                        };
                                        let health_cls = if card.quota_blocked {
                                            status_badge_class("blocked")
                                        } else if card.recruited {
                                            status_badge_class("ok")
                                        } else {
                                            status_badge_class("waiting")
                                        };

                                        rsx! {
                                            article {
                                                class: "quota-card",
                                                key: "{card.provider}",
                                                aria_label: "Provider {card.provider} quota",
                                                div { class: "quota-card-head",
                                                    span { class: "quota-provider", "{card.provider}" }
                                                    span { class: "{health_cls}", "{health_text}" }
                                                }

                                                if let Some(p5) = card.pct_5h {
                                                    {
                                                        let pct = clamp_pct(p5);
                                                        let fill_cls = meter_fill_class(pct, card.quota_blocked);
                                                        let rounded = pct.round() as u32;
                                                        rsx! {
                                                            div { class: "meter-row",
                                                                div { class: "meter-label",
                                                                    span { "5h window" }
                                                                    span { "{pct:.0}%" }
                                                                }
                                                                div {
                                                                    class: "meter-track",
                                                                    role: "progressbar",
                                                                    aria_label: "{card.provider} 5-hour quota usage",
                                                                    aria_valuemin: "0",
                                                                    aria_valuemax: "100",
                                                                    aria_valuenow: "{rounded}",
                                                                    div {
                                                                        class: "{fill_cls}",
                                                                        style: "width: {pct:.1}%;",
                                                                    }
                                                                }
                                                            }
                                                        }
                                                    }
                                                }

                                                if let Some(p7) = card.pct_7d {
                                                    {
                                                        let pct = clamp_pct(p7);
                                                        let fill_cls = meter_fill_class(pct, card.quota_blocked);
                                                        let rounded = pct.round() as u32;
                                                        rsx! {
                                                            div { class: "meter-row",
                                                                div { class: "meter-label",
                                                                    span { "7d window" }
                                                                    span { "{pct:.0}%" }
                                                                }
                                                                div {
                                                                    class: "meter-track",
                                                                    role: "progressbar",
                                                                    aria_label: "{card.provider} 7-day quota usage",
                                                                    aria_valuemin: "0",
                                                                    aria_valuemax: "100",
                                                                    aria_valuenow: "{rounded}",
                                                                    div {
                                                                        class: "{fill_cls}",
                                                                        style: "width: {pct:.1}%;",
                                                                    }
                                                                }
                                                            }
                                                        }
                                                    }
                                                }

                                                if let Some(p_day) = card.pct_day {
                                                    {
                                                        let pct = clamp_pct(p_day);
                                                        let fill_cls = meter_fill_class(pct, card.quota_blocked);
                                                        let rounded = pct.round() as u32;
                                                        rsx! {
                                                            div { class: "meter-row",
                                                                div { class: "meter-label",
                                                                    span { "Daily requests" }
                                                                    span { "{pct:.0}%" }
                                                                }
                                                                div {
                                                                    class: "meter-track",
                                                                    role: "progressbar",
                                                                    aria_label: "{card.provider} daily request usage",
                                                                    aria_valuemin: "0",
                                                                    aria_valuemax: "100",
                                                                    aria_valuenow: "{rounded}",
                                                                    div {
                                                                        class: "{fill_cls}",
                                                                        style: "width: {pct:.1}%;",
                                                                    }
                                                                }
                                                            }
                                                        }
                                                    }
                                                }

                                                if let Some(model) = card.model.as_deref().filter(|m| !m.is_empty()) {
                                                    span { class: "panel-subtitle", "Model: {model}" }
                                                }

                                                if !card.last_note.is_empty() {
                                                    span { class: "panel-subtitle", "{card.last_note}" }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }

                    div {
                        h3 { class: "panel-title",
                            "Agent Thoughts & Activity"
                            if let Some(model) = props.thoughts_model.as_deref().filter(|m| !m.is_empty()) {
                                span { class: "badge badge--violet", "{model}" }
                            }
                        }

                        if props.thoughts.is_empty() {
                            div { class: "empty-state",
                                "No agent thoughts captured yet. Local Ollama thought bubbles appear here when enabled."
                            }
                        } else {
                            ul { class: "thoughts-list", aria_label: "Agent thoughts feed",
                                for entry in props.thoughts.iter().cloned() {
                                    li { class: "thought-item", key: "{entry.agent_key}",
                                        span { class: "thought-author", "{entry.agent_key}" }
                                        p { class: "thought-text", "{entry.text}" }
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
