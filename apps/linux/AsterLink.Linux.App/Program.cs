using Avalonia;
using Avalonia.Headless;
using Avalonia.Threading;

namespace AsterLink.Linux.App;

public static class Program
{
    /// <summary>
    /// <c>AsterLink</c> opens the window. <c>--preview &lt;dir&gt;</c> renders every page to PNG without a display (headless,
    /// scripted data, no daemon, no keyring, no network). <c>--self-test &lt;file&gt;</c> shows the real window once, writes what
    /// it observed and exits.
    /// </summary>
    [STAThread]
    public static int Main(string[] args)
    {
        if (Options.Value(args, "--preview") is { } directory) return RunPreview(Path.GetFullPath(directory));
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
