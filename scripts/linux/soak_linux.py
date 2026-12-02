"""The long run of the installed package against the real backend (handoff_linux.md round 5, L5-04), used by
scripts/test-native-linux.py --suite soak-container (runner) and --suite soak (inside the machine).

The machine is the round-4 one (Ubuntu 24.04, systemd as PID 1, PostgreSQL) with the topology of round 2: the CUSTOMER's
installation is the real .deb made by scripts/package-native-linux.py (test daemon pinned to the backend billing world), installed
with apt; the backend is the billing world of backend/internal/api on a private PostgreSQL, its lines lead to the controlled
test node. The world's 'soak' account (64 GiB) signs in with the installed command line, connects, and for --soak-seconds:

  every minute  4 MiB down and 1 MiB up through the tunnel (timed), one name lookup by the system resolver, a sample of the
                command line's status, the server's ledger, the daemon's resident memory and open files
  all the time  an SSH-like session from a remote address to the server (inbound protection) keeps echoing

Checks (case ids):
  L5-04.connected   connected at every sample; the daemon never restarted (same process, no systemd restart)
  L5-04.throughput  every burst completed; the slowest is above 2 Mbit/s and above a tenth of the median (no collapse to
                    hundreds of kbit/s, docs/speed-troubleshooting.md: stability, not peak)
  L5-04.billing     the server's ledger grew throughout (no stretch of three samples without an accepted report) and, after
                    disconnecting, equals the command line's counters exactly at the line's rate
  L5-04.no_leak     the LAN resolver saw no query while connected, every request left through the node, the SSH-like session
                    survived, the network equals the snapshot from before connecting after disconnecting
  L5-04.resources   the daemon's resident memory in the last quarter is within 50 % of the first quarter (no steady growth)

The pull-request run is short (the workflow passes --soak-seconds 600); the manual run of linux.yml (soak_hours) is the full
one of about five hours, the longest a hosted job allows. A real 24-hour run on a fresh installation is R-07 (BLOCKED, no machine).
"""
import json
import os
import shutil
import statistics
import subprocess
import time
from pathlib import Path

import cli_suite as cs
import daemon_suite as ds
import netsim_suite as ns
import package_suite as ps
from daemon_suite import show, systemctl
from netsim_suite import NS_HOST, NS_OUT, sh, spawn, wait_for

MIB = 1 << 20
SAMPLE_SECONDS = 60
DOWN, UP = 4 * MIB, 1 * MIB


def build_tools(out: Path, arch, linux_native):
    """The round-4 tools (backend world, helpers) and the real .deb of this architecture (one version)."""
    tools = cs.build_tools(out, arch, linux_native)
    ps.build_packages(tools / 'packages', arch, versions=(ps.VERSIONS[0],), formats=('deb',), scratch=out / 'package-scratch')
    return tools


class Run(cs.Run):
    def __init__(self, args, record):
        super().__init__(args, record)
        self.seconds = int(args.soak_seconds)
        # The world must outlive the run (its default is one hour, the test binary's limit 85 minutes).
        self.world_timeout = '%dm' % (self.seconds // 60 + 90)
        os.environ['ASTERLINK_ANDROID_WORLD_MINUTES'] = str(self.seconds // 60 + 60)

    def install(self):
        """The customer's installation: the .deb with apt (the round-3 test drop-in puts the daemon in the server namespace)."""
        ds.DROPIN.parent.mkdir(parents=True, exist_ok=True)
        ds.DROPIN.write_text('# test only (scripts/linux/soak_linux.py): the daemon lives in the server namespace of the topology\n'
                             '[Service]\nNetworkNamespacePath=/run/netns/%s\n' % NS_HOST)
        label = {'x86_64': 'x64', 'aarch64': 'arm64'}[os.uname().machine]
        deb = self.tools / 'packages' / ps.VERSIONS[0] / ('AsterLink-%s-linux-%s.deb' % (ps.VERSIONS[0], label))
        done = ps.Manager('deb').install(deb)
        if done.returncode != 0:
            raise RuntimeError('apt-get install %s: %s' % (deb.name, (done.stdout + done.stderr)[-600:]))
        self.installed = deb.name

    def rss(self, pid):
        try:
            for line in Path('/proc/%s/status' % pid).read_text().splitlines():
                if line.startswith('VmRSS:'):
                    return int(line.split()[1])
        except OSError:
            pass
        return 0

    def fds(self, pid):
        try:
            return len(os.listdir('/proc/%s/fd' % pid))
        except OSError:
            return 0

    def lookup(self, n):
        code = 'import socket,sys\ntry:\n socket.getaddrinfo("soak-%d.example.test", 80)\n print("ok")\nexcept OSError as e:\n print("fail", e)' % n
        return sh('python3', '-c', code, ns=NS_HOST, check=False, timeout=30).stdout.strip()

    def soak(self):
        names = self.world['names']
        self.control('extend', user='soak', hours=self.seconds // 3600 + 3)
        exit_login, login = self.login('soak', as_user=None)
        exit_use, used = self.cli_json('use', names['dedicated'], user=None)
        before_net = self.topo.snapshot()
        resolv_before = Path('/etc/resolv.conf').read_text()
        state_before, ledger_before = self.state(as_user=None), self.control('ledger', user='soak')
        exit_connect, connected = self.cli_json('connect', timeout=200, user=None)
        unit = show('MainPID', 'NRestarts')
        pid = unit.get('MainPID')
        if exit_connect != 0 or connected.get('state') != 'connected':
            self.record('L5-04.connected', False, 'could not connect: login %d %s, use %d, connect %d %s' % (exit_login, login, exit_use, exit_connect, connected))
            return
        stop_file, report = self.out / 'soak-session.stop', self.out / 'soak-session.json'
        session = spawn(NS_OUT, 'python3', ns.NETSIM, 'echo-client', '--bind', ns.REMOTE4, '--connect', '%s:%d' % (ns.HOST4, ns.ECHO_PORT),
                        '--interval', '1', '--stop-file', stop_file, '--report', report, '--max-seconds', self.seconds + 900)
        self.processes.append(session)
        router_log = self.out / 'router-dns.log'
        router_before = len(router_log.read_text().splitlines())
        samples, began, n = [], time.time(), 0
        while time.time() - began < self.seconds:
            n += 1
            tick = time.time()
            got, sent = self.traffic(DOWN, UP)
            st = self.state(as_user=None)
            sample = {
                'n': n, 't': round(tick - began, 1), 'state': st.get('state'),
                'down_ok': bool(got.get('ok')) and got.get('bytes') == DOWN, 'down_seconds': got.get('seconds'),
                'down_mbit': round(DOWN * 8 / 1e6 / got['seconds'], 2) if got.get('ok') and got.get('seconds') else 0.0,
                'up_ok': bool(sent.get('ok')), 'up_mbit': round(UP * 8 / 1e6 / sent['seconds'], 2) if sent.get('ok') and sent.get('seconds') else 0.0,
                'client_up': st.get('upload_bytes', 0), 'client_down': st.get('download_bytes', 0),
                'ledger_units': self.control('ledger', user='soak').get('used_units', 0),
                'whoami': self.whoami(), 'lookup': self.lookup(n), 'rss_kib': self.rss(pid), 'fds': self.fds(pid),
                'pid': show('MainPID').get('MainPID'), 'restarts': show('NRestarts').get('NRestarts'),
            }
            samples.append(sample)
            with open(self.out / 'soak-samples.jsonl', 'a') as stream:
                stream.write(json.dumps(sample) + '\n')
            time.sleep(max(0.0, SAMPLE_SECONDS - (time.time() - tick)))
        router_after = len(router_log.read_text().splitlines())
        exit_disconnect, after = self.cli_json('disconnect', timeout=120, user=None)
        stop_file.write_text('')
        wait_for(lambda: report.exists(), 20)
        established = json.loads(report.read_text()) if report.exists() else {'survived': False, 'error': 'no report'}
        settled = self.state(as_user=None)
        ledger_after = self.control('ledger', user='soak')
        after_net = self.topo.snapshot()
        # /var/lib/asterlink's listing is part of the snapshot but is the daemon's data, not network state.
        problems = [line for line in ns.diff(before_net, after_net) if not line.startswith('state directory')]
        if Path('/etc/resolv.conf').read_text() != resolv_before:
            problems.append('/etc/resolv.conf differs after disconnecting')
        (self.out / 'soak-summary.json').write_text(json.dumps({'samples': len(samples), 'seconds': self.seconds, 'package': self.installed,
                                                                 'ledger_before': ledger_before, 'ledger_after': ledger_after,
                                                                 'state_before': state_before, 'settled': settled}, indent=2) + '\n')
        hours = (time.time() - began) / 3600

        bad_state = [s['n'] for s in samples if s['state'] != 'connected']
        same_process = all(s['pid'] == pid for s in samples) and all(s['restarts'] == unit.get('NRestarts') for s in samples)
        self.record('L5-04.connected', samples and not bad_state and same_process,
                    '%d samples over %.2f h with the installed package %s: connected at every sample%s; one daemon process (pid %s, systemd '
                    'restarts %s throughout)' % (len(samples), hours, self.installed, '' if not bad_state else ' EXCEPT %s' % bad_state[:10], pid,
                                                 unit.get('NRestarts')))
        speeds = [s['down_mbit'] for s in samples]
        failed = [s['n'] for s in samples if not (s['down_ok'] and s['up_ok'])]
        median = statistics.median(speeds) if speeds else 0
        slowest = min(speeds) if speeds else 0
        self.record('L5-04.throughput', samples and not failed and slowest >= 2.0 and slowest >= median / 10,
                    '%d bursts of %d MiB down and %d MiB up%s; download Mbit/s min %.1f, median %.1f, max %.1f; upload median %.1f' % (
                        len(samples), DOWN // MIB, UP // MIB, '' if not failed else ', FAILED in samples %s' % failed[:10], slowest, median,
                        max(speeds) if speeds else 0, statistics.median([s['up_mbit'] for s in samples]) if samples else 0))
        units = [ledger_before.get('used_units', 0)] + [s['ledger_units'] for s in samples]
        stalls, run = 0, 0
        for a, b in zip(units, units[1:]):
            run = run + 1 if b <= a else 0
            stalls = max(stalls, run)
        monotonic = all(b >= a for a, b in zip(units, units[1:]))
        up = settled.get('upload_bytes', 0) - state_before.get('upload_bytes', 0)
        down = settled.get('download_bytes', 0) - state_before.get('download_bytes', 0)
        server_up = ledger_after.get('upload_bytes', 0) - ledger_before.get('upload_bytes', 0)
        server_down = ledger_after.get('download_bytes', 0) - ledger_before.get('download_bytes', 0)
        charged = ledger_after.get('used_units', 0) - ledger_before.get('used_units', 0)
        self.record('L5-04.billing', monotonic and stalls < 3 and up > 0 and down > 0 and server_up == up and server_down == down and charged == (up + down) * 1000
                    and exit_disconnect == 0,
                    'the ledger never went back and never stood still for 3 samples in a row (longest %d); after disconnecting the command line shows '
                    '+%d up / +%d down, the server ledger +%d / +%d, charged %d units = (up + down) x 1000 = %d' % (
                        stalls, up, down, server_up, server_down, charged, (up + down) * 1000))
        tunnelled = [s['n'] for s in samples if not s['whoami'] or s['whoami'] == ns.HOST4]
        self.record('L5-04.no_leak', router_after == router_before and not tunnelled and established.get('survived') and not problems,
                    'the LAN resolver got %d queries during %d lookups; requests not through the node: %s; SSH-like session %s (%s lines); network '
                    'after disconnecting %s' % (
                        router_after - router_before, len(samples), tunnelled[:10] or 'none',
                        'kept' if established.get('survived') else 'BROKEN (%s)' % established.get('error'), established.get('echoed', '?'),
                        'equal to before connecting' if not problems else '; '.join(problems[:8])))
        quarter = max(1, len(samples) // 4)
        first = statistics.median([s['rss_kib'] for s in samples[:quarter]]) if samples else 0
        last = statistics.median([s['rss_kib'] for s in samples[-quarter:]]) if samples else 0
        fds = [s['fds'] for s in samples]
        self.record('L5-04.resources', samples and first > 0 and last <= first * 1.5,
                    'daemon resident memory: median %d KiB in the first quarter, %d KiB in the last (%+.0f %%), max %d KiB; open files %d..%d' % (
                        first, last, (last - first) * 100.0 / first if first else 0, max(s['rss_kib'] for s in samples) if samples else 0,
                        min(fds) if fds else 0, max(fds) if fds else 0))
        self.cli_json('logout', user=None)

    def run(self):
        self.out.mkdir(parents=True, exist_ok=True)
        self.topo = ns.Topology(self.out, self.tools, ipv6=False, node_v6=False, docker=False, private_etc=True)
        self.topo.node_seconds = self.seconds + 3600
        try:
            self.resolver()
            self.topo.up()
            self.install()
            systemctl('stop', 'asterlinkd')
            pg = self.start_postgres()
            if not self.start_world():
                self.record('soak.world', False, 'the backend world did not start: %s' % (self.out / 'world.log').read_text(errors='replace')[-1500:])
                return
            started = systemctl('start', 'asterlinkd', timeout=90)
            self.record('soak.setup', started.returncode == 0, 'topology up; %s installed with apt; PostgreSQL (%s) and the backend billing world on %s; '
                        'the daemon %s' % (self.installed, pg.parent.name, cs.API_BASE, 'running' if started.returncode == 0 else 'did NOT start'))
            if started.returncode == 0:
                self.soak()
        finally:
            systemctl('stop', 'asterlinkd', timeout=60)
            (self.out / 'asterlinkd-journal-full.txt').write_text(self.journal())
            try:
                self.control('stop')
            except Exception:  # noqa: BLE001
                pass
            for process in self.processes:
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
            pg_ctl = sorted(Path('/usr/lib/postgresql').glob('*/bin/pg_ctl'))
            if pg_ctl:
                subprocess.run(['runuser', '-u', 'postgres', '--', str(pg_ctl[-1]), '-D', str(cs.PG_DATA), '-m', 'fast', 'stop'], capture_output=True)
            self.topo.down()
            for secret in ('world.json', 'node-ready.json'):
                (self.out / secret).unlink(missing_ok=True)


def run_soak(args, record):
    import sys
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or not args.allow_network_changes or not args.tools:
        record('soak.prerequisites', False, 'Linux, root, --tools and --allow-network-changes inside the throw-away systemd machine', status='BLOCKED')
        return
    if Path('/proc/1/comm').read_text().strip() != 'systemd':
        record('soak.prerequisites', False, 'PID 1 is not systemd', status='BLOCKED')
        return
    Run(args, record).run()
