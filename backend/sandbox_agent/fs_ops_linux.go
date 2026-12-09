//go:build linux

package main

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// openRootDirFD открывает корневой каталог рабочей копии как файловый дескриптор.
func openRootDirFD(rootReal string) (int, error) {
	fd, err := syscall.Open(rootReal, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_CLOEXEC, 0)
	if err != nil {
		return -1, newAgentError(ErrPathOutsideWorkspace, "cannot open workspace root: %v", err)
	}
	return fd, nil
}

// checkOpenedFD дополнительно проверяет реальный путь открытого дескриптора через /proc/self/fd.
func checkOpenedFD(rootReal string, fd int) error {
	opened, err := os.Readlink(fmt.Sprintf("/proc/self/fd/%d", fd))
	if err != nil {
		// Если /proc недоступен в минимальном окружении, защита уже обеспечена dirfd + O_NOFOLLOW.
		return nil
	}
	opened = strings.TrimSuffix(opened, " (deleted)")
	if opened != rootReal && !strings.HasPrefix(opened, rootReal+"/") {
		return newAgentError(ErrPathOutsideWorkspace, "opened descriptor escaped workspace root")
	}
	return nil
}

// walkDirFD покомпонентно открывает цепочку каталогов относительно rootReal с O_NOFOLLOW.
func walkDirFD(rootReal string, dirs []string, createParents bool) (int, error) {
	dirfd, err := openRootDirFD(rootReal)
	if err != nil {
		return -1, err
	}
	for _, part := range dirs {
		nextFD, openErr := syscall.Openat(
			dirfd,
			part,
			syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC,
			0,
		)
		if openErr != nil {
			if errors.Is(openErr, syscall.ELOOP) {
				_ = syscall.Close(dirfd)
				return -1, newAgentError(ErrPathOutsideWorkspace, "symlink component in path is not allowed: %s", part)
			}
			if errors.Is(openErr, syscall.ENOTDIR) {
				// Различаем симлинк на не-каталог и обычный файл на месте каталога.
				probeFD, probeErr := syscall.Openat(
					dirfd,
					part,
					syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC,
					0,
				)
				_ = syscall.Close(dirfd)
				if errors.Is(probeErr, syscall.ELOOP) {
					return -1, newAgentError(ErrPathOutsideWorkspace, "symlink component in path is not allowed: %s", part)
				}
				if probeErr == nil {
					_ = syscall.Close(probeFD)
				}
				return -1, newAgentError(ErrNotARegularFile, "path component is not a directory: %s", part)
			}
			if errors.Is(openErr, syscall.ENOENT) {
				if !createParents {
					_ = syscall.Close(dirfd)
					return -1, newAgentError(ErrFileNotFound, "directory not found: %s", part)
				}
				mkErr := syscall.Mkdirat(dirfd, part, 0o755)
				if mkErr != nil && !errors.Is(mkErr, syscall.EEXIST) {
					_ = syscall.Close(dirfd)
					return -1, newAgentError(ErrExecFailed, "cannot create directory %s: %v", part, mkErr)
				}
				nextFD, openErr = syscall.Openat(
					dirfd,
					part,
					syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW|syscall.O_CLOEXEC,
					0,
				)
				if openErr != nil {
					_ = syscall.Close(dirfd)
					if errors.Is(openErr, syscall.ELOOP) {
						return -1, newAgentError(ErrPathOutsideWorkspace, "symlink component in path is not allowed: %s", part)
					}
					return -1, newAgentError(ErrExecFailed, "cannot open directory %s: %v", part, openErr)
				}
			} else {
				_ = syscall.Close(dirfd)
				return -1, newAgentError(ErrExecFailed, "cannot open directory %s: %v", part, openErr)
			}
		}
		_ = syscall.Close(dirfd)
		dirfd = nextFD
	}
	if err := checkOpenedFD(rootReal, dirfd); err != nil {
		_ = syscall.Close(dirfd)
		return -1, err
	}
	return dirfd, nil
}

// openRegularForRead безопасно открывает регулярный файл с O_NOFOLLOW|O_NONBLOCK без блокировки на FIFO.
func openRegularForRead(rootReal string, parts []string) (*os.File, int64, uint32, error) {
	if len(parts) == 0 {
		return nil, 0, 0, newAgentError(ErrNotARegularFile, "workspace root is a directory, not a regular file")
	}
	dirfd, err := walkDirFD(rootReal, parts[:len(parts)-1], false)
	if err != nil {
		return nil, 0, 0, err
	}
	defer syscall.Close(dirfd)

	base := parts[len(parts)-1]
	fd, err := syscall.Openat(
		dirfd,
		base,
		syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC,
		0,
	)
	if err != nil {
		return nil, 0, 0, mapOpenError(err, strings.Join(parts, "/"))
	}
	if err := checkOpenedFD(rootReal, fd); err != nil {
		_ = syscall.Close(fd)
		return nil, 0, 0, err
	}
	var st syscall.Stat_t
	if err := syscall.Fstat(fd, &st); err != nil {
		_ = syscall.Close(fd)
		return nil, 0, 0, newAgentError(ErrExecFailed, "fstat failed: %v", err)
	}
	if (uint32(st.Mode) & syscall.S_IFMT) != syscall.S_IFREG {
		_ = syscall.Close(fd)
		return nil, 0, 0, newAgentError(ErrNotARegularFile, "path is not a regular file: %s", strings.Join(parts, "/"))
	}
	f := os.NewFile(uintptr(fd), strings.Join(parts, "/"))
	return f, st.Size, uint32(st.Mode) & 0o777, nil
}

// inspectLeafInDirFD проверяет существующий конечный файл на симлинк и регулярность без блокировки.
func inspectLeafInDirFD(rootReal string, dirfd int, base string) (exists bool, mode uint32, err error) {
	fd, openErr := syscall.Openat(
		dirfd,
		base,
		syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC,
		0,
	)
	if openErr != nil {
		if errors.Is(openErr, syscall.ENOENT) {
			return false, 0o644, nil
		}
		if errors.Is(openErr, syscall.ELOOP) {
			return false, 0, newAgentError(ErrPathOutsideWorkspace, "symlink target is not allowed: %s", base)
		}
		if errors.Is(openErr, syscall.EISDIR) || errors.Is(openErr, syscall.ENOTDIR) || errors.Is(openErr, syscall.ENXIO) {
			return false, 0, newAgentError(ErrNotARegularFile, "target is not a regular file: %s", base)
		}
		if errors.Is(openErr, syscall.EACCES) {
			// На случай файла без права на чтение проверяем тип через /proc/self/fd.
			if dirPath, rlErr := os.Readlink(fmt.Sprintf("/proc/self/fd/%d", dirfd)); rlErr == nil {
				info, lErr := os.Lstat(filepath.Join(dirPath, base))
				if lErr != nil {
					if os.IsNotExist(lErr) {
						return false, 0o644, nil
					}
					return false, 0, newAgentError(ErrExecFailed, "lstat failed: %v", lErr)
				}
				if info.Mode()&os.ModeSymlink != 0 {
					return false, 0, newAgentError(ErrPathOutsideWorkspace, "symlink target is not allowed: %s", base)
				}
				if !info.Mode().IsRegular() {
					return false, 0, newAgentError(ErrNotARegularFile, "target is not a regular file: %s", base)
				}
				return true, uint32(info.Mode().Perm()), nil
			}
		}
		return false, 0, newAgentError(ErrExecFailed, "cannot inspect target %s: %v", base, openErr)
	}
	defer syscall.Close(fd)
	if err := checkOpenedFD(rootReal, fd); err != nil {
		return false, 0, err
	}
	var st syscall.Stat_t
	if err := syscall.Fstat(fd, &st); err != nil {
		return false, 0, newAgentError(ErrExecFailed, "fstat failed: %v", err)
	}
	if (uint32(st.Mode) & syscall.S_IFMT) != syscall.S_IFREG {
		return false, 0, newAgentError(ErrNotARegularFile, "target is not a regular file: %s", base)
	}
	return true, uint32(st.Mode) & 0o777, nil
}

// atomicWriteRegular атомарно записывает файл через временный файл в том же каталоге dirfd.
func atomicWriteRegular(rootReal string, parts []string, data []byte, createParents bool, forcedMode uint32) error {
	if len(parts) == 0 {
		return newAgentError(ErrNotARegularFile, "cannot write to workspace root directory")
	}
	dirfd, err := walkDirFD(rootReal, parts[:len(parts)-1], createParents)
	if err != nil {
		return err
	}
	defer syscall.Close(dirfd)

	base := parts[len(parts)-1]
	exists, existingMode, err := inspectLeafInDirFD(rootReal, dirfd, base)
	if err != nil {
		return err
	}
	mode := forcedMode
	if mode == 0 {
		if exists {
			mode = existingMode
		} else {
			mode = 0o644
		}
	}

	tmpName, tmpFD, err := createTempInDirFD(dirfd, mode)
	if err != nil {
		return err
	}
	cleanupTmp := true
	defer func() {
		if cleanupTmp {
			_ = syscall.Unlinkat(dirfd, tmpName)
		}
	}()

	if err := writeAllFD(tmpFD, data); err != nil {
		_ = syscall.Close(tmpFD)
		return newAgentError(ErrExecFailed, "write failed: %v", err)
	}
	_ = syscall.Fchmod(tmpFD, mode)
	if err := syscall.Close(tmpFD); err != nil {
		return newAgentError(ErrExecFailed, "close temp file failed: %v", err)
	}

	// Повторная проверка перед атомарной заменой для защиты от подмены цели.
	if _, _, err := inspectLeafInDirFD(rootReal, dirfd, base); err != nil {
		return err
	}
	if err := syscall.Renameat(dirfd, tmpName, dirfd, base); err != nil {
		return newAgentError(ErrExecFailed, "atomic rename failed: %v", err)
	}
	cleanupTmp = false
	return nil
}

func createTempInDirFD(dirfd int, mode uint32) (string, int, error) {
	var rnd [8]byte
	for i := 0; i < 16; i++ {
		if _, err := io.ReadFull(rand.Reader, rnd[:]); err != nil {
			return "", -1, newAgentError(ErrExecFailed, "random generation failed: %v", err)
		}
		name := ".berry-tmp-" + hex.EncodeToString(rnd[:])
		fd, err := syscall.Openat(
			dirfd,
			name,
			syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC,
			mode,
		)
		if err == nil {
			return name, fd, nil
		}
		if !errors.Is(err, syscall.EEXIST) {
			return "", -1, newAgentError(ErrExecFailed, "cannot create temp file: %v", err)
		}
	}
	return "", -1, newAgentError(ErrExecFailed, "failed to allocate unique temp filename")
}

func writeAllFD(fd int, data []byte) error {
	for len(data) > 0 {
		n, err := syscall.Write(fd, data)
		if err != nil {
			if errors.Is(err, syscall.EINTR) {
				continue
			}
			return err
		}
		data = data[n:]
	}
	return nil
}

// deleteRegular безопасно удаляет регулярный файл в рабочей копии.
func deleteRegular(rootReal string, parts []string) error {
	if len(parts) == 0 {
		return newAgentError(ErrNotARegularFile, "cannot delete workspace root directory")
	}
	dirfd, err := walkDirFD(rootReal, parts[:len(parts)-1], false)
	if err != nil {
		return err
	}
	defer syscall.Close(dirfd)

	base := parts[len(parts)-1]
	exists, _, err := inspectLeafInDirFD(rootReal, dirfd, base)
	if err != nil {
		return err
	}
	if !exists {
		return newAgentError(ErrFileNotFound, "file not found: %s", strings.Join(parts, "/"))
	}
	if err := syscall.Unlinkat(dirfd, base); err != nil {
		if errors.Is(err, syscall.ENOENT) {
			return newAgentError(ErrFileNotFound, "file not found: %s", strings.Join(parts, "/"))
		}
		return newAgentError(ErrExecFailed, "unlink failed: %v", err)
	}
	return nil
}

// moveRegular безопасно перемещает регулярный файл внутри рабочей копии.
func moveRegular(rootReal string, srcParts, dstParts []string) error {
	if len(srcParts) == 0 || len(dstParts) == 0 {
		return newAgentError(ErrNotARegularFile, "cannot move workspace root directory")
	}
	srcDirFD, err := walkDirFD(rootReal, srcParts[:len(srcParts)-1], false)
	if err != nil {
		return err
	}
	defer syscall.Close(srcDirFD)

	srcBase := srcParts[len(srcParts)-1]
	exists, _, err := inspectLeafInDirFD(rootReal, srcDirFD, srcBase)
	if err != nil {
		return err
	}
	if !exists {
		return newAgentError(ErrFileNotFound, "source file not found: %s", strings.Join(srcParts, "/"))
	}

	dstDirFD, err := walkDirFD(rootReal, dstParts[:len(dstParts)-1], true)
	if err != nil {
		return err
	}
	defer syscall.Close(dstDirFD)

	dstBase := dstParts[len(dstParts)-1]
	if _, _, err := inspectLeafInDirFD(rootReal, dstDirFD, dstBase); err != nil {
		return err
	}
	if err := syscall.Renameat(srcDirFD, srcBase, dstDirFD, dstBase); err != nil {
		return newAgentError(ErrExecFailed, "move failed: %v", err)
	}
	return nil
}

// verifySafeDir проверяет, что относительный путь указывает на существующий каталог без симлинков.
func verifySafeDir(rootReal string, parts []string) (string, error) {
	dirfd, err := walkDirFD(rootReal, parts, false)
	if err != nil {
		return "", err
	}
	_ = syscall.Close(dirfd)
	if len(parts) == 0 {
		return rootReal, nil
	}
	return filepath.Join(append([]string{rootReal}, parts...)...), nil
}
