use std::process::ExitCode;

use orcha_core::acp::{AcpServer, SERVER_TITLE, SERVER_VERSION};

fn main() -> ExitCode {
    if std::env::args().any(|a| a == "--check") {
        let _ = AcpServer::new();
        println!("ok {SERVER_VERSION}");
        return ExitCode::SUCCESS;
    }

    eprintln!(
        "[orcha-acp] {SERVER_TITLE} {SERVER_VERSION} ready (pid {})",
        std::process::id()
    );
    let mut server = AcpServer::new();
    match server.serve_stdio() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("[orcha-acp] fatal I/O error: {err}");
            ExitCode::FAILURE
        }
    }
}
