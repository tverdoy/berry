//! Статический in-sandbox JSON-lines RPC агент `berry-sandbox-agent`.
//!
//! Обеспечивает безопасные файловые, поисковые, git- и командные операции внутри
//! изолированной рабочей копии контейнера песочницы с защитой от побега через симлинки,
//! обращений к `.git`, блокировки на FIFO и зависших дочерних групп процессов.

pub mod agent;
pub mod exec;
pub mod fs_ops;
pub mod fs_safe;
pub mod git;
pub mod gitignore;
pub mod patch;
pub mod protocol;

#[cfg(test)]
mod tests;

pub use agent::{Agent, CancelToken, DEFAULT_WORKSPACE_ROOT, MAX_RPC_REQUEST_BYTES};
pub use exec::HeadTailBuffer;
pub use protocol::{
    AgentError, ChunkEvent, ERR_EDIT_AMBIGUOUS, ERR_EDIT_NOT_FOUND, ERR_EXEC_FAILED,
    ERR_FILE_NOT_FOUND, ERR_FILE_TOO_LARGE, ERR_GIT_FAILED, ERR_GIT_NOTHING_TO_COMMIT,
    ERR_INVALID_ARGUMENTS, ERR_NOT_A_REGULAR_FILE, ERR_PATCH_FAILED, ERR_PATH_OUTSIDE_WORKSPACE,
    ERR_UNKNOWN_OP, JsonLineWriter, Request, ResultResponse,
};

/// Разобранные аргументы командной строки `berry-sandbox-agent`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CliArgs {
    /// Корневой каталог рабочей копии (по умолчанию `/workspace`).
    pub root: String,
    /// Отменять активный `shell_exec` при закрытии stdin (EOF).
    pub cancel_on_eof: bool,
}

impl Default for CliArgs {
    fn default() -> Self {
        Self {
            root: DEFAULT_WORKSPACE_ROOT.to_string(),
            cancel_on_eof: false,
        }
    }
}

/// Разбирает флаги CLI `--root <dir>` / `--root=<dir>` и `--cancel-on-eof`
/// (с поддержкой однодефисной формы `-root` / `-cancel-on-eof` для совместимости с Go `flag`).
pub fn parse_cli_args<I, S>(args: I) -> Result<CliArgs, String>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    let mut parsed = CliArgs::default();
    let mut iter = args.into_iter();
    // Пропускаем имя программы (`argv[0]`).
    let _ = iter.next();

    while let Some(arg) = iter.next() {
        let s = arg.as_ref();
        match s {
            "--root" | "-root" => {
                let val = iter
                    .next()
                    .ok_or_else(|| format!("flag {s} requires a value"))?;
                parsed.root = val.as_ref().to_string();
            }
            "--cancel-on-eof" | "-cancel-on-eof" => {
                parsed.cancel_on_eof = true;
            }
            "--" => break,
            _ => {
                if let Some(val) = s
                    .strip_prefix("--root=")
                    .or_else(|| s.strip_prefix("-root="))
                {
                    parsed.root = val.to_string();
                } else if let Some(val) = s
                    .strip_prefix("--cancel-on-eof=")
                    .or_else(|| s.strip_prefix("-cancel-on-eof="))
                {
                    parsed.cancel_on_eof = match val {
                        "1" | "t" | "T" | "true" | "TRUE" | "True" => true,
                        "0" | "f" | "F" | "false" | "FALSE" | "False" => false,
                        other => {
                            return Err(format!(
                                "invalid boolean value for --cancel-on-eof: {other}"
                            ));
                        }
                    };
                } else {
                    return Err(format!("unknown flag: {s}"));
                }
            }
        }
    }

    Ok(parsed)
}
