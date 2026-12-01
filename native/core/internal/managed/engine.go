package managed

import (
	"context"
	"errors"

	"asterlink/core/internal/network"
)

// Engine failures with a stable meaning for the state machine.
var (
	// ErrTunUnavailable: this build or platform has no tunnel (stage 2 behaviour, and
	// every non-macOS host).
	ErrTunUnavailable = errors.New("tun unavailable in this build")
	// ErrVPNConflict: another VPN already owns the routes.
	ErrVPNConflict = errors.New("another vpn is active")
	// ErrNoNetwork: no physical default route.
	ErrNoNetwork = errors.New("no physical network")
	// ErrTunnelFailed: the device or its routes never appeared.
	ErrTunnelFailed = errors.New("tunnel did not start")
	// ErrTunnelUnhealthy: the tunnel exists but forwarding through the node failed.
	ErrTunnelUnhealthy = errors.New("tunnel does not forward")

	// Linux preflight refusals (handoff_linux.md 5.2): each reason has its own code.
	// ErrTunPermission: the process lacks CAP_NET_ADMIN/CAP_NET_RAW or may not open the TUN device.
	ErrTunPermission = errors.New("missing network privileges")
	// ErrTunDevice: the kernel offers no TUN device (/dev/net/tun).
	ErrTunDevice = errors.New("no tun device")
	// ErrOSUnsupported: the kernel is older than the supported floor.
	ErrOSUnsupported = errors.New("operating system too old")
	// ErrFirewallUnavailable: nf_tables does not answer, so the guard cannot exist.
	ErrFirewallUnavailable = errors.New("nf_tables unavailable")
	// ErrTunBusy: the Core's TUN device already exists (another AsterLink tunnel is running).
	ErrTunBusy = errors.New("tunnel device already in use")
	// ErrNetworkRestore: a previous session's changes could not be put back (damaged record or backup).
	ErrNetworkRestore = errors.New("previous network changes could not be restored")
	// ErrDNSUnsupported: the system resolver's manager cannot be driven.
	ErrDNSUnsupported = errors.New("system resolver cannot be configured")
)

// engineCode maps an engine failure to its stable IPC error code.
func engineCode(err error) string {
	switch {
	case errors.Is(err, ErrTunUnavailable):
		return "tun_unavailable"
	case errors.Is(err, ErrVPNConflict):
		return "vpn_conflict"
	case errors.Is(err, ErrNoNetwork):
		return "no_network"
	case errors.Is(err, ErrTunnelUnhealthy):
		return "tunnel_unhealthy"
	case errors.Is(err, ErrTunPermission):
		return "tun_permission"
	case errors.Is(err, ErrTunDevice):
		return "tun_device_missing"
	case errors.Is(err, ErrOSUnsupported):
		return "os_unsupported"
	case errors.Is(err, ErrFirewallUnavailable):
		return "firewall_unavailable"
	case errors.Is(err, ErrTunBusy):
		return "tun_in_use"
	case errors.Is(err, ErrNetworkRestore):
		return "network_restore_failed"
	case errors.Is(err, ErrDNSUnsupported):
		return "dns_unsupported"
	default:
		return "tunnel_failed"
	}
}

// Engine is the adapter between the managed state machine and the embedded Mihomo.
// The sequence is fixed: Preflight, Start (only after every authorization gate and the
// first metering acknowledgement), Verify, and later Stop. Start receives the single
// validated Profile and nothing else.
type Engine interface {
	// Preflight checks for conflicting VPNs and returns the physical egress that the
	// tunnel's outer connections and the Core's API calls must use.
	Preflight(ctx context.Context) (network.Interface, error)
	Start(ctx context.Context, profile Profile) error
	// Verify proves the tunnel forwards real traffic through the node.
	Verify(ctx context.Context) error
	// Totals are cumulative proxy-only bytes since the process started (never reset
	// while running, except by an engine restart the meter re-baselines on).
	Totals() (upload, download int64, err error)
	// Stop closes the data path. It is idempotent and must not block on the network.
	Stop() error
}

type unavailableEngine struct{}

func (unavailableEngine) Preflight(context.Context) (network.Interface, error) {
	return network.Interface{}, nil
}
func (unavailableEngine) Start(context.Context, Profile) error { return ErrTunUnavailable }
func (unavailableEngine) Verify(context.Context) error         { return ErrTunUnavailable }
func (unavailableEngine) Totals() (int64, int64, error)        { return 0, 0, nil }
func (unavailableEngine) Stop() error                          { return nil }

// UnavailableEngine refuses to start; it backs builds without a tunnel component.
func UnavailableEngine() Engine { return unavailableEngine{} }
