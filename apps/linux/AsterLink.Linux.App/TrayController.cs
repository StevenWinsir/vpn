using Avalonia;
using Avalonia.Controls;
using Avalonia.Platform;

namespace AsterLink.Linux.App;

/// <summary>
/// The tray icon (StatusNotifierItem through Avalonia, handoff_linux.md 8.3), only created when a tray host was found. The
/// picture follows the state (idle, live, error: Assets/tray-*.png from the brand pipeline); the menu is the status line,
/// "显示窗口", "连接" or "断开", and "退出". A click on the icon shows the window.
/// </summary>
public sealed class TrayController : IDisposable
{
    public const string ShowText = "显示窗口";
    public const string ConnectText = "连接";
    public const string DisconnectText = "断开";
    public const string ExitText = "退出";

    private readonly Application app;
    private readonly TrayIcon icon;
    private readonly NativeMenuItem status = new() { IsEnabled = false };
    private readonly NativeMenuItem toggle = new(ConnectText);
    private readonly Dictionary<string, WindowIcon> pictures = [];
    private string visual = "";

    public TrayController(Application app, Action show, Action toggleConnection, Action exit)
    {
        this.app = app;
        var showItem = new NativeMenuItem(ShowText);
        showItem.Click += (_, _) => show();
        toggle.Click += (_, _) => toggleConnection();
        var exitItem = new NativeMenuItem(ExitText);
        exitItem.Click += (_, _) => exit();
        var menu = new NativeMenu();
        menu.Items.Add(status);
        menu.Items.Add(new NativeMenuItemSeparator());
        menu.Items.Add(showItem);
        menu.Items.Add(toggle);
        menu.Items.Add(new NativeMenuItemSeparator());
        menu.Items.Add(exitItem);
        icon = new TrayIcon { Menu = menu, ToolTipText = "AsterLink", Icon = Picture("idle"), IsVisible = true };
        icon.Clicked += (_, _) => show();
        TrayIcon.SetIcons(app, [icon]);
    }

    /// <summary>Every string the menu can show in this state, for the copy guard.</summary>
    public IReadOnlyList<string> Texts => [status.Header ?? "", ShowText, toggle.Header ?? "", ExitText];

    public void Update(string toolTip, string statusLine, string state, bool signedIn, bool canToggle, bool connected)
    {
        icon.ToolTipText = toolTip;
        status.Header = statusLine;
        toggle.Header = connected ? DisconnectText : ConnectText;
        toggle.IsEnabled = signedIn && canToggle;
        if (state != visual)
        {
            visual = state;
            icon.Icon = Picture(state);
        }
    }

    /// <summary>Menu entries as plain data (the design preview draws them; the copy guard reads them).</summary>
    public static IReadOnlyList<(string Text, bool Enabled)> Describe(string statusLine, bool signedIn, bool canToggle, bool connected) =>
    [
        (statusLine, false),
        (ShowText, true),
        (connected ? DisconnectText : ConnectText, signedIn && canToggle),
        (ExitText, true),
    ];

    private WindowIcon Picture(string state)
    {
        if (pictures.TryGetValue(state, out var known)) return known;
        using var stream = AssetLoader.Open(new Uri($"avares://AsterLink/Assets/tray-{state}.png"));
        return pictures[state] = new WindowIcon(stream);
    }

    public void Dispose()
    {
        icon.IsVisible = false;
        TrayIcon.SetIcons(app, []);
        icon.Dispose();
    }
}
