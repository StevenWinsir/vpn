//go:build linux

// Command asterlink-linuxnet is a TEST-ONLY tool of handoff_linux.md round 2. It drives the Core's
// own Linux host integration (internal/linuxnet) without a tunnel, for the checks that need one
// piece of it in isolation:
//
//	dns-cycle  detect the resolver mechanism, capture it for --device/--server, look a name up
//	           through the system resolver, restore, and print one JSON report (L2-04 matrix)
//	recover    the recovery entry on its own, against --state-dir (L2-03)
//	snapshot   the read-only configuration snapshot the harnesses compare (L2-02), as JSON
//
// It changes the system resolver of the machine it runs on (dns-cycle, recover), so it refuses to
// run without root and --allow-network-changes, and is meant for throw-away containers and network
// namespaces only. It is never part of a package (scripts/build-native-linux.py keeps it in tools/).
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"net"
	"os"
	"strings"
	"time"

	"asterlink/core/internal/linuxnet"
)

func main() {
	if len(os.Args) < 2 {
		usage()
	}
	command, args := os.Args[1], os.Args[2:]
	fs := flag.NewFlagSet(command, flag.ExitOnError)
	allow := fs.Bool("allow-network-changes", false, "confirm this machine or namespace may have its resolver changed")
	stateDir := fs.String("state-dir", linuxnet.DefaultDir, "recovery record directory")
	device := fs.String("device", "asterlink0", "tunnel device whose resolver settings are used")
	server := fs.String("server", "198.18.0.2", "the tunnel's resolver")
	lookup := fs.String("lookup", "", "name to resolve through the system resolver while captured")
	_ = fs.Parse(args)
	store := &linuxnet.Store{Dir: *stateDir}
	switch command {
	case "snapshot":
		emit(linuxnet.Snapshot(*stateDir))
		return
	case "dns-cycle", "recover":
		if !*allow || os.Geteuid() != 0 {
			fmt.Fprintln(os.Stderr, "refusing: root and --allow-network-changes are required (throw-away containers and namespaces only)")
			os.Exit(2)
		}
	default:
		usage()
	}
	if command == "recover" {
		err := store.Recover()
		_, found, loadErr := store.Load()
		emit(map[string]any{"recovered": err == nil, "error": errText(err), "record_left": found, "load_error": errText(loadErr)})
		if err != nil {
			os.Exit(1)
		}
		return
	}

	report := map[string]any{}
	before := dnsState(*device)
	report["before"] = before
	report["check_error"] = errText(linuxnet.CheckDNS())
	mechanism, bootstrap, err := store.CaptureDNS(linuxnet.DNSOptions{Device: *device, Server: *server})
	report["mechanism"], report["bootstrap"], report["capture_error"] = mechanism, bootstrap, errText(err)
	if rec, found, _ := store.Load(); found {
		report["record"] = rec
	}
	report["captured"] = dnsState(*device)
	if *lookup != "" {
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		addrs, lerr := net.DefaultResolver.LookupHost(ctx, *lookup)
		cancel()
		report["lookup"] = map[string]any{"name": *lookup, "addrs": addrs, "error": errText(lerr)}
	}
	report["restore_error"] = errText(store.RestoreDNS())
	after := dnsState(*device)
	report["after"] = after
	_, left, _ := store.Load()
	report["record_left"] = left
	same, _ := json.Marshal(before)
	again, _ := json.Marshal(after)
	report["restored_identical"] = string(same) == string(again)
	emit(report)
}

// dnsState is what the resolver configuration looks like, per mechanism.
func dnsState(device string) map[string]any {
	state := map[string]any{}
	rc, err := linuxnet.ReadResolvConf(linuxnet.ResolvPath)
	if err != nil {
		state["error"] = err.Error()
		return state
	}
	state["resolv_conf_exists"], state["resolv_conf_symlink"] = rc.Exists, rc.Target
	state["resolv_conf"] = strings.TrimSpace(string(rc.Content))
	state["mechanism"] = linuxnet.DetectMechanism(rc)
	switch linuxnet.DetectMechanism(rc) {
	case linuxnet.MechanismResolved:
		for _, verb := range []string{"dns", "domain", "default-route"} {
			out, _ := linuxnet.Run("resolvectl", verb, device)
			state["resolvectl "+verb] = strings.TrimSpace(out)
		}
	case linuxnet.MechanismNetworkManager:
		out, _ := linuxnet.Run("nmcli", "-t", "-f", "DEVICE,STATE,CONNECTION", "device", "status")
		state["nmcli device status"] = strings.TrimSpace(out)
	}
	return state
}

func errText(err error) string {
	if err == nil {
		return ""
	}
	return err.Error()
}

func emit(v any) {
	data, _ := json.MarshalIndent(v, "", "  ")
	fmt.Println(string(data))
}

func usage() {
	fmt.Fprintln(os.Stderr, "usage: asterlink-linuxnet dns-cycle|recover|snapshot [--allow-network-changes] [--state-dir DIR] [--device D] [--server IP] [--lookup NAME]")
	os.Exit(2)
}
