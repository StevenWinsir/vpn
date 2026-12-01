package managed

import "runtime"

// ClientPlatform is the platform value the login request carries. It comes from the
// build target, never from anything the GUI or the user supplies, so a client cannot
// claim another platform to obtain different entitlements. The server validates the
// value against its own allow-list (backend/internal/api/native.go).
func ClientPlatform() string { return clientPlatformFor(runtime.GOOS) }

func clientPlatformFor(goos string) string {
	switch goos {
	case "darwin":
		return "macos"
	case "windows":
		return "windows"
	case "android":
		// GOOS=android also satisfies the "linux" build tag; it must not fall through.
		return "android"
	case "ios":
		// GOOS=ios also satisfies the "darwin" build tag; it must not fall through.
		return "ios"
	case "linux":
		// The Linux client (handoff_linux.md): asterlinkd embeds this Core. The server's
		// allow-list has accepted "linux" since before the client existed.
		return "linux"
	default:
		// Other hosts have no TUN (engine/platform_other.go) and never connect; they only
		// compile and run unit tests, and report the nearest platform the server knows.
		return "linux"
	}
}
