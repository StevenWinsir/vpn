//go:build linux && !android

package linuxnet

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"github.com/metacubex/nftables"
	"github.com/metacubex/nftables/binaryutil"
	"github.com/metacubex/nftables/expr"
	"github.com/sagernet/netlink"
	"golang.org/x/sys/unix"
)

// The guard is the Core's own nftables table plus one fwmark policy rule per family
// (handoff_linux.md 5.5, 5.6). It is created before the TUN and deleted after it, as one unit.
//
// Inbound protection. The TUN listener's policy rules send unbound local traffic and every
// FORWARDED packet into the tunnel. Replies of local services (sshd, a web server: an accepted
// connection always has the machine's address as its source) are exempt by the listener's own
// source rule, but a container's reply to a client of a published port is not: Docker's DNAT makes
// it a forwarded packet ("not from lo"), so it would be sent into the tunnel and the client would
// never see it. So a connection that STARTS from outside towards this machine (any input interface
// but loopback and the TUN; destination a local address before DNAT) gets a conntrack mark; every
// packet of such a connection arriving from any interface gets the same bit as its packet mark, and
// the policy rule "fwmark -> main table" ahead of the listener's rules sends it the way it came.
// Outgoing connections of the machine and of its containers carry no mark and still enter the
// tunnel (they are the paid traffic); so do the forwarded connections of a LAN the machine routes.
//
// Known boundary: a UDP service bound to the wildcard address that answers with plain sendto()
// (no IP_PKTINFO) gets its source chosen by the route lookup, i.e. the TUN's address, before any
// netfilter hook runs; the reply then matches no connection and cannot be told apart from new
// outgoing traffic. DNS servers, WireGuard and most daemons answer from the address they were
// reached on and are unaffected (docs/linux-tun-design.md).
//
// Strict reverse-path filtering (rp_filter=1, the RHEL default, handoff_linux.md 5.9). For a
// FORWARDED packet the kernel checks the source with the forward route's output interface as the
// lookup's input, not loopback, so the listener's "not from lo -> TUN table" rule answers that the
// client lives behind the TUN, and the published port's first packet is dropped as a martian. The
// check honours the packet mark only where src_valid_mark is on; the guard marks exactly these
// connections, so it switches src_valid_mark on for the interfaces whose filter is strict (loose
// mode only asks whether the source is reachable at all, and it is), recording each one first and
// switching it back on removal. Local services are unaffected either way (their check runs from
// loopback).
//
// IPv6 refusal. When the selected node cannot carry IPv6, IPv6 into the TUN is refused at once
// (TCP reset, ICMPv6 administratively prohibited for UDP, drop otherwise), so applications fall
// back to IPv4 instead of completing a handshake with the local stack and then hanging. Replies of
// inbound IPv6 connections never reach the TUN (they are bound or marked), so they are untouched.

// GuardOptions describe the guard of one session.
type GuardOptions struct {
	Device       string
	Mark         uint32
	RulePriority int
	RejectIPv6   bool
}

func native32(v uint32) []byte { return binaryutil.NativeEndian.PutUint32(v) }

// markExprs: ct mark | bit -> ct mark (fromCt false) or ct mark & bit -> packet mark | bit.
func setBit(key expr.CtKey, mark uint32) []expr.Any {
	return []expr.Any{
		&expr.Ct{Key: key, Register: 1},
		&expr.Bitwise{SourceRegister: 1, DestRegister: 1, Len: 4, Mask: native32(^mark), Xor: native32(mark)},
		&expr.Ct{Key: key, Register: 1, SourceRegister: true},
	}
}

func copyCtMarkToPacket(mark uint32) []expr.Any {
	return []expr.Any{
		&expr.Ct{Key: expr.CtKeyMARK, Register: 1},
		&expr.Bitwise{SourceRegister: 1, DestRegister: 1, Len: 4, Mask: native32(mark), Xor: native32(0)},
		&expr.Cmp{Op: expr.CmpOpNeq, Register: 1, Data: native32(0)},
		&expr.Meta{Key: expr.MetaKeyMARK, Register: 1},
		&expr.Bitwise{SourceRegister: 1, DestRegister: 1, Len: 4, Mask: native32(^mark), Xor: native32(mark)},
		&expr.Meta{Key: expr.MetaKeyMARK, Register: 1, SourceRegister: true},
	}
}

func refuseIPv6(device string) [][]expr.Any {
	head := []expr.Any{
		&expr.Meta{Key: expr.MetaKeyNFPROTO, Register: 1},
		&expr.Cmp{Op: expr.CmpOpEq, Register: 1, Data: []byte{unix.NFPROTO_IPV6}},
		&expr.Meta{Key: expr.MetaKeyOIFNAME, Register: 1},
		&expr.Cmp{Op: expr.CmpOpEq, Register: 1, Data: ifname(device)},
	}
	proto := func(p byte) []expr.Any {
		return []expr.Any{&expr.Meta{Key: expr.MetaKeyL4PROTO, Register: 1}, &expr.Cmp{Op: expr.CmpOpEq, Register: 1, Data: []byte{p}}}
	}
	join := func(parts ...[]expr.Any) []expr.Any {
		var out []expr.Any
		for _, p := range parts {
			out = append(out, p...)
		}
		return out
	}
	return [][]expr.Any{
		join(head, proto(unix.IPPROTO_TCP), []expr.Any{&expr.Reject{Type: unix.NFT_REJECT_TCP_RST}}),
		join(head, proto(unix.IPPROTO_UDP), []expr.Any{&expr.Reject{Type: unix.NFT_REJECT_ICMPX_UNREACH, Code: unix.NFT_REJECT_ICMPX_ADMIN_PROHIBITED}}),
		join(head, []expr.Any{&expr.Verdict{Kind: expr.VerdictDrop}}),
	}
}

func guardRules(family int, g GuardChange) *netlink.Rule {
	rule := netlink.NewRule()
	rule.Family = family
	rule.Priority = g.RulePriority
	rule.Mark = g.Mark
	rule.MarkSet = true
	rule.Mask = int(g.Mark)
	rule.Table = unix.RT_TABLE_MAIN
	return rule
}

// confDir is /proc/sys/net/ipv4/conf; a variable only for tests.
var confDir = "/proc/sys/net/ipv4/conf"

func readConf(iface, key string) string {
	data, _ := os.ReadFile(filepath.Join(confDir, iface, key))
	return string(data)
}

// strictInterfaces lists the interfaces (not loopback, not the TUN) whose effective reverse-path
// filter is strict and whose src_valid_mark is off.
func strictInterfaces(device string) []string {
	entries, err := os.ReadDir(confDir)
	if err != nil {
		return nil
	}
	allRPF, allValid := readConf("all", "rp_filter"), readConf("all", "src_valid_mark")
	var out []string
	for _, e := range entries {
		name := e.Name()
		if name == "all" || name == "default" || name == "lo" || name == device {
			continue
		}
		if StrictRPF(allRPF, readConf(name, "rp_filter"), allValid, readConf(name, "src_valid_mark")) {
			out = append(out, name)
		}
	}
	return out
}

func setValidMark(iface, value string) error {
	path := filepath.Join(confDir, iface, "src_valid_mark")
	if _, err := os.Stat(path); errors.Is(err, os.ErrNotExist) {
		return nil // the interface is gone, and its setting with it
	}
	return os.WriteFile(path, []byte(value), 0o644)
}

// InstallGuard records and creates the guard. A leftover guard of a killed session is replaced.
func (s *Store) InstallGuard(o GuardOptions) error {
	change := GuardChange{Table: GuardTable, Mark: o.Mark, RulePriority: o.RulePriority, ValidMark: strictInterfaces(o.Device)}
	if err := s.update(o.Device, func(r *Record) { r.Guard = &change }); err != nil {
		return err
	}
	_ = removeGuard(GuardChange{Table: change.Table, Mark: change.Mark, RulePriority: change.RulePriority})
	for _, iface := range change.ValidMark {
		if err := setValidMark(iface, "1"); err != nil {
			return fmt.Errorf("src_valid_mark on %s: %w", iface, err)
		}
	}
	conn, err := nftables.New()
	if err != nil {
		return err
	}
	table := conn.AddTable(&nftables.Table{Name: GuardTable, Family: nftables.TableFamilyINet})
	pre := conn.AddChain(&nftables.Chain{Name: "inbound", Table: table, Type: nftables.ChainTypeFilter,
		Hooknum: nftables.ChainHookPrerouting, Priority: nftables.ChainPriorityMangle})
	newInbound := []expr.Any{
		&expr.Meta{Key: expr.MetaKeyIIFNAME, Register: 1},
		&expr.Cmp{Op: expr.CmpOpNeq, Register: 1, Data: ifname("lo")},
		&expr.Meta{Key: expr.MetaKeyIIFNAME, Register: 1},
		&expr.Cmp{Op: expr.CmpOpNeq, Register: 1, Data: ifname(o.Device)},
		&expr.Ct{Key: expr.CtKeySTATE, Register: 1},
		&expr.Bitwise{SourceRegister: 1, DestRegister: 1, Len: 4, Mask: native32(expr.CtStateBitNEW), Xor: native32(0)},
		&expr.Cmp{Op: expr.CmpOpNeq, Register: 1, Data: native32(0)},
		&expr.Fib{Register: 1, FlagDADDR: true, ResultADDRTYPE: true},
		&expr.Cmp{Op: expr.CmpOpEq, Register: 1, Data: native32(unix.RTN_LOCAL)},
	}
	conn.AddRule(&nftables.Rule{Table: table, Chain: pre, Exprs: append(newInbound, setBit(expr.CtKeyMARK, o.Mark)...)})
	conn.AddRule(&nftables.Rule{Table: table, Chain: pre, Exprs: copyCtMarkToPacket(o.Mark)})
	if o.RejectIPv6 {
		for name, hook := range map[string]*nftables.ChainHook{"refuse6_out": nftables.ChainHookOutput, "refuse6_fwd": nftables.ChainHookForward} {
			chain := conn.AddChain(&nftables.Chain{Name: name, Table: table, Type: nftables.ChainTypeFilter, Hooknum: hook, Priority: nftables.ChainPriorityFilter})
			for _, exprs := range refuseIPv6(o.Device) {
				conn.AddRule(&nftables.Rule{Table: table, Chain: chain, Exprs: exprs})
			}
		}
	}
	if err := conn.Flush(); err != nil {
		return fmt.Errorf("nftables guard: %w", err)
	}
	for _, family := range []int{netlink.FAMILY_V4, netlink.FAMILY_V6} {
		if err := netlink.RuleAdd(guardRules(family, change)); err != nil && !errors.Is(err, unix.EEXIST) {
			return fmt.Errorf("fwmark rule: %w", err)
		}
	}
	return nil
}

func removeGuard(g GuardChange) error {
	var failed error
	for _, iface := range g.ValidMark {
		if err := setValidMark(iface, "0"); err != nil {
			failed = errors.Join(failed, err)
		}
	}
	for _, family := range []int{netlink.FAMILY_V4, netlink.FAMILY_V6} {
		for range 4 { // a duplicate from an interrupted attempt goes too
			if err := netlink.RuleDel(guardRules(family, g)); err != nil {
				if !errors.Is(err, unix.ENOENT) && !errors.Is(err, unix.ESRCH) {
					failed = errors.Join(failed, err)
				}
				break
			}
		}
	}
	conn, err := nftables.New()
	if err != nil {
		return errors.Join(failed, err)
	}
	if _, err := conn.ListTableOfFamily(g.Table, nftables.TableFamilyINet); err == nil {
		conn.DelTable(&nftables.Table{Name: g.Table, Family: nftables.TableFamilyINet})
		if err := conn.Flush(); err != nil && !errors.Is(err, unix.ENOENT) {
			failed = errors.Join(failed, err)
		}
	}
	return failed
}

// RemoveGuard deletes the recorded guard.
func (s *Store) RemoveGuard() error {
	r, found, err := s.Load()
	if err != nil || !found || r.Guard == nil {
		return err
	}
	if err := removeGuard(*r.Guard); err != nil {
		return err
	}
	return s.update(r.Device, func(r *Record) { r.Guard = nil })
}

// GuardAvailable reports whether nf_tables answers (the preflight's firewall prerequisite).
func GuardAvailable() error {
	conn, err := nftables.New()
	if err != nil {
		return err
	}
	_, err = conn.ListTables()
	return err
}

// --- the TUN listener's rules ---------------------------------------------------------------

// BeginTun records that the TUN listener is about to install its rules and table.
func (s *Store) BeginTun(device string, c TunChange) error {
	return s.update(device, func(r *Record) { r.Device, r.Tun = device, &c })
}

func cleanTun(c TunChange) error {
	var failed error
	for _, family := range []int{netlink.FAMILY_V4, netlink.FAMILY_V6} {
		rules, err := netlink.RuleList(family)
		if err != nil {
			failed = errors.Join(failed, err)
			continue
		}
		for _, rule := range rules {
			if rule.Priority < c.RuleFirst || rule.Priority > c.RuleLast {
				continue
			}
			del := netlink.NewRule()
			del.Family, del.Priority = family, rule.Priority
			if err := netlink.RuleDel(del); err != nil && !errors.Is(err, unix.ENOENT) {
				failed = errors.Join(failed, err)
			}
		}
		routes, err := netlink.RouteListFiltered(family, &netlink.Route{Table: c.Table}, netlink.RT_FILTER_TABLE)
		if err != nil {
			failed = errors.Join(failed, err)
			continue
		}
		for i := range routes {
			if err := netlink.RouteDel(&routes[i]); err != nil && !errors.Is(err, unix.ESRCH) {
				failed = errors.Join(failed, err)
			}
		}
	}
	return failed
}

// EndTun removes whatever the listener left of its rules and table (nothing after a clean stop)
// and drops the entry. It must only run once the device is gone.
func (s *Store) EndTun() error {
	r, found, err := s.Load()
	if err != nil || !found || r.Tun == nil {
		return err
	}
	if linkExists(r.Device) {
		return ErrTunnelRunning
	}
	if err := cleanTun(*r.Tun); err != nil {
		return err
	}
	return s.update(r.Device, func(r *Record) { r.Tun = nil })
}

// Recover puts back everything the record lists: the resolver, the firewall allowances, the guard
// and the listener's leftovers, in that order. It refuses while the TUN device exists (a live
// process owns that tunnel). Without a record it does nothing.
func (s *Store) Recover() error {
	r, found, err := s.Load()
	if err != nil || !found {
		return err
	}
	if linkExists(r.Device) {
		return ErrTunnelRunning
	}
	return errors.Join(s.RestoreDNS(), s.RevokeTunnel(), s.RemoveGuard(), s.EndTun())
}
