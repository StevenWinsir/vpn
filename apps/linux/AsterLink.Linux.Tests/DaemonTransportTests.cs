using AsterLink.Linux.Platform;
using AsterLink.Shared.Client;
using AsterLink.Shared.Ipc;
using AsterLink.Shared.Service;

namespace AsterLink.Linux.Tests;

public sealed class DaemonTransportTests
{
    private static DaemonEndpoint Endpoint(FakeDaemon daemon, string? api = null, string channel = "release") =>
        new(daemon.SocketPath, Path.Combine(daemon.Directory, "asterlinkd"), RequireRootServer: false, new Uri(api ?? FakeDaemon.ApiBase), channel);

    [Fact]
    public async Task Hello_comes_first_and_names_the_desktop_app_and_its_version()
    {
        await using var daemon = new FakeDaemon();
        var transport = new DaemonTransport(Endpoint(daemon), "1.0.0");
        await transport.StartAsync();

        var hello = Assert.Single(daemon.Received);
        Assert.Equal("daemon_hello", hello.Command);
        Assert.Equal("gui", hello.Payload!.Value.GetProperty("client").GetString());
        Assert.Equal("1.0.0", hello.Payload!.Value.GetProperty("app_version").GetString());
        Assert.Equal(FakeDaemon.DeviceId, transport.Hello!.DeviceId);
        Assert.Equal(FakeDaemon.DeviceId, new DaemonDeviceIdentity(transport).DeviceId());
        await transport.StopAsync();
    }

    [Fact]
    public async Task Commands_travel_on_the_same_connection_and_replies_are_matched()
    {
        await using var daemon = new FakeDaemon();
        var transport = new DaemonTransport(Endpoint(daemon), "1.0.0");
        var client = new CoreClient(transport, FakeDaemon.ApiBase, "release", "1.0.0");
        await client.StartAsync();
        var snapshot = await client.ReadSnapshotAsync();
        Assert.Equal("signed_out", snapshot.State);
        Assert.Equal(1, daemon.Connections);
        await transport.StopAsync();
        Assert.Single(daemon.Commands(IpcCommands.Shutdown));
    }

    [Theory]
    [InlineData("unauthorized")]
    [InlineData("peer_rejected")]
    [InlineData("version_mismatch")]
    [InlineData("connection_limit")]
    public async Task A_refused_hello_carries_the_daemons_code(string code)
    {
        await using var daemon = new FakeDaemon { RefuseHello = code };
        var transport = new DaemonTransport(Endpoint(daemon), "1.0.0");
        var error = await Assert.ThrowsAsync<CoreUnavailableException>(() => transport.StartAsync());
        Assert.Equal(code, error.Code);
        Assert.Null(transport.Hello);
    }

    [Fact]
    public async Task A_daemon_built_for_another_server_is_never_used()
    {
        // The password would go wherever the daemon logs in: a different API address is an incomplete installation.
        await using var daemon = new FakeDaemon();
        var transport = new DaemonTransport(Endpoint(daemon, api: "https://elsewhere.example.test/api/v1/client"), "1.0.0");
        var error = await Assert.ThrowsAsync<CoreUnavailableException>(() => transport.StartAsync());
        Assert.Equal(ServiceErrors.LoginTargetMismatch, error.Code);

        var other = new DaemonTransport(Endpoint(daemon, channel: "development"), "1.0.0");
        Assert.Equal(ServiceErrors.LoginTargetMismatch, (await Assert.ThrowsAsync<CoreUnavailableException>(() => other.StartAsync())).Code);
    }

    [Theory]
    [InlineData("component", "something-else")]
    [InlineData("device_id", "not-a-uuid")]
    public async Task An_unexpected_hello_is_rejected(string field, string value)
    {
        await using var daemon = new FakeDaemon();
        daemon.Hello[field] = value;
        var transport = new DaemonTransport(Endpoint(daemon), "1.0.0");
        Assert.Equal(ServiceErrors.ServerRejected, (await Assert.ThrowsAsync<CoreUnavailableException>(() => transport.StartAsync())).Code);
    }

    [Fact]
    public async Task A_missing_socket_says_not_installed_or_not_running()
    {
        var directory = Path.Combine(Path.GetTempPath(), "al-none-" + Guid.NewGuid().ToString("N")[..8]);
        var missing = new DaemonEndpoint(Path.Combine(directory, "control.sock"), Path.Combine(directory, "asterlinkd"), true, new Uri(FakeDaemon.ApiBase), "release");
        var transport = new DaemonTransport(missing, "1.0.0");
        Assert.Equal(ServiceErrors.ServiceNotInstalled, (await Assert.ThrowsAsync<CoreUnavailableException>(() => transport.StartAsync())).Code);

        Directory.CreateDirectory(directory);
        try
        {
            await File.WriteAllTextAsync(Path.Combine(directory, "asterlinkd"), "");
            var stopped = new DaemonTransport(missing with { RequireRootServer = false }, "1.0.0");
            Assert.Equal(ServiceErrors.ServiceNotRunning, (await Assert.ThrowsAsync<CoreUnavailableException>(() => stopped.StartAsync())).Code);
        }
        finally { Directory.Delete(directory, recursive: true); }
    }

    [Fact]
    public async Task A_connection_dropped_mid_command_is_a_lost_session()
    {
        await using var daemon = new FakeDaemon { HangUpOn = IpcCommands.ReadSnapshot };
        var transport = new DaemonTransport(Endpoint(daemon), "1.0.0");
        var lost = false;
        transport.Lost += () => lost = true;
        await transport.StartAsync();
        var error = await Assert.ThrowsAsync<CoreUnavailableException>(() => transport.SendAsync(IpcCommands.ReadSnapshot, 0, null));
        Assert.Equal(ServiceErrors.WorkerExited, error.Code);
        Assert.True(lost);
        Assert.True(ErrorText.IsWorkerLost(error.Code));
    }

    [Fact]
    public async Task The_root_check_refuses_a_socket_served_by_an_ordinary_user()
    {
        if (!OperatingSystem.IsLinux() || Environment.UserName == "root") return; // SO_PEERCRED is Linux only
        await using var daemon = new FakeDaemon();
        var transport = new DaemonTransport(Endpoint(daemon) with { RequireRootServer = true }, "1.0.0");
        Assert.Equal(ServiceErrors.ServerRejected, (await Assert.ThrowsAsync<CoreUnavailableException>(() => transport.StartAsync())).Code);
        Assert.Empty(daemon.Received); // not a byte was sent
    }

    [Fact]
    public async Task The_probe_closes_its_connection_and_reports_the_hello()
    {
        await using var daemon = new FakeDaemon();
        var probe = await App.DaemonPanel.Real(Endpoint(daemon), "1.0.0")();
        Assert.Equal(App.DaemonHealth.Ready, probe.Health);
        Assert.Single(daemon.Commands(IpcCommands.Shutdown));

        daemon.Hello["session_mode"] = "resident";
        daemon.Hello["owner_uid"] = 1001;
        Assert.Equal(App.DaemonHealth.OtherUser, (await App.DaemonPanel.Real(Endpoint(daemon), "1.0.0")()).Health);

        daemon.RefuseHello = "unauthorized";
        Assert.Equal(App.DaemonHealth.NoPermission, (await App.DaemonPanel.Real(Endpoint(daemon), "1.0.0")()).Health);
    }
}
