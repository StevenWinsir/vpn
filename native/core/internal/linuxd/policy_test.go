package linuxd

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"

	"asterlink/core/internal/apiclient"
	"asterlink/core/internal/ipc"
)

const (
	testDevice = "7f1c2a40-5d3e-4b8a-9c61-0a5e3d2b1f77"
	otherUUID  = "11111111-2222-4333-8444-555555555555"
)

var testBuild = Build{Version: "1.2.3", APIBase: "https://api.example.test/api/v1/client", Channel: "release"}

func frame(t *testing.T, command string, payload any) []byte {
	t.Helper()
	body := map[string]any{"request_id": "r1", "protocol_version": 1, "generation": 7, "command": command}
	if payload != nil {
		body["payload"] = payload
	}
	raw, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	return raw
}

func login(overrides map[string]string) map[string]string {
	p := map[string]string{"email": "a@b.test", "password": "pw", "api_base": testBuild.APIBase, "channel": testBuild.Channel,
		"device_id": testDevice, "app_version": testBuild.Version}
	for k, v := range overrides {
		p[k] = v
	}
	return p
}

// L3-01 (command half): every refusal the command policy can give, with the stable code.
func TestCommandPolicyRefusesEachReason(t *testing.T) {
	cases := map[string]struct {
		frame []byte
		code  string
	}{
		"login to another API":           {frame(t, "login", login(map[string]string{"api_base": "https://evil.test/api/v1/client"})), CodeLoginTargetMismatch},
		"login with a trailing slash":    {frame(t, "login", login(map[string]string{"api_base": testBuild.APIBase + "/"})), CodeLoginTargetMismatch},
		"login on another channel":       {frame(t, "login", login(map[string]string{"channel": "development"})), CodeLoginTargetMismatch},
		"login as another device":        {frame(t, "login", login(map[string]string{"device_id": otherUUID})), CodeDeviceMismatch},
		"login claiming another version": {frame(t, "login", login(map[string]string{"app_version": "9.9.9"})), CodeVersionMismatch},
		"login with an unknown field":    {frame(t, "login", map[string]any{"email": "a", "password": "b", "api_base": testBuild.APIBase, "channel": "release", "device_id": testDevice, "app_version": "1.2.3", "extra": 1}), ipc.CodeInvalidRequest},
		"unknown command":                {frame(t, "daemon_reboot", nil), ipc.CodeUnknownCommand},
		"daemon_hello over 4 KiB":        {frame(t, CmdDaemonHello, map[string]string{"app_version": "1.2.3", "client": "cli", "pad": strings.Repeat("a", 4<<10)}), ipc.CodePayloadTooLarge},
		"daemon_hello without a role":    {frame(t, CmdDaemonHello, map[string]string{"app_version": "1.2.3"}), ipc.CodeInvalidRequest},
		"daemon_hello with a bad role":   {frame(t, CmdDaemonHello, map[string]string{"app_version": "1.2.3", "client": "root"}), ipc.CodeInvalidRequest},
		"daemon_status with a payload":   {frame(t, CmdDaemonStatus, map[string]string{"x": "y"}), ipc.CodeInvalidRequest},
		"connect over its limit":         {frame(t, "connect", map[string]string{"pad": strings.Repeat("a", 5<<10)}), ipc.CodePayloadTooLarge},
		"trailing data":                  {append(frame(t, "read_snapshot", nil), []byte(" {}")...), ipc.CodeInvalidRequest},
		"envelope with an unknown field": {[]byte(`{"request_id":"r","protocol_version":1,"generation":0,"command":"read_snapshot","extra":1}`), ipc.CodeInvalidRequest},
		"daemon command, wrong protocol": {[]byte(`{"request_id":"r","protocol_version":2,"generation":0,"command":"daemon_status"}`), ipc.CodeProtocolUnsupported},
		"request id over 64 bytes":       {[]byte(`{"request_id":"` + strings.Repeat("r", 65) + `","protocol_version":1,"generation":0,"command":"read_snapshot"}`), ipc.CodeInvalidRequest},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			d := Evaluate(c.frame, testBuild, testDevice)
			if d.Err == nil || d.Err.Code != c.code {
				t.Fatalf("want %s, got %+v", c.code, d.Err)
			}
		})
	}
	// The refusals a person reads carry the Chinese text from messages.go (D9).
	for _, code := range []string{CodeUnauthorized, CodePeerRejected, CodeOwnerBusy, CodeBusy, CodeVersionMismatch,
		CodeLoginTargetMismatch, CodeDeviceMismatch, CodeConnectionLimit} {
		if failure(code).Message == apiclient.Message("no-such-code") {
			t.Fatalf("%s has no message of its own", code)
		}
	}
}

func TestCommandPolicyAdmitsAndClassifies(t *testing.T) {
	ok := Evaluate(frame(t, "login", login(nil)), testBuild, testDevice)
	if ok.Err != nil || !ok.Mutating || ok.Daemon || ok.Request.RequestID != "r1" || ok.Request.Generation != 7 {
		t.Fatalf("pinned login refused: %+v", ok)
	}
	for command, mutates := range map[string]bool{"read_snapshot": false, "hello": false, "shutdown": false, "select_node": true,
		"connect": true, "disconnect": true, "logout": true, "refresh_catalog": true} {
		if d := Evaluate(frame(t, command, nil), testBuild, testDevice); d.Err != nil || d.Mutating != mutates || d.Daemon {
			t.Fatalf("%s: %+v", command, d)
		}
	}
	hello := Evaluate(frame(t, CmdDaemonHello, Hello{AppVersion: "1.2.3", Client: ClientGUI}), testBuild, testDevice)
	if hello.Err != nil || !hello.Daemon || hello.Hello == nil || hello.Hello.Client != ClientGUI {
		t.Fatalf("hello: %+v", hello)
	}
}

type stubPolkit struct {
	grant bool
	err   error
	asked int
}

func (s *stubPolkit) Authorized(context.Context, Peer) (bool, error) {
	s.asked++
	return s.grant, s.err
}

// L3-01 (caller half): D4 and the installed-program check.
func TestPeerAuthorization(t *testing.T) {
	layout := DefaultLayout()
	const group = 977
	cases := []struct {
		name   string
		peer   Peer
		polkit *stubPolkit
		exists bool
		code   string
		via    string
		kind   ClientKind
	}{
		{"root, any program", Peer{UID: 0, Exe: "/usr/bin/python3"}, nil, true, "", "root", ""},
		{"user running another program", Peer{UID: 1000, GID: group, Exe: "/tmp/asterlink"}, &stubPolkit{grant: true}, true, CodePeerRejected, "", ""},
		{"user whose program could not be read", Peer{UID: 1000, GID: group}, nil, true, CodePeerRejected, "", ""},
		{"group member (primary)", Peer{UID: 1000, GID: group, Exe: CLIPath}, nil, true, "", "group", ClientCLI},
		{"group member (supplementary)", Peer{UID: 1000, GID: 1000, Groups: []uint32{27, group}, Exe: GUIPath}, nil, true, "", "group", ClientGUI},
		{"active desktop session", Peer{UID: 1000, GID: 1000, Exe: GUIPath}, &stubPolkit{grant: true}, true, "", "polkit", ClientGUI},
		{"polkit says no", Peer{UID: 1000, GID: 1000, Exe: CLIPath}, &stubPolkit{}, true, CodeUnauthorized, "", ClientCLI},
		{"polkit unavailable", Peer{UID: 1000, GID: 1000, Exe: CLIPath}, &stubPolkit{grant: true, err: errors.New("no bus")}, true, CodeUnauthorized, "", ClientCLI},
		{"no polkit, no group", Peer{UID: 1000, GID: group, Exe: CLIPath}, nil, false, CodeUnauthorized, "", ClientCLI},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var polkit Authorizer
			if c.polkit != nil {
				polkit = c.polkit
			}
			v := AuthorizePeer(context.Background(), c.peer, layout, group, c.exists, polkit)
			if v.Allowed != (c.code == "") || v.Code != c.code || v.Via != c.via || v.Kind != c.kind {
				t.Fatalf("%+v", v)
			}
		})
	}
}

// L3-01 (ownership half): owner_busy for other users, root may act, one mutating command at a time.
func TestOwnershipAndSerialisation(t *testing.T) {
	s := NewSessions()
	if code := s.Access(1000, false); code != "" {
		t.Fatalf("no session yet: %s", code)
	}
	s.SignedIn(1000, ClientGUI, 5)
	for uid, want := range map[uint32]string{1000: "", 0: "", 1001: CodeOwnerBusy} {
		if code := s.Access(uid, true); code != want {
			t.Fatalf("uid %d: %q", uid, code)
		}
	}
	if !s.HeldBy(5) || s.HeldBy(6) {
		t.Fatal("held session not bound to its connection")
	}
	if s.Access(1001, false) != "" || s.Current(false) != nil {
		t.Fatal("an owner outlived the session")
	}
	s.SignedIn(1000, ClientCLI, 6)
	if o := s.Current(true); o == nil || o.Mode != ModeResident || s.HeldBy(6) {
		t.Fatalf("command-line login is resident: %+v", o)
	}

	cancelled := false
	if !s.TryBegin(6, func() { cancelled = true }) {
		t.Fatal("slot not free")
	}
	if s.TryBegin(7, func() {}) {
		t.Fatal("a second mutating command was admitted")
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if s.Begin(ctx, true) || !cancelled {
		t.Fatalf("preempt: cancelled=%v", cancelled)
	}
	s.End()
	if !s.Begin(context.Background(), false) {
		t.Fatal("slot not released")
	}
	s.End()
}

func TestDeviceIDIsCreatedOnceAndNeverReplaced(t *testing.T) {
	dir := t.TempDir()
	path := dir + "/device-id"
	first, err := DeviceID(path)
	if err != nil || !uuidPattern.MatchString(first) {
		t.Fatalf("%q %v", first, err)
	}
	again, err := DeviceID(path)
	if err != nil || again != first {
		t.Fatalf("not stable: %q %q %v", first, again, err)
	}
	if err := writeAtomic(path, []byte("not-a-uuid\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := DeviceID(path); !errors.Is(err, ErrDeviceIDDamaged) {
		t.Fatalf("damaged id accepted: %v", err)
	}
}
