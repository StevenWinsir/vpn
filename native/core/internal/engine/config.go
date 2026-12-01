// Package engine adapts the pinned Mihomo core to the managed state machine: it turns
// one validated Profile into a fixed, reviewed TUN/DNS configuration, owns the tunnel's
// life, exposes the proxy-only byte counters, and verifies real forwarding.
package engine

import (
	"errors"
	"maps"
	"runtime"

	"gopkg.in/yaml.v3"

	"asterlink/core/internal/managed"
)

// ProxyName is the only name the runtime config ever uses for the paid node. The
// administrator's display name never reaches the rule syntax, so a comma or any other
// character in it cannot alter routing.
const ProxyName = "node"

// TunName is the Windows adapter name. sing-tun creates the Wintun adapter under it and
// the Core recognises its own adapter by it (network.TunName); macOS lets the kernel
// pick utunN.
const TunName = "AsterLink"

// Fixed TUN/DNS template (handoff_app.md section 6.1/6.2). It is the stage 1 template
// proven on hardware (system stack, auto-route, auto-detect-interface, fake-ip DNS with
// any:53 hijack) with IPv6 enabled so v6 traffic is captured by the tunnel instead of
// silently leaving through the physical interface. Upstream lookups the fake-ip
// resolver cannot answer locally (anything but A/AAAA/HTTPS/SVCB) go over TCP through
// the node, so neither the ISP nor a public resolver sees them from the physical
// address; only the node's own hostname is resolved directly (default/proxy-server
// nameserver), the bootstrap exception of section 6.2. The system resolver itself is
// pointed into the tunnel by the platform sysdns file (sysdns_darwin.go, sysdns_linux.go). The administrator's YAML contributes
// exactly one proxy definition and nothing else: no listeners, no controller, no
// providers, no scripts, no rules.
func BuildConfig(profile managed.Profile) ([]byte, error) {
	return buildConfig(profile, runtime.GOOS)
}

// RejectQUICRule refuses UDP to port 443 (QUIC, HTTP/3) before anything reaches the node
// (handoff_fix.md F2, D4, D5). The pinned core's UDP path drops packets silently whenever a
// queue is full, and cross-border UDP is often shaped, so QUIC through the node collapses
// and recovers slowly; browsers and apps fall back to TCP (HTTP/2 over TLS) at once when it
// is refused. Only UDP 443: DNS (hijacked earlier), WebRTC, STUN and game traffic keep the
// existing policy. REJECT discards without resolving, and the patched statistics module
// does not bill it (native/third_party/patches, asterlink-mihomo-v2).
const RejectQUICRule = "AND,((NETWORK,UDP),(DST-PORT,443)),REJECT"

// buildConfig takes the platform explicitly so every platform's document can be tested
// on any host.
//
// The rule list is RejectQUICRule, then "MATCH,node", then "MATCH,REJECT". The last rule is not
// redundant: when the first matches an adapter without UDP support, the pinned
// tunnel.match skips it for UDP and, with no rule left, answers DIRECT (see the
// SupportUDP check and the final proxies["DIRECT"] in Clash.Meta/tunnel/tunnel.go).
// With a trailing REJECT (a UDP-capable adapter) a node that cannot carry UDP makes
// QUIC/STUN/UDP DNS fail instead of leaving through the physical interface.
func buildConfig(profile managed.Profile, goos string) ([]byte, error) {
	if len(profile.Proxy) == 0 {
		return nil, errors.New("empty profile")
	}
	proxy := maps.Clone(profile.Proxy)
	proxy["name"] = ProxyName
	config := map[string]any{
		"log-level": "warning",
		"mode":      "rule",
		"ipv6":      true,
		"allow-lan": false,
		"tun": map[string]any{
			"enable":                true,
			"stack":                 "system",
			"auto-route":            true,
			"auto-detect-interface": true,
			"dns-hijack":            []string{"any:53"},
		},
		"dns": map[string]any{
			"enable":                  true,
			"ipv6":                    true,
			"enhanced-mode":           "fake-ip",
			"fake-ip-range":           "198.18.0.1/16",
			"nameserver":              []string{"tcp://1.1.1.1#" + ProxyName, "tcp://8.8.8.8#" + ProxyName},
			"default-nameserver":      []string{"1.1.1.1"},
			"proxy-server-nameserver": []string{"1.1.1.1"},
		},
		"proxies": []any{proxy},
		"rules":   []string{RejectQUICRule, "MATCH," + ProxyName, "MATCH,REJECT"},
	}
	if goos == "windows" {
		// strict-route is what makes Windows capture DNS and IPv6: sing-tun installs a
		// dynamic Windows Filtering Platform session (the OS removes it when this process
		// ends) that blocks port 53 and, when the TUN has no IPv6 address, every IPv6
		// connect from all processes except this one (docs/windows-tun-design.md).
		tun := config["tun"].(map[string]any)
		tun["strict-route"] = true
		tun["device"] = TunName
	}
	if goos == "linux" {
		// handoff_linux.md 5.2, 5.9 (docs/linux-tun-design.md). The device has a fixed name so the
		// Core recognises its own TUN and refuses a second one; the policy table and rule range
		// are the Core's own; the link-local range (169.254.169.254, the cloud metadata service)
		// never enters the tunnel, or a cloud server's agents, credential renewal and monitoring
		// would stop working while connected. strict-route and auto-redirect stay off
		// (docs/linux-tun-probe.md 3.3, 3.4).
		tun := config["tun"].(map[string]any)
		tun["device"] = LinuxTunName
		tun["iproute2-table-index"] = LinuxRouteTable
		tun["iproute2-rule-index"] = LinuxRuleIndex
		tun["route-exclude-address"] = []string{linuxMetadataNet4}
	}
	if goos == "android" {
		// The VpnService owns the device and its routes (handoff_app_android.md 7.1): the
		// Builder installs the addresses, the default routes and the resolver from the spec
		// the engine derives from this same document, and the engine adds the descriptor it
		// returns as tun.file-descriptor. auto-route would try to program routes an app may
		// not touch, and auto-detect-interface reads netlink, which Android 11+ refuses to
		// ordinary apps; outbound sockets are protected instead (DefaultSocketHook).
		tun := config["tun"].(map[string]any)
		tun["auto-route"] = false
		tun["auto-detect-interface"] = false
		tun["mtu"] = AndroidMTU
	}
	if goos == "ios" {
		// The packet tunnel extension owns the utun, its addresses, routes and resolver
		// (NEPacketTunnelNetworkSettings, handoff_app_ios.md 8.1, 8.2), applied from the spec the
		// engine derives from this document; the engine runs Mihomo on a dup() of its
		// descriptor. Both addresses are fixed rather than left to the pinned core, which drops
		// the IPv6 one on a host without global IPv6: iOS lets IPv6 leave through the physical
		// interface unless the tunnel claims ::/0, so the tunnel always carries an IPv6 address
		// and a node without IPv6 is refused at the tunnel's ingress (ipv6filter.go). There is
		// no process to attribute flows to inside the sandbox.
		tun := config["tun"].(map[string]any)
		tun["auto-route"] = false
		tun["auto-detect-interface"] = false
		tun["mtu"] = IOSMTU
		tun["inet4-address"] = []string{IOSInet4}
		tun["inet6-address"] = []string{IOSInet6}
		config["find-process-mode"] = "off"
	}
	return yaml.Marshal(config)
}
