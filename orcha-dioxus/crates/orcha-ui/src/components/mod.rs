//! Modular Dioxus UI components for the Orcha dashboard.

pub mod board;
pub mod docs;
pub mod header;
pub mod inspector;
pub mod lanes;
pub mod telemetry;

pub use board::BoardPanel;
pub use docs::DocsPanel;
pub use header::Header;
pub use inspector::InspectorPanel;
pub use lanes::LanesPanel;
pub use telemetry::TelemetryPanel;
