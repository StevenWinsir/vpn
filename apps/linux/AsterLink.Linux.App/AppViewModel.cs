using System.ComponentModel;
using System.Runtime.CompilerServices;
using System.Windows.Input;
using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Shared.Env;
using AsterLink.Shared.Snapshot;
using Avalonia;
using Avalonia.Media;
using Avalonia.Styling;

namespace AsterLink.Linux.App;

public enum AppPage { Connect, Nodes, Settings }

/// <summary>
/// What the view model is made of: the session (null when the build configuration could not be read), the preferences, the
/// daemon card, and the two desktop facilities that are looked at once per start (the keyring, the tray host). The real app
/// and the design preview build different parts; the view model is the same.
/// </summary>
public sealed record AppParts(
    SessionController? Session,
    ClientEnvironment? Environment,
    ILoginPreferences Preferences,
    DaemonPanel Daemon,
    Func<Task<VaultStatus>> ProbeVault,
    Func<Task<bool>> ProbeTray,
    string? ConfigProblem = null);

/// <summary>
/// Everything the window binds to, ported from apps/windows/AsterLink.App/AppViewModel.cs (handoff_linux.md 8.1): the same
/// business decisions, Avalonia's UI thread instead of WPF's dispatcher. It renders the daemon's snapshot through
/// <see cref="SessionController"/>; it holds no token, no password and no node detail.
/// </summary>
public sealed class AppViewModel : INotifyPropertyChanged
{
    private static readonly TimeSpan ActivationRefreshGap = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan AttachProbeGap = TimeSpan.FromSeconds(5);

    private readonly SessionController? session;
    private readonly ILoginPreferences preferences;
    private readonly ClientEnvironment? environment;
    private readonly AppParts parts;
    private readonly List<Relay> commands = [];
    private AppPage page = AppPage.Connect;
    private LineFilter filter = LineFilter.All;
    private string search = "";
    private IReadOnlyList<NodeRow> rows = [];
    private string theme;
    private string? localMessage;
    private DateTimeOffset lastRefresh = DateTimeOffset.MinValue;
    private bool diagnosticsCopied;
    private CancellationTokenSource? copiedReset;
    private VaultStatus vault = VaultStatus.Ready;
    private bool trayAvailable;
    private string lastState = "";
    private DateTimeOffset lastAttachProbe = DateTimeOffset.MinValue;

    public AppViewModel(AppParts parts)
    {
        this.parts = parts;
        session = parts.Session;
        environment = parts.Environment;
        preferences = parts.Preferences;
        ConfigProblem = parts.ConfigProblem;
        theme = preferences.Theme;
        Daemon = parts.Daemon;
        Daemon.SessionActive = () => session?.Phase == AppPhase.SignedIn;
        Daemon.PropertyChanged += (_, _) => Raise(string.Empty);
        Daemon.CopyText = text => CopyText(text);
        if (session is not null)
        {
            session.Changed += OnSessionChanged;
            // Another front end of this user already holds a session: opening the window must not replace it behind the
            // user's back. A command-line (resident) session is shown as it is (8.4): the window attaches to it, and leaving
            // the window leaves it running. Anything else waits for a deliberate sign-in.
            session.AttachAllowed = () => HasResidentSession;
            session.AutomaticSignInAllowed = () => !HasExistingSession;
            Daemon.BecameReady += () => _ = ContinueAfterDaemonAsync();
        }

        SelectCommand = Async(async id => await SelectNodeAsync((string)id!), _ => session is { Busy: false });
        ConnectCommand = Async(async _ => await session!.ConnectAsync(), _ => session?.Connection.CanConnect == true);
        DisconnectCommand = Async(async _ => await session!.DisconnectAsync(), _ => session is { Busy: false });
        CancelCommand = Async(async _ => await session!.CancelOperationAsync(), _ => session is { Busy: true });
        RefreshCommand = Async(async _ => await RefreshNowAsync(), _ => session is { Busy: false });
        SignOutCommand = Async(async _ => await SignOutAsync(), _ => session is { Busy: false });
        ExitCommand = Sync(_ => ExitRequested?.Invoke(), _ => true);
        CopyDiagnosticsCommand = Async(async _ => await CopyDiagnosticsAsync(), _ => true);
        OpenPlansCommand = Async(async _ => await Open(session?.PlansUrl), _ => session is not null);
        OpenRegisterCommand = Async(async _ => await Open(session?.RegisterUrl), _ => session is not null);
        OpenForgotPasswordCommand = Async(async _ => await Open(session?.ForgotPasswordUrl), _ => session is not null);
        OpenDashboardCommand = Async(async _ => await Open(session?.DashboardUrl), _ => session is not null);
        OpenOrdersCommand = Async(async _ => await Open(session?.OrdersUrl), _ => session is not null);
        OpenWebsiteCommand = Async(async _ => await Open(session?.WebsiteBase), _ => session is not null);
        ShowLinesCommand = Sync(_ => SetPage(AppPage.Nodes), _ => true);
        ClearFilterCommand = Sync(_ => { search = ""; filter = LineFilter.All; rows = BuildRows(); Raise(string.Empty); }, _ => true);
        ReopenCommand = Async(async _ => { if (Daemon.Reopen is { } reopen) await reopen(); }, _ => Daemon.Reopen is not null);
    }

    public event PropertyChangedEventHandler? PropertyChanged;

    /// <summary>Asks the user a yes/no question (set by the window; the default refuses, never assumes consent).</summary>
    public Func<string, string, Task<bool>> Confirm { get; set; } = (_, _) => Task.FromResult(false);

    /// <summary>Opens a web page in the user's browser (set by the window).</summary>
    public Func<Uri, Task<bool>> Launch { get; set; } = _ => Task.FromResult(false);

    /// <summary>Puts text on the clipboard (set by the window); false when the clipboard refused.</summary>
    public Func<string, Task<bool>> CopyText { get; set; } = _ => Task.FromResult(false);

    /// <summary>The user asked to quit (button, tray menu). The application ends its session and exits.</summary>
    public event Action? ExitRequested;

    /// <summary>Connection state changed: the tray icon follows it.</summary>
    public event Action? StateChanged;

    public DaemonPanel Daemon { get; }
    public string? ConfigProblem { get; }

    // ---- commands ----------------------------------------------------------------------------

    public ICommand SelectCommand { get; }
    public ICommand ConnectCommand { get; }
    public ICommand DisconnectCommand { get; }
    public ICommand CancelCommand { get; }
    public ICommand RefreshCommand { get; }
    public ICommand SignOutCommand { get; }
    public ICommand ExitCommand { get; }
    public ICommand CopyDiagnosticsCommand { get; }
    public ICommand OpenPlansCommand { get; }
    public ICommand OpenRegisterCommand { get; }
    public ICommand OpenForgotPasswordCommand { get; }
    public ICommand OpenDashboardCommand { get; }
    public ICommand OpenOrdersCommand { get; }
    public ICommand OpenWebsiteCommand { get; }
    public ICommand ShowLinesCommand { get; }
    public ICommand ClearFilterCommand { get; }
    public ICommand ReopenCommand { get; }

    private Relay Async(Func<object?, Task> execute, Func<object?, bool> canExecute) => Add(new Relay(async p =>
    {
        try { await execute(p); }
        catch (Exception error) { ReportFailure(error); }
    }, canExecute));

    private Relay Sync(Action<object?> execute, Func<object?, bool> canExecute) => Add(new Relay(p => { execute(p); return Task.CompletedTask; }, canExecute));

    private Relay Add(Relay command)
    {
        commands.Add(command);
        return command;
    }

    private void RequeryCommands()
    {
        foreach (var command in commands) command.Raise();
    }

    // ---- life cycle --------------------------------------------------------------------------

    /// <summary>Look at the keyring, the tray and the daemon first; only a ready daemon is asked for a session.</summary>
    public async Task StartAsync()
    {
        vault = await parts.ProbeVault();
        trayAvailable = await parts.ProbeTray();
        if (!vault.Available && session is not null) session.RememberPassword = false;
        Raise(string.Empty);
        await Daemon.RefreshAsync();
        if (session is null) return;
        if (Daemon.IsReady) await session.LaunchAsync();
        else session.ServiceUnavailable(Daemon.State);
    }

    private async Task ContinueAfterDaemonAsync()
    {
        if (session is null) return;
        // The first start-up is StartAsync's own job; this only resumes one that found the daemon missing.
        await session.ServiceBecameAvailableAsync();
    }

    public async Task ShutdownAsync()
    {
        if (session is not null) await session.ShutdownAsync();
    }

    /// <summary>
    /// The window became active or the machine woke up: nothing cached is trusted (rate-limited). Signed out, the window
    /// looks once more whether the command line signed this user in meanwhile, and shows that session (8.4).
    /// </summary>
    public async Task SyncAsync(bool force)
    {
        if (session is { Phase: AppPhase.SignedOut, Busy: false } && Daemon.IsReady && !Daemon.Updated)
        {
            await TryAttachAsync(force);
            return;
        }
        if (session is not { Phase: AppPhase.SignedIn, Busy: false }) return;
        var now = DateTimeOffset.UtcNow;
        if (!force && now - lastRefresh < ActivationRefreshGap) return;
        lastRefresh = now;
        await session.RefreshAsync();
    }

    private async Task TryAttachAsync(bool force)
    {
        var now = DateTimeOffset.UtcNow;
        if (!force && now - lastAttachProbe < AttachProbeGap) return;
        lastAttachProbe = now;
        await Daemon.RefreshAsync();
        if (session is { Phase: AppPhase.SignedOut, Busy: false } && HasResidentSession && await session.AttachAsync())
        {
            page = AppPage.Connect;
            Raise(string.Empty);
        }
    }

    /// <summary>A newer package replaced this window's program (L7-05): every page says so and offers to reopen.</summary>
    public void NoteUpdate()
    {
        if (Daemon.Updated) return;
        Daemon.MarkUpdated();
        Raise(string.Empty);
        RequeryCommands();
    }

    private async Task RefreshNowAsync()
    {
        lastRefresh = DateTimeOffset.UtcNow;
        localMessage = null;
        if (session is not null) await session.RefreshAsync();
    }

    public async Task SignInAsync(string password)
    {
        if (session is null) return;
        localMessage = null;
        await session.SignInAsync(Email, password, RememberPassword && vault.Available);
    }

    private async Task SignOutAsync()
    {
        if (session is null) return;
        if (!await Confirm("退出登录会断开连接，并清除本机保存的密码。继续吗？", "退出登录")) return;
        await session.SignOutAsync();
        page = AppPage.Connect;
        Raise(string.Empty);
    }

    private async Task SelectNodeAsync(string nodeId)
    {
        if (session is null) return;
        if (session.Snapshot.State is "connected")
        {
            if (nodeId == session.Snapshot.SelectedNodeId) return;
            var name = session.Snapshot.Nodes.FirstOrDefault(n => n.Id == nodeId)?.Name ?? "这条线路";
            if (!await Confirm($"更换到“{name}”会断开当前连接，更换后需要重新连接。继续吗？", "更换线路")) return;
            await session.DisconnectAsync();
            if (session.Snapshot.State == "connected") return;
        }
        await session.SelectAsync(nodeId);
    }

    // ---- session mirror ----------------------------------------------------------------------

    private void OnSessionChanged()
    {
        var latest = BuildRows();
        if (!rows.SequenceEqual(latest)) rows = latest;
        Raise(string.Empty);
        RequeryCommands();
        var state = session!.Snapshot.State + "/" + session.Phase;
        if (state != lastState)
        {
            lastState = state;
            StateChanged?.Invoke();
        }
    }

    private IReadOnlyList<NodeRow> BuildRows() => session is null ? [] : NodeList.Build(session.Snapshot, search, filter);

    private CoreSnapshot Snap => session?.Snapshot ?? SessionController.EmptySnapshot;

    // ---- pages -------------------------------------------------------------------------------

    public bool PageConnect { get => page == AppPage.Connect; set { if (value) SetPage(AppPage.Connect); } }
    public bool PageNodes { get => page == AppPage.Nodes; set { if (value) SetPage(AppPage.Nodes); } }
    public bool PageSettings { get => page == AppPage.Settings; set { if (value) SetPage(AppPage.Settings); } }

    internal void PreviewPage(AppPage target) => SetPage(target);

    public string PageTitle => page switch { AppPage.Nodes => "线路", AppPage.Settings => "账户", _ => "连接" };
    public string PageSubtitle => page == AppPage.Nodes ? NodesSubtitle : "";
    public bool HasPageSubtitle => PageSubtitle.Length > 0;

    private void SetPage(AppPage target)
    {
        if (page == target) return;
        page = target;
        Raise(string.Empty);
    }

    // ---- login page --------------------------------------------------------------------------

    public bool IsSignedIn => session?.Phase == AppPhase.SignedIn;
    public bool ShowLogin => !IsSignedIn;
    public bool IsStarting => session is { Phase: AppPhase.Starting };
    public bool IsSigningIn => session is { Phase: AppPhase.SigningIn };
    public bool LoginEnabled => session is not null && !IsStarting && !IsSigningIn && Daemon.IsReady;
    public bool ShowServiceCard => !Daemon.IsReady && ConfigProblem is null;
    public string LoginButtonText => IsSigningIn ? "正在登录…" : "登录";
    public bool LoginBusy => IsStarting || IsSigningIn;
    public string StartingText => IsStarting ? "正在启动…" : "";
    public bool HasStartingText => StartingText.Length > 0;
    public bool HasConfigProblem => ConfigProblem is not null;

    public string Email
    {
        get => session?.Email ?? "";
        set { if (session is not null && session.Email != value) { session.Email = value; Raise(); } }
    }

    /// <summary>"记住密码": only with a keyring. Without one it is off and says why (never a file instead, 8.1).</summary>
    public bool RememberPassword
    {
        get => vault.Available && (session?.RememberPassword ?? false);
        set { if (session is not null && vault.Available && session.RememberPassword != value) { session.RememberPassword = value; Raise(); } }
    }

    public bool RememberEnabled => LoginEnabled && vault.Available;
    /// <summary>Whether a Secret Service answered at start (reported by the self-test; the checkbox also needs a ready daemon).</summary>
    public bool KeyringAvailable => vault.Available;
    public string RememberUnavailableText => vault.Available ? "" : vault.Reason;
    public bool HasRememberUnavailable => RememberUnavailableText.Length > 0;

    /// <summary>The same user is already signed in through another front end (the command line).</summary>
    private bool HasExistingSession => Daemon.Hello is { SessionMode: "held" or "resident" } hello && hello.OwnerUid == hello.CallerUid;

    /// <summary>The same user signed in with the command line (a resident session), which this window may attach to.</summary>
    private bool HasResidentSession => Daemon.Hello is { SessionMode: "resident" } hello && hello.OwnerUid == hello.CallerUid;

    /// <summary>This window shows the command line's session: leaving the window leaves it signed in and connected (8.4).</summary>
    public bool IsAttached => IsSignedIn && session?.Attached == true;
    public string AttachedText => IsAttached ? "由命令行登录。关闭或退出 AsterLink 不会结束这次登录，连接会保持。" : "";

    /// <summary>Shown on every signed-in page once a newer package is installed (the login page shows the service card).</summary>
    public string UpdateNotice => IsSignedIn && Daemon.Updated ? "AsterLink 已更新，请重新打开以使用新版本。" : "";
    public string UpdateAction => Daemon.Reopen is not null ? "重新打开" : "";
    public string ExistingSessionText => !IsSignedIn && HasExistingSession && Daemon.IsReady
        ? Daemon.Hello!.SessionMode == "resident" ? "本机已通过命令行登录。在这里登录会替换命令行的登录。" : "AsterLink 已在本机的另一个窗口中登录。在这里登录会替换它。"
        : "";

    /// <summary>The one line the user needs after a failed or refused action (business refusal, daemon problem, keyring warning).</summary>
    public string LoginMessage => ConfigProblem ?? session?.Message ?? (session?.ServiceProblem is { } p && Daemon.IsReady ? p : "");
    public string LoginWarning => session?.Warning ?? "";

    // ---- header and sidebar ------------------------------------------------------------------

    public string UserEmail => Snap.User?.Email ?? "";
    public bool IsAdmin => Snap.User?.Role == "admin";
    public bool Busy => session?.Busy == true;
    public string Banner => localMessage ?? session?.Message ?? "";
    public bool HasBanner => Banner.Length > 0;
    public string SidebarStatus => ConnStatus;
    public IBrush SidebarStatusBrush => ConnBrush;
    public IBrush SidebarStatusBackground => Resource(ToneOf() switch
    {
        Tone.Good => "BrandSoftBrush",
        Tone.Bad => "DangerBackgroundBrush",
        Tone.Busy => "WarnBackgroundBrush",
        _ => "SurfaceMutedBrush",
    });

    // ---- connect page ------------------------------------------------------------------------

    private ConnectionView Connection => session?.Connection ?? ConnectionView.From(SessionController.EmptySnapshot, false);

    private SessionActivity Activity => session?.Activity ?? SessionActivity.None;

    private Tone ToneOf() => Activity != SessionActivity.None ? Tone.Busy : Connection.Tone;

    public string ConnStatus => Activity switch
    {
        SessionActivity.Connecting => "正在连接…",
        SessionActivity.Disconnecting => "正在断开…",
        _ => Connection.StatusText,
    };
    public string ConnDetail => Activity switch
    {
        SessionActivity.Connecting => "正在为你建立安全连接，请稍候",
        SessionActivity.Disconnecting => "正在断开当前连接",
        _ when Snap.State == "connected" && SelectedNode is { } node => $"已通过“{node.Name}”为你建立安全连接",
        _ when Connection.ShowProgress => Connection.Detail,
        _ when Connection.Tone == Tone.Bad => "请查看上方提示，或稍后重试",
        _ => "选择线路后，点击按钮即可连接",
    };
    public bool HasConnDetail => ConnDetail.Length > 0;
    public IBrush ConnBrush => ToneBrush(ToneOf());
    /// <summary>The status line is the plain text colour while idle and the state colour otherwise.</summary>
    public IBrush ConnTitleBrush => ToneOf() == Tone.Idle ? Resource("TextPrimaryBrush") : ConnBrush;
    public bool ShowConnect => Connection.ShowConnect && !Busy;
    public bool ShowDisconnect => Connection.ShowDisconnect && Activity != SessionActivity.Disconnecting;
    /// <summary>Neither action applies (a command is running): the big button shows progress and does nothing.</summary>
    public bool ShowWaitButton => !ShowConnect && !ShowDisconnect;
    public bool ShowProgress => Connection.ShowProgress || Busy;
    public bool ShowCancel => Activity == SessionActivity.Connecting;
    public bool CanConnect => Connection.CanConnect;
    public bool ShowDisabledReason => Connection.ShowConnect && !Busy && Connection.DisabledReason.Length > 0;
    public string DisabledReason => Connection.DisabledReason;

    /// <summary>The look of the connect button: idle, busy, good or bad (Theme/Styles.axaml Button.connect).</summary>
    public string ConnVisual => ToneOf() switch
    {
        Tone.Good => "good",
        Tone.Busy => "busy",
        Tone.Bad => "bad",
        _ => "idle",
    };
    public bool VisualIdle => ConnVisual == "idle";
    public bool VisualBusy => ConnVisual == "busy";
    public bool VisualGood => ConnVisual == "good";
    public bool VisualBad => ConnVisual == "bad";
    public string ConnectButtonName => "连接（" + ConnStatus.Replace("…", "", StringComparison.Ordinal) + "）";
    public string DisconnectButtonName => "断开（" + ConnStatus.Replace("…", "", StringComparison.Ordinal) + "）";
    public string WaitButtonName => ConnStatus;

    // One notice above the page, with at most one next step: why Connect is unavailable, else what went wrong last.
    public string BlockerText => ShowDisabledReason ? DisabledReason : "";
    public bool BlockerIsPlan => !HasPlan;
    public bool BlockerIsLine => HasPlan && Snap.Nodes.Count > 0;
    public bool BlockerIsRefresh => HasPlan && Snap.Nodes.Count == 0;
    public string BlockerKind => BlockerIsPlan ? "danger" : "warning";
    public string BlockerAction => BlockerText.Length == 0 ? "" : BlockerIsPlan ? "购买套餐" : BlockerIsLine ? "选择线路" : "刷新";
    public ICommand BlockerCommand => BlockerIsPlan ? OpenPlansCommand : BlockerIsLine ? ShowLinesCommand : RefreshCommand;
    /// <summary>The last refusal or failure, when nothing above already says it.</summary>
    public string FailureText => Snap.State != "connected" && BlockerText.Length == 0 && !HasBanner && Snap.LastError is { Message.Length: > 0 } e ? e.Message : "";

    // current line card
    private NodeView? SelectedNode => Snap.Nodes.FirstOrDefault(n => n.Id == Snap.SelectedNodeId);
    public bool HasSelectedNode => SelectedNode is not null;
    public bool NoSelectedNode => SelectedNode is null;
    public string SelectedNodeText => SelectedNode?.Name ?? "未选择线路";
    public string SelectedNodeRegion => SelectedNode?.Region ?? "";
    public string SelectedNodeLine => SelectedNode is { } node ? NodeRow.LineLabelOf(node.LineType) : "";
    public bool SelectedNodeDedicated => SelectedNode?.LineType == "dedicated";
    public string SelectedNodeRate => SelectedNode is { } node ? "线路倍率 " + Formatting.Rate(node.RatePermille) : "";
    public string LineCardAction => HasSelectedNode ? "更换" : "选择线路";

    // plan card
    public bool HasPlan => Snap.Entitlement?.AccountAuthorized == true;
    public bool NoPlan => !HasPlan;
    public string PlanName => Snap.Entitlement is { PlanName.Length: > 0 } e ? e.PlanName : "当前套餐";
    public string PlanDays => Formatting.DaysLeft(Snap.Entitlement?.SubscriptionExpiresAt, DateTimeOffset.UtcNow) switch
    {
        null => "",
        0 => "今天到期",
        var d => $"剩余 {d} 天",
    };
    public string PlanExpires => Snap.Entitlement?.SubscriptionExpiresAt is { } at ? Formatting.Date(at) + " 到期" : "";
    public double PlanUsedPercent => Snap.Entitlement is { } e ? Formatting.UsedFraction(e.TotalBytes, e.RemainingBytes) * 100 : 0;
    public string PlanRemaining => Snap.Entitlement is { } e
        ? $"剩余 {Formatting.Bytes(e.RemainingBytes)} / {Formatting.Bytes(e.TotalBytes)}"
        : "";
    public string PlanEstimate => Snap.Metering is { } m && HasPlan
        ? "预估剩余 " + Formatting.Bytes(m.EstimatedRemainingBytes) + (m.Pending ? " · 正在同步用量" : "")
        : "";
    public bool HasPlanEstimate => PlanEstimate.Length > 0;
    public string NoPlanText => Snap.Entitlement?.ReasonMessage is { Length: > 0 } text ? text : "购买或续费后即可连接";
    public string PlanAction => HasPlan ? "续费" : "购买套餐";

    // rate card
    public bool ShowMetering => Snap.Metering is { } m && (Snap.State == "connected" || m.UploadBytes + m.DownloadBytes > 0);
    public bool NoMetering => !ShowMetering;
    public string UpSpeed => Formatting.Speed(Snap.Metering?.UploadBytesPerSecond ?? 0);
    public string DownSpeed => Formatting.Speed(Snap.Metering?.DownloadBytesPerSecond ?? 0);
    public string SessionTotals => Snap.Metering is { } m
        ? $"本次已用 {Formatting.Bytes(m.UploadBytes + m.DownloadBytes)} · 按倍率计 {Formatting.Bytes(Formatting.BilledBytes(m.UploadBytes + m.DownloadBytes, m.RatePermille))}"
        : "";
    /// <summary>The rate history the chart draws (Controls/RateChart: the last 60 samples, one shared scale).</summary>
    public IReadOnlyList<MeterSample> RateHistory => Snap.Metering?.History ?? [];

    // ---- nodes page --------------------------------------------------------------------------

    public IReadOnlyList<NodeRow> Rows => rows;
    public IReadOnlyList<RegionGroup> Groups => NodeList.Group(rows);
    public bool ShowNodesEmpty => rows.Count == 0 && NodesEmptyText.Length > 0;
    private bool Filtered => search.Trim().Length > 0 || filter != LineFilter.All;
    public string NodesEmptyText => NodeList.EmptyText(Snap, Filtered);
    public bool NodesEmptyBuy => ShowNodesEmpty && !HasPlan;
    public bool NodesEmptyClear => ShowNodesEmpty && HasPlan && Snap.Nodes.Count > 0 && Filtered;
    public bool NodesEmptyRefresh => ShowNodesEmpty && HasPlan && Snap.Nodes.Count == 0;
    public string NodesSubtitle => Snap.Nodes.Count == 0 ? "" : $"共 {Snap.Nodes.Count} 条线路";
    public string NodesHint => Snap.State == "connected" ? "已连接。更换线路会先断开当前连接。" : "";

    public string Search
    {
        get => search;
        set { if (search == value) return; search = value; rows = BuildRows(); Raise(string.Empty); }
    }
    public bool HasSearch => search.Length > 0;

    public bool FilterAll { get => filter == LineFilter.All; set { if (value) SetFilter(LineFilter.All); } }
    public bool FilterDedicated { get => filter == LineFilter.Dedicated; set { if (value) SetFilter(LineFilter.Dedicated); } }
    public bool FilterDirect { get => filter == LineFilter.Direct; set { if (value) SetFilter(LineFilter.Direct); } }

    private void SetFilter(LineFilter value)
    {
        if (filter == value) return;
        filter = value;
        rows = BuildRows();
        Raise(string.Empty);
    }

    // ---- settings page -----------------------------------------------------------------------

    public bool ThemeSystem { get => theme == "system"; set { if (value) SetTheme("system"); } }
    public bool ThemeLight { get => theme == "light"; set { if (value) SetTheme("light"); } }
    public bool ThemeDark { get => theme == "dark"; set { if (value) SetTheme("dark"); } }

    public void SetTheme(string value)
    {
        if (theme == value) return;
        theme = value;
        preferences.Theme = value;
        ApplyTheme();
    }

    /// <summary>
    /// "跟随系统" is Avalonia's default variant, which on Linux follows the desktop's colour scheme (xdg-desktop-portal
    /// org.freedesktop.appearance color-scheme) and falls back to light when nothing answers (8.2).
    /// </summary>
    public void ApplyTheme()
    {
        if (Application.Current is { } app)
            app.RequestedThemeVariant = theme switch { "light" => ThemeVariant.Light, "dark" => ThemeVariant.Dark, _ => ThemeVariant.Default };
        Raise(string.Empty);
    }

    /// <summary>The effective scheme changed (the user's choice or the desktop's): the brushes computed here follow.</summary>
    public void ThemeChanged() => Raise(string.Empty);

    public bool TrayNoticeShown
    {
        get => preferences.TrayNoticeShown;
        set => preferences.TrayNoticeShown = value;
    }

    /// <summary>Whether this desktop shows tray icons (a StatusNotifierItem host was found at start, 8.3).</summary>
    public bool TrayAvailable => trayAvailable;

    public string BackgroundNote => trayAvailable
        ? "关闭窗口后，AsterLink 会继续在系统托盘中运行，连接不会中断。点击托盘中的 AsterLink 图标即可重新打开窗口。"
        : IsAttached
            ? "当前桌面没有显示托盘图标的位置，关闭窗口即退出 AsterLink；命令行的登录和连接会保持。"
            : "当前桌面没有显示托盘图标的位置，关闭窗口即退出 AsterLink；如果正在连接，会先请你确认并断开连接。";

    public string AccountInitial => UserEmail.Length > 0 ? UserEmail[..1].ToUpperInvariant() : "A";
    public string AccountPlanSummary
    {
        get
        {
            if (Snap.Entitlement is not { AccountAuthorized: true } e) return "暂无有效套餐";
            var parts = new List<string> { PlanName };
            if (e.SubscriptionExpiresAt is { } at) parts.Add(Formatting.Date(at) + " 到期");
            if (e.TotalBytes > 0) parts.Add("剩余 " + Formatting.Bytes(e.RemainingBytes));
            return string.Join(" · ", parts);
        }
    }
    public string RenewText => HasPlan ? "续费或升级" : "购买套餐";

    /// <summary>"版本 x.y.z" only (D8): no engine, channel or server. Development builds add a neutral marker.</summary>
    public string VersionText => "版本 " + LinuxBuild.Version;
    public bool IsDevelopmentBuild => environment is null || environment.AppEnv == "development";
    public string DevelopmentMarker => IsDevelopmentBuild ? "开发版" : ""; // copy-guard: D8 neutral marker, development builds only

    public string CopyDiagnosticsText => diagnosticsCopied ? "已复制" : "复制诊断信息";

    /// <summary>"Ubuntu 24.04.1 LTS": the distribution's own name (/etc/os-release), what support needs.</summary>
    public static string OsVersion => LinuxSystem.Describe();

    private async Task CopyDiagnosticsAsync()
    {
        var text = DiagnosticsReport.Build(LinuxBuild.Version, OsVersion, IsSignedIn ? ConnStatus : "未登录", Snap, DateTimeOffset.Now);
        if (await CopyText(text))
        {
            diagnosticsCopied = true;
            copiedReset?.Cancel();
            var reset = copiedReset = new CancellationTokenSource();
            Raise(string.Empty);
            try { await Task.Delay(TimeSpan.FromSeconds(2), reset.Token); }
            catch (OperationCanceledException) { return; }
            diagnosticsCopied = false;
        }
        else localMessage = "无法使用剪贴板，请稍后重试";
        Raise(string.Empty);
    }

    private async Task Open(Uri? url)
    {
        if (url is null || url.Scheme is not ("https" or "http")) return;
        if (!await Launch(url))
        {
            localMessage = "无法打开浏览器，请手动访问 " + url.GetLeftPart(UriPartial.Authority);
            Raise(string.Empty);
        }
    }

    // ---- tray support ------------------------------------------------------------------------

    public string State => Snap.State;
    public bool IsLive => IsSignedIn && (Snap.State is "connected" or "connecting" or "preparing" || Activity == SessionActivity.Connecting);

    /// <summary>For the design preview: the daemon card in a given state.</summary>
    internal void PreviewDaemonState(DaemonProbe result) => Daemon.ApplyPreview(result);

    /// <summary>Closing ends a connection this window holds (asks first); an attached command-line session goes on.</summary>
    public bool ClosingDisconnects => IsLive && !IsAttached;

    /// <summary>For the design preview: the keyring and the tray as a given desktop has them.</summary>
    internal void PreviewDesktop(VaultStatus keyring, bool tray)
    {
        vault = keyring;
        trayAvailable = tray;
        Raise(string.Empty);
    }

    public string TrayText => "AsterLink · " + TrayStatus;

    /// <summary>The first, disabled line of the tray menu: "已连接 · 东京专线 01", "未连接" or "未登录".</summary>
    public string TrayStatus => !IsSignedIn ? (IsStarting ? "正在启动…" : "未登录")
        : Snap.State == "connected" && SelectedNode is { } node ? ConnStatus + " · " + node.Name
        : ConnStatus;

    /// <summary>idle, live or error: which tray picture fits the state.</summary>
    public string TrayVisual => !IsSignedIn ? "idle" : ToneOf() == Tone.Bad ? "error" : Snap.State == "connected" ? "live" : "idle";

    // ---- plumbing ----------------------------------------------------------------------------

    private static IBrush ToneBrush(Tone tone) => Resource(tone switch
    {
        Tone.Good => "BrandBrush",
        Tone.Bad => "DangerTextBrush",
        Tone.Busy => "WarnTextBrush",
        _ => "TextTertiaryBrush",
    });

    internal static IBrush Resource(string key) =>
        Application.Current is { } app && app.TryGetResource(key, app.ActualThemeVariant, out var value) && value is IBrush brush ? brush : Brushes.Transparent;

    internal void ReportFailure(Exception error)
    {
        // Never show the exception: it can carry internals (and, in theory, a secret). One plain sentence.
        _ = error;
        localMessage = "操作失败，请重试";
        Raise(string.Empty);
    }

    private void Raise([CallerMemberName] string? name = null) => PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));
}

/// <summary>A command whose enabled state is refreshed by its owner after every session change.</summary>
public sealed class Relay(Func<object?, Task> execute, Func<object?, bool> canExecute) : ICommand
{
    public event EventHandler? CanExecuteChanged;
    public bool CanExecute(object? parameter) => canExecute(parameter);
    public async void Execute(object? parameter) => await execute(parameter);
    public void Raise() => CanExecuteChanged?.Invoke(this, EventArgs.Empty);
}
