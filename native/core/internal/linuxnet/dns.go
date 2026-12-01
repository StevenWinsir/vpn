//go:build !windows

package linuxnet

import (
	"errors"
	"fmt"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"
)

// System resolver capture (handoff_linux.md 5.4). The goal is the macOS one: every lookup of the
// machine is answered by the tunnel's resolver, so the node resolves real names. Leak protection
// does not depend on it (the TUN hijacks every port-53 packet, docs/linux-tun-probe.md 3.2); the
// capture makes the system resolver ask the tunnel directly instead of retrying and caching
// against servers it can no longer reach.

var (
	// ErrDNSUnsupported: resolv.conf names a manager that cannot be driven (its daemon or tool is
	// missing), so the resolver cannot be pointed into the tunnel.
	ErrDNSUnsupported = errors.New("the system resolver cannot be configured")
	// ErrDNSCapture: a mechanism was found but the change did not take effect.
	ErrDNSCapture = errors.New("the system resolver did not take the tunnel's server")
)

// Paths read by the capture; variables only for tests.
var (
	ResolvPath       = "/etc/resolv.conf"
	resolvedUpstream = "/run/systemd/resolve/resolv.conf"
	nmUpstream       = "/run/NetworkManager/no-stub-resolv.conf"
	// linkExists reports whether a network device exists (resolved and NM forget a vanished one).
	linkExists = func(name string) bool { _, err := net.InterfaceByName(name); return err == nil }
	// settle is how long NetworkManager gets to rewrite resolv.conf after a change.
	settle = 5 * time.Second
)

// confDir is /proc/sys/net/ipv4/conf; a variable only for tests.
var confDir = "/proc/sys/net/ipv4/conf"

func readConf(iface, key string) string {
	data, _ := os.ReadFile(filepath.Join(confDir, iface, key))
	return string(data)
}

// procRoot is /proc; a variable only for tests.
var procRoot = "/proc"

// resolvedNamespace tells whether systemd-resolved runs in this process's network namespace. known
// is false when that cannot be told (no /proc access, resolved not running). A resolved in another
// namespace does not serve this one at all, and a link index sent to it would name one of ITS
// interfaces: inside `ip netns exec`, resolv.conf can still look like resolved's because the
// namespace's file is mounted onto the link's target (handoff_linux.md round 2, first CI run).
func resolvedNamespace() (same, known bool) {
	self, err := os.Readlink(filepath.Join(procRoot, "self", "ns", "net"))
	if err != nil {
		return false, false
	}
	entries, _ := os.ReadDir(procRoot)
	for _, e := range entries {
		if e.Name() == "" || e.Name()[0] < '0' || e.Name()[0] > '9' {
			continue
		}
		comm, err := os.ReadFile(filepath.Join(procRoot, e.Name(), "comm"))
		if err != nil || strings.TrimSpace(string(comm)) != "systemd-resolve" { // the kernel keeps 15 bytes of "systemd-resolved"
			continue
		}
		ns, err := os.Readlink(filepath.Join(procRoot, e.Name(), "ns", "net"))
		if err != nil {
			return false, false
		}
		return ns == self, true
	}
	return false, false
}

// checkResolved: resolved must answer and must serve this network namespace.
func checkResolved() error {
	if same, known := resolvedNamespace(); known && !same {
		return fmt.Errorf("%w: systemd-resolved serves another network namespace", ErrDNSUnsupported)
	}
	if _, err := Run("resolvectl", "status", "--no-pager"); err != nil {
		return fmt.Errorf("%w: systemd-resolved does not answer: %v", ErrDNSUnsupported, err)
	}
	return nil
}

// DNSOptions name the tunnel device and its resolver.
type DNSOptions struct {
	Device string
	Server string
}

// ReadResolvConf reads path without following a symbolic link for the link itself.
func ReadResolvConf(path string) (ResolvConf, error) {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		return ResolvConf{}, nil
	}
	if err != nil {
		return ResolvConf{}, err
	}
	rc := ResolvConf{Exists: true, IsSymlink: info.Mode()&os.ModeSymlink != 0}
	if rc.IsSymlink {
		rc.Target, _ = os.Readlink(path)
	}
	rc.Content, _ = os.ReadFile(path) // a dangling link reads as empty
	return rc, nil
}

// CaptureDNS points the system resolver at o.Server. It returns the mechanism used and the
// bootstrap resolvers for the Core's own control plane (read before anything changed). A previous
// capture still in the record is restored first. On failure everything changed is undone.
func (s *Store) CaptureDNS(o DNSOptions) (string, []string, error) {
	if err := s.RestoreDNS(); err != nil {
		return "", nil, err
	}
	rc, err := ReadResolvConf(ResolvPath)
	if err != nil {
		return "", nil, fmt.Errorf("%w: %w", ErrDNSUnsupported, err)
	}
	mechanism := DetectMechanism(rc)
	var bootstrap []string
	switch mechanism {
	case MechanismResolved:
		upstream, _ := os.ReadFile(resolvedUpstream)
		bootstrap = BootstrapResolvers(upstream)
	case MechanismNetworkManager:
		upstream, _ := os.ReadFile(nmUpstream)
		bootstrap = BootstrapResolvers(upstream, rc.Content)
	default:
		bootstrap = BootstrapResolvers(rc.Content)
	}
	switch mechanism {
	case MechanismResolved:
		err = s.captureResolved(o)
	case MechanismNetworkManager:
		err = s.captureNetworkManager(o)
	default:
		err = s.captureStatic(o, rc)
	}
	if err != nil {
		if undo := s.RestoreDNS(); undo != nil {
			return mechanism, nil, errors.Join(err, undo)
		}
		return mechanism, nil, err
	}
	return mechanism, bootstrap, nil
}

func (s *Store) setDNS(device string, change *DNSChange) error {
	return s.update(device, func(r *Record) { r.DNS = change })
}

// --- systemd-resolved -----------------------------------------------------------------------

// captureResolved gives the TUN link the tunnel's server, the routing domain "~." (every name)
// and the default-route flag. resolved then sends every query to that link only. The settings
// belong to the link: resolved drops them by itself when the link disappears.
func (s *Store) captureResolved(o DNSOptions) error {
	if err := checkResolved(); err != nil {
		return err
	}
	if err := s.setDNS(o.Device, &DNSChange{Mechanism: MechanismResolved, Link: o.Device}); err != nil {
		return err
	}
	for _, args := range [][]string{{"dns", o.Device, o.Server}, {"domain", o.Device, "~."}} {
		if out, err := Run("resolvectl", args...); err != nil {
			return fmt.Errorf("%w: resolvectl %s: %v %s", ErrDNSCapture, args[0], err, strings.TrimSpace(out))
		}
	}
	// systemd older than 246 has no default-route verb; "~." alone already routes every name.
	_, _ = Run("resolvectl", "default-route", o.Device, "true")
	_, _ = Run("resolvectl", "flush-caches")
	out, err := Run("resolvectl", "dns", o.Device)
	if err != nil || !slices.Contains(strings.Fields(out), o.Server) {
		return fmt.Errorf("%w: resolved reports %q", ErrDNSCapture, strings.TrimSpace(out))
	}
	return nil
}

func restoreResolved(link string) error {
	if linkExists(link) {
		if out, err := Run("resolvectl", "revert", link); err != nil && linkExists(link) {
			return fmt.Errorf("resolvectl revert: %v %s", err, strings.TrimSpace(out))
		}
	}
	_, _ = Run("resolvectl", "flush-caches")
	return nil
}

// --- NetworkManager -------------------------------------------------------------------------

// nmConnectedDevices parses `nmcli -t -f DEVICE,STATE device status`.
func nmConnectedDevices(out, own string) []string {
	var devices []string
	for _, line := range strings.Split(out, "\n") {
		i := strings.LastIndex(line, ":")
		if i <= 0 {
			continue
		}
		name, state := strings.ReplaceAll(line[:i], `\:`, ":"), strings.TrimSpace(line[i+1:])
		if state == "connected" && name != "lo" && name != own {
			devices = append(devices, name)
		}
	}
	return devices
}

// captureNetworkManager changes the APPLIED DNS of every connected device (`nmcli device modify`),
// never a connection profile: nothing is written to disk and `device reapply` restores the profile.
// NetworkManager then rewrites resolv.conf with the tunnel's server only.
func (s *Store) captureNetworkManager(o DNSOptions) error {
	out, err := Run("nmcli", "-t", "-f", "RUNNING", "general")
	if err != nil || strings.TrimSpace(out) != "running" {
		return fmt.Errorf("%w: NetworkManager does not answer: %v", ErrDNSUnsupported, err)
	}
	out, err = Run("nmcli", "-t", "-f", "DEVICE,STATE", "device", "status")
	if err != nil {
		return fmt.Errorf("%w: nmcli device status: %v", ErrDNSUnsupported, err)
	}
	devices := nmConnectedDevices(out, o.Device)
	if len(devices) == 0 {
		return fmt.Errorf("%w: no connected NetworkManager device", ErrDNSCapture)
	}
	change := &DNSChange{Mechanism: MechanismNetworkManager}
	for _, device := range devices {
		change.Devices = append(change.Devices, device)
		if err := s.setDNS(o.Device, change); err != nil {
			return err
		}
		if out, err := Run("nmcli", "device", "modify", device,
			"ipv4.ignore-auto-dns", "yes", "ipv4.dns", o.Server, "ipv6.ignore-auto-dns", "yes", "ipv6.dns", ""); err != nil {
			return fmt.Errorf("%w: nmcli device modify %s: %v %s", ErrDNSCapture, device, err, strings.TrimSpace(out))
		}
	}
	deadline := time.Now().Add(settle)
	for {
		content, _ := os.ReadFile(ResolvPath)
		if slices.Equal(Nameservers(content), []string{o.Server}) {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("%w: resolv.conf names %v", ErrDNSCapture, Nameservers(content))
		}
		time.Sleep(200 * time.Millisecond)
	}
}

func restoreNetworkManager(devices []string) error {
	var failed error
	reapplied := false
	for _, device := range devices {
		if !linkExists(device) {
			continue // the applied configuration went with the device
		}
		if out, err := Run("nmcli", "device", "reapply", device); err != nil {
			failed = errors.Join(failed, fmt.Errorf("nmcli device reapply %s: %v %s", device, err, strings.TrimSpace(out)))
			continue
		}
		reapplied = true
	}
	if failed != nil || !reapplied {
		return failed
	}
	// NetworkManager rewrites resolv.conf asynchronously; the restore is done once no tunnel
	// server is named any more (the record stays otherwise, for the next attempt).
	deadline := time.Now().Add(settle)
	for {
		content, _ := os.ReadFile(ResolvPath)
		if !namesTunnel(content) {
			return nil
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("resolv.conf still names %v after nmcli device reapply", Nameservers(content))
		}
		time.Sleep(200 * time.Millisecond)
	}
}

// namesTunnel reports whether a resolv.conf names a server inside the tunnel's range.
func namesTunnel(content []byte) bool {
	for _, server := range Nameservers(content) {
		if ip, err := netip.ParseAddr(server); err == nil && tunnelRange.Contains(ip.Unmap()) {
			return true
		}
	}
	return false
}

// --- static resolv.conf ---------------------------------------------------------------------

func (s *Store) backupPath() string { return filepath.Join(s.Dir, BackupName) }

// captureStatic backs the file up (content in the state directory, owner, mode and link target in
// the record) and only then replaces it.
func (s *Store) captureStatic(o DNSOptions, rc ResolvConf) error {
	backup := &StaticBackup{Path: ResolvPath, Existed: rc.Exists, Mode: 0o644, BackupSHA256: Digest(rc.Content)}
	if rc.IsSymlink {
		backup.Symlink = rc.Target
	} else if rc.Exists {
		info, err := os.Stat(ResolvPath)
		if err != nil {
			return fmt.Errorf("%w: %w", ErrDNSUnsupported, err)
		}
		backup.Mode = uint32(info.Mode().Perm())
		if st, ok := info.Sys().(*syscall.Stat_t); ok {
			backup.UID, backup.GID = int(st.Uid), int(st.Gid)
		}
	}
	written := RenderCaptured(rc.Content, o.Server)
	backup.WrittenSHA256 = Digest(written)
	if err := writeFileDurably(s.backupPath(), rc.Content, 0o600); err != nil {
		return err
	}
	change := &DNSChange{Mechanism: MechanismStatic, Static: backup}
	if err := s.setDNS(o.Device, change); err != nil {
		return err
	}
	inPlace, err := replaceFile(ResolvPath, written, 0o644, os.Getuid(), os.Getgid(), !rc.IsSymlink)
	if err != nil {
		return fmt.Errorf("%w: %w", ErrDNSCapture, err)
	}
	if inPlace {
		backup.InPlace = true
		return s.setDNS(o.Device, change)
	}
	return nil
}

// replaceFile writes data to path: by rename of a synced temporary file (atomic, and it replaces a
// symbolic link by a file), or, when path is a mount point (a bind-mounted resolv.conf in a
// container or under `ip netns exec`, where rename answers EBUSY), in place. inPlaceAllowed is
// false for a path that was a symbolic link: writing through it would change the link's target.
func replaceFile(path string, data []byte, mode os.FileMode, uid, gid int, inPlaceAllowed bool) (bool, error) {
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, "."+filepath.Base(path)+".asterlink-*")
	if err != nil {
		return false, err
	}
	name := tmp.Name()
	defer os.Remove(name)
	_, werr := tmp.Write(data)
	if werr == nil {
		werr = tmp.Chmod(mode)
	}
	if werr == nil {
		werr = tmp.Chown(uid, gid)
	}
	if werr == nil {
		werr = tmp.Sync()
	}
	if cerr := tmp.Close(); werr == nil {
		werr = cerr
	}
	if werr != nil {
		return false, werr
	}
	err = os.Rename(name, path)
	if err == nil {
		if d, derr := os.Open(dir); derr == nil {
			_ = d.Sync()
			d.Close()
		}
		return false, nil
	}
	if !inPlaceAllowed || !(errors.Is(err, syscall.EBUSY) || errors.Is(err, syscall.EXDEV)) {
		return false, err
	}
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_TRUNC, 0)
	if err != nil {
		return true, err
	}
	_, werr = f.Write(data)
	if werr == nil {
		werr = f.Sync()
	}
	if cerr := f.Close(); werr == nil {
		werr = cerr
	}
	return true, werr
}

// restoreStatic puts the original back, unless someone replaced the captured file meanwhile (a
// DHCP client, the administrator): then their file stays and only the backup is dropped. A backup
// that does not match its digest is never written back: the record stays and the caller blocks.
func (s *Store) restoreStatic(b *StaticBackup) error {
	current, err := os.ReadFile(b.Path)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err != nil || Digest(current) != b.WrittenSHA256 {
		_ = os.Remove(s.backupPath())
		return nil
	}
	original, err := os.ReadFile(s.backupPath())
	if err != nil || Digest(original) != b.BackupSHA256 {
		return ErrBackupCorrupt
	}
	switch {
	case !b.Existed:
		if err := os.Remove(b.Path); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	case b.Symlink != "":
		tmp := filepath.Join(filepath.Dir(b.Path), "."+filepath.Base(b.Path)+".asterlink-link")
		_ = os.Remove(tmp)
		if err := os.Symlink(b.Symlink, tmp); err != nil {
			return err
		}
		if err := os.Rename(tmp, b.Path); err != nil {
			_ = os.Remove(tmp)
			return err
		}
	default:
		if _, err := replaceFile(b.Path, original, os.FileMode(b.Mode)&os.ModePerm, b.UID, b.GID, true); err != nil {
			return err
		}
	}
	return os.Remove(s.backupPath())
}

// RestoreDNS undoes the capture in the record, if any. Safe at any time.
func (s *Store) RestoreDNS() error {
	r, found, err := s.Load()
	if err != nil || !found || r.DNS == nil {
		return err
	}
	switch r.DNS.Mechanism {
	case MechanismResolved:
		err = restoreResolved(r.DNS.Link)
	case MechanismNetworkManager:
		err = restoreNetworkManager(r.DNS.Devices)
	case MechanismStatic:
		if r.DNS.Static != nil {
			err = s.restoreStatic(r.DNS.Static)
		}
	}
	if err != nil {
		return err
	}
	return s.setDNS(r.Device, nil)
}

// CheckDNS is the preflight's read-only check that the resolver configuration can be driven:
// systemd-resolved or NetworkManager must answer when resolv.conf belongs to them. A static file
// always can (it is backed up and replaced).
func CheckDNS() error {
	rc, err := ReadResolvConf(ResolvPath)
	if err != nil {
		return err
	}
	switch DetectMechanism(rc) {
	case MechanismResolved:
		return checkResolved()
	case MechanismNetworkManager:
		if out, err := Run("nmcli", "-t", "-f", "RUNNING", "general"); err != nil || strings.TrimSpace(out) != "running" {
			return fmt.Errorf("%w: NetworkManager does not answer: %v", ErrDNSUnsupported, err)
		}
	}
	return nil
}
