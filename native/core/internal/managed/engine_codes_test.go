package managed

import (
	"fmt"
	"testing"

	"asterlink/core/internal/apiclient"
)

// Every engine failure, wrapped as the engines wrap them, maps to its own stable code, and every
// code has its own Chinese text in the Core (handoff_linux.md 5.2: "每个失败原因都新增一个错误码").
func TestEngineFailuresHaveCodesAndText(t *testing.T) {
	generic := apiclient.Message("totally_unknown_code")
	seen := map[string]bool{}
	for err, want := range map[error]string{
		ErrTunUnavailable: "tun_unavailable", ErrVPNConflict: "vpn_conflict", ErrNoNetwork: "no_network",
		ErrTunnelUnhealthy: "tunnel_unhealthy", ErrTunnelFailed: "tunnel_failed",
		ErrTunPermission: "tun_permission", ErrTunDevice: "tun_device_missing", ErrOSUnsupported: "os_unsupported",
		ErrFirewallUnavailable: "firewall_unavailable", ErrTunBusy: "tun_in_use", ErrNetworkRestore: "network_restore_failed",
		ErrDNSUnsupported: "dns_unsupported",
	} {
		wrapped := fmt.Errorf("%w: detail", err)
		if got := engineCode(wrapped); got != want {
			t.Errorf("%v -> %q, want %q", err, got, want)
		}
		if text := apiclient.Message(want); text == generic {
			t.Errorf("%s has no text of its own", want)
		}
		if seen[want] {
			t.Errorf("%s used twice", want)
		}
		seen[want] = true
	}
}
