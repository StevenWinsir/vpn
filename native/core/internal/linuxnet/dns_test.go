//go:build !windows

package linuxnet

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
)

// fakeTools records tool calls and answers from a script.
type fakeTools struct {
	calls  []string
	answer func(call string) (string, error)
}

func (f *fakeTools) run(name string, args ...string) (string, error) {
	call := strings.Join(append([]string{name}, args...), " ")
	f.calls = append(f.calls, call)
	if f.answer != nil {
		return f.answer(call)
	}
	return "", nil
}

func withFakes(t *testing.T, resolv string, tools *fakeTools, links ...string) *Store {
	t.Helper()
	dir := t.TempDir()
	oldPath, oldRun, oldLink, oldSettle, oldProc := ResolvPath, Run, linkExists, settle, procRoot
	procRoot = filepath.Join(dir, "no-proc") // the test host's own processes never decide
	ResolvPath = filepath.Join(dir, "etc", "resolv.conf")
	_ = os.MkdirAll(filepath.Dir(ResolvPath), 0o755)
	if resolv != "" {
		if err := os.WriteFile(ResolvPath, []byte(resolv), 0o640); err != nil {
			t.Fatal(err)
		}
	}
	Run = tools.run
	linkExists = func(name string) bool { return slices.Contains(links, name) }
	settle = 0
	t.Cleanup(func() { ResolvPath, Run, linkExists, settle, procRoot = oldPath, oldRun, oldLink, oldSettle, oldProc })
	return &Store{Dir: filepath.Join(dir, "state")}
}

var opts = DNSOptions{Device: "asterlink0", Server: "198.18.0.2"}

func TestStaticCaptureAndRestore(t *testing.T) {
	original := "# server\nnameserver 10.0.0.2\nnameserver 10.0.0.3\nsearch corp.example\n"
	tools := &fakeTools{}
	s := withFakes(t, original, tools)
	mechanism, bootstrap, err := s.CaptureDNS(opts)
	if err != nil || mechanism != MechanismStatic {
		t.Fatalf("%s %v", mechanism, err)
	}
	if !reflect.DeepEqual(bootstrap, []string{"10.0.0.2", "10.0.0.3"}) {
		t.Fatalf("bootstrap %v", bootstrap)
	}
	now, _ := os.ReadFile(ResolvPath)
	if !reflect.DeepEqual(Nameservers(now), []string{"198.18.0.2"}) || !strings.Contains(string(now), "search corp.example") {
		t.Fatalf("captured file: %q", now)
	}
	r, _, _ := s.Load()
	if r.DNS == nil || r.DNS.Static == nil || r.DNS.Static.Mode != 0o640 || r.DNS.Static.BackupSHA256 != Digest([]byte(original)) {
		t.Fatalf("record %+v", r.DNS)
	}
	if len(tools.calls) != 0 {
		t.Fatalf("static needs no tool: %v", tools.calls)
	}
	if err := s.RestoreDNS(); err != nil {
		t.Fatal(err)
	}
	back, _ := os.ReadFile(ResolvPath)
	info, _ := os.Stat(ResolvPath)
	if string(back) != original || info.Mode().Perm() != 0o640 {
		t.Fatalf("restored %q mode %v", back, info.Mode())
	}
	if _, found, _ := s.Load(); found {
		t.Fatal("record left behind")
	}
	if _, err := os.Stat(filepath.Join(s.Dir, BackupName)); !os.IsNotExist(err) {
		t.Fatal("backup left behind")
	}
}

// Someone rewrote resolv.conf while connected (a DHCP client, the administrator): their file stays.
func TestStaticRestoreLeavesAForeignRewrite(t *testing.T) {
	s := withFakes(t, "nameserver 10.0.0.2\n", &fakeTools{})
	if _, _, err := s.CaptureDNS(opts); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(ResolvPath, []byte("nameserver 10.9.9.9\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := s.RestoreDNS(); err != nil {
		t.Fatal(err)
	}
	if now, _ := os.ReadFile(ResolvPath); string(now) != "nameserver 10.9.9.9\n" {
		t.Fatalf("overwrote a foreign change: %q", now)
	}
}

// A damaged backup is never written back: restore fails and the record stays (handoff 5.4).
func TestStaticRestoreRefusesADamagedBackup(t *testing.T) {
	s := withFakes(t, "nameserver 10.0.0.2\n", &fakeTools{})
	if _, _, err := s.CaptureDNS(opts); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(s.Dir, BackupName), []byte("nameserver 6.6.6.6\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := s.RestoreDNS(); !errors.Is(err, ErrBackupCorrupt) {
		t.Fatalf("got %v", err)
	}
	if _, found, _ := s.Load(); !found {
		t.Fatal("the record must stay so the problem is visible")
	}
	// A new capture also refuses until it is repaired.
	if _, _, err := s.CaptureDNS(opts); !errors.Is(err, ErrBackupCorrupt) {
		t.Fatalf("capture over a damaged backup: %v", err)
	}
}

func TestStaticSymlinkAndMissingFile(t *testing.T) {
	s := withFakes(t, "", &fakeTools{})
	target := filepath.Join(filepath.Dir(ResolvPath), "other-manager.conf")
	if err := os.WriteFile(target, []byte("nameserver 10.0.0.7\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(target, ResolvPath); err != nil {
		t.Fatal(err)
	}
	if _, _, err := s.CaptureDNS(opts); err != nil {
		t.Fatal(err)
	}
	if info, _ := os.Lstat(ResolvPath); info.Mode()&os.ModeSymlink != 0 {
		t.Fatal("the link must be replaced by a file, not written through")
	}
	if got, _ := os.ReadFile(target); string(got) != "nameserver 10.0.0.7\n" {
		t.Fatal("the link target was modified")
	}
	if err := s.RestoreDNS(); err != nil {
		t.Fatal(err)
	}
	if got, err := os.Readlink(ResolvPath); err != nil || got != target {
		t.Fatalf("link not restored: %q %v", got, err)
	}

	s2 := withFakes(t, "", &fakeTools{})
	if _, bootstrap, err := s2.CaptureDNS(opts); err != nil || len(bootstrap) != 0 {
		t.Fatalf("missing file: %v %v", bootstrap, err)
	}
	if err := s2.RestoreDNS(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Lstat(ResolvPath); !os.IsNotExist(err) {
		t.Fatal("a file that did not exist must be removed again")
	}
}

func TestResolvedCaptureAndRestore(t *testing.T) {
	tools := &fakeTools{answer: func(call string) (string, error) {
		if call == "resolvectl dns asterlink0" {
			return "Link 9 (asterlink0): 198.18.0.2\n", nil
		}
		return "", nil
	}}
	s := withFakes(t, "", tools, "asterlink0")
	if err := os.Symlink("../run/systemd/resolve/stub-resolv.conf", ResolvPath); err != nil {
		t.Fatal(err)
	}
	mechanism, _, err := s.CaptureDNS(opts)
	if err != nil || mechanism != MechanismResolved {
		t.Fatalf("%s %v", mechanism, err)
	}
	for _, want := range []string{"resolvectl dns asterlink0 198.18.0.2", "resolvectl domain asterlink0 ~.", "resolvectl default-route asterlink0 true"} {
		if !slices.Contains(tools.calls, want) {
			t.Errorf("missing %q in %v", want, tools.calls)
		}
	}
	if err := s.RestoreDNS(); err != nil {
		t.Fatal(err)
	}
	if !slices.Contains(tools.calls, "resolvectl revert asterlink0") {
		t.Fatalf("no revert: %v", tools.calls)
	}
	// resolved down: unsupported, nothing recorded.
	down := &fakeTools{answer: func(call string) (string, error) { return "", errors.New("exit 1") }}
	s = withFakes(t, "nameserver 127.0.0.53\n", down, "asterlink0")
	if _, _, err := s.CaptureDNS(opts); !errors.Is(err, ErrDNSUnsupported) {
		t.Fatalf("got %v", err)
	}
	if _, found, _ := s.Load(); found {
		t.Fatal("nothing may stay recorded")
	}
}

func TestNetworkManagerCaptureAndRestore(t *testing.T) {
	tools := &fakeTools{}
	tools.answer = func(call string) (string, error) {
		switch {
		case call == "nmcli -t -f RUNNING general":
			return "running\n", nil
		case call == "nmcli -t -f DEVICE,STATE device status":
			return "eth0:connected\nwlan0:disconnected\nasterlink0:unmanaged\nlo:connected (externally)\ndocker0:connected (externally)\n", nil
		case strings.HasPrefix(call, "nmcli device modify eth0"):
			_ = os.WriteFile(ResolvPath, []byte("# Generated by NetworkManager\nnameserver 198.18.0.2\n"), 0o644)
		case call == "nmcli device reapply eth0":
			_ = os.WriteFile(ResolvPath, []byte("# Generated by NetworkManager\nnameserver 192.168.1.1\n"), 0o644)
		}
		return "", nil
	}
	s := withFakes(t, "# Generated by NetworkManager\nnameserver 192.168.1.1\n", tools, "eth0", "asterlink0")
	mechanism, bootstrap, err := s.CaptureDNS(opts)
	if err != nil || mechanism != MechanismNetworkManager || !reflect.DeepEqual(bootstrap, []string{"192.168.1.1"}) {
		t.Fatalf("%s %v %v", mechanism, bootstrap, err)
	}
	want := "nmcli device modify eth0 ipv4.ignore-auto-dns yes ipv4.dns 198.18.0.2 ipv6.ignore-auto-dns yes ipv6.dns "
	if !slices.Contains(tools.calls, want) {
		t.Fatalf("calls %v", tools.calls)
	}
	for _, c := range tools.calls {
		if strings.Contains(c, "connection modify") || strings.Contains(c, "docker0") {
			t.Fatalf("profiles and other devices are never touched: %v", c)
		}
	}
	if err := s.RestoreDNS(); err != nil {
		t.Fatal(err)
	}
	if !slices.Contains(tools.calls, "nmcli device reapply eth0") {
		t.Fatalf("calls %v", tools.calls)
	}
}

func TestDiffSnapshots(t *testing.T) {
	before := map[string][]string{"rules": {"0: from all lookup local", "32766: from all lookup main"}, "gone": {"x"}}
	after := map[string][]string{"rules": {"0: from all lookup local", "9069: from all fwmark 0x1000000/0x1000000 lookup main", "32766: from all lookup main"}}
	got := DiffSnapshots(before, after)
	want := []string{"gone: -x", "rules: +9069: from all fwmark 0x1000000/0x1000000 lookup main"}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("%v", got)
	}
	if len(DiffSnapshots(before, before)) != 0 {
		t.Fatal("identical snapshots differ")
	}
}

func TestSnapshotNormalisation(t *testing.T) {
	for in, want := range map[string]string{
		"  counter packets 12 bytes 3400 accept": "counter accept",
		":INPUT DROP [120:9000]":                 ":INPUT DROP",
		"inet6 2001:db8::2/64 scope global dynamic mngtmpaddr valid_lft 86300sec preferred_lft 14300sec": "inet6 2001:db8::2/64 scope global dynamic mngtmpaddr",
		"# Generated by iptables-save v1.8.10": "",
		"":                                     "",
	} {
		if got := NormaliseLine(in); got != want {
			t.Errorf("%q -> %q, want %q", in, got, want)
		}
	}
}

func TestNftWithContext(t *testing.T) {
	ruleset := "table inet filter {\n\tchain input {\n\t\ttype filter hook input priority filter; policy drop;\n\t\tct state established accept\n\t}\n\tset s {\n\t\ttype ipv4_addr\n\t}\n}\ntable inet firewalld { # progname firewalld\n\tchain filter_IN_trusted {\n\t\taccept\n\t}\n}\n"
	got := lines(NftWithContext(ruleset))
	want := []string{"table inet filter {", "table inet filter/chain input", "table inet filter/chain input: ct state established accept",
		"table inet filter/chain input: type filter hook input priority filter; policy drop;", "table inet filter/: set s {", "table inet filter/: type ipv4_addr",
		"table inet firewalld { # progname firewalld", "table inet firewalld/chain filter_IN_trusted", "table inet firewalld/chain filter_IN_trusted: accept"}
	if !reflect.DeepEqual(got, sortedCopy(want)) {
		t.Fatalf("%q", got)
	}
}

func sortedCopy(in []string) []string {
	out := append([]string(nil), in...)
	slices.Sort(out)
	return out
}

func TestFirewalldArtefacts(t *testing.T) {
	diffs := []string{
		"nft list ruleset: +table inet firewalld/chain filter_IN_trusted",
		"nft list ruleset: +table inet firewalld/chain filter_IN_trusted: accept",
		"nft list ruleset: +table inet firewalld/chain filter_INPUT_ZONES: iifname \"x\" goto filter_IN_public",
		"ip -4 rule show: +9069: from all fwmark 0x1000000/0x1000000 lookup main",
	}
	real, artefacts := FirewalldArtefacts(diffs)
	if len(artefacts) != 2 || len(real) != 2 {
		t.Fatalf("real %v artefacts %v", real, artefacts)
	}
	real, artefacts = FirewalldArtefacts(append(diffs, "firewall-cmd --list-all-zones: +  interfaces: asterlink0"))
	if len(artefacts) != 0 || len(real) != 5 {
		t.Fatal("a changed firewalld configuration makes every difference real")
	}
}

// A resolved in another network namespace (a namespace on a host whose resolv.conf links into
// resolved's directory) is never driven: the link index would name one of ITS interfaces.
func TestResolvedInAnotherNamespaceIsNotDriven(t *testing.T) {
	tools := &fakeTools{}
	s := withFakes(t, "", tools, "asterlink0")
	if err := os.Symlink("../run/systemd/resolve/stub-resolv.conf", ResolvPath); err != nil {
		t.Fatal(err)
	}
	proc := t.TempDir()
	old := procRoot
	procRoot = proc
	t.Cleanup(func() { procRoot = old })
	mk := func(pid, comm, ns string) {
		_ = os.MkdirAll(filepath.Join(proc, pid, "ns"), 0o755)
		_ = os.WriteFile(filepath.Join(proc, pid, "comm"), []byte(comm+"\n"), 0o644)
		_ = os.Symlink(ns, filepath.Join(proc, pid, "ns", "net"))
	}
	mk("self", "asterlink-core", "net:[4026532900]")
	mk("612", "systemd-resolve", "net:[4026531840]")
	if _, _, err := s.CaptureDNS(opts); !errors.Is(err, ErrDNSUnsupported) || !strings.Contains(err.Error(), "another network namespace") {
		t.Fatalf("got %v", err)
	}
	if len(tools.calls) != 0 {
		t.Fatalf("resolvectl must not be called: %v", tools.calls)
	}
	if err := CheckDNS(); !errors.Is(err, ErrDNSUnsupported) {
		t.Fatalf("preflight: %v", err)
	}
	// Same namespace: driven as usual.
	_ = os.Remove(filepath.Join(proc, "612", "ns", "net"))
	_ = os.Symlink("net:[4026532900]", filepath.Join(proc, "612", "ns", "net"))
	if err := CheckDNS(); err != nil {
		t.Fatalf("same namespace: %v", err)
	}
}
