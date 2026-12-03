using System.Net.Sockets;
using System.Text;

namespace AsterLink.Linux.Platform;

/// <summary>What starting the app found (handoff_linux.md 8.4).</summary>
public enum InstanceClaim
{
    /// <summary>This process is the only window of the user: it holds the lock and answers later starts.</summary>
    First,
    /// <summary>A window was already running and was asked to come forward: this process ends at once.</summary>
    Forwarded,
    /// <summary>A window holds the lock but did not answer in time (it is hanging or quitting slowly): this process ends.</summary>
    Unanswered,
    /// <summary>No private runtime directory ($XDG_RUNTIME_DIR): nothing to coordinate through, so this process just runs.</summary>
    Unavailable,
}

/// <summary>
/// One window per user (handoff_linux.md 8.4). The lock is an exclusive lock on $XDG_RUNTIME_DIR/asterlink/gui.lock
/// (the user's private runtime directory, 0700, emptied by logind when the user's last session ends); the holder listens on
/// gui.sock beside it. A second start finds the lock taken, connects to the socket, asks the running window to show itself
/// and ends. The lock dies with the process, so a crash never leaves a stale one; a leftover socket file is replaced by the
/// next holder. On Wayland the compositor may refuse to raise the window (focus-stealing prevention): it is shown and
/// activation is requested, which at least puts it in the task bar.
/// </summary>
public sealed class SingleInstance : IDisposable
{
    public const string LockName = "gui.lock";
    public const string SocketName = "gui.sock";
    private const string ShowRequest = "show\n";
    private const string Acknowledged = "ok\n";
    private static readonly TimeSpan AnswerWait = TimeSpan.FromSeconds(3);

    private readonly FileStream lockFile;
    private readonly Socket listener;
    private readonly string socketPath;
    private readonly Action activate;
    private readonly CancellationTokenSource stop = new();
    private int disposed;
    private int answered;

    private SingleInstance(FileStream lockFile, Socket listener, string socketPath, Action activate)
    {
        this.lockFile = lockFile;
        this.listener = listener;
        this.socketPath = socketPath;
        this.activate = activate;
        _ = AcceptLoopAsync();
    }

    /// <summary>How many show requests this window answered (the CI self-check reads it).</summary>
    public int Answered => Volatile.Read(ref answered);

    /// <summary>$XDG_RUNTIME_DIR/asterlink, or null when the variable is missing, relative, or not an existing directory.</summary>
    public static string? DefaultDirectory(Func<string, string?>? environment = null)
    {
        environment ??= Environment.GetEnvironmentVariable;
        var runtime = environment("XDG_RUNTIME_DIR");
        if (string.IsNullOrEmpty(runtime) || !Path.IsPathFullyQualified(runtime) || !Directory.Exists(runtime)) return null;
        return Path.Combine(runtime, "asterlink");
    }

    /// <summary>
    /// Becomes the one window, or asks the one that runs to show itself. <paramref name="activate"/> is called (on a worker
    /// thread) whenever a later start asks; <paramref name="patience"/> is how long a busy lock is retried (the previous window
    /// may be quitting).
    /// </summary>
    public static (InstanceClaim Claim, SingleInstance? Instance) Claim(string? directory, Action activate, TimeSpan? patience = null)
    {
        if (directory is null) return (InstanceClaim.Unavailable, null);
        if (!Prepare(directory)) return (InstanceClaim.Unavailable, null);
        var deadline = DateTime.UtcNow + (patience ?? TimeSpan.FromSeconds(5));
        var socketPath = Path.Combine(directory, SocketName);
        while (true)
        {
            if (TryLock(Path.Combine(directory, LockName)) is { } held)
            {
                try
                {
                    return (InstanceClaim.First, new SingleInstance(held, Listen(socketPath), socketPath, activate));
                }
                catch (Exception error) when (error is SocketException or IOException or UnauthorizedAccessException or PlatformNotSupportedException)
                {
                    // Holding the lock without a socket still keeps a second window out; later starts then wait and end.
                    held.Dispose();
                    return (InstanceClaim.Unavailable, null);
                }
            }
            if (AskToShow(socketPath)) return (InstanceClaim.Forwarded, null);
            if (DateTime.UtcNow >= deadline) return (InstanceClaim.Unanswered, null);
            Thread.Sleep(200);
        }
    }

    private static bool Prepare(string directory)
    {
        if (OperatingSystem.IsWindows()) return false;
        try
        {
            if (!Directory.Exists(directory))
                Directory.CreateDirectory(directory, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            var info = new DirectoryInfo(directory);
            if (info.LinkTarget is not null) return false; // never follow a link someone put in place of our directory
            File.SetUnixFileMode(directory, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            return true;
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or PlatformNotSupportedException)
        {
            return false;
        }
    }

    /// <summary>An exclusive advisory lock (flock) through .NET's FileShare.None, released when the process ends.</summary>
    private static FileStream? TryLock(string path)
    {
        if (OperatingSystem.IsWindows()) return null;
        try
        {
            return new FileStream(path, new FileStreamOptions
            {
                Mode = FileMode.OpenOrCreate,
                Access = FileAccess.ReadWrite,
                Share = FileShare.None,
                UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite,
            });
        }
        catch (IOException) { return null; }
        catch (UnauthorizedAccessException) { return null; }
    }

    private static Socket Listen(string path)
    {
        // Only the lock holder gets here, so a socket file at the path is a crashed window's leftover.
        if (File.Exists(path)) File.Delete(path);
        if (OperatingSystem.IsWindows()) throw new PlatformNotSupportedException();
        var socket = new Socket(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
        try
        {
            socket.Bind(new UnixDomainSocketEndPoint(path));
            File.SetUnixFileMode(path, UnixFileMode.UserRead | UnixFileMode.UserWrite);
            socket.Listen(4);
            return socket;
        }
        catch
        {
            socket.Dispose();
            throw;
        }
    }

    /// <summary>One request to the running window; true when it answered.</summary>
    public static bool AskToShow(string socketPath)
    {
        if (!File.Exists(socketPath)) return false;
        using var socket = new Socket(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
        try
        {
            socket.ReceiveTimeout = socket.SendTimeout = (int)AnswerWait.TotalMilliseconds;
            socket.Connect(new UnixDomainSocketEndPoint(socketPath));
            socket.Send(Encoding.ASCII.GetBytes(ShowRequest));
            var buffer = new byte[8];
            var read = socket.Receive(buffer);
            return Encoding.ASCII.GetString(buffer, 0, read) == Acknowledged;
        }
        catch (SocketException) { return false; }
    }

    private async Task AcceptLoopAsync()
    {
        while (!stop.IsCancellationRequested)
        {
            Socket client;
            try { client = await listener.AcceptAsync(stop.Token).ConfigureAwait(false); }
            catch (Exception error) when (error is OperationCanceledException or ObjectDisposedException or SocketException) { return; }
            _ = AnswerAsync(client);
        }
    }

    private async Task AnswerAsync(Socket client)
    {
        using (client)
        {
            try
            {
                using var limit = CancellationTokenSource.CreateLinkedTokenSource(stop.Token);
                limit.CancelAfter(AnswerWait);
                var buffer = new byte[16];
                var read = await client.ReceiveAsync(buffer, SocketFlags.None, limit.Token).ConfigureAwait(false);
                if (Encoding.ASCII.GetString(buffer, 0, read) != ShowRequest) return;
                Interlocked.Increment(ref answered);
                activate();
                await client.SendAsync(Encoding.ASCII.GetBytes(Acknowledged), SocketFlags.None, limit.Token).ConfigureAwait(false);
            }
            catch (Exception error) when (error is OperationCanceledException or SocketException or ObjectDisposedException) { }
        }
    }

    /// <summary>Stops answering and lets the next start become the window (also before reopening after an update).</summary>
    public void Dispose()
    {
        if (Interlocked.Exchange(ref disposed, 1) != 0) return;
        stop.Cancel();
        listener.Dispose();
        try { File.Delete(socketPath); }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException) { }
        lockFile.Dispose();
    }
}

/// <summary>
/// Whether the program file this process runs was replaced since it started (handoff_linux.md L7-05): apt, dnf, zypper and
/// the tar installer all put a new file in place (the old one is unlinked; a running program cannot be overwritten), so the
/// kernel then shows the process's executable as "(deleted)". A changed size or time of the path is the second sign.
/// </summary>
public sealed class SelfImage
{
    private readonly string? path;
    private readonly long length;
    private readonly DateTime written;
    private readonly Func<string?> readExeLink;

    public SelfImage(string? path, Func<string?>? readExeLink = null)
    {
        this.readExeLink = readExeLink ?? ReadProcSelfExe;
        this.path = path;
        if (path is null || !File.Exists(path)) return;
        var info = new FileInfo(path);
        length = info.Length;
        written = info.LastWriteTimeUtc;
    }

    /// <summary>This process's program, as it was at start.</summary>
    public static SelfImage Current { get; } = new(Clean(Environment.ProcessPath));

    public string? Path => path;

    public bool Replaced
    {
        get
        {
            if (path is null) return false;
            if (readExeLink() is { } link && link.EndsWith(" (deleted)", StringComparison.Ordinal)) return true;
            try
            {
                var info = new FileInfo(path);
                return info.Exists && (info.Length != length || info.LastWriteTimeUtc != written);
            }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException) { return false; }
        }
    }

    internal static string? Clean(string? processPath) =>
        processPath is not null && processPath.EndsWith(" (deleted)", StringComparison.Ordinal) ? processPath[..^" (deleted)".Length] : processPath;

    private static string? ReadProcSelfExe()
    {
        try { return new FileInfo("/proc/self/exe").LinkTarget; }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException) { return null; }
    }
}
