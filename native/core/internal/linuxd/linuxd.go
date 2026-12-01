// Package linuxd is the Linux daemon asterlinkd (handoff_linux.md section 6, round 3): the one
// root process that owns the Managed Core (session, configuration, meter, lease, TUN) and serves
// the local control socket that the asterlink command line and the desktop app talk to.
//
// The frame format and the command table are the Core's own (internal/ipc): every Core command is
// answered by ipc.HandleOne, the decoder the macOS/Windows pipes and the mobile binding use. Before
// a frame gets there the daemon decides only what the Core cannot know: who the caller is (kernel
// credentials, never anything the caller says), whether it may act on the session, whether the
// login goes to the API and device this installation was built for, and whether another mutating
// command is already running. Its own commands use the daemon_ prefix and never reach the Core.
//
// The policy (peer, command, ownership, version) is plain Go and unit-tested on every platform;
// the kernel and D-Bus facts (SO_PEERCRED, /proc, polkit, logind) live in the _linux files.
package linuxd

import (
	"path/filepath"
	"time"

	"asterlink/core/internal/apiclient"
	"asterlink/core/internal/ipc"
)

// Build is what asterlinkd was built for, stamped with -ldflags from apps/linux/.env
// (APP_ENV, API_BASE_URL) and the package version. A front end cannot change any of it.
type Build struct {
	Version string
	APIBase string
	Channel string
}

// ClientKind is the role of a front end: the command line keeps a resident session, the desktop
// app holds its session for as long as it is connected (D5).
type ClientKind string

const (
	ClientCLI ClientKind = "cli"
	ClientGUI ClientKind = "gui"
)

// SessionMode is how the current session ends (D5).
type SessionMode string

const (
	ModeNone SessionMode = "none"
	// ModeHeld: signed in by the desktop app; settled and signed out when that connection closes.
	ModeHeld SessionMode = "held"
	// ModeResident: signed in by the command line; ends only by logout, a daemon stop or shutdown.
	ModeResident SessionMode = "resident"
)

// Layout is where the daemon keeps its files and which programs may call it. The defaults are the
// packaged paths (handoff_linux.md 6.6, 9.1); tests use temporary directories.
type Layout struct {
	StateDir   string
	RuntimeDir string
	// Programs maps each installed front end to its role. A non-root caller must be one of them.
	Programs map[string]ClientKind
	// Group is the system group whose members may use the daemon from any login (SSH included).
	Group string
}

// Packaged paths.
const (
	DefaultStateDir   = "/var/lib/asterlink"
	DefaultRuntimeDir = "/run/asterlink"
	CLIPath           = "/usr/bin/asterlink"
	GUIPath           = "/usr/lib/asterlink/gui/AsterLink"
	GroupName         = "asterlink"
	// PolkitAction is declared by apps/linux/packaging/polkit/vip.asterlink.daemon.policy:
	// granted without a password to an active local desktop session, to nobody else.
	PolkitAction = "vip.asterlink.daemon.control"
)

func DefaultLayout() Layout {
	return Layout{
		StateDir: DefaultStateDir, RuntimeDir: DefaultRuntimeDir, Group: GroupName,
		Programs: map[string]ClientKind{CLIPath: ClientCLI, GUIPath: ClientGUI},
	}
}

func (l Layout) Socket() string       { return filepath.Join(l.RuntimeDir, "control.sock") }
func (l Layout) DeviceIDPath() string { return filepath.Join(l.StateDir, "device-id") }

// CoreDir is the Core's private working directory (the engine's per-run home), emptied at start.
func (l Layout) CoreDir() string { return filepath.Join(l.StateDir, "core") }

// UnattendedDir holds the remembered account of D3 (root 0700, its file 0600).
func (l Layout) UnattendedDir() string { return filepath.Join(l.StateDir, "unattended") }

// Daemon command names. They never reach the Core's decoder.
const (
	CmdDaemonHello  = "daemon_hello"
	CmdDaemonStatus = "daemon_status"
	// CmdDaemonRemember {"on": true} arms remembering the credentials of this connection's next
	// successful login (D3); {"on": false} forgets the remembered account. Command line only.
	CmdDaemonRemember = "daemon_remember"
	// CmdDaemonAutoconnect {"on": bool}: connect the last line when the daemon starts (needs a
	// remembered account).
	CmdDaemonAutoconnect = "daemon_autoconnect"
	// CmdDaemonDiagnose answers the preflight facts the daemon (root) can read (asterlink diagnose).
	CmdDaemonDiagnose = "daemon_diagnose"
)

// Error codes the daemon adds to the Core's. Clients branch on the code; the message is the
// Chinese text from apiclient.Message (D9) for the ones a person can act on.
const (
	CodeUnauthorized        = "unauthorized"
	CodePeerRejected        = "peer_rejected"
	CodeOwnerBusy           = "owner_busy"
	CodeBusy                = "busy"
	CodeVersionMismatch     = "version_mismatch"
	CodeLoginTargetMismatch = "login_target_mismatch"
	CodeDeviceMismatch      = "device_mismatch"
	CodeConnectionLimit     = "connection_limit"
	CodeHelloRequired       = "hello_required"
	CodeRememberRequired    = "remember_required"
	CodeUnattendedDamaged   = "unattended_damaged"
	CodeCredentialsRefused  = "credentials_refused"
)

// Limits (handoff_linux.md 6.2).
const (
	// FirstFrameLimit bounds the first frame, which must be daemon_hello.
	FirstFrameLimit = 4 << 10
	// FrameLimit bounds every later frame: the largest per-command limit (login, 16 KiB).
	FrameLimit = 16 << 10
	// PerUIDConnections and TotalConnections bound how many connections may be open at once.
	PerUIDConnections = 8
	TotalConnections  = 64
	// PerConnectionInFlight bounds the requests of one connection being answered at once.
	PerConnectionInFlight = 4
	// HeldEndBudget bounds the sign-out that follows a desktop app's connection closing; like the
	// service's Close (service.go) it covers the data path, the last report and the revocation.
	HeldEndBudget = 15 * time.Second
	// SleepBudget bounds the work done inside logind's delay inhibitor (its default limit is 5 s).
	SleepBudget = 4500 * time.Millisecond
	// MinAutoSessionLife: an automatic sign-in that is followed by another expiry sooner than this
	// is not repeated (one silent re-login, as on Windows): a server that keeps ending sessions at
	// once cannot make the daemon hammer its login endpoint. A deliberate login re-arms it.
	MinAutoSessionLife = 10 * time.Minute
)

// daemonLimits are the frame limits of the daemon's own commands.
var daemonLimits = map[string]int{CmdDaemonHello: 4 << 10, CmdDaemonStatus: 1 << 10, CmdDaemonRemember: 1 << 10,
	CmdDaemonAutoconnect: 1 << 10, CmdDaemonDiagnose: 1 << 10}

// mutating are the Core commands that change the session; one runs at a time (6.4).
var mutating = map[string]bool{
	ipc.CmdLogin: true, ipc.CmdSelectNode: true, ipc.CmdConnect: true, ipc.CmdDisconnect: true,
	ipc.CmdLogout: true, ipc.CmdRefreshCatalog: true,
}

// failure builds the error for a daemon code, with the Chinese text where a person can act on it.
func failure(code string) *ipc.Error {
	switch code {
	case CodeHelloRequired:
		return &ipc.Error{Code: code, Message: "the first request must be daemon_hello"}
	}
	return &ipc.Error{Code: code, Message: apiclient.Message(code)}
}
