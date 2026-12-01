//go:build linux && !android

package engine

import "net/netip"

// Linux IPv6 policy (handoff_linux.md 5.5). The TUN keeps its IPv6 address whenever the host has
// global IPv6, so sing-tun installs its IPv6 rules: unbound local IPv6 and forwarded IPv6 enter the
// tunnel, replies of inbound IPv6 connections (bound to the host's own address) keep the main
// table. strict-route is not used: it adds only "IPv6 unreachable" for everything, inbound replies
// included (docs/linux-tun-probe.md 3.3).
//   - The node carries IPv6: IPv6 goes through the node (IPv6Tunnel).
//   - It does not: the guard refuses IPv6 into the TUN at once (TCP reset, ICMPv6 prohibited), so
//     applications fall back to IPv4 instead of hanging (IPv6Rejected, platform_linux.go beforeTun).
//   - The host has no global IPv6: the pinned core drops the TUN's IPv6 address, there is no IPv6
//     path at all (IPv6Absent).

// prepareTunConf keeps the TUN's IPv6 address (see above).
func (e *Mihomo) prepareTunConf(tunConf tunConfig) tunConfig { return tunConf }

// applyIPv6Policy records the mode; the refusal itself is part of the guard, installed before the
// device existed.
func (e *Mihomo) applyIPv6Policy(tunConf tunConfig) {
	switch {
	case len(tunConf.Inet6Address) == 0:
		e.ipv6Mode = IPv6Absent
	case e.ipv6Capable:
		e.ipv6Mode = IPv6Tunnel
	default:
		e.ipv6Mode = IPv6Rejected
	}
}

// releaseIPv6Policy: the refusal goes with the guard (afterTun).
func (e *Mihomo) releaseIPv6Policy() {
	e.ipv6Mode, e.ipv6Gateway = "", netip.Addr{}
}
