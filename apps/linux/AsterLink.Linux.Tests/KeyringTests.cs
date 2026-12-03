using System.Diagnostics;
using System.Numerics;
using System.Security.Cryptography;
using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Tests;

namespace AsterLink.Linux.Tests;

public sealed class KeyringTests
{
    [Fact]
    public void Both_ends_of_the_key_exchange_derive_the_same_aes_key()
    {
        var app = DhExchange.Create();
        var keyring = DhExchange.Create();
        Assert.Equal(DhExchange.Size, app.PublicKey.Length);
        var a = app.DeriveKey(keyring.PublicKey);
        var b = keyring.DeriveKey(app.PublicKey);
        Assert.Equal(16, a.Length);
        Assert.Equal(a, b);
    }

    [Fact]
    public void The_key_is_hkdf_sha256_of_the_padded_shared_secret()
    {
        // The Secret Service specification (dh-ietf1024-sha256-aes128-cbc-pkcs7): the shared secret as a 128-byte big-endian
        // number, HKDF with SHA-256, no salt, no info, 16 bytes out. Computed here independently of DeriveKey.
        var app = DhExchange.FromSecret(new BigInteger(123456789));
        var peer = DhExchange.FromSecret(new BigInteger(987654321));
        var shared = BigInteger.ModPow(BigInteger.ModPow(2, 987654321, DhExchange.Prime), 123456789, DhExchange.Prime);
        var expected = HKDF.DeriveKey(HashAlgorithmName.SHA256, DhExchange.ToBytes(shared), 16, [], []);
        Assert.Equal(expected, app.DeriveKey(peer.PublicKey));
    }

    [Fact]
    public void Small_numbers_are_left_padded_to_the_prime_size()
    {
        var bytes = DhExchange.ToBytes(new BigInteger(258));
        Assert.Equal(DhExchange.Size, bytes.Length);
        Assert.Equal(1, bytes[^2]);
        Assert.Equal(2, bytes[^1]);
        Assert.All(bytes[..^2], b => Assert.Equal(0, b));
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1)]
    public void A_degenerate_peer_key_is_refused(int value)
    {
        var app = DhExchange.Create();
        Assert.Throws<CryptographicException>(() => app.DeriveKey(DhExchange.ToBytes(new BigInteger(value))));
        Assert.Throws<CryptographicException>(() => app.DeriveKey(DhExchange.ToBytes(DhExchange.Prime - 1)));
    }

    [Fact]
    public void Without_a_keyring_nothing_is_read_saved_or_deleted()
    {
        var inner = new MemoryCredentials();
        inner.Items["k"] = "secret";
        var gate = new KeyringGate(inner, () => false);
        Assert.Null(gate.Read("k"));
        Assert.Throws<CredentialStoreException>(() => gate.Save("k", "other"));
        gate.Delete("k");
        Assert.Equal("secret", inner.Items["k"]);

        var open = new KeyringGate(inner, () => true);
        Assert.Equal("secret", open.Read("k"));
        open.Save("k", "new");
        Assert.Equal("new", inner.Items["k"]);
        open.Delete("k");
        Assert.Empty(inner.Items);
    }

    [Fact]
    public async Task No_session_bus_means_no_keyring_with_the_reason_shown()
    {
        var status = await SecretServiceStore.ProbeAsync("unix:path=/nonexistent/asterlink-test-bus");
        Assert.False(status.Available);
        Assert.Equal(LinuxTexts.VaultUnavailable, status.Reason);
        var store = new SecretServiceStore("unix:path=/nonexistent/asterlink-test-bus", TimeSpan.FromSeconds(1));
        Assert.Throws<CredentialStoreException>(() => store.Read("k"));
    }
}

/// <summary>
/// Against a real Secret Service (gnome-keyring in CI, unlocked for the test user): what the app saves is what libsecret's own
/// secret-tool reads back (so the encrypted session really interoperates), and delete removes it. Only with
/// ASTERLINK_KEYRING_TEST=1; otherwise these pass without doing anything.
/// </summary>
public sealed class LiveKeyringTests
{
    private static bool Enabled => Environment.GetEnvironmentVariable("ASTERLINK_KEYRING_TEST") == "1";

    [Fact]
    public async Task Save_read_and_delete_interoperate_with_libsecret()
    {
        if (!Enabled) return;
        Assert.True((await SecretServiceStore.ProbeAsync()).Available);
        var store = new SecretServiceStore();
        var account = CredentialAccount.Key(new Uri("https://api.example.test/api/v1/client"), "ci-" + Guid.NewGuid().ToString("N")[..6] + "@example.test");
        var password = "Pw-" + Guid.NewGuid().ToString("N");
        store.Save(account, password);
        Assert.Equal(SecretServiceStore.SecretSession.DhAlgorithm, store.LastAlgorithm);
        Assert.Equal(password, store.Read(account));
        Assert.Equal(password, SecretTool("lookup", "application", SecretServiceStore.ApplicationId, "account", account));

        store.Save(account, password + "2"); // replaces, never a second item
        Assert.Equal(password + "2", store.Read(account));
        store.Delete(account);
        Assert.Null(store.Read(account));
        Assert.Equal("", SecretTool("lookup", "application", SecretServiceStore.ApplicationId, "account", account));
    }

    private static string SecretTool(params string[] args)
    {
        var start = new ProcessStartInfo("secret-tool") { RedirectStandardOutput = true, RedirectStandardError = true };
        foreach (var a in args) start.ArgumentList.Add(a);
        using var process = Process.Start(start)!;
        var output = process.StandardOutput.ReadToEnd();
        process.WaitForExit(10_000);
        return output.TrimEnd('\n');
    }
}
