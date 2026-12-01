//go:build linux && !android

package linuxcli

import (
	"os"
	"os/signal"
	"syscall"

	"golang.org/x/sys/unix"
)

// IsTerminal reports whether fd is a terminal.
func IsTerminal(fd uintptr) bool {
	_, err := unix.IoctlGetTermios(int(fd), unix.TCGETS)
	return err == nil
}

// ReadSecretFrom writes prompt to the terminal tty and reads one line from it with echo switched
// off (canonical mode stays on, so the line editing keys work). The terminal's settings are put back
// afterwards, also when the read is interrupted with Ctrl+C. The password never passes through the
// command's arguments, the environment or standard output.
func ReadSecretFrom(tty *os.File, prompt string) (string, error) {
	fd := int(tty.Fd())
	saved, err := unix.IoctlGetTermios(fd, unix.TCGETS)
	if err != nil {
		return "", fail("no_terminal")
	}
	quiet := *saved
	quiet.Lflag &^= unix.ECHO | unix.ECHOE | unix.ECHOK | unix.ECHONL
	quiet.Lflag |= unix.ICANON | unix.ISIG
	if err := unix.IoctlSetTermios(fd, unix.TCSETS, &quiet); err != nil {
		return "", fail("no_terminal")
	}
	restore := func() { _ = unix.IoctlSetTermios(fd, unix.TCSETS, saved) }
	interrupted := make(chan os.Signal, 1)
	signal.Notify(interrupted, os.Interrupt, syscall.SIGTERM, syscall.SIGHUP)
	stop := make(chan struct{})
	go func() {
		select {
		case <-interrupted:
			restore()
			_, _ = tty.WriteString("\n")
			os.Exit(130)
		case <-stop:
		}
	}()
	defer func() {
		close(stop)
		signal.Stop(interrupted)
		restore()
		_, _ = tty.WriteString("\n")
	}()
	if _, err := tty.WriteString(prompt); err != nil {
		return "", fail("no_terminal")
	}
	line, err := readLine(tty, 4096)
	if err != nil {
		return "", fail("password_required")
	}
	return line, nil
}

// ReadSecret uses the controlling terminal (/dev/tty), so it works also when standard input or
// output is redirected; without one it is no_terminal (use --password-stdin).
func ReadSecret(prompt string) (string, error) {
	tty, err := os.OpenFile("/dev/tty", os.O_RDWR, 0)
	if err != nil {
		return "", fail("no_terminal")
	}
	defer tty.Close()
	return ReadSecretFrom(tty, prompt)
}
