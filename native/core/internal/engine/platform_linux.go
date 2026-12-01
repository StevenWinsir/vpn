//go:build linux && !android

package engine

import (
	"context"
	"errors"
	"fmt"
	"net"
	"os"
	"time"

	"golang.org/x/sys/unix"

	"asterlink/core/internal/linuxnet"
	"asterlink/core/internal/managed"
	"asterlink/core/internal/network"
)

// Linux desktop and server hosts (handoff_linux.md section 5). sing-tun creates asterlink0 itself
// with the template's auto-route; around it the Core installs, records and removes the things
// sing-tun does not do: the guard (inbound protection and the IPv6 refusal), the firewall
// allowance and the system resolver capture (internal/linuxnet).

// linuxStore holds the recovery record. Its directory is fixed in production (/var/lib/asterlink);
// SetLinuxStateDir exists for the acceptance harness and the CI topology.
var linuxStore = &linuxnet.Store{Dir: linuxnet.DefaultDir}

// SetLinuxStateDir points the recovery record somewhere else (test harnesses only).
func SetLinuxStateDir(dir string) { linuxStore = &linuxnet.Store{Dir: dir} }

// LinuxStateDir is the directory of the recovery record.
func LinuxStateDir() string { return linuxStore.Dir }

func platformSupported() bool { return true }

// linuxPreflight lists the facts the preflight reads; variables only for tests.
var (
	procStatus = "/proc/self/status"
	tunDevice  = "/dev/net/tun"
)

// preflightPlatform refuses to connect, with its own code for each reason, when the host cannot
// carry the tunnel (handoff_linux.md 5.2): missing privileges, no TUN device, a kernel below the
// supported floor, no nf_tables, our device already held by another process, a previous session
// whose changes cannot be put back, or a resolver configuration that cannot be driven. Nothing is
// "degraded and continued".
func preflightPlatform(context.Context) error {
	status, _ := os.ReadFile(procStatus)
	if caps, ok := EffectiveCaps(string(status)); !ok || !HasNetworkCaps(caps) {
		return fmt.Errorf("%w: CAP_NET_ADMIN and CAP_NET_RAW are required", managed.ErrTunPermission)
	}
	switch f, err := os.OpenFile(tunDevice, os.O_RDWR, 0); {
	case errors.Is(err, os.ErrNotExist) || errors.Is(err, unix.ENODEV) || errors.Is(err, unix.ENXIO):
		return fmt.Errorf("%w: %v", managed.ErrTunDevice, err)
	case err != nil:
		return fmt.Errorf("%w: %v", managed.ErrTunPermission, err)
	default:
		f.Close()
	}
	var uts unix.Utsname
	if unix.Uname(&uts) == nil {
		if release := unix.ByteSliceToString(uts.Release[:]); !KernelAtLeast(release, linuxMinMajor, linuxMinMinor) {
			return fmt.Errorf("%w: kernel %s", managed.ErrOSUnsupported, release)
		}
	}
	if err := linuxnet.GuardAvailable(); err != nil {
		return fmt.Errorf("%w: %v", managed.ErrFirewallUnavailable, err)
	}
	if network.OwnTunnelExists() {
		return managed.ErrTunBusy
	}
	if err := linuxStore.Recover(); err != nil {
		if errors.Is(err, linuxnet.ErrTunnelRunning) {
			return managed.ErrTunBusy
		}
		return fmt.Errorf("%w: %v", managed.ErrNetworkRestore, err)
	}
	if err := linuxnet.CheckDNS(); err != nil {
		return fmt.Errorf("%w: %v", managed.ErrDNSUnsupported, err)
	}
	return nil
}

// attachTun: sing-tun creates the device itself; the section is used as it is.
func attachTun(conf tunConfig) (tunConfig, error) { return conf, nil }

// releaseTun: the device goes with the listener.
func releaseTun() {}

// beforeTun runs after the configuration is applied and before the device exists: whatever a
// killed session left is put back, then the listener's rules are recorded and the guard and the
// firewall allowance are installed, so there is no moment with a TUN and without them.
func (e *Mihomo) beforeTun(conf tunConfig) error {
	device := conf.Device
	if err := linuxStore.Recover(); err != nil {
		if errors.Is(err, linuxnet.ErrTunnelRunning) {
			return managed.ErrTunBusy
		}
		return fmt.Errorf("%w: %v", managed.ErrNetworkRestore, err)
	}
	if err := linuxStore.BeginTun(device, linuxnet.TunChange{Table: conf.IPRoute2TableIndex, RuleFirst: conf.IPRoute2RuleIndex, RuleLast: conf.IPRoute2RuleIndex + 10}); err != nil {
		return err
	}
	v6 := len(conf.Inet6Address) > 0
	if err := linuxStore.InstallGuard(linuxnet.GuardOptions{Device: device, Mark: LinuxGuardMark, RulePriority: LinuxGuardRule, RejectIPv6: v6 && !e.ipv6Capable}); err != nil {
		return err
	}
	return linuxStore.AllowTunnel(device, v6)
}

// afterTun removes the allowance, the guard and any leftover listener rule once the device is gone.
// A part that cannot be removed stays in the record for the next start or `--recover-network`.
func (e *Mihomo) afterTun() {
	for range 40 {
		if !network.OwnTunnelExists() {
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	_ = linuxStore.RevokeTunnel()
	_ = linuxStore.RemoveGuard()
	_ = linuxStore.EndTun()
}

// RecoverNetwork puts back everything a killed session left (linuxnet.Store.Recover). It is the
// single recovery entry (`--recover-network`, every start, the service manager's stop hook and
// the uninstaller) and refuses while a live process holds the TUN.
func RecoverNetwork() error {
	err := linuxStore.Recover()
	network.Default.SetResolvers(nil)
	return err
}

func tunnelDevices() map[string]bool {
	found := map[string]bool{}
	if network.OwnTunnelExists() {
		found[LinuxTunName] = true
	}
	return found
}

// tunReady: the device is up AND the policy rules already send public destinations into it.
func tunReady(map[string]bool) bool {
	i, err := net.InterfaceByName(LinuxTunName)
	return err == nil && i.Flags&net.FlagUp != 0 && network.ViaTunnel() == LinuxTunName
}
