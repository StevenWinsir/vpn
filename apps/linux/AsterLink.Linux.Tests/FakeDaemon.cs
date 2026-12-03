using System.Net.Sockets;
using System.Text.Json;
using AsterLink.Shared.Ipc;
using AsterLink.Shared.Snapshot;

namespace AsterLink.Linux.Tests;

/// <summary>
/// A scripted asterlinkd on a Unix socket in a temporary directory: it reads framed requests and answers each through a
/// delegate, recording what it received. Lets the real <see cref="AsterLink.Linux.Platform.DaemonTransport"/> be tested
/// byte for byte without root, systemd or a Core.
/// </summary>
internal sealed class FakeDaemon : IAsyncDisposable
{
    public const string ApiBase = "https://api.example.test/api/v1/client";
    public const string DeviceId = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";

    private readonly Socket listener = new(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
    private readonly CancellationTokenSource stop = new();
    private readonly List<Socket> clients = [];
    private readonly Task accepting;

    public FakeDaemon()
    {
        Directory = Path.Combine(Path.GetTempPath(), "al-d-" + Guid.NewGuid().ToString("N")[..8]);
        System.IO.Directory.CreateDirectory(Directory);
        SocketPath = Path.Combine(Directory, "control.sock");
        listener.Bind(new UnixDomainSocketEndPoint(SocketPath));
        listener.Listen(8);
        accepting = AcceptAsync();
    }

    public string Directory { get; }
    public string SocketPath { get; }
    public List<IpcRequest> Received { get; } = [];
    public int Connections { get; private set; }

    /// <summary>The hello result; change it to test what the app does with another daemon.</summary>
    public Dictionary<string, object?> Hello { get; } = new()
    {
        ["component"] = "asterlinkd", ["daemon_version"] = "1.0.0", ["protocol_version"] = IpcProtocol.Version, ["channel"] = "release",
        ["api_base"] = ApiBase, ["device_id"] = DeviceId, ["session_mode"] = "none", ["caller_uid"] = 1000, ["caller_client"] = "gui",
    };

    /// <summary>A refusal for daemon_hello (code), or null to accept.</summary>
    public string? RefuseHello { get; set; }

    /// <summary>Answers every other command; the default is the signed-out snapshot.</summary>
    public Func<IpcRequest, object?> Answer { get; set; } = _ => new { state = "signed_out", generation = 0, action_error = (object?)null };

    /// <summary>Close the connection instead of answering this command.</summary>
    public string? HangUpOn { get; set; }

    private async Task AcceptAsync()
    {
        while (!stop.IsCancellationRequested)
        {
            Socket client;
            try { client = await listener.AcceptAsync(stop.Token); }
            catch (Exception) { return; }
            lock (clients) clients.Add(client);
            Connections++;
            _ = ServeAsync(client);
        }
    }

    private async Task ServeAsync(Socket client)
    {
        await using var stream = new NetworkStream(client, ownsSocket: true);
        try
        {
            while (!stop.IsCancellationRequested)
            {
                var frame = await IpcFrame.ReadAsync(stream, IpcFrame.MaxFrame, stop.Token);
                var request = JsonSerializer.Deserialize<IpcRequest>(frame, SnapshotJson.Options)!;
                lock (Received) Received.Add(request);
                if (request.Command == HangUpOn) return;
                object reply = request.Command == "daemon_hello"
                    ? RefuseHello is { } code
                        ? new { request_id = request.RequestId, protocol_version = IpcProtocol.Version, ok = false, error = new { code, message = "refused" } }
                        : new { request_id = request.RequestId, protocol_version = IpcProtocol.Version, ok = true, result = Hello }
                    : new { request_id = request.RequestId, protocol_version = IpcProtocol.Version, ok = true, result = Answer(request) };
                await IpcFrame.WriteAsync(stream, JsonSerializer.SerializeToUtf8Bytes(reply), stop.Token);
                if (request.Command == IpcCommands.Shutdown) return;
            }
        }
        catch (Exception) { /* the client went away */ }
    }

    public IEnumerable<IpcRequest> Commands(string name)
    {
        lock (Received) return Received.Where(r => r.Command == name).ToList();
    }

    public async ValueTask DisposeAsync()
    {
        stop.Cancel();
        listener.Dispose();
        lock (clients) foreach (var c in clients) c.Dispose();
        try { await accepting; } catch (Exception) { }
        try { System.IO.Directory.Delete(Directory, recursive: true); } catch (IOException) { }
    }
}
