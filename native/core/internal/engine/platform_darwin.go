//go:build darwin && !ios

package engine

import (
	"context"
	"net"
	"strings"

	"asterlink/core/internal/network"
)

// platformSupported: macOS (the Helper's Core). Linux has its own platform file
// (platform_linux.go); before handoff_linux.md round 2 this file was shared with Linux.
func platformSupported() bool { return true }

// preflightPlatform has nothing to add on macOS: root is the Helper's concern.
func preflightPlatform(context.Context) error { return nil }

// attachTun: sing-tun creates the utun device itself; the section is used as it is.
func attachTun(conf tunConfig) (tunConfig, error) { return conf, nil }

// releaseTun: the device goes with the listener.
func releaseTun() {}

func tunnelDevices() map[string]bool {
	found := map[string]bool{}
	interfaces, _ := net.Interfaces()
	for _, i := range interfaces {
		if strings.HasPrefix(i.Name, "utun") {
			found[i.Name] = true
		}
	}
	return found
}

// tunReady: a new utun device exists and the routing table already sends public
// destinations into a tunnel.
func tunReady(before map[string]bool) bool {
	for name := range tunnelDevices() {
		if !before[name] && network.ViaTunnel() != "" {
			return true
		}
	}
	return false
}
