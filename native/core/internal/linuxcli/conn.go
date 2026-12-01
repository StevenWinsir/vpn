package linuxcli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"sync"
	"time"

	"asterlink/core/internal/ipc"
)

// Socket is the daemon's control socket (handoff_linux.md 6.2). The command line has no option to
// talk to another one: the daemon decides where a password goes, and only the installed daemon may
// receive it.
const Socket = "/run/asterlink/control.sock"

// Failure is an error with a stable code (the daemon's, the Core's or the command line's own).
type Failure struct{ Code string }

func (f *Failure) Error() string { return f.Code }

func fail(code string) error { return &Failure{Code: code} }

// CodeOf returns the stable code of an error ("" for nil).
func CodeOf(err error) string {
	if err == nil {
		return ""
	}
	var f *Failure
	if errors.As(err, &f) {
		return f.Code
	}
	return "invalid_request"
}

// Conn is one admitted connection to the daemon. Calls may run concurrently (a connect and the
// snapshots that show its progress); each waits for its own answer.
type Conn interface {
	Call(ctx context.Context, command string, payload any, generation uint64) (ipc.Response, error)
	Close() error
}

// Dialer opens a connection; the hello is done by Open.
type Dialer func() (net.Conn, error)

// DialSocket dials the installed daemon. A missing or refusing socket is daemon_unreachable.
func DialSocket() (net.Conn, error) {
	c, err := net.DialTimeout("unix", Socket, 5*time.Second)
	if err != nil {
		return nil, fail("daemon_unreachable")
	}
	return c, nil
}

type socketConn struct {
	c       net.Conn
	wmu     sync.Mutex
	mu      sync.Mutex
	next    uint64
	waiting map[string]chan ipc.Response
	closed  chan struct{}
}

// Status is the daemon_hello / daemon_status answer (linuxd.HelloResult), as far as the command
// line uses it.
type Status struct {
	DaemonVersion string  `json:"daemon_version"`
	APIBase       string  `json:"api_base"`
	Channel       string  `json:"channel"`
	DeviceID      string  `json:"device_id"`
	SessionMode   string  `json:"session_mode"`
	OwnerUID      *uint32 `json:"owner_uid"`
	CallerUID     uint32  `json:"caller_uid"`
	Unattended    *struct {
		Remembered  bool   `json:"remembered"`
		AutoConnect bool   `json:"autoconnect"`
		HasLastNode bool   `json:"has_last_node"`
		Damaged     bool   `json:"damaged"`
		Protection  string `json:"protection"`
		LastError   string `json:"last_error"`
		AutoLogins  int    `json:"auto_logins"`
	} `json:"unattended"`
}

// Open dials and introduces itself as the command line of this version (daemon_hello). Every
// refusal of the daemon (unauthorized, peer_rejected, version_mismatch, ...) comes back as a Failure.
func Open(dial Dialer, version string) (Conn, Status, error) {
	raw, err := dial()
	if err != nil {
		if CodeOf(err) == "invalid_request" {
			err = fail("daemon_unreachable")
		}
		return nil, Status{}, err
	}
	c := &socketConn{c: raw, waiting: map[string]chan ipc.Response{}, closed: make(chan struct{})}
	go c.read()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	var status Status
	answer, err := c.Call(ctx, "daemon_hello", map[string]string{"app_version": version, "client": "cli"}, 0)
	if err == nil {
		err = Decode(answer, &status)
	}
	if err != nil {
		c.Close()
		return nil, Status{}, err
	}
	return c, status, nil
}

func (c *socketConn) read() {
	defer close(c.closed)
	for {
		frame, err := ipc.ReadFrame(c.c, ipc.MaxFrame)
		if err != nil {
			return
		}
		var r ipc.Response
		if json.Unmarshal(frame, &r) != nil {
			return
		}
		c.mu.Lock()
		ch, ok := c.waiting[r.RequestID]
		delete(c.waiting, r.RequestID)
		if !ok && r.RequestID == "" {
			// The daemon answers a frame it could not read once, without an id, then closes.
			for id, waiting := range c.waiting {
				delete(c.waiting, id)
				waiting <- r
			}
		}
		c.mu.Unlock()
		if ok {
			ch <- r
		}
	}
}

func (c *socketConn) Call(ctx context.Context, command string, payload any, generation uint64) (ipc.Response, error) {
	c.mu.Lock()
	c.next++
	id := fmt.Sprintf("cli-%d", c.next)
	ch := make(chan ipc.Response, 1)
	c.waiting[id] = ch
	c.mu.Unlock()
	body := map[string]any{"request_id": id, "protocol_version": ipc.ProtocolVersion, "generation": generation, "command": command}
	if payload != nil {
		body["payload"] = payload
	}
	frame, err := json.Marshal(body)
	if err != nil {
		return ipc.Response{}, fail("invalid_request")
	}
	c.wmu.Lock()
	err = ipc.WriteFrame(c.c, frame)
	c.wmu.Unlock()
	if err != nil {
		return ipc.Response{}, fail("daemon_unreachable")
	}
	select {
	case r := <-ch:
		return r, nil
	case <-c.closed:
		select {
		case r := <-ch:
			return r, nil
		default:
		}
		return ipc.Response{}, fail("daemon_unreachable")
	case <-ctx.Done():
		c.mu.Lock()
		delete(c.waiting, id)
		c.mu.Unlock()
		return ipc.Response{}, fail("busy")
	}
}

func (c *socketConn) Close() error { return c.c.Close() }

// Decode reads a successful answer into out; a refused one becomes its Failure.
func Decode(r ipc.Response, out any) error {
	if !r.OK || r.Error != nil {
		if r.Error != nil && r.Error.Code != "" {
			return fail(r.Error.Code)
		}
		return fail("invalid_request")
	}
	if out == nil {
		return nil
	}
	if err := json.Unmarshal(r.Result, out); err != nil {
		return fail("invalid_request")
	}
	return nil
}
