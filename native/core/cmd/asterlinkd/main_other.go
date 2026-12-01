//go:build !linux || android

// Command asterlinkd is the Linux daemon; on other systems it only says so.
package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "asterlinkd runs on Linux only")
	os.Exit(2)
}
