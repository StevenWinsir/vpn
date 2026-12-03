using AsterLink.Linux.Platform;

namespace AsterLink.Linux.Tests;

/// <summary>One window per user (handoff_linux.md 8.4) and the "program replaced by an update" sign (L7-05).</summary>
public sealed class InstanceTests
{
    private static string NewDirectory()
    {
        // Short: a Unix socket path is limited to about 100 bytes.
        var root = Path.Combine("/tmp", "al-si-" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(root);
        return root;
    }

    [Fact]
    public void Runtime_directory_is_xdg_runtime_dir_only_when_it_is_usable()
    {
        Assert.Null(SingleInstance.DefaultDirectory(_ => null));
        Assert.Null(SingleInstance.DefaultDirectory(_ => "relative/run"));
        Assert.Null(SingleInstance.DefaultDirectory(_ => "/nonexistent-" + Guid.NewGuid().ToString("N")));
        var tmp = Path.GetTempPath().TrimEnd('/');
        Assert.Equal(Path.Combine(tmp, "asterlink"), SingleInstance.DefaultDirectory(_ => tmp));
    }

    [Fact]
    public void A_second_start_asks_the_first_window_to_show_itself_and_ends()
    {
        if (OperatingSystem.IsWindows()) return;
        var root = NewDirectory();
        try
        {
            var directory = Path.Combine(root, "asterlink");
            var shown = 0;
            var (first, instance) = SingleInstance.Claim(directory, () => Interlocked.Increment(ref shown));
            Assert.Equal(InstanceClaim.First, first);
            Assert.NotNull(instance);
            Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute, File.GetUnixFileMode(directory));
            using (instance)
            {
                var (second, other) = SingleInstance.Claim(directory, () => { });
                Assert.Equal(InstanceClaim.Forwarded, second);
                Assert.Null(other);
                Assert.Equal(1, Volatile.Read(ref shown));
                Assert.Equal(1, instance!.Answered);
            }
            // Once the first window let go (quit, or reopening after an update), the next start is the window.
            var (again, next) = SingleInstance.Claim(directory, () => { });
            Assert.Equal(InstanceClaim.First, again);
            next!.Dispose();
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    [Fact]
    public void A_leftover_socket_of_a_crashed_window_is_replaced()
    {
        if (OperatingSystem.IsWindows()) return;
        var root = NewDirectory();
        try
        {
            var directory = Path.Combine(root, "asterlink");
            Directory.CreateDirectory(directory);
            File.WriteAllText(Path.Combine(directory, SingleInstance.SocketName), "stale");
            var (claim, instance) = SingleInstance.Claim(directory, () => { });
            Assert.Equal(InstanceClaim.First, claim);
            using (instance) Assert.True(SingleInstance.AskToShow(Path.Combine(directory, SingleInstance.SocketName)));
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    [Fact]
    public void A_busy_lock_without_an_answer_ends_the_start_instead_of_opening_a_second_window()
    {
        if (OperatingSystem.IsWindows()) return;
        var root = NewDirectory();
        try
        {
            var directory = Path.Combine(root, "asterlink");
            Directory.CreateDirectory(directory);
            using var held = new FileStream(Path.Combine(directory, SingleInstance.LockName), FileMode.OpenOrCreate, FileAccess.ReadWrite, FileShare.None);
            var (claim, instance) = SingleInstance.Claim(directory, () => { }, TimeSpan.FromMilliseconds(300));
            Assert.Equal(InstanceClaim.Unanswered, claim);
            Assert.Null(instance);
        }
        finally { Directory.Delete(root, recursive: true); }
    }

    [Fact]
    public void Without_a_runtime_directory_the_app_just_runs()
    {
        Assert.Equal(InstanceClaim.Unavailable, SingleInstance.Claim(null, () => { }).Claim);
    }

    [Fact]
    public void A_replaced_program_is_noticed()
    {
        var root = NewDirectory();
        try
        {
            var program = Path.Combine(root, "AsterLink");
            File.WriteAllText(program, "version one");
            string? link = program;
            var image = new SelfImage(program, () => link);
            Assert.False(image.Replaced);
            // What the kernel shows once a package manager put a new file in place of the running one.
            link = program + " (deleted)";
            Assert.True(image.Replaced);
            link = program;
            File.WriteAllText(program, "version two, longer");
            Assert.True(image.Replaced);
            Assert.Equal("/usr/lib/asterlink/gui/AsterLink", SelfImage.Clean("/usr/lib/asterlink/gui/AsterLink (deleted)"));
            Assert.False(new SelfImage(null).Replaced);
        }
        finally { Directory.Delete(root, recursive: true); }
    }
}
