//go:build linux && !android

package engine

import (
	"asterlink/core/internal/linuxnet"
	"asterlink/core/internal/network"
)

// System DNS on Linux (handoff_linux.md 5.4): one of three mechanisms, chosen from what
// /etc/resolv.conf is (systemd-resolved, NetworkManager, a static file), recorded in the recovery
// record before it changes anything and put back on Stop, at the next start and by
// `--recover-network` (internal/linuxnet). The Core's own lookups keep using the servers the
// machine had before (bound to the physical interface), never the tunnel's resolver.

// bootstrapFallback is used when the machine had no usable server of its own (only a stub).
const bootstrapFallback = "1.1.1.1"

// captureSystemDNS points the system resolver at TunnelDNS. physical is unused on Linux: every
// mechanism covers the whole machine, not one interface.
func captureSystemDNS(string) error {
	_, bootstrap, err := linuxStore.CaptureDNS(linuxnet.DNSOptions{Device: LinuxTunName, Server: TunnelDNS})
	if err != nil {
		return err
	}
	if len(bootstrap) == 0 {
		bootstrap = []string{bootstrapFallback}
	}
	network.Default.SetResolvers(bootstrap)
	return nil
}

// RestoreSystemDNS undoes the capture recorded in the recovery record, if any.
func RestoreSystemDNS() error {
	err := linuxStore.RestoreDNS()
	if err == nil {
		network.Default.SetResolvers(nil)
	}
	return err
}
