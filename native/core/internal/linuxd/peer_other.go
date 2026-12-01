//go:build !linux || android

package linuxd

import (
	"context"
	"errors"
	"net"
	"time"
)

// The daemon runs on Linux only. These stand-ins let the portable policy and server tests build
// and run on the developer's Mac; the tests inject their own peer facts.

var errLinuxOnly = errors.New("asterlinkd runs on Linux only")

func PeerOf(*net.UnixConn) (Peer, error) { return Peer{}, errLinuxOnly }

func GroupID(string) (uint32, bool) { return 0, false }

func SystemAuthorizer(layout Layout, _ *Logger) func(context.Context, Peer) PeerVerdict {
	return func(ctx context.Context, p Peer) PeerVerdict { return AuthorizePeer(ctx, p, layout, 0, false, nil) }
}

type SleepWatch struct {
	Log     *Logger
	OnSleep func(context.Context)
	Budget  time.Duration
}

func (w *SleepWatch) Start() error { return errLinuxOnly }
func (w *SleepWatch) Stop()        {}
