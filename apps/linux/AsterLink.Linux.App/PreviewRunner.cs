using System.Text.Json;
using System.Text.Json.Nodes;
using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Shared.Ipc;
using AsterLink.Shared.Snapshot;
using Avalonia;
using Avalonia.Automation;
using Avalonia.Controls;
using Avalonia.Layout;
using Avalonia.Media;
using Avalonia.Media.Imaging;
using Avalonia.Media.TextFormatting;
using Avalonia.Styling;
using Avalonia.Threading;
using Avalonia.VisualTree;

namespace AsterLink.Linux.App;

/// <summary>
/// <c>AsterLink --preview &lt;dir&gt;</c>: renders every page in the states the handoff asks to see (the scenarios of the Windows
/// and macOS previews, plus the Linux-only desktop situations: no keyring, no tray, the daemon's own refusals) to PNG, light
/// and dark, the wide ones also at 200 %, using a scripted daemon. Writes texts.json with every visible string of each screen
/// for the runtime copy guard (scripts/test-native-linux.py --suite gui) and index.json. It never touches asterlinkd, the
/// keyring or the network, and the demo data is made up.
/// </summary>
public static class PreviewRunner
{
    private sealed class ScriptedTransport : ICoreTransport
    {
        public CoreSnapshot Current { get; set; } = new() { State = "signed_out" };

        public Task StartAsync(CancellationToken cancellationToken = default) => Task.CompletedTask;
        public Task StopAsync() => Task.CompletedTask;

        public Task<IpcResponse> SendAsync(string command, ulong generation, JsonElement? payload, CancellationToken cancellationToken = default)
        {
            var node = JsonSerializer.SerializeToNode(Current, SnapshotJson.Options)!.AsObject();
            node["action_error"] = null;
            return Task.FromResult(new IpcResponse { RequestId = "p", ProtocolVersion = IpcProtocol.Version, Ok = true, Result = JsonSerializer.SerializeToElement(node) });
        }
    }

    private sealed class MemoryPreferences(string theme) : ILoginPreferences
    {
        public string? RememberedEmail { get; set; }
        public string Theme { get; set; } = theme;
        public bool TrayNoticeShown { get; set; } = true;
    }

    private sealed class NoVault : ICredentialStore
    {
        public void Save(string account, string password) { }
        public string? Read(string account) => null;
        public void Delete(string account) { }
    }

    private sealed class DemoDevice : IDeviceIdentity
    {
        public string DeviceId() => DemoDeviceId;
    }

    private const string DemoDeviceId = "00000000-0000-4000-8000-000000000000";
    private const string NodeTokyo = "11111111-1111-4111-8111-111111111111";
    private const string NodeSingapore = "22222222-2222-4222-8222-222222222222";
    private const string NodeHongKong = "33333333-3333-4333-8333-333333333333";
    private const string NodeLosAngeles = "44444444-4444-4444-8444-444444444444";

    /// <summary>One screen to draw: a page in a state, on a desktop with or without a keyring and a tray.</summary>
    private sealed record Scene(string Name, Func<CoreSnapshot?> Snapshot, AppPage Page = AppPage.Connect, double Width = 1000, double Height = 680,
        Action<AppViewModel>? Tweak = null, bool Wide = false, bool ScrollToEnd = false, DaemonProbe? Daemon = null, bool Keyring = true, bool Tray = true,
        bool Attach = false);

    private static DaemonHello Hello(string mode = "none", uint? owner = null) => new()
    {
        Component = "asterlinkd", DaemonVersion = "0.0.0", ProtocolVersion = IpcProtocol.Version, Channel = "release",
        ApiBase = "https://demo.example.test/api/v1/client", DeviceId = DemoDeviceId, SessionMode = mode, OwnerUid = owner, CallerUid = 1000, CallerClient = "gui",
    };

    private static DaemonProbe Ready => new(DaemonHealth.Ready, Hello());

    /// <summary>The scenarios (aligned with the Windows and macOS previews), each drawn light and dark.</summary>
    private static IReadOnlyList<Scene> Scenes() =>
    [
        new("01-login", () => null, Wide: true),
        new("02-login-service-install", () => null, Daemon: new DaemonProbe(DaemonHealth.NotInstalled)),
        new("03-login-service-permission", () => null, Daemon: new DaemonProbe(DaemonHealth.NoPermission)),
        new("04-login-service-start", () => null, Daemon: new DaemonProbe(DaemonHealth.NotRunning)),
        new("05-login-minimum-size", () => null, Width: 820, Height: 560),
        new("06-login-no-keyring", () => null, Keyring: false),
        new("07-login-other-user", () => null, Daemon: DaemonProbe.FromHello(Hello("resident", 1001))),
        new("08-login-command-line-session", () => null, Daemon: new DaemonProbe(DaemonHealth.Ready, Hello("resident", 1000))),
        // A newer package was installed while the window was open (L7-05).
        new("09-login-updated", () => null, Tweak: Updated),

        new("10-connect-ready", () => Demo("ready", selected: NodeTokyo, configReady: true)),
        new("11-connect-no-line-selected", () => Demo("ready")),
        new("12-connect-connected", () => Demo("connected", selected: NodeTokyo, configReady: true, metering: true), Wide: true),
        new("13-connect-connecting", () => Demo("connecting", selected: NodeSingapore, configReady: true)),
        new("14-connect-admin-no-plan", () => Demo("blocked", authorized: false, role: "admin", reason: "paid_vip_required")),
        new("15-connect-expired", () => Demo("blocked", authorized: false, reason: "subscription_expired")),
        new("16-connect-quota-exhausted", () => Demo("blocked", authorized: false, reason: "quota_exhausted", remaining: 0)),
        new("17-connect-error", () => Demo("error", selected: NodeTokyo, configReady: true, error: ("tunnel_failed", "连接失败，请更换线路或稍后重试，或联系客服"))),
        new("18-connect-minimum-size", () => Demo("connected", selected: NodeLosAngeles, configReady: true, metering: true), Width: 820, Height: 560),
        // The command line signed this user in and connected; the window shows that session (8.4).
        new("19-connect-command-line-session", () => Demo("connected", selected: NodeTokyo, configReady: true, metering: true),
            Daemon: new DaemonProbe(DaemonHealth.Ready, Hello("resident", 1000)), Attach: true),

        new("20-lines", () => Demo("ready", selected: NodeHongKong, configReady: true), AppPage.Nodes, Wide: true),
        new("21-lines-empty-no-plan", () => Demo("blocked", authorized: false, nodes: false, reason: "paid_vip_required"), AppPage.Nodes),
        new("22-lines-empty-none", () => Demo("ready", nodes: false), AppPage.Nodes),
        new("23-lines-search-no-match", () => Demo("ready"), AppPage.Nodes, Tweak: m => m.Search = "不存在"),
        new("24-lines-connected", () => Demo("connected", selected: NodeTokyo, configReady: true, metering: true), AppPage.Nodes),
        new("25-lines-minimum-size", () => Demo("ready", selected: NodeLosAngeles, configReady: true), AppPage.Nodes, Width: 820, Height: 560),

        // The account page is taller than the window: drawn at the top and scrolled to the end.
        new("30-account", () => Demo("ready", selected: NodeTokyo, configReady: true), AppPage.Settings, Wide: true),
        new("31-account-admin-no-plan", () => Demo("blocked", authorized: false, role: "admin", reason: "paid_vip_required"), AppPage.Settings),
        new("32-account-service-problem", () => Demo("ready", selected: NodeTokyo, configReady: true), AppPage.Settings,
            Tweak: m => m.PreviewDaemonState(new DaemonProbe(DaemonHealth.Broken)), ScrollToEnd: true),
        new("33-account-lower", () => Demo("ready", selected: NodeTokyo, configReady: true), AppPage.Settings, ScrollToEnd: true),
        new("34-account-no-tray", () => Demo("ready", selected: NodeTokyo, configReady: true), AppPage.Settings, ScrollToEnd: true, Tray: false),
        new("35-account-command-line-no-tray", () => Demo("connected", selected: NodeTokyo, configReady: true, metering: true), AppPage.Settings,
            ScrollToEnd: true, Tray: false, Daemon: new DaemonProbe(DaemonHealth.Ready, Hello("resident", 1000)), Attach: true),
        new("36-connect-updated", () => Demo("ready", selected: NodeTokyo, configReady: true), Tweak: Updated),
    ];

    private static void Updated(AppViewModel model)
    {
        model.Daemon.Reopen = () => Task.CompletedTask;
        model.NoteUpdate();
    }

    public static async Task<int> RunAsync(string directory)
    {
        Directory.CreateDirectory(directory);
        var written = new List<object>();
        var texts = new SortedDictionary<string, List<string>>(StringComparer.Ordinal);
        var clipped = new List<object>();
        var environment = Shared.Env.ClientEnvironment.Parse(
            "APP_ENV=release\nAPI_BASE_URL=https://demo.example.test/api/v1/client\nWEBSITE_BASE_URL=https://site.example.test\n");

        async Task<AppViewModel> Prepare(string theme, Scene scene)
        {
            var transport = new ScriptedTransport();
            var facts = ClientEnvironmentFacts.From(environment);
            var client = new CoreClient(transport, facts.ApiBase.AbsoluteUri.TrimEnd('/'), facts.Channel, "0.0.0");
            var preferences = new MemoryPreferences(theme);
            var session = new SessionController(client, facts, new NoVault(), preferences, new DemoDevice(), TimeSpan.FromHours(1), TimeSpan.FromHours(1),
                LinuxTexts.Session);
            var probe = scene.Daemon ?? Ready;
            var parts = new AppParts(session, environment, preferences, new DaemonPanel(() => Task.FromResult(probe)),
                () => Task.FromResult(scene.Keyring ? VaultStatus.Ready : VaultStatus.Missing), () => Task.FromResult(scene.Tray));
            var model = new AppViewModel(parts);
            model.ApplyTheme();
            if (scene.Attach) transport.Current = scene.Snapshot() ?? transport.Current;
            await model.StartAsync();
            if (!scene.Attach && scene.Snapshot() is { } signedIn)
            {
                transport.Current = signedIn;
                await session.SignInAsync("demo@example.com", "preview-only", remember: false);
            }
            scene.Tweak?.Invoke(model);
            return model;
        }

        async Task Render(string name, string theme, Scene scene, double scale)
        {
            var model = await Prepare(theme, scene);
            model.PreviewPage(scene.Page);
            var window = new MainWindow(model) { Width = scene.Width, Height = scene.Height, MinWidth = 0, MinHeight = 0 };
            window.Show();
            Settle();
            if (scene.ScrollToEnd)
            {
                window.PageScrollViewer.ScrollToEnd();
                Settle();
            }
            var content = (Control)window.Content!;
            var size = new PixelSize((int)Math.Ceiling(scene.Width * scale), (int)Math.Ceiling(scene.Height * scale));
            using (var bitmap = new RenderTargetBitmap(size, new Vector(96 * scale, 96 * scale)))
            {
                bitmap.Render(window);
                bitmap.Save(Path.Combine(directory, name + ".png"), new PngBitmapEncoderOptions());
            }
            written.Add(new { scenario = name, file = name + ".png", width = scene.Width, height = scene.Height, scale, theme });
            texts[name] = VisibleTexts(content, name, clipped);
            window.Close();
            Settle();
            await Task.Yield();
        }

        foreach (var scene in Scenes())
        {
            await Render(scene.Name, "light", scene, 1);
            await Render(scene.Name + "-dark", "dark", scene, 1);
            if (scene.Wide)
            {
                // 150 % and 200 %: the usual fractional and integer desktop scales (L7-03).
                await Render(scene.Name + "-150pct", "light", scene, 1.5);
                await Render(scene.Name + "-dark-150pct", "dark", scene, 1.5);
                await Render(scene.Name + "-200pct", "light", scene, 2);
                await Render(scene.Name + "-dark-200pct", "dark", scene, 2);
            }
        }

        // The tray menu in its three situations (the desktop draws the real one; this shows its entries and their state).
        foreach (var (name, signedIn, state) in new[] { ("40-tray-signed-out", false, ""), ("41-tray-ready", true, "ready"), ("42-tray-connected", true, "connected") })
        {
            foreach (var theme in new[] { "light", "dark" })
            {
                var scenario = theme == "light" ? name : name + "-dark";
                var snapshot = signedIn ? Demo(state, selected: NodeTokyo, configReady: true, metering: state == "connected") : null;
                var model = await Prepare(theme, new Scene(scenario, () => snapshot));
                var connected = model.State == "connected";
                var entries = TrayController.Describe(model.TrayStatus, model.IsSignedIn,
                    connected ? model.DisconnectCommand.CanExecute(null) : model.ConnectCommand.CanExecute(null), connected);
                texts[scenario] = [.. entries.Select(e => e.Text), model.TrayText];
                var size = RenderMenu(entries, model.TrayVisual, Path.Combine(directory, scenario + ".png"));
                written.Add(new { scenario, file = scenario + ".png", width = size.Width, height = size.Height, scale = 1.0, theme });
            }
        }

        if (Application.Current is { } app) app.RequestedThemeVariant = ThemeVariant.Light;
        var options = new JsonSerializerOptions { WriteIndented = true, Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping };
        await File.WriteAllTextAsync(Path.Combine(directory, "texts.json"), JsonSerializer.Serialize(texts, options));
        await File.WriteAllTextAsync(Path.Combine(directory, "index.json"), JsonSerializer.Serialize(new
        {
            count = written.Count,
            os = AppViewModel.OsVersion,
            renderer = "avalonia-headless-skia",
            scenarios = written,
            clipped,
        }, options));
        return written.Count > 0 ? 0 : 1;
    }

    /// <summary>Runs layout, bindings and pending UI work to a standstill.</summary>
    private static void Settle()
    {
        for (var i = 0; i < 3; i++) Dispatcher.UIThread.RunJobs();
    }

    /// <summary>
    /// Every string a user can see or hear on the window: visible text, text box contents and hints, accessible names, help
    /// texts and tool tips. A one-line text that does not fit its box is reported as clipped.
    /// </summary>
    private static List<string> VisibleTexts(Control root, string scenario, List<object> clipped)
    {
        var found = new List<string>();
        void Add(string? text)
        {
            if (!string.IsNullOrWhiteSpace(text) && !found.Contains(text)) found.Add(text);
        }
        void Walk(Visual node)
        {
            if (!node.IsVisible) return;
            // The scroll bar's own parts carry the UI framework's built-in accessible names; none of them is this app's copy.
            if (node is Avalonia.Controls.Primitives.ScrollBar) return;
            if (node is Control control)
            {
                Add(AutomationProperties.GetName(control));
                Add(AutomationProperties.GetHelpText(control));
                if (ToolTip.GetTip(control) is string tip) Add(tip);
            }
            switch (node)
            {
                case TextBlock block when block.Bounds.Width > 0:
                    var text = block.Text ?? "";
                    Add(text);
                    if (block.TextWrapping == TextWrapping.NoWrap && text.Length > 0)
                    {
                        using var layout = new TextLayout(text, new Typeface(block.FontFamily, block.FontStyle, block.FontWeight, block.FontStretch),
                            block.FontSize, null);
                        if (layout.WidthIncludingTrailingWhitespace > block.Bounds.Width + 1)
                            clipped.Add(new { scenario, text, need = Math.Round(layout.WidthIncludingTrailingWhitespace), have = Math.Round(block.Bounds.Width) });
                    }
                    break;
                case TextBox box:
                    Add(box.PasswordChar == default ? box.Text : null);
                    Add(box.PlaceholderText);
                    break;
            }
            foreach (var child in node.GetVisualChildren()) Walk(child);
        }
        Walk(root);
        return found;
    }

    /// <summary>The tray menu's entries drawn as a menu, with the tray picture of the state beside the status line.</summary>
    private static PixelSize RenderMenu(IReadOnlyList<(string Text, bool Enabled)> entries, string visual, string path)
    {
        var list = new StackPanel { Margin = new Thickness(4) };
        for (var i = 0; i < entries.Count; i++)
        {
            if (i == 1 || i == entries.Count - 1) list.Children.Add(new Border { Classes = { "divider" }, Margin = new Thickness(8, 4) });
            var (text, enabled) = entries[i];
            list.Children.Add(new TextBlock
            {
                Text = text, Margin = new Thickness(12, 6), FontSize = 13, TextWrapping = TextWrapping.NoWrap,
                [!TextBlock.ForegroundProperty] = new Avalonia.Markup.Xaml.MarkupExtensions.DynamicResourceExtension(enabled ? "TextPrimaryBrush" : "TextTertiaryBrush"),
            });
        }
        using var stream = Avalonia.Platform.AssetLoader.Open(new Uri($"avares://AsterLink/Assets/tray-{visual}.png"));
        var header = new StackPanel
        {
            Orientation = Orientation.Horizontal, Spacing = 8, Margin = new Thickness(12, 10, 12, 2),
            Children = { new Image { Source = new Bitmap(stream), Width = 22, Height = 22 }, new TextBlock { Classes = { "caption" }, Text = "AsterLink", VerticalAlignment = VerticalAlignment.Center } },
        };
        var menu = new Border
        {
            Classes = { "card" }, Padding = new Thickness(0), Width = 240, HorizontalAlignment = HorizontalAlignment.Left, VerticalAlignment = VerticalAlignment.Top,
            Child = new StackPanel { Children = { header, list } },
        };
        var window = new Window { Width = 256, SizeToContent = SizeToContent.Height, Content = new Border { Padding = new Thickness(8), Child = menu } };
        window.Show();
        Settle();
        var size = new PixelSize((int)Math.Ceiling(window.Bounds.Width), (int)Math.Ceiling(window.Bounds.Height));
        using (var bitmap = new RenderTargetBitmap(size))
        {
            bitmap.Render(window);
            bitmap.Save(path, new PngBitmapEncoderOptions());
        }
        window.Close();
        return size;
    }

    private static CoreSnapshot Demo(string state, string selected = "", bool configReady = false, bool metering = false, bool authorized = true,
        string role = "user", string reason = "", long remaining = 147_634_257_920, bool nodes = true, (string Code, string Message)? error = null)
    {
        var plan = authorized
            ? new EntitlementView
            {
                PlanName = "尊享月卡", AccountAuthorized = true, CanConnect = selected.Length > 0, Reason = "", ReasonMessage = "",
                TotalBytes = 214_748_364_800, RemainingBytes = remaining, UsedUnits = (214_748_364_800 - remaining) * 1000,
                SubscriptionExpiresAt = DateTimeOffset.UtcNow.AddDays(23), AuthorizationExpiresAt = DateTimeOffset.UtcNow.AddMinutes(2), LeaseRemainingSeconds = 90,
            }
            : new EntitlementView
            {
                AccountAuthorized = false, CanConnect = false, Reason = reason,
                ReasonMessage = reason switch
                {
                    "subscription_expired" => "套餐已到期，请前往网站续费",
                    "quota_exhausted" => "套餐流量已用完，请前往网站续费或升级",
                    _ => "需要有效的付费套餐，请前往网站购买或续费",
                },
            };

        var list = new List<NodeView>();
        if (nodes)
        {
            list.Add(new NodeView { Id = NodeTokyo, Name = "东京专线 01", Region = "日本 · 东京", LineType = "dedicated", RatePermille = 1000 });
            list.Add(new NodeView { Id = NodeSingapore, Name = "新加坡专线 02", Region = "新加坡", LineType = "dedicated", RatePermille = 1000, MeteringSource = "node_reported" });
            list.Add(new NodeView { Id = NodeHongKong, Name = "香港直连 01", Region = "中国香港", LineType = "direct", RatePermille = 500 });
            list.Add(new NodeView { Id = NodeLosAngeles, Name = "洛杉矶直连 01 · 一个特别长的线路名称用来检查换行和裁切", Region = "美国 · 洛杉矶", LineType = "direct", RatePermille = 500 });
        }

        var history = Enumerable.Range(0, 60).Select(i => new MeterSample
        {
            Download = (long)(2_500_000 + 1_800_000 * Math.Sin(i / 6.0) + (i % 7) * 120_000),
            Upload = (long)(180_000 + 90_000 * Math.Sin(i / 4.0 + 1)),
        }).ToList();

        return new CoreSnapshot
        {
            Generation = 3,
            State = state,
            User = new UserView { Id = "u", Email = role == "admin" ? "admin@example.com" : "demo@example.com", Name = "Demo", Role = role },
            Entitlement = plan,
            Nodes = list,
            SelectedNodeId = selected,
            CatalogRevision = new string('a', 64),
            ConfigReady = configReady,
            TunnelHealth = state == "connected" ? "up" : "",
            CoreVersion = "0.0.0",
            LastError = error is { } e ? new ErrorView { Code = e.Code, Message = e.Message } : null,
            Metering = metering
                ? new MeteringView
                {
                    Source = "client_reported",
                    UploadBytes = 18_874_368, DownloadBytes = 432_013_312, LastSequence = 4,
                    UploadBytesPerSecond = history[^1].Upload, DownloadBytesPerSecond = history[^1].Download,
                    ConfirmedUploadBytes = 12_582_912, ConfirmedDownloadBytes = 301_989_888,
                    ConfirmedRemainingBytes = remaining, EstimatedRemainingBytes = remaining - 140_000_000, RatePermille = 1000,
                    Pending = true, History = history,
                }
                : null,
        };
    }
}
