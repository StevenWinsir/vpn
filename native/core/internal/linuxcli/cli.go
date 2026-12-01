package linuxcli

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"strconv"
	"strings"
	"time"

	"asterlink/core/internal/apiclient"
)

// Env is everything the command line touches; cmd/asterlink fills it from the real machine, the
// tests from fakes.
type Env struct {
	Version string
	Args    []string
	Stdin   io.Reader
	Stdout  io.Writer
	Stderr  io.Writer
	// StdinTerminal / StdoutTerminal: the streams are a terminal (prompts, screen refresh).
	StdinTerminal, StdoutTerminal bool
	Dial                          Dialer
	// ReadSecret reads a line from the controlling terminal without echo; a Failure "no_terminal"
	// when there is none.
	ReadSecret func(prompt string) (string, error)
	Now        func() time.Time
	// System describes this machine when the daemon cannot ("Ubuntu 24.04.1 LTS (Linux 6.8.0, amd64)").
	System func() string
	// Interrupt is closed on Ctrl+C (status --watch ends cleanly).
	Interrupt <-chan struct{}
	// Intervals; zero means the defaults (2 s watch, 1 s progress, 10 s catalog wait).
	WatchInterval, PollInterval, CatalogWait time.Duration
}

// Help is the usage text (scanned by scripts/test-app-copy.py like every user-visible line).
const Help = "用法: asterlink <命令> [选项]\n" +
	"\n" +
	"命令:\n" +
	"  login                 登录账号\n" +
	"      --email <邮箱>      不在终端中询问邮箱\n" +
	"      --password-stdin  从标准输入读取密码（供脚本使用，不支持在命令中直接写密码）\n" +
	"      --remember        记住账号：登录到期后自动重新登录，并可开启开机自动连接\n" +
	"  status [--watch]      查看账号、套餐、剩余流量与连接状态（--watch 持续刷新）\n" +
	"  nodes                 查看线路列表\n" +
	"  use <线路>            选择线路（序号、名称或线路编号）\n" +
	"  connect               连接\n" +
	"  disconnect            断开连接\n" +
	"  refresh               同步线路列表\n" +
	"  logout                退出登录，同时清除记住的账号\n" +
	"  autoconnect on|off    开机后自动连接上次使用的线路（需先使用 login --remember 登录）\n" +
	"  diagnose              输出诊断信息与本机检查结果\n" +
	"  version               显示版本号\n" +
	"  help                  显示本帮助\n" +
	"\n" +
	"每个命令都可加 --json，输出机器可读的结果。\n"

type command struct {
	name  string
	flags map[string]bool // flag -> takes a value
	args  int             // positional arguments (exactly)
	run   func(*session) int
}

var commands = map[string]command{
	"login":       {name: "login", flags: map[string]bool{"--email": true, "--password-stdin": false, "--remember": false}, run: (*session).login},
	"status":      {name: "status", flags: map[string]bool{"--watch": false}, run: (*session).status},
	"nodes":       {name: "nodes", run: (*session).nodes},
	"use":         {name: "use", args: 1, run: (*session).use},
	"connect":     {name: "connect", run: (*session).connect},
	"disconnect":  {name: "disconnect", run: (*session).disconnect},
	"refresh":     {name: "refresh", run: (*session).refresh},
	"logout":      {name: "logout", run: (*session).logout},
	"autoconnect": {name: "autoconnect", args: 1, run: (*session).autoconnect},
	"diagnose":    {name: "diagnose", run: (*session).diagnose},
	"version":     {name: "version", run: (*session).version},
	"help":        {name: "help", run: (*session).help},
}

// session is one invocation.
type session struct {
	env   Env
	json  bool
	flags map[string]string
	args  []string
	conn  Conn
	hello Status
}

// Run executes one command line and returns its exit code.
func Run(env Env) int {
	if env.Now == nil {
		env.Now = time.Now
	}
	if env.WatchInterval <= 0 {
		env.WatchInterval = 2 * time.Second
	}
	if env.PollInterval <= 0 {
		env.PollInterval = time.Second
	}
	if env.CatalogWait <= 0 {
		env.CatalogWait = 10 * time.Second
	}
	s := &session{env: env, flags: map[string]string{}}
	args := env.Args
	if len(args) == 0 {
		fmt.Fprint(env.Stderr, Help)
		return ExitUsage
	}
	name := args[0]
	switch name {
	case "--help", "-h":
		name = "help"
	case "--version", "-V":
		name = "version"
	}
	// --json applies to whatever goes wrong, also a bad option before it.
	s.json = contains(args[1:], "--json")
	cmd, known := commands[name]
	if !known {
		return s.failUsage()
	}
	for i := 1; i < len(args); i++ {
		arg := args[i]
		if arg == "--json" {
			s.json = true
			continue
		}
		if strings.HasPrefix(arg, "--") {
			flag, value, inline := strings.Cut(arg, "=")
			takes, ok := cmd.flags[flag]
			if !ok || (inline && !takes) {
				return s.failUsage()
			}
			if takes && !inline {
				if i+1 >= len(args) {
					return s.failUsage()
				}
				i++
				value = args[i]
			}
			s.flags[flag] = value
			continue
		}
		s.args = append(s.args, arg)
	}
	if len(s.args) != cmd.args {
		return s.failUsage()
	}
	defer func() {
		if s.conn != nil {
			s.conn.Close()
		}
	}()
	return cmd.run(s)
}

func contains(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}

// ---- output ---------------------------------------------------------------------------------------

func (s *session) printJSON(v map[string]any) {
	data, _ := json.Marshal(v)
	fmt.Fprintln(s.env.Stdout, string(data))
}

func (s *session) println(text string) {
	if !s.json {
		fmt.Fprintln(s.env.Stdout, text)
	}
}

// failCode reports a stable code: the Core's Chinese sentence on standard error, or the code alone
// in JSON. It returns the exit code.
func (s *session) failCode(code string) int {
	exit := ExitFor(code)
	if exit == ExitOK {
		exit = ExitFailure
	}
	if s.json {
		s.printJSON(map[string]any{"ok": false, "code": code, "exit": exit})
	} else {
		fmt.Fprintln(s.env.Stderr, apiclient.Message(code))
	}
	return exit
}

func (s *session) fail(err error) int { return s.failCode(CodeOf(err)) }

func (s *session) failUsage() int {
	exit := s.failCode("usage")
	if !s.json {
		fmt.Fprint(s.env.Stderr, "\n"+Help)
	}
	return exit
}

// ---- the daemon -----------------------------------------------------------------------------------

func (s *session) open() error {
	if s.conn != nil {
		return nil
	}
	if s.env.Dial == nil {
		return fail("daemon_unreachable")
	}
	conn, status, err := Open(s.env.Dial, s.env.Version)
	if err != nil {
		return err
	}
	s.conn, s.hello = conn, status
	return nil
}

func timeoutFor(command string) time.Duration {
	switch command {
	case "connect":
		return 110 * time.Second // the Core's own budget is 90 s
	case "login", "logout", "disconnect", "select_node", "refresh_catalog":
		return 60 * time.Second
	}
	return 20 * time.Second
}

// call runs one command and decodes its answer; a refused command is its Failure.
func (s *session) call(command string, payload any, generation uint64, out any) error {
	ctx, cancel := context.WithTimeout(context.Background(), timeoutFor(command))
	defer cancel()
	answer, err := s.conn.Call(ctx, command, payload, generation)
	if err != nil {
		return err
	}
	return Decode(answer, out)
}

func (s *session) snapshot() (Snapshot, error) {
	var snap Snapshot
	err := s.call("read_snapshot", nil, 0, &snap)
	return snap, err
}

func (s *session) daemonStatus() (Status, error) {
	var st Status
	err := s.call("daemon_status", nil, 0, &st)
	return st, err
}

// signedIn opens the connection and requires a session.
func (s *session) signedIn() (Snapshot, int) {
	if err := s.open(); err != nil {
		return Snapshot{}, s.fail(err)
	}
	snap, err := s.snapshot()
	if err != nil {
		return snap, s.fail(err)
	}
	if !snap.signedIn() {
		code := snap.lastError()
		if ExitFor(code) != ExitNotSignedIn {
			code = "not_signed_in"
		}
		return snap, s.failCode(code)
	}
	return snap, ExitOK
}

// withCatalog waits (bounded) for the first catalog after a login.
func (s *session) withCatalog(snap Snapshot) (Snapshot, error) {
	deadline := s.env.Now().Add(s.env.CatalogWait)
	for snap.CatalogRevision == "" && s.env.Now().Before(deadline) {
		time.Sleep(200 * time.Millisecond)
		next, err := s.snapshot()
		if err != nil {
			return snap, err
		}
		snap = next
	}
	return snap, nil
}

// ---- commands -------------------------------------------------------------------------------------

func (s *session) help() int {
	fmt.Fprint(s.env.Stdout, Help)
	return ExitOK
}

func (s *session) version() int {
	if s.json {
		s.printJSON(map[string]any{"ok": true, "version": s.env.Version})
	} else {
		fmt.Fprintln(s.env.Stdout, "AsterLink "+s.env.Version)
	}
	return ExitOK
}

// readLine reads one line of a stream, without the line end.
func readLine(r io.Reader, limit int) (string, error) {
	reader := bufio.NewReaderSize(io.LimitReader(r, int64(limit)), 256)
	line, err := reader.ReadString('\n')
	if err != nil && err != io.EOF {
		return "", err
	}
	return strings.TrimRight(line, "\r\n"), nil
}

func (s *session) login() int {
	_, fromStdin := s.flags["--password-stdin"]
	_, remember := s.flags["--remember"]
	email := strings.TrimSpace(s.flags["--email"])
	if email == "" {
		if fromStdin || !s.env.StdinTerminal {
			// Standard input carries the password (or is not a person): the address must be an option.
			return s.failUsage()
		}
		fmt.Fprint(s.env.Stderr, "邮箱: ")
		line, err := readLine(s.env.Stdin, 512)
		if err != nil {
			return s.failCode("usage")
		}
		email = strings.TrimSpace(line)
	}
	if email == "" {
		return s.failUsage()
	}
	var password string
	if fromStdin {
		line, err := readLine(s.env.Stdin, 4096)
		if err != nil {
			return s.failCode("password_required")
		}
		password = line
	} else {
		if s.env.ReadSecret == nil {
			return s.failCode("no_terminal")
		}
		secret, err := s.env.ReadSecret("密码: ")
		if err != nil {
			return s.fail(err)
		}
		password = secret
	}
	if password == "" {
		return s.failCode("password_required")
	}
	if err := s.open(); err != nil {
		return s.fail(err)
	}
	if remember {
		// Armed before the login: the daemon keeps the credentials only if the server accepts them.
		if err := s.call("daemon_remember", map[string]bool{"on": true}, 0, nil); err != nil {
			return s.fail(err)
		}
	}
	var snap Snapshot
	err := s.call("login", map[string]string{"email": email, "password": password, "api_base": s.hello.APIBase,
		"channel": s.hello.Channel, "device_id": s.hello.DeviceID, "app_version": s.env.Version}, 0, &snap)
	password = ""
	if err != nil {
		return s.fail(err)
	}
	if code := snap.actionError(); code != "" {
		return s.failCode(code)
	}
	remembered := false
	if st, err := s.daemonStatus(); err == nil && st.Unattended != nil {
		remembered = st.Unattended.Remembered
	}
	if s.json {
		s.printJSON(map[string]any{"ok": true, "state": snap.State, "remembered": remembered})
		return ExitOK
	}
	who := email
	if snap.User != nil && snap.User.Email != "" {
		who = snap.User.Email
	}
	s.println("登录成功：" + who)
	if e := snap.Entitlement; e != nil && e.PlanName != "" {
		s.println("套餐：" + e.PlanName + "（到期时间 " + date(e.SubscriptionExpiresAt) + "）")
	}
	switch {
	case remember && remembered:
		s.println("已记住账号：登录到期后将自动重新登录。可执行 asterlink autoconnect on 开启开机自动连接。")
	case remember:
		fmt.Fprintln(s.env.Stderr, "未能记住账号，本次登录不受影响；登录到期后需要重新登录。")
	}
	if e := snap.Entitlement; e != nil && !e.AccountAuthorized && e.Reason != "" {
		s.println(apiclient.Message(e.Reason))
	}
	return ExitOK
}

func (s *session) statusView(snap Snapshot, st Status) map[string]any {
	view := map[string]any{"ok": true, "state": snap.State, "signed_in": snap.signedIn(), "error_code": snap.lastError()}
	if snap.User != nil {
		view["account"] = snap.User.Email
	}
	if e := snap.Entitlement; e != nil {
		view["plan"] = e.PlanName
		view["subscription_expires_at"] = e.SubscriptionExpiresAt
		view["can_connect"] = e.CanConnect
		view["reason"] = e.Reason
		view["total_bytes"] = e.TotalBytes
	}
	if m := snap.Metering; m != nil {
		view["remaining_bytes_confirmed"] = m.ConfirmedRemainingBytes
		view["remaining_bytes_estimated"] = m.EstimatedRemainingBytes
		view["upload_bytes"] = m.UploadBytes
		view["download_bytes"] = m.DownloadBytes
		view["upload_bytes_per_second"] = m.UploadRate
		view["download_bytes_per_second"] = m.DownloadRate
		view["usage_pending"] = m.Pending
	}
	if n := snap.selected(); n != nil {
		view["line"] = map[string]any{"id": n.ID, "name": n.Name, "region": n.Region, "line_type": n.LineType, "rate_permille": n.RatePermille}
	}
	view["session_mode"] = st.SessionMode
	if u := st.Unattended; u != nil {
		view["remembered"], view["autoconnect"], view["unattended_error"] = u.Remembered, u.AutoConnect, u.LastError
		view["remember_protection"] = u.Protection
	}
	return view
}

func (s *session) renderStatus(snap Snapshot, st Status) string {
	var b strings.Builder
	line := func(label, value string) { b.WriteString(label + "：" + value + "\n") }
	if !snap.signedIn() {
		line("账号", "未登录")
	} else {
		if snap.User != nil {
			line("账号", snap.User.Email)
		}
		if e := snap.Entitlement; e != nil {
			plan := e.PlanName
			if plan == "" {
				plan = "暂无可用套餐"
			}
			line("套餐", plan+"（到期时间 "+date(e.SubscriptionExpiresAt)+"）")
		}
		if m := snap.Metering; m != nil {
			remaining := Bytes(m.ConfirmedRemainingBytes) + "（已确认）"
			if m.EstimatedRemainingBytes != m.ConfirmedRemainingBytes {
				remaining += "，约 " + Bytes(m.EstimatedRemainingBytes) + "（含尚未确认的用量）"
			}
			line("剩余流量", remaining)
		}
	}
	line("连接状态", stateText(snap.State))
	if n := snap.selected(); n != nil {
		line("当前线路", n.Name+"（"+n.Region+"，"+lineLabel(n.LineType)+"，线路倍率 "+Rate(n.RatePermille)+"）")
	} else if snap.signedIn() {
		line("当前线路", "未选择")
	}
	if m := snap.Metering; m != nil && snap.State == "connected" {
		line("本次用量", "上传 "+Bytes(m.UploadBytes)+"，下载 "+Bytes(m.DownloadBytes))
		line("当前速度", "上传 "+Bytes(m.UploadRate)+"/s，下载 "+Bytes(m.DownloadRate)+"/s")
	}
	if u := st.Unattended; u != nil {
		switch {
		case u.Damaged:
			line("记住账号", apiclient.Message("unattended_damaged"))
		case u.Remembered && u.Protection == "systemd-creds":
			line("记住账号", "已开启（加密保存）")
		case u.Remembered:
			line("记住账号", "已开启（仅 root 可读）")
		default:
			line("记住账号", "未开启")
		}
		line("开机自动连接", map[bool]string{true: "已开启", false: "未开启"}[u.AutoConnect && u.Remembered])
		if u.LastError != "" {
			line("自动登录", apiclient.Message(u.LastError))
		}
	}
	if code := snap.lastError(); code != "" {
		line("提示", apiclient.Message(code))
	} else if e := snap.Entitlement; e != nil && snap.signedIn() && !e.AccountAuthorized && e.Reason != "" {
		line("提示", apiclient.Message(e.Reason))
	}
	return b.String()
}

func (s *session) status() int {
	_, watch := s.flags["--watch"]
	if err := s.open(); err != nil {
		return s.fail(err)
	}
	for {
		snap, err := s.snapshot()
		var st Status
		if err == nil {
			st, err = s.daemonStatus()
		}
		if err != nil {
			code := CodeOf(err)
			if code == "owner_busy" && !watch {
				return s.failCode(code)
			}
			if !watch {
				return s.fail(err)
			}
			s.failCode(code)
		} else if s.json {
			s.printJSON(s.statusView(snap, st))
		} else {
			if watch && s.env.StdoutTerminal {
				fmt.Fprint(s.env.Stdout, "\033[H\033[2J")
			}
			fmt.Fprint(s.env.Stdout, s.renderStatus(snap, st))
			if watch {
				fmt.Fprintln(s.env.Stdout, "（每 "+strconv.Itoa(int(s.env.WatchInterval/time.Second))+" 秒刷新，按 Ctrl+C 结束）")
			}
		}
		if !watch {
			return ExitOK
		}
		select {
		case <-s.env.Interrupt:
			return ExitOK
		case <-time.After(s.env.WatchInterval):
		}
	}
}

func (s *session) nodes() int {
	snap, exit := s.signedIn()
	if exit != ExitOK {
		return exit
	}
	snap, err := s.withCatalog(snap)
	if err != nil {
		return s.fail(err)
	}
	if s.json {
		list := []map[string]any{}
		for i, n := range snap.Nodes {
			list = append(list, map[string]any{"index": i + 1, "id": n.ID, "name": n.Name, "region": n.Region, "line_type": n.LineType,
				"rate_permille": n.RatePermille, "selected": n.ID == snap.SelectedNodeID})
		}
		s.printJSON(map[string]any{"ok": true, "nodes": list, "synced": snap.CatalogRevision != ""})
		return ExitOK
	}
	if len(snap.Nodes) == 0 {
		switch {
		case snap.Entitlement != nil && !snap.Entitlement.AccountAuthorized:
			s.println("购买套餐后即可选择线路")
		case snap.CatalogRevision == "":
			s.println("正在同步线路…")
		default:
			s.println("暂无可用线路，请稍后刷新")
		}
		return ExitOK
	}
	for i, n := range snap.Nodes {
		mark := "  "
		if n.ID == snap.SelectedNodeID {
			mark = "* "
		}
		s.println(fmt.Sprintf("%s%2d  %s  %s  %s  线路倍率 %s", mark, i+1, n.Name, n.Region, lineLabel(n.LineType), Rate(n.RatePermille)))
	}
	s.println("（* 为当前线路；使用 asterlink use <序号或名称> 选择线路）")
	return ExitOK
}

// pick resolves "3", a line name (exact, any case) or a line id.
func pick(nodes []Node, wanted string) *Node {
	wanted = strings.TrimSpace(wanted)
	if i, err := strconv.Atoi(wanted); err == nil && i >= 1 && i <= len(nodes) && strconv.Itoa(i) == wanted {
		return &nodes[i-1]
	}
	for i := range nodes {
		if nodes[i].ID == wanted {
			return &nodes[i]
		}
	}
	for i := range nodes {
		if strings.EqualFold(nodes[i].Name, wanted) {
			return &nodes[i]
		}
	}
	return nil
}

func (s *session) use() int {
	snap, exit := s.signedIn()
	if exit != ExitOK {
		return exit
	}
	snap, err := s.withCatalog(snap)
	if err != nil {
		return s.fail(err)
	}
	node := pick(snap.Nodes, s.args[0])
	if node == nil {
		return s.failCode("node_not_found")
	}
	var after Snapshot
	if err := s.call("select_node", map[string]string{"node_id": node.ID, "catalog_revision": snap.CatalogRevision}, snap.Generation, &after); err != nil {
		return s.fail(err)
	}
	if code := after.actionError(); code != "" {
		return s.failCode(code)
	}
	if s.json {
		s.printJSON(map[string]any{"ok": true, "line": map[string]any{"id": node.ID, "name": node.Name}})
	} else {
		s.println("已选择线路：" + node.Name + "（" + lineLabel(node.LineType) + "，线路倍率 " + Rate(node.RatePermille) + "）")
		if after.State == "connected" {
			s.println("执行 asterlink connect 后切换到该线路。")
		}
	}
	return ExitOK
}

func (s *session) connect() int {
	snap, exit := s.signedIn()
	if exit != ExitOK {
		return exit
	}
	if snap.State == "connected" {
		if s.json {
			s.printJSON(map[string]any{"ok": true, "state": snap.State})
		} else {
			s.println(apiclient.Message("already_connected"))
		}
		return ExitOK
	}
	// The account's own verdict first, as the desktop apps show it instead of a Connect button (no plan, plan ended, data
	// used up): that, not a later consequence of it, is the reason the user can act on.
	if e := snap.Entitlement; e != nil && !e.AccountAuthorized && e.Reason != "" {
		return s.failCode(e.Reason)
	}
	type result struct {
		snap Snapshot
		err  error
	}
	done := make(chan result, 1)
	go func() {
		var after Snapshot
		err := s.call("connect", nil, snap.Generation, &after)
		done <- result{after, err}
	}()
	last := snap.State
	for {
		select {
		case r := <-done:
			if r.err != nil {
				return s.fail(r.err)
			}
			if code := r.snap.actionError(); code != "" {
				return s.failCode(code)
			}
			if r.snap.State != "connected" {
				code := r.snap.lastError()
				if code == "" {
					code = "tunnel_failed"
				}
				return s.failCode(code)
			}
			if s.json {
				line := map[string]any{}
				if n := r.snap.selected(); n != nil {
					line = map[string]any{"id": n.ID, "name": n.Name}
				}
				s.printJSON(map[string]any{"ok": true, "state": r.snap.State, "line": line})
			} else {
				name := ""
				if n := r.snap.selected(); n != nil {
					name = "：" + n.Name
				}
				s.println("已连接" + name)
			}
			return ExitOK
		case <-time.After(s.env.PollInterval):
			if now, err := s.snapshot(); err == nil && now.State != last {
				last = now.State
				if last == "preparing" || last == "connecting" {
					s.println(stateText(last))
				}
			}
		}
	}
}

func (s *session) disconnect() int {
	snap, exit := s.signedIn()
	if exit != ExitOK {
		return exit
	}
	was := snap.State
	var after Snapshot
	if err := s.call("disconnect", nil, snap.Generation, &after); err != nil {
		return s.fail(err)
	}
	if s.json {
		s.printJSON(map[string]any{"ok": true, "state": after.State})
	} else if was == "connected" || was == "connecting" || was == "preparing" {
		s.println("已断开连接")
	} else {
		s.println("当前未连接")
	}
	return ExitOK
}

func (s *session) refresh() int {
	snap, exit := s.signedIn()
	if exit != ExitOK {
		return exit
	}
	var after Snapshot
	if err := s.call("refresh_catalog", nil, snap.Generation, &after); err != nil {
		return s.fail(err)
	}
	if code := after.actionError(); code != "" {
		return s.failCode(code)
	}
	if s.json {
		s.printJSON(map[string]any{"ok": true, "lines": len(after.Nodes)})
	} else {
		s.println("线路列表已同步（共 " + strconv.Itoa(len(after.Nodes)) + " 条）")
	}
	return ExitOK
}

func (s *session) logout() int {
	if err := s.open(); err != nil {
		return s.fail(err)
	}
	snap, err := s.snapshot()
	if err != nil {
		return s.fail(err)
	}
	// Always sent, also without a session: it forgets a remembered account too.
	var after Snapshot
	if err := s.call("logout", nil, snap.Generation, &after); err != nil {
		return s.fail(err)
	}
	if s.json {
		s.printJSON(map[string]any{"ok": true, "state": after.State})
	} else if snap.signedIn() {
		s.println("已退出登录")
	} else {
		s.println("当前未登录")
	}
	return ExitOK
}

func (s *session) autoconnect() int {
	var on bool
	switch s.args[0] {
	case "on":
		on = true
	case "off":
	default:
		return s.failUsage()
	}
	if err := s.open(); err != nil {
		return s.fail(err)
	}
	var st Status
	if err := s.call("daemon_autoconnect", map[string]bool{"on": on}, 0, &st); err != nil {
		return s.fail(err)
	}
	if s.json {
		out := map[string]any{"ok": true, "autoconnect": on}
		if st.Unattended != nil {
			out["has_last_node"] = st.Unattended.HasLastNode
		}
		s.printJSON(out)
		return ExitOK
	}
	if !on {
		s.println("开机自动连接已关闭")
		return ExitOK
	}
	s.println("开机自动连接已开启：后台服务启动后将自动登录并连接上次使用的线路")
	if st.Unattended != nil && !st.Unattended.HasLastNode {
		s.println("尚未成功连接过线路，请先执行 asterlink connect 连接一次。")
	}
	return ExitOK
}

// Diagnosis is the daemon_diagnose answer (cmd/asterlinkd).
type Diagnosis struct {
	System string `json:"system"`
	Kernel string `json:"kernel"`
	Arch   string `json:"arch"`
	Checks []struct {
		Name  string `json:"name"`
		OK    bool   `json:"ok"`
		Code  string `json:"code"`
		Value string `json:"value"`
	} `json:"checks"`
}

var checkLabels = map[string]string{
	"privileges": "运行权限", "tun_device": "虚拟网卡", "kernel": "系统版本", "nftables": "网络过滤支持",
	"other_tunnels": "其他网络加速工具", "physical_network": "物理网络", "dns": "DNS 设置", "firewall": "防火墙",
}

var dnsLabels = map[string]string{"resolved": "systemd-resolved", "networkmanager": "NetworkManager", "static": "resolv.conf 文件"}

func (s *session) diagnose() int {
	now := s.env.Now()
	err := s.open()
	var snap Snapshot
	var diag Diagnosis
	daemonCode := CodeOf(err)
	if err == nil {
		if snap, err = s.snapshot(); err != nil && CodeOf(err) != "owner_busy" {
			daemonCode = CodeOf(err)
		}
		if derr := s.call("daemon_diagnose", nil, 0, &diag); derr != nil && daemonCode == "" {
			daemonCode = CodeOf(derr)
		}
	}
	system := diag.System
	if diag.Kernel != "" {
		system += "（Linux " + diag.Kernel + "，" + diag.Arch + "）"
	}
	if system == "" && s.env.System != nil {
		system = s.env.System()
	}
	errorCode := snap.lastError()
	if s.json {
		checks := []map[string]any{}
		for _, c := range diag.Checks {
			checks = append(checks, map[string]any{"name": c.Name, "ok": c.OK, "code": c.Code, "value": c.Value})
		}
		out := map[string]any{"ok": daemonCode == "", "time": now.UTC().Format(time.RFC3339), "app_version": s.env.Version, "system": system,
			"daemon": daemonCode == "", "daemon_version": s.hello.DaemonVersion, "state": snap.State, "error_code": errorCode, "checks": checks}
		if daemonCode != "" {
			out["code"] = daemonCode
		}
		s.printJSON(out)
		return ExitFor(daemonCode)
	}
	var b strings.Builder
	line := func(label, value string) { b.WriteString(label + ": " + value + "\n") }
	b.WriteString("AsterLink 诊断信息\n")
	line("时间", now.Local().Format("2006-01-02 15:04:05"))
	line("应用版本", s.env.Version)
	line("系统版本", system)
	if daemonCode == "" {
		line("后台服务", "运行中（"+s.hello.DaemonVersion+"）")
		line("连接状态", strings.TrimSuffix(stateText(snap.State), "…"))
	} else {
		line("后台服务", apiclient.Message(daemonCode))
	}
	if errorCode == "" {
		errorCode = "无"
	}
	line("错误码", errorCode)
	if len(diag.Checks) > 0 {
		b.WriteString("本机检查:\n")
		problems := 0
		for _, c := range diag.Checks {
			label := checkLabels[c.Name]
			if label == "" {
				label = c.Name
			}
			value := "正常"
			switch {
			case !c.OK:
				problems++
				value = "异常：" + apiclient.Message(c.Code)
			case c.Name == "other_tunnels":
				value = "未发现"
			case c.Name == "firewall":
				value = c.Value
				if value == "none" {
					value = "未发现"
				}
			case c.Name == "dns" && c.Value != "":
				value = "正常（" + dnsLabels[c.Value] + "）"
			case c.Name == "physical_network" && c.Value != "":
				value = "正常（" + c.Value + "）"
			}
			b.WriteString("  " + label + ": " + value + "\n")
		}
		if problems == 0 {
			b.WriteString("结论: 本机满足连接条件\n")
		} else {
			b.WriteString("结论: 发现 " + strconv.Itoa(problems) + " 项问题，请按提示处理后再连接\n")
		}
	}
	fmt.Fprint(s.env.Stdout, b.String())
	return ExitFor(daemonCode)
}
