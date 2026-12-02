using AsterLink.Shared.Client;

namespace AsterLink.Linux.Platform;

/// <summary>What the diagnostics report says about the system: the distribution's own name, nothing about hardware or runtime.</summary>
public static class LinuxSystem
{
    public const string OsReleasePath = "/etc/os-release";
    public const string FallbackOsReleasePath = "/usr/lib/os-release";

    /// <summary>PRETTY_NAME of os-release ("Ubuntu 24.04.1 LTS"), else NAME and VERSION_ID, else "Linux".</summary>
    public static string Describe(string? path = null)
    {
        foreach (var candidate in path is null ? new[] { OsReleasePath, FallbackOsReleasePath } : [path])
        {
            try
            {
                if (!File.Exists(candidate) || new FileInfo(candidate).Length > 64 * 1024) continue;
                return Describe(File.ReadAllLines(candidate));
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
        }
        return "Linux";
    }

    internal static string Describe(IEnumerable<string> lines)
    {
        var values = new Dictionary<string, string>(StringComparer.Ordinal);
        foreach (var raw in lines)
        {
            var line = raw.Trim();
            var equals = line.IndexOf('=');
            if (line.StartsWith('#') || equals <= 0) continue;
            var value = line[(equals + 1)..].Trim();
            if (value.Length >= 2 && (value[0] == '"' || value[0] == '\'') && value[^1] == value[0]) value = value[1..^1];
            values[line[..equals]] = new string([.. value.Where(c => !char.IsControl(c))]);
        }
        var text = values.GetValueOrDefault("PRETTY_NAME") is { Length: > 0 } pretty ? pretty
            : string.Join(' ', new[] { values.GetValueOrDefault("NAME"), values.GetValueOrDefault("VERSION_ID") }.Where(v => !string.IsNullOrEmpty(v)));
        return text.Length is > 0 and <= 80 ? text : "Linux";
    }
}

/// <summary>
/// The keyring as the session sees it: when the probe at start found no Secret Service, nothing is read, saved or deleted, so
/// the user sees one calm sentence ("记住密码" off, and why) instead of a failure on every start. Never a file instead (8.1).
/// </summary>
public sealed class KeyringGate(ICredentialStore inner, Func<bool> available) : ICredentialStore
{
    public void Save(string account, string password)
    {
        if (!available()) throw new CredentialStoreException("no keyring");
        inner.Save(account, password);
    }

    public string? Read(string account) => available() ? inner.Read(account) : null;

    public void Delete(string account)
    {
        if (available()) inner.Delete(account);
    }
}
