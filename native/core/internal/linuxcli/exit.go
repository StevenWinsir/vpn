// Package linuxcli is the asterlink command line (handoff_linux.md section 7, round 4): a remote
// control of asterlinkd over /run/asterlink/control.sock. It keeps no token, parses no node, counts
// no traffic: every decision is the daemon's (and inside it the Core's); this package only asks and
// shows the answer. All error text is the Core's Chinese wording (apiclient.Message, D9); --json
// prints stable codes only.
//
// The package is plain Go and unit-tested on every platform with a fake daemon; the terminal and
// the socket of a real machine are wired in by cmd/asterlink.
package linuxcli

// Exit codes. They are part of the command line's contract (docs/linux-cli.md): scripts branch on
// them, so a value never changes meaning.
const (
	ExitOK = 0
	// ExitFailure: anything not listed below (this machine cannot connect, the daemon is busy with
	// another command, a damaged installation).
	ExitFailure = 1
	// ExitUsage: an unknown command or option, a missing argument, no password given.
	ExitUsage = 2
	// ExitNotSignedIn: the command needs a session and there is none (or the server ended it).
	ExitNotSignedIn = 3
	// ExitPermission: this user may not use AsterLink, or another user owns the session.
	ExitPermission = 4
	// ExitRefused: the service refused (wrong password, no plan, plan ended, quota used up, device
	// limit, line full or unavailable, ...).
	ExitRefused = 5
	// ExitNetwork: the service could not be reached.
	ExitNetwork = 6
	// ExitDaemon: the AsterLink daemon is not running (or not installed).
	ExitDaemon = 7
	// ExitVersion: the command line and the daemon are of different versions (an upgrade is half done).
	ExitVersion = 8
)

// ExitCodes lists every exit code with its stable name (docs and the --json output).
var ExitCodes = map[int]string{
	ExitOK: "ok", ExitFailure: "failure", ExitUsage: "usage", ExitNotSignedIn: "not_signed_in", ExitPermission: "permission",
	ExitRefused: "refused", ExitNetwork: "network", ExitDaemon: "daemon_unreachable", ExitVersion: "version_mismatch",
}

var exitByCode = map[string]int{
	"usage": ExitUsage, "password_required": ExitUsage, "no_terminal": ExitUsage, "node_not_found": ExitUsage,

	"not_signed_in": ExitNotSignedIn, "native_session_required": ExitNotSignedIn, "native_session_expired": ExitNotSignedIn,
	"session_mismatch": ExitNotSignedIn, "subscription_changed": ExitNotSignedIn, "metering_source_mismatch": ExitNotSignedIn,

	"unauthorized": ExitPermission, "peer_rejected": ExitPermission, "owner_busy": ExitPermission, "connection_limit": ExitPermission,

	"network_unreachable": ExitNetwork, "tls_failure": ExitNetwork, "auth_unavailable": ExitNetwork,
	"client_service_unavailable": ExitNetwork, "bad_response": ExitNetwork, "rate_limited": ExitNetwork,
	"node_catalog_disabled": ExitNetwork,

	"daemon_unreachable": ExitDaemon,
	"version_mismatch":   ExitVersion,

	// This machine, the daemon or the installation, not the account.
	"busy": ExitFailure, "invalid_request": ExitFailure, "login_target_mismatch": ExitFailure, "device_mismatch": ExitFailure,
	"protocol_unsupported": ExitFailure, "payload_too_large": ExitFailure, "unknown_command": ExitFailure, "not_implemented": ExitFailure,
	"hello_required": ExitFailure, "stale_generation": ExitFailure, "stale_catalog": ExitFailure, "invalid_api_base": ExitFailure,
	"tun_permission": ExitFailure, "tun_device_missing": ExitFailure, "os_unsupported": ExitFailure, "firewall_unavailable": ExitFailure,
	"tun_in_use": ExitFailure, "network_restore_failed": ExitFailure, "dns_unsupported": ExitFailure, "vpn_conflict": ExitFailure,
	"no_network": ExitFailure, "tun_unavailable": ExitFailure, "unattended_damaged": ExitFailure, "invalid_core_counters": ExitFailure,
}

// ExitFor maps a stable error code to the exit code. Any other code from the service is a refusal.
func ExitFor(code string) int {
	if code == "" {
		return ExitOK
	}
	if exit, ok := exitByCode[code]; ok {
		return exit
	}
	return ExitRefused
}
