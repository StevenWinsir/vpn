using System.Reflection;
using AsterLink.Shared.Env;

namespace AsterLink.Linux.Platform;

/// <summary>
/// What this desktop app was built for. The version is apps/linux/VERSION (Directory.Build.props), the same number the
/// daemon and the command line carry: the daemon refuses any other (version gate, handoff_linux.md 6.5). The public build
/// parameters are the env file the build was given (apps/linux/.env, validated by the same strict parser as on Windows and
/// macOS), embedded at build time: editing a file next to an installed app changes nothing.
/// </summary>
public static class LinuxBuild
{
    public const string EnvResource = "asterlink-build.env";

    /// <summary>Major.Minor.Patch of this assembly (never the shared library's own version).</summary>
    public static string Version
    {
        get
        {
            var v = typeof(LinuxBuild).Assembly.GetName().Version ?? new Version(0, 0, 0);
            return $"{v.Major}.{v.Minor}.{Math.Max(v.Build, 0)}";
        }
    }

    /// <summary>The embedded build parameters; throws <see cref="ClientEnvironmentException"/> when missing or invalid.</summary>
    public static ClientEnvironment LoadEnvironment() => LoadEnvironment(typeof(LinuxBuild).Assembly);

    internal static ClientEnvironment LoadEnvironment(Assembly assembly)
    {
        using var stream = assembly.GetManifestResourceStream(EnvResource)
            ?? throw new ClientEnvironmentException("build parameters missing");
        if (stream.Length > ClientEnvironment.MaxFileBytes) throw new ClientEnvironmentException("build parameters too large");
        using var reader = new StreamReader(stream, System.Text.Encoding.UTF8);
        return ClientEnvironment.Parse(reader.ReadToEnd());
    }
}
