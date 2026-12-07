//go:build linux || darwin

package linuxcli

import (
	"bytes"
	"flag"
	"io"
	"net"
	"os"
	"regexp"
	"strings"
	"sync"
	"testing"
	"time"

	"asterlink/core/internal/apiclient"
	"asterlink/core/internal/testapi"
)

var updateGuide = flag.Bool("update-guide", false, "rewrite testdata/guide-transcript.txt from the real command line")

const guideTranscript = "testdata/guide-transcript.txt"

// The website's Linux guide (frontend/src/lib/guides.ts) shows what the terminal prints after each
// asterlink command. Those lines must be the command line's own: this test runs the real command
// line against the real daemon with the desktop preview's demo account (the same plan and line
// names as the guide's screenshots) and keeps the transcript in testdata; the guide's test
// (frontend/scripts/guide.test.mjs) checks every printed line of the guide against it. If a message
// changes, this test fails until the transcript is regenerated with
//
//	go test ./internal/linuxcli -run TestGuideTranscript -update-guide
//
// and the guide's test then names any guide line that no longer matches.
func TestGuideTranscript(t *testing.T) {
	r := newRigWith(t, &testapi.Account{
		Email: "demo@example.com", PlanName: "尊享月卡",
		RemainingBytes: 147_634_257_920, TotalBytes: 214_748_364_800, Expires: time.Now().Add(23 * 24 * time.Hour),
		Nodes: []apiclient.NodeChoice{
			{ID: testapi.NodeA, Name: "东京专线 01", Region: "日本 · 东京", LineType: "dedicated", RatePermille: 1000, Version: 1},
			{ID: testapi.NodeB, Name: "新加坡专线 02", Region: "新加坡", LineType: "dedicated", RatePermille: 1000, Version: 1},
			{ID: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", Name: "香港直连 01", Region: "中国香港", LineType: "direct", RatePermille: 500, Version: 1},
		},
	})
	var out bytes.Buffer
	var mu sync.Mutex
	terminal := lockedWriter{&mu, &out}
	// One terminal: what the program prints on both streams, in order, and what the user types,
	// echoed as a terminal does (the password is never echoed).
	run := func(typed string, args ...string) int {
		t.Helper()
		terminal.Write([]byte("$ asterlink " + strings.Join(args, " ") + "\n"))
		// Typed at a prompt: the terminal echoes it. Piped (--password-stdin): nothing shows.
		var stdin io.Reader = io.TeeReader(strings.NewReader(typed), terminal)
		if strings.Contains(strings.Join(args, " "), "--password-stdin") {
			stdin = strings.NewReader(typed)
		}
		env := Env{
			Version: version, Args: args, Stdin: stdin, Stdout: terminal, Stderr: terminal,
			Dial: func() (net.Conn, error) { return net.Dial("unix", r.sock) },
			ReadSecret: func(prompt string) (string, error) {
				terminal.Write([]byte(prompt + "\n"))
				return password, nil
			},
			StdinTerminal: true, PollInterval: time.Hour, WatchInterval: 30 * time.Millisecond, CatalogWait: 5 * time.Second,
		}
		code := Run(env)
		terminal.Write([]byte("\n"))
		return code
	}
	steps := []struct {
		typed string
		args  []string
	}{
		{"", []string{"version"}},
		{"demo@example.com\n", []string{"login"}},
		{"", []string{"nodes"}},
		{"", []string{"use", "1"}},
		{"", []string{"connect"}},
		{"", []string{"status"}},
		{"", []string{"disconnect"}},
		{"demo@example.com\n", []string{"login", "--remember"}},
		{"", []string{"use", "1"}},
		{"", []string{"connect"}},
		{"", []string{"autoconnect", "on"}},
		{"", []string{"status"}},
		{"", []string{"disconnect"}},
		{"", []string{"autoconnect", "off"}},
		{"", []string{"logout"}},
		{password + "\n", []string{"login", "--email", "demo@example.com", "--password-stdin"}},
		{"", []string{"logout"}},
	}
	// The fake engine moves no traffic, so no usage report can change a line between runs; the
	// guide shows other amounts, and its test reads every amount and date as a placeholder.
	for _, step := range steps {
		if code := run(step.typed, step.args...); code != ExitOK {
			t.Fatalf("asterlink %s: exit %d\n%s", strings.Join(step.args, " "), code, out.String())
		}
	}
	// A stopped background service: what every command says then.
	terminal.Write([]byte("$ asterlink status\n"))
	Run(Env{Version: version, Args: []string{"status"}, Stdin: strings.NewReader(""), Stdout: terminal, Stderr: terminal,
		Dial: func() (net.Conn, error) { return nil, os.ErrNotExist }, StdinTerminal: true})
	terminal.Write([]byte("\n"))

	got := normalizeTranscript(out.String())
	if strings.Contains(got, password) {
		t.Fatal("the password reached the transcript")
	}
	if *updateGuide {
		if err := os.WriteFile(guideTranscript, []byte(got), 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	want, err := os.ReadFile(guideTranscript)
	if err != nil {
		t.Fatal(err)
	}
	if string(want) != got {
		t.Fatalf("%s is stale (run with -update-guide, then npm run test:guide):\n%s", guideTranscript, got)
	}
}

// Dates move with the clock and the remembered account's protection with the machine
// (systemd-creds or not), and the version with the release: the transcript keeps placeholders.
var (
	transcriptDate    = regexp.MustCompile(`\d{4}-\d{2}-\d{2}`)
	transcriptVersion = regexp.MustCompile(`^AsterLink \d+\.\d+\.\d+$`)
)

func normalizeTranscript(text string) string {
	var lines []string
	for _, line := range strings.Split(text, "\n") {
		if strings.HasPrefix(line, "记住账号：已开启") {
			line = "记住账号：已开启（…）"
		}
		if transcriptVersion.MatchString(line) {
			line = "AsterLink X.Y.Z"
		}
		lines = append(lines, transcriptDate.ReplaceAllString(line, "YYYY-MM-DD"))
	}
	return strings.Join(lines, "\n")
}
