using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Shared.Env;
using Avalonia;
using Avalonia.Controls;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Markup.Xaml;
using Avalonia.Threading;

namespace AsterLink.Linux.App;

public partial class App : Application
{
    private AppViewModel? model;
    private MainWindow? window;
    private TrayController? tray;
    private IClassicDesktopStyleApplicationLifetime? desktop;
    private bool exiting;
    private readonly List<IDisposable> resources = [];
    private DispatcherTimer? updateWatch;
    private bool updateNotified;

    /// <summary>The one-window lock this process holds (null in the CI modes or without a runtime directory, 8.4).</summary>
    internal static SingleInstance? Instance { get; set; }

    /// <summary>A later start asked this window to come forward (called on a worker thread).</summary>
    internal static void ShowFromAnotherStart() =>
        Dispatcher.UIThread.Post(() => (Current as App)?.ShowWindow());

    public override void Initialize() => AvaloniaXamlLoader.Load(this);

    public override void OnFrameworkInitializationCompleted()
    {
        base.OnFrameworkInitializationCompleted();
        // The preview drives its own windows (Program.RunPreview); only the desktop lifetime opens the real one.
        if (ApplicationLifetime is not IClassicDesktopStyleApplicationLifetime lifetime) return;
        desktop = lifetime;
        var args = lifetime.Args ?? [];
        var selfTest = Options.Value(args, "--self-test");

        model = new AppViewModel(Compose());
        model.ApplyTheme();
        ActualThemeVariantChanged += (_, _) => model.ThemeChanged();
        window = new MainWindow(model);
        lifetime.MainWindow = window;

        if (selfTest is not null)
        {
            window.Opened += async (_, _) => await FinishSelfTestAsync(selfTest);
            window.Show();
            return;
        }

        model.ExitRequested += () => _ = ExitAsync();
        model.Daemon.Replaced = () => SelfImage.Current.Replaced;
        model.Daemon.Reopen = () => ExitAsync(reopen: true);
        model.StateChanged += UpdateTray;
        model.PropertyChanged += (_, _) => UpdateTray();
        window.Closing += OnWindowClosing;
        window.Activated += (_, _) => _ = model.SyncAsync(force: false);
        window.Opened += async (_, _) =>
        {
            try { await model.StartAsync(); }
            catch (Exception error) { model.ReportFailure(error); }
            if (model.TrayAvailable)
            {
                tray = new TrayController(this, ShowWindow, ToggleConnection, () => _ = ExitAsync());
                UpdateTray();
            }
            if (await SleepSignals.WatchAsync(OnSleep) is { } watch) resources.Add(watch);
        };
        WatchForUpdate();
        HandleTermination();
        window.Show();
    }

    /// <summary>
    /// The end of the desktop session (logind sends SIGTERM, a terminal SIGHUP or SIGINT): the same orderly exit as "退出",
    /// so a held session is settled by this window before the daemon sees the connection close (it would settle it anyway, 8.4).
    /// </summary>
    private void HandleTermination()
    {
        foreach (var signal in new[] { PosixSignal.SIGTERM, PosixSignal.SIGHUP, PosixSignal.SIGINT })
        {
            resources.Add(PosixSignalRegistration.Create(signal, context =>
            {
                context.Cancel = true;
                Dispatcher.UIThread.Post(() => _ = ExitAsync());
            }));
        }
    }

    /// <summary>The machine woke up: read the session at once (the daemon disconnected it before sleeping, 5.10).</summary>
    private void OnSleep(bool sleeping)
    {
        if (!sleeping) Dispatcher.UIThread.Post(() => _ = model?.SyncAsync(force: true));
    }

    /// <summary>
    /// A newer package replaces the program while this window runs (L7-05): the window says so and offers to reopen; when it
    /// is hidden in the tray, one notification says it.
    /// </summary>
    private void WatchForUpdate()
    {
        updateWatch = new DispatcherTimer { Interval = TimeSpan.FromSeconds(2) };
        updateWatch.Tick += (_, _) =>
        {
            if (model is null || exiting || !SelfImage.Current.Replaced) return;
            model.NoteUpdate();
            if (updateNotified) return;
            updateNotified = true;
            updateWatch.Stop();
            if (window is { IsVisible: false })
                _ = DesktopNotifications.SendAsync("AsterLink 已更新", "请重新打开 AsterLink 以使用新版本。");
        };
        updateWatch.Start();
    }

    /// <summary>The real parts: the build's own parameters, asterlinkd, the Secret Service, the per-user preferences.</summary>
    internal static AppParts Compose()
    {
        var preferences = DesktopPaths.OpenPreferences();
        var version = LinuxBuild.Version;
        ClientEnvironment environment;
        try { environment = LinuxBuild.LoadEnvironment(); }
        catch (ClientEnvironmentException)
        {
            var broken = new DaemonPanel(() => Task.FromResult(new DaemonProbe(DaemonHealth.Broken)));
            return new AppParts(null, null, preferences, broken, () => Task.FromResult(VaultStatus.Missing), () => Task.FromResult(false),
                "应用安装不完整，请从官网重新下载安装。");
        }
        var facts = ClientEnvironmentFacts.From(environment);
        var endpoint = DaemonEndpoint.Packaged(facts.ApiBase, facts.Channel);
        var transport = new DaemonTransport(endpoint, version);
        var client = new CoreClient(transport, facts.ApiBase.AbsoluteUri.TrimEnd('/'), facts.Channel, version);
        var keyring = VaultStatus.Missing;
        var credentials = new KeyringGate(new SecretServiceStore(), () => keyring.Available);
        var session = new SessionController(client, facts, credentials, preferences, new DaemonDeviceIdentity(transport), texts: LinuxTexts.Session);
        return new AppParts(session, environment, preferences, new DaemonPanel(DaemonPanel.Real(endpoint, version)),
            async () => keyring = await SecretServiceStore.ProbeAsync(),
            () => TrayHost.IsAvailableAsync(TimeSpan.FromSeconds(2)));
    }

    // ---- window and tray -------------------------------------------------------------------------------------------

    internal void ShowWindow()
    {
        if (window is null) return;
        window.Show();
        if (window.WindowState == WindowState.Minimized) window.WindowState = WindowState.Normal;
        window.Activate();
    }

    /// <summary>
    /// With a tray host, closing only hides the window (the session and the connection go on) and the first time a
    /// notification says where it went. Without one, closing quits: after one confirmation when a connection is up or being
    /// made, so there is never a running app nobody can find again (handoff_linux.md 8.3).
    /// </summary>
    private void OnWindowClosing(object? sender, WindowClosingEventArgs e)
    {
        if (exiting || model is null) return;
        e.Cancel = true;
        if (tray is not null)
        {
            window!.Hide();
            if (!model.TrayNoticeShown)
            {
                model.TrayNoticeShown = true;
                _ = DesktopNotifications.SendAsync("AsterLink 已在后台运行", "点击系统托盘中的 AsterLink 图标即可重新打开窗口。");
            }
            return;
        }
        _ = CloseWithoutTrayAsync();
    }

    private async Task CloseWithoutTrayAsync()
    {
        if (model is { ClosingDisconnects: true } && !await model.Confirm("退出将断开连接。确定退出 AsterLink 吗？", "退出")) return;
        await ExitAsync();
    }

    private void ToggleConnection()
    {
        if (model is null) return;
        var command = model.State == "connected" ? model.DisconnectCommand : model.ConnectCommand;
        if (command.CanExecute(null)) command.Execute(null);
    }

    private void UpdateTray()
    {
        if (model is null || tray is null) return;
        var connected = model.State == "connected";
        tray.Update(model.TrayText, model.TrayStatus, model.TrayVisual, model.IsSignedIn,
            connected ? model.DisconnectCommand.CanExecute(null) : model.ConnectCommand.CanExecute(null), connected);
    }

    /// <summary>
    /// "退出": disconnect, settle the last usage (bounded), end the session this window held, then leave. A command-line
    /// session this window only showed is left as it is. With <paramref name="reopen"/> (after an update) the newly installed
    /// program is started once this window has let go of its session and of the one-window lock.
    /// </summary>
    private async Task ExitAsync(bool reopen = false)
    {
        if (exiting) return;
        exiting = true;
        updateWatch?.Stop();
        if (window is not null && model is { ClosingDisconnects: true }) ShowWindow(); // show why it takes a moment
        try { await model!.ShutdownAsync(); }
        catch (Exception) { /* the daemon ends the session when this connection closes */ }
        Instance?.Dispose();
        Instance = null;
        if (reopen && SelfImage.Current.Path is { } program)
        {
            try { Process.Start(new ProcessStartInfo(program) { UseShellExecute = false })?.Dispose(); }
            catch (Exception error) when (error is System.ComponentModel.Win32Exception or InvalidOperationException) { /* the menu entry still works */ }
        }
        foreach (var resource in resources) resource.Dispose();
        tray?.Dispose();
        window?.Close();
        desktop?.Shutdown(0);
    }

    // ---- CI mode -------------------------------------------------------------------------------------------------------

    /// <summary>
    /// The window really opened: report what was observed (size, scale, scheme, desktop facilities, and with --glyph-text
    /// which characters no installed font draws), then exit.
    /// </summary>
    private async Task FinishSelfTestAsync(string path)
    {
        await Task.Delay(500);
        await model!.StartAsync();
        await Dispatcher.UIThread.InvokeAsync(() => { }, DispatcherPriority.Background);
        var args = desktop?.Args ?? [];
        var glyphs = Options.Value(args, "--glyph-text") is { } textFile ? GlyphCheck.Run(this, textFile) : null;
        if (Options.Value(args, "--hold") is { } hold && int.TryParse(hold, out var seconds)) await Task.Delay(TimeSpan.FromSeconds(Math.Clamp(seconds, 0, 60)));
        var report = new
        {
            scaling = window!.RenderScaling,
            desktop_scaling = window.DesktopScaling,
            glyphs,
            lang = Environment.GetEnvironmentVariable("LANG") ?? "",
            rendered = window!.IsVisible && window.Bounds.Width > 0,
            width = Math.Round(window.Bounds.Width),
            height = Math.Round(window.Bounds.Height),
            theme = ActualThemeVariant.ToString().ToLowerInvariant(),
            tray_available = model.TrayAvailable,
            keyring_available = model.KeyringAvailable,
            remember_enabled = model.RememberEnabled,
            remember_unavailable = model.RememberUnavailableText,
            daemon = model.Daemon.Health.ToString(),
            version = LinuxBuild.Version,
            // Where the scale came from: the screens the windowing layer sees ("Default" alone means it could not use RandR
            // and every scale is 1) and where the window sits.
            screens = (window.Screens?.All ?? []).Select(s => new { name = s.DisplayName, scaling = s.Scaling, bounds = s.Bounds.ToString() }).ToArray(),
            position = window.Position.ToString(),
        };
        try { await File.WriteAllTextAsync(path, JsonSerializer.Serialize(report)); }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
        exiting = true;
        await model.ShutdownAsync();
        desktop?.Shutdown(report.rendered ? 0 : 1);
    }
}
