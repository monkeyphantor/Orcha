//! Live agent event stream viewer with text search, event-kind filter, and structured rows.

use dioxus::prelude::*;
use orcha_core::models::NormalizedEvent;

use crate::state::filter_events;

/// Props for [`InspectorPanel`].
#[derive(Props, Clone, PartialEq)]
pub struct InspectorPanelProps {
    pub selected_agent: Option<String>,
    pub events: Vec<NormalizedEvent>,
    pub filter_text: String,
    pub filter_kind: String,
    #[props(default)]
    pub on_filter_text: Option<EventHandler<String>>,
    #[props(default)]
    pub on_filter_kind: Option<EventHandler<String>>,
}

fn event_badge_class(ev: &NormalizedEvent) -> &'static str {
    if ev.ok == Some(false) || ev.kind.eq_ignore_ascii_case("error") {
        "badge badge--err"
    } else if ev.kind.eq_ignore_ascii_case("tool") || ev.kind.eq_ignore_ascii_case("tool_result") {
        "badge badge--accent"
    } else if ev.kind.eq_ignore_ascii_case("thought") {
        "badge badge--violet"
    } else {
        "badge badge--ok"
    }
}

fn event_summary(ev: &NormalizedEvent) -> String {
    match (ev.tool.as_deref(), ev.text.as_deref()) {
        (Some(tool), Some(text)) if !tool.is_empty() && !text.is_empty() => {
            format!("{tool}: {text}")
        }
        (Some(tool), _) if !tool.is_empty() => tool.to_string(),
        (_, Some(text)) if !text.is_empty() => text.to_string(),
        _ => ev.kind.clone(),
    }
}

fn format_event_ts(ts: Option<f64>) -> String {
    let Some(epoch) = ts else {
        return String::new();
    };
    let secs = epoch as i64;
    chrono::DateTime::from_timestamp(secs, 0)
        .map(|dt| dt.format("%H:%M:%S").to_string())
        .unwrap_or_default()
}

/// Live agent event stream viewer section.
#[component]
pub fn InspectorPanel(props: InspectorPanelProps) -> Element {
    let filtered = filter_events(&props.events, &props.filter_kind, &props.filter_text);
    let shown_count = filtered.len();
    let total_count = props.events.len();
    let slot_label = props
        .selected_agent
        .as_deref()
        .unwrap_or("No agent selected");

    rsx! {
        section {
            id: "inspector",
            class: "panel",
            aria_labelledby: "inspector-heading",
            div { class: "panel-header",
                div {
                    h2 { id: "inspector-heading", class: "panel-title", "Agent Event Inspector" }
                    p { class: "panel-subtitle", "Slot: {slot_label}" }
                }
                span { class: "badge", "{shown_count} / {total_count} events" }
            }

            div { class: "panel-body",
                div { class: "inspector-toolbar",
                    div { class: "field-group",
                        label { class: "field-label", r#for: "event-search", "Filter events" }
                        input {
                            id: "event-search",
                            class: "input",
                            r#type: "search",
                            placeholder: "Search tool, message, or kind…",
                            value: "{props.filter_text}",
                            oninput: move |evt| {
                                if let Some(handler) = props.on_filter_text {
                                    handler.call(evt.value());
                                }
                            },
                        }
                    }

                    div { class: "field-group",
                        label { class: "field-label", r#for: "event-kind-filter", "Event kind" }
                        select {
                            id: "event-kind-filter",
                            class: "select",
                            value: "{props.filter_kind}",
                            onchange: move |evt| {
                                if let Some(handler) = props.on_filter_kind {
                                    handler.call(evt.value());
                                }
                            },
                            option { value: "all", "All kinds" }
                            option { value: "tool", "Tool calls" }
                            option { value: "tool_result", "Tool results" }
                            option { value: "message", "Messages" }
                            option { value: "thought", "Thoughts" }
                            option { value: "error", "Errors" }
                        }
                    }
                }

                if props.selected_agent.is_none() {
                    div { class: "empty-state",
                        "Choose an agent from Active Lanes to inspect its structured event stream."
                    }
                } else if filtered.is_empty() {
                    div { class: "empty-state",
                        "No events match the current filter."
                    }
                } else {
                    ol {
                        class: "event-stream",
                        aria_label: "Structured events for {slot_label}",
                        for (idx, ev) in filtered.into_iter().rev().take(200).enumerate() {
                            {
                                let is_err = ev.ok == Some(false) || ev.kind.eq_ignore_ascii_case("error");
                                let row_cls = if is_err { "event-row event-row--err" } else { "event-row" };
                                let badge_cls = event_badge_class(ev);
                                let summary = event_summary(ev);
                                let time_str = format_event_ts(ev.ts);
                                rsx! {
                                    li { class: "{row_cls}", key: "{idx}",
                                        span { class: "{badge_cls}", "{ev.kind}" }
                                        span { class: "event-text", "{summary}" }
                                        if !time_str.is_empty() {
                                            time { class: "event-time", "{time_str}" }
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
