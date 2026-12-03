//! Unified Orcha dashboard server entrypoint mounting the Dioxus UI and `orcha-server` API.

use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::path::PathBuf;
use std::process::ExitCode;

use clap::Parser;
use orcha_core::state::resolve_project_dir;
use orcha_server::routes::AppState;
use orcha_server::telemetry::DASHBOARD_VERSION;
use orcha_ui::router;

/// Unified Orcha Dioxus UI + Axum API/SSE server.
#[derive(Debug, Parser)]
#[command(name = "orcha-ui", version)]
struct Args {
    /// Default project directory to monitor (`?project=/path` overrides it per request).
    #[arg(long, default_value = ".")]
    project: PathBuf,
    /// Port to listen on.
    #[arg(long, default_value_t = 8765)]
    port: u16,
    /// Address to bind (loopback by default).
    #[arg(long, default_value_t = IpAddr::V4(Ipv4Addr::LOCALHOST))]
    host: IpAddr,
}

#[tokio::main]
async fn main() -> ExitCode {
    let args = Args::parse();
    let project = resolve_project_dir(&args.project, None);
    if !project.is_dir() {
        eprintln!(
            "[orcha-ui] project directory not found: {}",
            project.display()
        );
        return ExitCode::FAILURE;
    }

    let addr = SocketAddr::new(args.host, args.port);
    let listener = match tokio::net::TcpListener::bind(addr).await {
        Ok(l) => l,
        Err(err) => {
            eprintln!("[orcha-ui] cannot bind {addr}: {err}");
            return ExitCode::FAILURE;
        }
    };

    println!(
        "Orcha Dioxus UI {DASHBOARD_VERSION} running at http://{addr} (project: {})",
        project.display()
    );

    let app = router(AppState::new(project));
    let shutdown = async {
        let _ = tokio::signal::ctrl_c().await;
    };

    match axum::serve(listener, app)
        .with_graceful_shutdown(shutdown)
        .await
    {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("[orcha-ui] server error: {err}");
            ExitCode::FAILURE
        }
    }
}
