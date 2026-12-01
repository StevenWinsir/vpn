//go:build !windows

package linuxnet

import (
	"fmt"
	"os"
	"regexp"
	"sort"
	"strings"
)

// Snapshots of the host's network configuration for the acceptance harnesses (handoff_linux.md
// L2-02: "断开后路由、规则、nftables、防火墙和 resolv.conf 与连接前的快照逐项相同"). Read-only.
// Each section is a sorted list of normalised lines; volatile parts (lifetimes, packet counters)
// are removed so only configuration differences remain.

// snapshotCommands are read-only views; a missing tool yields an "unavailable" section, which is
// equal before and after and therefore never a difference.
var snapshotCommands = [][]string{
	{"ip", "-4", "rule", "show"},
	{"ip", "-6", "rule", "show"},
	{"ip", "-4", "route", "show", "table", "all"},
	{"ip", "-6", "route", "show", "table", "all"},
	{"ip", "-o", "link", "show"},
	{"ip", "-o", "addr", "show"},
	{"nft", "list", "ruleset"},
	{"iptables-save"},
	{"ip6tables-save"},
}

var (
	counters    = regexp.MustCompile(`counter packets \d+ bytes \d+`)
	chainCounts = regexp.MustCompile(`\s*\[\d+:\d+\]$`)
	lifetimes   = regexp.MustCompile(`\s+(expires|valid_lft|preferred_lft)\s+\S+`)
)

// NormaliseLine drops what changes without a configuration change; "" means "skip".
func NormaliseLine(line string) string {
	line = strings.TrimSpace(line)
	if line == "" || strings.HasPrefix(line, "#") {
		return ""
	}
	line = counters.ReplaceAllString(line, "counter")
	line = chainCounts.ReplaceAllString(line, "")
	line = lifetimes.ReplaceAllString(line, "")
	return line
}

func lines(text string) []string {
	set := map[string]bool{}
	for _, l := range strings.Split(text, "\n") {
		if n := NormaliseLine(l); n != "" {
			set[n] = true
		}
	}
	out := make([]string, 0, len(set))
	for l := range set {
		out = append(out, l)
	}
	sort.Strings(out)
	return out
}

// Snapshot reads every section. Extra sections (firewalld zones, resolved status) are added when
// their daemon answers; stateDir's file names are listed so a leftover record or backup shows.
func Snapshot(stateDir string) map[string][]string {
	out := map[string][]string{}
	for _, command := range snapshotCommands {
		key := strings.Join(command, " ")
		if !HasTool(command[0]) {
			out[key] = []string{"unavailable: not installed"}
			continue
		}
		text, err := Run(command[0], command[1:]...)
		if err != nil {
			out[key] = []string{"unavailable: " + strings.TrimSpace(text)}
			continue
		}
		if command[0] == "nft" {
			text = NftWithContext(text)
		}
		out[key] = lines(text)
	}
	// The per-interface settings the guard may change (src_valid_mark) and the filter it depends on.
	if entries, err := os.ReadDir(confDir); err == nil {
		var conf []string
		for _, e := range entries {
			for _, key := range []string{"rp_filter", "src_valid_mark"} {
				if value := strings.TrimSpace(readConf(e.Name(), key)); value != "" {
					conf = append(conf, e.Name()+"."+key+"="+value)
				}
			}
		}
		sort.Strings(conf)
		out["net.ipv4.conf"] = conf
	}
	if text, err := Run("firewall-cmd", "--list-all-zones"); err == nil {
		out["firewall-cmd --list-all-zones"] = lines(text)
	}
	if rc, err := ReadResolvConf(ResolvPath); err == nil {
		key := ResolvPath
		switch {
		case !rc.Exists:
			out[key] = []string{"absent"}
		case rc.IsSymlink:
			out[key] = append([]string{"symlink -> " + rc.Target}, lines(string(rc.Content))...)
		default:
			out[key] = lines(string(rc.Content))
		}
		if DetectMechanism(rc) == MechanismResolved {
			if text, err := Run("resolvectl", "status", "--no-pager"); err == nil {
				out["resolvectl status"] = lines(text)
			}
		}
	}
	if entries, err := os.ReadDir(stateDir); err == nil {
		var names []string
		for _, e := range entries {
			names = append(names, e.Name())
		}
		sort.Strings(names)
		out["state directory"] = names
	}
	return out
}

// DiffSnapshots lists every difference as "<section>: +line" / "<section>: -line".
func DiffSnapshots(before, after map[string][]string) []string {
	keys := map[string]bool{}
	for k := range before {
		keys[k] = true
	}
	for k := range after {
		keys[k] = true
	}
	var sorted []string
	for k := range keys {
		sorted = append(sorted, k)
	}
	sort.Strings(sorted)
	var diffs []string
	for _, k := range sorted {
		was, is := map[string]bool{}, map[string]bool{}
		for _, l := range before[k] {
			was[l] = true
		}
		for _, l := range after[k] {
			is[l] = true
		}
		for _, l := range after[k] {
			if !was[l] {
				diffs = append(diffs, fmt.Sprintf("%s: +%s", k, l))
			}
		}
		for _, l := range before[k] {
			if !is[l] {
				diffs = append(diffs, fmt.Sprintf("%s: -%s", k, l))
			}
		}
	}
	return diffs
}

// NftWithContext prefixes every rule line of `nft list ruleset` with its table and chain
// ("table inet filter/chain input: tcp dport 22 accept"), so a line-set comparison still says where
// a difference is. Lines of a chain are otherwise indistinguishable ("accept", "}").
func NftWithContext(ruleset string) string {
	var b strings.Builder
	table, chain := "", ""
	for _, raw := range strings.Split(ruleset, "\n") {
		line := strings.TrimSpace(raw)
		switch {
		case strings.HasPrefix(line, "table "):
			// newer nft prints the owner after the brace: "table inet firewalld { # progname firewalld"
			table, _, _ = strings.Cut(line, " {")
			chain = ""
			b.WriteString(line + "\n")
		case strings.HasPrefix(line, "chain ") && strings.Contains(line, "{"):
			chain, _, _ = strings.Cut(line, " {")
			b.WriteString(table + "/" + chain + "\n")
		case line == "}" || line == "":
			if chain != "" && line == "}" {
				chain = ""
			} else if line == "}" {
				table = ""
			}
		default:
			b.WriteString(table + "/" + chain + ": " + line + "\n")
		}
	}
	return b.String()
}

// FirewalldArtefacts separates one known firewalld behaviour from real differences: when a zone
// gets its first interface, firewalld creates that zone's chains in its own nftables table and
// keeps them, empty of interfaces and unreferenced, until its next reload. The Core's allowance
// activates the trusted zone at runtime and removes the interface again; firewalld's configuration
// (--list-all-zones) is then identical, and only those chains remain. They count as artefacts only
// when that configuration section shows no difference at all.
func FirewalldArtefacts(diffs []string) (real, artefacts []string) {
	configChanged := false
	for _, d := range diffs {
		if strings.HasPrefix(d, "firewall-cmd --list-all-zones: ") {
			configChanged = true
		}
	}
	for _, d := range diffs {
		rest, ok := strings.CutPrefix(d, "nft list ruleset: +table inet firewalld/chain ")
		name, _, _ := strings.Cut(rest, ":")
		if ok && !configChanged && strings.Contains(name, "_trusted") {
			artefacts = append(artefacts, d)
			continue
		}
		real = append(real, d)
	}
	return real, artefacts
}
