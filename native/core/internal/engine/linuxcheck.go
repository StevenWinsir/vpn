package engine

import (
	"strconv"
	"strings"
)

// Linux preflight decisions (handoff_linux.md 5.2), plain functions so every host tests them.

// Linux constants of the TUN section (config.go) and of the Core's own guard (platform_linux.go).
// The table and rule range are the Core's own, not sing-tun's defaults (2022 / 9000), so another
// sing-tun based program's leftovers can never be mistaken for ours or collide with them.
const (
	LinuxTunName      = "asterlink0"
	LinuxRouteTable   = 2770
	LinuxRuleIndex    = 9070 // the listener uses LinuxRuleIndex .. LinuxRuleIndex+10
	LinuxGuardRule    = 9069 // ahead of the listener's rules
	LinuxGuardMark    = 0x01000000
	linuxMinMajor     = 4
	linuxMinMinor     = 18
	capNetAdmin       = 12
	capNetRaw         = 13
	linuxMetadataNet4 = "169.254.0.0/16"
)

// LinuxMinKernelMajor and LinuxMinKernelMinor are the supported kernel floor (handoff_linux.md 3),
// also reported by the daemon's diagnosis.
const LinuxMinKernelMajor, LinuxMinKernelMinor = linuxMinMajor, linuxMinMinor

// KernelAtLeast reports whether a kernel release ("6.8.0-1073-azure") is at least major.minor.
func KernelAtLeast(release string, major, minor int) bool {
	parts := strings.SplitN(release, ".", 3)
	if len(parts) < 2 {
		return false
	}
	maj, err1 := strconv.Atoi(parts[0])
	minText := parts[1]
	if i := strings.IndexFunc(minText, func(r rune) bool { return r < '0' || r > '9' }); i >= 0 {
		minText = minText[:i]
	}
	mnr, err2 := strconv.Atoi(minText)
	if err1 != nil || err2 != nil {
		return false
	}
	return maj > major || maj == major && mnr >= minor
}

// EffectiveCaps reads CapEff from /proc/self/status.
func EffectiveCaps(status string) (uint64, bool) {
	for _, line := range strings.Split(status, "\n") {
		if rest, ok := strings.CutPrefix(line, "CapEff:"); ok {
			v, err := strconv.ParseUint(strings.TrimSpace(rest), 16, 64)
			return v, err == nil
		}
	}
	return 0, false
}

// HasNetworkCaps reports CAP_NET_ADMIN and CAP_NET_RAW in an effective set.
func HasNetworkCaps(eff uint64) bool {
	return eff&(1<<capNetAdmin) != 0 && eff&(1<<capNetRaw) != 0
}
