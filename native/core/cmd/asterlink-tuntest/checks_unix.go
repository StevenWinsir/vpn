//go:build !windows

package main

import (
	"context"
	"fmt"
	"io"
	"net"
	"os"
	"strconv"
	"syscall"
	"time"

	"asterlink/core/internal/engine"
)

// Checks shared by the macOS and Linux harnesses (platform_darwin.go, platform_linux.go).

// privileged reports whether the process may create a TUN device.
func privileged() bool { return os.Geteuid() == 0 }

// cpuSeconds is this process's user+system CPU time.
func cpuSeconds() float64 {
	var u syscall.Rusage
	if syscall.Getrusage(syscall.RUSAGE_SELF, &u) != nil {
		return 0
	}
	return float64(u.Utime.Sec+u.Stime.Sec) + float64(u.Utime.Usec+u.Stime.Usec)/1e6
}

func udpCheck(ctx context.Context, target string) {
	if target == "" {
		record("T03-udp", "UDP echo round trip through the node", "--udp-echo not provided", "blocked")
		return
	}
	conn, err := (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "udp", target)
	if err != nil {
		record("T03-udp", "UDP echo round trip through the node", err.Error(), "fail")
		return
	}
	defer conn.Close()
	payload := []byte("asterlink-udp-" + strconv.FormatInt(time.Now().UnixNano(), 36))
	_ = conn.SetDeadline(time.Now().Add(8 * time.Second))
	buffer := make([]byte, 512)
	for range 3 {
		if _, err = conn.Write(payload); err != nil {
			break
		}
		if n, rerr := conn.Read(buffer); rerr == nil && string(buffer[:n]) == string(payload) {
			record("T03-udp", "UDP echo round trip through the node", "echo matched", "pass")
			return
		}
	}
	record("T03-udp", "UDP echo round trip through the node", "no echo (UDP unsupported by this node or path): must be a controlled refusal, never a direct send", "fail")
}

func ipv6Check(ctx context.Context, probes, baseline6 string) {
	exit6 := fetch(ctx, probes, "tcp6")
	switch {
	case exit6 == "" && baseline6 == "":
		record("T04-ipv6", "IPv6 is carried by the tunnel or blocked, never direct", "this network has no IPv6 (nothing to leak)", "pass")
	case exit6 == "":
		record("T04-ipv6", "IPv6 is carried by the tunnel or blocked, never direct", "IPv6 requests fail while the tunnel is up (blocked, not leaked)", "pass")
	case exit6 == baseline6:
		record("T04-ipv6", "IPv6 is carried by the tunnel or blocked, never direct", "IPv6 exit unchanged: v6 traffic bypasses the tunnel", "fail")
	default:
		record("T04-ipv6", "IPv6 is carried by the tunnel or blocked, never direct", "IPv6 exit changed ("+hash(exit6)+")", "pass")
	}
}

// ipv6FallbackCheck uses an IPv6 literal, so DNS cannot hide the path: an app holding a
// real AAAA must either be carried by the node or be refused before the handshake, so
// Happy Eyeballs falls back to IPv4. A handshake that completes and then goes silent
// is the "connected but no internet" failure and must fail this case.

func ipv6FallbackCheck(ctx context.Context, mode string) {
	const id, expected = "T04-ipv6-fallback", "IPv6 is carried by the node, or refused before the handshake"
	if mode == engine.IPv6Absent {
		record(id, expected, "mode=absent: this host has no IPv6", "pass")
		return
	}
	target := engine.IPv6Probes[0]
	started := time.Now()
	conn, err := (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp6", target)
	elapsed := time.Since(started).Round(time.Millisecond)
	if err != nil {
		ok := mode == engine.IPv6Rejected && elapsed < time.Second
		record(id, expected, fmt.Sprintf("mode=%s: connect refused after %v (%v)", mode, elapsed, err), verdict(ok))
		return
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(8 * time.Second))
	_, _ = conn.Write([]byte("GET / HTTP/1.1\r\nHost: " + target + "\r\nConnection: close\r\n\r\n"))
	head := make([]byte, 5)
	n, _ := io.ReadFull(conn, head)
	answered := string(head[:n]) == "HTTP/"
	record(id, expected, fmt.Sprintf("mode=%s: handshake in %v, HTTP answer %v", mode, elapsed, answered), verdict(mode == engine.IPv6Tunnel && answered))
}

func openFDs() int {
	entries, _ := os.ReadDir("/dev/fd")
	return len(entries)
}

// runChild exists for the Windows harness only.
func runChild([]string) int { return 2 }
