//go:build linux && !android

package linuxd

import (
	"net"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestParseProcFiles(t *testing.T) {
	status := []byte("Name:\tasterlink\nUid:\t1000\t1000\t1000\t1000\nGid:\t1000\t1000\t1000\t1000\nGroups:\t4 27 977 \n")
	uid, groups := parseStatus(status)
	if uid == nil || *uid != 1000 || !slices.Equal(groups, []uint32{4, 27, 977}) {
		t.Fatalf("%v %v", uid, groups)
	}
	// The command name may contain spaces and parentheses; starttime is field 22.
	stat := []byte("4242 (a (b) c) S 1 4242 4242 0 -1 4194560 100 0 0 0 1 2 0 0 20 0 1 0 987654 1000 10 18446744073709551615\n")
	if got := parseStartTime(stat); got != 987654 {
		t.Fatalf("start time %d", got)
	}
	if parseStartTime([]byte("garbage")) != 0 {
		t.Fatal("garbage parsed")
	}
}

// The kernel's answer for a connection from this very process: our uid, pid, program and groups.
func TestPeerOfReadsKernelCredentials(t *testing.T) {
	dir, err := os.MkdirTemp("/tmp", "ald")
	if err != nil {
		t.Fatal(err)
	}
	defer os.RemoveAll(dir)
	path := filepath.Join(dir, "s")
	ln, err := Listen(path)
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	client, err := net.Dial("unix", path)
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	server, err := ln.AcceptUnix()
	if err != nil {
		t.Fatal(err)
	}
	defer server.Close()
	p, err := PeerOf(server)
	if err != nil {
		t.Fatal(err)
	}
	exe, _ := os.Executable()
	if int(p.PID) != os.Getpid() || int(p.UID) != os.Getuid() || int(p.GID) != os.Getgid() || p.Exe != exe || p.StartTime == 0 {
		t.Fatalf("%+v (want pid %d uid %d exe %s)", p, os.Getpid(), os.Getuid(), exe)
	}
	groups, _ := os.Getgroups()
	for _, g := range groups {
		if !slices.Contains(p.Groups, uint32(g)) {
			t.Fatalf("group %d missing from %v", g, p.Groups)
		}
	}
}
