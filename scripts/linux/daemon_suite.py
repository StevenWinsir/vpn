"""asterlinkd under real systemd (handoff_linux.md round 3), used by scripts/test-native-linux.py --suite systemd.

Runs as root INSIDE a throw-away machine whose PID 1 is systemd: a privileged systemd container on a CI runner
(--machine container) or a Rocky Linux 9 virtual machine with SELinux enforcing (--machine vm). Never on a real host.

The packaged unit (apps/linux/packaging/systemd/asterlinkd.service, hardening included) is installed unchanged; one test
drop-in adds NetworkNamespacePath=/run/netns/alp-host, so the daemon's network is the server namespace of the round-2
topology (scripts/linux/netsim_suite.py) and the machine's own network is never touched. The daemon is a test build of
the product binary whose pinned API is the miniature API (asterlink-daemontest api) on 127.0.0.1 of that namespace; the
engine is the real one and connects to the controlled node.

Checks (case ids):
  L3-02.*  start to READY (Type=notify), files and modes, effective hardening, connect and traffic, SIGTERM settles and
           restores the network before the timeout, a crash (SIGKILL) restarts the daemon with the network restored and
           the session gone
  L3-03.*  read_snapshot answered at once while a connect waits 20 seconds for its admission
  L3-04.*  D4 with real kernel credentials (root, the asterlink group, not installed program, unauthorized, owner_busy)
           and D5 (the desktop app's session ends with its connection; a command-line session does not)
  L3-05.*  (container) logind stand-in: the tail is settled and the lease released before the delay inhibitor is
           released, then disconnected; the inhibitor is taken again after waking
  L3-06.*  (vm) SELinux enforcing, the daemon's domain, no AVC denial during the whole run
  journal  no password, token, node secret or engine output in the journal
"""
import json
import os
import pwd
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import netsim_suite as ns
from netsim_suite import NS_HOST, OUT4, WEB4, sh, spawn, wait_for

ROOT = Path(__file__).resolve().parent.parent.parent
PACKAGING = ROOT / 'apps' / 'linux' / 'packaging'
UNIT = '/usr/lib/systemd/system/asterlinkd.service'
DROPIN = Path('/etc/systemd/system/asterlinkd.service.d/50-netsim.conf')
DAEMON = Path('/usr/libexec/asterlink/asterlinkd')
CLI, GUI = Path('/usr/bin/asterlink'), Path('/usr/lib/asterlink/gui/AsterLink')
STRAY = Path('/usr/local/bin/asterlink-copy')
POLKIT_ACTION = Path('/usr/share/polkit-1/actions/vip.asterlink.daemon.policy')
SOCKET = '/run/asterlink/control.sock'
STATE = Path('/var/lib/asterlink')
VERSION = '0.0.0-ci'
API_LISTEN = '127.0.0.1:18980'
API_BASE = 'http://%s/api/v1/client' % API_LISTEN
TOOLS = ('asterlinkd', 'asterlink-daemontest', 'asterlink-testnode', 'asterlink-trafficsink', 'asterlink-linuxnet')
NODE_A = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
EMAIL = 'linux-daemon@test.invalid'
USERS = {'alice': True, 'carol': True, 'bob': False}  # name: member of the asterlink group


def build_tools(out: Path, arch, linux_native):
    """The test build of the daemon (API pinned to the miniature API, development channel) and the helpers."""
    tools = out / 'tools'
    for name in TOOLS:
        flags = ''
        if name == 'asterlinkd':
            flags = '-X main.version=%s -X main.apiBase=%s -X main.channel=development' % (VERSION, API_BASE)
        built = linux_native.go_build(name, arch, tools / name, ldflags=flags, optimized=name == 'asterlinkd')
        if built.returncode != 0:
            raise RuntimeError('%s: %s' % (name, built.stderr[-800:]))
    return tools


def systemctl(*args, check=False, timeout=120):
    return subprocess.run(['systemctl', *args], capture_output=True, text=True, check=check, timeout=timeout)


def show(*props):
    out = systemctl('show', 'asterlinkd', '-p', ','.join(props)).stdout
    return dict(line.split('=', 1) for line in out.splitlines() if '=' in line)


class Client:
    """asterlink-daemontest client: one connection; requests go in as lines, responses come back by request_id."""

    def __init__(self, binary, kind='cli', version=VERSION, user=None, label='client'):
        command = [str(binary), 'client', '--socket', SOCKET, '--client', kind, '--app-version', version]
        if user:
            entry = pwd.getpwnam(user)
            command = ['setpriv', '--reuid', str(entry.pw_uid), '--regid', str(entry.pw_gid), '--init-groups', '--'] + command
        self.label = label
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.responses, self.closed, self.lock, self.next = {}, False, threading.Condition(), 0
        threading.Thread(target=self._read, daemon=True).start()
        self.hello = self.wait('hello', 15)

    def _read(self):
        for line in self.process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            with self.lock:
                if message.get('closed'):
                    self.closed = True
                else:
                    self.responses[message.get('request_id', '')] = message
                self.lock.notify_all()
        with self.lock:
            self.closed = True
            self.lock.notify_all()

    def wait(self, request_id, timeout):
        deadline = time.time() + timeout
        with self.lock:
            while request_id not in self.responses:
                remaining = deadline - time.time()
                if remaining <= 0 or (self.closed and request_id not in self.responses):
                    return {'ok': False, 'error': {'code': 'closed' if self.closed else 'timeout'}}
                self.lock.wait(min(remaining, 0.5))
            return self.responses.pop(request_id)

    def send(self, command, payload=None, generation=0):
        self.next += 1
        request_id = '%s-%d' % (self.label, self.next)
        body = {'request_id': request_id, 'protocol_version': 1, 'generation': generation, 'command': command}
        if payload is not None:
            body['payload'] = payload
        self.process.stdin.write(json.dumps(body) + '\n')
        self.process.stdin.flush()
        return request_id

    def call(self, command, payload=None, generation=0, timeout=120):
        return self.wait(self.send(command, payload, generation), timeout)

    def snapshot(self):
        reply = self.call('read_snapshot', timeout=15)
        return reply.get('result') or {}

    def close(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()


def code(reply):
    return (reply.get('error') or {}).get('code', '')


def action(reply):
    result = reply.get('result') or {}
    return code(reply) or ((result.get('action_error') or {}).get('code', ''))


class Run:
    def __init__(self, args, record):
        self.args, self.record = args, record
        self.out = Path(args.out).resolve()
        self.tools = Path(args.tools).resolve()
        self.password = os.urandom(12).hex()
        self.topo = None
        self.processes = []
        self.started = time.time()

    # ------------------------------------------------------------------------------------------- set-up
    def api_state(self):
        try:
            return json.loads((self.out / 'api-state.json').read_text())
        except (OSError, ValueError):
            return {}

    def set_admit_delay(self, seconds):
        (self.out / 'admit-delay').write_text('%s\n' % seconds)

    def install(self):
        for path in (DAEMON.parent, GUI.parent, DROPIN.parent, Path(UNIT).parent, CLI.parent, STRAY.parent):
            path.mkdir(parents=True, exist_ok=True)
        # Plain copies (no metadata, so no copied SELinux label), then the labels a package install would give them.
        installed = [(self.tools / 'asterlinkd', DAEMON, 0o755), (PACKAGING / 'systemd' / 'asterlinkd.service', Path(UNIT), 0o644)]
        if POLKIT_ACTION.parent.is_dir():
            installed.append((PACKAGING / 'polkit' / POLKIT_ACTION.name, POLKIT_ACTION, 0o644))
        nm = Path('/etc/NetworkManager/conf.d')
        if nm.is_dir():
            installed.append((PACKAGING / 'networkmanager' / '90-asterlink.conf', nm / '90-asterlink.conf', 0o644))
        # The front ends of a real installation are the command line and the desktop app; this test client stands in
        # for both at their installed paths, and once more at a path that is not installed.
        installed += [(self.tools / 'asterlink-daemontest', path, 0o755) for path in (CLI, GUI, STRAY)]
        for source, target, mode in installed:
            shutil.copyfile(source, target)
            os.chmod(target, mode)
        if shutil.which('restorecon'):
            subprocess.run(['restorecon', '-F'] + [str(target) for _, target, _ in installed] + [str(DAEMON.parent), str(GUI.parent)], capture_output=True)
        DROPIN.write_text('# test only (scripts/linux/daemon_suite.py): the daemon lives in the server namespace of the topology\n'
                          '[Service]\nNetworkNamespacePath=/run/netns/%s\n' % NS_HOST)
        if subprocess.run(['getent', 'group', 'asterlink'], capture_output=True).returncode != 0:
            subprocess.run(['groupadd', '--system', 'asterlink'], check=True)
        for user, member in USERS.items():
            if subprocess.run(['id', user], capture_output=True).returncode != 0:
                subprocess.run(['useradd', '--create-home', user] + (['-G', 'asterlink'] if member else []), check=True)
        systemctl('daemon-reload', check=True)

    def resolver(self):
        """The machine's /etc/resolv.conf is what the daemon sees (the drop-in joins only the network namespace): a static
        file naming the topology's router, which the daemon captures while connected (handoff_linux.md 5.4)."""
        subprocess.run(['umount', '/etc/resolv.conf'], capture_output=True)
        nm = Path('/etc/NetworkManager/conf.d')
        if nm.is_dir():
            (nm / '91-asterlink-test-dns.conf').write_text('[main]\ndns=none\nrc-manager=unmanaged\n')
            subprocess.run(['systemctl', 'reload-or-restart', 'NetworkManager'], capture_output=True)
        resolv = Path('/etc/resolv.conf')
        if resolv.is_symlink():
            resolv.unlink()
        resolv.write_text('nameserver %s\n' % ns.ROUTER_DNS)

    def start_api(self):
        self.set_admit_delay(0)
        env = dict(os.environ, ASTERLINK_TESTAPI_PASSWORD=self.password)
        process = spawn(NS_HOST, self.tools / 'asterlink-daemontest', 'api', '--listen', API_LISTEN, '--node-ready', self.out / 'node-ready.json',
                        '--node-server', OUT4, '--state-file', self.out / 'api-state.json', '--admit-delay-file', self.out / 'admit-delay',
                        env=env, log=open(self.out / 'api.log', 'w'))
        self.processes.append(process)
        return wait_for(lambda: (self.out / 'api-state.json').exists(), 15)

    def start_logind(self):
        systemctl('mask', '--now', 'systemd-logind.service')
        for name in ('logind.ready', 'logind.json', 'sleep-trigger'):
            (self.out / name).unlink(missing_ok=True)
        process = subprocess.Popen([str(self.tools / 'asterlink-daemontest'), 'logind', '--trigger', str(self.out / 'sleep-trigger'),
                                    '--report', str(self.out / 'logind.json'), '--ready', str(self.out / 'logind.ready')],
                                   stdout=open(self.out / 'logind.log', 'w'), stderr=subprocess.STDOUT)
        self.processes.append(process)
        return wait_for(lambda: (self.out / 'logind.ready').exists() or process.poll() is not None, 15) and process.poll() is None

    # ------------------------------------------------------------------------------------------- helpers
    def admitted(self, kind='cli', user=None, binary=None, label='c'):
        client = Client(binary or CLI, kind=kind, user=user, label=label)
        return client

    def sign_in(self, client):
        reply = client.call('login', {'email': EMAIL, 'password': self.password, 'api_base': API_BASE, 'channel': 'development',
                                      'device_id': client.hello['result']['device_id'], 'app_version': VERSION})
        return reply

    def select(self, client):
        if not wait_for(lambda: client.snapshot().get('catalog_revision'), 20):
            return {'error': {'code': 'no_catalog'}}
        snap = client.snapshot()
        return client.call('select_node', {'node_id': NODE_A, 'catalog_revision': snap['catalog_revision']}, snap['generation'])

    def connect(self, client):
        return client.call('connect', None, client.snapshot().get('generation', 0), timeout=150)

    def whoami(self):
        return sh('python3', ns.NETSIM, 'get', 'http://%s/whoami' % WEB4, ns=NS_HOST, check=False, timeout=30).stdout.strip()

    def download(self, size):
        out = sh('python3', ns.NETSIM, 'download', self.topo.sink_url(size), ns=NS_HOST, check=False, timeout=180).stdout
        try:
            return json.loads(out)
        except ValueError:
            return {'ok': False, 'error': out[-200:]}

    def wait_active(self, seconds=40):
        return wait_for(lambda: show('ActiveState', 'SubState').get('SubState') == 'running', seconds)

    def journal(self):
        return subprocess.run(['journalctl', '-u', 'asterlinkd', '-o', 'cat', '--no-pager', '--since', '@%d' % int(self.started)],
                              capture_output=True, text=True).stdout

    # ------------------------------------------------------------------------------------------- checks
    def l302_start(self):
        began = time.time()
        started = systemctl('start', 'asterlinkd', timeout=90)
        props = show('ActiveState', 'SubState', 'Type', 'StatusText', 'MainPID', 'NRestarts')
        self.record('L3-02.ready', started.returncode == 0 and props.get('SubState') == 'running' and props.get('StatusText') == 'idle',
                    'systemctl start returned %d after %.1f s (Type=%s; returns only after READY=1): %s, status %r, pid %s' % (
                        started.returncode, time.time() - began, props.get('Type'), props.get('SubState'), props.get('StatusText'), props.get('MainPID')))
        if started.returncode != 0:
            (self.out / 'start-failure.txt').write_text(started.stderr + '\n' + self.journal())
            return False
        modes = {}
        for path in (STATE, STATE / 'device-id', STATE / 'core', Path('/run/asterlink'), Path(SOCKET)):
            try:
                modes[str(path)] = oct(path.stat().st_mode & 0o7777)
            except OSError:
                modes[str(path)] = 'missing'
        want = {str(STATE): '0o755', str(STATE / 'device-id'): '0o644', str(STATE / 'core'): '0o700', '/run/asterlink': '0o755', SOCKET: '0o666'}
        self.record('L3-02.files', modes == want, 'modes %s (handoff_linux.md 6.6)' % modes)
        pid = props.get('MainPID', '0')
        status = Path('/proc/%s/status' % pid).read_text() if Path('/proc/%s/status' % pid).exists() else ''
        bounding = re.search(r'CapBnd:\s*([0-9a-f]+)', status)
        caps = int(bounding.group(1), 16) if bounding else -1
        names = {12: 'CAP_NET_ADMIN', 13: 'CAP_NET_RAW', 10: 'CAP_NET_BIND_SERVICE', 19: 'CAP_SYS_PTRACE'}
        held = sorted(name for bit, name in names.items() if caps >= 0 and caps & (1 << bit))
        others = caps & ~sum(1 << bit for bit in names) if caps >= 0 else -1
        seccomp = re.search(r'Seccomp:\s*(\d)', status)
        nnp = re.search(r'NoNewPrivs:\s*(\d)', status)
        self.record('L3-02.hardening', others == 0 and len(held) == 4 and seccomp and seccomp.group(1) == '2' and nnp and nnp.group(1) == '1',
                    'bounding set %s (nothing else), seccomp filter %s, no_new_privs %s' % (
                        held, seccomp.group(1) if seccomp else '?', nnp.group(1) if nnp else '?'))
        return True

    def l302_connect_and_stop(self):
        before = self.topo.snapshot()
        client = self.admitted(label='stop')
        login = self.sign_in(client)
        select = self.select(client)
        began = time.time()
        connect = self.connect(client)
        connected = action(connect) == '' and (connect.get('result') or {}).get('state') == 'connected'
        exit_seen = self.whoami()
        # Through the tunnel the web site sees the node's side of the topology, never the server itself (HOST4).
        self.record('L3-02.connect', connected and bool(exit_seen) and exit_seen != ns.HOST4,
                    'login %s, select %s, connect %s in %.1f s; the web site sees %r (the server itself is %s, so the request came '
                    'through the node)' % (action(login) or 'ok', action(select) or 'ok', action(connect) or 'ok', time.time() - began, exit_seen, ns.HOST4)
                    + ('' if connected else '; node log: %s' % (self.out / 'node.log').read_text(errors='replace').strip().splitlines()[-1:]))
        if not connected:
            client.close()
            return
        fetched = self.download(24 << 20)
        wait_for(lambda: self.api_state().get('download_bytes', 0) > 0, 15)
        mid = self.api_state()
        fetched2 = self.download(8 << 20)
        began = time.time()
        stopped = systemctl('stop', 'asterlinkd', timeout=60)
        took = time.time() - began
        state = self.api_state()
        after = self.topo.snapshot()
        problems = ns.diff(before, after)
        body = (fetched.get('bytes') or 0) + (fetched2.get('bytes') or 0)
        releases = state.get('releases') or []
        props = show('ExecStopPost', 'Result', 'ActiveState')
        settled = state.get('download_bytes', 0) >= body and state.get('download_bytes', 0) > mid.get('download_bytes', 0)
        self.record('L3-02.sigterm', stopped.returncode == 0 and took < 30 and settled and state.get('logouts') == 1 and state.get('active_leases') == 0
                    and releases and releases[-1]['reason'] == 'user' and not state.get('token_live'),
                    'systemctl stop took %.1f s (TimeoutStopSec=30); downloaded %d bytes through the tunnel, the API had %d mid-run and %d after '
                    'the stop (the tail was reported); lease released (%s), signed out (%d logout), result %s' % (
                        took, body, mid.get('download_bytes', 0), state.get('download_bytes', 0), releases[-1]['reason'] if releases else 'none',
                        state.get('logouts', 0), props.get('Result')))
        stop_post = re.search(r'status=(\d+)/', props.get('ExecStopPost', ''))
        self.record('L3-02.sigterm-network', not problems and bool(stop_post) and stop_post.group(1) == '0',
                    'rules, routes, nftables, resolv.conf and rp_filter equal the snapshot before connecting; ExecStopPost %s' % (
                        re.search(r'status=[^ ;]+', props.get('ExecStopPost', '')).group(0) if 'status=' in props.get('ExecStopPost', '') else 'not run')
                    if not problems else '; '.join(problems[:12]))
        client.close()

    def l302_crash(self):
        systemctl('start', 'asterlinkd', timeout=90)
        before = self.topo.snapshot()
        client = self.admitted(label='crash')
        self.sign_in(client)
        self.select(client)
        connect = self.connect(client)
        if (connect.get('result') or {}).get('state') != 'connected':
            self.record('L3-02.crash', False, 'could not connect before the crash: %s' % action(connect))
            client.close()
            return
        up = self.topo.snapshot()
        restarts, pid = int(show('NRestarts').get('NRestarts', '0')), show('MainPID').get('MainPID')
        logouts = self.api_state().get('logouts', 0)
        killed_at = time.time()
        systemctl('kill', '--kill-whom=main', '--signal=SIGKILL', 'asterlinkd')
        back = wait_for(lambda: int(show('NRestarts').get('NRestarts', '0')) > restarts and show('SubState').get('SubState') == 'running', 40)
        took = time.time() - killed_at
        client.close()
        after = self.topo.snapshot()
        problems = ns.diff(before, after)
        fresh = self.admitted(label='after-crash')
        snap = fresh.snapshot()
        new_pid = show('MainPID').get('MainPID')
        self.record('L3-02.crash', back and new_pid != pid and not problems and snap.get('state') == 'signed_out' and ns.diff(before, up),
                    'SIGKILL while connected: restarted in %.1f s (pid %s -> %s, NRestarts %d -> %s); network equal to before connecting (%d '
                    'differences while it was up); the new daemon has no session (%s), so the user signs in again; the killed session '
                    'was not signed out (%d logouts) and its lease lapses on the server (the same boundary as kill -9 elsewhere)' % (
                        took, pid, new_pid, restarts, show('NRestarts').get('NRestarts'), len(ns.diff(before, up)), snap.get('state'),
                        self.api_state().get('logouts', 0) - logouts) if not problems else '; '.join(problems[:12]))
        fresh.close()

    def l303_snapshot_during_connect(self):
        # Below the Core's 20-second per-request limit (apiclient.RequestTimeout): the admission itself must succeed.
        delay = 17
        owner = self.admitted(label='l303')
        self.sign_in(owner)
        self.select(owner)
        watcher = self.admitted(kind='gui', label='watch')
        self.set_admit_delay(delay)
        began = time.time()
        pending = owner.send('connect', None, owner.snapshot().get('generation', 0))
        worst, polls, states = 0.0, 0, set()
        while time.time() - began < delay + 60:
            with owner.lock:
                done = pending in owner.responses
            if done:
                break
            for client in (owner, watcher):
                t0 = time.time()
                snap = client.snapshot()
                worst = max(worst, time.time() - t0)
                polls += 1
                states.add(snap.get('state'))
            time.sleep(0.2)
        result = owner.wait(pending, 30)
        took = time.time() - began
        self.set_admit_delay(0)
        ok = (result.get('result') or {}).get('state') == 'connected' and took >= delay and worst < 1.0 and polls >= 40
        self.record('L3-03.snapshot', ok, '%d read_snapshot calls (same connection and a second one) during a %.1f s connect whose admission '
                    'waited %d s: slowest %.0f ms; states seen %s; connect ended %s' % (
                        polls, took, delay, worst * 1000, sorted(s for s in states if s), (result.get('result') or {}).get('state') or code(result)))
        owner.call('disconnect')
        owner.call('logout')
        owner.close()
        watcher.close()

    def l304_users_and_ownership(self):
        cases = []
        bob = Client(CLI, user='bob', label='bob')
        bob_hello = bob.hello
        cases.append(('not in the group, no desktop session', code(bob.hello) == 'unauthorized', code(bob.hello)))
        bob.close()
        stray = Client(STRAY, user='alice', label='stray')
        cases.append(('group member running a program that is not installed', code(stray.hello) == 'peer_rejected', code(stray.hello)))
        stray.close()
        liar = Client(CLI, kind='gui', user='alice', label='liar')
        cases.append(('the command line claiming to be the desktop app', code(liar.hello) == 'peer_rejected', code(liar.hello)))
        liar.close()
        old = Client(CLI, user='alice', version='0.0.0-old', label='old')
        cases.append(('a front end of another version', code(old.hello) == 'version_mismatch', code(old.hello)))
        old.close()
        alice = Client(CLI, user='alice', label='alice')
        login = self.sign_in(alice)
        cases.append(('group member signs in with the installed command line', alice.hello.get('ok') and action(login) == '',
                      'hello %s, login %s' % (alice.hello.get('ok'), action(login) or 'ok')))
        carol = Client(CLI, user='carol', label='carol')
        busy = carol.call('read_snapshot')
        cases.append(('another group member while alice owns the session', code(busy) == 'owner_busy', code(busy)))
        status = (carol.call('daemon_status').get('result') or {})
        cases.append(('daemon_status names the owner without the session', status.get('owner_uid') == pwd.getpwnam('alice').pw_uid
                      and status.get('session_mode') == 'resident', '%s/%s' % (status.get('session_mode'), status.get('owner_uid'))))
        carol.close()
        root = self.admitted(label='root')
        cases.append(('root may act on the session', (root.snapshot().get('user') or {}).get('email') == EMAIL, 'root read the session'))
        root.close()
        for name, ok, observed in cases:
            self.record('L3-04.peer: %s' % name, bool(ok), str(observed))

        # D5: a command-line session survives its connection and an attached desktop app; the desktop app's own session does not.
        self.select(alice)
        connect = self.connect(alice)
        alice.close()
        gui = Client(GUI, kind='gui', user='alice', label='alice-gui')
        attached = gui.snapshot().get('state')
        gui.close()
        time.sleep(1)
        check = Client(CLI, user='alice', label='alice-check')
        still = check.snapshot().get('state')
        logouts = self.api_state().get('logouts', 0)
        self.record('L3-04.resident', (connect.get('result') or {}).get('state') == 'connected' and attached == 'connected' and still == 'connected',
                    'command-line session connected; after the command line left and a desktop app attached and closed: %s (logouts %d)' % (still, logouts))
        check.call('logout')
        check.close()
        gui = Client(GUI, kind='gui', user='alice', label='alice-held')
        self.sign_in(gui)
        self.select(gui)
        held = self.connect(gui)
        before = self.api_state()
        gui.close()
        ended = wait_for(lambda: self.api_state().get('logouts', 0) > before.get('logouts', 0), 20)
        after = self.api_state()
        probe = self.admitted(label='after-held')
        state = probe.snapshot().get('state')
        probe.close()
        self.record('L3-04.held', (held.get('result') or {}).get('state') == 'connected' and ended and after.get('active_leases') == 0 and state == 'signed_out',
                    'desktop app session connected, then its connection closed: signed out %s, active leases %d, releases %s, daemon state %s' % (
                        ended, after.get('active_leases', -1), [r['reason'] for r in after.get('releases') or []][-2:], state))
        # The polkit GRANT needs an active local desktop session, which no CI machine has (re-test R-08; the decision logic is
        # unit-tested in TestPeerAuthorization). What a machine with polkit proves is the refusal: bob was asked about and denied.
        polkit = systemctl('is-active', 'polkit').stdout.strip() == 'active'
        if polkit:
            bob_uid = pwd.getpwnam('bob').pw_uid
            unanswered = 'polkit unavailable for uid %d' % bob_uid in self.journal()
            self.record('L3-04.polkit-refusal', not unanswered and code(bob_hello) == 'unauthorized',
                        'polkit is running and answered for uid %d (no active local session): %s' % (bob_uid, code(bob_hello)))

    def l305_sleep(self):
        client = self.admitted(label='sleep')
        self.sign_in(client)
        self.select(client)
        connect = self.connect(client)
        if (connect.get('result') or {}).get('state') != 'connected':
            self.record('L3-05.sleep', False, 'could not connect: %s' % action(connect))
            client.close()
            return
        self.download(4 << 20)
        before = self.api_state()
        (self.out / 'sleep-trigger').write_text('')
        if not wait_for(lambda: (self.out / 'logind.json').exists(), 30):
            self.record('L3-05.sleep', False, 'the logind stand-in wrote no report (see logind.log)')
            client.close()
            return
        report = json.loads((self.out / 'logind.json').read_text())
        state = self.api_state()
        snap = client.snapshot()
        releases = [r for r in state.get('releases') or [] if r['reason'] == 'lifecycle']
        released_at = report.get('released_at', '')
        order_ok = bool(releases) and releases[-1]['at'] <= released_at and state.get('last_report_at', '') <= released_at
        self.record('L3-05.sleep', report.get('active_delay_inhibitors_at_trigger') == 1 and report.get('released_in_time') and order_ok
                    and state.get('download_bytes', 0) >= before.get('download_bytes', 0) and snap.get('state') == 'ready'
                    and (snap.get('last_error') or {}).get('code') == 'lifecycle_reconfirmation_required',
                    'PrepareForSleep(true) with %d delay inhibitor held: released after %s ms (limit 5000); the lease was released as lifecycle at %s '
                    'and the last report arrived at %s, both before the inhibitor at %s; afterwards %s with %s' % (
                        report.get('active_delay_inhibitors_at_trigger', 0), report.get('release_after_ms'), releases[-1]['at'] if releases else 'never',
                        state.get('last_report_at'), released_at, snap.get('state'), (snap.get('last_error') or {}).get('code')))
        self.record('L3-05.wake', report.get('reacquired') and snap.get('state') != 'connected',
                    'after PrepareForSleep(false) the inhibitor was taken again (%s) and nothing reconnected (%s)' % (report.get('reacquired'), snap.get('state')))
        client.call('logout')
        client.close()

    def l306_selinux(self):
        mode = subprocess.run(['getenforce'], capture_output=True, text=True).stdout.strip() if shutil.which('getenforce') else 'absent'
        pid = show('MainPID').get('MainPID', '0')
        context = Path('/proc/%s/attr/current' % pid).read_text().strip('\x00\n') if Path('/proc/%s/attr/current' % pid).exists() else '?'
        label = subprocess.run(['ls', '-Z', str(DAEMON)], capture_output=True, text=True).stdout.split()
        # A service started from a bin_t program runs in unconfined_service_t; init_t would mean systemd did not switch domains
        # (the program's label is wrong for a service), which is what the first run found under /usr/lib/asterlink.
        self.record('L3-06.enforcing', mode == 'Enforcing' and ':unconfined_service_t:' in context, 'getenforce: %s; daemon domain %s; binary label %s' % (mode, context, label[0] if label else '?'))
        return mode

    def avc(self):
        denials = []
        log = Path('/var/log/audit/audit.log')
        if log.exists():
            for line in log.read_text(errors='replace').splitlines():
                stamp = re.search(r'msg=audit\((\d+)\.', line)
                if 'avc:' in line and 'denied' in line and stamp and int(stamp.group(1)) >= int(self.started) - 5:
                    denials.append(line)
        kernel = subprocess.run(['journalctl', '-k', '--no-pager', '-o', 'cat', '--since', '@%d' % int(self.started)], capture_output=True, text=True).stdout
        denials += [line for line in kernel.splitlines() if 'avc:' in line and 'denied' in line and line not in denials]
        (self.out / 'avc.txt').write_text('\n'.join(denials) + '\n')
        return denials

    def journal_scan(self):
        text = self.journal()
        (self.out / 'asterlinkd-journal.txt').write_text(text)
        node = json.loads((self.out / 'node-ready.json').read_text())
        secrets = {'password': self.password, 'node password': node.get('ss_password', '?'), 'e-mail': EMAIL, 'token': 'T000000'}
        found = [name for name, secret in secrets.items() if secret and secret in text]
        engine = [line for line in text.splitlines() if 'level=' in line or 'msg=' in line]
        self.record('journal.redacted', bool(text) and not found and not engine,
                    '%d journal lines; none carries the password, the node password, the e-mail address or a token; no engine output' % len(text.splitlines())
                    if not found and not engine else 'found %s; engine lines %d' % (found, len(engine)))

    # ------------------------------------------------------------------------------------------- driver
    def run(self):
        self.out.mkdir(parents=True, exist_ok=True)
        self.topo = ns.Topology(self.out, self.tools, ipv6=False, node_v6=False, docker=False, private_etc=True)
        try:
            # The machine's resolver first: `ip netns exec` binds each namespace's resolv.conf over /etc/resolv.conf, and
            # replacing that file (or unmounting Docker's bind mount) afterwards would take the node's resolver away.
            self.resolver()
            self.topo.up()
            self.install()
            if not self.start_api():
                self.record('systemd.api', False, 'the miniature API did not start (see api.log)')
                return
            sleep_test = self.args.machine == 'container'
            if sleep_test and not self.start_logind():
                self.record('L3-05.logind', False, 'the logind stand-in could not own org.freedesktop.login1 (see logind.log)')
                sleep_test = False
            self.record('systemd.setup', True, 'topology up, unit and test drop-in installed, API on %s, %s' % (
                API_LISTEN, 'logind stand-in owns org.freedesktop.login1' if sleep_test else 'real logind'))
            if not self.l302_start():
                return
            mode = self.l306_selinux() if self.args.machine == 'vm' else None
            phases = [self.l302_connect_and_stop, self.l302_crash, self.l303_snapshot_during_connect, self.l304_users_and_ownership]
            if sleep_test:
                phases.append(self.l305_sleep)
            for phase in phases + [self.journal_scan]:
                # One phase's failure is recorded and the run goes on: later phases and the AVC scan still give evidence.
                try:
                    if phase not in (self.journal_scan,) and show('SubState').get('SubState') != 'running':
                        systemctl('start', 'asterlinkd', timeout=90)
                    phase()
                except Exception as error:  # noqa: BLE001 - recorded as a failure of that phase
                    self.record('systemd.%s' % phase.__name__, False, 'the phase raised %s: %s' % (type(error).__name__, str(error)[:300]))
            if self.args.machine == 'vm':
                denials = self.avc()
                self.record('L3-06.avc', mode == 'Enforcing' and not denials,
                            'no AVC denial from the start of the run to its end (audit log and kernel journal)' if not denials
                            else '%d denial(s), first: %s' % (len(denials), denials[0][:400]))
        finally:
            systemctl('stop', 'asterlinkd', timeout=60)
            (self.out / 'asterlinkd-journal-full.txt').write_text(self.journal())
            for process in self.processes:
                process.kill()
            if self.args.machine == 'container':
                systemctl('unmask', 'systemd-logind.service')
            self.topo.down()


def run_systemd(args, record):
    import sys
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or not args.allow_network_changes or not args.tools:
        record('systemd.prerequisites', False, 'Linux, root, --tools and --allow-network-changes inside a throw-away systemd machine', status='BLOCKED')
        return
    pid1 = Path('/proc/1/comm').read_text().strip()
    if pid1 != 'systemd':
        record('systemd.prerequisites', False, 'PID 1 is %r, not systemd' % pid1, status='BLOCKED')
        return
    Run(args, record).run()
