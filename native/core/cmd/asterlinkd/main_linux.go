//go:build linux && !android

// Command asterlinkd is the Linux daemon (handoff_linux.md section 6): a root service under
// systemd that owns the Managed Core in-process (session, configuration, meter, lease, TUN) and
// serves /run/asterlink/control.sock to the asterlink command line and the desktop app.
//
// It is started by asterlinkd.service (apps/linux/packaging/systemd). At boot it only starts: it
// neither signs in nor connects, unless the user remembered an account and switched "connect at
// start" on (D3, `asterlink autoconnect on`). Its journal lines carry uids, pids and codes, never an e-mail
// address, a password, a token or node material; the engine's own output is discarded.
package main

import (
	"context"
	"fmt"
	"os"
	"os/signal"
	"syscall"
	"time"

	"golang.org/x/sys/unix"

	"asterlink/core/internal/engine"
	"asterlink/core/internal/ipc"
	"asterlink/core/internal/linuxd"
	"asterlink/core/internal/managed"
)

// Stamped with -ldflags by scripts/build-native-linux.py from apps/linux/.env and the package
// version. Only development builds stamp the engine revision (as on the other platforms).
var (
	version        = "0.0.0-dev"
	apiBase        = ""
	channel        = ""
	mihomoRevision = ""
)

// shutdownBudget bounds the SIGTERM path (data path closed, last report, lease released, sign-out);
// the unit's TimeoutStopSec leaves room above it.
const shutdownBudget = 12 * time.Second

func main() {
	if len(os.Args) > 1 {
		switch {
		case len(os.Args) == 2 && os.Args[1] == "--version":
			if mihomoRevision != "" {
				fmt.Println(version, mihomoRevision)
			} else {
				fmt.Println(version)
			}
			return
		case len(os.Args) == 2 && os.Args[1] == "--recover-network":
			// The one network recovery entry (handoff_linux.md 5.4): systemd's ExecStopPost after
			// every stop or crash, the daemon's own start, and the uninstall scripts.
			if err := engine.RecoverNetwork(); err != nil {
				fmt.Fprintln(os.Stderr, "network recovery failed:", err)
				os.Exit(1)
			}
			return
		}
		fmt.Fprintln(os.Stderr, "usage: asterlinkd [--version | --recover-network]")
		os.Exit(2)
	}
	log := linuxd.NewLogger(os.Stderr)
	if err := run(log); err != nil {
		log.Error("asterlinkd stopped: %v", err)
		os.Exit(1)
	}
}

func run(log *linuxd.Logger) error {
	if os.Geteuid() != 0 {
		return fmt.Errorf("must run as root (started by asterlinkd.service)")
	}
	if apiBase == "" || (channel != "release" && channel != "development") {
		return fmt.Errorf("this build has no API target")
	}
	// The engine logs through logrus to stdout: those lines may name destinations and the line in
	// use, so stdout goes nowhere and only the daemon's own lines (stderr) reach the journal.
	if null, err := os.OpenFile(os.DevNull, os.O_WRONLY, 0); err == nil {
		_ = unix.Dup2(int(null.Fd()), 1)
		null.Close()
	}
	layout := linuxd.DefaultLayout()
	if err := linuxd.PrepareDirs(layout); err != nil {
		return fmt.Errorf("state directories: %w", err)
	}
	// The engine's per-run home lives in the Core's private directory (0700, emptied at start).
	if err := os.Setenv("TMPDIR", layout.CoreDir()); err != nil {
		return err
	}
	deviceID, err := linuxd.DeviceID(layout.DeviceIDPath())
	if err != nil {
		return fmt.Errorf("device id: %w", err)
	}
	// A daemon killed while connected may have left the resolver, rules or allowances behind;
	// ExecStopPost normally put them back already, and this covers a machine that lost power.
	if err := engine.RecoverNetwork(); err != nil {
		log.Warn("network recovery at start failed: %v", err)
	}
	manager := managed.New(managed.Options{CoreVersion: version, Engine: engine.New()})
	core := linuxd.NewManagedCore(manager)
	listener, err := linuxd.Listen(layout.Socket())
	if err != nil {
		return fmt.Errorf("control socket: %w", err)
	}
	// D3: the remembered account (sealed with systemd-creds where available, handoff_linux.md 6.6).
	sealer, sealers := linuxd.SystemSealer(log)
	unattended := &linuxd.Unattended{Dir: layout.UnattendedDir(), Sealer: sealer, Sealers: sealers}
	daemon := linuxd.New(linuxd.Config{
		Build:  linuxd.Build{Version: version, APIBase: apiBase, Channel: channel},
		Layout: layout, DeviceID: deviceID,
		Info: ipc.BuildInfo{CoreVersion: version, MihomoRevision: mihomoRevision},
		Core: core, PeerOf: linuxd.PeerOf, Authorize: linuxd.SystemAuthorizer(layout, log), Log: log,
		Unattended: unattended, Diagnose: diagnose,
	})
	watch := &linuxd.SleepWatch{Log: log, OnSleep: daemon.Sleep, Budget: linuxd.SleepBudget}
	if err := watch.Start(); err != nil {
		log.Info("no sleep inhibitor (no logind on the system bus): %v", err)
	} else {
		log.Info("sleep inhibitor taken")
	}

	signals := make(chan os.Signal, 1)
	signal.Notify(signals, syscall.SIGTERM, syscall.SIGINT)
	signal.Ignore(syscall.SIGHUP, syscall.SIGPIPE)
	served := make(chan error, 1)
	go func() { served <- daemon.Serve(listener) }()
	if err := linuxd.Notify("READY=1\nSTATUS=idle"); err != nil {
		log.Warn("readiness notification failed: %v", err)
	}
	log.Info("asterlinkd %s ready on %s (%s channel)", version, layout.Socket(), channel)
	// After READY: connect at start (D3, only when the user switched it on) and the automatic sign-in
	// after an expiry run in the background, inside the same one-at-a-time slot as every command.
	go daemon.RunUnattended()

	select {
	case sig := <-signals:
		log.Info("%v received: ending the session and restoring the network", sig)
	case err := <-served:
		log.Error("control socket failed: %v", err)
	}
	_ = linuxd.Notify("STOPPING=1")
	// The resolver comes back first, so a stop that runs out of time never leaves it pointing at
	// a tunnel that is gone; then, within the budget, the session ends as on a normal exit.
	_ = engine.RestoreSystemDNS()
	ctx, cancel := context.WithTimeout(context.Background(), shutdownBudget)
	began := time.Now()
	daemon.Shutdown(ctx)
	cancel()
	watch.Stop()
	if err := engine.RecoverNetwork(); err != nil {
		log.Warn("network recovery at stop failed: %v", err)
	}
	log.Info("stopped in %d ms", time.Since(began).Milliseconds())
	return nil
}
