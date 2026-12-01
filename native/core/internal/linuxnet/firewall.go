package linuxnet

import (
	"os/exec"
	"strings"
)

// Firewall compatibility (handoff_linux.md 5.7). With the system stack the TUN's TCP is terminated
// by the kernel: the stack hands every connection back through the TUN device, so it enters the
// INPUT path from that device. ufw's and firewalld's default "deny incoming", or any nftables
// input chain with a drop policy, would drop it and the tunnel would look connected while nothing
// loads. An accept in one nftables table does not override a drop in another, so the allowance
// has to be placed in every input path that could drop: firewalld's runtime trusted zone, the head
// of iptables' INPUT chain (where ufw hangs its chains) and the head of every other nftables input
// base chain. Each allowance matches only the TUN device, is runtime-only and is removed on
// disconnect and by Recover.

// AllowComment marks every rule the Core inserts, so removal never touches a foreign rule.
const AllowComment = "asterlink-tunnel"

// IptablesNeedsAllow reports, from `iptables -S INPUT`, whether the INPUT chain could drop the
// TUN's packets: its policy is not ACCEPT, or it has any rule (a jump to ufw's chains, a REJECT).
// An empty chain with policy ACCEPT drops nothing, and inserting into it would create the table on
// an iptables-nft host that had none, which the disconnect could not undo exactly.
func IptablesNeedsAllow(listing string) bool {
	for _, line := range strings.Split(listing, "\n") {
		f := strings.Fields(line)
		switch {
		case len(f) >= 3 && f[0] == "-P" && f[1] == "INPUT" && f[2] != "ACCEPT":
			return true
		case len(f) >= 2 && f[0] == "-A" && f[1] == "INPUT":
			return true
		}
	}
	return false
}

// IptablesBackend reads `iptables -V`: "nf_tables", "legacy" or "" when unknown.
func IptablesBackend(version string) string {
	switch {
	case strings.Contains(version, "nf_tables"):
		return "nf_tables"
	case strings.Contains(version, "legacy"):
		return "legacy"
	}
	return ""
}

// IptablesAllowArgs is the rule (after the chain) the Core inserts or deletes.
func IptablesAllowArgs(device string, comment bool) []string {
	args := []string{"-i", device}
	if comment {
		args = append(args, "-m", "comment", "--comment", AllowComment)
	}
	return append(args, "-j", "ACCEPT")
}

// NftChain is an nftables base chain as the allowance decision sees it.
type NftChain struct {
	Family string // ip, ip6, inet
	Table  string
	Chain  string
	Input  bool // hooked at input with type filter
	Drop   bool // policy drop
	Rules  int
}

// GuardTable is the Core's own nftables table (inet family).
const GuardTable = "asterlink"

// firewalldTables are the tables firewalld (nftables backend) owns; the runtime trusted zone covers
// them, and firewalld rebuilds them on reload, so the Core never edits them directly.
var firewalldTables = map[string]bool{"firewalld": true}

// NftAllowTargets chooses the input base chains that need the allowance: the ones that could drop
// (a drop policy, or any rule), except the Core's own table, firewalld's tables when firewalld is
// running (its zone change covers them), and, on an iptables-nft host, iptables' own "filter"
// tables (changed through iptables so that iptables and ufw keep understanding them).
func NftAllowTargets(chains []NftChain, iptablesNft, firewalld bool) []NftChain {
	var out []NftChain
	for _, c := range chains {
		if !c.Input || (!c.Drop && c.Rules == 0) {
			continue
		}
		switch {
		case c.Family == "inet" && c.Table == GuardTable:
			continue
		case firewalld && firewalldTables[c.Table]:
			continue
		case iptablesNft && (c.Family == "ip" || c.Family == "ip6") && c.Table == "filter":
			continue
		case c.Family != "ip" && c.Family != "ip6" && c.Family != "inet":
			continue
		}
		out = append(out, c)
	}
	return out
}

// safePath is the only search path for system tools: the Core runs as root and never trusts the
// caller's PATH.
var safePath = []string{"/usr/sbin", "/usr/bin", "/sbin", "/bin"}

// lookTool finds a system tool on safePath.
func lookTool(name string) (string, bool) {
	for _, dir := range safePath {
		if path, err := exec.LookPath(dir + "/" + name); err == nil {
			return path, true
		}
	}
	return "", false
}

// StrictRPF reports whether an interface's effective IPv4 reverse-path filter is strict (the
// kernel uses the larger of net.ipv4.conf.all.rp_filter and the interface's own value; 1 is
// strict, 2 loose) and its effective src_valid_mark is off. Such an interface drops the forwarded
// replies' first packets while the TUN is up unless the check honours the guard's mark.
func StrictRPF(allRPF, ifRPF, allValid, ifValid string) bool {
	level := func(v string) int {
		switch strings.TrimSpace(v) {
		case "1":
			return 1
		case "2":
			return 2
		}
		return 0
	}
	effective := max(level(allRPF), level(ifRPF))
	valid := strings.TrimSpace(allValid) == "1" || strings.TrimSpace(ifValid) == "1"
	return effective == 1 && !valid
}
