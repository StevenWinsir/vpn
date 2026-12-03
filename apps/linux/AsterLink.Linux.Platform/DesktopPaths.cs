using AsterLink.Shared.Client;

namespace AsterLink.Linux.Platform;

/// <summary>
/// Per-user locations (XDG Base Directory). Only non-secret preferences live on disk: the last email, the theme and the
/// "told about the tray" flag (<see cref="FileLoginPreferences"/>, the same file format as on Windows). The password is never
/// here; it is in the Secret Service or nowhere (handoff_linux.md 8.1).
/// </summary>
public static class DesktopPaths
{
    /// <summary>$XDG_CONFIG_HOME/asterlink (an absolute XDG_CONFIG_HOME only), else ~/.config/asterlink.</summary>
    public static string ConfigDirectory(Func<string, string?>? environment = null)
    {
        environment ??= Environment.GetEnvironmentVariable;
        var configured = environment("XDG_CONFIG_HOME");
        var root = !string.IsNullOrEmpty(configured) && Path.IsPathFullyQualified(configured)
            ? configured
            : Path.Combine(environment("HOME") is { Length: > 0 } home ? home : Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".config");
        return Path.Combine(root, "asterlink");
    }

    /// <summary>The preferences of this user, in a directory only this user can enter (0700).</summary>
    public static ILoginPreferences OpenPreferences(string? directory = null)
    {
        var target = directory ?? ConfigDirectory();
        PrepareDirectory(target);
        return new FileLoginPreferences(target);
    }

    internal static void PrepareDirectory(string directory)
    {
        try
        {
            if (OperatingSystem.IsWindows()) { Directory.CreateDirectory(directory); return; }
            if (!Directory.Exists(directory))
                Directory.CreateDirectory(directory, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            var info = new DirectoryInfo(directory);
            if (info.LinkTarget is null) File.SetUnixFileMode(directory, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            // Preferences are a convenience: the file layer treats an unwritable directory as "nothing remembered".
        }
    }
}
