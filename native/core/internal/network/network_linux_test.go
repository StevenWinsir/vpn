//go:build linux && !android

package network

import (
	"context"
	"errors"
	"net"
	"strconv"
	"testing"
	"time"
)

// Before handoff_linux.md round 2, Linux linked the do-nothing placeholder (network_other.go): no
// outbound binding, no physical egress. This fails the moment that happens again. It needs no
// privileges: reading routes and binding one's own socket to an interface are unprivileged.
func TestLinuxDoesNotLinkThePlaceholder(t *testing.T) {
	_, err := PhysicalDefault()
	if errors.Is(err, ErrUnsupported) {
		t.Fatal("PhysicalDefault is the unsupported placeholder: network_other.go leaked into a Linux build")
	}
	routes, links, err := LinuxState()
	if err != nil {
		t.Fatal(err)
	}
	if len(links) == 0 || len(routes) == 0 {
		t.Fatalf("netlink returned %d links, %d routes", len(links), len(routes))
	}
	if OwnTunnelExists() {
		t.Fatal("no asterlink0 should exist in a unit test run")
	}
}

// A socket bound to the physical egress connects (SO_BINDTOIFINDEX, or SO_BINDTODEVICE on old
// kernels, must be accepted for a real interface), and a bogus index is refused.
func TestBoundDialUsesThePhysicalInterface(t *testing.T) {
	iface, err := PhysicalDefault()
	if errors.Is(err, ErrNoNetwork) {
		t.Skip("this host has no physical default route")
	}
	if err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("tcp4", "0.0.0.0:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	go func() {
		if c, err := listener.Accept(); err == nil {
			c.Close()
		}
	}()
	i, err := net.InterfaceByIndex(iface.Index)
	if err != nil {
		t.Fatal(err)
	}
	addrs, _ := i.Addrs()
	var local string
	for _, a := range addrs {
		if ipnet, ok := a.(*net.IPNet); ok && ipnet.IP.To4() != nil {
			local = ipnet.IP.String()
		}
	}
	if local == "" {
		t.Skip("the egress has no IPv4 address")
	}
	e := &Egress{}
	e.Set(iface)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	port := listener.Addr().(*net.TCPAddr).Port
	conn, err := e.Dialer().DialContext(ctx, "tcp4", net.JoinHostPort(local, strconv.Itoa(port)))
	if err != nil {
		t.Fatalf("bound dial to the egress' own address failed: %v", err)
	}
	conn.Close()
	bogus := &Egress{}
	bogus.Set(Interface{Name: "nope", Index: 1 << 20})
	if c, err := bogus.Dialer().DialContext(ctx, "tcp4", "192.0.2.1:9"); err == nil {
		c.Close()
		t.Fatal("binding to a missing interface index must fail")
	}
}
