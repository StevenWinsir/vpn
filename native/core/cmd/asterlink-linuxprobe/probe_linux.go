//go:build linux && !android

// Command asterlink-linuxprobe is the TEST-ONLY feasibility probe of handoff_linux.md round 1.
// It starts the pinned Mihomo TUN with the Core's own fixed template (engine.BuildConfig) plus
// one stack/route variant, and records what the Linux kernel ends up with: policy rules, route
// tables, nftables/iptables, links, addresses and resolv.conf, before, while up and after. It
// then measures forwarding through a controlled node, where DNS lookups go, and what is left
// behind. It never decides anything: round 2 reads the reports (docs/linux-tun-probe.md).
//
// It changes the network of the namespace it runs in, therefore it:
//   - refuses to run without root and the explicit --allow-network-changes flag;
//   - is meant to run inside a throw-away network namespace built by
//     scripts/test-native-linux.py --suite probe (never in a runner's or user's root namespace);
//   - reads the node credential from the test node's 0600 ready file, the sink access value from
//     ASTERLINK_PROBE_SINK_TOKEN, and prints neither;
//   - tears the tunnel down after --max-seconds whatever happens;
//   - is never part of a package (scripts/build-native-linux.py keeps it under tools/).
package main

import (
	"context"
	"crypto/rand"
	"encoding/binary"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"os"
	"os/exec"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/metacubex/mihomo/constant"
	"github.com/metacubex/mihomo/hub/executor"
	"github.com/metacubex/mihomo/listener"
	LC "github.com/metacubex/mihomo/listener/config"
	"github.com/metacubex/mihomo/tunnel"
	"github.com/metacubex/mihomo/tunnel/statistic"
	"gopkg.in/yaml.v3"

	"asterlink/core/internal/engine"
	"asterlink/core/internal/managed"
)

// variants are the TUN options round 2 has to choose between (handoff_linux.md 5.2, 5.7).
var variants = map[string]map[string]any{
	"system":          {"stack": "system"},
	"gvisor":          {"stack": "gvisor"},
	"mixed":           {"stack": "mixed"},
	"system-strict":   {"stack": "system", "strict-route": true},
	"gvisor-strict":   {"stack": "gvisor", "strict-route": true},
	"system-redirect": {"stack": "system", "auto-redirect": true},
}

// snapshotCommands are read-only views of the namespace's network state.
var snapshotCommands = [][]string{
	{"ip", "-4", "rule", "show"},
	{"ip", "-6", "rule", "show"},
	{"ip", "-4", "route", "show", "table", "all"},
	{"ip", "-6", "route", "show", "table", "all"},
	{"ip", "-o", "link", "show"},
	{"ip", "-o", "addr", "show"},
	{"nft", "list", "ruleset"},
	{"iptables-save"},
	{"ip6tables-save"},
}

type nodeReady struct {
	Listen     string `json:"listen"`
	SSPort     int    `json:"ss_port"`
	SSCipher   string `json:"ss_cipher"`
	SSPassword string `json:"ss_password"`
}

type check struct {
	OK       bool   `json:"ok"`
	Observed string `json:"observed"`
	Error    string `json:"error,omitempty"`
}

type change struct {
	Added   []string `json:"added,omitempty"`
	Removed []string `json:"removed,omitempty"`
}

type report struct {
	Started    string                       `json:"started"`
	Variant    string                       `json:"variant"`
	TunOptions map[string]any               `json:"tun_options"`
	Kernel     string                       `json:"kernel"`
	Device     string                       `json:"device"`
	StartError string                       `json:"start_error,omitempty"`
	Snapshots  map[string]map[string]string `json:"snapshots"`
	WhileUp    map[string]change            `json:"changes_while_up"`
	Leftovers  map[string]change            `json:"leftovers_after_stop"`
	Checks     map[string]check             `json:"checks"`
	Totals     map[string]int64             `json:"proxy_totals_bytes"`
	Finished   string                       `json:"finished"`
}

func main() {
	allow := flag.Bool("allow-network-changes", false, "confirm this network namespace may have its routes, rules and DNS changed")
	readyFile := flag.String("ready-file", "", "asterlink-testnode ready file (0600) naming the controlled node")
	variant := flag.String("variant", "system", "TUN variant: system, gvisor, mixed, system-strict, gvisor-strict, system-redirect")
	device := flag.String("device", "asterlink0", "TUN device name (the planned product name)")
	sinkPort := flag.Int("sink-port", 0, "port of asterlink-trafficsink on the node's loopback (reached as example.com through the node)")
	downloadBytes := flag.Int64("download-bytes", 32<<20, "bytes to fetch through the tunnel for the throughput sample")
	lanDNS := flag.String("lan-dns", "", "on-link resolver of this namespace (the 'router' DNS) for the leak check")
	output := flag.String("output", "", "new directory for report.json")
	hold := flag.Int("hold-seconds", 0, "after the checks, keep the tunnel up until <output>/release exists or this many seconds pass (the driver tests inbound connections meanwhile)")
	maxSeconds := flag.Int("max-seconds", 240, "hard upper bound for the whole run")
	flag.Parse()

	options, known := variants[*variant]
	switch {
	case !*allow:
		fail(2, "refusing: --allow-network-changes is required (run only inside a throw-away network namespace)")
	case os.Geteuid() != 0:
		fail(2, "refusing: root is required to create a TUN device")
	case !known:
		fail(2, "unknown --variant")
	case *readyFile == "" || *output == "" || *sinkPort <= 0 || *lanDNS == "":
		fail(2, "--ready-file, --output, --sink-port and --lan-dns are required")
	}
	token := os.Getenv("ASTERLINK_PROBE_SINK_TOKEN")
	if len(token) < 16 {
		fail(2, "the sink access value is missing from the environment")
	}
	if err := os.Mkdir(*output, 0o755); err != nil {
		fail(1, "output must be a new directory: "+err.Error())
	}
	node, err := readNode(*readyFile)
	if err != nil {
		fail(1, "cannot read the test node: "+err.Error())
	}

	r := &report{Started: now(), Variant: *variant, TunOptions: options, Kernel: kernel(), Snapshots: map[string]map[string]string{},
		Checks: map[string]check{}, Totals: map[string]int64{}}
	r.Snapshots["before"] = snapshot()
	beforeLinks := links()

	var once sync.Once
	stop := func() { once.Do(teardown) }
	timer := time.AfterFunc(time.Duration(*maxSeconds)*time.Second, func() {
		stop()
		fmt.Fprintln(os.Stderr, "probe exceeded --max-seconds; tunnel torn down")
		os.Exit(1)
	})
	defer timer.Stop()

	if err := start(node, options, *device); err != nil {
		r.StartError = err.Error()
	} else if name, err := waitDevice(beforeLinks, 15*time.Second); err != nil {
		r.StartError = err.Error()
	} else if time.Sleep(time.Second); !present(name) {
		// sing-tun creates the device before it starts the stack; a stack that cannot start (for
		// example gVisor missing from the build) closes it again and only logs the error.
		r.StartError = "the TUN device " + name + " came up and vanished: the stack did not start (see the probe log)"
	} else {
		r.Device = name // the second above also let sing-tun finish rules and routes
		r.Snapshots["while_up"] = snapshot()
		r.WhileUp = diff(r.Snapshots["before"], r.Snapshots["while_up"])
		measure(r, *sinkPort, token, *downloadBytes, *lanDNS)
		if *hold > 0 {
			ready := filepath.Join(*output, "ready")
			_ = os.WriteFile(ready, []byte(name+"\n"), 0o644)
			release := filepath.Join(*output, "release")
			deadline := time.Now().Add(time.Duration(*hold) * time.Second)
			for time.Now().Before(deadline) {
				if _, err := os.Stat(release); err == nil {
					break
				}
				time.Sleep(200 * time.Millisecond)
			}
		}
	}
	up, down := statistic.DefaultManager.TotalTraffic(true)
	r.Totals["upload"], r.Totals["download"] = up, down
	stop()
	waitGone(*device, 5*time.Second)
	time.Sleep(time.Second)
	r.Snapshots["after"] = snapshot()
	r.Leftovers = diff(r.Snapshots["before"], r.Snapshots["after"])
	r.Finished = now()

	data, _ := json.MarshalIndent(r, "", "  ")
	if err := os.WriteFile(filepath.Join(*output, "report.json"), data, 0o644); err != nil {
		fail(1, "cannot write the report: "+err.Error())
	}
	fmt.Printf("variant=%s device=%q start_error=%q leftovers=%d\n", r.Variant, r.Device, r.StartError, len(r.Leftovers))
}

func fail(code int, message string) {
	fmt.Fprintln(os.Stderr, message)
	os.Exit(code)
}

func now() string { return time.Now().UTC().Format(time.RFC3339) }

func kernel() string {
	data, _ := os.ReadFile("/proc/sys/kernel/osrelease")
	return strings.TrimSpace(string(data))
}

func readNode(path string) (nodeReady, error) {
	info, err := os.Stat(path)
	if err != nil {
		return nodeReady{}, err
	}
	if info.Mode().Perm()&0o077 != 0 {
		return nodeReady{}, errors.New("ready file must be private (0600)")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nodeReady{}, err
	}
	var n nodeReady
	if err := json.Unmarshal(data, &n); err != nil || n.SSPort <= 0 || n.SSPassword == "" || net.ParseIP(n.Listen) == nil {
		return nodeReady{}, errors.New("ready file is incomplete")
	}
	return n, nil
}

// start applies the Core's fixed template for this node, with the variant's TUN options and the
// planned device name on top, and creates the TUN exactly as engine.Start does on the desktops.
func start(node nodeReady, options map[string]any, device string) error {
	profile := managed.Profile{Proxy: map[string]any{
		"name": "probe", "type": "ss", "server": node.Listen, "port": node.SSPort,
		"cipher": node.SSCipher, "password": node.SSPassword, "udp": true,
	}}
	base, err := engine.BuildConfig(profile)
	if err != nil {
		return err
	}
	var document map[string]any
	if err := yaml.Unmarshal(base, &document); err != nil {
		return err
	}
	tun, _ := document["tun"].(map[string]any)
	if tun == nil {
		return errors.New("template has no tun section")
	}
	for key, value := range options {
		tun[key] = value
	}
	tun["device"] = device
	data, err := yaml.Marshal(document)
	if err != nil {
		return err
	}
	home, err := os.MkdirTemp("", "asterlink-linuxprobe-")
	if err != nil {
		return err
	}
	constant.SetHomeDir(home)
	cfg, err := executor.ParseWithBytes(data)
	if err != nil {
		return fmt.Errorf("pinned core rejected the template: %w", err)
	}
	executor.ApplyConfig(cfg, true)
	listener.ReCreateTun(cfg.General.Tun, tunnel.Tunnel)
	return nil
}

// teardown mirrors engine.stopLocked: no new flows, the TUN listener closed, flows closed.
func teardown() {
	tunnel.OnSuspend()
	listener.ReCreateTun(LC.Tun{}, tunnel.Tunnel)
	statistic.DefaultManager.Range(func(c statistic.Tracker) bool {
		_ = c.Close()
		return true
	})
	executor.Shutdown()
}

func links() map[string]bool {
	found := map[string]bool{}
	interfaces, _ := net.Interfaces()
	for _, i := range interfaces {
		found[i.Name] = true
	}
	return found
}

func waitDevice(before map[string]bool, limit time.Duration) (string, error) {
	deadline := time.Now().Add(limit)
	for time.Now().Before(deadline) {
		interfaces, _ := net.Interfaces()
		for _, i := range interfaces {
			if !before[i.Name] && i.Flags&net.FlagUp != 0 {
				return i.Name, nil
			}
		}
		time.Sleep(250 * time.Millisecond)
	}
	return "", errors.New("no new TUN device came up")
}

func present(name string) bool {
	i, err := net.InterfaceByName(name)
	return err == nil && i.Flags&net.FlagUp != 0
}

func waitGone(name string, limit time.Duration) {
	deadline := time.Now().Add(limit)
	for time.Now().Before(deadline) {
		if _, err := net.InterfaceByName(name); err != nil {
			return
		}
		time.Sleep(150 * time.Millisecond)
	}
}

func snapshot() map[string]string {
	out := map[string]string{}
	for _, command := range snapshotCommands {
		key := strings.Join(command, " ")
		if _, err := exec.LookPath(command[0]); err != nil {
			out[key] = "unavailable: not installed"
			continue
		}
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		text, err := exec.CommandContext(ctx, command[0], command[1:]...).CombinedOutput()
		cancel()
		if err != nil {
			out[key] = "unavailable: " + strings.TrimSpace(string(text)+" "+err.Error())
			continue
		}
		out[key] = string(text)
	}
	resolv, err := os.ReadFile("/etc/resolv.conf")
	if err != nil {
		out["/etc/resolv.conf"] = "unavailable: " + err.Error()
	} else {
		out["/etc/resolv.conf"] = string(resolv)
	}
	return out
}

// volatile lines carry counters or timers that change without any configuration change.
func normalise(line string) string {
	line = strings.TrimSpace(line)
	if strings.HasPrefix(line, "#") || strings.HasPrefix(line, ":") && strings.Contains(line, "[") {
		return "" // iptables-save comments and chain counters
	}
	for _, cut := range []string{" expires ", " valid_lft ", " preferred_lft "} {
		if i := strings.Index(line, cut); i >= 0 {
			line = line[:i]
		}
	}
	return line
}

func diff(before, after map[string]string) map[string]change {
	changes := map[string]change{}
	for key, now := range after {
		was := lineSet(before[key])
		is := lineSet(now)
		var c change
		for line := range is {
			if !was[line] {
				c.Added = append(c.Added, line)
			}
		}
		for line := range was {
			if !is[line] {
				c.Removed = append(c.Removed, line)
			}
		}
		if len(c.Added)+len(c.Removed) > 0 {
			sort.Strings(c.Added)
			sort.Strings(c.Removed)
			changes[key] = c
		}
	}
	return changes
}

func lineSet(text string) map[string]bool {
	set := map[string]bool{}
	for _, line := range strings.Split(text, "\n") {
		if n := normalise(line); n != "" {
			set[n] = true
		}
	}
	return set
}

// measure runs the checks while the tunnel is up. Every result is an observation.
func measure(r *report, sinkPort int, token string, downloadBytes int64, lanDNS string) {
	fakeIP := netip.MustParsePrefix("198.18.0.0/15")
	classify := func(addresses []netip.Addr) string {
		if len(addresses) == 0 {
			return "no answer"
		}
		if fakeIP.Contains(addresses[0]) {
			return "tunnel (fake-ip " + addresses[0].String() + ")"
		}
		return "outside the tunnel (" + addresses[0].String() + ")"
	}

	// The system resolver path (Go's own resolver reads this namespace's resolv.conf).
	ctx, cancel := context.WithTimeout(context.Background(), 6*time.Second)
	found, err := net.DefaultResolver.LookupNetIP(ctx, "ip4", "example.com")
	cancel()
	r.Checks["dns_system_resolver"] = observation(err == nil && len(found) > 0 && fakeIP.Contains(found[0]), classify(found), err)

	// A direct query to the on-link 'router' resolver: does dns-hijack see it, or does it leave
	// through the physical interface (handoff_linux.md 5.4)?
	answer, err := queryA(lanDNS, "leak-check.example.com")
	r.Checks["dns_lan_resolver_direct"] = observation(err == nil && len(answer) > 0 && fakeIP.Contains(answer[0]), classify(answer), err)

	// A direct query to a public resolver, which this namespace cannot reach except through the
	// tunnel's hijack.
	answer, err = queryA("1.1.1.1", "public-check.example.com")
	r.Checks["dns_public_resolver_direct"] = observation(err == nil && len(answer) > 0 && fakeIP.Contains(answer[0]), classify(answer), err)

	// Forwarding through the node, with a throughput sample. The name is resolved by the
	// tunnel's own resolver (engine.TunnelDNS, inside the TUN subnet), so this check does not
	// depend on whether the system resolver was captured: that is the separate question above.
	target, err := queryA(engine.TunnelDNS, "example.com")
	if err != nil || len(target) == 0 || !fakeIP.Contains(target[0]) {
		r.Checks["forward_download"] = observation(false, "the tunnel resolver gave "+classify(target), err)
		return
	}
	client := &http.Client{Timeout: 90 * time.Second, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}
	url := fmt.Sprintf("http://%s:%d/down?bytes=%d&t=%s", target[0], sinkPort, downloadBytes, token)
	began := time.Now()
	response, err := client.Get(url)
	if err != nil {
		r.Checks["forward_download"] = observation(false, "", redact(err, token))
		return
	}
	got, err := io.Copy(io.Discard, response.Body)
	response.Body.Close()
	seconds := time.Since(began).Seconds()
	ok := err == nil && response.StatusCode == http.StatusOK && got == downloadBytes
	mbps := 0.0
	if seconds > 0 {
		mbps = float64(got) * 8 / seconds / 1e6
	}
	r.Checks["forward_download"] = observation(ok, fmt.Sprintf("HTTP %d, %d of %d bytes in %.2fs (%.0f Mbit/s)", response.StatusCode, got, downloadBytes, seconds, mbps), redact(err, token))
}

func observation(ok bool, observed string, err error) check {
	c := check{OK: ok, Observed: observed}
	if err != nil {
		c.Error = err.Error()
	}
	return c
}

func redact(err error, token string) error {
	if err == nil {
		return nil
	}
	return errors.New(strings.ReplaceAll(err.Error(), token, "<sink>"))
}

// queryA sends one UDP A query to server:53 and returns the A records of the answer.
func queryA(server, name string) ([]netip.Addr, error) {
	conn, err := net.DialTimeout("udp", net.JoinHostPort(server, "53"), 3*time.Second)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(4 * time.Second))
	id := make([]byte, 2)
	_, _ = rand.Read(id)
	packet := append([]byte{id[0], id[1], 0x01, 0x00, 0, 1, 0, 0, 0, 0, 0, 0}, encodeName(name)...)
	packet = append(packet, 0, 1, 0, 1)
	if _, err := conn.Write(packet); err != nil {
		return nil, err
	}
	buf := make([]byte, 1500)
	n, err := conn.Read(buf)
	if err != nil {
		return nil, err
	}
	return parseA(buf[:n], id)
}

func encodeName(name string) []byte {
	var out []byte
	for _, label := range strings.Split(strings.TrimSuffix(name, "."), ".") {
		out = append(out, byte(len(label)))
		out = append(out, label...)
	}
	return append(out, 0)
}

func skipName(msg []byte, i int) (int, error) {
	for i < len(msg) {
		l := int(msg[i])
		switch {
		case l == 0:
			return i + 1, nil
		case l&0xC0 == 0xC0:
			return i + 2, nil
		default:
			i += 1 + l
		}
	}
	return 0, errors.New("truncated name")
}

func parseA(msg, id []byte) ([]netip.Addr, error) {
	if len(msg) < 12 || msg[0] != id[0] || msg[1] != id[1] {
		return nil, errors.New("malformed or foreign answer")
	}
	questions, answers := int(binary.BigEndian.Uint16(msg[4:])), int(binary.BigEndian.Uint16(msg[6:]))
	i := 12
	var err error
	for range questions {
		if i, err = skipName(msg, i); err != nil {
			return nil, err
		}
		i += 4
	}
	var found []netip.Addr
	for range answers {
		if i, err = skipName(msg, i); err != nil {
			return nil, err
		}
		if i+10 > len(msg) {
			return nil, errors.New("truncated record")
		}
		kind, length := binary.BigEndian.Uint16(msg[i:]), int(binary.BigEndian.Uint16(msg[i+8:]))
		i += 10
		if i+length > len(msg) {
			return nil, errors.New("truncated data")
		}
		if kind == 1 && length == 4 {
			found = append(found, netip.AddrFrom4([4]byte(msg[i:i+4])))
		}
		i += length
	}
	return found, nil
}
