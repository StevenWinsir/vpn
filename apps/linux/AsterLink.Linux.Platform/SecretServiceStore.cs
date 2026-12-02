using System.Numerics;
using System.Security.Cryptography;
using System.Text;
using AsterLink.Shared.Client;
using Tmds.DBus.Protocol;

namespace AsterLink.Linux.Platform;

/// <summary>Whether the remembered password can be offered at all, and why not.</summary>
public sealed record VaultStatus(bool Available, string Reason)
{
    public static VaultStatus Ready { get; } = new(true, "");
    public static VaultStatus Missing { get; } = new(false, LinuxTexts.VaultUnavailable);
}

/// <summary>
/// The remembered password in the freedesktop Secret Service of the current desktop user (handoff_linux.md 8.1): GNOME
/// Keyring, KWallet and KeePassXC all serve it. There is intentionally no other place: when no Secret Service answers,
/// "记住密码" is switched off and says why; nothing is ever written to a file.
///
/// The secret never crosses the bus in clear when the service supports the standard encrypted transfer
/// (dh-ietf1024-sha256-aes128-cbc-pkcs7: 1024-bit MODP Diffie-Hellman, HKDF-SHA256 to an AES-128 key, CBC with PKCS#7);
/// only a service that refuses it gets the spec's "plain" session, which stays inside this user's own session bus.
///
/// Items carry two attributes: application = vip.asterlink.desktop and account = the API base plus the lower-cased email
/// (<see cref="CredentialAccount.Key"/>), so a changed server address never receives a password saved for another one.
/// </summary>
public sealed class SecretServiceStore(string? busAddress = null, TimeSpan? promptTimeout = null) : ICredentialStore
{
    public const string ServiceName = "org.freedesktop.secrets";
    public const string ServicePath = "/org/freedesktop/secrets";
    public const string ApplicationId = "vip.asterlink.desktop";
    private const string ServiceInterface = "org.freedesktop.Secret.Service";
    private const string CollectionInterface = "org.freedesktop.Secret.Collection";
    private const string ItemInterface = "org.freedesktop.Secret.Item";
    private const string PromptInterface = "org.freedesktop.Secret.Prompt";
    private const string SessionInterface = "org.freedesktop.Secret.Session";
    private static readonly TimeSpan ConnectTimeout = TimeSpan.FromSeconds(3);

    private readonly TimeSpan promptLimit = promptTimeout ?? TimeSpan.FromSeconds(60);

    /// <summary>Whether a Secret Service answers on this user's session bus and opens a session.</summary>
    public static async Task<VaultStatus> ProbeAsync(string? busAddress = null)
    {
        using var connection = await SessionBus.TryConnectAsync(ConnectTimeout, busAddress).ConfigureAwait(false);
        if (connection is null) return VaultStatus.Missing;
        try
        {
            var probe = ProbeOn(connection);
            if (await Task.WhenAny(probe, Task.Delay(TimeSpan.FromSeconds(10))).ConfigureAwait(false) != probe) return VaultStatus.Missing;
            return await probe.ConfigureAwait(false) ? VaultStatus.Ready : VaultStatus.Missing;
        }
        catch (Exception error) when (error is DBusExceptionBase or IOException or InvalidOperationException or CryptographicException)
        {
            return VaultStatus.Missing;
        }
    }

    private static async Task<bool> ProbeOn(DBusConnection connection)
    {
        if (!await SessionBus.NameHasOwnerAsync(connection, ServiceName).ConfigureAwait(false)
            && !await SessionBus.IsActivatableAsync(connection, ServiceName).ConfigureAwait(false)) return false;
        var session = await SecretSession.OpenAsync(connection).ConfigureAwait(false);
        await session.CloseAsync(connection).ConfigureAwait(false);
        return true;
    }

    /// <summary>The transfer the last operation used: "dh-ietf1024-sha256-aes128-cbc-pkcs7" or "plain" (reported by tests).</summary>
    public string? LastAlgorithm { get; private set; }

    public void Save(string account, string password) => Run(async connection =>
    {
        var session = await SecretSession.OpenAsync(connection).ConfigureAwait(false);
        LastAlgorithm = session.Algorithm;
        try
        {
            var collection = await DefaultCollectionAsync(connection).ConfigureAwait(false);
            await UnlockAsync(connection, [collection]).ConfigureAwait(false);
            var (parameters, value) = session.Encrypt(password);
            var (_, prompt) = await CreateItemAsync(connection, collection, account, session.Path, parameters, value).ConfigureAwait(false);
            await PromptAsync(connection, prompt).ConfigureAwait(false);
        }
        finally { await session.CloseAsync(connection).ConfigureAwait(false); }
        return true;
    });

    public string? Read(string account) => Run(async connection =>
    {
        var (unlocked, locked) = await SearchAsync(connection, account).ConfigureAwait(false);
        var items = unlocked.ToList();
        if (locked.Length > 0) items.AddRange(await UnlockAsync(connection, locked).ConfigureAwait(false));
        if (items.Count == 0) return null;
        var session = await SecretSession.OpenAsync(connection).ConfigureAwait(false);
        LastAlgorithm = session.Algorithm;
        try
        {
            var secrets = await GetSecretsAsync(connection, items, session.Path).ConfigureAwait(false);
            foreach (var item in items)
                if (secrets.TryGetValue(item, out var secret)) return session.Decrypt(secret.Parameters, secret.Value);
            return null;
        }
        finally { await session.CloseAsync(connection).ConfigureAwait(false); }
    });

    public void Delete(string account) => Run(async connection =>
    {
        var (unlocked, locked) = await SearchAsync(connection, account).ConfigureAwait(false);
        foreach (var item in unlocked.Concat(locked))
            await PromptAsync(connection, await CallAsync(connection, item, ItemInterface, "Delete", null, null, (m, _) => m.GetBodyReader().ReadObjectPathAsString()).ConfigureAwait(false)).ConfigureAwait(false);
        return true;
    });

    /// <summary>Every item this app saved for any account (the per-user clean-up, like the Windows uninstaller's).</summary>
    public int DeleteAll() => Run(async connection =>
    {
        var (unlocked, locked) = await SearchAsync(connection, null).ConfigureAwait(false);
        var count = 0;
        foreach (var item in unlocked.Concat(locked))
        {
            await PromptAsync(connection, await CallAsync(connection, item, ItemInterface, "Delete", null, null, (m, _) => m.GetBodyReader().ReadObjectPathAsString()).ConfigureAwait(false)).ConfigureAwait(false);
            count++;
        }
        return count;
    });

    // ---- plumbing ----------------------------------------------------------------------------------------------------

    /// <summary>The interface is synchronous (as on Windows); the bus work runs off the caller's thread, bounded in time.</summary>
    private T Run<T>(Func<DBusConnection, Task<T>> body)
    {
        Task<T> work = Task.Run(async () =>
        {
            using var connection = await SessionBus.TryConnectAsync(ConnectTimeout, busAddress).ConfigureAwait(false)
                ?? throw new CredentialStoreException("no session bus");
            return await body(connection).ConfigureAwait(false);
        });
        try
        {
            if (!work.Wait(promptLimit + TimeSpan.FromSeconds(10))) throw new CredentialStoreException("the keyring did not answer in time");
            return work.Result;
        }
        catch (AggregateException error) when (error.InnerException is CredentialStoreException inner) { throw inner; }
        catch (AggregateException error) when (error.InnerException is DBusExceptionBase or IOException or CryptographicException or InvalidOperationException or FormatException)
        {
            throw new CredentialStoreException("keyring: " + error.InnerException!.Message);
        }
    }

    private static Dictionary<string, string> Attributes(string? account)
    {
        var attributes = new Dictionary<string, string> { ["application"] = ApplicationId };
        if (account is not null) attributes["account"] = account;
        return attributes;
    }

    private static Task<(string[] Unlocked, string[] Locked)> SearchAsync(DBusConnection connection, string? account) =>
        CallAsync(connection, ServicePath, ServiceInterface, "SearchItems", "a{ss}", (ref MessageWriter w) => WriteStringDictionary(ref w, Attributes(account)),
            (m, _) =>
            {
                var reader = m.GetBodyReader();
                var unlocked = reader.ReadArrayOfObjectPath().Select(p => p.ToString()).ToArray();
                var locked = reader.ReadArrayOfObjectPath().Select(p => p.ToString()).ToArray();
                return (unlocked, locked);
            });

    /// <summary>The "default" collection (the login keyring on GNOME); created with the user's consent when there is none.</summary>
    private async Task<string> DefaultCollectionAsync(DBusConnection connection)
    {
        var path = await CallAsync(connection, ServicePath, ServiceInterface, "ReadAlias", "s", (ref MessageWriter w) => w.WriteString("default"),
            (m, _) => m.GetBodyReader().ReadObjectPathAsString()).ConfigureAwait(false);
        if (path != "/") return path;
        var (created, prompt) = await CallAsync(connection, ServicePath, ServiceInterface, "CreateCollection", "a{sv}s", (ref MessageWriter w) =>
        {
            var properties = w.WriteDictionaryStart();
            w.WriteDictionaryEntryStart();
            w.WriteString(CollectionInterface + ".Label");
            w.WriteVariantString("Login");
            w.WriteDictionaryEnd(properties);
            w.WriteString("default");
        }, (m, _) =>
        {
            var reader = m.GetBodyReader();
            return (reader.ReadObjectPathAsString(), reader.ReadObjectPathAsString());
        }).ConfigureAwait(false);
        if (created != "/") return created;
        var result = await PromptAsync(connection, prompt).ConfigureAwait(false);
        return result is { Type: VariantValueType.ObjectPath } made ? made.GetObjectPathAsString() : throw new CredentialStoreException("no keyring collection");
    }

    /// <summary>Unlocks what is locked (the desktop may ask the user once); returns what is now unlocked.</summary>
    private async Task<string[]> UnlockAsync(DBusConnection connection, string[] objects)
    {
        var (unlocked, prompt) = await CallAsync(connection, ServicePath, ServiceInterface, "Unlock", "ao", (ref MessageWriter w) => w.WriteArray(objects.Select(o => new ObjectPath(o)).ToArray()),
            (m, _) =>
            {
                var reader = m.GetBodyReader();
                return (reader.ReadArrayOfObjectPath().Select(p => p.ToString()).ToArray(), reader.ReadObjectPathAsString());
            }).ConfigureAwait(false);
        if (prompt == "/") return unlocked;
        var result = await PromptAsync(connection, prompt).ConfigureAwait(false);
        return result is { Type: VariantValueType.Array } list ? list.GetArray<ObjectPath>().Select(p => p.ToString()).ToArray() : unlocked;
    }

    private static Task<(string Item, string Prompt)> CreateItemAsync(DBusConnection connection, string collection, string account, string session, byte[] parameters, byte[] value) =>
        CallAsync(connection, collection, CollectionInterface, "CreateItem", "a{sv}(oayays)b", (ref MessageWriter w) =>
        {
            var properties = w.WriteDictionaryStart();
            w.WriteDictionaryEntryStart();
            w.WriteString(ItemInterface + ".Label");
            w.WriteVariantString("AsterLink");
            w.WriteDictionaryEntryStart();
            w.WriteString(ItemInterface + ".Attributes");
            w.WriteSignature("a{ss}");
            WriteStringDictionary(ref w, Attributes(account));
            w.WriteDictionaryEnd(properties);
            w.WriteStructureStart();
            w.WriteObjectPath(session);
            w.WriteArray(parameters);
            w.WriteArray(value);
            w.WriteString("text/plain; charset=utf8");
            w.WriteBool(true);
        }, (m, _) =>
        {
            var reader = m.GetBodyReader();
            return (reader.ReadObjectPathAsString(), reader.ReadObjectPathAsString());
        });

    private readonly record struct Secret(byte[] Parameters, byte[] Value);

    private static Task<Dictionary<string, Secret>> GetSecretsAsync(DBusConnection connection, List<string> items, string session) =>
        CallAsync(connection, ServicePath, ServiceInterface, "GetSecrets", "aoo", (ref MessageWriter w) =>
        {
            w.WriteArray(items.Select(o => new ObjectPath(o)).ToArray());
            w.WriteObjectPath(session);
        }, (m, _) =>
        {
            var reader = m.GetBodyReader();
            var found = new Dictionary<string, Secret>();
            var end = reader.ReadDictionaryStart();
            while (reader.HasNext(end))
            {
                reader.AlignStruct();
                var item = reader.ReadObjectPathAsString();
                reader.AlignStruct();
                reader.ReadObjectPath();
                var parameters = reader.ReadArrayOfByte();
                var value = reader.ReadArrayOfByte();
                reader.ReadString();
                found[item] = new Secret(parameters, value);
            }
            return found;
        });

    /// <summary>Runs a prompt ("/" means none) and waits for its Completed signal; a dismissed prompt is a refusal.</summary>
    private async Task<VariantValue?> PromptAsync(DBusConnection connection, string prompt)
    {
        if (prompt == "/") return null;
        var completed = new TaskCompletionSource<(bool Dismissed, VariantValue Result)>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var watch = await connection.WatchSignalAsync(ServiceName, prompt, PromptInterface, "Completed",
            (m, _) =>
            {
                var reader = m.GetBodyReader();
                return (reader.ReadBool(), reader.ReadVariantValue());
            },
            (Notification<(bool, VariantValue)> notification) =>
            {
                if (notification.Exception is { } error) completed.TrySetException(error);
                else if (notification.HasValue) completed.TrySetResult(notification.Value);
            }, null, ObserverFlags.None, null).ConfigureAwait(false);
        await CallAsync(connection, prompt, PromptInterface, "Prompt", "s", (ref MessageWriter w) => w.WriteString(""), (_, _) => true).ConfigureAwait(false);
        var done = completed.Task;
        if (await Task.WhenAny(done, Task.Delay(promptLimit)).ConfigureAwait(false) != done) throw new CredentialStoreException("the keyring prompt was not answered");
        var (dismissed, result) = await done.ConfigureAwait(false);
        if (dismissed) throw new CredentialStoreException("the keyring prompt was dismissed");
        return result;
    }

    internal delegate void BodyWriter(ref MessageWriter writer);

    internal static Task<T> CallAsync<T>(DBusConnection connection, string path, string @interface, string member, string? signature, BodyWriter? body, MessageValueReader<T> reader)
    {
        MessageBuffer Message()
        {
            var writer = connection.GetMessageWriter();
            try
            {
                writer.WriteMethodCallHeader(ServiceName, path, @interface, member, signature);
                body?.Invoke(ref writer);
                return writer.CreateMessage();
            }
            finally { writer.Dispose(); }
        }
        return connection.CallMethodAsync(Message(), reader, null);
    }

    private static void WriteStringDictionary(ref MessageWriter writer, Dictionary<string, string> values)
    {
        var start = writer.WriteDictionaryStart();
        foreach (var (key, value) in values)
        {
            writer.WriteDictionaryEntryStart();
            writer.WriteString(key);
            writer.WriteString(value);
        }
        writer.WriteDictionaryEnd(start);
    }

    /// <summary>One Secret Service session: the encrypted transfer when offered, otherwise the spec's plain one.</summary>
    internal sealed class SecretSession
    {
        public const string DhAlgorithm = "dh-ietf1024-sha256-aes128-cbc-pkcs7";
        public const string PlainAlgorithm = "plain";

        private readonly byte[]? key;

        private SecretSession(string path, string algorithm, byte[]? key)
        {
            Path = path;
            Algorithm = algorithm;
            this.key = key;
        }

        public string Path { get; }
        public string Algorithm { get; }

        public static async Task<SecretSession> OpenAsync(DBusConnection connection)
        {
            var exchange = DhExchange.Create();
            try
            {
                var (output, path) = await OpenRawAsync(connection, DhAlgorithm, (ref MessageWriter w) =>
                {
                    w.WriteSignature("ay");
                    w.WriteArray(exchange.PublicKey);
                }).ConfigureAwait(false);
                if (output.Type != VariantValueType.Array) throw new CryptographicException("the keyring sent no public key");
                return new SecretSession(path, DhAlgorithm, exchange.DeriveKey(output.GetArray<byte>()));
            }
            catch (DBusErrorReplyException error) when (error.ErrorName == "org.freedesktop.DBus.Error.NotSupported")
            {
                var (_, path) = await OpenRawAsync(connection, PlainAlgorithm, (ref MessageWriter w) => w.WriteVariantString("")).ConfigureAwait(false);
                return new SecretSession(path, PlainAlgorithm, null);
            }
        }

        private static Task<(VariantValue Output, string Path)> OpenRawAsync(DBusConnection connection, string algorithm, BodyWriter input) =>
            CallAsync(connection, ServicePath, ServiceInterface, "OpenSession", "sv", (ref MessageWriter w) =>
            {
                w.WriteString(algorithm);
                input(ref w);
            }, (m, _) =>
            {
                var reader = m.GetBodyReader();
                return (reader.ReadVariantValue(), reader.ReadObjectPathAsString());
            });

        public Task CloseAsync(DBusConnection connection) =>
            CallAsync(connection, Path, SessionInterface, "Close", null, null, (_, _) => true).ContinueWith(_ => { }, TaskScheduler.Default);

        public (byte[] Parameters, byte[] Value) Encrypt(string secret)
        {
            var plain = Encoding.UTF8.GetBytes(secret);
            try
            {
                if (key is null) return ([], (byte[])plain.Clone());
                using var aes = Aes.Create();
                aes.Key = key;
                var iv = RandomNumberGenerator.GetBytes(16);
                return (iv, aes.EncryptCbc(plain, iv, PaddingMode.PKCS7));
            }
            finally { CryptographicOperations.ZeroMemory(plain); }
        }

        public string Decrypt(byte[] parameters, byte[] value)
        {
            if (key is null) return Encoding.UTF8.GetString(value);
            if (parameters.Length != 16) throw new CryptographicException("unexpected secret parameters");
            using var aes = Aes.Create();
            aes.Key = key;
            var plain = aes.DecryptCbc(value, parameters, PaddingMode.PKCS7);
            try { return Encoding.UTF8.GetString(plain); }
            finally { CryptographicOperations.ZeroMemory(plain); }
        }
    }
}

/// <summary>
/// The Diffie-Hellman half of dh-ietf1024-sha256-aes128-cbc-pkcs7 (Secret Service API 0.2, "Transfer of Secrets"): the
/// 1024-bit MODP group of RFC 2409 (Second Oakley Group, generator 2); the shared value, big-endian and padded to the
/// prime's 128 bytes, is the input of HKDF-SHA256 with no salt and no info, and the first 16 bytes are the AES key.
/// </summary>
internal sealed class DhExchange
{
    internal static readonly BigInteger Prime = BigInteger.Parse(
        "00FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A08798E3404DD" +
        "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED" +
        "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE65381FFFFFFFFFFFFFFFF", System.Globalization.NumberStyles.HexNumber);
    internal const int Size = 128;

    private readonly BigInteger secret;

    private DhExchange(BigInteger secret)
    {
        this.secret = secret;
        PublicKey = ToBytes(BigInteger.ModPow(2, secret, Prime));
    }

    public byte[] PublicKey { get; }

    public static DhExchange Create()
    {
        // A random exponent in [2, p - 2]; 1024 random bits reduced modulo p - 3, shifted by 2.
        var raw = RandomNumberGenerator.GetBytes(Size);
        var value = new BigInteger(raw, isUnsigned: true, isBigEndian: true) % (Prime - 3) + 2;
        CryptographicOperations.ZeroMemory(raw);
        return new DhExchange(value);
    }

    internal static DhExchange FromSecret(BigInteger secret) => new(secret);

    public byte[] DeriveKey(byte[] peerPublic)
    {
        var peer = new BigInteger(peerPublic, isUnsigned: true, isBigEndian: true);
        if (peer <= 1 || peer >= Prime - 1) throw new CryptographicException("invalid peer public key");
        var shared = ToBytes(BigInteger.ModPow(peer, secret, Prime));
        try { return HKDF.DeriveKey(HashAlgorithmName.SHA256, shared, 16, [], []); }
        finally { CryptographicOperations.ZeroMemory(shared); }
    }

    /// <summary>Unsigned big-endian, left-padded with zeros to the prime's size.</summary>
    internal static byte[] ToBytes(BigInteger value)
    {
        var bytes = value.ToByteArray(isUnsigned: true, isBigEndian: true);
        if (bytes.Length == Size) return bytes;
        var padded = new byte[Size];
        bytes.CopyTo(padded, Size - bytes.Length);
        return padded;
    }
}
