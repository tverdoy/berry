//! Точка входа CLI-бинарника `berry-sandbox-agent`.

use std::io::{self, Read};
use std::process::ExitCode;
use std::thread;

use berry_sandbox_agent::fs_safe::install_termination_signal_pipe;
use berry_sandbox_agent::{
    Agent, AgentError, CancelToken, ERR_INVALID_ARGUMENTS, ERR_PATH_OUTSIDE_WORKSPACE,
    JsonLineWriter, parse_cli_args,
};

fn main() -> ExitCode {
    let args = match parse_cli_args(std::env::args()) {
        Ok(parsed) => parsed,
        Err(msg) => {
            let jw = JsonLineWriter::new(io::stdout());
            let _ = jw.write_error("", &AgentError::new(ERR_INVALID_ARGUMENTS, msg));
            return ExitCode::from(2);
        }
    };

    let mut agent = match Agent::new(&args.root) {
        Ok(ag) => ag,
        Err(err) => {
            let jw = JsonLineWriter::new(io::stdout());
            let _ = jw.write_error("", &AgentError::new(ERR_PATH_OUTSIDE_WORKSPACE, err));
            return ExitCode::from(1);
        }
    };
    agent.cancel_on_eof = args.cancel_on_eof;

    let cancel = CancelToken::new();
    #[cfg(unix)]
    if let Ok(mut sig_pipe) = install_termination_signal_pipe() {
        let cancel_bg = cancel.clone();
        thread::spawn(move || {
            let mut buf = [0u8; 1];
            let _ = sig_pipe.read(&mut buf);
            cancel_bg.cancel();
        });
    }

    if agent.serve(&cancel, io::stdin(), io::stdout()).is_err() {
        return ExitCode::from(1);
    }
    ExitCode::SUCCESS
}
