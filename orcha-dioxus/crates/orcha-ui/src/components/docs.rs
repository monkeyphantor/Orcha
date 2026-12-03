//! `.agent-team/` document list, content viewer, and archive toggle.

use dioxus::prelude::*;
use orcha_core::models::{DocumentContent, DocumentInfo};

use crate::state::format_bytes;

/// Props for [`DocsPanel`].
#[derive(Props, Clone, PartialEq)]
pub struct DocsPanelProps {
    pub documents: Vec<DocumentInfo>,
    pub selected_doc: Option<String>,
    pub doc_content: Option<DocumentContent>,
    pub show_archived: bool,
    #[props(default)]
    pub on_select_doc: Option<EventHandler<String>>,
    #[props(default)]
    pub on_toggle_show_archived: Option<EventHandler<()>>,
    #[props(default)]
    pub on_set_archive: Option<EventHandler<(String, bool)>>,
}

/// Team documents viewer section.
#[component]
pub fn DocsPanel(props: DocsPanelProps) -> Element {
    let archived_count = props.documents.iter().filter(|d| d.archived).count();
    let visible_docs: Vec<DocumentInfo> = props
        .documents
        .iter()
        .filter(|d| props.show_archived || !d.archived)
        .cloned()
        .collect();

    let selected_info = props
        .selected_doc
        .as_deref()
        .and_then(|name| props.documents.iter().find(|d| d.name == name))
        .cloned();

    rsx! {
        section {
            id: "docs",
            class: "panel",
            aria_labelledby: "docs-heading",
            div { class: "panel-header",
                div {
                    h2 { id: "docs-heading", class: "panel-title", "Team Documents" }
                    p { class: "panel-subtitle", ".agent-team/ contracts, negotiations, and reviews" }
                }

                button {
                    r#type: "button",
                    class: "btn btn--sm",
                    aria_pressed: if props.show_archived { "true" } else { "false" },
                    onclick: move |_| {
                        if let Some(handler) = props.on_toggle_show_archived {
                            handler.call(());
                        }
                    },
                    if props.show_archived {
                        "Hide archived ({archived_count})"
                    } else {
                        "Show archived ({archived_count})"
                    }
                }
            }

            div { class: "panel-body",
                if visible_docs.is_empty() {
                    div { class: "empty-state",
                        "No active team documents found in .agent-team/."
                    }
                } else {
                    div { class: "docs-layout",
                        ul { class: "doc-list", aria_label: "Team documents list",
                            for doc in visible_docs {
                                {
                                    let name = doc.name.clone();
                                    let select_name = name.clone();
                                    let is_selected = props.selected_doc.as_deref() == Some(name.as_str());
                                    let btn_cls = if is_selected {
                                        "doc-item-btn is-selected"
                                    } else {
                                        "doc-item-btn"
                                    };
                                    let size_label = format_bytes(doc.size);
                                    rsx! {
                                        li { key: "{name}",
                                            button {
                                                r#type: "button",
                                                class: "{btn_cls}",
                                                aria_current: if is_selected { "true" } else { "false" },
                                                onclick: move |_| {
                                                    if let Some(handler) = props.on_select_doc {
                                                        handler.call(select_name.clone());
                                                    }
                                                },
                                                span { class: "doc-item-title",
                                                    "{doc.title}"
                                                    if let Some(issue) = doc.issue.as_deref() {
                                                        " #{issue}"
                                                    }
                                                }
                                                span { class: "doc-item-meta",
                                                    "{doc.name} · {size_label}"
                                                    if doc.archived {
                                                        " · archived"
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }

                        div {
                            class: "doc-viewer",
                            role: "region",
                            aria_label: "Document content viewer",
                            if let Some(content) = &props.doc_content {
                                {
                                    let is_archived = selected_info.as_ref().is_some_and(|d| d.archived);
                                    let toggle_name = content.name.clone();
                                    let next_archive_state = !is_archived;
                                    let toggle_label = if is_archived {
                                        "Restore to active"
                                    } else {
                                        "Archive document"
                                    };
                                    rsx! {
                                        div { class: "doc-viewer-header",
                                            strong { "{content.name}" }
                                            button {
                                                r#type: "button",
                                                class: "btn btn--sm",
                                                onclick: move |_| {
                                                    if let Some(handler) = props.on_set_archive {
                                                        handler.call((toggle_name.clone(), next_archive_state));
                                                    }
                                                },
                                                "{toggle_label}"
                                            }
                                        }
                                        pre { class: "doc-content", "{content.content}" }
                                    }
                                }
                            } else {
                                p { class: "panel-subtitle",
                                    "Select a document from the list to read its contents."
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}
