//go:build !linux || android

package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "asterlink runs on Linux only")
	os.Exit(1)
}
