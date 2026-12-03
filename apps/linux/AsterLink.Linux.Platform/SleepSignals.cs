using Tmds.DBus.Protocol;

namespace AsterLink.Linux.Platform;

/// <summary>
/// logind's PrepareForSleep on the system bus (handoff_linux.md 5.10, 8.4): the desktop app's counterpart of Windows'
/// PowerModeChanged. The daemon itself settles and disconnects before the machine sleeps (it holds the delay inhibitor);
/// the window only needs to know when the machine woke up, to read the session again at once instead of at its next poll.
/// Without a system bus or logind (containers, some minimal systems) nothing is watched and nothing fails.
/// </summary>
public static class SleepSignals
{
    public const string Login1 = "org.freedesktop.login1";
    public const string Login1Path = "/org/freedesktop/login1";
    public const string Manager = "org.freedesktop.login1.Manager";

    /// <summary>
    /// Watches until the returned handle is disposed; <paramref name="changed"/> gets true before sleep and false after
    /// waking, on a worker thread. Null when there is no system bus to watch.
    /// </summary>
    public static async Task<IDisposable?> WatchAsync(Action<bool> changed, string? address = null)
    {
        var connection = await SessionBus.TryConnectAsync(TimeSpan.FromSeconds(2), address ?? DBusAddress.System).ConfigureAwait(false);
        if (connection is null) return null;
        try
        {
            var rule = new MatchRule
            {
                Type = MessageType.Signal,
                Sender = Login1,
                Path = Login1Path,
                Interface = Manager,
                Member = "PrepareForSleep",
            };
            await connection.AddMatchAsync(rule, static (Message message, object? _) => message.GetBodyReader().ReadBool(),
                (Notification<bool> notification) =>
                {
                    if (notification.HasValue) changed(notification.Value);
                }, emitOnCapturedContext: false, ObserverFlags.None, null).ConfigureAwait(false);
            return connection;
        }
        catch (Exception error) when (error is DBusExceptionBase or IOException or InvalidOperationException)
        {
            connection.Dispose();
            return null;
        }
    }
}
