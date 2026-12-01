//go:build linux

package main

import (
	"os"
	"runtime"
	"strings"

	"golang.org/x/sys/unix"
)

// Linux (handoff_linux.md round 4): root creates asterlink0 and changes routes, rules, nftables and
// the resolver, as the daemon does. The tool is run inside the CI topology's server namespace (scripts/
// linux/cli_suite.py) or on a test machine you control; never on a production server.

func privileged() bool { return os.Geteuid() == 0 }

const privilegeHint = "root is required to create the TUN device and change routes and the resolver (run with sudo -E)"

func machineFacts() map[string]any {
	facts := map[string]any{"os": "linux", "goarch": runtime.GOARCH, "root": privileged()}
	var uts unix.Utsname
	if unix.Uname(&uts) == nil {
		facts["kernel"] = unix.ByteSliceToString(uts.Release[:])
	}
	if data, err := os.ReadFile("/etc/os-release"); err == nil {
		for _, line := range strings.Split(string(data), "\n") {
			if value, ok := strings.CutPrefix(line, "PRETTY_NAME="); ok {
				facts["system"] = strings.Trim(value, `"'`)
			}
		}
	}
	return facts
}

// probeExecutable is the program that stands in for an ordinary application: the tool itself,
// started again as a child (the TUN carries every process of the namespace alike).
func probeExecutable() (string, error) { return os.Executable() }

func cleanupProbe() {}
