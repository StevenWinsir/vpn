using AsterLink.Linux.App;
using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Shared.Ipc;
using AsterLink.Tests;

namespace AsterLink.Linux.Tests;

/// <summary>The ported view model with a scripted daemon: the Linux-only decisions (keyring, tray, the daemon's states, another front end's session).</summary>
public sealed class ViewModelTests
{
    private sealed class Rig
    {
        public Harness Harness { get; }
        public AppViewModel Model { get; }
        public List<string> Asked { get; } = [];
        public bool Answer { get; set; }
        public DaemonProbe Probe { get; set; }

        public Rig(DaemonProbe? daemon = null, bool keyring = true, bool tray = true, string? rememberedEmail = null)
        {
            Harness = new Harness(rememberedEmail);
            Probe = daemon ?? new DaemonProbe(DaemonHealth.Ready, Hello());
            var parts = new AppParts(Harness.Session, null, Harness.Preferences, new DaemonPanel(() => Task.FromResult(Probe)),
                () => Task.FromResult(keyring ? VaultStatus.Ready : VaultStatus.Missing), () => Task.FromResult(tray));
            Model = new AppViewModel(parts)
            {
                Confirm = (text, _) => { Asked.Add(text); return Task.FromResult(Answer); },
            };
        }
    }

    private static DaemonHello Hello(string mode = "none", uint? owner = null) => new()
    {
        Component = "asterlinkd", DeviceId = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", SessionMode = mode, OwnerUid = owner, CallerUid = 1000, CallerClient = "gui",
    };

    [Fact]
    public async Task Without_a_keyring_remember_is_off_says_why_and_is_never_sent()
    {
        var rig = new Rig(keyring: false);
        rig.Harness.Script(Replies.Plan());
        await rig.Model.StartAsync();
        Assert.False(rig.Model.RememberEnabled);
        Assert.Equal(LinuxTexts.VaultUnavailable, rig.Model.RememberUnavailableText);

        rig.Model.RememberPassword = true; // a stale binding cannot turn it on
        Assert.False(rig.Model.RememberPassword);
        rig.Model.Email = "user@example.com";
        await rig.Model.SignInAsync("secret-pw");
        Assert.True(rig.Model.IsSignedIn);
        Assert.Empty(rig.Harness.Credentials.Items);
        Assert.Null(rig.Harness.Preferences.RememberedEmail);
    }

    [Fact]
    public async Task With_a_keyring_remember_works_as_on_windows()
    {
        var rig = new Rig();
        rig.Harness.Script(Replies.Plan());
        await rig.Model.StartAsync();
        Assert.True(rig.Model.RememberEnabled);
        Assert.Equal("", rig.Model.RememberUnavailableText);
        rig.Model.Email = "user@example.com";
        rig.Model.RememberPassword = true;
        await rig.Model.SignInAsync("secret-pw");
        Assert.Equal("secret-pw", rig.Harness.Credentials.Items[rig.Harness.Key("user@example.com")]);
    }

    [Fact]
    public async Task A_command_line_session_of_the_same_user_is_shown_as_it_is_and_outlives_the_window()
    {
        var rig = new Rig(new DaemonProbe(DaemonHealth.Ready, Hello("resident", 1000)), rememberedEmail: "user@example.com");
        rig.Harness.Credentials.Items[rig.Harness.Key("user@example.com")] = "saved";
        rig.Harness.Script(Replies.Plan(state: "connected", selected: Replies.NodeA, configReady: true));
        await rig.Model.StartAsync();
        Assert.True(rig.Model.IsSignedIn);
        Assert.True(rig.Model.IsAttached);
        Assert.Contains("由命令行登录", rig.Model.AttachedText);
        Assert.Empty(rig.Harness.Transport.Commands(IpcCommands.Login));
        Assert.False(rig.Model.ClosingDisconnects);

        await rig.Model.ShutdownAsync();
        Assert.Empty(rig.Harness.Transport.Commands(IpcCommands.Disconnect));
        Assert.Empty(rig.Harness.Transport.Commands(IpcCommands.Logout));
    }

    [Fact]
    public async Task Without_a_tray_the_note_says_the_command_line_session_stays()
    {
        var rig = new Rig(new DaemonProbe(DaemonHealth.Ready, Hello("resident", 1000)), tray: false);
        rig.Harness.Script(Replies.Plan(state: "connected", selected: Replies.NodeA, configReady: true));
        await rig.Model.StartAsync();
        Assert.True(rig.Model.IsAttached);
        Assert.Contains("命令行的登录和连接会保持", rig.Model.BackgroundNote);
    }

    [Fact]
    public async Task A_session_another_window_of_the_same_user_holds_is_never_replaced_silently()
    {
        var rig = new Rig(new DaemonProbe(DaemonHealth.Ready, Hello("held", 1000)), rememberedEmail: "user@example.com");
        rig.Harness.Credentials.Items[rig.Harness.Key("user@example.com")] = "saved";
        rig.Harness.Script(Replies.Plan());
        await rig.Model.StartAsync();
        Assert.False(rig.Model.IsSignedIn);
        Assert.Empty(rig.Harness.Transport.Commands(IpcCommands.Login));
        Assert.Contains("另一个窗口", rig.Model.ExistingSessionText);
        Assert.True(rig.Model.LoginEnabled);
    }

    [Fact]
    public async Task A_signed_out_window_shows_the_command_lines_session_once_it_exists()
    {
        var rig = new Rig();
        rig.Harness.Script(Replies.Plan(), (command, _, _) => Replies.Snapshot(Replies.SignedOut()));
        await rig.Model.StartAsync();
        Assert.False(rig.Model.IsSignedIn);

        rig.Probe = new DaemonProbe(DaemonHealth.Ready, Hello("resident", 1000));
        rig.Harness.Script(Replies.Plan(state: "connected", selected: Replies.NodeA, configReady: true));
        await rig.Model.SyncAsync(force: true);
        Assert.True(rig.Model.IsAttached);
        Assert.Empty(rig.Harness.Transport.Commands(IpcCommands.Login));
    }

    [Fact]
    public async Task An_installed_update_asks_to_reopen_on_every_page()
    {
        var rig = new Rig();
        rig.Harness.Script(Replies.Plan());
        await rig.Model.StartAsync();
        rig.Model.Email = "user@example.com";
        await rig.Model.SignInAsync("pw");
        var reopened = 0;
        rig.Model.Daemon.Reopen = () => { reopened++; return Task.CompletedTask; };
        Assert.Equal("", rig.Model.UpdateNotice);

        rig.Model.NoteUpdate();
        Assert.Contains("已更新", rig.Model.UpdateNotice);
        Assert.Equal("重新打开", rig.Model.UpdateAction);
        Assert.Equal(DaemonHealth.NeedsReopen, rig.Model.Daemon.Health);
        Assert.Equal("重新打开", rig.Model.Daemon.ActionLabel);
        await rig.Model.Daemon.RefreshAsync(); // the daemon answering normally does not hide it
        Assert.Equal(DaemonHealth.NeedsReopen, rig.Model.Daemon.Health);
        rig.Model.ReopenCommand.Execute(null);
        await Task.Delay(20);
        Assert.Equal(1, reopened);
    }

    [Fact]
    public async Task A_replaced_program_is_seen_before_the_daemon_is_asked()
    {
        var rig = new Rig();
        rig.Model.Daemon.Replaced = () => true;
        await rig.Model.StartAsync();
        Assert.Equal(DaemonHealth.NeedsReopen, rig.Model.Daemon.Health);
        Assert.True(rig.Model.ShowServiceCard);
        Assert.Contains("新版本", rig.Model.Daemon.Message);
        Assert.Equal(0, rig.Harness.Transport.Starts);
    }

    [Fact]
    public async Task Another_users_session_blocks_the_login_with_a_reason()
    {
        var rig = new Rig(DaemonProbe.FromHello(Hello("held", 1001)));
        await rig.Model.StartAsync();
        Assert.Equal(DaemonHealth.OtherUser, rig.Model.Daemon.Health);
        Assert.False(rig.Model.LoginEnabled);
        Assert.True(rig.Model.ShowServiceCard);
        Assert.Contains("另一位用户", rig.Model.Daemon.State);
        Assert.Equal(0, rig.Harness.Transport.Starts);
    }

    [Fact]
    public async Task A_stopped_daemon_shows_the_command_and_copies_it()
    {
        var rig = new Rig(new DaemonProbe(DaemonHealth.NotRunning));
        string? copied = null;
        rig.Model.Daemon.CopyText = text => { copied = text; return Task.FromResult(true); };
        await rig.Model.StartAsync();
        Assert.True(rig.Model.ShowServiceCard);
        Assert.False(rig.Model.LoginEnabled);
        Assert.Equal(DaemonPanel.StartCommandLine, rig.Model.Daemon.CommandLine);
        rig.Model.Daemon.ActionCommand.Execute(null);
        await Task.Delay(50);
        Assert.Equal("sudo systemctl start asterlinkd", copied);
        Assert.Equal("已复制命令", rig.Model.Daemon.Detail);
    }

    [Fact]
    public async Task The_daemon_coming_up_resumes_start_up_by_itself()
    {
        var current = new DaemonProbe(DaemonHealth.NotRunning);
        var harness = new Harness();
        harness.Script(Replies.Plan());
        var panel = new DaemonPanel(() => Task.FromResult(current));
        var model = new AppViewModel(new AppParts(harness.Session, null, harness.Preferences, panel,
            () => Task.FromResult(VaultStatus.Ready), () => Task.FromResult(true)));
        await model.StartAsync();
        Assert.Equal(AppPhase.SignedOut, harness.Session.Phase);
        Assert.Equal(0, harness.Transport.Starts);
        current = new DaemonProbe(DaemonHealth.Ready, Hello());
        await panel.RefreshAsync();
        await Task.Delay(50);
        Assert.True(model.LoginEnabled);
        Assert.Equal(1, harness.Transport.Starts);
    }

    [Fact]
    public async Task The_background_note_and_the_tray_picture_follow_the_desktop()
    {
        var withTray = new Rig(tray: true);
        await withTray.Model.StartAsync();
        Assert.True(withTray.Model.TrayAvailable);
        Assert.Contains("系统托盘", withTray.Model.BackgroundNote);
        Assert.Equal("idle", withTray.Model.TrayVisual);
        Assert.Equal("未登录", withTray.Model.TrayStatus);

        var noTray = new Rig(tray: false);
        await noTray.Model.StartAsync();
        Assert.False(noTray.Model.TrayAvailable);
        Assert.Contains("关闭窗口即退出", noTray.Model.BackgroundNote);
    }

    [Fact]
    public async Task Changing_line_while_connected_asks_first_and_a_no_changes_nothing()
    {
        var rig = new Rig();
        rig.Harness.Script(Replies.Plan(state: "connected", selected: Replies.NodeA, configReady: true));
        await rig.Model.StartAsync();
        rig.Model.Email = "user@example.com";
        await rig.Model.SignInAsync("pw");
        Assert.Equal("live", rig.Model.TrayVisual);
        Assert.StartsWith("已连接 · ", rig.Model.TrayStatus);

        rig.Model.SelectCommand.Execute(Replies.NodeB);
        await Task.Delay(50);
        Assert.Single(rig.Asked);
        Assert.Contains("会断开当前连接", rig.Asked[0]);
        Assert.Empty(rig.Harness.Transport.Commands(IpcCommands.Disconnect));
        Assert.Empty(rig.Harness.Transport.Commands(IpcCommands.SelectNode));
    }

    [Fact]
    public async Task Sign_out_asks_first()
    {
        var rig = new Rig();
        rig.Harness.Script(Replies.Plan());
        await rig.Model.StartAsync();
        rig.Model.Email = "user@example.com";
        await rig.Model.SignInAsync("pw");
        rig.Model.SignOutCommand.Execute(null);
        await Task.Delay(50);
        Assert.Single(rig.Asked);
        Assert.True(rig.Model.IsSignedIn);
        rig.Answer = true;
        rig.Model.SignOutCommand.Execute(null);
        await Task.Delay(50);
        Assert.False(rig.Model.IsSignedIn);
    }

    [Fact]
    public void Version_is_the_linux_build_number_and_nothing_else()
    {
        var rig = new Rig();
        Assert.Matches(@"^版本 \d+\.\d+\.\d+$", rig.Model.VersionText);
        Assert.Equal(File.ReadAllText(Path.Combine(RepoRoot(), "apps", "linux", "VERSION")).Trim(), LinuxBuild.Version);
    }

    internal static string RepoRoot()
    {
        var directory = new DirectoryInfo(AppContext.BaseDirectory);
        while (directory is not null && !File.Exists(Path.Combine(directory.FullName, "apps", "linux", "VERSION"))) directory = directory.Parent;
        return directory?.FullName ?? throw new InvalidOperationException("repository root not found");
    }
}
