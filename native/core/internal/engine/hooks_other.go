//go:build !linux || android

package engine

// The TUN hooks exist for Linux only (platform_linux.go): there the Core itself installs the guard
// and the firewall allowance around the device. Every other platform's device and routes go with
// the listener (macOS, Windows) or with the host's VPN service (Android, iOS).

func (e *Mihomo) beforeTun(tunConfig) error { return nil }

func (e *Mihomo) afterTun() {}

// RecoverNetwork is the single recovery entry (`--recover-network`, every Core start): on these
// platforms the only change that can outlive the Core is the system resolver capture.
func RecoverNetwork() error { return RestoreSystemDNS() }
