//go:build linux && !android

package linuxd

import (
	"context"
	"errors"
	"os"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"
)

// Polkit asks org.freedesktop.PolicyKit1 whether a process may perform PolkitAction, without
// interaction (no password prompt): the packaged policy grants it to an active local session only.
// No polkit on the bus means no grant (D4: root and the group still work).
type Polkit struct {
	Log *Logger
}

type polkitSubject struct {
	Kind    string
	Details map[string]dbus.Variant
}

type polkitResult struct {
	IsAuthorized bool
	IsChallenge  bool
	Details      map[string]string
}

func (p *Polkit) Authorized(ctx context.Context, peer Peer) (bool, error) {
	if peer.StartTime == 0 {
		return false, errors.New("no process start time")
	}
	conn, err := dbus.ConnectSystemBus(dbus.WithContext(ctx))
	if err != nil {
		return false, err
	}
	defer conn.Close()
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	subject := polkitSubject{Kind: "unix-process", Details: map[string]dbus.Variant{
		"pid": dbus.MakeVariant(uint32(peer.PID)), "start-time": dbus.MakeVariant(peer.StartTime), "uid": dbus.MakeVariant(int32(peer.UID)),
	}}
	var result polkitResult
	call := conn.Object("org.freedesktop.PolicyKit1", "/org/freedesktop/PolicyKit1/Authority").CallWithContext(ctx,
		"org.freedesktop.PolicyKit1.Authority.CheckAuthorization", 0, subject, PolkitAction, map[string]string{}, uint32(0), "")
	if err := call.Store(&result); err != nil {
		if p.Log != nil {
			p.Log.Info("polkit unavailable for uid %d: %v", peer.UID, err)
		}
		return false, err
	}
	return result.IsAuthorized, nil
}

// Logind names (org.freedesktop.login1).
const (
	logindName      = "org.freedesktop.login1"
	logindPath      = "/org/freedesktop/login1"
	logindInterface = "org.freedesktop.login1.Manager"
)

// SleepWatch holds a delay inhibitor for sleep and, on PrepareForSleep(true), runs onSleep
// before releasing it (handoff_linux.md 5.10): the segment is ended and its tail acknowledged
// while the machine waits. After waking (PrepareForSleep(false)) the inhibitor is taken again;
// nothing reconnects. A machine without logind (most servers in containers) simply has no watch.
type SleepWatch struct {
	Log     *Logger
	OnSleep func(context.Context)
	Budget  time.Duration

	mu   sync.Mutex
	conn *dbus.Conn
	fd   int
	done chan struct{}
}

// Start connects to the system bus and takes the first inhibitor; the watch then runs until Stop.
func (w *SleepWatch) Start() error {
	conn, err := dbus.ConnectSystemBus()
	if err != nil {
		return err
	}
	if err := conn.AddMatchSignal(dbus.WithMatchObjectPath(logindPath), dbus.WithMatchInterface(logindInterface),
		dbus.WithMatchMember("PrepareForSleep"), dbus.WithMatchSender(logindName)); err != nil {
		conn.Close()
		return err
	}
	signals := make(chan *dbus.Signal, 8)
	conn.Signal(signals)
	w.mu.Lock()
	w.conn, w.fd, w.done = conn, -1, make(chan struct{})
	w.mu.Unlock()
	if err := w.inhibit(); err != nil {
		conn.Close()
		return err
	}
	go w.loop(signals)
	return nil
}

// Stop releases the inhibitor and closes the bus connection.
func (w *SleepWatch) Stop() {
	w.mu.Lock()
	conn := w.conn
	w.conn = nil
	w.mu.Unlock()
	w.release()
	if conn != nil {
		conn.Close()
	}
}

func (w *SleepWatch) inhibit() error {
	w.mu.Lock()
	conn := w.conn
	w.mu.Unlock()
	if conn == nil {
		return errors.New("sleep watch stopped")
	}
	var fd dbus.UnixFD
	// who/why are shown by `systemd-inhibit --list`, so they are customer copy.
	if err := conn.Object(logindName, logindPath).Call(logindInterface+".Inhibit", 0,
		"sleep", "AsterLink", "AsterLink 正在安全断开连接", "delay").Store(&fd); err != nil {
		return err
	}
	w.mu.Lock()
	w.fd = int(fd)
	w.mu.Unlock()
	return nil
}

func (w *SleepWatch) release() {
	w.mu.Lock()
	fd := w.fd
	w.fd = -1
	w.mu.Unlock()
	if fd >= 0 {
		_ = os.NewFile(uintptr(fd), "inhibitor").Close()
	}
}

// owner is the unique bus name currently owning logind's name: a PrepareForSleep from anyone
// else is ignored (a match rule is a filter, not an authentication).
func (w *SleepWatch) owner(conn *dbus.Conn) string {
	var name string
	_ = conn.BusObject().Call("org.freedesktop.DBus.GetNameOwner", 0, logindName).Store(&name)
	return name
}

func (w *SleepWatch) loop(signals chan *dbus.Signal) {
	for signal := range signals {
		if signal == nil || signal.Name != logindInterface+".PrepareForSleep" || len(signal.Body) != 1 {
			continue
		}
		start, ok := signal.Body[0].(bool)
		w.mu.Lock()
		conn := w.conn
		w.mu.Unlock()
		if !ok || conn == nil || signal.Sender != w.owner(conn) {
			continue
		}
		if start {
			began := time.Now()
			ctx, cancel := context.WithTimeout(context.Background(), w.Budget)
			w.OnSleep(ctx)
			cancel()
			w.Log.Info("sleep: connection ended in %d ms; releasing the sleep inhibitor", time.Since(began).Milliseconds())
			w.release()
			continue
		}
		if err := w.inhibit(); err != nil {
			w.Log.Warn("after waking: sleep inhibitor not taken again: %v", err)
		} else {
			w.Log.Info("after waking: sleep inhibitor taken again; staying disconnected")
		}
	}
}
