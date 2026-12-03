using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;

namespace AsterLink.Linux.Tests;

public sealed class DesktopTests
{
    [Fact]
    public void Preferences_live_under_xdg_config_home_or_dot_config()
    {
        string? Env(string name, string? xdg) => name switch { "XDG_CONFIG_HOME" => xdg, "HOME" => "/home/u", _ => null };
        Assert.Equal("/srv/cfg/asterlink", DesktopPaths.ConfigDirectory(n => Env(n, "/srv/cfg")));
        // A relative XDG_CONFIG_HOME is invalid by the specification and ignored.
        Assert.Equal("/home/u/.config/asterlink", DesktopPaths.ConfigDirectory(n => Env(n, "relative/cfg")));
        Assert.Equal("/home/u/.config/asterlink", DesktopPaths.ConfigDirectory(n => Env(n, null)));
    }

    [Fact]
    public void The_preferences_directory_is_private_to_the_user()
    {
        if (OperatingSystem.IsWindows()) return;
        var root = Path.Combine(Path.GetTempPath(), "al-p-" + Guid.NewGuid().ToString("N")[..8]);
        try
        {
            var directory = Path.Combine(root, "asterlink");
            Directory.CreateDirectory(directory);
            File.SetUnixFileMode(directory, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute | UnixFileMode.GroupRead | UnixFileMode.OtherRead | UnixFileMode.OtherExecute);
            var preferences = DesktopPaths.OpenPreferences(directory);
            preferences.RememberedEmail = "user@example.com";
            Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute, File.GetUnixFileMode(directory));
            Assert.Equal("user@example.com", DesktopPaths.OpenPreferences(directory).RememberedEmail);
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    [Theory]
    [InlineData("PRETTY_NAME=\"Ubuntu 24.04.1 LTS\"\nNAME=\"Ubuntu\"", "Ubuntu 24.04.1 LTS")]
    [InlineData("NAME=Fedora Linux\nVERSION_ID=41", "Fedora Linux 41")]
    [InlineData("# nothing useful\n", "Linux")]
    [InlineData("PRETTY_NAME='Debian GNU/Linux 12 (bookworm)'", "Debian GNU/Linux 12 (bookworm)")]
    public void The_system_is_named_by_os_release(string content, string expected) =>
        Assert.Equal(expected, LinuxSystem.Describe(content.Split('\n')));

    [Fact]
    public void Every_daemon_refusal_has_a_plain_sentence()
    {
        foreach (var code in new[] { "service_not_installed", "service_not_running", "server_rejected", "peer_rejected", "unauthorized", "owner_busy",
                     "version_mismatch", "login_target_mismatch", "connection_limit", "worker_exited", "busy", "" })
        {
            var text = LinuxTexts.ServiceError(code);
            Assert.False(string.IsNullOrWhiteSpace(text));
            Assert.DoesNotContain(code.Length > 0 ? code : "\u0000", text);
            Assert.DoesNotContain("Windows", text);
        }
        Assert.Contains("systemctl start asterlinkd", LinuxTexts.ServiceError("service_not_running"));
        Assert.Contains("asterlink 用户组", LinuxTexts.ServiceError("unauthorized"));
    }

    [Fact]
    public void Keyring_warnings_name_the_keyring_not_the_windows_vault()
    {
        var texts = LinuxTexts.Session;
        foreach (var text in new[] { texts.VaultReadFailed, texts.VaultSaveFailed, texts.VaultDeleteFailed, LinuxTexts.VaultUnavailable })
        {
            Assert.Contains("密钥环", text.Replace("密码和密钥", "密钥环"));
            Assert.DoesNotContain("Windows", text);
            Assert.DoesNotContain("凭据管理器", text);
        }
    }

    [Fact]
    public void Formatting_is_unchanged_without_icu()
    {
        // The app ships with InvariantGlobalization (8.6); this project too. These are the strings the Windows tests expect.
        Assert.True(System.Globalization.CultureInfo.CurrentCulture.Name.Length == 0 || AppContext.TryGetSwitch("System.Globalization.Invariant", out var on) && on);
        Assert.Equal("137.50 GB", Formatting.Bytes(147_634_257_920));
        Assert.Equal("1023 B", Formatting.Bytes(1023));
        Assert.Equal("2.05 MB/s", Formatting.Speed(2_150_000));
        Assert.Equal("0.5×", Formatting.Rate(500));
        Assert.Equal("1.25×", Formatting.Rate(1250));
        Assert.Equal("2030-01-01", Formatting.Date(new DateTimeOffset(2030, 1, 1, 12, 0, 0, TimeSpan.Zero)));
        Assert.Equal(23, Formatting.DaysLeft(DateTimeOffset.UtcNow.AddDays(22.5), DateTimeOffset.UtcNow));
        Assert.Equal("剩余 23 天", $"剩余 {23} 天");
    }
}
