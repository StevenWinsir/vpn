using System.Net.Sockets;
using System.Text.Json;
using AsterLink.Shared.Client;
using AsterLink.Shared.Ipc;
using AsterLink.Shared.Service;
using AsterLink.Shared.Snapshot;

namespace AsterLink.Linux.Platform;

/// <summary>What daemon_hello answered (handoff_linux.md 6.3). Nothing in it is secret.</summary>
public sealed class DaemonHello
{
    public string Component { get; init; } = "";
    public string DaemonVersion { get; init; } = "";
    public int ProtocolVersion { get; init; }
    public string Channel { get; init; } = "";
    public string ApiBase { get; init; } = "";
    public string DeviceId { get; init; } = "";
    /// <summary>none, held (signed in by a desktop app) or resident (signed in by the command line), D5.</summary>
    public string SessionMode { get; init; } = "";
    public uint? OwnerUid { get; init; }
    public uint CallerUid { get; init; }
    public string CallerClient { get; init; } = "";
}

/// <summary>Where the daemon is and which values it must report. Tests point it at a temporary socket.</summary>
public sealed record DaemonEndpoint(string SocketPath, string DaemonProgram, bool RequireRootServer, Uri ApiBase, string Channel)
{
    public const string PackagedSocket = "/run/asterlink/control.sock";
    public const string PackagedDaemon = "/usr/libexec/asterlink/asterlinkd";

    public static DaemonEndpoint Packaged(Uri apiBase, string channel) => new(PackagedSocket, PackagedDaemon, true, apiBase, channel);
}

/// <summary>
/// The desktop app's one channel to the session: the daemon's control socket, /run/asterlink/control.sock (handoff_linux.md
/// 6.2). The first frame is daemon_hello with the role "gui", so the session this app signs in is held by this connection
/// (D5): when the connection closes (the app quits, the desktop session ends, the process dies), the daemon settles and signs
/// out, exactly as the Windows service does when the GUI's pipe closes.
///
/// Before a single byte is sent the other end is checked: the kernel's SO_PEERCRED must say the listening process runs as
/// root (only root can create the socket under the root-owned /run/asterlink, so this is defence in depth). After hello,
/// the API address and channel the daemon was built for must equal the ones this app was built for; a mismatch is an
/// incomplete installation, never a reason to send a password somewhere else.
/// </summary>
public sealed class DaemonTransport(DaemonEndpoint endpoint, string appVersion) : ICoreTransport
{
    /// <summary>A connect may take up to 90 s inside the Core; anything longer means the daemon is hung.</summary>
    public static readonly TimeSpan ReplyTimeout = TimeSpan.FromSeconds(120);
    private static readonly TimeSpan ConnectTimeout = TimeSpan.FromSeconds(5);

    private readonly SemaphoreSlim lifecycle = new(1, 1);
    private readonly SemaphoreSlim exchange = new(1, 1);
    private Socket? socket;
    private NetworkStream? stream;
    private int inFlight;

    /// <summary>The last successful hello (null before the first start).</summary>
    public DaemonHello? Hello { get; private set; }

    /// <summary>Raised (on a worker thread) once the connection is known to be gone: the daemon ended this app's session.</summary>
    public event Action? Lost;

    public async Task StartAsync(CancellationToken cancellationToken = default)
    {
        await lifecycle.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            if (stream is not null) return;
            var fresh = await OpenAsync(cancellationToken).ConfigureAwait(false);
            var freshStream = new NetworkStream(fresh, ownsSocket: true);
            try
            {
                var reply = await ExchangeAsync(freshStream, new IpcRequest
                {
                    RequestId = NewId(),
                    Command = "daemon_hello",
                    Payload = JsonSerializer.SerializeToElement(new Dictionary<string, string> { ["app_version"] = appVersion, ["client"] = "gui" }),
                }, ReplyTimeout, cancellationToken).ConfigureAwait(false);
                if (!reply.Ok)
                    throw new CoreUnavailableException(reply.Error?.Code is { Length: > 0 } code ? code : ServiceErrors.ServiceNotRunning, reply.Error?.Message ?? "");
                var hello = reply.Result is { } result ? result.Deserialize<DaemonHello>(SnapshotJson.Options) : null;
                if (hello is null || hello.Component != "asterlinkd" || !DeviceIds.IsValid(hello.DeviceId))
                    throw new CoreUnavailableException(ServiceErrors.ServerRejected, "unexpected daemon_hello reply");
                if (!SameTarget(hello)) throw new CoreUnavailableException(ServiceErrors.LoginTargetMismatch, "daemon built for another server");
                Hello = hello;
            }
            catch
            {
                await freshStream.DisposeAsync().ConfigureAwait(false);
                throw;
            }
            socket = fresh;
            stream = freshStream;
        }
        catch (Exception error) when (error is IOException or JsonException or IpcFrameException or SocketException)
        {
            throw new CoreUnavailableException(ServiceErrors.ServiceNotRunning, error.Message);
        }
        finally { lifecycle.Release(); }
    }

    public async Task<IpcResponse> SendAsync(string command, ulong generation, JsonElement? payload, CancellationToken cancellationToken = default)
    {
        await StartAsync(cancellationToken).ConfigureAwait(false);
        var current = stream ?? throw new CoreUnavailableException(ServiceErrors.WorkerExited, "not connected");
        Interlocked.Increment(ref inFlight);
        try
        {
            return await ExchangeAsync(current, new IpcRequest { RequestId = NewId(), Generation = generation, Command = command, Payload = payload },
                ReplyTimeout, cancellationToken).ConfigureAwait(false);
        }
        catch (Exception error) when (error is IOException or ObjectDisposedException or IpcFrameException or JsonException or SocketException or TimeoutException)
        {
            // The connection is no longer trustworthy (daemon restarted, frame violation, hang). Whatever it held is gone:
            // the daemon ends a held session when its connection closes.
            await DropAsync(current).ConfigureAwait(false);
            throw new CoreUnavailableException(error is TimeoutException ? ServiceErrors.WorkerUnresponsive : ServiceErrors.WorkerExited, error.Message);
        }
        finally { Interlocked.Decrement(ref inFlight); }
    }

    /// <summary>Ends this app's connection: the daemon settles and signs out the session it held (D5).</summary>
    public async Task StopAsync()
    {
        NetworkStream? current;
        await lifecycle.WaitAsync().ConfigureAwait(false);
        try { current = stream; stream = null; socket = null; }
        finally { lifecycle.Release(); }
        if (current is null) return;
        try
        {
            // With a command in flight the connection is busy; closing it is what ends that session.
            if (Volatile.Read(ref inFlight) == 0)
                await ExchangeAsync(current, new IpcRequest { RequestId = NewId(), Command = IpcCommands.Shutdown }, TimeSpan.FromSeconds(15), CancellationToken.None).ConfigureAwait(false);
        }
        catch (Exception error) when (error is IOException or ObjectDisposedException or OperationCanceledException or IpcFrameException or JsonException or SocketException or TimeoutException) { }
        finally { await current.DisposeAsync().ConfigureAwait(false); }
    }

    private bool SameTarget(DaemonHello hello) =>
        string.Equals(hello.ApiBase.TrimEnd('/'), endpoint.ApiBase.AbsoluteUri.TrimEnd('/'), StringComparison.Ordinal)
        && string.Equals(hello.Channel, endpoint.Channel, StringComparison.Ordinal);

    private async Task<Socket> OpenAsync(CancellationToken cancellationToken)
    {
        if (!File.Exists(endpoint.SocketPath) && !Directory.Exists(Path.GetDirectoryName(endpoint.SocketPath)))
        {
            var installed = File.Exists(endpoint.DaemonProgram);
            throw new CoreUnavailableException(installed ? ServiceErrors.ServiceNotRunning : ServiceErrors.ServiceNotInstalled, "control socket missing");
        }
        var fresh = new Socket(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
        try
        {
            using var limit = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            limit.CancelAfter(ConnectTimeout);
            try { await fresh.ConnectAsync(new UnixDomainSocketEndPoint(endpoint.SocketPath), limit.Token).ConfigureAwait(false); }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                throw new CoreUnavailableException(ServiceErrors.ServiceNotRunning, "the daemon did not accept the connection in time");
            }
            catch (SocketException error) when (error.SocketErrorCode == SocketError.AccessDenied)
            {
                // The socket exists but this user may not open it: not in the asterlink group (6.2).
                throw new CoreUnavailableException(DaemonCodes.Unauthorized, error.Message);
            }
            catch (SocketException error)
            {
                throw new CoreUnavailableException(File.Exists(endpoint.DaemonProgram) || !endpoint.RequireRootServer
                    ? ServiceErrors.ServiceNotRunning : ServiceErrors.ServiceNotInstalled, error.Message);
            }
            if (endpoint.RequireRootServer && PeerCredentials.Of(fresh) is not { Uid: 0 })
                throw new CoreUnavailableException(ServiceErrors.ServerRejected, "the control socket is not served by root");
            return fresh;
        }
        catch
        {
            fresh.Dispose();
            throw;
        }
    }

    /// <summary>One request, one reply (matched by request id), bounded in time. One exchange at a time per connection.</summary>
    private async Task<IpcResponse> ExchangeAsync(NetworkStream target, IpcRequest request, TimeSpan timeout, CancellationToken cancellationToken)
    {
        await exchange.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            using var limit = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            limit.CancelAfter(timeout);
            try
            {
                await IpcFrame.WriteAsync(target, IpcJson.SerializeRequest(request), limit.Token).ConfigureAwait(false);
                while (true)
                {
                    var frame = await IpcFrame.ReadAsync(target, IpcFrame.MaxFrame, limit.Token).ConfigureAwait(false);
                    var response = IpcJson.ParseResponse(frame);
                    if (response.RequestId == request.RequestId) return response;
                    // A reply to an earlier, abandoned request: not ours, keep reading.
                }
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                throw new TimeoutException("no reply from the daemon in time");
            }
        }
        catch (IpcFrameException error) when (error.Error == IpcFrameError.EndOfStream)
        {
            Lost?.Invoke();
            throw;
        }
        finally { exchange.Release(); }
    }

    private async Task DropAsync(NetworkStream dead)
    {
        await lifecycle.WaitAsync().ConfigureAwait(false);
        try
        {
            if (ReferenceEquals(stream, dead)) { stream = null; socket = null; }
        }
        finally { lifecycle.Release(); }
        try { await dead.DisposeAsync().ConfigureAwait(false); } catch (Exception error) when (error is IOException or ObjectDisposedException) { }
    }

    private static string NewId() => Guid.NewGuid().ToString("N");
}

/// <summary>The kernel's view of the other end of a Unix socket (SO_PEERCRED: pid, uid, gid). Linux only.</summary>
public readonly record struct PeerCredentials(int Pid, uint Uid, uint Gid)
{
    private const int SolSocket = 1;
    private const int SoPeerCred = 17;

    public static PeerCredentials? Of(Socket socket)
    {
        if (!OperatingSystem.IsLinux()) return null;
        var buffer = new byte[12];
        try
        {
            if (socket.GetRawSocketOption(SolSocket, SoPeerCred, buffer) != buffer.Length) return null;
        }
        catch (SocketException) { return null; }
        return new PeerCredentials(BitConverter.ToInt32(buffer, 0), BitConverter.ToUInt32(buffer, 4), BitConverter.ToUInt32(buffer, 8));
    }
}

/// <summary>The machine-level device id (handoff_linux.md 6.3): read from the daemon's hello, never invented here, so the
/// command line and the desktop app on one machine count as one device.</summary>
public sealed class DaemonDeviceIdentity(DaemonTransport transport) : IDeviceIdentity
{
    public string DeviceId() => transport.Hello?.DeviceId is { } id && DeviceIds.IsValid(id)
        ? id
        : throw new CoreUnavailableException(ServiceErrors.ServiceNotRunning, "no daemon_hello yet");
}
