//go:build linux && !android

package linuxd

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"strings"
	"time"
)

// SystemdCreds seals with systemd-creds (systemd 250 and later) and this machine's host key
// (/var/lib/systemd/credential.secret): a copy of the unattended file is useless on another machine
// or without that key. The TPM is deliberately not used: the service's device policy does not
// expose it, and a credential that a TPM reset would make unreadable must not decide whether a
// server comes back online. The plain text goes in on standard input and comes back on standard
// output, never through arguments or the environment.
type SystemdCreds struct {
	Path string
}

const credentialName = "asterlink-unattended"

func (SystemdCreds) Kind() string { return ProtectionSystemdCreds }

func (s SystemdCreds) run(args []string, input []byte) ([]byte, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, s.Path, args...)
	cmd.Stdin = bytes.NewReader(input)
	// The child must not talk to the service manager as if it were the daemon (systemd would log a
	// refused notification from another PID).
	for _, kv := range os.Environ() {
		if !strings.HasPrefix(kv, "NOTIFY_SOCKET=") {
			cmd.Env = append(cmd.Env, kv)
		}
	}
	var out, errOut bytes.Buffer
	cmd.Stdout, cmd.Stderr = &out, &errOut
	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("systemd-creds %s: %v (%s)", args[0], err, firstLine(errOut.String()))
	}
	return out.Bytes(), nil
}

func (s SystemdCreds) Seal(plain []byte) ([]byte, error) {
	return s.run([]string{"encrypt", "--with-key=host", "--name=" + credentialName, "-", "-"}, plain)
}

func (s SystemdCreds) Open(sealed []byte) ([]byte, error) {
	return s.run([]string{"decrypt", "--name=" + credentialName, "-", "-"}, sealed)
}

func firstLine(s string) string {
	if i := bytes.IndexByte([]byte(s), '\n'); i >= 0 {
		s = s[:i]
	}
	if len(s) > 160 {
		s = s[:160]
	}
	return s
}

// SystemSealer is systemd-creds when it is installed and a round trip works on this machine (inside
// the service's sandbox), otherwise the file store. The probe seals a fixed non-secret text.
func SystemSealer(log *Logger) (Sealer, map[string]Sealer) {
	path := ""
	// Fixed locations only: the daemon never runs a program found through a search path.
	for _, candidate := range []string{"/usr/bin/systemd-creds", "/bin/systemd-creds"} {
		if info, err := os.Stat(candidate); err == nil && info.Mode().IsRegular() && info.Mode()&0o111 != 0 {
			path = candidate
			break
		}
	}
	if path == "" {
		log.Info("remembered accounts are stored in a root-only file (systemd-creds not installed)")
		return FileSealer{}, nil
	}
	creds := SystemdCreds{Path: path}
	sealers := map[string]Sealer{ProtectionSystemdCreds: creds}
	probe := []byte("asterlink probe")
	sealed, err := creds.Seal(probe)
	if err == nil {
		var opened []byte
		if opened, err = creds.Open(sealed); err == nil && !bytes.Equal(opened, probe) {
			err = errors.New("round trip changed the content")
		}
	}
	if err != nil {
		log.Warn("remembered accounts are stored in a root-only file (systemd-creds unusable: %v)", err)
		return FileSealer{}, sealers
	}
	log.Info("remembered accounts are sealed with systemd-creds (host key)")
	return creds, sealers
}
