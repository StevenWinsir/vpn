package linuxd

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"asterlink/core/internal/ipc"
	"asterlink/core/internal/managed"
)

// The daemon side of D3 (handoff_linux.md 4, 6.3, 7): the daemon_remember and daemon_autoconnect
// commands, and the unattended worker. The worker does two things, both as the remembered user's
// resident session (D5) and both inside the mutating slot, like any command:
//
//   - when the daemon starts with "connect at start" on, it signs in and connects the last line;
//   - when the remembered user's resident session ends because the server expired it
//     (native_session_expired / native_session_required), it signs in again ONCE and, if the
//     session was connected, connects the same line again. "Once" is the Windows rule: the
//     automatic sign-in is not repeated when its own session ends within MinAutoSessionLife; a
//     deliberate login re-arms it. A refused password is never retried and is forgotten.
//
// Only an unreachable or temporarily failing server is retried, with a growing pause, because the
// password was never judged. Every other refusal (an ended plan, a device limit) stops the worker
// and is shown by status as unattended.last_error.

// autoState is what the worker knows about the sessions it opened.
type autoState struct {
	mu sync.Mutex
	// deliberate: the current (or last) session came from a person's login, so an expiry may be
	// answered with an automatic sign-in whatever its age.
	deliberate bool
	autoAt     time.Time
	logins     int
	lastError  string
}

func (a *autoState) snapshot() (string, int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.lastError, a.logins
}

func (a *autoState) setError(code string) {
	a.mu.Lock()
	a.lastError = code
	a.mu.Unlock()
}

func (a *autoState) deliberateLogin() {
	a.mu.Lock()
	a.deliberate, a.lastError = true, ""
	a.mu.Unlock()
}

func (a *autoState) automaticLogin(now time.Time) {
	a.mu.Lock()
	a.deliberate, a.autoAt, a.lastError = false, now, ""
	a.logins++
	a.mu.Unlock()
}

// allowed: an expiry may be answered with an automatic sign-in.
func (a *autoState) allowed(now time.Time, minLife time.Duration) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.deliberate || now.Sub(a.autoAt) >= minLife
}

// tracked is the session the worker watches: recorded when a login or connect succeeds (a session
// that is signed in and ended between two samples of the worker is not missed) and refreshed by
// every sample. gen is the Core's generation right after the login: a snapshot taken before that
// login (still showing the previous session's end) has a lower one and is not mistaken for its end.
type tracked struct {
	in, up   bool
	gen      uint64
	selected string
	owner    *Owner
}

func (d *Daemon) track(change func(*tracked)) {
	d.trackMu.Lock()
	change(&d.tracked)
	d.trackMu.Unlock()
}

// trackLogin records a session that was just signed in (by a person or by the worker).
func (d *Daemon) trackLogin() {
	gen := d.cfg.Core.Snapshot().Generation
	owner := d.sessions.Current(d.cfg.Core.SignedIn())
	d.track(func(t *tracked) { *t = tracked{in: true, gen: gen, owner: owner} })
}

// trackState records whether the session is connected and on which line.
func (d *Daemon) trackState() {
	snap := d.cfg.Core.Snapshot()
	d.track(func(t *tracked) {
		if !t.in || snap.Generation < t.gen {
			return
		}
		t.up = snap.State == managed.StateConnected || snap.State == managed.StateConnecting || snap.State == managed.StatePreparing
		if snap.SelectedNodeID != "" {
			t.selected = snap.SelectedNodeID
		}
	})
}

// transientCodes are failures that say nothing about the password or the plan: the server or the
// network was not available. Only these are retried.
var transientCodes = map[string]bool{
	"network_unreachable": true, "auth_unavailable": true, "client_service_unavailable": true, "rate_limited": true,
	"bad_response": true, "tls_failure": true, "no_network": true, "node_catalog_disabled": true, "tunnel_failed": true,
	"grant_timeout": true, "agent_unavailable": true, "group_full": true, "group_unavailable": true,
	"client_config_unavailable": true, "busy": true,
}

func (d *Daemon) unattendedUnavailable(request ipc.Request) ipc.Response {
	return response(request, nil, &ipc.Error{Code: ipc.CodeNotImplemented, Message: "unattended operation is not available"})
}

// rememberCommand: on arms remembering this connection's next successful login (command line
// only); off forgets the remembered account.
func (d *Daemon) rememberCommand(c *conn, request ipc.Request, on bool) ipc.Response {
	if d.cfg.Unattended == nil {
		return d.unattendedUnavailable(request)
	}
	if c.kind != ClientCLI {
		return response(request, nil, &ipc.Error{Code: ipc.CodeInvalidRequest, Message: "remembering an account is a command-line setting"})
	}
	if code := d.sessions.Access(c.peer.UID, d.cfg.Core.SignedIn()); code != "" {
		return response(request, nil, failure(code))
	}
	if on {
		c.remember.Store(true)
		return response(request, d.status(c), nil)
	}
	_, cancel := context.WithCancel(c.ctx)
	defer cancel()
	if !d.sessions.TryBegin(c.id, cancel) {
		return response(request, nil, failure(CodeBusy))
	}
	defer d.sessions.End()
	c.remember.Store(false)
	d.forgetAccount(fmt.Sprintf("forgotten by uid %d", c.peer.UID))
	return response(request, d.status(c), nil)
}

// autoconnectCommand switches "connect the last line at start" (needs a remembered account).
func (d *Daemon) autoconnectCommand(c *conn, request ipc.Request, on bool) ipc.Response {
	if d.cfg.Unattended == nil {
		return d.unattendedUnavailable(request)
	}
	if code := d.sessions.Access(c.peer.UID, d.cfg.Core.SignedIn()); code != "" {
		return response(request, nil, failure(code))
	}
	_, cancel := context.WithCancel(c.ctx)
	defer cancel()
	if !d.sessions.TryBegin(c.id, cancel) {
		return response(request, nil, failure(CodeBusy))
	}
	defer d.sessions.End()
	selected := ""
	if snap := d.cfg.Core.Snapshot(); snap.State == managed.StateConnected || snap.State == managed.StateReady {
		selected = snap.SelectedNodeID
	}
	found, err := d.cfg.Unattended.Update(func(r *Remembered) {
		r.AutoConnect = on
		if on && selected != "" && r.LastNode == "" {
			r.LastNode = selected
		}
	})
	switch {
	case errors.Is(err, ErrUnattendedDamaged):
		return response(request, nil, failure(CodeUnattendedDamaged))
	case err != nil:
		d.cfg.Log.Warn("could not change connect at start: %v", err)
		return response(request, nil, &ipc.Error{Code: ipc.CodeInvalidRequest, Message: "the setting could not be saved"})
	case !found:
		return response(request, nil, failure(CodeRememberRequired))
	}
	d.cfg.Log.Info("connect at start %s by uid %d", map[bool]string{true: "on", false: "off"}[on], c.peer.UID)
	return response(request, d.status(c), nil)
}

// afterDeliberateLogin runs inside the slot after a person's successful login: with remember armed
// the accepted credentials are saved (a newer remember of the same account keeps its connect-at-start
// setting and last line); without it, a remembered account is forgotten, so an expiry can never sign
// the machine back in to an account somebody replaced.
func (d *Daemon) afterDeliberateLogin(c *conn, login *loginPayload, remember bool) {
	d.auto.deliberateLogin()
	d.trackLogin()
	store := d.cfg.Unattended
	if store == nil {
		return
	}
	if !remember || login == nil {
		d.forgetAccount("signed in without remembering")
		return
	}
	r := Remembered{OwnerUID: c.peer.UID, Email: strings.TrimSpace(login.Email), Password: login.Password}
	if prev, err := store.Load(); err == nil && prev != nil && prev.OwnerUID == r.OwnerUID && strings.EqualFold(prev.Email, r.Email) {
		r.AutoConnect, r.LastNode = prev.AutoConnect, prev.LastNode
	}
	if err := store.Save(r); err != nil {
		d.cfg.Log.Warn("connection %d: the account could not be remembered: %v", c.id, err)
		_ = store.Clear()
		return
	}
	d.cfg.Log.Info("connection %d: uid %d asked to remember the account (%s)", c.id, c.peer.UID, store.sealer().Kind())
}

// rememberLine records the line of a successful connect of the remembered account.
func (d *Daemon) rememberLine() {
	store := d.cfg.Unattended
	if store == nil {
		return
	}
	snap := d.cfg.Core.Snapshot()
	if snap.State != managed.StateConnected || snap.SelectedNodeID == "" || snap.User == nil {
		return
	}
	if _, err := store.Update(func(r *Remembered) {
		if strings.EqualFold(r.Email, snap.User.Email) {
			r.LastNode = snap.SelectedNodeID
		}
	}); err != nil && !errors.Is(err, ErrUnattendedDamaged) {
		d.cfg.Log.Warn("could not record the last line: %v", err)
	}
}

// forgetAccount removes the remembered account, if any.
func (d *Daemon) forgetAccount(why string) {
	store := d.cfg.Unattended
	if store == nil {
		return
	}
	r, err := store.Load()
	if r == nil && err == nil {
		return
	}
	if err := store.Clear(); err != nil {
		d.cfg.Log.Warn("could not forget the remembered account: %v", err)
		return
	}
	d.cfg.Log.Info("remembered account forgotten (%s)", why)
}

// RunUnattended is the worker; it returns when the daemon shuts down.
func (d *Daemon) RunUnattended() {
	store := d.cfg.Unattended
	if store == nil {
		return
	}
	ctx := d.baseCtx
	if r, err := store.Load(); err != nil {
		d.cfg.Log.Warn("remembered account unusable at start: %v", err)
		d.auto.setError(CodeUnattendedDamaged)
	} else if r != nil && r.AutoConnect {
		d.cfg.Log.Info("connect at start is on (remembered by uid %d)", r.OwnerUID)
		d.unattended(ctx, "start", r.LastNode, true)
	}
	ticker := time.NewTicker(d.cfg.Watch)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		snap := d.cfg.Core.Snapshot()
		if snap.State != managed.StateSignedOut && snap.State != managed.StateReleased {
			owner := d.sessions.Current(true)
			d.track(func(t *tracked) {
				if !t.in {
					*t = tracked{in: true, gen: snap.Generation}
				}
				if snap.Generation >= t.gen {
					t.up = snap.State == managed.StateConnected || snap.State == managed.StateConnecting || snap.State == managed.StatePreparing
					if snap.SelectedNodeID != "" {
						t.selected = snap.SelectedNodeID
					}
					if owner != nil {
						t.owner = owner
					}
				}
			})
			continue
		}
		var ended tracked
		d.track(func(t *tracked) {
			if t.in && snap.Generation > t.gen {
				ended, *t = *t, tracked{}
			}
		})
		if !ended.in {
			continue
		}
		code := ""
		if snap.LastError != nil {
			code = snap.LastError.Code
		}
		if code != "" {
			d.cfg.Log.Info("the session ended (%s)", code)
		}
		if code != "native_session_expired" && code != "native_session_required" {
			continue
		}
		r, err := store.Load()
		if err != nil || r == nil || ended.owner == nil || ended.owner.Mode != ModeResident || ended.owner.UID != r.OwnerUID {
			continue
		}
		if !d.auto.allowed(time.Now(), d.cfg.MinAutoLife) {
			d.cfg.Log.Warn("the automatic session expired after less than %s: not signing in again (one automatic sign-in)", d.cfg.MinAutoLife)
			d.auto.setError(code)
			continue
		}
		node := ""
		if ended.up {
			node = ended.selected
		}
		d.cfg.Log.Info("the server ended the session (%s): signing in again%s", code, map[bool]string{true: " and reconnecting", false: ""}[ended.up])
		d.unattended(ctx, "expired", node, ended.up)
	}
}

// unattended signs in (and connects) as the remembered user, retrying only transient failures.
func (d *Daemon) unattended(ctx context.Context, reason, node string, connect bool) {
	delay := d.cfg.Retry
	for {
		if !d.unattendedOnce(ctx, reason, node, connect) {
			return
		}
		d.cfg.Log.Info("automatic %s: retrying in %s", reason, delay)
		timer := time.NewTimer(delay)
		select {
		case <-ctx.Done():
			timer.Stop()
			return
		case <-timer.C:
		}
		delay = min(delay*2, d.cfg.RetryMax)
	}
}

var unattendedRequests atomic.Uint64

// coreCall runs one Core command for the worker through the same decoder as every front end.
func (d *Daemon) coreCall(ctx context.Context, command string, payload any, generation uint64) ipc.Response {
	body := map[string]any{"request_id": fmt.Sprintf("unattended-%d", unattendedRequests.Add(1)), "protocol_version": ipc.ProtocolVersion,
		"generation": generation, "command": command}
	if payload != nil {
		body["payload"] = payload
	}
	frame, _ := json.Marshal(body)
	answer, _ := ipc.HandleOne(ctx, frame, d.cfg.Info, d.cfg.Core)
	return answer
}

// unattendedOnce is one attempt; true asks for a retry later.
func (d *Daemon) unattendedOnce(parent context.Context, reason, node string, connect bool) bool {
	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	if !d.sessions.Acquire(ctx, cancel) {
		return false
	}
	defer d.sessions.End()
	r, err := d.cfg.Unattended.Load()
	if err != nil || r == nil {
		return false
	}
	if d.cfg.Core.SignedIn() {
		// Signed in already: by somebody (nothing to do), or by this worker before a connect that
		// failed for a transient reason (connect again).
		o := d.sessions.Current(true)
		if !connect || o == nil || o.Mode != ModeResident || o.UID != r.OwnerUID || d.cfg.Core.Snapshot().State != managed.StateReady {
			return false
		}
	} else {
		answer := d.coreCall(ctx, ipc.CmdLogin, loginPayload{Email: r.Email, Password: r.Password, APIBase: d.cfg.Build.APIBase,
			Channel: d.cfg.Build.Channel, DeviceID: d.cfg.DeviceID, AppVersion: d.cfg.Build.Version}, 0)
		code := outcome(answer)
		if ctx.Err() != nil {
			return false
		}
		if code != "ok" || !d.cfg.Core.SignedIn() {
			d.auto.setError(code)
			switch {
			case code == "invalid_credentials":
				d.cfg.Log.Warn("automatic sign-in (%s): the server refused the remembered password; it is forgotten and not tried again", reason)
				d.forgetAccount("password refused")
				d.auto.setError(CodeCredentialsRefused)
				return false
			case transientCodes[code]:
				d.cfg.Log.Warn("automatic sign-in (%s) failed: %s", reason, code)
				return true
			}
			d.cfg.Log.Warn("automatic sign-in (%s) refused: %s; not retried", reason, code)
			return false
		}
		d.sessions.SignedIn(r.OwnerUID, ClientCLI, 0)
		d.auto.automaticLogin(time.Now())
		d.trackLogin()
		d.cfg.Log.Info("signed in automatically (%s) for uid %d", reason, r.OwnerUID)
	}
	if !connect {
		return false
	}
	if node == "" {
		node = r.LastNode
	}
	if node == "" {
		d.auto.setError("profile_required")
		d.cfg.Log.Info("automatic connect (%s): no last line recorded yet", reason)
		return false
	}
	snap := d.cfg.Core.Snapshot()
	for deadline := time.Now().Add(30 * time.Second); snap.CatalogRevision == "" && time.Now().Before(deadline); snap = d.cfg.Core.Snapshot() {
		select {
		case <-ctx.Done():
			return false
		case <-time.After(200 * time.Millisecond):
		}
	}
	if snap.CatalogRevision == "" {
		d.auto.setError("node_catalog_disabled")
		return true
	}
	listed := false
	for _, n := range snap.Nodes {
		listed = listed || n.ID == node
	}
	if !listed {
		d.auto.setError("node_not_found")
		d.cfg.Log.Warn("automatic connect (%s): the last line is no longer listed", reason)
		return false
	}
	if snap.SelectedNodeID != node {
		answer := d.coreCall(ctx, ipc.CmdSelectNode, map[string]string{"node_id": node, "catalog_revision": snap.CatalogRevision}, snap.Generation)
		if code := outcome(answer); code != "ok" {
			d.auto.setError(code)
			d.cfg.Log.Warn("automatic connect (%s): selecting the line failed: %s", reason, code)
			return transientCodes[code] && ctx.Err() == nil
		}
	}
	answer := d.coreCall(ctx, ipc.CmdConnect, nil, d.cfg.Core.Snapshot().Generation)
	if code := outcome(answer); code != "ok" || d.cfg.Core.Snapshot().State != managed.StateConnected {
		d.auto.setError(code)
		d.cfg.Log.Warn("automatic connect (%s) failed: %s", reason, code)
		return transientCodes[code] && ctx.Err() == nil
	}
	d.rememberLine()
	d.trackState()
	d.cfg.Log.Info("connected automatically (%s)", reason)
	return false
}
