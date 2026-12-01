package network

import (
	"net/netip"
	"reflect"
	"testing"
)

var linuxLinks = []LinuxLink{
	{Index: 1, Name: "lo", Kind: "device", EncapType: "loopback", Up: true},
	{Index: 2, Name: "eth0", Kind: "device", EncapType: "ether", Up: true},
	{Index: 3, Name: "wlan0", Kind: "device", EncapType: "ether", Up: true},
	{Index: 4, Name: "docker0", Kind: "bridge", EncapType: "ether", Up: true},
	{Index: 5, Name: "veth1a2b", Kind: "veth", EncapType: "ether", Up: true},
	{Index: 6, Name: "tailscale0", Kind: "tuntap", EncapType: "none", Up: true},
	{Index: 7, Name: "wg0", Kind: "wireguard", EncapType: "none", Up: true},
	{Index: 8, Name: LinuxTunName, Kind: "tuntap", EncapType: "none", Up: true},
	{Index: 9, Name: "eth1", Kind: "device", EncapType: "ether", Up: false},
}

func def(table, link, metric int, v6 bool) LinuxRoute {
	return LinuxRoute{Table: table, LinkIndex: link, Metric: metric, Type: rtnUnicast, V6: v6}
}

func TestPickLinuxDefault(t *testing.T) {
	cases := []struct {
		name   string
		routes []LinuxRoute
		want   string
	}{
		{"single ethernet", []LinuxRoute{def(254, 2, 100, false)}, "eth0"},
		{"lowest metric wins", []LinuxRoute{def(254, 2, 600, false), def(254, 3, 100, false)}, "wlan0"},
		{"tie broken by index", []LinuxRoute{def(254, 3, 100, false), def(254, 2, 100, false)}, "eth0"},
		{"own TUN and other tunnels are never physical", []LinuxRoute{def(254, 8, 0, false), def(254, 6, 0, false), def(254, 2, 100, false)}, "eth0"},
		{"policy tables do not count", []LinuxRoute{def(2770, 8, 0, false), def(51820, 7, 0, false), def(254, 3, 50, false)}, "wlan0"},
		{"a link that is down is skipped", []LinuxRoute{def(254, 9, 0, false), def(254, 2, 10, false)}, "eth0"},
		{"IPv6-only host", []LinuxRoute{def(254, 2, 1024, true)}, "eth0"},
		{"IPv4 preferred over IPv6", []LinuxRoute{def(254, 3, 1024, true), def(254, 2, 100, false)}, "eth0"},
		{"no default at all", []LinuxRoute{{Table: 254, Dst: netip.MustParsePrefix("10.0.0.0/8"), LinkIndex: 2, Type: rtnUnicast}}, ""},
		{"a blackhole default is not an egress", []LinuxRoute{{Table: 254, LinkIndex: 2, Type: 6}}, ""},
		{"a 0.0.0.0/0 Dst counts as default", []LinuxRoute{{Table: 254, Dst: netip.MustParsePrefix("0.0.0.0/0"), LinkIndex: 2, Type: rtnUnicast}}, "eth0"},
	}
	for _, c := range cases {
		got, ok := PickLinuxDefault(c.routes, linuxLinks)
		if (c.want == "") == ok || got.Name != c.want {
			t.Errorf("%s: got %q ok=%v, want %q", c.name, got.Name, ok, c.want)
		}
	}
}

func TestLinuxConflicts(t *testing.T) {
	half := netip.MustParsePrefix("0.0.0.0/1")
	routes := []LinuxRoute{
		def(254, 2, 100, false),
		{Table: 254, Dst: netip.MustParsePrefix("100.64.0.0/10"), LinkIndex: 6, Type: rtnUnicast}, // tailnet only
		def(2770, 8, 0, false), // ours
		{Table: 254, Dst: netip.MustParsePrefix("172.17.0.0/16"), LinkIndex: 4, Type: rtnUnicast},
	}
	if got := LinuxConflicts(routes, linuxLinks); len(got) != 0 {
		t.Fatalf("a tailnet-only Tailscale, Docker and our own TUN are not conflicts: %v", got)
	}
	routes = append(routes,
		def(51820, 7, 0, false), // wg-quick full tunnel
		def(52, 6, 0, false),    // Tailscale exit node
		LinuxRoute{Table: 254, Dst: half, LinkIndex: 7, Type: rtnUnicast},
		def(254, 5, 0, false), // a veth with a default route is not a tunnel
	)
	if got := LinuxConflicts(routes, linuxLinks); !reflect.DeepEqual(got, []string{"tailscale0", "wg0"}) {
		t.Fatalf("got %v", got)
	}
}

func TestLinuxTunnelKinds(t *testing.T) {
	for _, l := range []LinuxLink{{Name: "x", Kind: "wireguard"}, {Name: "tun0", Kind: "tuntap"}, {Name: "ppp0", EncapType: "ppp"},
		{Name: "tun3"}, {Name: "nordlynx"}, {Name: "any", EncapType: "none"}} {
		if !l.IsTunnel() {
			t.Errorf("%+v must be a tunnel", l)
		}
	}
	for _, l := range []LinuxLink{{Name: "eth0", Kind: "device", EncapType: "ether"}, {Name: "docker0", Kind: "bridge", EncapType: "ether"},
		{Name: "veth0", Kind: "veth", EncapType: "ether"}, {Name: "virbr0", Kind: "bridge", EncapType: "ether"}, {Name: "tunnelish", Kind: "vlan", EncapType: "ether"}} {
		if l.IsTunnel() {
			t.Errorf("%+v must not be a tunnel", l)
		}
	}
	if !(LinuxLink{Name: LinuxTunName}).IsOwn() || len(LinuxTunName) > 15 {
		t.Fatal("own device name")
	}
}
