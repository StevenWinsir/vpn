//go:build linux

package main

import (
	"context"
	"crypto/rand"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/netip"
	"os"
	"slices"
	"strings"
	"time"

	"asterlink/core/internal/engine"
	"asterlink/core/internal/linuxnet"
	"asterlink/core/internal/network"
)

// The Linux harness (handoff_linux.md L2-01, L2-02). It drives the production engine like the
// macOS one; the cases that read the system resolver and the snapshot are Linux's own. It is run
// inside a network namespace of the CI topology (scripts/test-native-linux.py --suite netsim),
// never in a runner's or a user's own namespace.

const privilegeHint = "root is required to create the TUN device (run with sudo -E inside a throw-away namespace)"

func machineFacts() map[string]any {
	facts := map[string]any{"os": "linux"}
	if data, err := os.ReadFile("/proc/sys/kernel/osrelease"); err == nil {
		facts["kernel"] = strings.TrimSpace(string(data))
	}
	if rc, err := linuxnet.ReadResolvConf(linuxnet.ResolvPath); err == nil {
		facts["dns_mechanism"] = linuxnet.DetectMechanism(rc)
	}
	facts["state_dir"] = engine.LinuxStateDir()
	return facts
}

func platformSetup(o options) {
	if o.stateDir != "" {
		engine.SetLinuxStateDir(o.stateDir)
	}
}

var fakeRange = netip.MustParsePrefix("198.18.0.0/15")

func platformChecks(ctx context.Context, eng *engine.Mihomo, o options, baseline6 string) {
	dnsChecks(ctx, eng.DNSMode(), o.lanDNS)
	udpCheck(ctx, o.udpEcho)
	ipv6Check(ctx, o.probe6, baseline6)
	ipv6FallbackCheck(ctx, eng.IPv6Mode())
	egressCheck(ctx, o.whoamiURL)
	guardCheck(eng.IPv6Mode())
}

// platformExtras: the kill and restart cases are driven from outside (the netsim suite).
func platformExtras(context.Context, options, map[string]any, snapshot) {}

func dnsChecks(ctx context.Context, mode, lanDNS string) {
	rc, _ := linuxnet.ReadResolvConf(linuxnet.ResolvPath)
	mechanism := linuxnet.DetectMechanism(rc)
	servers := linuxnet.Nameservers(rc.Content)
	pointed := slices.Equal(servers, []string{engine.TunnelDNS})
	if mechanism == linuxnet.MechanismResolved {
		out, _ := linuxnet.Run("resolvectl", "dns", engine.LinuxTunName)
		domains, _ := linuxnet.Run("resolvectl", "domain", engine.LinuxTunName)
		pointed = strings.Contains(out, engine.TunnelDNS) && strings.Contains(domains, "~.")
		servers = strings.Fields(out)
	}
	record("T03-dns-capture", "the system resolver points into the tunnel ("+engine.TunnelDNS+")",
		fmt.Sprintf("mode=%s mechanism=%s servers=%v", mode, mechanism, servers), verdict(mode == engine.DNSCaptured && pointed))

	// The system resolver path (the pure Go resolver reads resolv.conf), with a fresh name.
	addrs, err := net.DefaultResolver.LookupNetIP(ctx, "ip4", fmt.Sprintf("al-%d.example.com", time.Now().UnixNano()))
	record("T03-dns-system", "a system lookup is answered by the tunnel's resolver (fake-ip), not a LAN/ISP resolver",
		fmt.Sprintf("addrs=%v err=%v", addrs, err), verdict(err == nil && len(addrs) > 0 && fakeRange.Contains(addrs[0])))

	for id, server := range map[string]string{"T03-dns-any53": "9.9.9.9", "T03-dns-lan": lanDNS} {
		if server == "" {
			record(id, "a raw query to an on-link resolver is hijacked into the tunnel", "--lan-dns not provided", "blocked")
			continue
		}
		answer, err := queryA(server, fmt.Sprintf("raw-%d.example.org", time.Now().UnixNano()))
		record(id, "a raw port-53 query to "+server+" is answered by the tunnel's resolver",
			fmt.Sprintf("answer=%v err=%v", answer, err), verdict(err == nil && len(answer) > 0 && fakeRange.Contains(answer[0])))
	}
}

// egressCheck: the control plane's dial is bound to the physical interface, so the server sees the
// machine's own address, not the node's (handoff_linux.md 5.3).
func egressCheck(ctx context.Context, url string) {
	const id, expected = "T05-egress", "a control-plane connection leaves from the physical interface while the tunnel is up"
	if url == "" {
		record(id, expected, "--whoami-url not provided", "blocked")
		return
	}
	iface := network.Default.Get()
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{Proxy: nil, DialContext: network.Default.DialContext, DisableKeepAlives: true}}
	request, _ := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	response, err := client.Do(request)
	if err != nil {
		record(id, expected, err.Error(), "fail")
		return
	}
	body, _ := io.ReadAll(io.LimitReader(response.Body, 256))
	response.Body.Close()
	seen, err := netip.ParseAddr(strings.TrimSpace(string(body)))
	own := false
	if i, ierr := net.InterfaceByIndex(iface.Index); ierr == nil && err == nil {
		addrs, _ := i.Addrs()
		for _, a := range addrs {
			if p, perr := netip.ParsePrefix(a.String()); perr == nil && p.Addr() == seen {
				own = true
			}
		}
	}
	// The unbound path (what any application gets) must be the tunnel, i.e. a different address.
	plain := fetchBody(ctx, url)
	record(id, expected, fmt.Sprintf("bound dial via %s seen as %s (own address %v); unbound request seen as %q", iface.Name, seen, own, plain),
		verdict(own && plain != "" && plain != seen.String()))
}

func fetchBody(ctx context.Context, url string) string {
	client := &http.Client{Timeout: 10 * time.Second, Transport: &http.Transport{Proxy: nil, DisableKeepAlives: true}}
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return ""
	}
	response, err := client.Do(request)
	if err != nil {
		return ""
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(response.Body, 256))
	return strings.TrimSpace(string(body))
}

// guardCheck: the Core's own table and its fwmark rules exist while connected, recorded for recovery.
func guardCheck(mode string) {
	snap := linuxnet.Snapshot(engine.LinuxStateDir())
	ruleset := strings.Join(snap["nft list ruleset"], "\n")
	rules := strings.Join(snap["ip -4 rule show"], "\n") + "\n" + strings.Join(snap["ip -6 rule show"], "\n")
	rec, found, err := (&linuxnet.Store{Dir: engine.LinuxStateDir()}).Load()
	ok := strings.Contains(ruleset, "table inet "+linuxnet.GuardTable) && strings.Contains(rules, fmt.Sprintf("%d:", engine.LinuxGuardRule)) &&
		found && err == nil && rec.Guard != nil && rec.Tun != nil && rec.DNS != nil
	refuse := strings.Contains(ruleset, "refuse6_out")
	if mode == engine.IPv6Rejected && !refuse || mode != engine.IPv6Rejected && refuse {
		ok = false
	}
	record("T-GUARD", "the guard table, its fwmark rules and the recovery record exist while connected (IPv6 refusal only without node IPv6)",
		fmt.Sprintf("nft table=%v fwmark rule=%v record=%v (guard=%v tun=%v dns=%v firewall=%d) refuse6=%v mode=%s err=%v",
			strings.Contains(ruleset, "table inet "+linuxnet.GuardTable), strings.Contains(rules, fmt.Sprintf("%d:", engine.LinuxGuardRule)),
			found, rec.Guard != nil, rec.Tun != nil, rec.DNS != nil, len(rec.Firewall), refuse, mode, err), verdict(ok))
}

func capture() snapshot {
	var s snapshot
	interfaces, _ := net.Interfaces()
	for _, i := range interfaces {
		s.Interfaces = append(s.Interfaces, i.Name)
	}
	slices.Sort(s.Interfaces)
	s.Sections = linuxnet.Snapshot(engine.LinuxStateDir())
	return s
}

func newDevices(before snapshot) []string {
	var added []string
	interfaces, _ := net.Interfaces()
	for _, i := range interfaces {
		if !slices.Contains(before.Interfaces, i.Name) && i.Name == engine.LinuxTunName {
			added = append(added, i.Name)
		}
	}
	return added
}

func diff(before, after snapshot) []string {
	var problems []string
	if added := newDevices(before); len(added) > 0 {
		problems = append(problems, "TUN still present: "+strings.Join(added, ","))
	}
	real, artefacts := linuxnet.FirewalldArtefacts(linuxnet.DiffSnapshots(before.Sections, after.Sections))
	if len(artefacts) > 0 {
		fmt.Printf("note: firewalld kept %d line(s) of trusted-zone chains it created (configuration identical; gone at its next reload)\n", len(artefacts))
	}
	return append(problems, real...)
}

func platformCleanup() {}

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
