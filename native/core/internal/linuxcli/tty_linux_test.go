//go:build linux && !android

package linuxcli

import (
	"fmt"
	"os"
	"strings"
	"testing"
	"time"

	"golang.org/x/sys/unix"
)

// openPTY returns a pseudo-terminal pair (the terminal side is what a login shell has).
func openPTY(t *testing.T) (master, terminal *os.File) {
	t.Helper()
	fd, err := unix.Open("/dev/ptmx", unix.O_RDWR|unix.O_NOCTTY|unix.O_CLOEXEC, 0)
	if err != nil {
		t.Skipf("no pseudo-terminals here: %v", err)
	}
	// Non-blocking, so the os.File uses the poller and read deadlines work.
	if err := unix.SetNonblock(fd, true); err != nil {
		t.Fatal(err)
	}
	master = os.NewFile(uintptr(fd), "ptmx")
	if err := unix.IoctlSetPointerInt(fd, unix.TIOCSPTLCK, 0); err != nil {
		t.Fatal(err)
	}
	n, err := unix.IoctlGetInt(fd, unix.TIOCGPTN)
	if err != nil {
		t.Fatal(err)
	}
	terminal, err = os.OpenFile(fmt.Sprintf("/dev/pts/%d", n), os.O_RDWR|unix.O_NOCTTY, 0)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { master.Close(); terminal.Close() })
	return master, terminal
}

// The password typed at the prompt is not echoed, and the terminal's settings come back afterwards.
func TestReadSecretDoesNotEcho(t *testing.T) {
	master, terminal := openPTY(t)
	before, err := unix.IoctlGetTermios(int(terminal.Fd()), unix.TCGETS)
	if err != nil || before.Lflag&unix.ECHO == 0 {
		t.Fatalf("a fresh terminal echoes: %v", err)
	}
	type answer struct {
		line string
		err  error
	}
	done := make(chan answer, 1)
	go func() {
		line, err := ReadSecretFrom(terminal, "密码: ")
		done <- answer{line, err}
	}()
	var shown strings.Builder
	buf := make([]byte, 256)
	deadline := time.Now().Add(5 * time.Second)
	for !strings.Contains(shown.String(), "密码: ") && time.Now().Before(deadline) {
		_ = master.SetReadDeadline(time.Now().Add(time.Second))
		n, _ := master.Read(buf)
		shown.Write(buf[:n])
	}
	if _, err := master.WriteString("typed-Secret-1\n"); err != nil {
		t.Fatal(err)
	}
	var got answer
	select {
	case got = <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("no line read")
	}
	_ = master.SetReadDeadline(time.Now().Add(300 * time.Millisecond))
	for {
		n, err := master.Read(buf)
		shown.Write(buf[:n])
		if err != nil || n == 0 {
			break
		}
	}
	if got.err != nil || got.line != "typed-Secret-1" {
		t.Fatalf("read %q, %v", got.line, got.err)
	}
	if strings.Contains(shown.String(), "typed-Secret") {
		t.Fatalf("the password was echoed: %q", shown.String())
	}
	after, _ := unix.IoctlGetTermios(int(terminal.Fd()), unix.TCGETS)
	if after.Lflag != before.Lflag {
		t.Fatalf("terminal flags %#x, want them restored to %#x", after.Lflag, before.Lflag)
	}
	if !IsTerminal(terminal.Fd()) {
		t.Fatal("IsTerminal")
	}
	f, _ := os.CreateTemp(t.TempDir(), "plain")
	if IsTerminal(f.Fd()) {
		t.Fatal("a plain file is a terminal")
	}
	if _, err := ReadSecretFrom(f, "x"); CodeOf(err) != "no_terminal" {
		t.Fatalf("a plain file is no terminal: %v", err)
	}
}
