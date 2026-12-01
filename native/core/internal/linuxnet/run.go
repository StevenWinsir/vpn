package linuxnet

import (
	"context"
	"errors"
	"fmt"
	"os/exec"
	"time"
)

// Runner runs one system tool with a fixed argument vector (never through a shell) and returns its
// combined output. It is a variable so the decisions around it are unit-tested without the tools.
type Runner func(name string, args ...string) (string, error)

// Run is the package's runner.
var Run Runner = runTool

// ErrToolMissing: the tool is not installed on the safe search path.
var ErrToolMissing = errors.New("system tool not installed")

// toolTimeout bounds one tool call; firewall-cmd and nmcli answer over D-Bus and can be slow.
const toolTimeout = 20 * time.Second

func runTool(name string, args ...string) (string, error) {
	path, ok := lookTool(name)
	if !ok {
		return "", fmt.Errorf("%w: %s", ErrToolMissing, name)
	}
	ctx, cancel := context.WithTimeout(context.Background(), toolTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, path, args...)
	cmd.Env = []string{"PATH=/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL=C"}
	out, err := cmd.CombinedOutput()
	return string(out), err
}

// HasTool reports whether a system tool is installed.
func HasTool(name string) bool {
	_, ok := lookTool(name)
	return ok
}
