//go:build linux

package main

import "testing"

func TestParseStatNice(t *testing.T) {
	line := "4242 (asterlink core) S 1 4242 4242 0 -1 4194560 120 0 0 0 5 3 0 0 20 0 9 0 1234 1000 200 18446744073709551615"
	if n, ok := parseStatNice(line); !ok || n != 0 {
		t.Fatalf("nice %d %v", n, ok)
	}
	line = "77 (a)b) R 1 2 3 4 5 6 7 8 9 10 11 12 13 14 39 19 1 0"
	if n, ok := parseStatNice(line); !ok || n != 19 {
		t.Fatalf("niced: %d %v", n, ok)
	}
	if _, ok := parseStatNice("garbage"); ok {
		t.Fatal("garbage parsed")
	}
	if truncComm("asterlink-tuntest") != "asterlink-tunte" {
		t.Fatal("comm truncation")
	}
}
