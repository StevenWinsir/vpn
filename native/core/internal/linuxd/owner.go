package linuxd

import (
	"context"
	"sync"
)

// Owner is the session's owner (D5): the uid that signed in, how the session ends, and, for a
// held session, the connection holding it.
type Owner struct {
	UID  uint32
	Mode SessionMode
	Conn uint64
}

// Sessions is the ownership and serialisation state (6.4). It holds no session data; whether a
// session exists is the Core's answer (signedIn), so an owner can never outlive the session it
// names (a token the server ended, a logout from another path).
type Sessions struct {
	mu    sync.Mutex
	owner *Owner
	// slot admits one mutating command at a time; holder cancels the one running.
	slot   chan struct{}
	holder context.CancelFunc
	conn   uint64
}

func NewSessions() *Sessions { return &Sessions{slot: make(chan struct{}, 1)} }

// Current returns the owner, dropping it when the Core has no session any more.
func (s *Sessions) Current(signedIn bool) *Owner {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !signedIn {
		s.owner = nil
	}
	if s.owner == nil {
		return nil
	}
	o := *s.owner
	return &o
}

// Access decides whether uid may send a Core command to the session: anyone may while there is no
// session; while there is one, only its owner and root. Everyone else gets owner_busy, which says
// nothing about the session itself.
func (s *Sessions) Access(uid uint32, signedIn bool) string {
	o := s.Current(signedIn)
	if o != nil && uid != 0 && uid != o.UID {
		return CodeOwnerBusy
	}
	return ""
}

// TryBegin claims the mutating slot for conn without waiting; false means another mutating
// command is running (busy). cancel interrupts the command if the daemon must take the slot.
func (s *Sessions) TryBegin(conn uint64, cancel context.CancelFunc) bool {
	select {
	case s.slot <- struct{}{}:
		s.mu.Lock()
		s.holder, s.conn = cancel, conn
		s.mu.Unlock()
		return true
	default:
		return false
	}
}

// Begin claims the slot for the daemon itself (a held session's end, sleep, shutdown). With
// preempt, a running command is cancelled first: the Core ends a cancelled exchange promptly
// and discards its late result by generation. It gives up when ctx ends.
func (s *Sessions) Begin(ctx context.Context, preempt bool) bool {
	if preempt {
		s.mu.Lock()
		if s.holder != nil {
			s.holder()
		}
		s.mu.Unlock()
	}
	select {
	case s.slot <- struct{}{}:
		s.mu.Lock()
		s.holder, s.conn = nil, 0
		s.mu.Unlock()
		return true
	case <-ctx.Done():
		return false
	}
}

// Acquire waits for the slot like Begin without preempting, and records cancel as the holder, so
// that the daemon's own preempting Begin (a held session's end, sleep, shutdown) can interrupt the
// unattended worker. It gives up when ctx ends.
func (s *Sessions) Acquire(ctx context.Context, cancel context.CancelFunc) bool {
	select {
	case s.slot <- struct{}{}:
		s.mu.Lock()
		s.holder, s.conn = cancel, 0
		s.mu.Unlock()
		return true
	case <-ctx.Done():
		return false
	}
}

// End releases the slot.
func (s *Sessions) End() {
	s.mu.Lock()
	s.holder, s.conn = nil, 0
	s.mu.Unlock()
	<-s.slot
}

// SignedIn records a successful login by conn: the uid owns the session; the desktop app's login
// is held by its connection, the command line's is resident.
func (s *Sessions) SignedIn(uid uint32, kind ClientKind, conn uint64) {
	mode := ModeResident
	if kind == ClientGUI {
		mode = ModeHeld
	}
	s.mu.Lock()
	s.owner = &Owner{UID: uid, Mode: mode, Conn: conn}
	s.mu.Unlock()
}

// SignedOut forgets the owner (logout, a failed login that ended the old session).
func (s *Sessions) SignedOut() {
	s.mu.Lock()
	s.owner = nil
	s.mu.Unlock()
}

// HeldBy reports whether conn holds the session, i.e. whether its closing must end it.
func (s *Sessions) HeldBy(conn uint64) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.owner != nil && s.owner.Mode == ModeHeld && s.owner.Conn == conn
}

// Release forgets the owner if conn still holds the session (so a newer login is never undone).
func (s *Sessions) Release(conn uint64) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.owner != nil && s.owner.Mode == ModeHeld && s.owner.Conn == conn {
		s.owner = nil
		return true
	}
	return false
}
