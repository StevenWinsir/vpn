//go:build linux && !android

package linuxd

import (
	"bufio"
	"bytes"
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"os/user"
	"strconv"
	"strings"

	"golang.org/x/sys/unix"
)

// PeerOf reads the caller's identity from the kernel: SO_PEERCRED (taken when it connected),
// then /proc/<pid> for its program, groups and start time (6.2). Reading another user's
// /proc/<pid>/exe is a ptrace read access check, which is why the unit keeps CAP_SYS_PTRACE in
// its bounding set while its system call filter refuses ptrace itself (docs/linux-daemon.md).
func PeerOf(c *net.UnixConn) (Peer, error) {
	raw, err := c.SyscallConn()
	if err != nil {
		return Peer{}, err
	}
	var cred *unix.Ucred
	var credErr error
	if err := raw.Control(func(fd uintptr) {
		cred, credErr = unix.GetsockoptUcred(int(fd), unix.SOL_SOCKET, unix.SO_PEERCRED)
	}); err != nil {
		return Peer{}, err
	}
	if credErr != nil {
		return Peer{}, credErr
	}
	p := Peer{PID: cred.Pid, UID: cred.Uid, GID: cred.Gid}
	if p.PID <= 0 {
		return Peer{}, errors.New("no peer process")
	}
	proc := fmt.Sprintf("/proc/%d", p.PID)
	if exe, err := os.Readlink(proc + "/exe"); err == nil && !strings.HasSuffix(exe, " (deleted)") {
		p.Exe = exe // a program replaced on disk since it started (an upgrade) is no installed program
	}
	if status, err := os.ReadFile(proc + "/status"); err == nil {
		uid, groups := parseStatus(status)
		if uid != nil && *uid != p.UID {
			// The pid now names another user's process (the caller exited and the number was
			// reused): nothing read from /proc describes the caller.
			return Peer{}, errors.New("peer process changed")
		}
		p.Groups = groups
	}
	if stat, err := os.ReadFile(proc + "/stat"); err == nil {
		p.StartTime = parseStartTime(stat)
	}
	return p, nil
}

// parseStatus returns the real uid and the supplementary groups of /proc/<pid>/status.
func parseStatus(status []byte) (*uint32, []uint32) {
	var uid *uint32
	var groups []uint32
	scanner := bufio.NewScanner(bytes.NewReader(status))
	for scanner.Scan() {
		line := scanner.Text()
		switch {
		case strings.HasPrefix(line, "Uid:"):
			if fields := strings.Fields(line[4:]); len(fields) > 0 {
				if v, err := strconv.ParseUint(fields[0], 10, 32); err == nil {
					u := uint32(v)
					uid = &u
				}
			}
		case strings.HasPrefix(line, "Groups:"):
			for _, field := range strings.Fields(line[7:]) {
				if v, err := strconv.ParseUint(field, 10, 32); err == nil {
					groups = append(groups, uint32(v))
				}
			}
		}
	}
	return uid, groups
}

// parseStartTime returns field 22 (starttime) of /proc/<pid>/stat. The command name (field 2)
// may contain spaces and parentheses, so fields are counted after its last ')'.
func parseStartTime(stat []byte) uint64 {
	end := bytes.LastIndexByte(stat, ')')
	if end < 0 {
		return 0
	}
	fields := strings.Fields(string(stat[end+1:]))
	// fields[0] is field 3 (state); starttime is field 22.
	if len(fields) < 20 {
		return 0
	}
	v, _ := strconv.ParseUint(fields[19], 10, 64)
	return v
}

// GroupID looks the group up in the group database (pure Go: /etc/group).
func GroupID(name string) (uint32, bool) {
	g, err := user.LookupGroup(name)
	if err != nil {
		return 0, false
	}
	v, err := strconv.ParseUint(g.Gid, 10, 32)
	if err != nil {
		return 0, false
	}
	return uint32(v), true
}

// SystemAuthorizer applies D4 with this machine's group database and polkit.
func SystemAuthorizer(layout Layout, log *Logger) func(context.Context, Peer) PeerVerdict {
	polkit := &Polkit{Log: log}
	return func(ctx context.Context, p Peer) PeerVerdict {
		gid, ok := GroupID(layout.Group)
		return AuthorizePeer(ctx, p, layout, gid, ok, polkit)
	}
}
