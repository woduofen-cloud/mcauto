//go:build !linux && !windows

package main

func processZombie(_ int) bool { return false }
