//go:build !darwin && !windows && !linux

package engine

import (
	"context"
	"net/netip"

	"asterlink/core/internal/managed"
)

// Hosts without a TUN implementation (neither macOS, Windows, Linux nor the mobile hosts, which
// satisfy the darwin/linux tags): the Core compiles and refuses to connect.

func platformSupported() bool                          { return false }
func preflightPlatform(context.Context) error          { return managed.ErrTunUnavailable }
func attachTun(conf tunConfig) (tunConfig, error)      { return conf, managed.ErrTunUnavailable }
func releaseTun()                                      {}
func tunnelDevices() map[string]bool                   { return map[string]bool{} }
func tunReady(map[string]bool) bool                    { return false }
func captureSystemDNS(string) error                    { return ErrDNSCapture }
func RestoreSystemDNS() error                          { return nil }
func (e *Mihomo) prepareTunConf(c tunConfig) tunConfig { return c }
func (e *Mihomo) applyIPv6Policy(tunConfig)            { e.ipv6Mode = IPv6Absent }
func (e *Mihomo) releaseIPv6Policy()                   { e.ipv6Mode, e.ipv6Gateway = "", netip.Addr{} }
