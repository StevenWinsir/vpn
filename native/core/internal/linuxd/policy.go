package linuxd

import (
	"bytes"
	"context"
	"encoding/json"
	"slices"

	"asterlink/core/internal/ipc"
)

// Peer is what the kernel says about the other end of a connection (SO_PEERCRED at connect time,
// then /proc/<pid>). Nothing in it comes from the caller's own words.
type Peer struct {
	PID int32
	UID uint32
	GID uint32
	// Groups are the process's supplementary groups (/proc/<pid>/status), the primary one included.
	Groups []uint32
	// Exe is the running program (/proc/<pid>/exe); empty when it could not be read.
	Exe string
	// StartTime is field 22 of /proc/<pid>/stat: with the pid it names this process and no
	// later one that reuses the number (polkit's unix-process subject).
	StartTime uint64
}

// Authorizer asks polkit whether a process may perform PolkitAction without interaction. A nil
// Authorizer, or one that fails, grants nothing.
type Authorizer interface {
	Authorized(ctx context.Context, p Peer) (bool, error)
}

// PeerVerdict is the admission decision for one connection.
type PeerVerdict struct {
	Allowed bool
	// Code is CodePeerRejected or CodeUnauthorized when refused.
	Code string
	// Via is how the caller was admitted: root, group or polkit. Logged; never shown.
	Via string
	// Kind is the role of the installed program (non-root callers); empty for root.
	Kind ClientKind
	// Detail is a short English reason for the journal.
	Detail string
}

// AuthorizePeer applies D4. root may always use the daemon. Anyone else must be running one of the
// installed front ends (defence in depth: it cannot stop a process of the same user that injects
// into or impersonates that program, the same boundary as on Windows) and must either belong to
// the asterlink group or be granted PolkitAction (an active local desktop session). groupID is the
// group's id when it exists.
func AuthorizePeer(ctx context.Context, p Peer, layout Layout, groupID uint32, groupExists bool, polkit Authorizer) PeerVerdict {
	if p.UID == 0 {
		return PeerVerdict{Allowed: true, Via: "root", Detail: "root"}
	}
	kind, installed := layout.Programs[p.Exe]
	if p.Exe == "" || !installed {
		return PeerVerdict{Code: CodePeerRejected, Detail: "caller is not an installed AsterLink program"}
	}
	if groupExists && (p.GID == groupID || slices.Contains(p.Groups, groupID)) {
		return PeerVerdict{Allowed: true, Via: "group", Kind: kind, Detail: "member of " + layout.Group}
	}
	if polkit != nil {
		if ok, err := polkit.Authorized(ctx, p); err == nil && ok {
			return PeerVerdict{Allowed: true, Via: "polkit", Kind: kind, Detail: "active local session"}
		}
	}
	return PeerVerdict{Code: CodeUnauthorized, Kind: kind, Detail: "not root, not in the group, no active local session"}
}

// Hello is the daemon_hello payload: the front end's version (it must equal the daemon's, 6.5)
// and its role. A non-root caller's role must match the installed program it runs.
type Hello struct {
	AppVersion string     `json:"app_version"`
	Client     ClientKind `json:"client"`
}

// Decision is the command policy's verdict on one frame.
type Decision struct {
	Request ipc.Request
	// Daemon: a daemon_ command, answered by the daemon itself.
	Daemon bool
	// Mutating: a Core command that changes the session (one at a time).
	Mutating bool
	// Hello is the decoded daemon_hello payload.
	Hello *Hello
	// Toggle is the decoded {"on": bool} of daemon_remember and daemon_autoconnect.
	Toggle *bool
	// Login is the decoded login payload (kept only for the length of the command: D3 remembers it
	// after the server accepted it, when the connection asked for that).
	Login *loginPayload
	// Err refuses the frame; Request still carries what was decoded (request_id, generation).
	Err *ipc.Error
}

// loginPayload is the Core's login payload (internal/service), decoded just as strictly.
type loginPayload struct {
	Email      string `json:"email"`
	Password   string `json:"password"`
	APIBase    string `json:"api_base"`
	Channel    string `json:"channel"`
	DeviceID   string `json:"device_id"`
	AppVersion string `json:"app_version"`
}

func strictDecode(raw json.RawMessage, into any) bool {
	if len(raw) == 0 {
		raw = json.RawMessage("{}")
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	return decoder.Decode(into) == nil && !decoder.More()
}

// Evaluate decides what may happen to one frame before the Core sees it (6.3). The envelope is
// decoded by ipc.DecodeRequest, the Core's own strict decoder; a name it does not know is a daemon
// command only when the daemon's table has it. For login the target is pinned: api_base and
// channel must be the ones this daemon was built for, device_id the machine's, app_version the
// daemon's. The front end therefore cannot decide where a password is sent, which device it
// counts as, or which version the server sees.
func Evaluate(frame []byte, build Build, deviceID string) Decision {
	request, bad := ipc.DecodeRequest(frame)
	if bad != nil && bad.Code == ipc.CodeUnknownCommand {
		limit, known := daemonLimits[request.Command]
		if !known {
			return Decision{Request: request, Err: bad}
		}
		if len(frame) > limit {
			return Decision{Request: request, Daemon: true, Err: &ipc.Error{Code: ipc.CodePayloadTooLarge, Message: "request too large for command"}}
		}
		if request.ProtocolVersion != ipc.ProtocolVersion {
			return Decision{Request: request, Daemon: true, Err: &ipc.Error{Code: ipc.CodeProtocolUnsupported, Message: "protocol version not supported"}}
		}
		d := Decision{Request: request, Daemon: true}
		switch request.Command {
		case CmdDaemonHello:
			var hello Hello
			if !strictDecode(request.Payload, &hello) || hello.AppVersion == "" || len(hello.AppVersion) > 64 ||
				(hello.Client != ClientCLI && hello.Client != ClientGUI) {
				d.Err = &ipc.Error{Code: ipc.CodeInvalidRequest, Message: "invalid daemon_hello payload"}
				return d
			}
			d.Hello = &hello
		case CmdDaemonStatus, CmdDaemonDiagnose:
			if !strictDecode(request.Payload, &struct{}{}) {
				d.Err = &ipc.Error{Code: ipc.CodeInvalidRequest, Message: request.Command + " takes no payload"}
			}
		case CmdDaemonRemember, CmdDaemonAutoconnect:
			var toggle struct {
				On *bool `json:"on"`
			}
			if !strictDecode(request.Payload, &toggle) || toggle.On == nil {
				d.Err = &ipc.Error{Code: ipc.CodeInvalidRequest, Message: request.Command + ` needs {"on": true|false}`}
				return d
			}
			d.Toggle = toggle.On
		}
		return d
	}
	if bad != nil {
		return Decision{Request: request, Err: bad}
	}
	d := Decision{Request: request, Mutating: mutating[request.Command]}
	if request.Command == ipc.CmdLogin {
		var in loginPayload
		if !strictDecode(request.Payload, &in) {
			d.Err = &ipc.Error{Code: ipc.CodeInvalidRequest, Message: "malformed login payload"}
			return d
		}
		d.Login = &in
		switch {
		case in.APIBase != build.APIBase || in.Channel != build.Channel:
			d.Err = failure(CodeLoginTargetMismatch)
		case in.DeviceID != deviceID:
			d.Err = failure(CodeDeviceMismatch)
		case in.AppVersion != build.Version:
			d.Err = failure(CodeVersionMismatch)
		}
	}
	return d
}
