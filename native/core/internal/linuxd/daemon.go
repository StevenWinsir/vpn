package linuxd

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"sync"
	"sync/atomic"
	"time"

	"asterlink/core/internal/ipc"
	"asterlink/core/internal/managed"
	"asterlink/core/internal/service"
)

// Core is the in-process Managed Core as the daemon drives it.
type Core interface {
	// Handle answers every session command (internal/service); Close is never used by the daemon,
	// which decides itself when a session ends.
	ipc.Handler
	SignedIn() bool
	// Logout settles and signs out (a held session whose desktop app went away).
	Logout(ctx context.Context)
	// Suspend ends a running segment before sleep (managed.Manager.Suspend).
	Suspend(ctx context.Context)
	// Shutdown is the process-exit path (managed.Manager.Shutdown).
	Shutdown(ctx context.Context)
	// Snapshot is the redacted state (managed.Manager.Snapshot); the unattended worker watches it.
	Snapshot() managed.Snapshot
}

// ManagedCore adapts the Manager and its command service.
type ManagedCore struct {
	Manager *managed.Manager
	service *service.Service
}

func NewManagedCore(m *managed.Manager) *ManagedCore {
	return &ManagedCore{Manager: m, service: service.New(m)}
}

func (c *ManagedCore) Handle(ctx context.Context, r ipc.Request) (any, *ipc.Error) {
	return c.service.Handle(ctx, r)
}
func (c *ManagedCore) Close() {}
func (c *ManagedCore) SignedIn() bool {
	state := c.Manager.Snapshot().State
	return state != managed.StateSignedOut && state != managed.StateReleased
}
func (c *ManagedCore) Logout(ctx context.Context)   { c.Manager.Logout(ctx) }
func (c *ManagedCore) Suspend(ctx context.Context)  { c.Manager.Suspend(ctx) }
func (c *ManagedCore) Shutdown(ctx context.Context) { c.Manager.Shutdown(ctx) }
func (c *ManagedCore) Snapshot() managed.Snapshot   { return c.Manager.Snapshot() }

// Config wires a Daemon. PeerOf and Authorize are the kernel and polkit facts (peer_linux.go);
// tests substitute their own.
type Config struct {
	Build    Build
	Layout   Layout
	DeviceID string
	Info     ipc.BuildInfo
	Core     Core
	PeerOf   func(*net.UnixConn) (Peer, error)
	// Authorize applies D4 (AuthorizePeer with the group and polkit of this machine).
	Authorize func(context.Context, Peer) PeerVerdict
	Log       *Logger
	// Unattended is the D3 store; nil disables remembering (the commands answer remember_required).
	Unattended *Unattended
	// Diagnose answers daemon_diagnose (diagnose_linux.go); nil answers an empty list.
	Diagnose func(context.Context) any
	// MinAutoLife, Retry and Watch tune the unattended worker; zero means the packaged values
	// (MinAutoSessionLife, 15 s doubling to 5 min, 1 s). Tests shrink them.
	MinAutoLife, Retry, RetryMax, Watch time.Duration
}

// Daemon serves the control socket.
type Daemon struct {
	cfg      Config
	sessions *Sessions
	nextID   atomic.Uint64
	stopping atomic.Bool

	mu       sync.Mutex
	listener *net.UnixListener
	conns    map[uint64]*conn
	perUID   map[uint32]int
	wg       sync.WaitGroup

	// The unattended worker (unattended_daemon.go): its context ends at Shutdown.
	auto       autoState
	trackMu    sync.Mutex
	tracked    tracked
	baseCtx    context.Context
	baseCancel context.CancelFunc
}

func New(cfg Config) *Daemon {
	if cfg.Log == nil {
		cfg.Log = NewLogger(io.Discard)
	}
	if cfg.MinAutoLife <= 0 {
		cfg.MinAutoLife = MinAutoSessionLife
	}
	if cfg.Retry <= 0 {
		cfg.Retry = 15 * time.Second
	}
	if cfg.RetryMax <= 0 {
		cfg.RetryMax = 5 * time.Minute
	}
	if cfg.Watch <= 0 {
		cfg.Watch = time.Second
	}
	base, cancel := context.WithCancel(context.Background())
	return &Daemon{cfg: cfg, sessions: NewSessions(), conns: map[uint64]*conn{}, perUID: map[uint32]int{}, baseCtx: base, baseCancel: cancel}
}

// Sessions exposes the ownership state (status and tests).
func (d *Daemon) Sessions() *Sessions { return d.sessions }

type conn struct {
	id     uint64
	c      *net.UnixConn
	peer   Peer
	kind   ClientKind
	ctx    context.Context
	cancel context.CancelFunc
	wmu    sync.Mutex
	slots  chan struct{}
	work   sync.WaitGroup
	// remember: the next successful login of this connection is remembered (daemon_remember on).
	remember atomic.Bool
}

// Serve accepts connections until the listener is closed (Shutdown), then returns nil.
func (d *Daemon) Serve(ln *net.UnixListener) error {
	d.mu.Lock()
	d.listener = ln
	d.mu.Unlock()
	for {
		raw, err := ln.AcceptUnix()
		if err != nil {
			if d.stopping.Load() || errors.Is(err, net.ErrClosed) {
				return nil
			}
			var temporary interface{ Temporary() bool }
			if errors.As(err, &temporary) && temporary.Temporary() {
				time.Sleep(50 * time.Millisecond)
				continue
			}
			return err
		}
		d.wg.Add(1)
		go func() {
			defer d.wg.Done()
			d.serveConn(raw)
		}()
	}
}

// admit counts the connection against the limits; false means refuse it.
func (d *Daemon) admit(c *conn) bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	if d.stopping.Load() || len(d.conns) >= TotalConnections || d.perUID[c.peer.UID] >= PerUIDConnections {
		return false
	}
	d.conns[c.id] = c
	d.perUID[c.peer.UID]++
	return true
}

func (d *Daemon) forget(c *conn) {
	d.mu.Lock()
	defer d.mu.Unlock()
	if _, ok := d.conns[c.id]; !ok {
		return
	}
	delete(d.conns, c.id)
	if d.perUID[c.peer.UID]--; d.perUID[c.peer.UID] <= 0 {
		delete(d.perUID, c.peer.UID)
	}
}

func (d *Daemon) serveConn(raw *net.UnixConn) {
	defer raw.Close()
	peer, err := d.cfg.PeerOf(raw)
	if err != nil {
		d.cfg.Log.Warn("refused a connection: peer credentials unavailable (%v)", err)
		return
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	c := &conn{id: d.nextID.Add(1), c: raw, peer: peer, ctx: ctx, cancel: cancel, slots: make(chan struct{}, PerConnectionInFlight)}
	if !d.admit(c) {
		d.cfg.Log.Warn("refused a connection from uid %d pid %d: connection limit", peer.UID, peer.PID)
		_ = d.reply(c, ipc.Response{ProtocolVersion: ipc.ProtocolVersion, Error: failure(CodeConnectionLimit)})
		return
	}
	defer d.forget(c)
	if !d.handshake(c) {
		return
	}
	d.readLoop(c)
	// The connection is gone: what it was running is cancelled and finishes first, then a session
	// it held is settled and signed out (D5), as on Windows when the GUI's pipe closes.
	cancel()
	c.work.Wait()
	if d.sessions.HeldBy(c.id) && !d.stopping.Load() {
		d.endHeld(c)
	}
}

// handshake admits the caller: first frame daemon_hello (<= 4 KiB), kernel identity and D4,
// installed program and role, equal versions. Anything else is answered once and closed.
func (d *Daemon) handshake(c *conn) bool {
	frame, err := ipc.ReadFrame(c.c, FirstFrameLimit)
	if err != nil {
		d.answerFraming(c, err)
		return false
	}
	decision := Evaluate(frame, d.cfg.Build, d.cfg.DeviceID)
	refuse := func(e *ipc.Error) bool {
		_ = d.reply(c, response(decision.Request, nil, e))
		return false
	}
	if decision.Err != nil {
		return refuse(decision.Err)
	}
	if decision.Request.Command != CmdDaemonHello {
		return refuse(failure(CodeHelloRequired))
	}
	verdict := d.cfg.Authorize(c.ctx, c.peer)
	if !verdict.Allowed {
		d.cfg.Log.Warn("refused uid %d pid %d (%s): %s", c.peer.UID, c.peer.PID, verdict.Code, verdict.Detail)
		return refuse(failure(verdict.Code))
	}
	c.kind = decision.Hello.Client
	if c.peer.UID != 0 && verdict.Kind != c.kind {
		d.cfg.Log.Warn("refused uid %d pid %d: declared %s but runs the %s program", c.peer.UID, c.peer.PID, c.kind, verdict.Kind)
		return refuse(failure(CodePeerRejected))
	}
	if decision.Hello.AppVersion != d.cfg.Build.Version {
		d.cfg.Log.Warn("refused uid %d pid %d: %s %s is not daemon %s", c.peer.UID, c.peer.PID, c.kind, decision.Hello.AppVersion, d.cfg.Build.Version)
		return refuse(failure(CodeVersionMismatch))
	}
	d.cfg.Log.Info("connection %d: uid %d pid %d %s admitted (%s)", c.id, c.peer.UID, c.peer.PID, c.kind, verdict.Via)
	_ = d.reply(c, response(decision.Request, d.status(c), nil))
	return true
}

// HelloResult answers daemon_hello and daemon_status. Nothing in it is secret.
type HelloResult struct {
	Component       string      `json:"component"`
	DaemonVersion   string      `json:"daemon_version"`
	ProtocolVersion int         `json:"protocol_version"`
	Channel         string      `json:"channel"`
	APIBase         string      `json:"api_base"`
	DeviceID        string      `json:"device_id"`
	SessionMode     SessionMode `json:"session_mode"`
	OwnerUID        *uint32     `json:"owner_uid"`
	CallerUID       uint32      `json:"caller_uid"`
	CallerClient    ClientKind  `json:"caller_client"`
	// Unattended is D3 (nil when the daemon has no store).
	Unattended *UnattendedView `json:"unattended"`
	// RememberArmed: this connection's next successful login will be remembered.
	RememberArmed bool `json:"remember_armed"`
}

func (d *Daemon) status(c *conn) HelloResult {
	out := HelloResult{
		Component: "asterlinkd", DaemonVersion: d.cfg.Build.Version, ProtocolVersion: ipc.ProtocolVersion,
		Channel: d.cfg.Build.Channel, APIBase: d.cfg.Build.APIBase, DeviceID: d.cfg.DeviceID, SessionMode: ModeNone,
		CallerUID: c.peer.UID, CallerClient: c.kind,
	}
	if o := d.sessions.Current(d.cfg.Core.SignedIn()); o != nil {
		uid := o.UID
		out.SessionMode, out.OwnerUID = o.Mode, &uid
	}
	if d.cfg.Unattended != nil {
		view := d.cfg.Unattended.view()
		view.LastError, view.AutoLogins = d.auto.snapshot()
		out.Unattended = &view
	}
	out.RememberArmed = c.remember.Load()
	return out
}

func (d *Daemon) readLoop(c *conn) {
	for {
		frame, err := ipc.ReadFrame(c.c, FrameLimit)
		if err != nil {
			d.answerFraming(c, err)
			return
		}
		select {
		case c.slots <- struct{}{}:
		case <-c.ctx.Done():
			return
		}
		c.work.Add(1)
		go func() {
			defer func() { <-c.slots; c.work.Done() }()
			d.dispatch(c, frame)
		}()
	}
}

// answerFraming answers a frame that could not be read once, then the connection closes: the
// stream position can no longer be trusted (6.2). A clean or truncated end is just closed.
func (d *Daemon) answerFraming(c *conn, err error) {
	switch {
	case errors.Is(err, ipc.ErrFrameTooLarge):
		_ = d.reply(c, ipc.Response{ProtocolVersion: ipc.ProtocolVersion, Error: &ipc.Error{Code: ipc.CodePayloadTooLarge, Message: "request frame is too large"}})
	case errors.Is(err, ipc.ErrEmptyFrame):
		_ = d.reply(c, ipc.Response{ProtocolVersion: ipc.ProtocolVersion, Error: &ipc.Error{Code: ipc.CodeInvalidRequest, Message: "empty request frame"}})
	}
}

func (d *Daemon) dispatch(c *conn, frame []byte) {
	decision := Evaluate(frame, d.cfg.Build, d.cfg.DeviceID)
	request := decision.Request
	if decision.Err != nil {
		_ = d.reply(c, response(request, nil, decision.Err))
		return
	}
	if decision.Daemon {
		switch request.Command {
		case CmdDaemonRemember:
			_ = d.reply(c, d.rememberCommand(c, request, *decision.Toggle))
			return
		case CmdDaemonAutoconnect:
			_ = d.reply(c, d.autoconnectCommand(c, request, *decision.Toggle))
			return
		case CmdDaemonDiagnose:
			var facts any = struct{}{}
			if d.cfg.Diagnose != nil {
				facts = d.cfg.Diagnose(c.ctx)
			}
			_ = d.reply(c, response(request, facts, nil))
			return
		}
		if decision.Hello != nil && (decision.Hello.AppVersion != d.cfg.Build.Version || decision.Hello.Client != c.kind) {
			_ = d.reply(c, response(request, nil, failure(CodeVersionMismatch)))
			return
		}
		_ = d.reply(c, response(request, d.status(c), nil))
		return
	}
	switch request.Command {
	case ipc.CmdShutdown:
		// A front end ending its own connection; never the daemon or the session (a held session
		// ends because the connection closes).
		_ = d.reply(c, response(request, struct{}{}, nil))
		_ = c.c.CloseRead()
		return
	case ipc.CmdHello:
	default:
		if code := d.sessions.Access(c.peer.UID, d.cfg.Core.SignedIn()); code != "" {
			_ = d.reply(c, response(request, nil, failure(code)))
			return
		}
	}
	if decision.Mutating {
		_ = d.reply(c, d.mutate(c, request, frame, decision.Login))
		return
	}
	answer, _ := ipc.HandleOne(c.ctx, frame, d.cfg.Info, d.cfg.Core)
	_ = d.reply(c, answer)
}

// mutate runs one mutating command inside the slot and returns its answer. The slot (and the owner
// record) is settled before the caller replies: a front end that sends its next command the moment
// it reads this answer (select_node right after login) must find the slot free.
func (d *Daemon) mutate(c *conn, request ipc.Request, frame []byte, login *loginPayload) ipc.Response {
	ctx, cancel := context.WithCancel(c.ctx)
	defer cancel()
	if !d.sessions.TryBegin(c.id, cancel) {
		return response(request, nil, failure(CodeBusy))
	}
	defer d.sessions.End()
	// The owner may have changed since the first check: check again inside the slot.
	if code := d.sessions.Access(c.peer.UID, d.cfg.Core.SignedIn()); code != "" {
		return response(request, nil, failure(code))
	}
	answer, _ := ipc.HandleOne(ctx, frame, d.cfg.Info, d.cfg.Core)
	d.cfg.Log.Info("connection %d: %s by uid %d: %s", c.id, request.Command, c.peer.UID, outcome(answer))
	switch request.Command {
	case ipc.CmdLogin:
		remember := c.remember.Swap(false)
		if d.cfg.Core.SignedIn() {
			d.sessions.SignedIn(c.peer.UID, c.kind, c.id)
			d.cfg.Log.Info("connection %d: uid %d signed in (%s session)", c.id, c.peer.UID, map[bool]string{true: "held", false: "resident"}[c.kind == ClientGUI])
			d.afterDeliberateLogin(c, login, remember)
		} else {
			d.sessions.SignedOut()
		}
	case ipc.CmdConnect:
		d.rememberLine()
		d.trackState()
	case ipc.CmdDisconnect, ipc.CmdSelectNode:
		d.trackState()
	case ipc.CmdLogout:
		d.sessions.SignedOut()
		d.track(func(t *tracked) { *t = tracked{} })
		d.cfg.Log.Info("connection %d: uid %d signed out", c.id, c.peer.UID)
		d.forgetAccount("signed out")
	}
	return answer
}

// endHeld settles and signs out the session c held, taking the slot from whatever runs.
func (d *Daemon) endHeld(c *conn) {
	ctx, cancel := context.WithTimeout(context.Background(), HeldEndBudget)
	defer cancel()
	got := d.sessions.Begin(ctx, true)
	if got {
		defer d.sessions.End()
	}
	if !d.sessions.Release(c.id) {
		return // a newer login took the session meanwhile
	}
	d.cfg.Log.Info("connection %d closed: settling and signing out its session", c.id)
	d.cfg.Core.Logout(ctx)
}

// Sleep is logind's PrepareForSleep(true), called while the delay inhibitor is held: a running
// segment is ended (tail acknowledged, lease released) before it returns.
func (d *Daemon) Sleep(ctx context.Context) {
	slot, cancel := context.WithTimeout(ctx, time.Second)
	got := d.sessions.Begin(slot, true)
	cancel()
	if got {
		defer d.sessions.End()
	}
	d.cfg.Core.Suspend(ctx)
}

// Shutdown is the SIGTERM path: stop accepting, close every connection (a held session is not
// ended per connection: the Core's own shutdown settles whatever session there is), then
// Core.Shutdown within ctx.
func (d *Daemon) Shutdown(ctx context.Context) {
	d.stopping.Store(true)
	d.baseCancel()
	d.mu.Lock()
	if d.listener != nil {
		_ = d.listener.Close()
	}
	for _, c := range d.conns {
		c.cancel()
		_ = c.c.Close()
	}
	d.mu.Unlock()
	slot, cancel := context.WithTimeout(ctx, time.Second)
	got := d.sessions.Begin(slot, true)
	cancel()
	d.cfg.Core.Shutdown(ctx)
	if got {
		d.sessions.End()
	}
	done := make(chan struct{})
	go func() { d.wg.Wait(); close(done) }()
	select {
	case <-done:
	case <-ctx.Done():
	}
}

// outcome is the stable code a command ended with ("ok" when none): for the journal, which an
// operator reads to learn why a connection failed. Only the code; never the snapshot.
func outcome(r ipc.Response) string {
	if r.Error != nil {
		return r.Error.Code
	}
	var result struct {
		ActionError *ipc.Error `json:"action_error"`
	}
	if json.Unmarshal(r.Result, &result) == nil && result.ActionError != nil {
		return result.ActionError.Code
	}
	return "ok"
}

func response(r ipc.Request, result any, failure *ipc.Error) ipc.Response {
	out := ipc.Response{RequestID: r.RequestID, ProtocolVersion: ipc.ProtocolVersion, Generation: r.Generation}
	if failure != nil {
		out.Error = failure
		return out
	}
	encoded, err := json.Marshal(result)
	if err != nil {
		out.Error = &ipc.Error{Code: ipc.CodeInvalidRequest, Message: "internal encoding error"}
		return out
	}
	out.OK, out.Result = true, encoded
	return out
}

// writeTimeout bounds one reply: a caller that stops reading cannot hold a command's goroutine.
const writeTimeout = 10 * time.Second

func (d *Daemon) reply(c *conn, r ipc.Response) error {
	body, err := json.Marshal(r)
	if err != nil {
		return err
	}
	c.wmu.Lock()
	defer c.wmu.Unlock()
	_ = c.c.SetWriteDeadline(time.Now().Add(writeTimeout))
	if err := ipc.WriteFrame(c.c, body); err != nil {
		return fmt.Errorf("reply to connection %d: %w", c.id, err)
	}
	return nil
}
