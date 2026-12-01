//go:build linux && !android

package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"sync"
	"time"

	"github.com/godbus/dbus/v5"
)

// inhibitor is one Inhibit call: the fake keeps the read end of a pipe whose write end went to
// the caller, so EOF on it is the moment the caller released (closed) its inhibitor.
type inhibitor struct {
	What       string    `json:"what"`
	Who        string    `json:"who"`
	Why        string    `json:"why"`
	Mode       string    `json:"mode"`
	TakenAt    time.Time `json:"taken_at"`
	ReleasedAt time.Time `json:"released_at"`
	released   chan struct{}
}

type fakeLogind struct {
	mu         sync.Mutex
	inhibitors []*inhibitor
	taken      chan struct{}
}

// Inhibit is org.freedesktop.login1.Manager.Inhibit(what, who, why, mode) -> fd.
func (f *fakeLogind) Inhibit(what, who, why, mode string) (dbus.UnixFD, *dbus.Error) {
	r, w, err := os.Pipe()
	if err != nil {
		return -1, dbus.MakeFailedError(err)
	}
	in := &inhibitor{What: what, Who: who, Why: why, Mode: mode, TakenAt: time.Now().UTC(), released: make(chan struct{})}
	f.mu.Lock()
	f.inhibitors = append(f.inhibitors, in)
	f.mu.Unlock()
	go func() {
		_, _ = io.Copy(io.Discard, r) // returns once every copy of the write end is closed
		r.Close()
		f.mu.Lock()
		in.ReleasedAt = time.Now().UTC()
		f.mu.Unlock()
		close(in.released)
	}()
	// The reply carries a duplicate of w (SCM_RIGHTS); our own copy closes once it has been sent.
	go func() {
		time.Sleep(500 * time.Millisecond)
		w.Close()
	}()
	select {
	case f.taken <- struct{}{}:
	default:
	}
	return dbus.UnixFD(w.Fd()), nil
}

type logindReport struct {
	OwnedName       bool         `json:"owned_name"`
	Inhibitors      []*inhibitor `json:"inhibitors"`
	SleepEmittedAt  time.Time    `json:"sleep_emitted_at"`
	ReleasedAt      time.Time    `json:"released_at"`
	ReleaseAfterMS  int64        `json:"release_after_ms"`
	ReleasedInTime  bool         `json:"released_in_time"`
	WakeEmittedAt   time.Time    `json:"wake_emitted_at"`
	Reacquired      bool         `json:"reacquired"`
	ActiveAtTrigger int          `json:"active_delay_inhibitors_at_trigger"`
	Error           string       `json:"error,omitempty"`
}

func runLogind(args []string) error {
	fs := flag.NewFlagSet("logind", flag.ExitOnError)
	trigger := fs.String("trigger", "", "when this file appears, emit PrepareForSleep(true)")
	reportPath := fs.String("report", "", "where to write the report")
	readyPath := fs.String("ready", "", "written once the name is owned")
	limit := fs.Duration("limit", 5*time.Second, "how long the caller may delay sleep (logind's InhibitDelayMaxSec)")
	maxRun := fs.Duration("max-run", 30*time.Minute, "give up after this long")
	_ = fs.Parse(args)
	if *trigger == "" || *reportPath == "" || *readyPath == "" {
		return errors.New("logind needs --trigger, --report and --ready")
	}
	conn, err := dbus.ConnectSystemBus()
	if err != nil {
		return err
	}
	defer conn.Close()
	f := &fakeLogind{taken: make(chan struct{}, 16)}
	if err := conn.ExportMethodTable(map[string]any{"Inhibit": f.Inhibit}, "/org/freedesktop/login1", "org.freedesktop.login1.Manager"); err != nil {
		return err
	}
	reply, err := conn.RequestName("org.freedesktop.login1", dbus.NameFlagDoNotQueue)
	if err != nil || reply != dbus.RequestNameReplyPrimaryOwner {
		return fmt.Errorf("cannot own org.freedesktop.login1 (is systemd-logind still running?): %v %v", reply, err)
	}
	report := logindReport{OwnedName: true}
	if err := os.WriteFile(*readyPath, []byte("ready\n"), 0o644); err != nil {
		return err
	}
	deadline := time.Now().Add(*maxRun)
	for {
		if _, err := os.Stat(*trigger); err == nil {
			break
		}
		if time.Now().After(deadline) {
			report.Error = "never triggered"
			return writeJSONFile(*reportPath, report)
		}
		time.Sleep(100 * time.Millisecond)
	}
	f.mu.Lock()
	var active []*inhibitor
	for _, in := range f.inhibitors {
		if in.Mode == "delay" && in.What == "sleep" && in.ReleasedAt.IsZero() {
			active = append(active, in)
		}
	}
	report.ActiveAtTrigger = len(active)
	f.mu.Unlock()
	// Drain the "taken" notices of the inhibitors held so far: only a new one counts as reacquired.
	for len(f.taken) > 0 {
		<-f.taken
	}
	report.SleepEmittedAt = time.Now().UTC()
	if err := conn.Emit("/org/freedesktop/login1", "org.freedesktop.login1.Manager.PrepareForSleep", true); err != nil {
		return err
	}
	timer := time.NewTimer(*limit)
	released := 0
	for _, in := range active {
		select {
		case <-in.released:
			released++
		case <-timer.C:
		}
	}
	f.mu.Lock()
	for _, in := range active {
		if in.ReleasedAt.After(report.ReleasedAt) {
			report.ReleasedAt = in.ReleasedAt
		}
	}
	f.mu.Unlock()
	report.ReleasedInTime = len(active) > 0 && released == len(active)
	if !report.ReleasedAt.IsZero() {
		report.ReleaseAfterMS = report.ReleasedAt.Sub(report.SleepEmittedAt).Milliseconds()
	}
	time.Sleep(time.Second) // the "machine" sleeps
	report.WakeEmittedAt = time.Now().UTC()
	if err := conn.Emit("/org/freedesktop/login1", "org.freedesktop.login1.Manager.PrepareForSleep", false); err != nil {
		return err
	}
	select {
	case <-f.taken:
		report.Reacquired = true
	case <-time.After(5 * time.Second):
	}
	f.mu.Lock()
	report.Inhibitors = f.inhibitors
	err = writeJSONFile(*reportPath, report)
	f.mu.Unlock()
	return err
}
