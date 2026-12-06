//go:build !windows

package main

import (
	"errors"
	"os"
	"syscall"
)

type singletonLock struct{ f *os.File }

func acquireSingleton(path string) (*singletonLock, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		_ = f.Close()
		return nil, err
	}
	return &singletonLock{f: f}, nil
}

// Do not unlink the lock file: contenders must lock the same inode.
func (l *singletonLock) Close() error { return l.f.Close() }

func processStatusOf(pid int) processStatus {
	switch err := syscall.Kill(pid, 0); {
	case err == nil:
		if processZombie(pid) {
			return processDead
		}
		return processRunning
	case errors.Is(err, syscall.ESRCH):
		return processDead
	default:
		return processUnknown
	}
}

func createControlTemp(dir string) (*os.File, error) {
	return os.CreateTemp(dir, ".control-*")
}

func checkControlDir(dir string) error {
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return errors.New("无法保护监控目录，请确认它是仅当前账户可访问的目录（权限 700）")
	}
	return nil
}
