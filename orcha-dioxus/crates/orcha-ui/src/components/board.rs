//! GitHub project board (Todo / In Progress / In Review / Done) and accessible quick-todo form.

use dioxus::prelude::*;
use orcha_core::models::{GitHubInfo, TodoItem};

use crate::state::normalized_board_columns;
use crate::theme::status_badge_class;

/// Props for [`BoardPanel`].
#[derive(Props, Clone, PartialEq)]
pub struct BoardPanelProps {
    pub github: GitHubInfo,
    pub todos: Vec<TodoItem>,
    #[props(default)]
    pub on_add_todo: Option<EventHandler<(String, String)>>,
    #[props(default)]
    pub on_toggle_todo: Option<EventHandler<String>>,
    #[props(default)]
    pub on_delete_todo: Option<EventHandler<String>>,
}

/// GitHub project board and quick-todo section.
#[component]
pub fn BoardPanel(props: BoardPanelProps) -> Element {
    let mut todo_text = use_signal(String::new);
    let mut todo_tag = use_signal(|| "task".to_string());

    let columns = normalized_board_columns(&props.github);
    let repo_label = props
        .github
        .name_with_owner
        .as_deref()
        .filter(|s| !s.is_empty())
        .unwrap_or("GitHub Project Board");
    let gh_status = if props.github.status.is_empty() {
        "idle"
    } else {
        props.github.status.as_str()
    };

    rsx! {
        section {
            id: "board",
            class: "panel",
            aria_labelledby: "board-heading",
            div { class: "panel-header",
                div {
                    h2 { id: "board-heading", class: "panel-title", "GitHub Project Board" }
                    p { class: "panel-subtitle", "{repo_label}" }
                }
                span { class: "{status_badge_class(gh_status)}", "Board: {gh_status}" }
            }

            div { class: "panel-body",
                div { class: "board-columns", role: "region", aria_label: "Board columns",
                    for col in columns {
                        div {
                            class: "board-col",
                            key: "{col.name}",
                            div { class: "board-col-header",
                                h3 { class: "board-col-title", "{col.name}" }
                                span { class: "badge", "{col.total}" }
                            }

                            if col.items.is_empty() {
                                div { class: "panel-body",
                                    p { class: "panel-subtitle", "No issues in {col.name}." }
                                }
                            } else {
                                ul { class: "board-col-list",
                                    for item in col.items {
                                        li { class: "issue-card", key: "{item.number}",
                                            if item.url.is_empty() {
                                                span { class: "issue-link",
                                                    span { class: "issue-num", "#{item.number}" }
                                                    "{item.title}"
                                                }
                                            } else {
                                                a {
                                                    class: "issue-link",
                                                    href: "{item.url}",
                                                    target: "_blank",
                                                    rel: "noopener noreferrer",
                                                    span { class: "issue-num", "#{item.number}" }
                                                    "{item.title}"
                                                }
                                            }
                                            if let Some(hb) = &item.heartbeat {
                                                span { class: "{status_badge_class(&hb.state)}",
                                                    "Heartbeat: {hb.state}"
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }

                div { class: "todo-section",
                    h3 { id: "quick-todo-heading", class: "panel-title", "Quick Todos" }

                    form {
                        class: "todo-form",
                        aria_labelledby: "quick-todo-heading",
                        onsubmit: move |evt| {
                            evt.prevent_default();
                            let text = todo_text.read().trim().to_string();
                            let tag = todo_tag.read().clone();
                            if !text.is_empty() {
                                if let Some(handler) = props.on_add_todo {
                                    handler.call((text, tag));
                                }
                                todo_text.set(String::new());
                            }
                        },
                        div { class: "field-group field-group--grow",
                            label { class: "field-label", r#for: "quick-todo-text", "New todo item" }
                            input {
                                id: "quick-todo-text",
                                class: "input",
                                r#type: "text",
                                required: true,
                                placeholder: "Add a follow-up task for the team…",
                                value: "{todo_text}",
                                oninput: move |evt| todo_text.set(evt.value()),
                            }
                        }

                        div { class: "field-group",
                            label { class: "field-label", r#for: "quick-todo-tag", "Tag" }
                            select {
                                id: "quick-todo-tag",
                                class: "select",
                                value: "{todo_tag}",
                                onchange: move |evt| todo_tag.set(evt.value()),
                                option { value: "task", "Task" }
                                option { value: "bug", "Bug" }
                                option { value: "ui", "UI" }
                                option { value: "docs", "Docs" }
                            }
                        }

                        button {
                            r#type: "submit",
                            class: "btn btn--primary",
                            "Add Todo"
                        }
                    }

                    if props.todos.is_empty() {
                        p { class: "panel-subtitle", "No quick todos queued yet." }
                    } else {
                        ul { class: "todo-list", aria_label: "Queued todos",
                            for todo in props.todos.iter().cloned() {
                                {
                                    let toggle_id = todo.id.clone();
                                    let delete_id = todo.id.clone();
                                    let item_cls = if todo.done {
                                        "todo-item todo-item--done"
                                    } else {
                                        "todo-item"
                                    };
                                    let toggle_label = if todo.done {
                                        format!("Mark '{}' as open", todo.text)
                                    } else {
                                        format!("Mark '{}' as done", todo.text)
                                    };
                                    let delete_label = format!("Delete todo '{}'", todo.text);
                                    rsx! {
                                        li { class: "{item_cls}", key: "{todo.id}",
                                            div { class: "todo-item-main",
                                                button {
                                                    r#type: "button",
                                                    class: "btn btn--sm",
                                                    aria_pressed: if todo.done { "true" } else { "false" },
                                                    aria_label: "{toggle_label}",
                                                    onclick: move |_| {
                                                        if let Some(handler) = props.on_toggle_todo {
                                                            handler.call(toggle_id.clone());
                                                        }
                                                    },
                                                    if todo.done { "Done" } else { "Open" }
                                                }
                                                span { class: "todo-text", "{todo.text}" }
                                                if !todo.tag.is_empty() {
                                                    span { class: "badge badge--accent", "{todo.tag}" }
                                                }
                                            }
                                            button {
                                                r#type: "button",
                                                class: "btn btn--sm",
                                                aria_label: "{delete_label}",
                                                onclick: move |_| {
                                                    if let Some(handler) = props.on_delete_todo {
                                                        handler.call(delete_id.clone());
                                                    }
                                                },
                                                "Remove"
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
