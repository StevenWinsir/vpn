using Tmds.DBus.Protocol;

namespace AsterLink.Linux.Platform;

/// <summary>
/// The user's session bus, opened on demand. Every desktop fact this app reads (Secret Service, tray host) lives there.
/// When there is no session bus (a server, SSH without a desktop) the answer is "not available", never an exception.
/// </summary>
public static class SessionBus
{
    public const string BusName = "org.freedesktop.DBus";
    public const string BusPath = "/org/freedesktop/DBus";

    /// <summary>The address the library would use; null when this process has no session bus at all.</summary>
    public static string? Address => DBusAddress.Session;

    /// <summary>A new, connected session bus connection (the caller disposes it), or null when there is none.</summary>
    public static async Task<DBusConnection?> TryConnectAsync(TimeSpan timeout, string? address = null)
    {
        var target = address ?? Address;
        if (string.IsNullOrEmpty(target)) return null;
        var connection = new DBusConnection(target);
        try
        {
            var connect = connection.ConnectAsync().AsTask();
            if (await Task.WhenAny(connect, Task.Delay(timeout)).ConfigureAwait(false) != connect)
            {
                connection.Dispose();
                return null;
            }
            await connect.ConfigureAwait(false);
            return connection;
        }
        catch (Exception error) when (error is DBusExceptionBase or IOException or System.Net.Sockets.SocketException or InvalidOperationException or ArgumentException)
        {
            connection.Dispose();
            return null;
        }
    }

    /// <summary>org.freedesktop.DBus.NameHasOwner.</summary>
    public static Task<bool> NameHasOwnerAsync(DBusConnection connection, string name)
    {
        MessageBuffer Message()
        {
            using var writer = connection.GetMessageWriter();
            writer.WriteMethodCallHeader(BusName, BusPath, BusName, "NameHasOwner", "s");
            writer.WriteString(name);
            return writer.CreateMessage();
        }
        return connection.CallMethodAsync(Message(), (m, _) => m.GetBodyReader().ReadBool(), null);
    }

    /// <summary>org.freedesktop.DBus.ListActivatableNames contains <paramref name="name"/>.</summary>
    public static async Task<bool> IsActivatableAsync(DBusConnection connection, string name)
    {
        var names = await connection.ListActivatableServicesAsync().ConfigureAwait(false);
        return names.Contains(name);
    }

    /// <summary>org.freedesktop.DBus.Properties.Get, returned as the variant's value.</summary>
    public static Task<VariantValue> GetPropertyAsync(DBusConnection connection, string destination, string path, string @interface, string property)
    {
        MessageBuffer Message()
        {
            using var writer = connection.GetMessageWriter();
            writer.WriteMethodCallHeader(destination, path, "org.freedesktop.DBus.Properties", "Get", "ss");
            writer.WriteString(@interface);
            writer.WriteString(property);
            return writer.CreateMessage();
        }
        return connection.CallMethodAsync(Message(), (m, _) => m.GetBodyReader().ReadVariantValue(), null);
    }
}

/// <summary>
/// Whether a system tray host is present (handoff_linux.md 8.3): a StatusNotifierWatcher owns its name on the session bus
/// and reports a registered host. GNOME without the AppIndicator extension has neither, and then closing the window quits
/// the app instead of leaving an icon nobody can see.
/// </summary>
public static class TrayHost
{
    public const string WatcherName = "org.kde.StatusNotifierWatcher";
    public const string WatcherPath = "/StatusNotifierWatcher";

    public static async Task<bool> IsAvailableAsync(TimeSpan timeout, string? address = null)
    {
        using var connection = await SessionBus.TryConnectAsync(timeout, address).ConfigureAwait(false);
        if (connection is null) return false;
        try
        {
            var probe = Probe(connection);
            return await Task.WhenAny(probe, Task.Delay(timeout)).ConfigureAwait(false) == probe && await probe.ConfigureAwait(false);
        }
        catch (Exception error) when (error is DBusExceptionBase or IOException or InvalidOperationException)
        {
            return false;
        }
    }

    private static async Task<bool> Probe(DBusConnection connection)
    {
        if (!await SessionBus.NameHasOwnerAsync(connection, WatcherName).ConfigureAwait(false)) return false;
        try
        {
            var registered = await SessionBus.GetPropertyAsync(connection, WatcherName, WatcherPath, WatcherName, "IsStatusNotifierHostRegistered").ConfigureAwait(false);
            return registered.Type == VariantValueType.Bool && registered.GetBool();
        }
        catch (DBusErrorReplyException)
        {
            // A watcher without the property (some minimal ones): its name alone says a host is there.
            return true;
        }
    }
}

/// <summary>
/// One desktop notification (org.freedesktop.Notifications.Notify), used once to say where the window went after it was closed
/// to the tray (D6: once, never a dialog). Best effort: a desktop without a notification daemon simply shows nothing.
/// </summary>
public static class DesktopNotifications
{
    public const string Name = "org.freedesktop.Notifications";
    public const string Path = "/org/freedesktop/Notifications";

    public static async Task<bool> SendAsync(string summary, string body, string icon = "asterlink", string? address = null)
    {
        using var connection = await SessionBus.TryConnectAsync(TimeSpan.FromSeconds(2), address).ConfigureAwait(false);
        if (connection is null) return false;
        MessageBuffer Message()
        {
            using var writer = connection.GetMessageWriter();
            writer.WriteMethodCallHeader(Name, Path, Name, "Notify", "susssasa{sv}i");
            writer.WriteString("AsterLink");
            writer.WriteUInt32(0);
            writer.WriteString(icon);
            writer.WriteString(summary);
            writer.WriteString(body);
            writer.WriteArray(Array.Empty<string>());
            var hints = writer.WriteDictionaryStart();
            writer.WriteDictionaryEnd(hints);
            writer.WriteInt32(-1);
            return writer.CreateMessage();
        }
        try
        {
            var call = connection.CallMethodAsync(Message(), (m, _) => m.GetBodyReader().ReadUInt32(), null);
            return await Task.WhenAny(call, Task.Delay(TimeSpan.FromSeconds(3))).ConfigureAwait(false) == call && await call.ConfigureAwait(false) > 0;
        }
        catch (Exception error) when (error is DBusExceptionBase or IOException or InvalidOperationException) { return false; }
    }
}
