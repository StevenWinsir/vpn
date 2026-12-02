"""The asterlink command line and the complete server loop with billing (handoff_linux.md round 4), used by
scripts/test-native-linux.py --suite cli.

Runs as root INSIDE the throw-away systemd container of round 3 (an image that also carries PostgreSQL). Everything of
the round-3 systemd suite is reused: the topology (scripts/linux/netsim_suite.py), the packaged unit with its test drop-in
(the daemon's network is the topology's server namespace), the logind stand-in is not needed. What is new:

  * the REAL backend: the billing world of backend/internal/api (TestAndroidBillingWorld, a seeded Gin/PostgreSQL server on
    127.0.0.1:18980 of the server namespace, the private PostgreSQL on a Unix socket), whose lines point at the controlled
    test node; the daemon is a test build pinned to it (development channel, loopback HTTP);
  * the REAL command line, installed as /usr/bin/asterlink and run as root and as a member of the asterlink group;
  * asterlink-billtest on Linux (B01 exact ledger at two rates, B02 lost acknowledgement), before the daemon starts.

Checks (case ids):
  billtest.*  asterlink-billtest B01/B02 through the product engine in the server namespace (Linux support of the tool)
  L4-01.*     login -> lines -> select -> connect -> real traffic through the node -> disconnect; the server's ledger equals the
              client's counters exactly and charges (up + down) x rate at 1x and 0.5x; the sink saw the bodies
  L4-02.*     quota used up, plan ended, device limit (P01), full line (P02), reassignment (P03) as the command line shows them
  L4-03.*     remembered account: one automatic sign-in after an expiry (reconnecting the line), none after a second expiry at
              once, one attempt and no retry with a changed password; the remembered file is root-only (sealed when possible)
  L4-04.*     connect at start after a daemon restart; idle when switched off
  L4-05.*     no password or token in any process's arguments or environment, the journal or the command line's output
  L4-06.*     the exit codes of the table, each from the situation that produces it, on the real machine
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

import daemon_suite as ds
import netsim_suite as ns
from daemon_suite import CLI, GUI, STRAY, STATE, show, systemctl
from netsim_suite import NS_HOST, NS_OUT, OUT4, WEB4, SINK_PORT, sh, spawn, wait_for

ROOT = Path(__file__).resolve().parent.parent.parent
VERSION = '0.0.0-ci'
API_PORT = 18980
API_BASE = 'http://127.0.0.1:%d/api/v1/client' % API_PORT
WORLD = 'http://127.0.0.1:%d/__world/' % API_PORT
PG_DATA, PG_SOCK = Path('/var/lib/asterlink-test-pg'), Path('/run/asterlink-test-pg')
TOOLS = ('asterlinkd', 'asterlink', 'asterlink-daemontest', 'asterlink-testnode', 'asterlink-trafficsink', 'asterlink-linuxnet', 'asterlink-billtest')
DEVICE_BILLTEST = '6f9619ff-8b86-4d01-b42d-00cf4fc964ff'
UNATTENDED = STATE / 'unattended'
MIB = 1 << 20


def build_tools(out: Path, arch, linux_native):
    """The daemon pinned to the world's API, the command line (and an older one for version_mismatch), the helpers, and the
    backend world compiled as a test binary (run inside the machine, which has no Go)."""
    tools = out / 'tools'
    for name in TOOLS:
        flags = ''
        if name == 'asterlinkd':
            flags = '-X main.version=%s -X main.apiBase=%s -X main.channel=development' % (VERSION, API_BASE)
        elif name == 'asterlink':
            flags = '-X main.version=%s' % VERSION
        built = linux_native.go_build(name, arch, tools / name, ldflags=flags, optimized=name in ('asterlinkd', 'asterlink'))
        if built.returncode != 0:
            raise RuntimeError('%s: %s' % (name, built.stderr[-800:]))
    built = linux_native.go_build('asterlink', arch, tools / 'asterlink-old', ldflags='-X main.version=0.0.0-old', optimized=True)
    if built.returncode != 0:
        raise RuntimeError('asterlink-old: %s' % built.stderr[-800:])
    world = subprocess.run(['go', 'test', '-c', '-o', str(tools / 'backend-world.test'), './internal/api'], cwd=ROOT / 'backend',
                           capture_output=True, text=True, env=dict(os.environ, CGO_ENABLED='0', GOOS='linux', GOARCH=arch, GOFLAGS='-buildvcs=false'))
    if world.returncode != 0:
        raise RuntimeError('backend world: %s' % (world.stdout + world.stderr)[-1200:])
    return tools


class Run(ds.Run):
    """The round-3 machine set-up with the real backend and the real command line."""

    def __init__(self, args, record):
        super().__init__(args, record)
        self.world = {}
        self.secrets = set()
        self.cli_outputs = []
        self.scan_hits = []
        self.candidates = set()
        self.scanning = False

    # ------------------------------------------------------------------------------------------- set-up
    def install(self):
        super().install()
        # The real command line at its installed path (round 3 put the test client there); the test client stays the
        # stand-in for the desktop app and for a program that is not installed.
        shutil.copyfile(self.tools / 'asterlink', CLI)
        os.chmod(CLI, 0o755)

    def start_postgres(self):
        bins = sorted(Path('/usr/lib/postgresql').glob('*/bin/initdb'))
        if not bins:
            raise RuntimeError('PostgreSQL is not installed in the machine image')
        pg = bins[-1].parent
        for path in (PG_DATA, PG_SOCK):
            shutil.rmtree(path, ignore_errors=True)
            path.mkdir(parents=True)
            shutil.chown(path, 'postgres', 'postgres')
        run = lambda *c: subprocess.run(['runuser', '-u', 'postgres', '--'] + [str(x) for x in c], capture_output=True, text=True,
                                        env=dict(os.environ, LC_ALL='C', LANG='C'))
        init = run(pg / 'initdb', '-D', PG_DATA, '-U', 'postgres', '--auth-local=trust', '--auth-host=reject', '--no-locale', '-E', 'UTF8')
        if init.returncode != 0:
            raise RuntimeError('initdb: ' + init.stderr[-600:])
        started = run(pg / 'pg_ctl', '-D', PG_DATA, '-l', PG_DATA / 'postgres.log', '-o', "-k %s -c listen_addresses=''" % PG_SOCK, '-w', 'start')
        if started.returncode != 0:
            raise RuntimeError('pg_ctl: ' + started.stderr[-600:] + (PG_DATA / 'postgres.log').read_text(errors='replace')[-600:])
        return pg

    def start_world(self):
        world_file = self.out / 'world.json'
        world_file.unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(('SMTP_', 'AUTH_MAIL_', 'REGISTRATION_', 'PAYMENT_'))}
        env.update(NATIVE_TEST_DSN='host=%s user=postgres dbname=postgres sslmode=disable' % PG_SOCK, RUN_DB_TESTS='0',
                   ASTERLINK_ANDROID_BILLING_WORLD=str(world_file), ASTERLINK_ANDROID_WORLD_PORT=str(API_PORT),
                   ASTERLINK_ANDROID_TESTNODE=str(self.out / 'node-ready.json'), ASTERLINK_ANDROID_NODE_HOST=OUT4,
                   ASTERLINK_ANDROID_SINK='http://%s:%d' % (WEB4, SINK_PORT), ASTERLINK_ANDROID_SINK_TOKEN=self.topo.token)
        command = [ns.IP, 'netns', 'exec', NS_HOST, str(self.tools / 'backend-world.test'), '-test.run', '^TestAndroidBillingWorld$', '-test.v',
                   '-test.count=1', '-test.timeout=%s' % getattr(self, 'world_timeout', '85m')]
        process = subprocess.Popen(command, cwd=ROOT / 'backend' / 'internal' / 'api', env=env, stdout=open(self.out / 'world.log', 'w'),
                                   stderr=subprocess.STDOUT)
        self.processes.append(process)
        if not wait_for(lambda: (world_file.exists() and world_file.stat().st_size > 0) or process.poll() is not None, 180):
            return False
        if process.poll() is not None:
            return False
        self.world = json.loads(world_file.read_text())
        self.secrets.add(self.world['password'])
        return True

    def control(self, action, **body):
        # The body goes on standard input: the 'password' control carries a test password, and L4-05 scans every process's
        # arguments for it (the first run on main caught this helper when the body was still an argument).
        out = sh('python3', ns.NETSIM, 'post', WORLD + action, '--data', '-', ns=NS_HOST, check=False, timeout=90, input=json.dumps(body)).stdout
        try:
            return json.loads(out)
        except ValueError:
            return {'http_error': 'no answer', 'body': out[-300:]}

    def email(self, user):
        return self.world['emails'][user]

    # ------------------------------------------------------------------------------------------- command line
    def cli(self, *args, stdin=None, user='alice', binary=None, timeout=180):
        """Runs the installed command line (as a group member by default) and returns (exit, stdout, stderr)."""
        command = [str(binary or CLI)] + [str(a) for a in args]
        if user:
            entry = pwd.getpwnam(user)
            command = ['setpriv', '--reuid', str(entry.pw_uid), '--regid', str(entry.pw_gid), '--init-groups', '--'] + command
        run = subprocess.run(command, input=stdin, capture_output=True, text=True, timeout=timeout, env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'})
        self.cli_outputs.append(run.stdout + run.stderr)
        return run.returncode, run.stdout, run.stderr

    def cli_json(self, *args, **kwargs):
        exit_code, out, err = self.cli(*args, '--json', **kwargs)
        try:
            return exit_code, json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
        except ValueError:
            return exit_code, {'unparsed': out[-300:], 'stderr': err[-300:]}

    def login(self, user, remember=False, password=None, as_user='alice'):
        args = ['login', '--email', self.email(user), '--password-stdin'] + (['--remember'] if remember else [])
        return self.cli_json(*args, stdin=(password or self.world['password']) + '\n', user=as_user)

    def state(self, as_user='alice'):
        return self.cli_json('status', user=as_user)[1]

    def wait_state(self, predicate, seconds, as_user='alice'):
        last = {}

        def check():
            nonlocal last
            last = self.state(as_user)
            return predicate(last)
        ok = wait_for(check, seconds, step=1.0)
        return ok, last

    def traffic(self, down, up):
        """Bodies through the tunnel from the server namespace (an ordinary program of the machine)."""
        got = sh('python3', ns.NETSIM, 'download', self.topo.sink_url(down), '--timeout', '300', ns=NS_HOST, check=False, timeout=320).stdout
        sent = sh('python3', ns.NETSIM, 'upload', 'http://%s:%d/up?t=%s' % (WEB4, SINK_PORT, self.topo.token), '--bytes', str(up), ns=NS_HOST,
                  check=False, timeout=320).stdout if up else '{"ok": true, "bytes": 0}'
        try:
            return json.loads(got), json.loads(sent)
        except ValueError:
            return {'ok': False, 'error': got[-200:]}, {'ok': False, 'error': sent[-200:]}

    def sink(self):
        text = sh('python3', ns.NETSIM, 'get', 'http://%s:%d/stats?t=%s' % (WEB4, SINK_PORT, self.topo.token), ns=NS_OUT, check=False).stdout
        try:
            return json.loads(text)
        except ValueError:
            return {}

    def journal_text(self):
        return self.journal()

    # ------------------------------------------------------------------------------------------- L4-05 scanner
    def scan_processes(self):
        """Every 0.2 s: every process's arguments and environment must hold no password; token-shaped strings are collected
        and checked against the world's issued tokens at the end (no token ever leaves the world)."""
        shape = re.compile(r'(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])')
        samples = 0
        while self.scanning:
            for proc in Path('/proc').iterdir():
                if not proc.name.isdigit():
                    continue
                try:
                    environ = (proc / 'environ').read_bytes().decode(errors='replace')
                except OSError:
                    environ = ''
                if 'ASTERLINK_BILL_PASSWORD=' in environ:
                    continue  # the acceptance tool (and its transfer child) takes its test account from the environment by design
                for part in ('cmdline', 'environ'):
                    try:
                        data = (proc / part).read_bytes().decode(errors='replace')
                    except OSError:
                        continue
                    for secret in list(self.secrets):
                        if secret and secret in data:
                            # Which process, with every secret masked, so the report names the culprit without repeating it.
                            shown = ' '.join(data.split('\x00')[:4])
                            for s in self.secrets:
                                shown = shown.replace(s, '<secret>') if s else shown
                            self.scan_hits.append('%s of pid %s (%s)' % (part, proc.name, shown[:160]))
                    self.candidates.update(shape.findall(data))
            ps = subprocess.run(['ps', '-eo', 'args'], capture_output=True, text=True).stdout
            ps = '\n'.join(line for line in ps.splitlines() if 'asterlink-billtest' not in line)
            for secret in list(self.secrets):
                if secret and secret in ps:
                    line = next((l for l in ps.splitlines() if secret in l), '')
                    for s in self.secrets:
                        line = line.replace(s, '<secret>') if s else line
                    self.scan_hits.append('ps output (%s)' % line[:160])
            samples += 1
            self.samples = samples
            time.sleep(0.2)

    # ------------------------------------------------------------------------------------------- phases
    def billtest(self):
        """asterlink-billtest on Linux (handoff_linux.md round 4): the production Manager and engine in the server namespace,
        the real API and ledger, the controlled node and sink. Runs while the daemon is stopped (one TUN per machine)."""
        report = self.out / 'billtest'
        shutil.rmtree(report, ignore_errors=True)
        env = dict(os.environ, ASTERLINK_BILL_API_BASE=API_BASE, ASTERLINK_BILL_EMAIL=self.email('idle'), ASTERLINK_BILL_PASSWORD=self.world['password'],
                   ASTERLINK_BILL_SINK='http://%s:%d' % (WEB4, SINK_PORT), ASTERLINK_BILL_SINK_TOKEN=self.topo.token, ASTERLINK_BILL_DEVICE_ID=DEVICE_BILLTEST)
        names = self.world['names']
        began = time.time()
        run = subprocess.run([ns.IP, 'netns', 'exec', NS_HOST, str(self.tools / 'asterlink-billtest'), '--allow-network-changes', '--ack-loss',
                              '--nodes', '%s,%s' % (names['dedicated'], names['ordinary']), '--upload-mib', '8', '--download-mib', '32',
                              '--max-seconds', '900', '--output', str(report)], env=env, capture_output=True, text=True, timeout=960)
        (self.out / 'billtest.log').write_text(run.stdout + run.stderr)
        data = report / 'billing-report.json'
        if not data.exists():
            self.record('billtest.run', False, 'no report (exit %d): %s' % (run.returncode, (run.stdout + run.stderr)[-800:]))
            return
        result = json.loads(data.read_text())
        for case in result.get('cases', []):
            status = {'pass': 'PASS', 'fail': 'FAIL', 'blocked': 'BLOCKED'}.get(case.get('result'), 'FAIL')
            self.record('billtest.%s' % case.get('case_id'), status == 'PASS', str(case.get('observed', case.get('detail', '')))[:600], status=status)
        self.record('billtest.run', run.returncode == 0, 'asterlink-billtest exit %d in %.0f s on %s; report %s' % (
            run.returncode, time.time() - began, (result.get('machine') or {}).get('system', '?'), data))

    def l406_before_start(self):
        exit_code, answer = self.cli_json('status')
        self.record('L4-06.daemon_unreachable', exit_code == 7 and answer.get('code') == 'daemon_unreachable' and set(answer) == {'ok', 'code', 'exit'},
                    'daemon stopped: `asterlink status --json` exit %d, %s' % (exit_code, answer))
        exit_code, out, err = self.cli('status')
        self.record('L4-06.daemon_unreachable_text', exit_code == 7 and '后台服务未运行' in err, 'text mode: exit %d, %r' % (exit_code, err.strip()))

    def l406_basics(self):
        cases = []
        exit_code, out, _ = self.cli('version')
        cases.append(('version', exit_code == 0 and out.strip() == 'AsterLink ' + VERSION, '%d %r' % (exit_code, out.strip())))
        exit_code, answer = self.cli_json('frobnicate')
        cases.append(('usage', exit_code == 2 and answer.get('code') == 'usage', '%d %s' % (exit_code, answer)))
        exit_code, answer = self.cli_json('login', '--email', 'x@example.invalid', '--password', 'on-the-command-line')
        cases.append(('usage: a password option does not exist', exit_code == 2 and answer.get('code') == 'usage', '%d %s' % (exit_code, answer)))
        exit_code, answer = self.cli_json('nodes')
        cases.append(('not_signed_in', exit_code == 3 and answer.get('code') == 'not_signed_in', '%d %s' % (exit_code, answer)))
        exit_code, answer = self.cli_json('status', user='bob')
        cases.append(('permission: not in the group', exit_code == 4 and answer.get('code') == 'unauthorized', '%d %s' % (exit_code, answer)))
        exit_code, answer = self.cli_json('login', '--email', self.email('meter'), '--password-stdin', stdin='wrong-password\n')
        cases.append(('refused: wrong password', exit_code == 5 and answer.get('code') == 'invalid_credentials', '%d %s' % (exit_code, answer)))
        exit_code, answer = self.cli_json('login', '--email', self.email('meter'), '--password-stdin', stdin='\n')
        cases.append(('usage: empty password', exit_code == 2 and answer.get('code') == 'password_required', '%d %s' % (exit_code, answer)))
        exit_code, answer = self.cli_json('login', '--email', self.email('meter'), stdin='')
        cases.append(('usage: no terminal for the prompt', exit_code == 2 and answer.get('code') == 'no_terminal', '%d %s' % (exit_code, answer)))
        # An older command line at the installed path (an upgrade half done).
        shutil.copyfile(CLI, self.out / 'asterlink.saved')
        shutil.copyfile(self.tools / 'asterlink-old', CLI)
        try:
            exit_code, answer = self.cli_json('status')
        finally:
            shutil.copyfile(self.out / 'asterlink.saved', CLI)
            os.chmod(CLI, 0o755)
        cases.append(('version_mismatch', exit_code == 8 and answer.get('code') == 'version_mismatch', '%d %s' % (exit_code, answer)))
        # The service unreachable while signing in.
        self.control('api', offline=True)
        try:
            exit_code, answer = self.login('meter')
        finally:
            self.control('api', offline=False)
        cases.append(('network', exit_code == 6 and answer.get('code') == 'network_unreachable', '%d %s' % (exit_code, answer)))
        for name, ok, observed in cases:
            self.record('L4-06.%s' % name, bool(ok), observed)

    def cycle(self, label, line, down, up, user):
        """One measured cycle: select, connect, traffic, disconnect; returns the evidence (the client's settled counters and the
        server's ledger before and after)."""
        state_before, ledger_before = self.state(), self.control('ledger', user=user)
        exit_use, used = self.cli_json('use', line)
        exit_connect, connected = self.cli_json('connect', timeout=200)
        exit_who = sh('python3', ns.NETSIM, 'get', 'http://%s/whoami' % WEB4, ns=NS_HOST, check=False, timeout=30).stdout.strip()
        sink_before = self.sink()
        got, sent = self.traffic(down, up)
        # The counters the daemon shows move when the meter samples (every report interval), not with every byte.
        live = {}

        def counted():
            nonlocal live
            live = self.state()
            return live.get('download_bytes', 0) > state_before.get('download_bytes', 0)
        wait_for(counted, 15, step=1.0)
        exit_disconnect, after = self.cli_json('disconnect', timeout=120)
        settled = self.state()
        sink_after = self.sink()
        ledger_after = self.control('ledger', user=user)
        return {'label': label, 'state_before': state_before, 'ledger_before': ledger_before, 'ledger_after': ledger_after, 'use': (exit_use, used), 'connect': (exit_connect, connected), 'whoami': exit_who, 'got': got, 'sent': sent,
                'live': live, 'disconnect': (exit_disconnect, after), 'settled': settled,
                'sink_down': sink_after.get('down_sent', 0) - sink_before.get('down_sent', 0),
                'sink_up': sink_after.get('up_received', 0) - sink_before.get('up_received', 0)}

    def l401(self):
        exit_code, answer = self.login('meter')
        self.record('L4-01.login', exit_code == 0 and answer.get('ok') and answer.get('remembered') is False,
                    'group member alice: `asterlink login --email … --password-stdin --json` exit %d, %s' % (exit_code, answer))
        exit_code, nodes = self.cli_json('nodes')
        names = [n.get('name') for n in nodes.get('nodes', [])]
        text = json.dumps(nodes)
        leaked = [v for v in (OUT4, str(self.topo.node.get('ss_port')), self.topo.node.get('ss_password'), self.topo.node.get('vless_uuid')) if v and v in text]
        self.record('L4-01.nodes', exit_code == 0 and self.world['names']['dedicated'] in names and self.world['names']['ordinary'] in names and not leaked,
                    '%d lines %s; no server address, port, password or UUID in the output' % (len(names), names) if not leaked else 'leaked %s' % leaked)
        exit_code, out, _ = self.cli('nodes')
        self.record('L4-01.nodes_text', exit_code == 0 and '专线' in out and '线路倍率 0.5×' in out, out.strip()[:400])
        names = self.world['names']
        cycles = [self.cycle('1x', names['dedicated'], 24 * MIB, 6 * MIB, 'meter'), self.cycle('0.5x', names['ordinary'], 16 * MIB, 4 * MIB, 'meter')]
        for c, rate in zip(cycles, (1000, 500)):
            connected = c['connect'][0] == 0 and c['connect'][1].get('state') == 'connected'
            self.record('L4-01.connect_%s' % c['label'], connected and bool(c['whoami']) and c['whoami'] != ns.HOST4,
                        'use %s exit %d, connect exit %d (%s); the web site saw %r (the server itself is %s, so the request went through '
                        'the node)' % ((c['use'][1].get('line') or {}).get('name'), c['use'][0], c['connect'][0], c['connect'][1].get('state'),
                                       c['whoami'], ns.HOST4))
            before, after, lb, la = c['state_before'], c['settled'], c['ledger_before'], c['ledger_after']
            up = after.get('upload_bytes', 0) - before.get('upload_bytes', 0)
            down = after.get('download_bytes', 0) - before.get('download_bytes', 0)
            server_up, server_down = la.get('upload_bytes', 0) - lb.get('upload_bytes', 0), la.get('download_bytes', 0) - lb.get('download_bytes', 0)
            units = la.get('used_units', 0) - lb.get('used_units', 0)
            remaining_ok = la.get('remaining_bytes') == (la.get('total_bytes', 0) * 1000 - la.get('used_units', 0)) // 1000
            self.record('L4-01.ledger_%s' % c['label'], up > 0 and down > 0 and server_up == up and server_down == down and units == (up + down) * rate
                        and remaining_ok and after.get('remaining_bytes_confirmed') == la.get('remaining_bytes'),
                        'after disconnect the command line shows +%d up / +%d down; the server ledger moved +%d / +%d and charged %d units = '
                        '(up + down) x %d = %d; remaining %d = floor((total x 1000 - used) / 1000), shown as %d — exact integers' % (
                            up, down, server_up, server_down, units, rate, (up + down) * rate, la.get('remaining_bytes', -1),
                            after.get('remaining_bytes_confirmed', -1)))
            body_ok = c['got'].get('ok') and c['sent'].get('ok') and c['sink_down'] >= c['got'].get('bytes', 0) > 0
            overhead_down, overhead_up = down - c['sink_down'], up - c['sink_up']
            within = 0 <= overhead_down <= c['sink_down'] // 10 + 2 * MIB and 0 <= overhead_up <= c['sink_up'] // 10 + 2 * MIB
            self.record('L4-01.body_%s' % c['label'], body_ok and within,
                        'the sink sent %d / received %d body bytes; the client counted %d (+%d) down / %d (+%d) up: framing within 10 %% plus '
                        '2 MiB background (docs/windows-billing-acceptance.md B01-body)' % (c['sink_down'], c['sink_up'], down, overhead_down, up, overhead_up))
            live = c['live']
            self.record('L4-01.status_%s' % c['label'], live.get('state') == 'connected' and live.get('download_bytes', 0) > before.get('download_bytes', 0)
                        and bool((live.get('line') or {}).get('name')) and live.get('account') == self.email('meter'),
                        'while connected `asterlink status --json` showed %s on %s, %s bytes down, confirmed remaining %s, estimated %s' % (
                            live.get('state'), (live.get('line') or {}).get('name'), live.get('download_bytes'), live.get('remaining_bytes_confirmed'),
                            live.get('remaining_bytes_estimated')))
        exit_code, out, _ = self.cli('status')
        self.record('L4-01.status_text', exit_code == 0 and '剩余流量' in out and '连接状态：未连接' in out, out.strip()[:500])
        exit_code, answer = self.cli_json('logout')
        self.record('L4-01.logout', exit_code == 0 and answer.get('state') == 'signed_out', 'exit %d, %s' % (exit_code, answer))

    def l402(self):
        names = self.world['names']
        # Quota used up while connected.
        self.login('quota')
        self.cli_json('use', names['dedicated'])
        self.control('quota', user='quota', remaining_bytes=12 * MIB)
        self.cli_json('refresh')
        exit_c, _ = self.cli_json('connect', timeout=200)
        stopped = False
        for _ in range(12):
            self.traffic(8 * MIB, 0)
            st = self.state()
            if st.get('state') != 'connected':
                stopped = True
                break
        ok, st = self.wait_state(lambda s: s.get('state') not in ('connected', 'stopping', 'connecting'), 30)
        exit_r, refused = self.cli_json('connect')
        exit_t, _, err = self.cli('connect')
        self.record('L4-02.quota', exit_c == 0 and ok and st.get('error_code') == 'quota_exhausted' and exit_r == 5 and refused.get('code') == 'quota_exhausted'
                    and '流量已用完' in err and st.get('signed_in'),
                    'connected with 12 MiB left, then downloaded: the connection ended by itself (%s, error %s, still signed in %s); `connect` '
                    'exit %d %s; text: %r' % (st.get('state'), st.get('error_code'), st.get('signed_in'), exit_r, refused.get('code'), err.strip()))
        self.cli_json('logout')
        # The plan ends while connected.
        self.login('expire')
        self.cli_json('use', names['ordinary'])
        exit_c, _ = self.cli_json('connect', timeout=200)
        self.control('expire', user='expire')
        ok, st = self.wait_state(lambda s: s.get('state') not in ('connected', 'stopping', 'connecting'), 40)
        exit_r, refused = self.cli_json('connect')
        self.record('L4-02.expired', exit_c == 0 and ok and st.get('error_code') == 'subscription_expired' and exit_r == 5
                    and refused.get('code') == 'subscription_expired',
                    'plan ended while connected: %s with %s; `connect` exit %d %s' % (st.get('state'), st.get('error_code'), exit_r, refused.get('code')))
        self.cli_json('logout')
        # P01 device limit.
        self.login('presence')
        self.cli_json('use', names['pair'])
        held = self.control('occupy', user='presence', count=2)
        exit_r, refused = self.cli_json('connect', timeout=200)
        st = self.state()
        exit_t, _, err = self.cli('connect')
        self.control('vacate', user='presence', count=1)
        exit_c, connected = self.cli_json('connect', timeout=200)
        self.record('L4-02.P01-device-limit', held.get('held') == 2 and exit_r == 5 and refused.get('code') == 'device_limit' and st.get('signed_in')
                    and '设备上限' in err and exit_c == 0 and connected.get('state') == 'connected',
                    'two other devices online (%s): connect exit %d %s, account still signed in (%s), text %r; one leaves: connect exit %d %s' % (
                        held, exit_r, refused.get('code'), st.get('state'), err.strip(), exit_c, connected.get('state')))
        # P03 reassignment: the server under this device is withdrawn.
        before = self.control('presence', user='presence')
        mine = [l for l in before.get('live', []) if not l.get('holder')]
        withdrawn = self.control('withdraw', user='presence')
        began = time.time()
        seen, moved = set(), []

        def reassigned():
            seen.add(self.state().get('state'))
            now = self.control('presence', user='presence')
            moved[:] = [l for l in now.get('live', []) if not l.get('holder') and mine and l.get('server') != mine[0]['server']]
            return bool(moved)
        ok = wait_for(reassigned, 45, step=1.0)
        took = time.time() - began
        ok_state, st = self.wait_state(lambda s: s.get('state') == 'connected', 20)
        self.record('L4-02.P03-reassign', bool(mine) and withdrawn.get('server') == mine[0]['server'] and ok and ok_state,
                    'server %s withdrawn under this device; the command line saw %s; within %.0f s the device held a lease on %s again and '
                    'status says %s on %s' % ((mine[0] if mine else {}).get('label'), sorted(x for x in seen if x), took,
                                              (moved[0] if moved else {}).get('label'), st.get('state'), (st.get('line') or {}).get('name')))
        self.control('restore')
        # P02 the line is full.
        self.cli_json('disconnect')
        self.control('vacate', user='presence', count=0)
        self.control('occupy', user='presence', count=1)
        filled = self.control('fill')
        exit_r, refused = self.cli_json('connect', timeout=200)
        exit_t, _, err = self.cli('connect')
        self.control('unfill')
        self.control('vacate', user='presence', count=0)
        self.record('L4-02.P02-group-full', exit_r == 5 and refused.get('code') == 'group_full' and '已满' in err,
                    'line exactly full (%s): connect exit %d %s, text %r' % (filled, exit_r, refused.get('code'), err.strip()))
        self.cli_json('logout')

    def unattended_file(self):
        path = UNATTENDED / 'state'
        if not path.exists():
            return {'exists': False}
        raw = path.read_bytes()
        header = raw.split(b'\n', 1)[0].decode(errors='replace')
        return {'exists': True, 'dir_mode': oct(UNATTENDED.stat().st_mode & 0o777), 'file_mode': oct(path.stat().st_mode & 0o777),
                'owner': (path.stat().st_uid, path.stat().st_gid), 'header': header,
                'plain_password': any(s.encode() in raw for s in self.secrets if s)}

    def logins_since(self):
        return self.control('hits').get('login', 0)

    def l403(self):
        names = self.world['names']
        self.control('hits')
        exit_code, answer = self.login('life', remember=True)
        self.cli_json('use', names['dedicated'])
        exit_c, _ = self.cli_json('connect', timeout=200)
        f = self.unattended_file()
        sealed = f.get('header', '').endswith('systemd-creds')
        self.record('L4-03.remembered', exit_code == 0 and answer.get('remembered') and f.get('exists') and f.get('dir_mode') == '0o700'
                    and f.get('file_mode') == '0o600' and f.get('owner') == (0, 0) and (not sealed or not f.get('plain_password')),
                    '`login --remember` exit %d remembered %s; %s/state %s, directory %s, root:root; protection %r; password readable in the '
                    'file: %s' % (exit_code, answer.get('remembered'), UNATTENDED, f.get('file_mode'), f.get('dir_mode'), f.get('header'),
                                  f.get('plain_password')))
        if Path('/usr/bin/systemd-creds').exists():
            # systemd 250+ is in the image: the hardened service must be able to seal (a failure here is a product problem).
            self.record('L4-03.sealed', sealed and not f.get('plain_password'),
                        'systemd-creds sealed the remembered account inside the hardened service (host key); the password is not in the file'
                        if sealed else 'stored as a root-only file although systemd-creds is installed (%s); see the journal' % f.get('header'))
        self.control('hits')
        expired = self.control('session_expire', user='life')
        began = time.time()
        counted = [0]

        def back():
            counted[0] += self.logins_since()
            s = self.state()
            return counted[0] >= 1 and s.get('state') == 'connected' and (s.get('line') or {}).get('name') == names['dedicated']
        ok = wait_for(back, 90, step=1.0)
        time.sleep(5)
        counted[0] += self.logins_since()
        logins, st = counted[0], self.state()
        self.record('L4-03.relogin_once', exit_c == 0 and expired.get('sessions', 0) >= 1 and ok and logins == 1 and st.get('remembered'),
                    'session ended by the server (%s session expired): after %.0f s the daemon had signed in %d time(s) by itself and was %s on %s '
                    'again' % (expired.get('sessions'), time.time() - began, logins, st.get('state'), (st.get('line') or {}).get('name')))
        self.control('hits')
        self.control('session_expire', user='life')
        ok, st = self.wait_state(lambda s: s.get('state') == 'signed_out', 60)
        time.sleep(20)
        logins = self.logins_since()
        st = self.state()
        self.record('L4-03.no_second', ok and logins == 0 and st.get('state') == 'signed_out' and st.get('unattended_error') == 'native_session_expired'
                    and st.get('remembered'),
                    'the automatic session expired at once again: %d further sign-in(s) in 20 s; state %s, reason %s, account still remembered %s' % (
                        logins, st.get('state'), st.get('unattended_error'), st.get('remembered')))
        # A deliberate login re-arms; then the password changes on the website.
        self.login('life', remember=True)
        self.cli_json('use', names['dedicated'])
        self.cli_json('connect', timeout=200)
        new_password = 'Changed-%s' % os.urandom(6).hex()
        self.secrets.add(new_password)
        self.control('password', user='life', password=new_password)
        self.control('hits')
        before_expiry = self.state()
        expired = self.control('session_expire', user='life')
        seen = []

        def refused(s):
            seen.append('%s/%s/%s' % (s.get('state'), s.get('error_code'), s.get('unattended_error')))
            return s.get('state') == 'signed_out' and not s.get('remembered')
        ok, st = self.wait_state(refused, 60)
        time.sleep(30)
        logins = self.logins_since()
        st = self.state()
        trail = [x for i, x in enumerate(seen) if i == 0 or seen[i - 1] != x]
        self.record('L4-03.refused_password', ok and logins == 1 and not st.get('remembered') and st.get('unattended_error') == 'credentials_refused'
                    and not self.unattended_file().get('exists'),
                    'password changed on the website, then the session expired: %d sign-in attempt(s) in 30 s, remembered %s, reason %s, file '
                    'removed %s (before: %s on %s; expiry answer %s; states seen %s)' % (
                        logins, st.get('remembered'), st.get('unattended_error'), not self.unattended_file().get('exists'), before_expiry.get('state'),
                        (before_expiry.get('line') or {}).get('name'), expired, trail[:8]))
        self.world['password_life'] = new_password

    def l404(self):
        names = self.world['names']
        password = self.world.get('password_life', self.world['password'])
        self.login('life', remember=True, password=password)
        self.cli_json('use', names['ordinary'])
        self.cli_json('connect', timeout=200)
        exit_a, on = self.cli_json('autoconnect', 'on')
        self.control('hits')
        began = time.time()
        systemctl('restart', 'asterlinkd', timeout=90)
        ok, st = self.wait_state(lambda s: s.get('state') == 'connected', 90)
        logins = self.logins_since()
        whoami = sh('python3', ns.NETSIM, 'get', 'http://%s/whoami' % WEB4, ns=NS_HOST, check=False, timeout=30).stdout.strip()
        self.record('L4-04.autoconnect', exit_a == 0 and on.get('autoconnect') and ok and (st.get('line') or {}).get('name') == names['ordinary']
                    and logins == 1 and st.get('session_mode') == 'resident' and whoami and whoami != ns.HOST4,
                    'connect at start on, then `systemctl restart asterlinkd` (stop and start, as at boot): %s on %s after %.0f s, %d sign-in, '
                    'session %s; traffic goes through the node (%s)' % (st.get('state'), (st.get('line') or {}).get('name'), time.time() - began,
                                                                          logins, st.get('session_mode'), whoami))
        exit_o, off = self.cli_json('autoconnect', 'off')
        self.control('hits')
        systemctl('restart', 'asterlinkd', timeout=90)
        time.sleep(15)
        st = self.state()
        logins = self.logins_since()
        self.record('L4-04.idle', exit_o == 0 and st.get('state') == 'signed_out' and logins == 0 and st.get('remembered'),
                    'connect at start off, restarted: %s after 15 s, %d sign-in(s); the account stays remembered (%s) for the next expiry' % (
                        st.get('state'), logins, st.get('remembered')))
        exit_l, _ = self.cli_json('logout')
        st = self.state()
        self.record('L4-04.logout_forgets', exit_l == 0 and not st.get('remembered') and not self.unattended_file().get('exists'),
                    '`asterlink logout`: remembered %s, file present %s' % (st.get('remembered'), self.unattended_file().get('exists')))

    def l405(self):
        self.scanning = False
        journal = self.journal_text()
        (self.out / 'asterlinkd-journal.txt').write_text(journal)
        texts = {'journal': journal, 'command line output': '\n'.join(self.cli_outputs)}
        shape = re.compile(r'(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])')
        found = []
        for name, text in texts.items():
            found += ['%s holds a password' % name for s in self.secrets if s and s in text]
            self.candidates.update(shape.findall(text))
        check = self.control('token_check', candidates=sorted(self.candidates)[:5000])
        self.record('L4-05.secrets', not found and not self.scan_hits and check.get('tokens') == 0 and check.get('issued', 0) > 0 and getattr(self, 'samples', 0) > 50,
                    '%d samples of every process\'s arguments and environment (and `ps -eo args`) during the whole run, %d journal lines and %d '
                    'command-line outputs: no password; %d token-shaped strings checked against the %d client tokens the server issued: %d '
                    'matches' % (getattr(self, 'samples', 0), len(journal.splitlines()), len(self.cli_outputs), check.get('checked', 0),
                                 check.get('issued', 0), check.get('tokens', -1))
                    if not found and not self.scan_hits else '; '.join((found + self.scan_hits)[:8]))
        engine = [line for line in journal.splitlines() if 'level=' in line or 'msg=' in line]
        self.record('L4-05.journal_clean', not engine and 'signed in automatically' in journal and 'connect at start is on' in journal,
                    'no engine output; the automatic sign-ins are logged by reason and uid only' if not engine else 'engine lines %d' % len(engine))

    # ------------------------------------------------------------------------------------------- driver
    def run(self):
        self.out.mkdir(parents=True, exist_ok=True)
        self.topo = ns.Topology(self.out, self.tools, ipv6=False, node_v6=False, docker=False, private_etc=True)
        scanner = None
        try:
            self.resolver()
            self.topo.up()
            self.install()
            systemctl('stop', 'asterlinkd')
            pg = self.start_postgres()
            if not self.start_world():
                self.record('cli.world', False, 'the backend world did not start: %s' % (self.out / 'world.log').read_text(errors='replace')[-1500:])
                return
            self.record('cli.setup', True, 'topology up; PostgreSQL (%s) on %s; the backend billing world on %s in the server namespace, its lines on '
                        'the test node %s; the command line installed as %s' % (pg.parent.name, PG_SOCK, API_BASE, OUT4, CLI))
            self.scanning = True
            scanner = threading.Thread(target=self.scan_processes, daemon=True)
            scanner.start()
            self.l406_before_start()
            phases = [self.billtest]
            for phase in phases:
                try:
                    phase()
                except Exception as error:  # noqa: BLE001
                    self.record('cli.%s' % phase.__name__, False, 'the phase raised %s: %s' % (type(error).__name__, str(error)[:300]))
            started = systemctl('start', 'asterlinkd', timeout=90)
            if started.returncode != 0:
                self.record('cli.daemon', False, 'asterlinkd did not start: %s' % self.journal()[-1500:])
                return
            for phase in (self.l406_basics, self.l401, self.l402, self.l403, self.l404, self.l405):
                try:
                    if phase is not self.l405 and show('SubState').get('SubState') != 'running':
                        systemctl('start', 'asterlinkd', timeout=90)
                    phase()
                except Exception as error:  # noqa: BLE001 - recorded as a failure of that phase
                    self.record('cli.%s' % phase.__name__, False, 'the phase raised %s: %s' % (type(error).__name__, str(error)[:300]))
        finally:
            self.scanning = False
            if scanner:
                scanner.join(timeout=5)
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
                subprocess.run(['runuser', '-u', 'postgres', '--', str(pg_ctl[-1]), '-D', str(PG_DATA), '-m', 'fast', 'stop'], capture_output=True)
            self.topo.down()
            # The world's test password and the node's per-run credentials never go into the uploaded evidence.
            for secret in ('world.json', 'node-ready.json'):
                (self.out / secret).unlink(missing_ok=True)


def run_cli(args, record):
    import sys
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or not args.allow_network_changes or not args.tools:
        record('cli.prerequisites', False, 'Linux, root, --tools and --allow-network-changes inside a throw-away systemd machine', status='BLOCKED')
        return
    if Path('/proc/1/comm').read_text().strip() != 'systemd':
        record('cli.prerequisites', False, 'PID 1 is not systemd', status='BLOCKED')
        return
    Run(args, record).run()
