//go:build linux || darwin

package linuxd

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"asterlink/core/internal/ipc"
	"asterlink/core/internal/managed"
	"asterlink/core/internal/network"
	"asterlink/core/internal/testapi"
)

const testPassword = "daemon-test-password"

// fakeEngine forwards nothing; its counters are what the meter reports.
type fakeEngine struct {
	up, down atomic.Int64
	running  atomic.Bool
}

func (e *fakeEngine) Preflight(context.Context) (network.Interface, error) {
	return network.Interface{}, nil
}
func (e *fakeEngine) Start(context.Context, managed.Profile) error { e.running.Store(true); return nil }
func (e *fakeEngine) Verify(context.Context) error                 { return nil }
func (e *fakeEngine) Totals() (int64, int64, error)                { return e.up.Load(), e.down.Load(), nil }
func (e *fakeEngine) Stop() error                                  { e.running.Store(false); return nil }

// world is one daemon over a real Unix socket, with the real Manager and service in front of the
// miniature API. Peer facts come from the queue: the test names who the next connection is.
type world struct {
	t       *testing.T
	api     *testapi.Server
	engine  *fakeEngine
	daemon  *Daemon
	manager *managed.Manager
	sock    string
	build   Build
	peers   chan Peer
	polkit  *stubPolkit
	logs    *syncBuffer
	// offline makes the API look unreachable (connections closed without an answer).
	offline atomic.Bool
	// offlineLogin makes only the login endpoint unreachable.
	offlineLogin atomic.Bool
	layout       Layout
}

type syncBuffer struct {
	mu sync.Mutex
	b  strings.Builder
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.Write(p)
}
func (s *syncBuffer) String() string { s.mu.Lock(); defer s.mu.Unlock(); return s.b.String() }

const testGroup = 977

func newWorld(t *testing.T, opts testapi.Options, configure ...func(*Config)) *world {
	t.Helper()
	opts.Password = testPassword
	opts.Proxy = testapi.Proxy{Server: "192.0.2.10", Port: 8388, Cipher: "aes-256-gcm", Password: "node-secret-1234"}
	if opts.ReportInterval == 0 {
		opts.ReportInterval = 1
	}
	api := testapi.New(opts)
	var w *world
	handler := api.Handler()
	server := httptest.NewServer(http.HandlerFunc(func(rw http.ResponseWriter, r *http.Request) {
		if w != nil && (w.offline.Load() || (w.offlineLogin.Load() && strings.HasSuffix(r.URL.Path, "/login"))) {
			if conn, _, err := rw.(http.Hijacker).Hijack(); err == nil {
				conn.Close()
			}
			return
		}
		handler.ServeHTTP(rw, r)
	}))
	t.Cleanup(server.Close)
	dir, err := os.MkdirTemp("/tmp", "ald") // short: a socket path is limited to about 100 bytes
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	w = &world{t: t, api: api, engine: &fakeEngine{}, peers: make(chan Peer, 16), polkit: &stubPolkit{}, logs: &syncBuffer{}}
	w.build = Build{Version: "1.2.3", APIBase: server.URL + testapi.Path, Channel: "development"}
	w.manager = managed.New(managed.Options{CoreVersion: "1.2.3", Engine: w.engine, BackoffMin: 5 * time.Millisecond,
		BackoffMax: 20 * time.Millisecond, MonitorInterval: 20 * time.Millisecond, SettleTimeout: 3 * time.Second})
	layout := DefaultLayout()
	layout.StateDir, layout.RuntimeDir = filepath.Join(dir, "state"), filepath.Join(dir, "run")
	if err := PrepareDirs(layout); err != nil {
		t.Fatal(err)
	}
	w.sock = layout.Socket()
	w.layout = layout
	ln, err := Listen(w.sock)
	if err != nil {
		t.Fatal(err)
	}
	cfg := Config{
		Build: w.build, Layout: layout, DeviceID: testDevice, Info: ipc.BuildInfo{CoreVersion: "1.2.3"},
		Core: NewManagedCore(w.manager), Log: NewLogger(w.logs),
		PeerOf: func(*net.UnixConn) (Peer, error) {
			select {
			case p := <-w.peers:
				return p, nil
			case <-time.After(5 * time.Second):
				return Peer{}, errors.New("test named no peer")
			}
		},
		Authorize: func(ctx context.Context, p Peer) PeerVerdict {
			return AuthorizePeer(ctx, p, layout, testGroup, true, w.polkit)
		},
	}
	for _, change := range configure {
		change(&cfg)
	}
	w.daemon = New(cfg)
	served := make(chan error, 1)
	go func() { served <- w.daemon.Serve(ln) }()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		w.daemon.Shutdown(ctx)
		if err := <-served; err != nil {
			t.Errorf("serve: %v", err)
		}
		// Never a password, a token or node material in the journal (6.7).
		for _, secret := range []string{testPassword, "node-secret-1234", "192.0.2.10", testapi.Email, "T000"} {
			if strings.Contains(w.logs.String(), secret) {
				t.Errorf("journal leaked %q:\n%s", secret, w.logs.String())
			}
		}
	})
	return w
}

var (
	userCLI   = Peer{PID: 4001, UID: 1000, GID: testGroup, Exe: CLIPath}
	userGUI   = Peer{PID: 4002, UID: 1000, GID: testGroup, Exe: GUIPath}
	otherUser = Peer{PID: 4003, UID: 1001, GID: testGroup, Exe: CLIPath}
	rootPeer  = Peer{PID: 1, UID: 0, Exe: "/usr/bin/python3"}
)

// client speaks the framed protocol; replies are routed by request_id (the daemon may answer a
// read_snapshot before a connect that started earlier).
type client struct {
	t       *testing.T
	c       net.Conn
	mu      sync.Mutex
	next    int
	waiting map[string]chan ipc.Response
	closed  chan struct{}
	orphans []ipc.Response
}

func (w *world) dial(p Peer) *client {
	w.t.Helper()
	w.peers <- p
	c, err := net.Dial("unix", w.sock)
	if err != nil {
		w.t.Fatal(err)
	}
	cl := &client{t: w.t, c: c, waiting: map[string]chan ipc.Response{}, closed: make(chan struct{})}
	w.t.Cleanup(func() { c.Close() })
	go cl.read()
	return cl
}

func (c *client) read() {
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
		if !ok {
			c.orphans = append(c.orphans, r)
		}
		c.mu.Unlock()
		if ok {
			ch <- r
		}
	}
}

func (c *client) raw(body []byte) {
	if err := ipc.WriteFrame(c.c, body); err != nil {
		c.t.Fatal(err)
	}
}

func (c *client) send(command string, gen uint64, payload any) <-chan ipc.Response {
	c.mu.Lock()
	c.next++
	id := fmt.Sprintf("q%d", c.next)
	ch := make(chan ipc.Response, 1)
	c.waiting[id] = ch
	c.mu.Unlock()
	body := map[string]any{"request_id": id, "protocol_version": 1, "generation": gen, "command": command}
	if payload != nil {
		body["payload"] = payload
	}
	raw, _ := json.Marshal(body)
	c.raw(raw)
	return ch
}

func (c *client) call(command string, gen uint64, payload any) ipc.Response {
	c.t.Helper()
	select {
	case r := <-c.send(command, gen, payload):
		return r
	case <-time.After(30 * time.Second):
		c.t.Fatalf("%s: no reply", command)
	}
	return ipc.Response{}
}

// lastFrame waits for an unsolicited reply (one to an unreadable frame) and the close after it.
func (c *client) lastFrame() ipc.Response {
	c.t.Helper()
	select {
	case <-c.closed:
	case <-time.After(10 * time.Second):
		c.t.Fatal("connection not closed")
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.orphans) == 0 {
		c.t.Fatal("closed without an answer")
	}
	return c.orphans[len(c.orphans)-1]
}

func (c *client) hello(version string, kind ClientKind) ipc.Response {
	return c.call(CmdDaemonHello, 0, Hello{AppVersion: version, Client: kind})
}

type snapshot struct {
	managed.Snapshot
	ActionError *ipc.Error `json:"action_error"`
}

func decode(t *testing.T, r ipc.Response) snapshot {
	t.Helper()
	if !r.OK {
		t.Fatalf("refused: %+v", r.Error)
	}
	var s snapshot
	if err := json.Unmarshal(r.Result, &s); err != nil {
		t.Fatal(err)
	}
	return s
}

func code(r ipc.Response) string {
	if r.Error == nil {
		return ""
	}
	return r.Error.Code
}

func (w *world) admitted(p Peer, kind ClientKind) *client {
	w.t.Helper()
	c := w.dial(p)
	if r := c.hello("1.2.3", kind); !r.OK {
		w.t.Fatalf("hello refused: %+v", r.Error)
	}
	return c
}

func (w *world) signIn(c *client) snapshot {
	w.t.Helper()
	s := decode(w.t, c.call("login", 0, map[string]string{"email": testapi.Email, "password": testPassword, "api_base": w.build.APIBase,
		"channel": w.build.Channel, "device_id": testDevice, "app_version": "1.2.3"}))
	if s.ActionError != nil || s.State != managed.StateReady {
		w.t.Fatalf("login: %s %+v", s.State, s.ActionError)
	}
	return s
}

func (w *world) waitFor(what string, condition func() bool) {
	w.t.Helper()
	deadline := time.Now().Add(20 * time.Second)
	for time.Now().Before(deadline) {
		if condition() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	w.t.Fatalf("timed out waiting for %s", what)
}

// selectAndConnect picks line A and connects; it returns the connect reply.
func (w *world) selectLine(c *client) snapshot {
	w.t.Helper()
	w.waitFor("catalog", func() bool { return w.manager.Snapshot().CatalogRevision != "" })
	snap := w.manager.Snapshot()
	s := decode(w.t, c.call("select_node", snap.Generation, map[string]string{"node_id": testapi.NodeA, "catalog_revision": snap.CatalogRevision}))
	if s.ActionError != nil || !s.ConfigReady {
		w.t.Fatalf("select: %+v", s.ActionError)
	}
	return s
}

func (w *world) connect(c *client) snapshot {
	w.t.Helper()
	s := decode(w.t, c.call("connect", w.manager.Generation(), nil))
	if s.ActionError != nil || s.State != managed.StateConnected {
		w.t.Fatalf("connect: %s %+v", s.State, s.ActionError)
	}
	return s
}

// L3-01 over the socket: every refusal reaches the caller with its code, and the ones that make
// the stream untrustworthy close it after one answer.
func TestDaemonRefusalsOverTheSocket(t *testing.T) {
	w := newWorld(t, testapi.Options{})

	t.Run("first frame is not daemon_hello", func(t *testing.T) {
		c := w.dial(userCLI)
		if r := c.call("read_snapshot", 0, nil); code(r) != CodeHelloRequired {
			t.Fatalf("%+v", r)
		}
	})
	t.Run("first frame over 4 KiB", func(t *testing.T) {
		c := w.dial(userCLI)
		c.raw([]byte(`{"request_id":"big","protocol_version":1,"generation":0,"command":"daemon_hello","payload":{"app_version":"1.2.3","client":"cli","pad":"` + strings.Repeat("a", 4<<10) + `"}}`))
		if r := c.lastFrame(); code(r) != ipc.CodePayloadTooLarge {
			t.Fatalf("%+v", r)
		}
	})
	t.Run("program not installed", func(t *testing.T) {
		c := w.dial(Peer{PID: 9, UID: 1000, GID: testGroup, Exe: "/home/u/asterlink"})
		if r := c.hello("1.2.3", ClientCLI); code(r) != CodePeerRejected {
			t.Fatalf("%+v", r)
		}
	})
	t.Run("user neither in the group nor in a desktop session", func(t *testing.T) {
		c := w.dial(Peer{PID: 9, UID: 1005, GID: 1005, Exe: CLIPath})
		if r := c.hello("1.2.3", ClientCLI); code(r) != CodeUnauthorized {
			t.Fatalf("%+v", r)
		}
	})
	t.Run("the command line claiming to be the desktop app", func(t *testing.T) {
		c := w.dial(userCLI)
		if r := c.hello("1.2.3", ClientGUI); code(r) != CodePeerRejected {
			t.Fatalf("%+v", r)
		}
	})
	t.Run("front end of another version", func(t *testing.T) {
		c := w.dial(userGUI)
		if r := c.hello("1.2.2", ClientGUI); code(r) != CodeVersionMismatch {
			t.Fatalf("%+v", r)
		}
	})
	t.Run("login target, device and version are pinned", func(t *testing.T) {
		c := w.admitted(userCLI, ClientCLI)
		base := map[string]string{"email": testapi.Email, "password": testPassword, "api_base": w.build.APIBase, "channel": w.build.Channel,
			"device_id": testDevice, "app_version": "1.2.3"}
		for field, value := range map[string]string{"api_base": "http://127.0.0.1:1/api/v1/client", "device_id": otherUUID, "app_version": "1.2.4"} {
			payload := map[string]string{}
			for k, v := range base {
				payload[k] = v
			}
			payload[field] = value
			want := map[string]string{"api_base": CodeLoginTargetMismatch, "device_id": CodeDeviceMismatch, "app_version": CodeVersionMismatch}[field]
			if r := c.call("login", 0, payload); code(r) != want {
				t.Fatalf("%s: %+v", field, r)
			}
		}
		if w.api.State().Logins != 0 {
			t.Fatal("a refused login reached the API")
		}
	})
	t.Run("later frame over 16 KiB", func(t *testing.T) {
		c := w.admitted(userCLI, ClientCLI)
		header := make([]byte, 4)
		binary.BigEndian.PutUint32(header, FrameLimit+1)
		if _, err := c.c.Write(header); err != nil {
			t.Fatal(err)
		}
		if r := c.lastFrame(); code(r) != ipc.CodePayloadTooLarge {
			t.Fatalf("%+v", r)
		}
	})
	t.Run("connection limit per user", func(t *testing.T) {
		var open []*client
		for range PerUIDConnections {
			open = append(open, w.admitted(Peer{PID: 7, UID: 1010, GID: testGroup, Exe: CLIPath}, ClientCLI))
		}
		extra := w.dial(Peer{PID: 7, UID: 1010, GID: testGroup, Exe: CLIPath})
		if r := extra.lastFrame(); code(r) != CodeConnectionLimit {
			t.Fatalf("%+v", r)
		}
		for _, c := range open {
			c.c.Close()
		}
	})
}

// D5 and 6.4: another user sees owner_busy; root may act; one mutating command at a time.
func TestOwnerBusyAndBusy(t *testing.T) {
	w := newWorld(t, testapi.Options{AdmitDelay: 2 * time.Second})
	owner := w.admitted(userCLI, ClientCLI)
	w.signIn(owner)
	w.selectLine(owner)

	other := w.admitted(otherUser, ClientCLI)
	for _, command := range []string{"read_snapshot", "connect", "logout", "disconnect"} {
		if r := other.call(command, w.manager.Generation(), nil); code(r) != CodeOwnerBusy {
			t.Fatalf("%s by another user: %+v", command, r)
		}
	}
	var status HelloResult
	r := other.call(CmdDaemonStatus, 0, nil)
	if !r.OK || json.Unmarshal(r.Result, &status) != nil || status.SessionMode != ModeResident || status.OwnerUID == nil || *status.OwnerUID != 1000 {
		t.Fatalf("status for another user: %+v %s", r.Error, r.Result)
	}
	root := w.admitted(rootPeer, ClientCLI)
	if s := decode(t, root.call("read_snapshot", 0, nil)); s.User == nil {
		t.Fatal("root cannot read the session")
	}

	pending := owner.send("connect", w.manager.Generation(), nil)
	w.waitFor("connect in flight", func() bool { return w.manager.Snapshot().State != managed.StateReady })
	if r := root.call("disconnect", 0, nil); code(r) != CodeBusy {
		t.Fatalf("second mutating command while connecting: %+v", r)
	}
	if r := owner.call("refresh_catalog", w.manager.Generation(), nil); code(r) != CodeBusy {
		t.Fatalf("same connection, second mutating command: %+v", r)
	}
	if s := decode(t, <-pending); s.State != managed.StateConnected {
		t.Fatalf("connect: %s %+v", s.State, s.ActionError)
	}
}

// L3-03: a long connect does not hold read_snapshot, on the same connection or another one.
func TestSnapshotIsNotBlockedByAConnect(t *testing.T) {
	const admit = 4 * time.Second
	w := newWorld(t, testapi.Options{AdmitDelay: admit})
	cli := w.admitted(userCLI, ClientCLI)
	w.signIn(cli)
	w.selectLine(cli)
	watcher := w.admitted(userGUI, ClientGUI)

	began := time.Now()
	pending := cli.send("connect", w.manager.Generation(), nil)
	var worst time.Duration
	polls := 0
	for done := false; !done; {
		select {
		case r := <-pending:
			if s := decode(t, r); s.State != managed.StateConnected {
				t.Fatalf("connect: %s %+v", s.State, s.ActionError)
			}
			done = true
		default:
			for _, c := range []*client{cli, watcher} {
				start := time.Now()
				s := decode(t, c.call("read_snapshot", 0, nil))
				worst = max(worst, time.Since(start))
				polls++
				if s.State == managed.StateConnected {
					continue
				}
			}
			time.Sleep(50 * time.Millisecond)
		}
	}
	if took := time.Since(began); took < admit {
		t.Fatalf("connect finished in %v, before the admission delay", took)
	}
	if worst > 500*time.Millisecond || polls < 20 {
		t.Fatalf("read_snapshot waited %v at worst over %d polls during a %v connect", worst, polls, admit)
	}
	t.Logf("%d snapshots during a %v connect, slowest %v", polls, admit, worst)
}

// L3-04: the desktop app's session ends (settled, lease released, signed out) when its connection
// closes; a command-line session does not, and a desktop app attached to it leaves it alone.
func TestHeldSessionEndsWithItsConnection(t *testing.T) {
	t.Run("held", func(t *testing.T) {
		w := newWorld(t, testapi.Options{})
		gui := w.admitted(userGUI, ClientGUI)
		w.signIn(gui)
		w.selectLine(gui)
		w.connect(gui)
		w.engine.up.Store(5 << 20)
		w.engine.down.Store(9 << 20)
		gui.c.Close()
		w.waitFor("sign-out after the app went away", func() bool { return w.api.State().Logouts == 1 })
		state := w.api.State()
		if state.UploadBytes != 5<<20 || state.DownloadBytes != 9<<20 || state.ActiveLeases != 0 || len(state.Releases) != 1 {
			t.Fatalf("tail not settled before sign-out: %+v", state)
		}
		if !state.Releases[0].At.Before(state.LastLogoutAt) && !state.Releases[0].At.Equal(state.LastLogoutAt) {
			t.Fatalf("signed out before releasing: %+v", state)
		}
		if s := w.manager.Snapshot(); s.State != managed.StateSignedOut || w.engine.running.Load() {
			t.Fatalf("after the app closed: %s, engine running %v", s.State, w.engine.running.Load())
		}
		if w.daemon.Sessions().Current(true) != nil {
			t.Fatal("owner kept after the held session ended")
		}
	})
	t.Run("resident", func(t *testing.T) {
		w := newWorld(t, testapi.Options{})
		cli := w.admitted(userCLI, ClientCLI)
		w.signIn(cli)
		w.selectLine(cli)
		w.connect(cli)
		cli.c.Close()
		attached := w.admitted(userGUI, ClientGUI)
		if s := decode(t, attached.call("read_snapshot", 0, nil)); s.State != managed.StateConnected {
			t.Fatalf("resident session after the command line left: %s", s.State)
		}
		attached.c.Close()
		time.Sleep(300 * time.Millisecond)
		again := w.admitted(userCLI, ClientCLI)
		var status HelloResult
		r := again.call(CmdDaemonStatus, 0, nil)
		if json.Unmarshal(r.Result, &status) != nil || status.SessionMode != ModeResident {
			t.Fatalf("status: %s", r.Result)
		}
		if s := w.manager.Snapshot(); s.State != managed.StateConnected || w.api.State().Logouts != 0 {
			t.Fatalf("resident session ended by a closing connection: %s, logouts %d", s.State, w.api.State().Logouts)
		}
		// An explicit logout ends it and frees it for another user.
		if s := decode(t, again.call("logout", 0, nil)); s.State != managed.StateSignedOut {
			t.Fatalf("logout: %s", s.State)
		}
		if code(w.admitted(otherUser, ClientCLI).call("read_snapshot", 0, nil)) != "" {
			t.Fatal("still owner_busy after logout")
		}
	})
}

// L3-05 (logic): the sleep path returns only after the tail is acknowledged and the lease released
// as "lifecycle"; the session stays signed in and disconnected. The logind side is tested under
// real systemd (scripts/test-native-linux.py --suite systemd).
func TestSleepEndsTheConnectionBeforeReturning(t *testing.T) {
	w := newWorld(t, testapi.Options{})
	cli := w.admitted(userCLI, ClientCLI)
	w.signIn(cli)
	w.selectLine(cli)
	w.connect(cli)
	w.engine.down.Store(3 << 20)
	ctx, cancel := context.WithTimeout(context.Background(), SleepBudget)
	defer cancel()
	began := time.Now()
	w.daemon.Sleep(ctx)
	state := w.api.State()
	if state.DownloadBytes != 3<<20 || len(state.Releases) != 1 || state.Releases[0].Reason != "lifecycle" {
		t.Fatalf("after sleep returned: %+v", state)
	}
	s := w.manager.Snapshot()
	if s.State != managed.StateReady || s.LastError == nil || s.LastError.Code != "lifecycle_reconfirmation_required" {
		t.Fatalf("after sleep: %s %+v", s.State, s.LastError)
	}
	t.Logf("sleep path took %v", time.Since(began))
}

// The SIGTERM path settles, releases and signs out within its budget.
func TestShutdownSettlesTheSession(t *testing.T) {
	w := newWorld(t, testapi.Options{})
	gui := w.admitted(userGUI, ClientGUI)
	w.signIn(gui)
	w.selectLine(gui)
	w.connect(gui)
	w.engine.up.Store(1 << 20)
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Second)
	defer cancel()
	w.daemon.Shutdown(ctx)
	state := w.api.State()
	if state.UploadBytes != 1<<20 || state.ActiveLeases != 0 || state.Logouts != 1 {
		t.Fatalf("after shutdown: %+v", state)
	}
	select {
	case <-gui.closed:
	case <-time.After(5 * time.Second):
		t.Fatal("connections stay open after shutdown")
	}
}

func TestListenRefusesALiveSocketAndReplacesAStaleOne(t *testing.T) {
	dir, err := os.MkdirTemp("/tmp", "ald")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	path := filepath.Join(dir, "control.sock")
	first, err := Listen(path)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := Listen(path); err == nil || !strings.Contains(err.Error(), "another daemon") {
		t.Fatalf("second daemon allowed: %v", err)
	}
	info, _ := os.Stat(path)
	if info.Mode().Perm() != 0o666 {
		t.Fatalf("socket mode %v", info.Mode().Perm())
	}
	// A crashed daemon leaves its socket file behind.
	first.SetUnlinkOnClose(false)
	first.Close()
	second, err := Listen(path)
	if err != nil {
		t.Fatalf("stale socket not replaced: %v", err)
	}
	second.Close()
	if err := os.WriteFile(path, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := Listen(path); err == nil {
		t.Fatal("a regular file was replaced")
	}
}

// A front end sends its next mutating command the moment it reads an answer: the slot must already
// be free then (the first Linux CI run found select_node answered busy right after login).
func TestNextCommandRightAfterAnAnswerIsNotBusy(t *testing.T) {
	w := newWorld(t, testapi.Options{})
	c := w.admitted(userCLI, ClientCLI)
	w.signIn(c)
	w.waitFor("catalog", func() bool { return w.manager.Snapshot().CatalogRevision != "" })
	for i := range 100 {
		command := []string{"disconnect", "refresh_catalog"}[i%2]
		if r := c.call(command, w.manager.Generation(), nil); code(r) == CodeBusy {
			t.Fatalf("round %d: %s answered busy right after the previous answer", i, command)
		}
	}
}
