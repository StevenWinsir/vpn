package linuxcli

import (
	"fmt"
	"strconv"
	"strings"
	"time"
)

// Snapshot is the Core's redacted state (managed.Snapshot) as far as the command line shows it. It
// has no field for a server address, a port, a credential or a token: the Core never sends one.
type Snapshot struct {
	Generation uint64 `json:"generation"`
	State      string `json:"state"`
	User       *struct {
		Email string `json:"email"`
	} `json:"user"`
	Entitlement *struct {
		PlanName              string     `json:"plan_name"`
		SubscriptionExpiresAt *time.Time `json:"subscription_expires_at"`
		AccountAuthorized     bool       `json:"account_authorized"`
		CanConnect            bool       `json:"can_connect"`
		Reason                string     `json:"reason"`
		TotalBytes            int64      `json:"total_bytes"`
		RemainingBytes        int64      `json:"remaining_bytes"`
	} `json:"entitlement"`
	Nodes           []Node `json:"nodes"`
	SelectedNodeID  string `json:"selected_node_id"`
	CatalogRevision string `json:"catalog_revision"`
	Metering        *struct {
		UploadBytes             int64 `json:"upload_bytes"`
		DownloadBytes           int64 `json:"download_bytes"`
		UploadRate              int64 `json:"upload_bytes_per_second"`
		DownloadRate            int64 `json:"download_bytes_per_second"`
		ConfirmedRemainingBytes int64 `json:"confirmed_remaining_bytes"`
		EstimatedRemainingBytes int64 `json:"estimated_remaining_bytes"`
		Pending                 bool  `json:"pending"`
	} `json:"metering"`
	LastError *struct {
		Code string `json:"code"`
	} `json:"last_error"`
	ActionError *struct {
		Code string `json:"code"`
	} `json:"action_error"`
}

// Node is one line of the catalog: metadata only.
type Node struct {
	ID           string `json:"id"`
	Name         string `json:"name"`
	Region       string `json:"region"`
	LineType     string `json:"line_type"`
	RatePermille int64  `json:"rate_permille"`
}

func (s Snapshot) signedIn() bool {
	return s.State != "" && s.State != "signed_out" && s.State != "released"
}

func (s Snapshot) selected() *Node {
	for i := range s.Nodes {
		if s.Nodes[i].ID == s.SelectedNodeID {
			return &s.Nodes[i]
		}
	}
	return nil
}

func (s Snapshot) lastError() string {
	if s.LastError == nil {
		return ""
	}
	return s.LastError.Code
}

func (s Snapshot) actionError() string {
	if s.ActionError == nil {
		return ""
	}
	return s.ActionError.Code
}

// stateText is the connection state in the words of the desktop apps (Windows ConnectionView).
func stateText(state string) string {
	switch state {
	case "connected":
		return "已连接"
	case "connecting":
		return "正在连接…"
	case "preparing":
		return "正在准备…"
	case "stopping":
		return "正在断开…"
	case "authenticating":
		return "正在登录…"
	case "blocked", "error":
		return "无法连接"
	case "ready":
		return "未连接"
	}
	return "未登录"
}

// lineLabel: "direct" is the ordinary routed line (the website's and the apps' word).
func lineLabel(lineType string) string {
	if lineType == "dedicated" {
		return "专线"
	}
	return "普通线路"
}

// Rate is 500‰ -> "0.5×", integer arithmetic only (Formatting.Rate on Windows).
func Rate(permille int64) string {
	whole, fraction := permille/1000, permille%1000
	if fraction == 0 {
		return strconv.FormatInt(whole, 10) + "×"
	}
	return strconv.FormatInt(whole, 10) + "." + strings.TrimRight(fmt.Sprintf("%03d", fraction), "0") + "×"
}

// Bytes shows traffic in GB like the website: base 1024, two decimals (Formatting.Bytes on Windows).
func Bytes(value int64) string {
	units := []string{"B", "KB", "MB", "GB", "TB"}
	amount := float64(max(value, 0))
	i := 0
	for amount >= 1024 && i < len(units)-1 {
		amount /= 1024
		i++
	}
	if i == 0 {
		return strconv.FormatInt(int64(amount), 10) + " B"
	}
	return strconv.FormatFloat(amount, 'f', 2, 64) + " " + units[i]
}

func date(t *time.Time) string {
	if t == nil {
		return "—"
	}
	return t.Local().Format("2006-01-02")
}
