//go:build linux

package main

import (
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// Linux (handoff_linux.md round 2): asterlinkd embeds the Core, so the data plane is the daemon
// process (in round 2's CI topology the harness itself). The process is found by its comm name and
// its threads' nice values are read from /proc, without signalling or attaching to it: a niced or
// SCHED_IDLE data plane is the Linux form of the macOS F1 clamp (handoff_fix.md).
const defaultCoreName = "asterlinkd"

func findCore(name string) int {
	entries, _ := os.ReadDir("/proc")
	for _, e := range entries {
		pid, err := strconv.Atoi(e.Name())
		if err != nil {
			continue
		}
		comm, err := os.ReadFile(filepath.Join("/proc", e.Name(), "comm"))
		if err == nil && strings.TrimSpace(string(comm)) == truncComm(name) {
			return pid
		}
	}
	return 0
}

// truncComm: the kernel keeps 15 bytes of a process name.
func truncComm(name string) string {
	if len(name) > 15 {
		return name[:15]
	}
	return name
}

// parseStatNice reads the nice value (field 19) of a /proc/<pid>/task/<tid>/stat line. The command
// name (field 2) may contain spaces and parentheses, so fields are counted after the last ')'.
func parseStatNice(stat string) (int, bool) {
	i := strings.LastIndexByte(stat, ')')
	if i < 0 {
		return 0, false
	}
	f := strings.Fields(stat[i+1:])
	if len(f) < 17 {
		return 0, false
	}
	n, err := strconv.Atoi(f[16])
	return n, err == nil
}

func probeCore(name string, pid int) coreSample {
	if pid == 0 {
		pid = findCore(name)
	}
	if pid == 0 {
		return coreSample{Err: "not running"}
	}
	tasks, err := os.ReadDir(filepath.Join("/proc", strconv.Itoa(pid), "task"))
	if err != nil {
		return coreSample{PID: pid, Err: "process gone"}
	}
	s := coreSample{PID: pid}
	for _, t := range tasks {
		data, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "task", t.Name(), "stat"))
		if err != nil {
			continue
		}
		nice, ok := parseStatNice(string(data))
		if !ok {
			continue
		}
		if s.Threads == 0 || nice < s.PrioMin {
			s.PrioMin = nice
		}
		if s.Threads == 0 || nice > s.PrioMax {
			s.PrioMax = nice
		}
		s.Threads++
	}
	s.PrioClass = "nice"
	return s
}
