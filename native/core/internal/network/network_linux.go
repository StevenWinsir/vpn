//go:build linux && !android

package network

import (
	"errors"
	"net"
	"net/netip"
	"syscall"

	"github.com/sagernet/netlink"
	"golang.org/x/sys/unix"
)

// Linux desktop and server hosts (handoff_linux.md 5.3). The routing table and the links are read
// over netlink, never by parsing `ip` output; the decisions live in linuxroutes.go.

// soBindToIfindex is SO_BINDTOIFINDEX (Linux 5.0, asm-generic value; amd64 and arm64 use it).
// Older kernels (the supported floor is 4.18) answer ENOPROTOOPT and get SO_BINDTODEVICE.
const soBindToIfindex = 62

// bindToInterface pins the socket to one interface. The route lookup of a bound socket only
// accepts routes through that interface, so the TUN's policy table (whose routes all point at the
// TUN) never matches it and the lookup falls through to the main table's physical default.
func bindToInterface(c syscall.RawConn, _ string, index int) error {
	var inner error
	err := c.Control(func(fd uintptr) {
		inner = unix.SetsockoptInt(int(fd), unix.SOL_SOCKET, soBindToIfindex, index)
		if errors.Is(inner, unix.ENOPROTOOPT) {
			i, lookupErr := net.InterfaceByIndex(index)
			if lookupErr != nil {
				inner = lookupErr
				return
			}
			inner = unix.BindToDevice(int(fd), i.Name)
		}
	})
	if err != nil {
		return err
	}
	return inner
}

// LinuxState reads every link and every route of every table (both families).
func LinuxState() ([]LinuxRoute, []LinuxLink, error) {
	nlLinks, err := netlink.LinkList()
	if err != nil {
		return nil, nil, err
	}
	links := make([]LinuxLink, 0, len(nlLinks))
	for _, l := range nlLinks {
		a := l.Attrs()
		up := a.Flags&net.FlagUp != 0 && a.OperState != netlink.OperDown && a.OperState != netlink.OperLowerLayerDown
		links = append(links, LinuxLink{Index: a.Index, Name: a.Name, Kind: l.Type(), EncapType: a.EncapType, Up: up})
	}
	var routes []LinuxRoute
	for _, family := range []int{netlink.FAMILY_V4, netlink.FAMILY_V6} {
		// RT_FILTER_TABLE with RT_TABLE_UNSPEC lists every table, not only main.
		list, err := netlink.RouteListFiltered(family, &netlink.Route{Table: unix.RT_TABLE_UNSPEC}, netlink.RT_FILTER_TABLE)
		if err != nil {
			return nil, nil, err
		}
		for _, r := range list {
			route := LinuxRoute{Table: r.Table, LinkIndex: r.LinkIndex, Metric: r.Priority, Type: r.Type, V6: family == netlink.FAMILY_V6}
			if route.LinkIndex == 0 && len(r.MultiPath) > 0 {
				route.LinkIndex = r.MultiPath[0].LinkIndex
			}
			if r.Dst != nil {
				if addr, ok := netip.AddrFromSlice(r.Dst.IP); ok {
					bits, _ := r.Dst.Mask.Size()
					route.Dst = netip.PrefixFrom(addr.Unmap(), bits)
				}
			}
			routes = append(routes, route)
		}
	}
	return routes, links, nil
}

// PhysicalDefault is the link the main table's default route uses (IPv4 first, IPv6 on an
// IPv6-only host), as long as it is not a tunnel. The TUN never replaces the main table's default
// route: its routes live in its own policy table, so this keeps answering while it is up.
func PhysicalDefault() (Interface, error) {
	routes, links, err := LinuxState()
	if err != nil {
		return Interface{}, ErrNoNetwork
	}
	l, ok := PickLinuxDefault(routes, links)
	if !ok {
		return Interface{}, ErrNoNetwork
	}
	return Interface{Name: l.Name, Index: l.Index}, nil
}

// ViaTunnel asks the kernel which link a public destination leaves through, with every policy
// rule applied (RTM_GETROUTE is `ip route get`): the Core's own TUN once its rules are in place,
// or another VPN that took the default path.
func ViaTunnel() string {
	for _, probe := range []string{"1.1.1.1", "8.8.8.8"} {
		routes, err := netlink.RouteGet(net.ParseIP(probe))
		if err != nil || len(routes) == 0 {
			continue
		}
		link, err := netlink.LinkByIndex(routes[0].LinkIndex)
		if err != nil {
			continue
		}
		a := link.Attrs()
		if (LinuxLink{Name: a.Name, Kind: link.Type(), EncapType: a.EncapType}).IsTunnel() {
			return a.Name
		}
	}
	return ""
}

// otherTunnels lists the other tunnels that own a default path (LinuxConflicts).
func otherTunnels() []string {
	routes, links, err := LinuxState()
	if err != nil {
		return nil
	}
	return LinuxConflicts(routes, links)
}

// OwnTunnelExists reports whether a device named LinuxTunName exists. A non-persistent TUN exists
// only while a process holds it, so this means an AsterLink tunnel is running.
func OwnTunnelExists() bool {
	_, err := net.InterfaceByName(LinuxTunName)
	return err == nil
}

// platformSignature: the signature is read from the interface itself (network.go).
func platformSignature() (string, bool) { return "", false }

// platformResolvers: until the tunnel records bootstrap servers, /etc/resolv.conf applies.
func platformResolvers() []string { return nil }
