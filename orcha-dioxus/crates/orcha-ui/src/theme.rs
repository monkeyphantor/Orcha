//! Theme tokens, light/dark mode toggle state, and status badge styling helpers.

/// Embedded stylesheet served at `/assets/styles.css` and available for SSR checks.
pub const STYLESHEET: &str = include_str!("../assets/styles.css");

/// Supported UI color themes.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum ThemeMode {
    #[default]
    Dark,
    Light,
}

impl ThemeMode {
    /// Returns the `data-theme` HTML attribute value.
    pub const fn as_attr(self) -> &'static str {
        match self {
            Self::Dark => "dark",
            Self::Light => "light",
        }
    }

    /// Toggles between dark and light themes.
    pub const fn toggle(self) -> Self {
        match self {
            Self::Dark => Self::Light,
            Self::Light => Self::Dark,
        }
    }

    /// Human-readable button label for switching to the opposite theme.
    pub const fn toggle_label(self) -> &'static str {
        match self {
            Self::Dark => "Switch to light theme",
            Self::Light => "Switch to dark theme",
        }
    }

    /// Short display text for the theme toggle button.
    pub const fn button_text(self) -> &'static str {
        match self {
            Self::Dark => "Light mode",
            Self::Light => "Dark mode",
        }
    }
}

/// Maps an agent or run status string to a semantic badge CSS modifier class.
pub fn status_badge_class(status: &str) -> &'static str {
    match status.to_ascii_lowercase().as_str() {
        "running" | "active" | "ok" | "ready" | "completed" | "done" => "badge badge--ok",
        "on_break" | "pending" | "waiting" | "loading" | "interrupted" => "badge badge--warn",
        "failed" | "error" | "cancelled" | "offline" | "blocked" => "badge badge--err",
        _ => "badge badge--accent",
    }
}

/// Maps a percentage (0..=100) to a quota meter fill class.
pub fn meter_fill_class(pct: f64, blocked: bool) -> &'static str {
    if blocked || pct >= 90.0 {
        "meter-fill meter-fill--err"
    } else if pct >= 70.0 {
        "meter-fill meter-fill--warn"
    } else {
        "meter-fill"
    }
}
