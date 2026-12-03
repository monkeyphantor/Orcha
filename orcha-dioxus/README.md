# Orcha Dioxus (Rust Workspace)

Modular Rust + Dioxus implementation of the Orcha multi-agent orchestration core, headless HTTP/SSE backend, and live dashboard UI.

> **Legacy Python parity:** This workspace lives self-contained under `orcha-dioxus/`. The legacy Python entrypoints (`../acp_team_server.py` and `../dashboard_server.py`) remain completely untouched.

## Workspace Architecture

| Crate | Purpose | Binary |
| --- | --- | --- |
| `crates/orcha-core` | Shared models, atomic `.agent-team/` state persistence (status, lanes, checkpoints, sessions, break control), CLI stream parsers (Claude, Codex, OpenCode, generic JSONL, plain), endpoint pool, git/GitHub helpers, and stdio ACP JSON-RPC server. | `orcha-acp` |
| `crates/orcha-server` | Headless Axum JSON API + `/events` SSE backend (`GET /api/health`, `/api/state`, `/api/agent`, `/api/doc`, `/api/thoughts`, `/api/tts-status`; CSRF-protected `POST /api/command`, `/api/todos`, `/api/break`, `/api/doc-archive`). | `orcha-server` |
| `crates/orcha-ui` | Modular Dioxus 0.6 SSR + LiveView dashboard UI (`Header`, `LanesPanel`, `InspectorPanel`, `BoardPanel`, `DocsPanel`, `TelemetryPanel`) mounted together with `orcha-server`'s `/api/*` and `/events` routes on a single Axum server. | `orcha-ui` |
| `crates/orcha-integration-tests` | Cross-crate integration tests covering `.agent-team/` state persistence, CLI stream parsers, live Axum HTTP endpoints (including path-traversal rejection and CSRF checks), and Dioxus SSR rendering. | _(test suite)_ |

## Build, Test & Lint

Run all commands from `orcha-dioxus/`:

```bash
# Build all workspace crates and binaries
cargo build --workspace

# Run unit + cross-crate integration tests
cargo test --workspace

# Run clippy across all targets
cargo clippy --workspace --all-targets
```

## Running the Binaries

```bash
# 1. ACP JSON-RPC stdio server (add --check for a quick self-check)
cargo run --bin orcha-acp -- --check
cargo run --bin orcha-acp

# 2. Headless JSON API + SSE backend (default: http://127.0.0.1:8765)
cargo run --bin orcha-server -- --project /path/to/repo --host 127.0.0.1 --port 8765

# 3. Unified Dioxus SSR/LiveView dashboard + API server (default: http://127.0.0.1:8765)
cargo run --bin orcha-ui -- --project /path/to/repo --host 127.0.0.1 --port 8765
```

State-changing `POST` endpoints (`/api/command`, `/api/todos`, `/api/break`, `/api/doc-archive`) require the `X-ACP-Dashboard: 1` header.
