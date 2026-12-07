//go:build linux || darwin

package linuxcli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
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

	"asterlink/core/internal/apiclient"
	"asterlink/core/internal/ipc"
	"asterlink/core/internal/linuxd"
	"asterlink/core/internal/managed"
	"asterlink/core/internal/network"
	"asterlink/core/internal/testapi"
)

const (
	password = "cli-test-password"
	device   = "6f9619ff-8b86-4d01-b42d-00cf4fc964ff"
	version  = "1.2.3"
)

type engine struct {
	up, down atomic.Int64
	// busy: another process holds the TUN (the preflight refuses).
	busy atomic.Bool
}

func (e *engine) Preflight(context.Context) (network.Interface, error) {
	if e.busy.Load() {
		return network.Interface{}, managed.ErrTunBusy
	}
	return network.Interface{}, nil
}
func (e *engine) Start(context.Context, managed.Profile) error { return nil }
func (e *engine) Verify(context.Context) error                 { return nil }
func (e *engine) Totals() (int64, int64, error)                { return e.up.Load(), e.down.Load(), nil }
func (e *engine) Stop() error                                  { return nil }

// rig is the real daemon (linuxd) with the real Manager in front of the miniature API, on a real
// Unix socket; the command line talks to it exactly as it talks to asterlinkd.
type rig struct {
	t       *testing.T
	api     *testapi.Server
	engine  *engine
	manager *managed.Manager
	daemon  *linuxd.Daemon
	sock    string
	peer    atomic.Value // linuxd.Peer of the next connection
	offline atomic.Bool
	logs    *bytes.Buffer
	logMu   sync.Mutex
}

type lockedWriter struct {
	mu *sync.Mutex
	b  *bytes.Buffer
}

func (w lockedWriter) Write(p []byte) (int, error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.b.Write(p)
}

var (
	userPeer  = linuxd.Peer{PID: 4001, UID: 1000, GID: 977, Exe: linuxd.CLIPath}
	otherPeer = linuxd.Peer{PID: 4002, UID: 1001, GID: 977, Exe: linuxd.CLIPath}
)

func newRig(t *testing.T) *rig { return newRigWith(t, nil) }

// newRigWith: account replaces the miniature API's plan and lines (nil: its defaults).
func newRigWith(t *testing.T, account *testapi.Account) *rig {
	t.Helper()
	r := &rig{t: t, engine: &engine{}, logs: &bytes.Buffer{}}
	r.peer.Store(userPeer)
	r.api = testapi.New(testapi.Options{Password: password, ReportInterval: 1, Account: account,
		Proxy: testapi.Proxy{Server: "192.0.2.10", Port: 8388, Cipher: "aes-256-gcm", Password: "node-secret-1234"}})
	handler := r.api.Handler()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		if r.offline.Load() {
			if conn, _, err := w.(http.Hijacker).Hijack(); err == nil {
				conn.Close()
			}
			return
		}
		handler.ServeHTTP(w, req)
	}))
	t.Cleanup(server.Close)
	dir, err := os.MkdirTemp("/tmp", "alc")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	layout := linuxd.DefaultLayout()
	layout.StateDir, layout.RuntimeDir = filepath.Join(dir, "state"), filepath.Join(dir, "run")
	if err := linuxd.PrepareDirs(layout); err != nil {
		t.Fatal(err)
	}
	r.sock = layout.Socket()
	ln, err := linuxd.Listen(r.sock)
	if err != nil {
		t.Fatal(err)
	}
	r.manager = managed.New(managed.Options{CoreVersion: version, Engine: r.engine, BackoffMin: 5 * time.Millisecond,
		BackoffMax: 20 * time.Millisecond, MonitorInterval: 20 * time.Millisecond, SettleTimeout: 3 * time.Second})
	r.daemon = linuxd.New(linuxd.Config{
		Build: linuxd.Build{Version: version, APIBase: server.URL + testapi.Path, Channel: "development"}, Layout: layout, DeviceID: device,
		Info: ipc.BuildInfo{CoreVersion: version}, Core: linuxd.NewManagedCore(r.manager),
		Log:    linuxd.NewLogger(lockedWriter{&r.logMu, r.logs}),
		PeerOf: func(*net.UnixConn) (linuxd.Peer, error) { return r.peer.Load().(linuxd.Peer), nil },
		Authorize: func(ctx context.Context, p linuxd.Peer) linuxd.PeerVerdict {
			return linuxd.AuthorizePeer(ctx, p, layout, 977, true, nil)
		},
		Unattended: &linuxd.Unattended{Dir: layout.UnattendedDir()},
		Diagnose: func(context.Context) any {
			return map[string]any{"system": "Test Linux 1", "kernel": "6.8.0", "arch": "amd64", "checks": []map[string]any{
				{"name": "privileges", "ok": true}, {"name": "dns", "ok": true, "value": "static"},
				{"name": "other_tunnels", "ok": false, "code": "vpn_conflict", "value": "wg0"}, {"name": "firewall", "ok": true, "value": "none"}}}
		},
	})
	done := make(chan error, 1)
	go func() { done <- r.daemon.Serve(ln) }()
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		r.daemon.Shutdown(ctx)
		<-done
		r.logMu.Lock()
		defer r.logMu.Unlock()
		if strings.Contains(r.logs.String(), password) {
			t.Error("the password reached the journal")
		}
	})
	return r
}

type result struct {
	exit           int
	stdout, stderr string
}

func (r *rig) run(stdin string, args ...string) result {
	r.t.Helper()
	return r.runWith(func(*Env) {}, stdin, args...)
}

func (r *rig) runWith(change func(*Env), stdin string, args ...string) result {
	r.t.Helper()
	var out, errOut bytes.Buffer
	env := Env{
		Version: version, Args: args, Stdin: strings.NewReader(stdin), Stdout: &out, Stderr: &errOut,
		Dial:       func() (net.Conn, error) { return net.Dial("unix", r.sock) },
		ReadSecret: func(string) (string, error) { return password, nil }, StdinTerminal: true,
		PollInterval: 20 * time.Millisecond, WatchInterval: 30 * time.Millisecond, CatalogWait: 5 * time.Second,
	}
	change(&env)
	exit := Run(env)
	res := result{exit: exit, stdout: out.String(), stderr: errOut.String()}
	if strings.Contains(res.stdout+res.stderr, password) {
		r.t.Fatalf("the password was printed: %+v", res)
	}
	return res
}

func (r *rig) login(t *testing.T, extra ...string) {
	t.Helper()
	args := append([]string{"login", "--email", testapi.Email, "--password-stdin"}, extra...)
	if res := r.run(password+"\n", args...); res.exit != ExitOK {
		t.Fatalf("login: %+v", res)
	}
}

func decodeJSON(t *testing.T, text string) map[string]any {
	t.Helper()
	var v map[string]any
	if err := json.Unmarshal([]byte(strings.TrimSpace(text)), &v); err != nil {
		t.Fatalf("not JSON: %q", text)
	}
	return v
}

// The whole server flow through the command line: login, lines, choose, connect, usage,
// disconnect, logout (L4-01 without the real node and backend; those run in CI).
func TestCommandLineFlow(t *testing.T) {
	r := newRig(t)
	if res := r.run("", "status"); res.exit != ExitOK || !strings.Contains(res.stdout, "账号：未登录") {
		t.Fatalf("status signed out: %+v", res)
	}
	res := r.run("", "login", "--email", testapi.Email)
	if res.exit != ExitOK || !strings.Contains(res.stdout, "登录成功："+testapi.Email) || !strings.Contains(res.stdout, "套餐：VIP") {
		t.Fatalf("interactive login: %+v", res)
	}
	st := r.api.State()
	if st.Platforms[len(st.Platforms)-1] != managed.ClientPlatform() || st.DeviceIDs[len(st.DeviceIDs)-1] != device || st.AppVersions[len(st.AppVersions)-1] != version {
		t.Fatalf("login target: %+v", st)
	}
	res = r.run("", "nodes")
	if res.exit != ExitOK || !strings.Contains(res.stdout, " 1  HK Dedicated  HK  专线  线路倍率 1×") || !strings.Contains(res.stdout, " 2  JP Standard  JP  普通线路  线路倍率 0.5×") {
		t.Fatalf("nodes: %+v", res)
	}
	if strings.Contains(res.stdout, "192.0.2.10") || strings.Contains(res.stdout, "8388") {
		t.Fatal("a server parameter was printed")
	}
	nodes := decodeJSON(t, r.run("", "nodes", "--json").stdout)
	if list := nodes["nodes"].([]any); len(list) != 2 || list[1].(map[string]any)["rate_permille"].(float64) != 500 {
		t.Fatalf("nodes --json: %+v", nodes)
	}
	if res := r.run("", "connect"); res.exit != ExitRefused || !strings.Contains(res.stderr, apiclient.Message("profile_required")) {
		t.Fatalf("connect without a line: %+v", res)
	}
	if res := r.run("", "use", "jp standard"); res.exit != ExitOK || !strings.Contains(res.stdout, "已选择线路：JP Standard") {
		t.Fatalf("use by name: %+v", res)
	}
	if res := r.run("", "use", "1"); res.exit != ExitOK || !strings.Contains(res.stdout, "HK Dedicated") {
		t.Fatalf("use by index: %+v", res)
	}
	if res := r.run("", "use", "9"); res.exit != ExitUsage || !strings.Contains(res.stderr, apiclient.Message("node_not_found")) {
		t.Fatalf("use of a missing line: %+v", res)
	}
	if res := r.run("", "connect"); res.exit != ExitOK || !strings.Contains(res.stdout, "已连接：HK Dedicated") {
		t.Fatalf("connect: %+v", res)
	}
	r.engine.up.Store(3 << 20)
	r.engine.down.Store(12 << 20)
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) && r.api.State().DownloadBytes < 12<<20 {
		time.Sleep(20 * time.Millisecond)
	}
	res = r.run("", "status")
	for _, want := range []string{"账号：" + testapi.Email, "连接状态：已连接", "当前线路：HK Dedicated（HK，专线，线路倍率 1×）", "本次用量：上传 3.00 MB，下载 12.00 MB",
		"剩余流量：", "记住账号：未开启", "开机自动连接：未开启"} {
		if !strings.Contains(res.stdout, want) {
			t.Fatalf("status lacks %q:\n%s", want, res.stdout)
		}
	}
	status := decodeJSON(t, r.run("", "status", "--json").stdout)
	if status["state"] != "connected" || status["upload_bytes"].(float64) != 3<<20 || status["download_bytes"].(float64) != 12<<20 ||
		status["line"].(map[string]any)["name"] != "HK Dedicated" {
		t.Fatalf("status --json: %+v", status)
	}
	for key, value := range status {
		if s, ok := value.(string); ok && strings.ContainsFunc(s, func(r rune) bool { return r >= 0x4e00 && r <= 0x9fa5 }) {
			t.Fatalf("--json carries text (%s=%q): only stable codes", key, s)
		}
	}
	if res := r.run("", "connect"); res.exit != ExitOK || !strings.Contains(res.stdout, apiclient.Message("already_connected")) {
		t.Fatalf("connect twice: %+v", res)
	}
	if res := r.run("", "disconnect"); res.exit != ExitOK || !strings.Contains(res.stdout, "已断开连接") {
		t.Fatalf("disconnect: %+v", res)
	}
	if got := r.api.State(); got.UploadBytes != 3<<20 || got.DownloadBytes != 12<<20 || got.ActiveLeases != 0 {
		t.Fatalf("the server's ledger after disconnect: %+v", got)
	}
	if res := r.run("", "refresh"); res.exit != ExitOK || !strings.Contains(res.stdout, "共 2 条") {
		t.Fatalf("refresh: %+v", res)
	}
	if res := r.run("", "logout"); res.exit != ExitOK || !strings.Contains(res.stdout, "已退出登录") || r.api.State().Logouts != 1 {
		t.Fatalf("logout: %+v", res)
	}
	if res := r.run("", "version"); res.exit != ExitOK || strings.TrimSpace(res.stdout) != "AsterLink "+version {
		t.Fatalf("version: %+v", res)
	}
}

func TestRememberAndAutoconnectThroughTheCommandLine(t *testing.T) {
	r := newRig(t)
	r.login(t)
	if res := r.run("", "autoconnect", "on"); res.exit != ExitRefused || !strings.Contains(res.stderr, apiclient.Message("remember_required")) {
		t.Fatalf("autoconnect without remembering: %+v", res)
	}
	res := r.run(password+"\n", "login", "--email", testapi.Email, "--password-stdin", "--remember")
	if res.exit != ExitOK || !strings.Contains(res.stdout, "已记住账号") {
		t.Fatalf("login --remember: %+v", res)
	}
	r.run("", "use", "2")
	r.run("", "connect")
	res = r.run("", "autoconnect", "on")
	if res.exit != ExitOK || !strings.Contains(res.stdout, "开机自动连接已开启") || strings.Contains(res.stdout, "尚未成功连接过线路") {
		t.Fatalf("autoconnect on: %+v", res)
	}
	res = r.run("", "status")
	if !strings.Contains(res.stdout, "记住账号：已开启（仅 root 可读）") || !strings.Contains(res.stdout, "开机自动连接：已开启") {
		t.Fatalf("status: %s", res.stdout)
	}
	if res := r.run("", "autoconnect", "off", "--json"); res.exit != ExitOK || decodeJSON(t, res.stdout)["autoconnect"] != false {
		t.Fatalf("autoconnect off: %+v", res)
	}
	if res := r.run("", "autoconnect", "maybe"); res.exit != ExitUsage {
		t.Fatalf("autoconnect maybe: %+v", res)
	}
	r.run("", "logout")
	if res := r.run("", "status", "--json"); decodeJSON(t, res.stdout)["remembered"] != false {
		t.Fatalf("logout kept the remembered account: %s", res.stdout)
	}
}

// L4-06: every exit code of the table, each from the situation that produces it.
func TestExitCodes(t *testing.T) {
	r := newRig(t)
	cases := []struct {
		name string
		want int
		code string
		run  func() result
	}{
		{"ok", ExitOK, "", func() result { return r.run("", "status") }},
		{"usage: unknown command", ExitUsage, "usage", func() result { return r.run("", "frobnicate", "--json") }},
		{"usage: unknown option", ExitUsage, "usage", func() result { return r.run("", "status", "--password", "x", "--json") }},
		{"usage: password on the command line is not an option", ExitUsage, "usage", func() result {
			return r.run("", "login", "--email", "a@b.c", "--password="+password, "--json")
		}},
		{"usage: missing argument", ExitUsage, "usage", func() result { return r.run("", "use", "--json") }},
		{"usage: --password-stdin needs --email", ExitUsage, "usage", func() result { return r.run(password, "login", "--password-stdin", "--json") }},
		{"usage: empty password", ExitUsage, "password_required", func() result {
			return r.run("\n", "login", "--email", testapi.Email, "--password-stdin", "--json")
		}},
		{"usage: no terminal for the password", ExitUsage, "no_terminal", func() result {
			return r.runWith(func(e *Env) { e.ReadSecret = func(string) (string, error) { return "", fail("no_terminal") } }, "", "login", "--email", testapi.Email, "--json")
		}},
		{"not signed in", ExitNotSignedIn, "not_signed_in", func() result { return r.run("", "nodes", "--json") }},
		{"refused: wrong password", ExitRefused, "invalid_credentials", func() result {
			return r.run("wrong\n", "login", "--email", testapi.Email, "--password-stdin", "--json")
		}},
		{"network: the service is unreachable", ExitNetwork, "network_unreachable", func() result {
			r.offline.Store(true)
			defer r.offline.Store(false)
			return r.run(password+"\n", "login", "--email", testapi.Email, "--password-stdin", "--json")
		}},
		{"daemon unreachable", ExitDaemon, "daemon_unreachable", func() result {
			return r.runWith(func(e *Env) { e.Dial = func() (net.Conn, error) { return nil, errors.New("connection refused") } }, "", "status", "--json")
		}},
		{"version mismatch", ExitVersion, "version_mismatch", func() result {
			return r.runWith(func(e *Env) { e.Version = "1.2.2" }, "", "status", "--json")
		}},
		{"permission: another user owns the session", ExitPermission, "owner_busy", func() result {
			r.login(t)
			r.peer.Store(otherPeer)
			defer r.peer.Store(userPeer)
			return r.run("", "status", "--json")
		}},
		{"permission: a program that is not installed", ExitPermission, "peer_rejected", func() result {
			r.peer.Store(linuxd.Peer{PID: 4005, UID: 1000, GID: 977, Exe: "/home/user/asterlink"})
			defer r.peer.Store(userPeer)
			return r.run("", "status", "--json")
		}},
		{"permission: not root and not in the group", ExitPermission, "unauthorized", func() result {
			r.peer.Store(linuxd.Peer{PID: 4006, UID: 1002, GID: 100, Exe: linuxd.CLIPath})
			defer r.peer.Store(userPeer)
			return r.run("", "status", "--json")
		}},
		{"failure: this machine cannot connect", ExitFailure, "tun_in_use", func() result {
			r.run("", "use", "1")
			r.engine.busy.Store(true)
			defer r.engine.busy.Store(false)
			return r.run("", "connect", "--json")
		}},
	}
	seen := map[int]bool{}
	for _, c := range cases {
		res := c.run()
		if res.exit != c.want {
			t.Errorf("%s: exit %d, want %d (%+v)", c.name, res.exit, c.want, res)
			continue
		}
		seen[c.want] = true
		if c.want == ExitOK {
			continue
		}
		if !strings.HasPrefix(strings.TrimSpace(res.stdout), "{") {
			t.Errorf("%s: no JSON: %+v", c.name, res)
			continue
		}
		got := decodeJSON(t, res.stdout)
		if got["ok"] != false || got["code"] != c.code || int(got["exit"].(float64)) != c.want || len(got) != 3 {
			t.Errorf("%s: --json %v, want only ok=false, code=%s, exit=%d", c.name, got, c.code, c.want)
		}
	}
	for exit, name := range ExitCodes {
		if !seen[exit] {
			t.Errorf("exit code %d (%s) is not covered", exit, name)
		}
	}
}

// Text mode prints the Core's Chinese sentence for the code (D9) on standard error.
func TestErrorsUseTheCoreWording(t *testing.T) {
	r := newRig(t)
	res := r.run("wrong\n", "login", "--email", testapi.Email, "--password-stdin")
	if res.exit != ExitRefused || strings.TrimSpace(res.stderr) != apiclient.Message("invalid_credentials") || res.stdout != "" {
		t.Fatalf("%+v", res)
	}
	res = r.runWith(func(e *Env) { e.Dial = func() (net.Conn, error) { return nil, errors.New("x") } }, "", "status")
	if res.exit != ExitDaemon || strings.TrimSpace(res.stderr) != apiclient.Message("daemon_unreachable") {
		t.Fatalf("%+v", res)
	}
	if res := r.run("", "help"); res.exit != ExitOK || res.stdout != Help {
		t.Fatalf("help: %+v", res)
	}
	if res := r.run(""); res.exit != ExitUsage || !strings.Contains(res.stderr, "用法: asterlink") {
		t.Fatalf("no command: %+v", res)
	}
}

func TestStatusWatchStopsOnInterrupt(t *testing.T) {
	r := newRig(t)
	stop := make(chan struct{})
	time.AfterFunc(200*time.Millisecond, func() { close(stop) })
	res := r.runWith(func(e *Env) { e.Interrupt = stop }, "", "status", "--watch", "--json")
	lines := strings.Split(strings.TrimSpace(res.stdout), "\n")
	if res.exit != ExitOK || len(lines) < 3 {
		t.Fatalf("watch: %d lines, %+v", len(lines), res)
	}
	for _, line := range lines {
		decodeJSON(t, line)
	}
}

func TestDiagnose(t *testing.T) {
	r := newRig(t)
	res := r.run("", "diagnose")
	for _, want := range []string{"AsterLink 诊断信息", "应用版本: " + version, "系统版本: Test Linux 1（Linux 6.8.0，amd64）", "后台服务: 运行中（" + version + "）",
		"错误码: 无", "运行权限: 正常", "DNS 设置: 正常（resolv.conf 文件）", "其他网络加速工具: 异常：" + apiclient.Message("vpn_conflict"), "防火墙: 未发现", "发现 1 项问题"} {
		if !strings.Contains(res.stdout, want) {
			t.Fatalf("diagnose lacks %q:\n%s", want, res.stdout)
		}
	}
	res = r.runWith(func(e *Env) {
		e.Dial = func() (net.Conn, error) { return nil, errors.New("x") }
		e.System = func() string { return "Local Linux" }
	}, "", "diagnose")
	if res.exit != ExitDaemon || !strings.Contains(res.stdout, "系统版本: Local Linux") || !strings.Contains(res.stdout, "后台服务: "+apiclient.Message("daemon_unreachable")) {
		t.Fatalf("diagnose without the daemon: %+v", res)
	}
}

func TestPick(t *testing.T) {
	nodes := []Node{{ID: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", Name: "HK 1"}, {ID: "b", Name: "2"}}
	for wanted, id := range map[string]string{"1": nodes[0].ID, "hk 1": nodes[0].ID, nodes[0].ID: nodes[0].ID, "2": "b", "01": "", "3": "", "": ""} {
		got := pick(nodes, wanted)
		if (got == nil) != (id == "") || (got != nil && got.ID != id) {
			t.Errorf("pick(%q) = %+v, want %q", wanted, got, id)
		}
	}
	if Rate(1000) != "1×" || Rate(500) != "0.5×" || Rate(1250) != "1.25×" || Bytes(3<<20) != "3.00 MB" || Bytes(512) != "512 B" {
		t.Fatal("formatting")
	}
}
