//! Top bar with project identity, live connection health, theme toggle, break/resume controls,
//! and primary landmark navigation.

use dioxus::prelude::*;

use crate::state::ConnectionHealth;
use crate::theme::{status_badge_class, ThemeMode};

/// Props for the dashboard [`Header`] component.
#[derive(Props, Clone, PartialEq)]
pub struct HeaderProps {
    pub project_name: String,
    pub project_path: String,
    pub run_state: String,
    pub phase: String,
    pub version: String,
    pub connection: ConnectionHealth,
    pub theme: ThemeMode,
    pub on_break: bool,
    #[props(default)]
    pub on_toggle_theme: Option<EventHandler<()>>,
    #[props(default)]
    pub on_toggle_break: Option<EventHandler<bool>>,
}

/// Semantic `<header>` and `<nav>` landmark bar for the Orcha dashboard.
#[component]
pub fn Header(props: HeaderProps) -> Element {
    let display_name = if props.project_name.is_empty() {
        "Orcha".to_string()
    } else {
        props.project_name.clone()
    };
    let state_class = status_badge_class(&props.run_state);
    let conn_class = props.connection.badge_class();
    let conn_label = props.connection.label();
    let dot_class = if props.connection == ConnectionHealth::Connected {
        "status-dot status-dot--pulse"
    } else {
        "status-dot"
    };
    let break_label = if props.on_break {
        "Resume team now"
    } else {
        "Take a break"
    };
    let break_btn_text = if props.on_break {
        "Resume now"
    } else {
        "Pause / Break"
    };
    let break_btn_class = if props.on_break {
        "btn btn--primary"
    } else {
        "btn btn--warn"
    };
    let next_resume = props.on_break;

    rsx! {
        header { class: "topbar",
            div { class: "topbar-inner",
                div { class: "brand",
                    span { class: "brand-mark", aria_hidden: "true", "OR" }
                    div { class: "brand-meta",
                        h1 { class: "brand-title",
                            "{display_name}"
                            span { class: "badge badge--accent", "v{props.version}" }
                        }
                        p {
                            class: "brand-path",
                            title: "{props.project_path}",
                            "{props.project_path}"
                        }
                    }
                }

                div { class: "topbar-controls",
                    span {
                        class: "{conn_class}",
                        role: "status",
                        aria_live: "polite",
                        aria_label: "Connection status: {conn_label}",
                        span { class: "{dot_class}", aria_hidden: "true" }
                        "{conn_label}"
                    }

                    span {
                        class: "{state_class}",
                        aria_label: "Team state: {props.run_state}, phase {props.phase}",
                        "{props.run_state} · {props.phase}"
                    }

                    button {
                        r#type: "button",
                        class: "{break_btn_class}",
                        aria_label: "{break_label}",
                        onclick: move |_| {
                            if let Some(handler) = props.on_toggle_break {
                                handler.call(next_resume);
                            }
                        },
                        "{break_btn_text}"
                    }

                    button {
                        r#type: "button",
                        class: "btn",
                        aria_label: "{props.theme.toggle_label()}",
                        aria_pressed: if props.theme == ThemeMode::Light { "true" } else { "false" },
                        onclick: move |_| {
                            if let Some(handler) = props.on_toggle_theme {
                                handler.call(());
                            }
                        },
                        "{props.theme.button_text()}"
                    }
                }
            }

            nav { class: "primary-nav", aria_label: "Dashboard sections",
                ul { class: "primary-nav-list",
                    li {
                        a { class: "nav-link is-active", href: "#lanes", "Lanes & Agents" }
                    }
                    li {
                        a { class: "nav-link", href: "#inspector", "Event Inspector" }
                    }
                    li {
                        a { class: "nav-link", href: "#board", "Project Board" }
                    }
                    li {
                        a { class: "nav-link", href: "#docs", "Documents" }
                    }
                    li {
                        a { class: "nav-link", href: "#telemetry", "Telemetry & Thoughts" }
                    }
                }
            }
        }
    }
}
