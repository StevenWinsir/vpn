using System.Text;
using AsterLink.Linux.App;
using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Tests;

namespace AsterLink.Linux.Tests;

/// <summary>
/// L6-03: no password ever reaches a file. A whole sign-in (remember on, then off, then sign out) runs with the real file
/// preferences under a throw-away home directory, and every byte written there is searched for the password, in UTF-8,
/// UTF-16 and Base64. CI runs the same scan over the real user directories after the desktop end-to-end job.
/// </summary>
public sealed class PlaintextScanTests
{
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task A_sign_in_leaves_no_password_on_disk(bool keyring)
    {
        var home = Path.Combine(Path.GetTempPath(), "al-home-" + Guid.NewGuid().ToString("N")[..8]);
        var password = "Plain-" + Guid.NewGuid().ToString("N");
        try
        {
            var preferences = DesktopPaths.OpenPreferences(Path.Combine(home, ".config", "asterlink"));
            var harness = new Harness();
            harness.Script(Replies.Plan());
            var vault = new MemoryCredentials();
            var session = new SessionController(new CoreClient(harness.Transport, Harness.Api.AbsoluteUri.TrimEnd('/'), "development", "0.1.0"),
                new ClientEnvironmentFacts(Harness.Api, new Uri("https://site.example.test"), "development"),
                new KeyringGate(vault, () => keyring), preferences, new FixedDevice(), TimeSpan.FromHours(1), TimeSpan.FromHours(1), LinuxTexts.Session);
            var model = new AppViewModel(new AppParts(session, null, preferences, new DaemonPanel(() => Task.FromResult(new DaemonProbe(DaemonHealth.Ready))),
                () => Task.FromResult(keyring ? VaultStatus.Ready : VaultStatus.Missing), () => Task.FromResult(true)))
            {
                Confirm = (_, _) => Task.FromResult(true),
            };
            await model.StartAsync();
            model.Email = "user@example.com";
            model.RememberPassword = true;
            model.SetTheme("dark");
            await model.SignInAsync(password);
            Assert.True(model.IsSignedIn);
            Assert.Equal(keyring, vault.Items.ContainsValue(password));
            model.SignOutCommand.Execute(null);
            await Task.Delay(50);

            var files = Directory.EnumerateFiles(home, "*", SearchOption.AllDirectories).ToList();
            Assert.NotEmpty(files); // the preferences were really written
            foreach (var needle in Needles(password))
                foreach (var file in files)
                    Assert.False(Contains(File.ReadAllBytes(file), needle), $"password found in {file}");
        }
        finally { if (Directory.Exists(home)) Directory.Delete(home, recursive: true); }
    }

    internal static IEnumerable<byte[]> Needles(string secret) =>
    [
        Encoding.UTF8.GetBytes(secret),
        Encoding.Unicode.GetBytes(secret),
        Encoding.UTF8.GetBytes(Convert.ToBase64String(Encoding.UTF8.GetBytes(secret))),
    ];

    internal static bool Contains(byte[] haystack, byte[] needle) => haystack.AsSpan().IndexOf(needle) >= 0;
}
