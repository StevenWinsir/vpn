//go:build linux || darwin

package linuxd

import (
	"bytes"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"asterlink/core/internal/ipc"
	"asterlink/core/internal/managed"
	"asterlink/core/internal/testapi"
)

// xorSealer stands in for systemd-creds: the file must never hold the plain text.
type xorSealer struct{}

func (xorSealer) Kind() string { return "test-xor" }
func (xorSealer) Seal(p []byte) ([]byte, error) {
	out := bytes.Clone(p)
	for i := range out {
		out[i] ^= 0x5a
	}
	return out, nil
}
func (x xorSealer) Open(p []byte) ([]byte, error) { return x.Seal(p) }

func TestUnattendedStoreLifecycle(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "unattended")
	store := &Unattended{Dir: dir, Sealer: xorSealer{}}
	if r, err := store.Load(); r != nil || err != nil {
		t.Fatalf("empty store: %+v %v", r, err)
	}
	want := Remembered{OwnerUID: 1000, Email: "a@example.invalid", Password: "s3cret-Password", LastNode: testapi.NodeA}
	if err := store.Save(want); err != nil {
		t.Fatal(err)
	}
	info, _ := os.Stat(dir)
	file, _ := os.Stat(filepath.Join(dir, "state"))
	if info.Mode().Perm() != 0o700 || file.Mode().Perm() != 0o600 {
		t.Fatalf("modes %v %v, want 0700 / 0600", info.Mode().Perm(), file.Mode().Perm())
	}
	raw, _ := os.ReadFile(filepath.Join(dir, "state"))
	if bytes.Contains(raw, []byte(want.Password)) || bytes.Contains(raw, []byte(want.Email)) || !bytes.HasPrefix(raw, []byte("asterlink-unattended 1 test-xor\n")) {
		t.Fatalf("file content is not sealed: %q", raw)
	}
	// A new store (the daemon restarted) opens it by the kind in the header, whatever it writes with.
	reopened := &Unattended{Dir: dir, Sealer: FileSealer{}, Sealers: map[string]Sealer{"test-xor": xorSealer{}}}
	if r, err := reopened.Load(); err != nil || r == nil || *r != want {
		t.Fatalf("reopened: %+v %v", r, err)
	}
	if ok, err := store.Update(func(r *Remembered) { r.AutoConnect = true }); !ok || err != nil {
		t.Fatal(ok, err)
	}
	if r, err := (&Unattended{Dir: dir, Sealer: xorSealer{}}).Load(); err != nil || r == nil || !r.AutoConnect {
		t.Fatalf("after update: %+v %v", r, err)
	}
	// Without the mechanism that wrote it, or with torn content, nothing is guessed.
	if _, err := (&Unattended{Dir: dir}).Load(); !errors.Is(err, ErrUnattendedDamaged) {
		t.Fatalf("unknown kind: %v", err)
	}
	if err := os.WriteFile(filepath.Join(dir, "state"), append([]byte("asterlink-unattended 1 test-xor\n"), raw[40:]...), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := (&Unattended{Dir: dir, Sealer: xorSealer{}}).Load(); !errors.Is(err, ErrUnattendedDamaged) {
		t.Fatalf("torn content: %v", err)
	}
	if v := (&Unattended{Dir: dir, Sealer: xorSealer{}}).view(); !v.Damaged || v.Remembered {
		t.Fatalf("view of a damaged file: %+v", v)
	}
	if err := store.Clear(); err != nil {
		t.Fatal(err)
	}
	if r, err := store.Load(); r != nil || err != nil {
		t.Fatalf("after clear: %+v %v", r, err)
	}
	// The file store (no systemd-creds) keeps the content as is, root-only.
	plain := &Unattended{Dir: dir}
	if err := plain.Save(want); err != nil {
		t.Fatal(err)
	}
	raw, _ = os.ReadFile(filepath.Join(dir, "state"))
	if !bytes.HasPrefix(raw, []byte("asterlink-unattended 1 file\n")) {
		t.Fatalf("file store header: %q", raw[:30])
	}
}

// d3World is a daemon with the unattended store and short worker timings.
func d3World(t *testing.T, minLife time.Duration, prepare func(*Unattended)) (*world, *Unattended) {
	t.Helper()
	var store *Unattended
	w := newWorld(t, testapi.Options{}, func(c *Config) {
		store = &Unattended{Dir: c.Layout.UnattendedDir(), Sealer: xorSealer{}}
		if prepare != nil {
			prepare(store)
		}
		c.Unattended = store
		c.MinAutoLife, c.Retry, c.RetryMax, c.Watch = minLife, 50*time.Millisecond, 200*time.Millisecond, 20*time.Millisecond
		if os.Getenv("ASTERLINK_SLOW") != "" {
			c.Watch = time.Second
		}
	})
	go w.daemon.RunUnattended()
	return w, store
}

func (w *world) status(c *client) HelloResult {
	w.t.Helper()
	var st HelloResult
	r := c.call(CmdDaemonStatus, 0, nil)
	if !r.OK || json.Unmarshal(r.Result, &st) != nil || st.Unattended == nil {
		w.t.Fatalf("status: %+v", r)
	}
	return st
}

func (w *world) loginAs(c *client, password string) snapshot {
	w.t.Helper()
	return decode(w.t, c.call("login", 0, map[string]string{"email": testapi.Email, "password": password, "api_base": w.build.APIBase,
		"channel": w.build.Channel, "device_id": testDevice, "app_version": "1.2.3"}))
}

func TestRememberKeepsOnlyAcceptedCredentials(t *testing.T) {
	w, store := d3World(t, time.Hour, nil)
	gui := w.admitted(userGUI, ClientGUI)
	if r := gui.call(CmdDaemonRemember, 0, map[string]bool{"on": true}); code(r) != ipc.CodeInvalidRequest {
		t.Fatalf("the desktop app may not arm remembering: %+v", r)
	}
	gui.c.Close()
	cli := w.admitted(userCLI, ClientCLI)
	if r := cli.call(CmdDaemonRemember, 0, map[string]any{}); code(r) != ipc.CodeInvalidRequest {
		t.Fatalf("a toggle without on: %+v", r)
	}
	if r := cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true}); !r.OK {
		t.Fatalf("arm: %+v", r)
	}
	if st := w.status(cli); !st.RememberArmed || st.Unattended.Remembered || st.Unattended.Protection != "test-xor" {
		t.Fatalf("armed status: %+v %+v", st, st.Unattended)
	}
	// A refused password is never remembered, and the arming ends with that login.
	if s := w.loginAs(cli, "wrong-password"); s.ActionError == nil || s.ActionError.Code != "invalid_credentials" {
		t.Fatalf("wrong password: %+v", s.ActionError)
	}
	if r, _ := store.Load(); r != nil || w.status(cli).RememberArmed {
		t.Fatalf("remembered a refused login: %+v", r)
	}
	cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true})
	w.signIn(cli)
	r, err := store.Load()
	if err != nil || r == nil || r.Email != testapi.Email || r.Password != testPassword || r.OwnerUID != userCLI.UID || r.AutoConnect {
		t.Fatalf("remembered: %+v %v", r, err)
	}
	if st := w.status(cli); !st.Unattended.Remembered || st.Unattended.AutoConnect || st.RememberArmed {
		t.Fatalf("status after remembering: %+v", st.Unattended)
	}
	// Another user cannot touch it while the session is not theirs.
	other := w.admitted(otherUser, ClientCLI)
	if r := other.call(CmdDaemonRemember, 0, map[string]bool{"on": false}); code(r) != CodeOwnerBusy {
		t.Fatalf("other user forgetting: %+v", r)
	}
	if r := other.call(CmdDaemonAutoconnect, 0, map[string]bool{"on": true}); code(r) != CodeOwnerBusy {
		t.Fatalf("other user switching autoconnect: %+v", r)
	}
	// A login without --remember forgets: an expiry must never sign the machine back in to an
	// account that somebody replaced.
	w.signIn(cli)
	if r, _ := store.Load(); r != nil {
		t.Fatalf("a login without remembering kept %+v", r)
	}
	cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true})
	w.signIn(cli)
	if r := cli.call(CmdDaemonRemember, 0, map[string]bool{"on": false}); !r.OK {
		t.Fatalf("forget: %+v", r)
	}
	if r, _ := store.Load(); r != nil {
		t.Fatalf("daemon_remember off kept %+v", r)
	}
	// logout forgets too.
	cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true})
	w.signIn(cli)
	cli.call("logout", 0, nil)
	if r, _ := store.Load(); r != nil {
		t.Fatalf("logout kept %+v", r)
	}
	if strings.Contains(w.logs.String(), testPassword) {
		t.Fatal("password in the journal")
	}
}

func TestAutoconnectNeedsARememberedAccountAndRecordsTheLine(t *testing.T) {
	w, store := d3World(t, time.Hour, nil)
	cli := w.admitted(userCLI, ClientCLI)
	if r := cli.call(CmdDaemonAutoconnect, 0, map[string]bool{"on": true}); code(r) != CodeRememberRequired {
		t.Fatalf("without remembering: %+v", r)
	}
	cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true})
	w.signIn(cli)
	w.selectLine(cli)
	if r := cli.call(CmdDaemonAutoconnect, 0, map[string]bool{"on": true}); !r.OK {
		t.Fatalf("on: %+v", r)
	}
	if r, _ := store.Load(); r == nil || !r.AutoConnect || r.LastNode != testapi.NodeA {
		t.Fatalf("selected line not taken as the last line: %+v", r)
	}
	w.connect(cli)
	if st := w.status(cli); !st.Unattended.AutoConnect || !st.Unattended.HasLastNode {
		t.Fatalf("status: %+v", st.Unattended)
	}
	if r := cli.call(CmdDaemonAutoconnect, 0, map[string]bool{"on": false}); !r.OK {
		t.Fatalf("off: %+v", r)
	}
	if r, _ := store.Load(); r == nil || r.AutoConnect {
		t.Fatalf("off kept %+v", r)
	}
	// A damaged file is reported, never rewritten from guesses.
	cli.call("disconnect", 0, nil)
	if err := os.WriteFile(filepath.Join(w.layout.UnattendedDir(), "state"), []byte("asterlink-unattended 1 test-xor\n{{{"), 0o600); err != nil {
		t.Fatal(err)
	}
	store.mu.Lock()
	store.loaded = false
	store.mu.Unlock()
	if r := cli.call(CmdDaemonAutoconnect, 0, map[string]bool{"on": true}); code(r) != CodeUnattendedDamaged {
		t.Fatalf("damaged: %+v", r)
	}
}

func rememberAndConnect(t *testing.T, w *world) *client {
	t.Helper()
	cli := w.admitted(userCLI, ClientCLI)
	cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true})
	w.signIn(cli)
	w.selectLine(cli)
	w.connect(cli)
	return cli
}

// L4-03: an expired session is answered with ONE automatic sign-in that reconnects the same line;
// an automatic session that expires again at once is not.
func TestExpiryIsAnsweredWithOneSignInAndTheSameLine(t *testing.T) {
	w, _ := d3World(t, time.Hour, nil)
	cli := rememberAndConnect(t, w)
	logins := w.api.State().Logins
	w.api.Expire()
	w.waitFor("an automatic sign-in", func() bool { return w.api.State().Logins == logins+1 })
	w.waitFor("the reconnect", func() bool {
		s := w.manager.Snapshot()
		return s.State == managed.StateConnected && s.SelectedNodeID == testapi.NodeA
	})
	st := w.status(cli)
	if st.SessionMode != ModeResident || st.OwnerUID == nil || *st.OwnerUID != userCLI.UID || st.Unattended.AutoLogins != 1 || st.Unattended.LastError != "" {
		t.Fatalf("after the automatic sign-in: %+v %+v", st, st.Unattended)
	}
	// The same expiry again within MinAutoLife: no second automatic sign-in.
	w.api.Expire()
	w.waitFor("the session to end", func() bool { return w.manager.Snapshot().State == managed.StateSignedOut })
	time.Sleep(500 * time.Millisecond)
	if got := w.api.State().Logins; got != logins+1 {
		t.Fatalf("%d logins after the second expiry, want %d", got, logins+1)
	}
	if st := w.status(cli); st.Unattended.LastError != "native_session_expired" || !st.Unattended.Remembered {
		t.Fatalf("status after the refused repeat: %+v", st.Unattended)
	}
	// A deliberate login re-arms it.
	cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true})
	w.signIn(cli)
	w.api.Expire()
	w.waitFor("the re-armed automatic sign-in", func() bool { return w.api.State().Logins == logins+3 })
}

// A session that had been disconnected is signed in again but not connected.
func TestExpiryWhileDisconnectedSignsInOnly(t *testing.T) {
	w, _ := d3World(t, time.Hour, nil)
	cli := rememberAndConnect(t, w)
	cli.call("disconnect", 0, nil)
	logins := w.api.State().Logins
	w.api.Expire()
	w.waitFor("an automatic sign-in", func() bool {
		return w.api.State().Logins == logins+1 && w.manager.Snapshot().State == managed.StateReady
	})
	time.Sleep(300 * time.Millisecond)
	if s := w.manager.Snapshot(); s.State != managed.StateReady {
		t.Fatalf("state %s, want ready (not connected)", s.State)
	}
}

// L4-03: a password the server refuses is tried once, forgotten, never again.
func TestRefusedRememberedPasswordIsForgottenAndNotRetried(t *testing.T) {
	w, store := d3World(t, 0, nil)
	cli := rememberAndConnect(t, w)
	logins := w.api.State().Logins
	w.api.SetPassword("changed-on-the-website")
	w.api.Expire()
	w.waitFor("one attempt", func() bool { return w.api.State().Logins == logins+1 })
	w.waitFor("the password to be forgotten", func() bool { r, _ := store.Load(); return r == nil })
	time.Sleep(600 * time.Millisecond) // many retry periods
	if got := w.api.State().Logins; got != logins+1 {
		t.Fatalf("%d login attempts, want exactly %d", got, logins+1)
	}
	st := w.status(cli)
	if st.Unattended.Remembered || st.Unattended.LastError != CodeCredentialsRefused || w.manager.Snapshot().State != managed.StateSignedOut {
		t.Fatalf("after the refusal: %+v, state %s", st.Unattended, w.manager.Snapshot().State)
	}
}

// Only an unreachable server is retried.
func TestUnreachableServerIsRetried(t *testing.T) {
	w, _ := d3World(t, 0, nil)
	rememberAndConnect(t, w)
	logins := w.api.State().Logins
	w.offlineLogin.Store(true)
	w.api.Expire()
	w.waitFor("the session to end", func() bool { return w.manager.Snapshot().State == managed.StateSignedOut })
	time.Sleep(400 * time.Millisecond)
	if w.api.State().Logins != logins {
		t.Fatal("a login reached the server while it was unreachable")
	}
	w.offlineLogin.Store(false)
	w.waitFor("the retried sign-in and reconnect", func() bool {
		return w.api.State().Logins == logins+1 && w.manager.Snapshot().State == managed.StateConnected
	})
}

// L4-04: connect at start uses the remembered account and the last line; off stays idle.
func TestConnectAtStart(t *testing.T) {
	remembered := Remembered{OwnerUID: userCLI.UID, Email: testapi.Email, Password: testPassword, AutoConnect: true, LastNode: testapi.NodeB}
	w, _ := d3World(t, time.Hour, func(u *Unattended) {
		if err := u.Save(remembered); err != nil {
			t.Fatal(err)
		}
	})
	w.waitFor("the automatic connect", func() bool {
		s := w.manager.Snapshot()
		return s.State == managed.StateConnected && s.SelectedNodeID == testapi.NodeB
	})
	cli := w.admitted(userCLI, ClientCLI)
	if st := w.status(cli); st.SessionMode != ModeResident || *st.OwnerUID != userCLI.UID || st.Unattended.AutoLogins != 1 {
		t.Fatalf("owner after start: %+v", st)
	}
	other := w.admitted(otherUser, ClientCLI)
	if r := other.call("read_snapshot", 0, nil); code(r) != CodeOwnerBusy {
		t.Fatalf("other user: %+v", r)
	}

	remembered.AutoConnect = false
	idle, _ := d3World(t, time.Hour, func(u *Unattended) { _ = u.Save(remembered) })
	time.Sleep(400 * time.Millisecond)
	if s := idle.manager.Snapshot(); s.State != managed.StateSignedOut || idle.api.State().Logins != 0 {
		t.Fatalf("connect at start off: %s, %d logins", s.State, idle.api.State().Logins)
	}
}

// A last line the catalog no longer lists: signed in, not connected, the reason in status.
func TestConnectAtStartWithAWithdrawnLine(t *testing.T) {
	remembered := Remembered{OwnerUID: userCLI.UID, Email: testapi.Email, Password: testPassword, AutoConnect: true,
		LastNode: "dddddddd-dddd-4ddd-8ddd-dddddddddddd"}
	w, _ := d3World(t, time.Hour, func(u *Unattended) { _ = u.Save(remembered) })
	cli := w.admitted(userCLI, ClientCLI)
	w.waitFor("the reason", func() bool { return w.status(cli).Unattended.LastError == "node_not_found" })
	if s := w.manager.Snapshot(); s.State != managed.StateReady {
		t.Fatalf("state %s, want ready", s.State)
	}
}

// The CI sequence of L4-03 in one run: automatic sign-in, no second one, a deliberate login that
// re-arms it, then a password changed on the website.
func TestRearmedThenRefusedPassword(t *testing.T) {
	w, store := d3World(t, time.Hour, nil)
	t.Cleanup(func() {
		if t.Failed() {
			t.Log(w.logs.String())
		}
	})
	cli := rememberAndConnect(t, w)
	logins := w.api.State().Logins
	w.api.Expire()
	w.waitFor("the automatic sign-in", func() bool {
		return w.api.State().Logins == logins+1 && w.manager.Snapshot().State == managed.StateConnected
	})
	w.api.Expire()
	w.waitFor("the session to end", func() bool { return w.manager.Snapshot().State == managed.StateSignedOut })
	if os.Getenv("ASTERLINK_SLOW") != "" {
		time.Sleep(5 * time.Second)
	}
	time.Sleep(300 * time.Millisecond)
	cli.call(CmdDaemonRemember, 0, map[string]bool{"on": true})
	w.signIn(cli)
	w.selectLine(cli)
	w.connect(cli)
	time.Sleep(300 * time.Millisecond)
	logins = w.api.State().Logins
	w.api.SetPassword("changed-on-the-website")
	w.api.Expire()
	w.waitFor("one refused attempt", func() bool { r, _ := store.Load(); return w.api.State().Logins == logins+1 && r == nil })
}
