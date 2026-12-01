//go:build linux && !android

package linuxnet

import (
	"errors"
	"fmt"
	"strings"

	"github.com/metacubex/nftables"
	"github.com/metacubex/nftables/expr"
	"github.com/metacubex/nftables/userdata"
	"golang.org/x/sys/unix"
)

// ErrFirewall: an allowance a detected firewall needs could not be installed. Connecting anyway
// would look connected while the firewall drops every connection, so the caller fails instead.
var ErrFirewall = errors.New("the firewall allowance for the tunnel could not be installed")

// AllowTunnel installs the runtime allowance for device in every firewall that could drop its
// packets (firewall.go). Each allowance is recorded before it is made. ipv6 also covers ip6tables.
func (s *Store) AllowTunnel(device string, ipv6 bool) error {
	if err := s.allowFirewalld(device); err != nil {
		return err
	}
	firewalld := firewalldRunning()
	backend := ""
	if out, err := Run("iptables", "-V"); err == nil {
		backend = IptablesBackend(out)
	}
	tools := []string{"iptables"}
	if ipv6 {
		tools = append(tools, "ip6tables")
	}
	for _, tool := range tools {
		if err := s.allowIptables(device, tool); err != nil {
			return err
		}
	}
	return s.allowNft(device, backend == "nf_tables", firewalld)
}

func (s *Store) addFirewall(device string, change FirewallChange) error {
	return s.update(device, func(r *Record) { r.Firewall = append(r.Firewall, change) })
}

func (s *Store) dropFirewall(device string, change FirewallChange) error {
	return s.update(device, func(r *Record) {
		for i, c := range r.Firewall {
			if c == change {
				r.Firewall = append(r.Firewall[:i:i], r.Firewall[i+1:]...)
				return
			}
		}
	})
}

// Firewalls names the firewall front ends active on this host, for `asterlink diagnose` only (the
// allowance itself decides per mechanism when connecting).
func Firewalls() []string {
	var out []string
	if HasTool("firewall-cmd") && firewalldRunning() {
		out = append(out, "firewalld")
	}
	if HasTool("ufw") {
		if status, err := Run("ufw", "status"); err == nil && strings.Contains(status, "Status: active") {
			out = append(out, "ufw")
		}
	}
	if HasTool("iptables") {
		if version, err := Run("iptables", "-V"); err == nil && IptablesBackend(version) == "legacy" {
			out = append(out, "iptables-legacy")
		}
	}
	return out
}

// --- firewalld ------------------------------------------------------------------------------

func firewalldRunning() bool {
	out, err := Run("firewall-cmd", "--state")
	return err == nil && strings.TrimSpace(out) == "running"
}

// allowFirewalld puts the device into the trusted zone of the RUNTIME configuration only (no
// --permanent): a reload or reboot forgets it even if nothing removed it.
func (s *Store) allowFirewalld(device string) error {
	if !firewalldRunning() {
		return nil
	}
	previous, _ := Run("firewall-cmd", "--get-zone-of-interface="+device)
	previous = strings.TrimSpace(previous)
	if previous == "trusted" {
		return nil
	}
	if strings.Contains(previous, " ") || strings.Contains(previous, "no zone") {
		previous = "" // "no zone": firewall-cmd prints a sentence and exits non-zero
	}
	change := FirewallChange{Kind: FirewallFirewalld, Zone: "trusted", Previous: previous}
	if err := s.addFirewall(device, change); err != nil {
		return err
	}
	if out, err := Run("firewall-cmd", "--zone=trusted", "--change-interface="+device); err != nil {
		return fmt.Errorf("%w: firewall-cmd: %v %s", ErrFirewall, err, strings.TrimSpace(out))
	}
	return nil
}

func revokeFirewalld(device string, c FirewallChange) error {
	if !firewalldRunning() {
		return nil // the runtime configuration went with the daemon
	}
	zone, _ := Run("firewall-cmd", "--get-zone-of-interface="+device)
	if strings.TrimSpace(zone) != c.Zone {
		return nil
	}
	args := []string{"--zone=" + c.Zone, "--remove-interface=" + device}
	if c.Previous != "" {
		args = []string{"--zone=" + c.Previous, "--change-interface=" + device}
	}
	if out, err := Run("firewall-cmd", args...); err != nil {
		return fmt.Errorf("firewall-cmd: %v %s", err, strings.TrimSpace(out))
	}
	return nil
}

// --- iptables / ip6tables (also ufw, whose chains hang off INPUT) ----------------------------

func (s *Store) allowIptables(device, tool string) error {
	listing, err := Run(tool, "-w", "5", "-S", "INPUT")
	if err != nil || !IptablesNeedsAllow(listing) {
		return nil // not installed, no table, or nothing that could drop
	}
	kind := FirewallIptables
	if tool == "ip6tables" {
		kind = FirewallIp6tables
	}
	change := FirewallChange{Kind: kind, Comment: true}
	if err := s.addFirewall(device, change); err != nil {
		return err
	}
	out, err := Run(tool, append([]string{"-w", "5", "-I", "INPUT", "1"}, IptablesAllowArgs(device, true)...)...)
	if err == nil {
		return nil
	}
	// Without the comment match module the rule is still unambiguous (only the device matches).
	if err := s.dropFirewall(device, change); err != nil {
		return err
	}
	change.Comment = false
	if err := s.addFirewall(device, change); err != nil {
		return err
	}
	if out2, err := Run(tool, append([]string{"-w", "5", "-I", "INPUT", "1"}, IptablesAllowArgs(device, false)...)...); err != nil {
		return fmt.Errorf("%w: %s: %v %s / %s", ErrFirewall, tool, err, strings.TrimSpace(out), strings.TrimSpace(out2))
	}
	return nil
}

func revokeIptables(device string, c FirewallChange) error {
	tool := "iptables"
	if c.Kind == FirewallIp6tables {
		tool = "ip6tables"
	}
	if !HasTool(tool) {
		return nil
	}
	// -C first: deleting a rule that is gone already (a firewall reload) is success, not failure.
	check := append([]string{"-w", "5", "-C", "INPUT"}, IptablesAllowArgs(device, c.Comment)...)
	for range 8 { // the same rule inserted twice (an interrupted earlier attempt) goes as well
		if _, err := Run(tool, check...); err != nil {
			return nil
		}
		if out, err := Run(tool, append([]string{"-w", "5", "-D", "INPUT"}, IptablesAllowArgs(device, c.Comment)...)...); err != nil {
			return fmt.Errorf("%s -D: %v %s", tool, err, strings.TrimSpace(out))
		}
	}
	return nil
}

// --- nftables (native rulesets) --------------------------------------------------------------

func familyName(f nftables.TableFamily) string {
	switch f {
	case nftables.TableFamilyIPv4:
		return "ip"
	case nftables.TableFamilyIPv6:
		return "ip6"
	case nftables.TableFamilyINet:
		return "inet"
	}
	return ""
}

func familyOf(name string) nftables.TableFamily {
	switch name {
	case "ip":
		return nftables.TableFamilyIPv4
	case "ip6":
		return nftables.TableFamilyIPv6
	}
	return nftables.TableFamilyINet
}

// ifname is the 16-byte interface-name operand nft itself generates for `iifname "<name>"`.
func ifname(name string) []byte {
	b := make([]byte, unix.IFNAMSIZ)
	copy(b, name+"\x00")
	return b
}

var allowUserData = userdata.AppendString(nil, userdata.TypeComment, AllowComment)

func isOurs(r *nftables.Rule) bool {
	comment, ok := userdata.GetString(r.UserData, userdata.TypeComment)
	return ok && comment == AllowComment
}

// NftChains lists every base chain with its hook, policy and rule count.
func NftChains() ([]NftChain, error) {
	conn, err := nftables.New()
	if err != nil {
		return nil, err
	}
	chains, err := conn.ListChains()
	if err != nil {
		return nil, err
	}
	var out []NftChain
	for _, c := range chains {
		if c.Hooknum == nil || c.Table == nil {
			continue
		}
		info := NftChain{Family: familyName(c.Table.Family), Table: c.Table.Name, Chain: c.Name,
			Input: *c.Hooknum == *nftables.ChainHookInput && c.Type == nftables.ChainTypeFilter,
			Drop:  c.Policy != nil && *c.Policy == nftables.ChainPolicyDrop}
		if rules, err := conn.GetRules(c.Table, c); err == nil {
			info.Rules = len(rules)
		}
		out = append(out, info)
	}
	return out, nil
}

func (s *Store) allowNft(device string, iptablesNft, firewalld bool) error {
	chains, err := NftChains()
	if err != nil {
		return nil // no nf_tables in this kernel: then there is no native ruleset to drop anything
	}
	for _, target := range NftAllowTargets(chains, iptablesNft, firewalld) {
		change := FirewallChange{Kind: FirewallNft, Family: target.Family, Table: target.Table, Chain: target.Chain}
		if err := s.addFirewall(device, change); err != nil {
			return err
		}
		conn, err := nftables.New()
		if err != nil {
			return fmt.Errorf("%w: %w", ErrFirewall, err)
		}
		table := &nftables.Table{Name: target.Table, Family: familyOf(target.Family)}
		conn.InsertRule(&nftables.Rule{
			Table: table, Chain: &nftables.Chain{Name: target.Chain, Table: table},
			Exprs: []expr.Any{
				&expr.Meta{Key: expr.MetaKeyIIFNAME, Register: 1},
				&expr.Cmp{Op: expr.CmpOpEq, Register: 1, Data: ifname(device)},
				&expr.Verdict{Kind: expr.VerdictAccept},
			},
			UserData: allowUserData,
		})
		if err := conn.Flush(); err != nil {
			return fmt.Errorf("%w: nft %s %s %s: %w", ErrFirewall, target.Family, target.Table, target.Chain, err)
		}
	}
	return nil
}

func revokeNft(c FirewallChange) error {
	conn, err := nftables.New()
	if err != nil {
		return err
	}
	table := &nftables.Table{Name: c.Table, Family: familyOf(c.Family)}
	chain := &nftables.Chain{Name: c.Chain, Table: table}
	rules, err := conn.GetRules(table, chain)
	if err != nil {
		if errors.Is(err, unix.ENOENT) {
			return nil // the table or chain is gone (a firewall reload): nothing of ours remains
		}
		return err
	}
	for _, r := range rules {
		if isOurs(r) {
			if err := conn.DelRule(r); err != nil {
				return err
			}
		}
	}
	return conn.Flush()
}

// RevokeTunnel removes every recorded allowance. Allowances that are gone already count as removed.
func (s *Store) RevokeTunnel() error {
	r, found, err := s.Load()
	if err != nil || !found {
		return err
	}
	var failed error
	for _, c := range r.Firewall {
		var err error
		switch c.Kind {
		case FirewallFirewalld:
			err = revokeFirewalld(r.Device, c)
		case FirewallIptables, FirewallIp6tables:
			err = revokeIptables(r.Device, c)
		case FirewallNft:
			err = revokeNft(c)
		}
		if err != nil {
			failed = errors.Join(failed, err)
			continue
		}
		if err := s.dropFirewall(r.Device, c); err != nil {
			failed = errors.Join(failed, err)
		}
	}
	return failed
}
