//go:build windows

package main

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"syscall"
	"unsafe"
)

var (
	kernel32     = syscall.NewLazyDLL("kernel32.dll")
	lockFileEx   = kernel32.NewProc("LockFileEx")
	unlockFileEx = kernel32.NewProc("UnlockFileEx")
	advapi32     = syscall.NewLazyDLL("advapi32.dll")
	convertSDDL  = advapi32.NewProc("ConvertStringSecurityDescriptorToSecurityDescriptorW")
)

type singletonLock struct{ f *os.File }

func acquireSingleton(path string) (*singletonLock, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	h := syscall.Handle(f.Fd())
	var overlapped syscall.Overlapped
	const exclusiveAndImmediate = 3
	ok, _, err := lockFileEx.Call(uintptr(h), exclusiveAndImmediate, 0, 1, 0, uintptr(unsafe.Pointer(&overlapped)))
	if ok == 0 {
		_ = f.Close()
		return nil, err
	}
	return &singletonLock{f: f}, nil
}
func (l *singletonLock) Close() error {
	if l == nil || l.f == nil {
		return nil
	}
	h := syscall.Handle(l.f.Fd())
	var overlapped syscall.Overlapped
	_, _, _ = unlockFileEx.Call(uintptr(h), 0, 1, 0, uintptr(unsafe.Pointer(&overlapped)))
	return l.f.Close()
}
func processStatusOf(pid int) processStatus {
	h, err := syscall.OpenProcess(syscall.SYNCHRONIZE, false, uint32(pid))
	if errors.Is(err, syscall.Errno(87)) { // ERROR_INVALID_PARAMETER: PID no longer exists.
		return processDead
	}
	if err != nil {
		return processUnknown
	}
	defer syscall.CloseHandle(h)
	switch result, err := syscall.WaitForSingleObject(h, 0); {
	case err != nil:
		return processUnknown
	case result == syscall.WAIT_TIMEOUT:
		return processRunning
	case result == syscall.WAIT_OBJECT_0:
		return processDead
	default:
		return processUnknown
	}
}

// Windows does not apply the Unix 0600 mode to newly created files. Apply a
// private DACL at creation, including for a standalone launch outside Python.
func createControlTemp(dir string) (*os.File, error) {
	token, err := syscall.OpenCurrentProcessToken()
	if err != nil {
		return nil, err
	}
	defer token.Close()
	user, err := token.GetTokenUser()
	if err != nil {
		return nil, err
	}
	sid, err := user.User.Sid.String()
	if err != nil {
		return nil, err
	}
	sddl, err := syscall.UTF16PtrFromString("D:P(A;;FA;;;" + sid + ")(A;;FA;;;SY)(A;;FA;;;BA)")
	if err != nil {
		return nil, err
	}
	var descriptor uintptr
	ok, _, err := convertSDDL.Call(uintptr(unsafe.Pointer(sddl)), 1, uintptr(unsafe.Pointer(&descriptor)), 0)
	if ok == 0 {
		return nil, err
	}
	defer syscall.LocalFree(syscall.Handle(descriptor))
	var random [16]byte
	if _, err := rand.Read(random[:]); err != nil {
		return nil, err
	}
	path := filepath.Join(dir, ".control-"+hex.EncodeToString(random[:]))
	name, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	sa := syscall.SecurityAttributes{Length: uint32(unsafe.Sizeof(syscall.SecurityAttributes{})), SecurityDescriptor: descriptor}
	h, err := syscall.CreateFile(name, syscall.GENERIC_WRITE, 0, &sa, syscall.CREATE_NEW, syscall.FILE_ATTRIBUTE_NORMAL, 0)
	if err != nil {
		return nil, err
	}
	return os.NewFile(uintptr(h), path), nil
}

func checkControlDir(dir string) error {
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return errors.New("无法保护监控目录，请确认它是普通目录")
	}
	return nil
}
