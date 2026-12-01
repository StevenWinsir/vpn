//go:build linux && !android

package main

import (
	"context"
	"errors"
	"os"
	"runtime"
	"strings"

	"golang.org/x/sys/unix"

	"asterlink/core/internal/engine"
	"asterlink/core/internal/linuxnet"
	"asterlink/core/internal/network"
)

// Check is one line of `asterlink diagnose` (handoff_linux.md 7): a stable name, whether it is
// fine, the Core's error code when it is not (the command line shows that code's Chinese text from
// messages.go) and a short value (an interface name, a resolver mechanism). Read-only: nothing here
// changes the system, unlike the preflight that runs when connecting.
type Check struct {
	Name  string `json:"name"`
	OK    bool   `json:"ok"`
	Code  string `json:"code,omitempty"`
	Value string `json:"value,omitempty"`
}

// Diagnosis answers daemon_diagnose.
type Diagnosis struct {
	System string  `json:"system"`
	Kernel string  `json:"kernel"`
	Arch   string  `json:"arch"`
	Checks []Check `json:"checks"`
}

func osRelease() string {
	data, err := os.ReadFile("/etc/os-release")
	if err != nil {
		return "Linux"
	}
	for _, line := range strings.Split(string(data), "\n") {
		if value, ok := strings.CutPrefix(line, "PRETTY_NAME="); ok {
			if value = strings.Trim(value, `"'`); value != "" {
				return value
			}
		}
	}
	return "Linux"
}

func diagnose(context.Context) any {
	var uts unix.Utsname
	kernel := ""
	if unix.Uname(&uts) == nil {
		kernel = unix.ByteSliceToString(uts.Release[:])
	}
	out := Diagnosis{System: osRelease(), Kernel: kernel, Arch: runtime.GOARCH}
	add := func(name string, ok bool, code, value string) {
		c := Check{Name: name, OK: ok, Value: value}
		if !ok {
			c.Code = code
		}
		out.Checks = append(out.Checks, c)
	}
	status, _ := os.ReadFile("/proc/self/status")
	caps, ok := engine.EffectiveCaps(string(status))
	add("privileges", ok && engine.HasNetworkCaps(caps), "tun_permission", "")
	switch f, err := os.OpenFile("/dev/net/tun", os.O_RDWR, 0); {
	case errors.Is(err, os.ErrNotExist) || errors.Is(err, unix.ENODEV) || errors.Is(err, unix.ENXIO):
		add("tun_device", false, "tun_device_missing", "")
	case err != nil:
		add("tun_device", false, "tun_permission", "")
	default:
		f.Close()
		add("tun_device", true, "", "")
	}
	add("kernel", engine.KernelAtLeast(kernel, engine.LinuxMinKernelMajor, engine.LinuxMinKernelMinor), "os_unsupported", kernel)
	add("nftables", linuxnet.GuardAvailable() == nil, "firewall_unavailable", "")
	conflicts := network.Conflicts()
	add("other_tunnels", len(conflicts) == 0, "vpn_conflict", strings.Join(conflicts, ","))
	physical, err := network.PhysicalDefault()
	add("physical_network", err == nil && physical.Name != "", "no_network", physical.Name)
	mechanism := ""
	if rc, err := linuxnet.ReadResolvConf("/etc/resolv.conf"); err == nil {
		mechanism = linuxnet.DetectMechanism(rc)
	}
	add("dns", linuxnet.CheckDNS() == nil, "dns_unsupported", mechanism)
	firewalls := linuxnet.Firewalls()
	value := strings.Join(firewalls, ",")
	if value == "" {
		value = "none"
	}
	add("firewall", true, "", value)
	return out
}
