// Command asterlink-daemontest drives the Linux daemon under real systemd for
// scripts/test-native-linux.py --suite systemd (handoff_linux.md round 3). TEST ONLY: it is never
// packaged. Subcommands:
//
//	api     the miniature client API (internal/testapi) on a loopback address of the server
//	        namespace; the account password comes from ASTERLINK_TESTAPI_PASSWORD; what the API saw
//	        is written to --state-file after every request
//	client  a framed client of /run/asterlink/control.sock: daemon_hello first, then one request
//	        document per stdin line, one response document per stdout line (in arrival order)
//	logind  a stand-in for systemd-logind on the system bus (Linux only): hands out delay
//	        inhibitors, emits PrepareForSleep when told to and reports when the inhibitor came back
package main

import (
	"bufio"
	"encoding/json"
	"flag"
	"fmt"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"asterlink/core/internal/ipc"
	"asterlink/core/internal/testapi"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: asterlink-daemontest api|client|logind [flags]")
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "api":
		err = runAPI(os.Args[2:])
	case "client":
		err = runClient(os.Args[2:])
	case "logind":
		err = runLogind(os.Args[2:])
	default:
		err = fmt.Errorf("unknown subcommand %q", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "asterlink-daemontest:", err)
		os.Exit(1)
	}
}

func writeJSONFile(path string, value any) error {
	data, err := json.MarshalIndent(value, "", "  ")
	if err != nil {
		return err
	}
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, append(data, '\n'), 0o644); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func runAPI(args []string) error {
	fs := flag.NewFlagSet("api", flag.ExitOnError)
	listen := fs.String("listen", "127.0.0.1:18980", "loopback address to serve on")
	ready := fs.String("node-ready", "", "the test node's ready file (ss port, password, cipher)")
	server := fs.String("node-server", "", "the node's address as the server sees it")
	stateFile := fs.String("state-file", "", "where to write what the API saw")
	delayFile := fs.String("admit-delay-file", "", "file holding the seconds every admission waits (read per admission)")
	_ = fs.Parse(args)
	password := os.Getenv("ASTERLINK_TESTAPI_PASSWORD")
	if password == "" || *ready == "" || *server == "" || *stateFile == "" {
		return fmt.Errorf("api needs ASTERLINK_TESTAPI_PASSWORD, --node-ready, --node-server and --state-file")
	}
	host, _, err := net.SplitHostPort(*listen)
	if err != nil || (host != "127.0.0.1" && host != "::1") {
		return fmt.Errorf("--listen must be a loopback address")
	}
	raw, err := os.ReadFile(*ready)
	if err != nil {
		return err
	}
	var node struct {
		SSPort     int    `json:"ss_port"`
		SSPassword string `json:"ss_password"`
		SSCipher   string `json:"ss_cipher"`
	}
	if err := json.Unmarshal(raw, &node); err != nil {
		return err
	}
	api := testapi.New(testapi.Options{Password: password, ReportInterval: 2,
		Proxy: testapi.Proxy{Server: *server, Port: node.SSPort, Cipher: node.SSCipher, Password: node.SSPassword}})
	if *delayFile != "" {
		api.AdmitDelay = func() time.Duration {
			data, err := os.ReadFile(*delayFile)
			if err != nil {
				return 0
			}
			seconds, _ := strconv.ParseFloat(strings.TrimSpace(string(data)), 64)
			return time.Duration(seconds * float64(time.Second))
		}
	}
	var mu sync.Mutex
	inner := api.Handler()
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		inner.ServeHTTP(w, r)
		mu.Lock()
		defer mu.Unlock()
		_ = writeJSONFile(*stateFile, api.State())
	})
	if err := writeJSONFile(*stateFile, api.State()); err != nil {
		return err
	}
	fmt.Println("API ready on", *listen)
	return http.ListenAndServe(*listen, handler)
}

func runClient(args []string) error {
	fs := flag.NewFlagSet("client", flag.ExitOnError)
	socket := fs.String("socket", "/run/asterlink/control.sock", "control socket")
	kind := fs.String("client", "cli", "role declared in daemon_hello: cli or gui")
	version := fs.String("app-version", "", "version declared in daemon_hello")
	_ = fs.Parse(args)
	conn, err := net.Dial("unix", filepath.Clean(*socket))
	if err != nil {
		return err
	}
	defer conn.Close()
	out := bufio.NewWriter(os.Stdout)
	var outMu sync.Mutex
	emit := func(frame []byte) {
		outMu.Lock()
		defer outMu.Unlock()
		out.Write(frame)
		out.WriteByte('\n')
		out.Flush()
	}
	hello, _ := json.Marshal(map[string]any{"request_id": "hello", "protocol_version": ipc.ProtocolVersion, "generation": 0,
		"command": "daemon_hello", "payload": map[string]string{"app_version": *version, "client": *kind}})
	if err := ipc.WriteFrame(conn, hello); err != nil {
		return err
	}
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			frame, err := ipc.ReadFrame(conn, ipc.MaxFrame)
			if err != nil {
				emit([]byte(`{"closed":true}`))
				return
			}
			emit(frame)
		}
	}()
	lines := bufio.NewScanner(os.Stdin)
	lines.Buffer(make([]byte, 64<<10), 64<<10)
	for lines.Scan() {
		line := strings.TrimSpace(lines.Text())
		if line == "" {
			continue
		}
		if err := ipc.WriteFrame(conn, []byte(line)); err != nil {
			break
		}
	}
	// stdin closed: the front end goes away (a held session ends with it).
	conn.Close()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
	}
	return nil
}
