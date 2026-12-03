using AsterLink.Linux.Platform;
using Avalonia;
using Avalonia.Headless;
using Avalonia.Threading;

namespace AsterLink.Linux.App;

public static class Program
{
    /// <summary>
    /// <c>AsterLink</c> opens the window, or brings the running one forward. <c>--preview &lt;dir&gt;</c> renders every page to PNG
    /// without a display (headless, scripted data, no daemon, no keyring, no network). <c>--self-test &lt;file&gt;</c> shows the real
    /// window once, writes what it observed (with <c>--glyph-text &lt;file&gt;</c> also every character of those strings that no
    /// installed font can draw) and exits.
    /// </summary>
    [STAThread]
    public static int Main(string[] args)
    {
        if (Options.Value(args, "--preview") is { } directory) return RunPreview(Path.GetFullPath(directory));
        if (Options.Value(args, "--self-test") is null)
        {
            // One window per user (8.4): a second start asks the running window to come forward and ends here.
            var (claim, instance) = SingleInstance.Claim(SingleInstance.DefaultDirectory(), App.ShowFromAnotherStart);
            if (claim is InstanceClaim.Forwarded or InstanceClaim.Unanswered) return 0;
            App.Instance = instance;
        }
        return BuildAvaloniaApp().StartWithClassicDesktopLifetime(args, Avalonia.Controls.ShutdownMode.OnExplicitShutdown);
    }

    public static AppBuilder BuildAvaloniaApp() => AppBuilder.Configure<App>()
        .UsePlatformDetect()
        .With(new X11PlatformOptions { WmClass = "AsterLink" });

    private static int RunPreview(string directory)
    {
        AppBuilder.Configure<App>()
            .UseSkia()
            .UseHeadless(new AvaloniaHeadlessPlatformOptions { UseHeadlessDrawing = false })
            .SetupWithoutStarting();
        var code = 1;
        using var done = new CancellationTokenSource();
        Dispatcher.UIThread.Post(async () =>
        {
            try { code = await PreviewRunner.RunAsync(directory); }
            catch (Exception error)
            {
                Directory.CreateDirectory(directory);
                File.WriteAllText(Path.Combine(directory, "preview-error.txt"), error.ToString());
            }
            finally { done.Cancel(); }
        });
        Dispatcher.UIThread.MainLoop(done.Token);
        return code;
    }
}

internal static class Options
{
    public static string? Value(string[] args, string name)
    {
        var index = Array.IndexOf(args, name);
        return index >= 0 && index + 1 < args.Length ? args[index + 1] : null;
    }
}
