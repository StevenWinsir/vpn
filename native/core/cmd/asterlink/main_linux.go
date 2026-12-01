//go:build linux && !android

// Command asterlink is the Linux command line (handoff_linux.md section 7): it signs in, lists and
// selects lines, connects and disconnects through asterlinkd, the root daemon that owns the session.
// It is installed as /usr/bin/asterlink; the daemon serves only that program to users other than
// root (handoff_linux.md 6.2). Passwords are read from the terminal without echo or, for scripts,
// from standard input (--password-stdin); never from an argument.
package main

import (
	"os"
	"os/signal"
	"runtime"
	"strings"

	"golang.org/x/sys/unix"

	"asterlink/core/internal/linuxcli"
)

// Stamped with -ldflags by scripts/build-native-linux.py; it must equal the daemon's (6.5).
var version = "0.0.0-dev"

func system() string {
	name := "Linux"
	if data, err := os.ReadFile("/etc/os-release"); err == nil {
		for _, line := range strings.Split(string(data), "\n") {
			if value, ok := strings.CutPrefix(line, "PRETTY_NAME="); ok && strings.Trim(value, `"'`) != "" {
				name = strings.Trim(value, `"'`)
			}
		}
	}
	var uts unix.Utsname
	if unix.Uname(&uts) == nil {
		name += "（Linux " + unix.ByteSliceToString(uts.Release[:]) + "，" + runtime.GOARCH + "）"
	}
	return name
}

func main() {
	interrupt := make(chan struct{})
	signals := make(chan os.Signal, 1)
	signal.Notify(signals, os.Interrupt)
	go func() {
		<-signals
		close(interrupt)
		<-signals
		os.Exit(130)
	}()
	os.Exit(linuxcli.Run(linuxcli.Env{
		Version: version, Args: os.Args[1:], Stdin: os.Stdin, Stdout: os.Stdout, Stderr: os.Stderr,
		StdinTerminal: linuxcli.IsTerminal(os.Stdin.Fd()), StdoutTerminal: linuxcli.IsTerminal(os.Stdout.Fd()),
		Dial: linuxcli.DialSocket, ReadSecret: linuxcli.ReadSecret, System: system, Interrupt: interrupt,
	}))
}
