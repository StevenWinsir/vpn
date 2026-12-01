//go:build !linux

// Command asterlink-linuxnet is a Linux-only test tool (see main_linux.go).
package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "asterlink-linuxnet runs on Linux only")
	os.Exit(3)
}
