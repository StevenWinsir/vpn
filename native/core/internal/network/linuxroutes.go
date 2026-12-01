package network

import (
	"net/netip"
	"sort"
	"strings"
)

// Linux decisions (handoff_linux.md 5.2, 5.3). network_linux.go fills these types from netlink;
// the decisions are plain functions so every host unit-tests them, like adapters.go for Windows.

// LinuxTunName is the Core's TUN device on Linux. It is fixed (an interface name has at most 15
// bytes), so the Core recognises its own device by name, and a device of that name that already
// exists before a connect means another AsterLink tunnel is running (a non-persistent TUN exists
// only while a process holds it).
const LinuxTunName = "asterlink0"

// rtTableMain is the kernel's main routing table (RT_TABLE_MAIN).
const rtTableMain = 254

// rtnUnicast is RTN_UNICAST: an ordinary forwarding route (blackhole/unreachable/local are others).
const rtnUnicast = 1

// LinuxLink is the part of a link the decisions use.
type LinuxLink struct {
	Index int
	Name  string
	// Kind is IFLA_INFO_KIND as netlink reports it ("tuntap", "wireguard", "veth", "bridge", ""
	// for a plain NIC).
	Kind string
	// EncapType is the link-layer type ("ether", "none" for a TUN, "ppp", "loopback", "ipip"...).
	EncapType string
	Up        bool
}

// LinuxRoute is the part of a route the decisions use.
type LinuxRoute struct {
	Table int
	// Dst is the destination; an invalid prefix is the default route (no RTA_DST).
	Dst       netip.Prefix
	LinkIndex int
	Metric    int
	Type      int
	// V6 is the address family; a default route has no Dst to read it from.
	V6 bool
}

// tunnelKinds are IFLA_INFO_KIND values of software tunnels. A veth, a bridge (Docker, libvirt,
// LXC) or a VLAN is not a tunnel: the plan forbids treating every virtual interface as a
// competing VPN (handoff_linux.md 5.2, same rule as Windows 7.2).
var tunnelKinds = map[string]bool{
	"tun": true, "tuntap": true, "wireguard": true, "ipip": true, "gre": true, "gretap": true, "ip6gre": true,
	"sit": true, "ip6tnl": true, "vti": true, "vti6": true, "xfrm": true, "ppp": true, "amneziawg": true,
}

// tunnelEncaps are link-layer types of point-to-point tunnels (ARPHRD_NONE is a TUN).
var tunnelEncaps = map[string]bool{"none": true, "ppp": true, "tunnel": true, "tunnel6": true, "ipgre": true, "sit": true}

// IsOwn reports whether the link is the Core's own TUN.
func (l LinuxLink) IsOwn() bool { return l.Name == LinuxTunName }

// IsTunnel reports whether the link is a software tunnel (another VPN, an overlay, or ours).
func (l LinuxLink) IsTunnel() bool {
	if tunnelKinds[l.Kind] || tunnelEncaps[l.EncapType] {
		return true
	}
	// Without a kind (an old kernel, a driver that does not report one) the usual names decide.
	if l.Kind == "" {
		for _, prefix := range []string{"tun", "wg", "tailscale", "utun", "ppp", "nordlynx"} {
			if strings.HasPrefix(l.Name, prefix) {
				return true
			}
		}
	}
	return false
}

// coversDefault reports whether a route takes (part of) the default path: the default route
// itself or a split half (0.0.0.0/1, 128.0.0.0/1, ::/1, 8000::/1) as OpenVPN's def1 installs.
func (r LinuxRoute) coversDefault() bool {
	return !r.Dst.IsValid() || r.Dst.Bits() <= 1
}

func linkIndexMap(links []LinuxLink) map[int]LinuxLink {
	byIndex := make(map[int]LinuxLink, len(links))
	for _, l := range links {
		byIndex[l.Index] = l
	}
	return byIndex
}

// PickLinuxDefault chooses the physical egress: the main table's IPv4 default route through a
// link that is up, not loopback, not a tunnel and not ours; the lowest metric wins and the lower
// index breaks ties so the choice is stable. Without any IPv4 default (an IPv6-only server) the
// IPv6 default route is used the same way.
func PickLinuxDefault(routes []LinuxRoute, links []LinuxLink) (LinuxLink, bool) {
	byIndex := linkIndexMap(links)
	for _, v6 := range []bool{false, true} {
		var best LinuxLink
		bestMetric, found := 0, false
		for _, r := range routes {
			if r.V6 != v6 || r.Table != rtTableMain || r.Dst.IsValid() && r.Dst.Bits() != 0 || r.Type != rtnUnicast {
				continue
			}
			l, ok := byIndex[r.LinkIndex]
			if !ok || !l.Up || l.EncapType == "loopback" || l.IsOwn() || l.IsTunnel() {
				continue
			}
			if !found || r.Metric < bestMetric || r.Metric == bestMetric && l.Index < best.Index {
				best, bestMetric, found = l, r.Metric, true
			}
		}
		if found {
			return best, true
		}
	}
	return LinuxLink{}, false
}

// LinuxConflicts lists the other tunnels that own a default path: a tunnel link (not ours) that is
// up and carries a default or split-default route in any routing table. wg-quick (table 51820),
// a Tailscale exit node (table 52) and OpenVPN's def1 routes all show up here. A tunnel without a
// default path (a Tailscale node that only reaches its tailnet, a site-to-site WireGuard link, a
// ZeroTier network) carries none of the machine's internet traffic and is not a competitor,
// exactly like the address-less utuns on macOS and the transition tunnels on Windows.
func LinuxConflicts(routes []LinuxRoute, links []LinuxLink) []string {
	byIndex := linkIndexMap(links)
	seen := map[string]bool{}
	var found []string
	for _, r := range routes {
		if !r.coversDefault() || r.Type != rtnUnicast {
			continue
		}
		l, ok := byIndex[r.LinkIndex]
		if !ok || !l.Up || l.IsOwn() || !l.IsTunnel() || seen[l.Name] {
			continue
		}
		seen[l.Name] = true
		found = append(found, l.Name)
	}
	sort.Strings(found)
	return found
}
