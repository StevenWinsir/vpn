package engine

import "testing"

func TestKernelFloor(t *testing.T) {
	for release, want := range map[string]bool{
		"4.18.0-553.el8_10.x86_64": true, "4.17.19": false, "3.10.0-1160.el7.x86_64": false, "5.4.0": true,
		"6.8.0-1073-azure": true, "7.0.0-1020-azure": true, "4.18": true, "4.18rc1": true, "garbage": false, "": false,
	} {
		if got := KernelAtLeast(release, 4, 18); got != want {
			t.Errorf("%q: %v, want %v", release, got, want)
		}
	}
}

func TestEffectiveCaps(t *testing.T) {
	status := "Name:\tasterlink\nCapInh:\t0000000000000000\nCapPrm:\t000001ffffffffff\nCapEff:\t000001ffffffffff\n"
	caps, ok := EffectiveCaps(status)
	if !ok || !HasNetworkCaps(caps) {
		t.Fatalf("root: %x %v", caps, ok)
	}
	// systemd CapabilityBoundingSet=CAP_NET_ADMIN only: NET_RAW (bit 13) missing.
	caps, ok = EffectiveCaps("CapEff:\t0000000000001000\n")
	if !ok || HasNetworkCaps(caps) {
		t.Fatalf("NET_ADMIN only must not pass: %x", caps)
	}
	caps, ok = EffectiveCaps("CapEff:\t0000000000003000\n")
	if !ok || !HasNetworkCaps(caps) {
		t.Fatalf("NET_ADMIN+NET_RAW: %x", caps)
	}
	if _, ok := EffectiveCaps("no caps here"); ok {
		t.Fatal("missing CapEff must not parse")
	}
}
