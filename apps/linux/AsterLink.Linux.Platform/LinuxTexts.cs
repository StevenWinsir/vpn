using AsterLink.Shared.Client;
using AsterLink.Shared.Service;

namespace AsterLink.Linux.Platform;

/// <summary>
/// The Linux wording of the few sentences that name a system facility (handoff_linux.md 8.1): the keyring instead of the
/// Windows credential vault, asterlinkd instead of the Windows service. The daemon's own refusals use the same sentences as
/// the command line (native/core/internal/apiclient/messages.go), so a user reads one wording on every front end.
/// </summary>
public static class LinuxTexts
{
    public const string VaultReadFailed = "无法从系统密钥环读取密码，请手动输入";
    public const string VaultSaveFailed = "无法保存到系统密钥环，本次未记住密码";
    public const string VaultDeleteFailed = "无法删除已保存的密码，请在系统的“密码和密钥”工具中手动删除";

    /// <summary>Why "记住密码" is off when no Secret Service answers (never a plaintext fallback, 8.1).</summary>
    public const string VaultUnavailable = "未检测到系统密钥环（如 GNOME 密钥环、KWallet），无法记住密码";

    public static SessionTexts Session { get; } = new(VaultReadFailed, VaultSaveFailed, VaultDeleteFailed, ServiceError);

    public static string ServiceError(string code) => code switch
    {
        ServiceErrors.ServiceNotInstalled => "后台服务尚未安装，请从官网重新下载安装 AsterLink",
        ServiceErrors.ServiceNotRunning => "AsterLink 后台服务未运行，请执行 sudo systemctl start asterlinkd 后重试",
        ServiceErrors.ServerRejected => "无法确认后台服务的身份，请重新安装 AsterLink",
        ServiceErrors.PeerRejected => "请从应用菜单打开已安装的 AsterLink",
        DaemonCodes.Unauthorized => "当前用户无权使用 AsterLink，请在本机的桌面会话中打开，或将该用户加入 asterlink 用户组后重新登录系统",
        ServiceErrors.OwnerBusy => "本机的另一位用户正在使用 AsterLink，请等对方退出后再试",
        ServiceErrors.VersionMismatch => "AsterLink 已更新，请重新打开",
        ServiceErrors.LoginTargetMismatch => "应用安装不完整，请从官网重新下载安装",
        DaemonCodes.ConnectionLimit => "已打开的 AsterLink 窗口过多，请关闭一些后再试",
        ServiceErrors.WorkerExited or ServiceErrors.WorkerUnresponsive or ServiceErrors.WorkerUnavailable => "连接已中断，请重新登录",
        ServiceErrors.PayloadTooLarge or ServiceErrors.InvalidRequest or ServiceErrors.UnknownCommand => "操作失败，请稍后重试",
        _ => "后台服务暂时不可用，请稍后重试",
    };
}

/// <summary>Error codes only the Linux daemon answers with (native/core/internal/linuxd/linuxd.go).</summary>
public static class DaemonCodes
{
    public const string Unauthorized = "unauthorized";
    public const string ConnectionLimit = "connection_limit";
    public const string Busy = "busy";
    public const string DeviceMismatch = "device_mismatch";
}
