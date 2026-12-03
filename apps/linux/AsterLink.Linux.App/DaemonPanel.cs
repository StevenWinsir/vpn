using System.ComponentModel;
using System.Runtime.CompilerServices;
using System.Windows.Input;
using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Shared.Service;

namespace AsterLink.Linux.App;

/// <summary>What one look at asterlinkd found (handoff_linux.md 6.2, 6.4, 8.4).</summary>
public enum DaemonHealth { Checking, Ready, NotInstalled, NotRunning, NoPermission, WrongProgram, OtherUser, NeedsReopen, Broken }

/// <summary>The outcome of a probe: the health and, when the daemon answered, its hello.</summary>
public sealed record DaemonProbe(DaemonHealth Health, DaemonHello? Hello = null)
{
    /// <summary>A refusal code from the transport, mapped to what the user can do about it.</summary>
    public static DaemonHealth FromCode(string code) => code switch
    {
        ServiceErrors.ServiceNotInstalled => DaemonHealth.NotInstalled,
        ServiceErrors.ServiceNotRunning => DaemonHealth.NotRunning,
        DaemonCodes.Unauthorized => DaemonHealth.NoPermission,
        ServiceErrors.PeerRejected => DaemonHealth.WrongProgram,
        ServiceErrors.OwnerBusy => DaemonHealth.OtherUser,
        ServiceErrors.VersionMismatch => DaemonHealth.NeedsReopen,
        _ => DaemonHealth.Broken,
    };

    /// <summary>A hello that went through: another user's session makes it unusable here (8.4), anything else is ready.</summary>
    public static DaemonProbe FromHello(DaemonHello hello) =>
        hello.SessionMode is "held" or "resident" && hello.OwnerUid is { } owner && owner != hello.CallerUid
            ? new DaemonProbe(DaemonHealth.OtherUser, hello)
            : new DaemonProbe(DaemonHealth.Ready, hello);
}

/// <summary>
/// The background service card (the Windows ServicePanel's place, D11 wording "后台服务"): the state of asterlinkd, the one
/// thing that helps, and "重新检测". The app cannot start or install a system service by itself, so the help is a sentence
/// and, where it is a command, a button that copies it. No version, code or exception text is shown.
/// </summary>
public sealed class DaemonPanel : INotifyPropertyChanged
{
    public const string StartCommandLine = "sudo systemctl start asterlinkd";

    private readonly Func<Task<DaemonProbe>> probe;
    private DaemonHealth health = DaemonHealth.Checking;
    private bool busy;
    private string note = "";

    public DaemonPanel(Func<Task<DaemonProbe>> probe)
    {
        this.probe = probe;
        RefreshCommand = new UiCommand(_ => _ = RefreshAsync(), _ => !Busy);
        ActionCommand = new UiCommand(_ => _ = RunActionAsync(), _ => !Busy && HasAction);
    }

    public event PropertyChangedEventHandler? PropertyChanged;

    /// <summary>Raised when the daemon turns from not-ready to ready, so start-up carries on by itself.</summary>
    public event Action? BecameReady;

    /// <summary>True while this app's own connection holds a session: the daemon is evidently there, no probe is made.</summary>
    public Func<bool>? SessionActive { get; set; }

    /// <summary>
    /// The program file of this window was replaced (a newer package was installed, handoff_linux.md L7-05): checked before
    /// every probe, because the daemon refuses a window whose program no longer exists on disk.
    /// </summary>
    public Func<bool>? Replaced { get; set; }

    /// <summary>Starts the newly installed window and ends this one (set by the application; null in the preview).</summary>
    public Func<Task>? Reopen { get; set; }

    /// <summary>A newer version of this app is installed: the card says so until the window is reopened.</summary>
    public bool Updated { get; private set; }

    /// <summary>Copies a line of text to the clipboard (set by the window); false when the clipboard refused.</summary>
    public Func<string, Task<bool>> CopyText { get; set; } = _ => Task.FromResult(false);

    public DaemonHello? Hello { get; private set; }
    public DaemonHealth Health => health;
    public bool IsReady => health == DaemonHealth.Ready;
    public bool NotReady => !IsReady;
    public bool Busy { get => busy; private set { if (Set(ref busy, value)) { RefreshCommand.Raise(); ActionCommand.Raise(); } } }

    public string State => health switch
    {
        DaemonHealth.Checking => "正在检查后台服务…",
        DaemonHealth.Ready => "后台服务运行正常",
        DaemonHealth.NotInstalled => "未安装后台服务",
        DaemonHealth.NotRunning => "后台服务未运行",
        DaemonHealth.NoPermission => "当前用户无权使用 AsterLink",
        DaemonHealth.WrongProgram => "请打开已安装的 AsterLink",
        DaemonHealth.OtherUser => "本机的另一位用户正在使用 AsterLink",
        DaemonHealth.NeedsReopen => "AsterLink 已更新",
        _ => "后台服务暂时不可用",
    };

    public string Message => health switch
    {
        DaemonHealth.NotInstalled => "请从官网下载适合本机系统的 AsterLink 安装包，安装后重新打开。",
        DaemonHealth.NotRunning => "请在终端执行下面的命令启动后台服务，然后点击“重新检测”。",
        DaemonHealth.NoPermission => "请在本机的桌面会话中打开 AsterLink，或将该用户加入 asterlink 用户组后重新登录系统。",
        DaemonHealth.WrongProgram => "请从应用菜单打开已安装的 AsterLink。",
        DaemonHealth.OtherUser => "同一时间只能有一位用户使用。请等对方退出登录后，点击“重新检测”。",
        DaemonHealth.NeedsReopen => "新版本已经安装，请重新打开 AsterLink 后继续使用。",
        DaemonHealth.Broken => "请稍后点击“重新检测”；如果一直如此，请从官网重新下载安装 AsterLink。",
        _ => "",
    };

    /// <summary>The command to type, shown as is (only for a stopped service).</summary>
    public string CommandLine => health == DaemonHealth.NotRunning ? StartCommandLine : "";
    public bool HasCommandLine => CommandLine.Length > 0;
    public string ActionLabel => HasCommandLine ? "复制命令" : health == DaemonHealth.NeedsReopen && Reopen is not null ? "重新打开" : "";
    public bool HasAction => ActionLabel.Length > 0;
    public bool HasMessage => Message.Length > 0;
    public string Detail => note;
    public bool HasDetail => note.Length > 0;

    public UiCommand RefreshCommand { get; }
    public UiCommand ActionCommand { get; }

    public async Task RefreshAsync()
    {
        if (Updated || Replaced?.Invoke() == true) { MarkUpdated(); return; }
        if (SessionActive?.Invoke() == true) { Apply(new DaemonProbe(DaemonHealth.Ready, Hello)); return; }
        Busy = true;
        try { Apply(await probe()); }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or InvalidOperationException) { Apply(new DaemonProbe(DaemonHealth.Broken)); }
        finally { Busy = false; }
    }

    /// <summary>A newer package replaced this window's program: from now on the card asks to reopen, whatever the daemon says.</summary>
    public void MarkUpdated()
    {
        Updated = true;
        Apply(new DaemonProbe(DaemonHealth.NeedsReopen));
    }

    /// <summary>For the design preview: the card in a given state.</summary>
    internal void ApplyPreview(DaemonProbe result) => Apply(result);

    private void Apply(DaemonProbe result)
    {
        var was = IsReady;
        health = result.Health;
        if (result.Hello is not null) Hello = result.Hello;
        if (health != DaemonHealth.NotRunning) note = "";
        Raise(string.Empty);
        ActionCommand.Raise();
        if (IsReady && !was) BecameReady?.Invoke();
    }

    private async Task RunActionAsync()
    {
        if (health == DaemonHealth.NeedsReopen && Reopen is { } reopen)
        {
            Busy = true;
            try { await reopen(); }
            finally { Busy = false; }
            return;
        }
        if (!HasCommandLine) return;
        note = await CopyText(CommandLine) ? "已复制命令" : "无法使用剪贴板，请手动输入上面的命令";
        Raise(string.Empty);
    }

    /// <summary>The real probe: one short connection with daemon_hello, closed again (it never holds a session).</summary>
    public static Func<Task<DaemonProbe>> Real(DaemonEndpoint endpoint, string appVersion) => async () =>
    {
        var transport = new DaemonTransport(endpoint, appVersion);
        try
        {
            await transport.StartAsync().ConfigureAwait(true);
            return DaemonProbe.FromHello(transport.Hello!);
        }
        catch (CoreUnavailableException error) { return new DaemonProbe(DaemonProbe.FromCode(error.Code)); }
        finally { await transport.StopAsync().ConfigureAwait(true); }
    };

    private bool Set<T>(ref T field, T value, [CallerMemberName] string? name = null)
    {
        if (EqualityComparer<T>.Default.Equals(field, value)) return false;
        field = value;
        Raise(name);
        return true;
    }

    private void Raise(string? name) => PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));
}

/// <summary>A command whose enabled state the owner refreshes explicitly (Avalonia has no global requery).</summary>
public sealed class UiCommand(Action<object?> execute, Func<object?, bool> canExecute) : ICommand
{
    public event EventHandler? CanExecuteChanged;
    public bool CanExecute(object? parameter) => canExecute(parameter);
    public void Execute(object? parameter) { if (CanExecute(parameter)) execute(parameter); }
    public void Raise() => CanExecuteChanged?.Invoke(this, EventArgs.Empty);
}
