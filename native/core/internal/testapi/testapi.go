// Package testapi is a miniature of the v1 native client API (login, session, catalog, config,
// online leases, traffic ledger, logout) for the Linux daemon's tests (handoff_linux.md round 3):
// the unit tests of internal/linuxd and the asterlink-daemontest tool that runs under real systemd.
// It serves one account and one or two lines whose profile points at a controlled test node.
//
// TEST ONLY. It is never linked into a product binary; scripts/test-native-linux.py checks that
// asterlinkd's dependency list does not contain it. It keeps the server's rules that the daemon's
// acceptance depends on: a traffic batch is applied once per sequence and replayed verbatim, a
// release ends the lease, a logout ends the token. Everything it saw is readable through State.
package testapi

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"time"

	"asterlink/core/internal/apiclient"
)

// Fixed identities. Documentation-style UUIDs; nothing here is a secret of a real system.
const (
	NodeA     = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
	NodeB     = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
	ServerA   = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
	SessionID = "11111111-1111-4111-8111-111111111111"
	UserID    = "22222222-2222-4222-8222-222222222222"
	Email     = "linux-daemon@test.invalid"
	Path      = "/api/v1/client"
)

// Proxy is the line every node of the catalog leads to (the controlled test node's shadowsocks
// inbound). Its fields go into the profile document only, never into State.
type Proxy struct {
	Server   string
	Port     int
	Cipher   string
	Password string
}

// Options configure a Server.
type Options struct {
	Password string
	Proxy    Proxy
	// AdmitDelay holds every POST /connections this long before answering (a slow connect).
	AdmitDelay time.Duration
	// ReportInterval is the session's report interval in seconds (default 2).
	ReportInterval int
	// Account, when set, replaces the default plan, quota and lines (the website guide's demo
	// transcript uses the desktop preview's names; see linuxcli's guide test).
	Account *Account
}

// Account is the plan and the lines the server answers with.
type Account struct {
	// Email is the account's address (default Email).
	Email                      string
	PlanName                   string
	RemainingBytes, TotalBytes int64
	Expires                    time.Time
	Nodes                      []apiclient.NodeChoice
}

// Release is one POST /connections/:id/release the server applied.
type Release struct {
	ID     string    `json:"id"`
	Reason string    `json:"reason"`
	At     time.Time `json:"at"`
	// Sequence is the ledger sequence the server had confirmed when the release came.
	Sequence int64 `json:"sequence"`
}

// State is what the server saw; tests and the systemd suite assert on it.
type State struct {
	Logins        int       `json:"logins"`
	Logouts       int       `json:"logouts"`
	LastLogoutAt  time.Time `json:"last_logout_at"`
	Admissions    int       `json:"admissions"`
	ActiveLeases  int       `json:"active_leases"`
	Releases      []Release `json:"releases"`
	Reports       int       `json:"reports"`
	LastSequence  int64     `json:"last_sequence"`
	UploadBytes   int64     `json:"upload_bytes"`
	DownloadBytes int64     `json:"download_bytes"`
	LastReportAt  time.Time `json:"last_report_at"`
	DeviceIDs     []string  `json:"device_ids"`
	Platforms     []string  `json:"platforms"`
	AppVersions   []string  `json:"app_versions"`
	// TokenLive: the token issued by the last login has not been logged out.
	TokenLive bool `json:"token_live"`
}

type lease struct {
	id, group, state string
}

// Server is the HTTP handler. Use Handler() with any listener.
type Server struct {
	opts Options
	// AdmitDelay, when set, replaces Options.AdmitDelay and is asked at every admission.
	AdmitDelay func() time.Duration

	mu       sync.Mutex
	token    string
	tokens   int
	session  apiclient.Session
	nodes    []apiclient.NodeChoice
	leases   map[string]*lease
	byKey    map[string]string
	seq      int
	reports  map[int64]apiclient.Counters
	state    State
	revision int
	// expired: the current token's session has passed its absolute lifetime (SESSION_HOURS);
	// password is the account's password now (SetPassword).
	expired  bool
	password string
}

// New returns a server with a VIP-like account: 1 GiB of quota, a one-hour subscription.
func New(opts Options) *Server {
	if opts.ReportInterval <= 0 {
		opts.ReportInterval = 2
	}
	now := time.Now().UTC()
	expires := now.Add(30 * 24 * time.Hour)
	s := &Server{opts: opts, leases: map[string]*lease{}, byKey: map[string]string{}, reports: map[int64]apiclient.Counters{}, password: opts.Password}
	s.session = apiclient.Session{
		SubscriptionExpiresAt: &expires, SessionIdleTimeout: 180, SessionID: SessionID, ExpiresAt: now.Add(12 * time.Hour),
		Reason: "profile_required", RemainingBytes: 1 << 30, TotalBytes: 1 << 30, PlanName: "VIP",
		ReportInterval: opts.ReportInterval, LeaseSeconds: 90, MeteringSource: "client_reported", RatePermille: 1000,
	}
	s.nodes = []apiclient.NodeChoice{
		{ID: NodeA, Name: "HK Dedicated", Region: "HK", LineType: "dedicated", RatePermille: 1000, Version: 1},
		{ID: NodeB, Name: "JP Standard", Region: "JP", LineType: "direct", RatePermille: 500, Version: 1},
	}
	if a := opts.Account; a != nil {
		expires := a.Expires
		s.session.PlanName, s.session.RemainingBytes, s.session.TotalBytes = a.PlanName, a.RemainingBytes, a.TotalBytes
		s.session.SubscriptionExpiresAt = &expires
		s.nodes = a.Nodes
	}
	return s
}

// Handler serves the API under /api/v1/client.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc(Path+"/login", s.login)
	mux.HandleFunc(Path+"/session", s.authed(s.sessionHandler))
	mux.HandleFunc(Path+"/nodes", s.authed(s.nodesHandler))
	mux.HandleFunc(Path+"/config", s.authed(s.config))
	mux.HandleFunc(Path+"/traffic", s.authed(s.traffic))
	mux.HandleFunc(Path+"/connections", s.authed(s.connect))
	mux.HandleFunc(Path+"/connections/", s.authed(s.release))
	mux.HandleFunc(Path+"/logout", s.authed(s.logout))
	return mux
}

// Expire ends the current token's session as its absolute lifetime would: every later request with
// it is answered 401 native_session_expired, and its leases end.
func (s *Server) Expire() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.expired = true
	for _, l := range s.leases {
		if l.state == apiclient.ConnectionActive {
			l.state = "expired"
		}
	}
}

// SetPassword changes the account's password (a change on the website).
func (s *Server) SetPassword(password string) {
	s.mu.Lock()
	s.password = password
	s.mu.Unlock()
}

// State returns a copy of what the server saw.
func (s *Server) State() State {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := s.state
	out.Releases = append([]Release(nil), s.state.Releases...)
	out.DeviceIDs = append([]string(nil), s.state.DeviceIDs...)
	out.Platforms = append([]string(nil), s.state.Platforms...)
	out.AppVersions = append([]string(nil), s.state.AppVersions...)
	out.ActiveLeases = 0
	for _, l := range s.leases {
		if l.state == apiclient.ConnectionActive {
			out.ActiveLeases++
		}
	}
	out.LastSequence, out.UploadBytes, out.DownloadBytes = s.session.LastSequence, s.session.UploadBytes, s.session.DownloadBytes
	out.TokenLive = s.token != ""
	return out
}

func sha(text string) string {
	digest := sha256.Sum256([]byte(text))
	return hex.EncodeToString(digest[:])
}

// profile is the exact single-node document shape the server's catalog emits.
func (s *Server) profile(name string) string {
	p := s.opts.Proxy
	return fmt.Sprintf("mode: rule\nproxies:\n    - name: %s\n      type: ss\n      server: %s\n      port: %d\n      cipher: %s\n      password: %s\n      udp: true\n"+
		"proxy-groups:\n    - name: VPN\n      type: select\n      proxies:\n        - %s\nrules:\n    - MATCH,VPN\n", name, p.Server, p.Port, p.Cipher, p.Password, name)
}

func writeError(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"code": code, "message": "server text is never shown"}})
}

func writeJSON(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}

func (s *Server) authed(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		s.mu.Lock()
		ok := s.token != "" && r.Header.Get("Authorization") == "Bearer "+s.token
		expired := ok && s.expired
		s.mu.Unlock()
		if expired {
			writeError(w, http.StatusUnauthorized, "native_session_expired")
			return
		}
		if !ok {
			writeError(w, http.StatusUnauthorized, "native_session_required")
			return
		}
		next(w, r)
	}
}

// sessionLocked is the session as the server reports it now.
func (s *Server) sessionLocked() apiclient.Session {
	out := s.session
	out.ServerTime = time.Now().UTC()
	if out.CanConnect {
		deadline := out.ServerTime.Add(time.Duration(out.LeaseSeconds) * time.Second)
		out.AuthorizationExpiresAt = &deadline
	}
	return out
}

func (s *Server) login(w http.ResponseWriter, r *http.Request) {
	var in apiclient.LoginRequest
	if r.Method != http.MethodPost || json.NewDecoder(r.Body).Decode(&in) != nil {
		writeError(w, http.StatusBadRequest, "invalid_client_login")
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.state.Logins++
	s.state.DeviceIDs = append(s.state.DeviceIDs, in.DeviceID)
	s.state.Platforms = append(s.state.Platforms, in.Platform)
	s.state.AppVersions = append(s.state.AppVersions, in.AppVersion)
	want := Email
	if a := s.opts.Account; a != nil && a.Email != "" {
		want = a.Email
	}
	if in.Email != want || in.Password != s.password {
		writeError(w, http.StatusUnauthorized, "invalid_credentials")
		return
	}
	// A new login replaces the previous token, as the server's one-session-per-device rule does.
	s.tokens++
	s.token = fmt.Sprintf("T%042d", s.tokens)
	s.expired = false
	s.session.ExpiresAt = time.Now().UTC().Add(12 * time.Hour)
	writeJSON(w, http.StatusOK, apiclient.LoginResponse{Token: s.token, User: apiclient.User{ID: UserID, Email: in.Email, Name: "Linux", Role: "user"},
		Session: s.sessionLocked()})
}

func (s *Server) sessionHandler(w http.ResponseWriter, _ *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	writeJSON(w, http.StatusOK, s.sessionLocked())
}

func (s *Server) catalogLocked() apiclient.Catalog {
	c := apiclient.Catalog{SessionID: s.session.SessionID, Nodes: append([]apiclient.NodeChoice(nil), s.nodes...)}
	if s.session.ConnectionID != "" {
		c.Connection = &apiclient.CatalogConnection{ID: s.session.ConnectionID, State: s.session.ConnectionState}
	}
	c.Revision = sha(fmt.Sprintf("%d|%s|%s", s.revision, s.session.ConnectionID, s.session.ConnectionState))
	return c
}

// nodesHandler long-polls up to 20 seconds while the revision is unchanged.
func (s *Server) nodesHandler(w http.ResponseWriter, r *http.Request) {
	deadline := time.Now().Add(20 * time.Second)
	for {
		s.mu.Lock()
		c := s.catalogLocked()
		s.mu.Unlock()
		if r.URL.Query().Get("revision") != c.Revision || time.Now().After(deadline) {
			writeJSON(w, http.StatusOK, c)
			return
		}
		select {
		case <-r.Context().Done():
			return
		case <-time.After(100 * time.Millisecond):
		}
	}
}

func (s *Server) nodeLocked(id string) *apiclient.NodeChoice {
	for i := range s.nodes {
		if s.nodes[i].ID == id {
			return &s.nodes[i]
		}
	}
	return nil
}

func (s *Server) config(w http.ResponseWriter, r *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	node := s.nodeLocked(r.URL.Query().Get("node_id"))
	if node == nil {
		writeError(w, http.StatusServiceUnavailable, "client_config_unavailable")
		return
	}
	document := s.profile(node.Name)
	s.session.ProfileVersion, s.session.Reason, s.session.CanConnect = sha(document), "", true
	writeJSON(w, http.StatusOK, apiclient.ConfigResponse{YAML: document, Version: sha(document), Session: s.sessionLocked(), Nodes: s.nodes, NodeID: node.ID})
}

func (s *Server) connect(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeError(w, http.StatusMethodNotAllowed, "invalid_request")
		return
	}
	var in apiclient.ConnectionRequest
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	if decoder.Decode(&in) != nil {
		writeError(w, http.StatusBadRequest, "invalid_request")
		return
	}
	delay := s.opts.AdmitDelay
	if s.AdmitDelay != nil {
		delay = s.AdmitDelay()
	}
	if delay > 0 {
		select {
		case <-r.Context().Done():
			return
		case <-time.After(delay):
		}
	}
	key := r.Header.Get("Idempotency-Key")
	s.mu.Lock()
	defer s.mu.Unlock()
	s.state.Admissions++
	if in.LastSequence != s.session.LastSequence {
		writeError(w, http.StatusConflict, "traffic_sequence")
		return
	}
	node := s.nodeLocked(in.GroupID)
	if node == nil || key == "" {
		writeError(w, http.StatusServiceUnavailable, "group_unavailable")
		return
	}
	status := http.StatusCreated
	var l *lease
	if id, ok := s.byKey[key]; ok {
		l, status = s.leases[id], http.StatusOK
	} else {
		for _, old := range s.leases {
			if old.state == apiclient.ConnectionActive {
				old.state = apiclient.ConnectionEnded // this device's older lease is replaced
			}
		}
		s.seq++
		l = &lease{id: fmt.Sprintf("77777777-7777-4777-8777-%012d", s.seq), group: node.ID, state: apiclient.ConnectionActive}
		s.leases[l.id], s.byKey[key] = l, l.id
	}
	document := s.profile(node.Name)
	s.session.ProfileVersion, s.session.Reason, s.session.CanConnect = sha(document), "", true
	s.session.ConnectionID, s.session.ConnectionState = l.id, l.state
	expires := time.Now().UTC().Add(90 * time.Second)
	s.session.ConnectionExpiresAt = &expires
	writeJSON(w, status, apiclient.ConnectionResponse{
		Connection: apiclient.Connection{ID: l.id, GroupID: node.ID, State: l.state, ExpiresAt: expires},
		NodeID:     ServerA, YAML: document, Version: sha(document), Nodes: s.nodes, Session: s.sessionLocked(),
	})
}

func (s *Server) release(w http.ResponseWriter, r *http.Request) {
	id, ok := strings.CutSuffix(strings.TrimPrefix(r.URL.Path, Path+"/connections/"), "/release")
	var in struct {
		Reason string `json:"reason"`
	}
	_ = json.NewDecoder(r.Body).Decode(&in)
	s.mu.Lock()
	defer s.mu.Unlock()
	l := s.leases[id]
	if !ok || l == nil {
		writeError(w, http.StatusNotFound, "connection_not_found")
		return
	}
	switch in.Reason {
	case apiclient.ReleaseUser, apiclient.ReleaseStopped, apiclient.ReleaseNetworkChanged, apiclient.ReleaseLifecycle,
		apiclient.ReleaseTunnelUnhealthy, apiclient.ReleaseTunnelFailed:
	default:
		writeError(w, http.StatusBadRequest, "invalid_release")
		return
	}
	s.state.Releases = append(s.state.Releases, Release{ID: id, Reason: in.Reason, At: time.Now().UTC(), Sequence: s.session.LastSequence})
	l.state = apiclient.ConnectionEnded
	if s.session.ConnectionID == id {
		s.session.ConnectionState = apiclient.ConnectionEnded
	}
	writeJSON(w, http.StatusOK, apiclient.ReleaseResponse{Connection: apiclient.Connection{ID: id, GroupID: l.group, State: l.state}, Session: s.sessionLocked()})
}

// traffic applies a batch once per sequence; a replay must repeat the batch verbatim.
func (s *Server) traffic(w http.ResponseWriter, r *http.Request) {
	var in apiclient.Counters
	_ = json.NewDecoder(r.Body).Decode(&in)
	s.mu.Lock()
	defer s.mu.Unlock()
	ss := &s.session
	replayed := false
	if in.Sequence <= ss.LastSequence {
		if s.reports[in.Sequence] != in {
			writeError(w, http.StatusConflict, "traffic_conflict")
			return
		}
		replayed = true
	} else {
		if in.Sequence != ss.LastSequence+1 || in.UploadBytes < ss.UploadBytes || in.DownloadBytes < ss.DownloadBytes {
			writeError(w, http.StatusConflict, "traffic_sequence")
			return
		}
		delta := (in.UploadBytes - ss.UploadBytes) + (in.DownloadBytes - ss.DownloadBytes)
		ss.UsedUnits += delta * ss.RatePermille
		ss.UploadBytes, ss.DownloadBytes, ss.LastSequence = in.UploadBytes, in.DownloadBytes, in.Sequence
		ss.RemainingBytes = max(0, (ss.TotalBytes*1000-ss.UsedUnits)/1000)
		s.reports[in.Sequence] = in
		s.state.Reports++
		s.state.LastReportAt = time.Now().UTC()
	}
	writeJSON(w, http.StatusOK, map[string]any{"session": s.sessionLocked(), "replayed": replayed})
}

func (s *Server) logout(w http.ResponseWriter, _ *http.Request) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.state.Logouts++
	s.state.LastLogoutAt = time.Now().UTC()
	s.token = ""
	writeJSON(w, http.StatusOK, map[string]bool{"logged_out": true})
}
