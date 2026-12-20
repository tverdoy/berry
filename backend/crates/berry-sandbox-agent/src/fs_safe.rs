//! Безопасная валидация путей и минимальные аудированные системные вызовы Linux/Unix.
//!
//! Модуль инкапсулирует единственный в крейте набор `#[allow(unsafe_code)]` вызовов `libc`
//! (`openat`, `fstat`, `mkdirat`, `unlinkat`, `renameat`, `fchmod`, `kill`, `sigaction`),
//! защищая файловые операции от побега через симлинки, TOCTOU и блокировки на FIFO.

use std::ffi::CString;
use std::fs::File;
use std::io::{self, Read};
use std::path::PathBuf;

use rand::RngCore;

use crate::protocol::{
    AgentError, ERR_EXEC_FAILED, ERR_FILE_NOT_FOUND, ERR_FILE_TOO_LARGE, ERR_INVALID_ARGUMENTS,
    ERR_NOT_A_REGULAR_FILE, ERR_PATH_OUTSIDE_WORKSPACE,
};

/// Нормализует POSIX-путь аналогично `path.Clean` в Go.
pub fn posix_clean(path: &str) -> String {
    if path.is_empty() {
        return ".".to_string();
    }
    let rooted = path.starts_with('/');
    let mut stack: Vec<&str> = Vec::new();
    for seg in path.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            if let Some(&last) = stack.last() {
                if last != ".." {
                    stack.pop();
                    continue;
                }
            }
            if !rooted {
                stack.push("..");
            }
        } else {
            stack.push(seg);
        }
    }
    if rooted {
        if stack.is_empty() {
            "/".to_string()
        } else {
            format!("/{}", stack.join("/"))
        }
    } else if stack.is_empty() {
        ".".to_string()
    } else {
        stack.join("/")
    }
}

/// Проверяет путь на выход за пределы рабочей копии, наличие NUL, `..` и обращение к `.git`.
pub fn validate_rel_path(
    root_orig: &str,
    root_real: &str,
    raw_path: &str,
    allow_root: bool,
) -> Result<(Vec<String>, String), AgentError> {
    if raw_path.contains('\0') {
        return Err(AgentError::new(
            ERR_PATH_OUTSIDE_WORKSPACE,
            "NUL byte in path is not allowed",
        ));
    }
    if raw_path.is_empty() {
        if allow_root {
            return Ok((Vec::new(), ".".to_string()));
        }
        return Err(AgentError::new(
            ERR_INVALID_ARGUMENTS,
            "path must not be empty",
        ));
    }

    let rel_raw: String;
    if raw_path.starts_with('/') {
        let cleaned_abs = posix_clean(raw_path);
        if cleaned_abs == root_orig || cleaned_abs == root_real {
            if allow_root {
                return Ok((Vec::new(), ".".to_string()));
            }
            return Err(AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                "path points to workspace root directory",
            ));
        }
        let orig_prefix = if root_orig == "/" {
            "/".to_string()
        } else {
            format!("{root_orig}/")
        };
        let real_prefix = if root_real == "/" {
            "/".to_string()
        } else {
            format!("{root_real}/")
        };
        if let Some(stripped) = cleaned_abs.strip_prefix(&orig_prefix) {
            rel_raw = stripped.to_string();
        } else if let Some(stripped) = cleaned_abs.strip_prefix(&real_prefix) {
            rel_raw = stripped.to_string();
        } else {
            return Err(AgentError::new(
                ERR_PATH_OUTSIDE_WORKSPACE,
                format!("path is outside workspace: {raw_path}"),
            ));
        }
    } else {
        rel_raw = raw_path.to_string();
    }

    // Проверяем исходные сегменты до очистки, чтобы пресечь обход вида `.git/../...`.
    for seg in rel_raw.split('/') {
        if seg.eq_ignore_ascii_case(".git") {
            return Err(AgentError::new(
                ERR_PATH_OUTSIDE_WORKSPACE,
                "access to .git is forbidden",
            ));
        }
    }

    let cleaned = posix_clean(&rel_raw);
    if cleaned == ".." || cleaned.starts_with("../") {
        return Err(AgentError::new(
            ERR_PATH_OUTSIDE_WORKSPACE,
            format!("path escapes workspace: {raw_path}"),
        ));
    }
    if cleaned == "." {
        if allow_root {
            return Ok((Vec::new(), ".".to_string()));
        }
        return Err(AgentError::new(
            ERR_NOT_A_REGULAR_FILE,
            "path points to workspace root directory",
        ));
    }

    let mut parts = Vec::new();
    for seg in cleaned.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            return Err(AgentError::new(
                ERR_PATH_OUTSIDE_WORKSPACE,
                format!("path escapes workspace: {raw_path}"),
            ));
        }
        if seg.eq_ignore_ascii_case(".git") {
            return Err(AgentError::new(
                ERR_PATH_OUTSIDE_WORKSPACE,
                "access to .git is forbidden",
            ));
        }
        parts.push(seg.to_string());
    }
    if parts.is_empty() {
        if allow_root {
            return Ok((Vec::new(), ".".to_string()));
        }
        return Err(AgentError::new(
            ERR_NOT_A_REGULAR_FILE,
            "path points to workspace root directory",
        ));
    }

    let joined = parts.join("/");
    Ok((parts, joined))
}

/// Обрезает строку до не более чем `max_bytes` байт без разрыва символа UTF-8.
pub fn truncate_utf8_prefix(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    if max_bytes == 0 {
        return "";
    }
    let mut cut = max_bytes;
    while cut > 0 && !s.is_char_boundary(cut) {
        cut -= 1;
    }
    &s[..cut]
}

/// Читает обычный регулярный файл целиком с контролем максимального размера `max_bytes`.
pub fn read_full_regular(
    root_real: &str,
    parts: &[String],
    max_bytes: usize,
) -> Result<(Vec<u8>, u32), AgentError> {
    let (file, size, mode) = open_regular_for_read(root_real, parts)?;
    if size > max_bytes as u64 {
        return Err(AgentError::new(
            ERR_FILE_TOO_LARGE,
            format!("file size {size} exceeds limit {max_bytes} bytes"),
        ));
    }
    let mut data = Vec::with_capacity((size as usize).min(max_bytes));
    let limit = (max_bytes as u64).saturating_add(1);
    file.take(limit)
        .read_to_end(&mut data)
        .map_err(|e| AgentError::new(ERR_EXEC_FAILED, format!("read failed: {e}")))?;
    if data.len() > max_bytes {
        return Err(AgentError::new(
            ERR_FILE_TOO_LARGE,
            format!("file exceeds limit {max_bytes} bytes"),
        ));
    }
    Ok((data, mode))
}

fn to_cstring(s: &str) -> Result<CString, AgentError> {
    CString::new(s).map_err(|_| {
        AgentError::new(
            ERR_PATH_OUTSIDE_WORKSPACE,
            "NUL byte in path is not allowed",
        )
    })
}

fn hex_encode_8(bytes: &[u8; 8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(16);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

#[cfg(unix)]
mod unix_impl {
    use super::*;
    use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd, OwnedFd, RawFd};
    use std::os::unix::fs::MetadataExt;
    use std::sync::atomic::{AtomicI32, Ordering};

    /// Преобразует `errno` при открытии файла в структурированную ошибку агента.
    fn map_open_errno(errno: i32, rel_path: &str) -> AgentError {
        if errno == libc::ELOOP {
            return AgentError::new(
                ERR_PATH_OUTSIDE_WORKSPACE,
                format!("symlink is not allowed: {rel_path}"),
            );
        }
        if errno == libc::ENOENT {
            return AgentError::new(ERR_FILE_NOT_FOUND, format!("file not found: {rel_path}"));
        }
        if errno == libc::EISDIR || errno == libc::ENOTDIR || errno == libc::ENXIO {
            return AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                format!("path is not a regular file: {rel_path}"),
            );
        }
        let err = io::Error::from_raw_os_error(errno);
        AgentError::new(
            ERR_EXEC_FAILED,
            format!("cannot open file {rel_path}: {err}"),
        )
    }

    #[allow(unsafe_code)]
    fn sys_open(path: &CString, flags: libc::c_int, mode: u32) -> Result<OwnedFd, i32> {
        // SAFETY: `path` — валидная NUL-терминированная строка; дескриптор немедленно
        // оборачивается в `OwnedFd` при `fd >= 0`.
        let fd = unsafe { libc::open(path.as_ptr(), flags, mode as libc::c_uint) };
        if fd < 0 {
            Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO))
        } else {
            // SAFETY: `fd >= 0` — свежий открытый файловый дескриптор, принадлежащий нам.
            Ok(unsafe { OwnedFd::from_raw_fd(fd) })
        }
    }

    #[allow(unsafe_code)]
    fn sys_openat(
        dirfd: RawFd,
        name: &CString,
        flags: libc::c_int,
        mode: u32,
    ) -> Result<OwnedFd, i32> {
        // SAFETY: `dirfd` — валидный открытый dirfd, `name` — валидная C-строка.
        let fd = unsafe { libc::openat(dirfd, name.as_ptr(), flags, mode as libc::c_uint) };
        if fd < 0 {
            Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO))
        } else {
            // SAFETY: `fd >= 0` — свежий файловый дескриптор, переходит во владение `OwnedFd`.
            Ok(unsafe { OwnedFd::from_raw_fd(fd) })
        }
    }

    #[allow(unsafe_code)]
    fn sys_fstat(fd: RawFd) -> Result<libc::stat, i32> {
        let mut st = std::mem::MaybeUninit::<libc::stat>::zeroed();
        // SAFETY: `fd` — валидный открытый дескриптор, `st` — валидный указатель для записи `stat`.
        let rc = unsafe { libc::fstat(fd, st.as_mut_ptr()) };
        if rc < 0 {
            Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO))
        } else {
            // SAFETY: `fstat` вернул 0 и полностью инициализировал `st`.
            Ok(unsafe { st.assume_init() })
        }
    }

    #[allow(unsafe_code)]
    fn sys_mkdirat(dirfd: RawFd, name: &CString, mode: u32) -> Result<(), i32> {
        // SAFETY: `dirfd` — открытый dirfd, `name` — валидная C-строка.
        let rc = unsafe { libc::mkdirat(dirfd, name.as_ptr(), mode as libc::mode_t) };
        if rc < 0 {
            Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO))
        } else {
            Ok(())
        }
    }

    #[allow(unsafe_code)]
    fn sys_unlinkat(dirfd: RawFd, name: &CString) -> Result<(), i32> {
        // SAFETY: `dirfd` — открытый dirfd, `name` — валидная C-строка.
        let rc = unsafe { libc::unlinkat(dirfd, name.as_ptr(), 0) };
        if rc < 0 {
            Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO))
        } else {
            Ok(())
        }
    }

    #[allow(unsafe_code)]
    fn sys_renameat(
        old_dirfd: RawFd,
        old_name: &CString,
        new_dirfd: RawFd,
        new_name: &CString,
    ) -> Result<(), i32> {
        // SAFETY: оба dirfd открыты, обе C-строки NUL-терминированы.
        let rc =
            unsafe { libc::renameat(old_dirfd, old_name.as_ptr(), new_dirfd, new_name.as_ptr()) };
        if rc < 0 {
            Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO))
        } else {
            Ok(())
        }
    }

    #[allow(unsafe_code)]
    fn sys_fchmod(fd: RawFd, mode: u32) -> Result<(), i32> {
        // SAFETY: `fd` — открытый дескриптор временного файла.
        let rc = unsafe { libc::fchmod(fd, mode as libc::mode_t) };
        if rc < 0 {
            Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO))
        } else {
            Ok(())
        }
    }

    #[allow(unsafe_code)]
    fn sys_write_all(fd: RawFd, mut data: &[u8]) -> Result<(), io::Error> {
        while !data.is_empty() {
            // SAFETY: `fd` открыт на запись, буфер `data` валиден на `data.len()` байт.
            let n = unsafe { libc::write(fd, data.as_ptr().cast::<libc::c_void>(), data.len()) };
            if n < 0 {
                let err = io::Error::last_os_error();
                if err.raw_os_error() == Some(libc::EINTR) {
                    continue;
                }
                return Err(err);
            }
            if n == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::WriteZero,
                    "write returned zero bytes",
                ));
            }
            data = &data[n as usize..];
        }
        Ok(())
    }

    #[allow(unsafe_code)]
    fn sys_close_checked(fd: OwnedFd) -> Result<(), io::Error> {
        let raw = fd.into_raw_fd();
        // SAFETY: мы передали эксклюзивное владение `raw` из `OwnedFd` и закрываем его ровно один раз.
        let rc = unsafe { libc::close(raw) };
        if rc < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }

    #[allow(clippy::unnecessary_cast)]
    fn mode_perm_u32(mode: libc::mode_t) -> u32 {
        (mode as u32) & 0o777
    }

    fn is_regular_mode(mode: libc::mode_t) -> bool {
        (mode & libc::S_IFMT) == libc::S_IFREG
    }

    /// Проверяет реальный путь открытого дескриптора через `/proc/self/fd` на Linux.
    #[cfg(target_os = "linux")]
    fn check_opened_fd(root_real: &str, fd: RawFd) -> Result<(), AgentError> {
        let link = match std::fs::read_link(format!("/proc/self/fd/{fd}")) {
            Ok(p) => p,
            // Если `/proc` недоступен в минимальном окружении, защита уже обеспечена `dirfd + O_NOFOLLOW`.
            Err(_) => return Ok(()),
        };
        let opened_raw = link.to_string_lossy();
        let opened = opened_raw.strip_suffix(" (deleted)").unwrap_or(&opened_raw);
        let confined = if root_real == "/" {
            opened.starts_with('/')
        } else {
            opened == root_real
                || opened
                    .strip_prefix(root_real)
                    .is_some_and(|rest| rest.starts_with('/'))
        };
        if !confined {
            return Err(AgentError::new(
                ERR_PATH_OUTSIDE_WORKSPACE,
                "opened descriptor escaped workspace root",
            ));
        }
        Ok(())
    }

    #[cfg(not(target_os = "linux"))]
    fn check_opened_fd(_root_real: &str, _fd: RawFd) -> Result<(), AgentError> {
        Ok(())
    }

    fn open_root_dir_fd(root_real: &str) -> Result<OwnedFd, AgentError> {
        let c_root = to_cstring(root_real)?;
        sys_open(
            &c_root,
            libc::O_RDONLY | libc::O_DIRECTORY | libc::O_CLOEXEC,
            0,
        )
        .map_err(|errno| {
            let err = io::Error::from_raw_os_error(errno);
            AgentError::new(
                ERR_PATH_OUTSIDE_WORKSPACE,
                format!("cannot open workspace root: {err}"),
            )
        })
    }

    /// Покомпонентно открывает цепочку каталогов относительно `root_real` с `O_NOFOLLOW`.
    fn walk_dir_fd(
        root_real: &str,
        dirs: &[String],
        create_parents: bool,
    ) -> Result<OwnedFd, AgentError> {
        let mut dirfd = open_root_dir_fd(root_real)?;
        let dir_flags = libc::O_RDONLY | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        for part in dirs {
            let c_part = to_cstring(part)?;
            let next_fd = match sys_openat(dirfd.as_raw_fd(), &c_part, dir_flags, 0) {
                Ok(fd) => fd,
                Err(errno) if errno == libc::ELOOP => {
                    return Err(AgentError::new(
                        ERR_PATH_OUTSIDE_WORKSPACE,
                        format!("symlink component in path is not allowed: {part}"),
                    ));
                }
                Err(errno) if errno == libc::ENOTDIR => {
                    // Различаем симлинк на не-каталог и обычный файл на месте каталога.
                    let probe = sys_openat(
                        dirfd.as_raw_fd(),
                        &c_part,
                        libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
                        0,
                    );
                    if let Err(probe_errno) = probe {
                        if probe_errno == libc::ELOOP {
                            return Err(AgentError::new(
                                ERR_PATH_OUTSIDE_WORKSPACE,
                                format!("symlink component in path is not allowed: {part}"),
                            ));
                        }
                    }
                    return Err(AgentError::new(
                        ERR_NOT_A_REGULAR_FILE,
                        format!("path component is not a directory: {part}"),
                    ));
                }
                Err(errno) if errno == libc::ENOENT => {
                    if !create_parents {
                        return Err(AgentError::new(
                            ERR_FILE_NOT_FOUND,
                            format!("directory not found: {part}"),
                        ));
                    }
                    if let Err(mk_errno) = sys_mkdirat(dirfd.as_raw_fd(), &c_part, 0o755) {
                        if mk_errno != libc::EEXIST {
                            let err = io::Error::from_raw_os_error(mk_errno);
                            return Err(AgentError::new(
                                ERR_EXEC_FAILED,
                                format!("cannot create directory {part}: {err}"),
                            ));
                        }
                    }
                    match sys_openat(dirfd.as_raw_fd(), &c_part, dir_flags, 0) {
                        Ok(fd) => fd,
                        Err(open_errno) if open_errno == libc::ELOOP => {
                            return Err(AgentError::new(
                                ERR_PATH_OUTSIDE_WORKSPACE,
                                format!("symlink component in path is not allowed: {part}"),
                            ));
                        }
                        Err(open_errno) => {
                            let err = io::Error::from_raw_os_error(open_errno);
                            return Err(AgentError::new(
                                ERR_EXEC_FAILED,
                                format!("cannot open directory {part}: {err}"),
                            ));
                        }
                    }
                }
                Err(errno) => {
                    let err = io::Error::from_raw_os_error(errno);
                    return Err(AgentError::new(
                        ERR_EXEC_FAILED,
                        format!("cannot open directory {part}: {err}"),
                    ));
                }
            };
            dirfd = next_fd;
        }
        check_opened_fd(root_real, dirfd.as_raw_fd())?;
        Ok(dirfd)
    }

    /// Проверяет существующий конечный файл внутри `dirfd` на симлинк и регулярность без блокировки.
    fn inspect_leaf_in_dir_fd(
        root_real: &str,
        dirfd: RawFd,
        base: &str,
    ) -> Result<(bool, u32), AgentError> {
        let c_base = to_cstring(base)?;
        let flags = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC;
        let fd = match sys_openat(dirfd, &c_base, flags, 0) {
            Ok(fd) => fd,
            Err(errno) if errno == libc::ENOENT => return Ok((false, 0o644)),
            Err(errno) if errno == libc::ELOOP => {
                return Err(AgentError::new(
                    ERR_PATH_OUTSIDE_WORKSPACE,
                    format!("symlink target is not allowed: {base}"),
                ));
            }
            Err(errno)
                if errno == libc::EISDIR || errno == libc::ENOTDIR || errno == libc::ENXIO =>
            {
                return Err(AgentError::new(
                    ERR_NOT_A_REGULAR_FILE,
                    format!("target is not a regular file: {base}"),
                ));
            }
            Err(errno) if errno == libc::EACCES => {
                // На случай файла без прав на чтение проверяем тип через `/proc/self/fd`.
                #[cfg(target_os = "linux")]
                if let Ok(dir_path) = std::fs::read_link(format!("/proc/self/fd/{dirfd}")) {
                    match std::fs::symlink_metadata(dir_path.join(base)) {
                        Ok(meta) => {
                            let ft = meta.file_type();
                            if ft.is_symlink() {
                                return Err(AgentError::new(
                                    ERR_PATH_OUTSIDE_WORKSPACE,
                                    format!("symlink target is not allowed: {base}"),
                                ));
                            }
                            if !ft.is_file() {
                                return Err(AgentError::new(
                                    ERR_NOT_A_REGULAR_FILE,
                                    format!("target is not a regular file: {base}"),
                                ));
                            }
                            return Ok((true, meta.mode() & 0o777));
                        }
                        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok((false, 0o644)),
                        Err(e) => {
                            return Err(AgentError::new(
                                ERR_EXEC_FAILED,
                                format!("lstat failed: {e}"),
                            ));
                        }
                    }
                }
                let err = io::Error::from_raw_os_error(errno);
                return Err(AgentError::new(
                    ERR_EXEC_FAILED,
                    format!("cannot inspect target {base}: {err}"),
                ));
            }
            Err(errno) => {
                let err = io::Error::from_raw_os_error(errno);
                return Err(AgentError::new(
                    ERR_EXEC_FAILED,
                    format!("cannot inspect target {base}: {err}"),
                ));
            }
        };

        check_opened_fd(root_real, fd.as_raw_fd())?;
        let st = sys_fstat(fd.as_raw_fd()).map_err(|errno| {
            let err = io::Error::from_raw_os_error(errno);
            AgentError::new(ERR_EXEC_FAILED, format!("fstat failed: {err}"))
        })?;
        if !is_regular_mode(st.st_mode) {
            return Err(AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                format!("target is not a regular file: {base}"),
            ));
        }
        Ok((true, mode_perm_u32(st.st_mode)))
    }

    struct TempUnlinkGuard {
        dirfd: RawFd,
        name: Option<CString>,
    }

    impl TempUnlinkGuard {
        fn new(dirfd: RawFd, name: CString) -> Self {
            Self {
                dirfd,
                name: Some(name),
            }
        }

        fn disarm(&mut self) {
            self.name = None;
        }
    }

    impl Drop for TempUnlinkGuard {
        fn drop(&mut self) {
            if let Some(name) = self.name.take() {
                let _ = sys_unlinkat(self.dirfd, &name);
            }
        }
    }

    fn create_temp_in_dir_fd(dirfd: RawFd, mode: u32) -> Result<(CString, OwnedFd), AgentError> {
        let mut rng = rand::thread_rng();
        let mut rnd = [0u8; 8];
        let flags =
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_NOFOLLOW | libc::O_CLOEXEC;
        for _ in 0..16 {
            rng.fill_bytes(&mut rnd);
            let name = format!(".berry-tmp-{}", hex_encode_8(&rnd));
            let c_name = to_cstring(&name)?;
            match sys_openat(dirfd, &c_name, flags, mode) {
                Ok(fd) => return Ok((c_name, fd)),
                Err(errno) if errno == libc::EEXIST => continue,
                Err(errno) => {
                    let err = io::Error::from_raw_os_error(errno);
                    return Err(AgentError::new(
                        ERR_EXEC_FAILED,
                        format!("cannot create temp file: {err}"),
                    ));
                }
            }
        }
        Err(AgentError::new(
            ERR_EXEC_FAILED,
            "failed to allocate unique temp filename",
        ))
    }

    /// Безопасно открывает регулярный файл на чтение с `O_NOFOLLOW | O_NONBLOCK`.
    pub fn open_regular_for_read(
        root_real: &str,
        parts: &[String],
    ) -> Result<(File, u64, u32), AgentError> {
        let Some((base, parent_dirs)) = parts.split_last() else {
            return Err(AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                "workspace root is a directory, not a regular file",
            ));
        };
        let dirfd = walk_dir_fd(root_real, parent_dirs, false)?;
        let c_base = to_cstring(base)?;
        let rel = parts.join("/");
        let fd = sys_openat(
            dirfd.as_raw_fd(),
            &c_base,
            libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC,
            0,
        )
        .map_err(|errno| map_open_errno(errno, &rel))?;

        check_opened_fd(root_real, fd.as_raw_fd())?;
        let st = sys_fstat(fd.as_raw_fd()).map_err(|errno| {
            let err = io::Error::from_raw_os_error(errno);
            AgentError::new(ERR_EXEC_FAILED, format!("fstat failed: {err}"))
        })?;
        if !is_regular_mode(st.st_mode) {
            return Err(AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                format!("path is not a regular file: {rel}"),
            ));
        }
        let size = st.st_size.max(0) as u64;
        let mode = mode_perm_u32(st.st_mode);
        Ok((File::from(fd), size, mode))
    }

    /// Атомарно записывает регулярный файл через временный файл и `renameat` в том же `dirfd`.
    pub fn atomic_write_regular(
        root_real: &str,
        parts: &[String],
        data: &[u8],
        create_parents: bool,
        forced_mode: u32,
    ) -> Result<(), AgentError> {
        let Some((base, parent_dirs)) = parts.split_last() else {
            return Err(AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                "cannot write to workspace root directory",
            ));
        };
        let dirfd = walk_dir_fd(root_real, parent_dirs, create_parents)?;
        let (exists, existing_mode) = inspect_leaf_in_dir_fd(root_real, dirfd.as_raw_fd(), base)?;
        let mode = if forced_mode != 0 {
            forced_mode
        } else if exists {
            existing_mode
        } else {
            0o644
        };

        let (tmp_name, tmp_fd) = create_temp_in_dir_fd(dirfd.as_raw_fd(), mode)?;
        let mut guard = TempUnlinkGuard::new(dirfd.as_raw_fd(), tmp_name.clone());

        sys_write_all(tmp_fd.as_raw_fd(), data)
            .map_err(|e| AgentError::new(ERR_EXEC_FAILED, format!("write failed: {e}")))?;
        let _ = sys_fchmod(tmp_fd.as_raw_fd(), mode);
        sys_close_checked(tmp_fd).map_err(|e| {
            AgentError::new(ERR_EXEC_FAILED, format!("close temp file failed: {e}"))
        })?;

        // Повторная проверка перед атомарной заменой для защиты от подмены цели (TOCTOU).
        let _ = inspect_leaf_in_dir_fd(root_real, dirfd.as_raw_fd(), base)?;
        let c_base = to_cstring(base)?;
        sys_renameat(dirfd.as_raw_fd(), &tmp_name, dirfd.as_raw_fd(), &c_base).map_err(
            |errno| {
                let err = io::Error::from_raw_os_error(errno);
                AgentError::new(ERR_EXEC_FAILED, format!("atomic rename failed: {err}"))
            },
        )?;
        guard.disarm();
        Ok(())
    }

    /// Безопасно удаляет регулярный файл внутри рабочей копии через `unlinkat`.
    pub fn delete_regular(root_real: &str, parts: &[String]) -> Result<(), AgentError> {
        let Some((base, parent_dirs)) = parts.split_last() else {
            return Err(AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                "cannot delete workspace root directory",
            ));
        };
        let dirfd = walk_dir_fd(root_real, parent_dirs, false)?;
        let (exists, _) = inspect_leaf_in_dir_fd(root_real, dirfd.as_raw_fd(), base)?;
        if !exists {
            return Err(AgentError::new(
                ERR_FILE_NOT_FOUND,
                format!("file not found: {}", parts.join("/")),
            ));
        }
        let c_base = to_cstring(base)?;
        sys_unlinkat(dirfd.as_raw_fd(), &c_base).map_err(|errno| {
            if errno == libc::ENOENT {
                AgentError::new(
                    ERR_FILE_NOT_FOUND,
                    format!("file not found: {}", parts.join("/")),
                )
            } else {
                let err = io::Error::from_raw_os_error(errno);
                AgentError::new(ERR_EXEC_FAILED, format!("unlink failed: {err}"))
            }
        })
    }

    /// Безопасно перемещает регулярный файл внутри рабочей копии через `renameat`.
    pub fn move_regular(
        root_real: &str,
        src_parts: &[String],
        dst_parts: &[String],
    ) -> Result<(), AgentError> {
        let (Some((src_base, src_parents)), Some((dst_base, dst_parents))) =
            (src_parts.split_last(), dst_parts.split_last())
        else {
            return Err(AgentError::new(
                ERR_NOT_A_REGULAR_FILE,
                "cannot move workspace root directory",
            ));
        };
        let src_dirfd = walk_dir_fd(root_real, src_parents, false)?;
        let (exists, _) = inspect_leaf_in_dir_fd(root_real, src_dirfd.as_raw_fd(), src_base)?;
        if !exists {
            return Err(AgentError::new(
                ERR_FILE_NOT_FOUND,
                format!("source file not found: {}", src_parts.join("/")),
            ));
        }

        let dst_dirfd = walk_dir_fd(root_real, dst_parents, true)?;
        let _ = inspect_leaf_in_dir_fd(root_real, dst_dirfd.as_raw_fd(), dst_base)?;

        let c_src = to_cstring(src_base)?;
        let c_dst = to_cstring(dst_base)?;
        sys_renameat(src_dirfd.as_raw_fd(), &c_src, dst_dirfd.as_raw_fd(), &c_dst).map_err(
            |errno| {
                let err = io::Error::from_raw_os_error(errno);
                AgentError::new(ERR_EXEC_FAILED, format!("move failed: {err}"))
            },
        )
    }

    /// Проверяет, что относительный путь указывает на существующий каталог без симлинков.
    pub fn verify_safe_dir(root_real: &str, parts: &[String]) -> Result<PathBuf, AgentError> {
        let _dirfd = walk_dir_fd(root_real, parts, false)?;
        let mut path = PathBuf::from(root_real);
        for part in parts {
            path.push(part);
        }
        Ok(path)
    }

    /// Посылает `SIGKILL` всей группе процессов `-pgid`.
    #[allow(unsafe_code)]
    pub fn kill_process_group(pgid: i32) {
        if pgid <= 0 {
            return;
        }
        // SAFETY: `pgid > 0`, отрицательный аргумент `-pgid` корректно адресует группу процессов.
        unsafe {
            let _ = libc::kill(-pgid, libc::SIGKILL);
        }
    }

    /// Проверяет, жив ли процесс `pid` (сигнал 0). Используется в тестах.
    #[cfg(test)]
    #[allow(unsafe_code)]
    pub fn process_alive(pid: i32) -> bool {
        if pid <= 0 {
            return false;
        }
        // SAFETY: сигнал 0 не завершает процесс, лишь проверяет его существование.
        unsafe { libc::kill(pid, 0) == 0 }
    }

    /// Создаёт FIFO по указанному пути. Используется в тестах безопасности.
    #[cfg(test)]
    #[allow(unsafe_code)]
    pub fn create_fifo(path: &std::path::Path, mode: u32) -> io::Result<()> {
        let s = path.to_str().ok_or_else(|| {
            io::Error::new(io::ErrorKind::InvalidInput, "non-utf8 path for mkfifo")
        })?;
        let c_path = CString::new(s)
            .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "nul byte in path"))?;
        // SAFETY: `c_path` — валидная C-строка.
        let rc = unsafe { libc::mkfifo(c_path.as_ptr(), mode as libc::mode_t) };
        if rc < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    }

    static SIGNAL_PIPE_WR: AtomicI32 = AtomicI32::new(-1);

    #[allow(unsafe_code)]
    extern "C" fn handle_termination_signal(_sig: libc::c_int) {
        let fd = SIGNAL_PIPE_WR.load(Ordering::Relaxed);
        if fd >= 0 {
            let byte: u8 = 1;
            // SAFETY: `libc::write` является async-signal-safe функцией POSIX; `fd` открыт
            // с `O_NONBLOCK`, запись 1 байта не блокирует обработчик сигнала.
            unsafe {
                let _ = libc::write(fd, (&raw const byte).cast::<libc::c_void>(), 1);
            }
        }
    }

    /// Регистрирует обработчики `SIGINT`, `SIGTERM` и `SIGHUP`, возвращая читающий дескриптор self-pipe.
    #[allow(unsafe_code)]
    pub fn install_termination_signal_pipe() -> io::Result<File> {
        let mut fds = [0 as libc::c_int; 2];
        // SAFETY: `fds` — валидный массив из двух `c_int`.
        if unsafe { libc::pipe(fds.as_mut_ptr()) } < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: свежие дескрипторы из `pipe()` сразу оборачиваются в `OwnedFd`.
        let rd = unsafe { OwnedFd::from_raw_fd(fds[0]) };
        let wr = unsafe { OwnedFd::from_raw_fd(fds[1]) };

        // Выставляем `O_CLOEXEC` на оба конца и `O_NONBLOCK` на пишущий конец.
        // SAFETY: `rd` и `wr` — валидные открытые дескрипторы.
        unsafe {
            let _ = libc::fcntl(rd.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC);
            let _ = libc::fcntl(wr.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC);
            let flags = libc::fcntl(wr.as_raw_fd(), libc::F_GETFL);
            if flags >= 0 {
                let _ = libc::fcntl(wr.as_raw_fd(), libc::F_SETFL, flags | libc::O_NONBLOCK);
            }
        }

        // Оставляем пишущий конец открытым на время жизни процесса, сохранив его дескриптор.
        let wr_raw = wr.into_raw_fd();
        let prev = SIGNAL_PIPE_WR.swap(wr_raw, Ordering::SeqCst);
        if prev >= 0 {
            // SAFETY: если ранее был установлен другой дескриптор, закрываем его.
            unsafe {
                let _ = libc::close(prev);
            }
        }

        // SAFETY: `sigaction` настраивает async-signal-safe обработчик `handle_termination_signal`.
        unsafe {
            let mut sa: libc::sigaction = std::mem::zeroed();
            sa.sa_sigaction = handle_termination_signal as *const () as usize;
            libc::sigemptyset(&raw mut sa.sa_mask);
            sa.sa_flags = libc::SA_RESTART;
            for sig in [libc::SIGINT, libc::SIGTERM, libc::SIGHUP] {
                let _ = libc::sigaction(sig, &raw const sa, std::ptr::null_mut());
            }
        }

        Ok(File::from(rd))
    }
}

#[cfg(unix)]
pub use unix_impl::{
    atomic_write_regular, delete_regular, install_termination_signal_pipe, kill_process_group,
    move_regular, open_regular_for_read, verify_safe_dir,
};

#[cfg(all(unix, test))]
pub use unix_impl::{create_fifo, process_alive};
