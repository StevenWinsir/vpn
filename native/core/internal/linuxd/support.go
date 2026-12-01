package linuxd

import (
	"crypto/rand"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
)

// Logger writes journald lines: a syslog priority prefix (systemd reads it, SyslogLevelPrefix)
// and a fixed English sentence. Callers pass uids, pids, codes and counts only: never an e-mail
// address, a password, a token or anything from a node profile (handoff_linux.md 6.7).
type Logger struct {
	mu sync.Mutex
	w  io.Writer
}

func NewLogger(w io.Writer) *Logger { return &Logger{w: w} }

func (l *Logger) line(priority int, format string, args ...any) {
	l.mu.Lock()
	defer l.mu.Unlock()
	fmt.Fprintf(l.w, "<%d>%s\n", priority, fmt.Sprintf(format, args...))
}

func (l *Logger) Info(format string, args ...any)  { l.line(6, format, args...) }
func (l *Logger) Warn(format string, args ...any)  { l.line(4, format, args...) }
func (l *Logger) Error(format string, args ...any) { l.line(3, format, args...) }

var uuidPattern = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

// ErrDeviceIDDamaged: the machine's device id exists but is not a UUID. The daemon refuses to start
// rather than mint a new one, which would make this machine count as another device (6.3).
var ErrDeviceIDDamaged = errors.New("device id file is damaged")

// DeviceID returns the machine-level device id (handoff_linux.md 6.3, 6.6): read from path, or,
// on the first start of a fresh installation, created there (root 0644, written atomically). The
// command line and the desktop app read it from daemon_hello, so one machine is one device.
func DeviceID(path string) (string, error) {
	data, err := os.ReadFile(path)
	if err == nil {
		id := strings.TrimSpace(string(data))
		if !uuidPattern.MatchString(id) {
			return "", ErrDeviceIDDamaged
		}
		return id, nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return "", err
	}
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	id := fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
	if err := writeAtomic(path, []byte(id+"\n"), 0o644); err != nil {
		return "", err
	}
	return id, nil
}

func writeAtomic(path string, data []byte, mode os.FileMode) error {
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	name := tmp.Name()
	defer os.Remove(name)
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Chmod(mode); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(name, path)
}

// PrepareDirs creates the state directories with their packaged modes (6.6) and empties the
// Core's private working directory (a previous run's engine home is never reused).
func PrepareDirs(l Layout) error {
	for _, dir := range []struct {
		path string
		mode os.FileMode
	}{{l.StateDir, 0o755}, {l.RuntimeDir, 0o755}} {
		if err := os.MkdirAll(dir.path, dir.mode); err != nil {
			return err
		}
		if err := os.Chmod(dir.path, dir.mode); err != nil {
			return err
		}
	}
	if err := os.RemoveAll(l.CoreDir()); err != nil {
		return err
	}
	return os.Mkdir(l.CoreDir(), 0o700)
}

// Listen binds the control socket (6.2). A file already at the path is replaced only when nothing
// answers on it: if another daemon is listening there, starting is refused. The socket is 0666;
// who may do what is decided per connection from kernel credentials, not by file permissions.
func Listen(path string) (*net.UnixListener, error) {
	if info, err := os.Lstat(path); err == nil {
		if info.Mode()&os.ModeSocket == 0 {
			return nil, fmt.Errorf("%s exists and is not a socket", path)
		}
		if probe, err := net.Dial("unix", path); err == nil {
			probe.Close()
			return nil, fmt.Errorf("another daemon is listening on %s", path)
		}
		if err := os.Remove(path); err != nil {
			return nil, err
		}
	}
	ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: path, Net: "unix"})
	if err != nil {
		return nil, err
	}
	ln.SetUnlinkOnClose(true)
	if err := os.Chmod(path, 0o666); err != nil {
		ln.Close()
		return nil, err
	}
	return ln, nil
}

// Notify sends one sd_notify state ("READY=1", "STOPPING=1") to the service manager. Without
// $NOTIFY_SOCKET (not started by systemd) it does nothing. Pure Go: no CGO, no libsystemd.
func Notify(state string) error {
	socket := os.Getenv("NOTIFY_SOCKET")
	if socket == "" {
		return nil
	}
	if strings.HasPrefix(socket, "@") {
		socket = "\x00" + socket[1:]
	} else if !strings.HasPrefix(socket, "/") {
		return fmt.Errorf("unsupported NOTIFY_SOCKET")
	}
	c, err := net.DialUnix("unixgram", nil, &net.UnixAddr{Name: socket, Net: "unixgram"})
	if err != nil {
		return err
	}
	defer c.Close()
	_, err = c.Write([]byte(state))
	return err
}
