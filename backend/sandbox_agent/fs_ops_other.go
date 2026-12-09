//go:build !linux

package main

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// verifyWalkPath покомпонентно проверяет отсутствие симлинков на не-Linux платформах (macOS dev/test).
func verifyWalkPath(rootReal string, dirs []string, createParents bool) (string, error) {
	cur := rootReal
	for _, part := range dirs {
		next := filepath.Join(cur, part)
		info, err := os.Lstat(next)
		if err != nil {
			if os.IsNotExist(err) {
				if !createParents {
					return "", newAgentError(ErrFileNotFound, "directory not found: %s", part)
				}
				if mkErr := os.Mkdir(next, 0o755); mkErr != nil && !os.IsExist(mkErr) {
					return "", newAgentError(ErrExecFailed, "cannot create directory %s: %v", part, mkErr)
				}
				info, err = os.Lstat(next)
				if err != nil {
					return "", newAgentError(ErrExecFailed, "lstat failed: %v", err)
				}
			} else {
				return "", newAgentError(ErrExecFailed, "lstat failed: %v", err)
			}
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return "", newAgentError(ErrPathOutsideWorkspace, "symlink component in path is not allowed: %s", part)
		}
		if !info.IsDir() {
			return "", newAgentError(ErrNotARegularFile, "path component is not a directory: %s", part)
		}
		cur = next
	}
	return cur, nil
}

// openRegularForRead безопасно открывает регулярный файл с O_NOFOLLOW|O_NONBLOCK без блокировки на FIFO.
func openRegularForRead(rootReal string, parts []string) (*os.File, int64, uint32, error) {
	if len(parts) == 0 {
		return nil, 0, 0, newAgentError(ErrNotARegularFile, "workspace root is a directory, not a regular file")
	}
	dirPath, err := verifyWalkPath(rootReal, parts[:len(parts)-1], false)
	if err != nil {
		return nil, 0, 0, err
	}
	fullPath := filepath.Join(dirPath, parts[len(parts)-1])
	fd, err := syscall.Open(
		fullPath,
		syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK|syscall.O_CLOEXEC,
		0,
	)
	if err != nil {
		return nil, 0, 0, mapOpenError(err, strings.Join(parts, "/"))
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

func inspectLeafPath(fullPath, base string) (exists bool, mode uint32, err error) {
	info, err := os.Lstat(fullPath)
	if err != nil {
		if os.IsNotExist(err) {
			return false, 0o644, nil
		}
		return false, 0, newAgentError(ErrExecFailed, "lstat failed: %v", err)
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return false, 0, newAgentError(ErrPathOutsideWorkspace, "symlink target is not allowed: %s", base)
	}
	if !info.Mode().IsRegular() {
		return false, 0, newAgentError(ErrNotARegularFile, "target is not a regular file: %s", base)
	}
	return true, uint32(info.Mode().Perm()), nil
}

// atomicWriteRegular атомарно записывает файл через временный файл в том же каталоге.
func atomicWriteRegular(rootReal string, parts []string, data []byte, createParents bool, forcedMode uint32) error {
	if len(parts) == 0 {
		return newAgentError(ErrNotARegularFile, "cannot write to workspace root directory")
	}
	dirPath, err := verifyWalkPath(rootReal, parts[:len(parts)-1], createParents)
	if err != nil {
		return err
	}
	base := parts[len(parts)-1]
	fullPath := filepath.Join(dirPath, base)
	exists, existingMode, err := inspectLeafPath(fullPath, base)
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

	tmpPath, tmpFD, err := createTempInDirPath(dirPath, mode)
	if err != nil {
		return err
	}
	cleanupTmp := true
	defer func() {
		if cleanupTmp {
			_ = os.Remove(tmpPath)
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

	if _, _, err := inspectLeafPath(fullPath, base); err != nil {
		return err
	}
	if err := os.Rename(tmpPath, fullPath); err != nil {
		return newAgentError(ErrExecFailed, "atomic rename failed: %v", err)
	}
	cleanupTmp = false
	return nil
}

func createTempInDirPath(dirPath string, mode uint32) (string, int, error) {
	var rnd [8]byte
	for i := 0; i < 16; i++ {
		if _, err := io.ReadFull(rand.Reader, rnd[:]); err != nil {
			return "", -1, newAgentError(ErrExecFailed, "random generation failed: %v", err)
		}
		tmpPath := filepath.Join(dirPath, ".berry-tmp-"+hex.EncodeToString(rnd[:]))
		fd, err := syscall.Open(
			tmpPath,
			syscall.O_WRONLY|syscall.O_CREAT|syscall.O_EXCL|syscall.O_NOFOLLOW|syscall.O_CLOEXEC,
			mode,
		)
		if err == nil {
			return tmpPath, fd, nil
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
	dirPath, err := verifyWalkPath(rootReal, parts[:len(parts)-1], false)
	if err != nil {
		return err
	}
	base := parts[len(parts)-1]
	fullPath := filepath.Join(dirPath, base)
	exists, _, err := inspectLeafPath(fullPath, base)
	if err != nil {
		return err
	}
	if !exists {
		return newAgentError(ErrFileNotFound, "file not found: %s", strings.Join(parts, "/"))
	}
	if err := os.Remove(fullPath); err != nil {
		if os.IsNotExist(err) {
			return newAgentError(ErrFileNotFound, "file not found: %s", strings.Join(parts, "/"))
		}
		return newAgentError(ErrExecFailed, "remove failed: %v", err)
	}
	return nil
}

// moveRegular безопасно перемещает регулярный файл внутри рабочей копии.
func moveRegular(rootReal string, srcParts, dstParts []string) error {
	if len(srcParts) == 0 || len(dstParts) == 0 {
		return newAgentError(ErrNotARegularFile, "cannot move workspace root directory")
	}
	srcDir, err := verifyWalkPath(rootReal, srcParts[:len(srcParts)-1], false)
	if err != nil {
		return err
	}
	srcBase := srcParts[len(srcParts)-1]
	srcPath := filepath.Join(srcDir, srcBase)
	exists, _, err := inspectLeafPath(srcPath, srcBase)
	if err != nil {
		return err
	}
	if !exists {
		return newAgentError(ErrFileNotFound, "source file not found: %s", strings.Join(srcParts, "/"))
	}

	dstDir, err := verifyWalkPath(rootReal, dstParts[:len(dstParts)-1], true)
	if err != nil {
		return err
	}
	dstBase := dstParts[len(dstParts)-1]
	dstPath := filepath.Join(dstDir, dstBase)
	if _, _, err := inspectLeafPath(dstPath, dstBase); err != nil {
		return err
	}
	if err := os.Rename(srcPath, dstPath); err != nil {
		return newAgentError(ErrExecFailed, "move failed: %v", err)
	}
	return nil
}

// verifySafeDir проверяет, что относительный путь указывает на существующий каталог без симлинков.
func verifySafeDir(rootReal string, parts []string) (string, error) {
	return verifyWalkPath(rootReal, parts, false)
}
