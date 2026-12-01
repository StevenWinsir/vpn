//go:build !darwin && !windows && !linux

package network

import "syscall"

// Off macOS, Windows, Linux and Android there is no tunnel and nothing to bind: these exist so
// the Core's logic still compiles on other hosts. Windows, Android and Linux must never link
// this file: a binary built on it would have no outbound-interface binding and no TUN, so the
// build tag excludes it, and network_windows_test.go, network_linux_test.go and the GOOS file
// checks in native/core/mobile fail if that ever changes. GOOS=android satisfies the "linux"
// tag implicitly, so "!linux" excludes Android as well; GOOS=ios satisfies "darwin".
func bindToInterface(syscall.RawConn, string, int) error { return nil }
func PhysicalDefault() (Interface, error)                { return Interface{}, ErrUnsupported }
func ViaTunnel() string                                  { return "" }
func otherTunnels() []string                             { return nil }

// platformSignature: the signature is read from the interface itself (network.go).
func platformSignature() (string, bool) { return "", false }

// platformResolvers: the system resolver configuration (/etc/resolv.conf) applies.
func platformResolvers() []string { return nil }
