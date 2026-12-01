// Package linuxnet owns every change the Linux Core makes to the host's network configuration
// outside its TUN device (handoff_linux.md 5.4-5.9): the system resolver, the firewall allowance
// for the TUN, the Core's own nftables table (inbound protection and the IPv6 refusal) and the
// policy rules the TUN listener installs. Each change is written to a recovery record BEFORE it is
// made, and removed from it after it was undone, so a Core killed at any point leaves a record
// from which Recover puts the machine back: after a crash, at the next start, from the service
// manager's stop hook and from the uninstaller (`--recover-network`, the single recovery entry).
//
// The record lives in a persistent directory (/var/lib/asterlink), not in /run: a rewritten
// /etc/resolv.conf survives a reboot, so "crashed, then the machine restarted" must still be
// recoverable. It never contains credentials, tokens or node parameters.
//
// The decisions (which DNS mechanism, which firewall needs an allowance, what a resolv.conf
// becomes) are plain functions in untagged files and are unit-tested on every host; the files
// ending in _linux.go execute them.
package linuxnet

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
)

// DefaultDir is the Core's persistent state directory on Linux (handoff_linux.md 6.6).
const DefaultDir = "/var/lib/asterlink"

// RecordName is the recovery record inside the state directory.
const RecordName = "network-recovery.json"

// RecordVersion is the current record format.
const RecordVersion = 1

var (
	// ErrRecordCorrupt: the record exists but cannot be read. Nothing is guessed: the caller
	// refuses to connect until it is repaired (handoff_linux.md 5.4).
	ErrRecordCorrupt = errors.New("network recovery record is unreadable")
	// ErrBackupCorrupt: the saved copy of /etc/resolv.conf does not match its recorded digest.
	ErrBackupCorrupt = errors.New("resolv.conf backup is damaged")
	// ErrTunnelRunning: recovery was asked for while the TUN device still exists, i.e. a live
	// process owns the tunnel; its configuration is left alone.
	ErrTunnelRunning = errors.New("the tunnel device is still held by a running process")
)

// Record lists what is currently changed on the host. An empty record is deleted.
type Record struct {
	Version  int              `json:"version"`
	Device   string           `json:"device"`
	Tun      *TunChange       `json:"tun,omitempty"`
	Guard    *GuardChange     `json:"guard,omitempty"`
	DNS      *DNSChange       `json:"dns,omitempty"`
	Firewall []FirewallChange `json:"firewall,omitempty"`
}

// TunChange: the TUN listener's policy rules (priorities RuleFirst..RuleLast, both families) and
// its routing table may exist. The listener removes them on a clean stop; after a kill they stay.
type TunChange struct {
	Table     int `json:"table"`
	RuleFirst int `json:"rule_first"`
	RuleLast  int `json:"rule_last"`
}

// GuardChange: the Core's own nftables table and its fwmark policy rules.
type GuardChange struct {
	Table        string `json:"table"`
	Mark         uint32 `json:"mark"`
	RulePriority int    `json:"rule_priority"`
	// ValidMark lists the interfaces whose net.ipv4.conf.<if>.src_valid_mark the guard switched
	// from 0 to 1 (strict reverse-path filtering, see guard_linux.go); they go back to 0.
	ValidMark []string `json:"src_valid_mark,omitempty"`
}

// DNS mechanisms (handoff_linux.md 5.4).
const (
	MechanismResolved       = "resolved"
	MechanismNetworkManager = "networkmanager"
	MechanismStatic         = "static"
)

// DNSChange is how the system resolver was pointed into the tunnel.
type DNSChange struct {
	Mechanism string `json:"mechanism"`
	// Link is the device whose resolved settings were set (resolved).
	Link string `json:"link,omitempty"`
	// Devices are the NetworkManager devices whose applied DNS was modified (not their profiles).
	Devices []string `json:"devices,omitempty"`
	// Static describes the replaced resolv.conf and its backup.
	Static *StaticBackup `json:"static,omitempty"`
}

// StaticBackup describes the original /etc/resolv.conf. The content itself is in BackupName.
type StaticBackup struct {
	Path    string `json:"path"`
	Existed bool   `json:"existed"`
	// Symlink is the original link target when the path was a symbolic link.
	Symlink       string `json:"symlink,omitempty"`
	Mode          uint32 `json:"mode"`
	UID           int    `json:"uid"`
	GID           int    `json:"gid"`
	BackupSHA256  string `json:"backup_sha256"`
	WrittenSHA256 string `json:"written_sha256,omitempty"`
	// InPlace is true when the file is a mount point (a bind mount, as in a container or under
	// `ip netns exec`) and could only be rewritten in place, not replaced by rename.
	InPlace bool `json:"in_place,omitempty"`
}

// BackupName is the saved original resolv.conf inside the state directory.
const BackupName = "resolv.conf.backup"

// Firewall change kinds (handoff_linux.md 5.7).
const (
	FirewallFirewalld = "firewalld"
	FirewallIptables  = "iptables"
	FirewallIp6tables = "ip6tables"
	FirewallNft       = "nft"
)

// FirewallChange is one runtime allowance for the TUN device.
type FirewallChange struct {
	Kind string `json:"kind"`
	// Zone (firewalld) is the zone the device was added to; Previous is the zone it was in.
	Zone     string `json:"zone,omitempty"`
	Previous string `json:"previous,omitempty"`
	// Comment (iptables) is whether the rule carries the comment match.
	Comment bool `json:"comment,omitempty"`
	// Family, Table and Chain (nft) locate the base chain the accept rule was inserted into.
	Family string `json:"family,omitempty"`
	Table  string `json:"table,omitempty"`
	Chain  string `json:"chain,omitempty"`
}

// Empty reports whether nothing is changed any more.
func (r Record) Empty() bool {
	return r.Tun == nil && r.Guard == nil && r.DNS == nil && len(r.Firewall) == 0
}

// Store is the record in one state directory. Its methods serialise on one mutex.
type Store struct {
	Dir string
	mu  sync.Mutex
}

func (s *Store) path() string { return filepath.Join(s.Dir, RecordName) }

// Load returns the record; found is false when there is none.
func (s *Store) Load() (record Record, found bool, err error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.loadLocked()
}

func (s *Store) loadLocked() (Record, bool, error) {
	data, err := os.ReadFile(s.path())
	if errors.Is(err, os.ErrNotExist) {
		return Record{}, false, nil
	}
	if err != nil {
		return Record{}, true, fmt.Errorf("%w: %w", ErrRecordCorrupt, err)
	}
	var r Record
	if err := json.Unmarshal(data, &r); err != nil || r.Version != RecordVersion || r.Device == "" {
		return Record{}, true, ErrRecordCorrupt
	}
	return r, true, nil
}

// update applies fn to the current record (a new one for device when none exists) and writes the
// result durably, or deletes the file when the record became empty.
func (s *Store) update(device string, fn func(*Record)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	r, found, err := s.loadLocked()
	if err != nil {
		return err
	}
	if !found {
		r = Record{Version: RecordVersion, Device: device}
	}
	fn(&r)
	if r.Empty() {
		if err := os.Remove(s.path()); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
		return nil
	}
	data, err := json.MarshalIndent(r, "", "  ")
	if err != nil {
		return err
	}
	return writeFileDurably(s.path(), data, 0o600)
}

// writeFileDurably replaces path atomically: a temporary file in the same directory is written,
// synced and renamed over it, then the directory is synced so the rename itself survives a crash.
func writeFileDurably(path string, data []byte, mode os.FileMode) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".*")
	if err != nil {
		return err
	}
	name := tmp.Name()
	defer os.Remove(name)
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Chmod(mode); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(name, path); err != nil {
		return err
	}
	if d, err := os.Open(dir); err == nil {
		_ = d.Sync()
		d.Close()
	}
	return nil
}
