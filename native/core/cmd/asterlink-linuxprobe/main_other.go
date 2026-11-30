//go:build !linux || android

// Command asterlink-linuxprobe exists only on Linux (see probe_linux.go). This stub keeps
// `go vet ./...` and `go test ./...` working on the other development hosts.
package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "asterlink-linuxprobe runs on Linux only")
	os.Exit(2)
}
