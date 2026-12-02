"""CI substitute for real Linux servers (handoff_linux.md 11.1), used by scripts/test-native-linux.py.

Suites:
  netsim  a three-namespace server topology on a CI runner (or inside a privileged container for the firewall
          matrix). The PRODUCT engine (internal/engine, through asterlink-tuntest) connects to a controlled node in
          the 'internet' namespace; the runner's own namespace is never changed.
  dns     one resolver mechanism (systemd-resolved, NetworkManager, static) inside a throw-away container, driven
          by asterlink-linuxnet dns-cycle.

Topology (all addresses are documentation/test ranges):
  alp-outer  'internet + router': gateway 10.200.0.1 (the node's inbound), router DNS 10.200.0.53 (logs every
             query: a query there while connected is a leak), a public resolver 203.0.113.53 (the node resolves
             names with it), a public web site 203.0.113.80 (whoami, generate_204, traffic sink, UDP echo), the
             cloud metadata service 169.254.169.254, a remote SSH/HTTP user 203.0.113.7; IPv6 variants add
             2001:db8:200::1, 2001:db8:ffff::7/80 and, when the node carries IPv6, the Core's IPv6 probe literals.
  alp-host   the server: 10.200.0.2 (and 2001:db8:200::2) behind a 1450-byte path like many clouds, rp_filter=1,
             a static resolv.conf naming the router, an SSH-like echo service, a web service, a UDP service bound
             to the wildcard address, and a Docker-like bridge with masquerading and a published port.
  alp-ctr    a 'container' 172.31.0.2 behind that bridge.
The topology proves routing, DNS, firewall and counting logic. It cannot prove real cloud networks, real hardware
or real desktops (those are the R-xx re-tests of handoff_linux.md 13.1).
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
NETSIM = ROOT / 'scripts' / 'linux' / 'netsim.py'

NS_OUT, NS_HOST, NS_CTR = 'alp-outer', 'alp-host', 'alp-ctr'
OUT4, HOST4, ROUTER_DNS, ROUTER_ANSWER = '10.200.0.1', '10.200.0.2', '10.200.0.53', '10.200.0.99'
OUT6, HOST6 = '2001:db8:200::1', '2001:db8:200::2'
REMOTE4, REMOTE6 = '203.0.113.7', '2001:db8:ffff::7'
WEB4, WEB6, PUBDNS = '203.0.113.80', '2001:db8:ffff::80', '203.0.113.53'
META = '169.254.169.254'
V6_PROBES = ('2606:4700:4700::1111', '2001:4860:4860::8888')  # engine.IPv6Probes
CTR_GW, CTR = '172.31.0.1', '172.31.0.2'
ECHO_PORT, HOSTWEB_PORT, PUBLISHED_PORT, HOST_UDP_PORT, SINK_PORT, UDP_ECHO_PORT = 18022, 8080, 18080, 5353, 18088, 7
PATH_MTU = 1450
STATE_DIR = '/var/lib/asterlink'  # the Core's default; the recovery entry (asterlink-core --recover-network) uses it
TOOLS = ('asterlink-tuntest', 'asterlink-testnode', 'asterlink-trafficsink', 'asterlink-linuxnet', 'asterlink-throughput')
PRODUCT = ('asterlink-core',)


# Absolute, because the engine runs with a PATH that has no system tools (Topology.node_env).
IP = shutil.which('ip') or '/usr/sbin/ip'


def sh(*command, ns=None, check=True, **kwargs):
    if ns:
        command = (IP, 'netns', 'exec', ns) + tuple(command)
    return subprocess.run([str(c) for c in command], check=check, capture_output=True, text=True, **kwargs)


def spawn(ns, *command, env=None, log=None, stdout=None):
    full = [IP, 'netns', 'exec', ns] + [str(c) for c in command]
    return subprocess.Popen(full, env=env, stdout=stdout or log or subprocess.DEVNULL, stderr=subprocess.STDOUT, text=stdout is not None)


# The machine's /etc seen through a private overlay. `ip netns exec` bind-mounts a namespace's resolv.conf over
# /etc/resolv.conf; when a process outside it (asterlinkd under systemd, which sees the machine's own file) atomically
# replaces /etc/resolv.conf, the kernel detaches every mount on that file in every mount namespace (Linux >= 3.18), and the
# test node would resolve through the tunnel's resolver. Over an overlay the bind sits on the overlay's own file instead.
PRIVATE_ETC = ('set -e; d=$(mktemp -d /run/alp-etc.XXXXXX); mount -t tmpfs tmpfs "$d"; mkdir "$d/u" "$d/w"; '
               'mount -t overlay overlay -o lowerdir=/etc,upperdir="$d/u",workdir="$d/w" /etc; exec "$@"')


def spawn_private_etc(ns, *command, log=None):
    full = ['unshare', '--mount', '--propagation', 'private', '--', 'sh', '-c', PRIVATE_ETC, 'sh', IP, 'netns', 'exec', ns] + [str(c) for c in command]
    return subprocess.Popen(full, stdout=log or subprocess.DEVNULL, stderr=subprocess.STDOUT)


def wait_for(predicate, seconds, step=0.2):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return False


def actor(ns, *args, check=False, timeout=60):
    out = sh('python3', NETSIM, *args, ns=ns, check=check, timeout=timeout).stdout
    try:
        return json.loads(out)
    except ValueError:
        return {'ok': False, 'error': 'no verdict: %r' % out[-300:]}


def build_tools(out: Path, arch, linux_native):
    tools = out / 'tools'
    for name in TOOLS + PRODUCT:
        built = linux_native.go_build(name, arch, tools / name, ldflags='-X main.version=0.0.0-netsim' if name == 'asterlink-core' else '', optimized=False)
        if built.returncode != 0:
            raise RuntimeError('%s: %s' % (name, built.stderr[-800:]))
    return tools


class Topology:
    def __init__(self, out: Path, tools: Path, ipv6=False, node_v6=False, docker=True, private_etc=False):
        self.out, self.tools, self.ipv6, self.node_v6, self.docker = out, tools, ipv6, node_v6, docker
        self.private_etc = private_etc
        self.processes = []
        self.token = os.urandom(16).hex()
        self.node = None
        # How long the test node lives; the round-5 soak (scripts/linux/soak_linux.py) runs for hours.
        self.node_seconds = 7200

    # -- life cycle ---------------------------------------------------------------------------------------------
    def down(self):
        for process in self.processes:
            process.kill()
        self.processes = []
        for ns in (NS_OUT, NS_HOST, NS_CTR):
            for pid in sh('ip', 'netns', 'pids', ns, check=False).stdout.split():
                subprocess.run(['kill', '-9', pid], capture_output=True)
            sh('ip', 'netns', 'del', ns, check=False)
        for ns in (NS_OUT, NS_HOST):
            shutil.rmtree('/etc/netns/' + ns, ignore_errors=True)

    def up(self):
        self.down()
        for ns in (NS_OUT, NS_HOST):
            sh('ip', 'netns', 'add', ns)
        sh('ip', 'link', 'add', 'alp-o', 'netns', NS_OUT, 'mtu', PATH_MTU, 'type', 'veth', 'peer', 'name', 'alp-h', 'netns', NS_HOST, 'mtu', PATH_MTU)
        outer = [('addr', 'add', OUT4 + '/24', 'dev', 'alp-o'), ('addr', 'add', ROUTER_DNS + '/24', 'dev', 'alp-o'),
                 ('link', 'set', 'alp-o', 'up'), ('link', 'set', 'lo', 'up')]
        outer += [('addr', 'add', a + '/32', 'dev', 'lo') for a in (REMOTE4, WEB4, PUBDNS, META)]
        if self.ipv6:
            outer += [('-6', 'addr', 'add', OUT6 + '/64', 'dev', 'alp-o', 'nodad')]
            outer += [('-6', 'addr', 'add', a + '/128', 'dev', 'lo') for a in (REMOTE6, WEB6)]
            if self.node_v6:
                outer += [('-6', 'addr', 'add', a + '/128', 'dev', 'lo') for a in V6_PROBES]
        for args in outer:
            sh('ip', *args, ns=NS_OUT)
        host = [('addr', 'add', HOST4 + '/24', 'dev', 'alp-h'), ('link', 'set', 'alp-h', 'up'), ('link', 'set', 'lo', 'up'),
                ('route', 'add', 'default', 'via', OUT4)]
        if self.ipv6:
            host += [('-6', 'addr', 'add', HOST6 + '/64', 'dev', 'alp-h', 'nodad'), ('-6', 'route', 'add', 'default', 'via', OUT6)]
        for args in host:
            sh('ip', *args, ns=NS_HOST)
        # A RHEL-like server: strict reverse-path filtering (handoff_linux.md 5.9).
        for key in ('all', 'default', 'alp-h'):
            sh('sysctl', '-qw', 'net.ipv4.conf.%s.rp_filter=1' % key, ns=NS_HOST)
        if not self.ipv6:
            sh('sysctl', '-qw', 'net.ipv6.conf.all.disable_ipv6=1', ns=NS_HOST)
        for ns, server in ((NS_HOST, ROUTER_DNS), (NS_OUT, PUBDNS)):
            Path('/etc/netns/' + ns).mkdir(parents=True, exist_ok=True)
            Path('/etc/netns/%s/resolv.conf' % ns).write_text('nameserver %s\n' % server)
        if self.docker:
            self._docker_like()
        wait_for(lambda: 'tentative' not in sh('ip', '-6', 'addr', 'show', ns=NS_HOST, check=False).stdout
                 and 'tentative' not in sh('ip', '-6', 'addr', 'show', ns=NS_OUT, check=False).stdout, 15)
        self._actors()

    def _docker_like(self):
        """A Docker-like bridge network: what dockerd installs for one container with `-p 18080:80`."""
        sh('ip', 'netns', 'add', NS_CTR)
        sh('ip', 'link', 'add', 'alp-b', 'netns', NS_HOST, 'type', 'veth', 'peer', 'name', 'alp-c', 'netns', NS_CTR)
        for args in (('addr', 'add', CTR_GW + '/24', 'dev', 'alp-b'), ('link', 'set', 'alp-b', 'up')):
            sh('ip', *args, ns=NS_HOST)
        for args in (('addr', 'add', CTR + '/24', 'dev', 'alp-c'), ('link', 'set', 'alp-c', 'up'), ('link', 'set', 'lo', 'up'),
                     ('route', 'add', 'default', 'via', CTR_GW)):
            sh('ip', *args, ns=NS_CTR)
        sh('sysctl', '-qw', 'net.ipv4.ip_forward=1', ns=NS_HOST)
        sh('sysctl', '-qw', 'net.ipv4.conf.alp-b.rp_filter=1', ns=NS_HOST)
        for rule in (('-t', 'nat', '-A', 'POSTROUTING', '-s', CTR_GW[:-1] + '0/24', '!', '-o', 'alp-b', '-j', 'MASQUERADE'),
                     ('-t', 'nat', '-A', 'PREROUTING', '-p', 'tcp', '-m', 'addrtype', '--dst-type', 'LOCAL', '--dport', str(PUBLISHED_PORT),
                      '-j', 'DNAT', '--to-destination', '%s:80' % CTR),
                     ('-A', 'FORWARD', '-o', 'alp-b', '-m', 'conntrack', '--ctstate', 'RELATED,ESTABLISHED', '-j', 'ACCEPT'),
                     ('-A', 'FORWARD', '-o', 'alp-b', '-p', 'tcp', '-d', CTR, '--dport', '80', '-j', 'ACCEPT'),
                     ('-A', 'FORWARD', '-i', 'alp-b', '!', '-o', 'alp-b', '-j', 'ACCEPT')):
            sh('iptables', *rule, ns=NS_HOST)

    def _actors(self):
        out, tools = self.out, self.tools
        env = dict(os.environ, ASTERLINK_SINK_TOKEN=self.token)
        start = self.processes.append
        for log in ('router-dns.log', 'public-dns.log'):
            (out / log).touch()
        start(spawn(NS_OUT, 'python3', NETSIM, 'dns', '--listen', ROUTER_DNS, '--answer', ROUTER_ANSWER, '--log', out / 'router-dns.log'))
        start(spawn(NS_OUT, 'python3', NETSIM, 'dns', '--listen', PUBDNS, '--answer', WEB4, '--log', out / 'public-dns.log'))
        start(spawn(NS_OUT, 'python3', NETSIM, 'http', '--listen', '%s:80' % WEB4, '--log', out / 'web.log'))
        start(spawn(NS_OUT, 'python3', NETSIM, 'http', '--listen', '%s:80' % META, '--log', out / 'metadata.log'))
        start(spawn(NS_OUT, 'python3', NETSIM, 'udp-echo', '--listen', '%s:%d' % (WEB4, UDP_ECHO_PORT)))
        if self.ipv6:
            start(spawn(NS_OUT, 'python3', NETSIM, 'http', '--listen', '[%s]:80' % WEB6, '--log', out / 'web6.log'))
            if self.node_v6:
                for address in V6_PROBES:
                    start(spawn(NS_OUT, 'python3', NETSIM, 'http', '--listen', '[%s]:80' % address))
        start(spawn(NS_OUT, tools / 'asterlink-trafficsink', '--listen', '%s:%d' % (WEB4, SINK_PORT), env=env, log=open(out / 'sink.log', 'w')))
        ready = out / 'node-ready.json'
        ready.unlink(missing_ok=True)
        node = ('asterlink-testnode', '--listen', OUT4, '--status-listen', '127.0.0.1:0', '--reality-dest', '', '--ready-file', ready, '--max-seconds', str(self.node_seconds))
        if self.private_etc:
            start(spawn_private_etc(NS_OUT, tools / node[0], *node[1:], log=open(out / 'node.log', 'w')))
        else:
            start(spawn(NS_OUT, tools / node[0], *node[1:], log=open(out / 'node.log', 'w')))
        start(spawn(NS_HOST, 'python3', NETSIM, 'echo-server', '--listen', '%s:%d' % (HOST4, ECHO_PORT)))
        start(spawn(NS_HOST, 'python3', NETSIM, 'http', '--listen', '0.0.0.0:%d' % HOSTWEB_PORT, '--log', out / 'host-web.log'))
        start(spawn(NS_HOST, 'python3', NETSIM, 'udp-echo', '--listen', '%s:%d' % (HOST4, HOST_UDP_PORT)))
        # The documented boundary (guard_linux.go): a wildcard-bound UDP service answering with plain sendto().
        start(spawn(NS_HOST, 'python3', NETSIM, 'udp-echo', '--listen', '0.0.0.0:%d' % (HOST_UDP_PORT + 1)))
        if self.ipv6:
            start(spawn(NS_HOST, 'python3', NETSIM, 'echo-server', '--listen', '[%s]:%d' % (HOST6, ECHO_PORT)))
        if self.docker:
            start(spawn(NS_CTR, 'python3', NETSIM, 'http', '--listen', '%s:80' % CTR, '--log', out / 'container-web.log'))
        if not wait_for(lambda: ready.exists() and ready.stat().st_size > 0, 30):
            raise RuntimeError('the test node did not start (see node.log)')
        self.node = json.loads(ready.read_text())
        if not wait_for(lambda: actor(NS_OUT, 'echo-once', '--bind', OUT4, '--connect', '%s:%d' % (HOST4, ECHO_PORT)).get('ok'), 15):
            raise RuntimeError('the echo service did not come up')

    # -- helpers ------------------------------------------------------------------------------------------------
    def node_env(self):
        """The engine's environment. PATH names an empty directory: the pinned sing-tun runs `resolvectl` from PATH for its
        device, and inside a namespace that call would reach the RUNNER's systemd-resolved with this namespace's interface
        index, which can name one of the runner's own interfaces. The Core's own resolver code uses fixed system paths and
        decides by /etc/resolv.conf (static here), so it is unaffected; on a real host sing-tun's call matches the Core's."""
        n = self.node
        empty = self.out / 'empty-path'
        empty.mkdir(exist_ok=True)
        return dict(os.environ, PATH=str(empty), ASTERLINK_POC_SS_SERVER=OUT4, ASTERLINK_POC_SS_PORT=str(n['ss_port']),
                    ASTERLINK_POC_SS_PASSWORD=n['ss_password'], ASTERLINK_POC_SS_CIPHER=n['ss_cipher'])

    def node_bytes(self):
        n = self.node
        text = sh('python3', NETSIM, 'get', 'http://%s/stats?t=%s' % (n['status_addr'], n['status_token']), ns=NS_OUT, check=False).stdout
        try:
            return json.loads(text)
        except ValueError:
            return {}

    def sink_url(self, size):
        return 'http://%s:%d/down?bytes=%d&t=%s' % (WEB4, SINK_PORT, size, self.token)

    def tuntest_args(self, *extra):
        return [self.tools / 'asterlink-tuntest', '--allow-network-changes', '--verify-url', 'http://probe.test/generate_204',
                '--probe-url', 'http://%s/whoami' % WEB4, '--probe-url6', 'http://[%s]/whoami' % WEB6,
                '--udp-echo', '%s:%d' % (WEB4, UDP_ECHO_PORT), '--api-host', '%s:80' % WEB4, '--whoami-url', 'http://%s/whoami' % WEB4,
                '--lan-dns', ROUTER_DNS] + list(extra)

    def snapshot(self):
        text = sh(self.tools / 'asterlink-linuxnet', 'snapshot', '--state-dir', STATE_DIR, ns=NS_HOST).stdout
        return json.loads(text)

    def hold(self, log_name):
        """Connects with the product engine and keeps the tunnel up until stopped; returns the process."""
        log = open(self.out / log_name, 'w')
        process = subprocess.Popen([IP, 'netns', 'exec', NS_HOST] + [str(a) for a in self.tuntest_args('--hold', '--max-seconds', '3600')],
                                   env=self.node_env(), stdout=subprocess.PIPE, stderr=log, text=True)
        self.processes.append(process)
        line = ''
        deadline = time.time() + 90
        while time.time() < deadline:
            line = process.stdout.readline()
            if not line or line.startswith(('READY', 'START-FAILED', 'PREFLIGHT-FAILED')):
                break
        log.write('stdout: %s\n' % line)
        log.flush()
        return process, line.strip()


def diff(before, after, artefacts=None):
    """Snapshot differences, like linuxnet.DiffSnapshots. firewalld's trusted-zone chains, which it keeps until its next reload
    after the Core removed its interface, are moved to `artefacts` when firewalld's own configuration is unchanged
    (linuxnet.FirewalldArtefacts)."""
    problems = []
    for key in sorted(set(before) | set(after)):
        was, now = set(before.get(key) or []), set(after.get(key) or [])
        problems += ['%s: +%s' % (key, line) for line in sorted(now - was)]
        problems += ['%s: -%s' % (key, line) for line in sorted(was - now)]
    if not any(p.startswith('firewall-cmd --list-all-zones: ') for p in problems):
        kept = []
        for p in problems:
            prefix = 'nft list ruleset: +table inet firewalld/chain '
            if p.startswith(prefix) and '_trusted' in p[len(prefix):].split(':', 1)[0]:
                if artefacts is not None:
                    artefacts.append(p)
                continue
            kept.append(p)
        problems = kept
    return problems


def stop(process, sig=signal.SIGTERM, timeout=30):
    if process.poll() is None:
        process.send_signal(sig)
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    return process.returncode


# ---------------------------------------------------------------------------------------------------------------- netsim

def tuntest_full(topo, record, label, cycles):
    """L2-01/L2-02: one full session of the product engine plus connect/disconnect cycles."""
    out_dir = topo.out / ('tuntest-' + label)
    size = 32 << 20
    process = sh(*topo.tuntest_args('--output', out_dir, '--cycles', str(cycles), '--max-seconds', '900',
                                    '--download-url', topo.sink_url(size), '--download-bytes', str(size)),
                 ns=NS_HOST, check=False, env=topo.node_env(), timeout=1000)
    (topo.out / ('tuntest-%s.log' % label)).write_text(process.stdout + process.stderr)
    report_path = out_dir / 'tun-report.json'
    if not report_path.exists():
        record('netsim.%s.tuntest' % label, False, 'no report (exit %d): %s' % (process.returncode, (process.stdout + process.stderr)[-600:]))
        return {}
    report = json.loads(report_path.read_text())
    cases = {c['case_id']: c for c in report['cases']}
    for case in report['cases']:
        status = {'pass': 'PASS', 'fail': 'FAIL', 'blocked': 'BLOCKED'}[case['result']]
        record('netsim.%s.%s' % (label, case['case_id']), status == 'PASS', case['observed'][:400], status=status)
    return cases


def server_scenario(topo, record, label, soak_seconds, throughput_seconds):
    """L2-05 and L2-07 (and L2-08 when throughput_seconds > 0) while the product engine holds the tunnel."""
    out = topo.out
    before = topo.snapshot()
    sessions = {}
    for family, bind, target in (('v4', REMOTE4, '%s:%d' % (HOST4, ECHO_PORT)),) + ((('v6', REMOTE6, '[%s]:%d' % (HOST6, ECHO_PORT)),) if topo.ipv6 else ()):
        stop_file, report = out / ('%s-ssh-%s.stop' % (label, family)), out / ('%s-ssh-%s.json' % (label, family))
        sessions[family] = (spawn(NS_OUT, 'python3', NETSIM, 'echo-client', '--bind', bind, '--connect', target, '--interval', '0.5',
                                  '--timeout', '5', '--stop-file', stop_file, '--report', report, '--max-seconds', str(soak_seconds + 600)), stop_file, report)
    poll_stop, poll_report = out / ('%s-web.stop' % label), out / ('%s-web.json' % label)
    poller = spawn(NS_OUT, 'python3', NETSIM, 'http-poll', '--url', 'http://%s:%d/' % (HOST4, HOSTWEB_PORT), '--bind', REMOTE4,
                   '--interval', '2', '--stop-file', poll_stop, '--report', poll_report, '--max-seconds', str(soak_seconds + 600))
    time.sleep(2)  # the sessions exist before the tunnel does
    if topo.docker:
        baseline = actor(NS_OUT, 'http-once', '--url', 'http://%s:%d/' % (HOST4, PUBLISHED_PORT), '--bind', REMOTE4)
        record('netsim.%s.docker-published-port-before' % label, baseline.get('ok', False),
               'the published port answers a remote client before connecting (the topology itself): %s' % baseline)
    engine, line = topo.hold('%s-hold.log' % label)
    if line != 'READY':
        record('netsim.%s.connect' % label, False, 'engine did not connect: %r (see %s-hold.log)' % (line, label))
        stop(engine)
        return
    up_at = time.time()
    record('netsim.%s.connect' % label, True, 'product engine connected (preflight, guard, firewall allowance, TUN, DNS capture)')

    # L2-07 while connected.
    meta = sh('python3', NETSIM, 'get', 'http://%s/latest/meta-data/' % META, ns=NS_HOST, check=False).stdout.strip()
    record('netsim.%s.L2-07-metadata' % label, meta == HOST4,
           'the metadata service saw %r (direct from the server = %s; through the node it would be the node)' % (meta, HOST4))
    rp = sh('sysctl', '-n', 'net.ipv4.conf.all.rp_filter', 'net.ipv4.conf.alp-h.rp_filter', ns=NS_HOST, check=False).stdout.split()
    inbound = actor(NS_OUT, 'echo-once', '--bind', REMOTE4, '--connect', '%s:%d' % (HOST4, ECHO_PORT))
    record('netsim.%s.L2-05-new-inbound' % label, inbound.get('ok', False), 'new SSH-like connection from remote %s while connected: %s; rp_filter=%s' % (REMOTE4, inbound, rp))
    udp = actor(NS_OUT, 'udp-once', '--bind', REMOTE4, '--connect', '%s:%d' % (HOST4, HOST_UDP_PORT))
    wildcard = actor(NS_OUT, 'udp-once', '--bind', REMOTE4, '--connect', '%s:%d' % (HOST4, HOST_UDP_PORT + 1))
    (out / ('%s-udp-wildcard.json' % label)).write_text(json.dumps(wildcard))
    record('netsim.%s.L2-05-udp-service' % label, udp.get('ok', False),
           'a UDP service bound to the server address answers a remote client: %s (known boundary, not judged: a 0.0.0.0-bound '
           'service answering with plain sendto() gave %s)' % (udp, wildcard))
    if topo.ipv6:
        inbound6 = actor(NS_OUT, 'echo-once', '--bind', REMOTE6, '--connect', '[%s]:%d' % (HOST6, ECHO_PORT))
        record('netsim.%s.L2-05-new-inbound-v6' % label, inbound6.get('ok', False), 'new IPv6 connection from remote %s: %s' % (REMOTE6, inbound6))
    if topo.docker:
        published = actor(NS_OUT, 'http-once', '--url', 'http://%s:%d/' % (HOST4, PUBLISHED_PORT), '--bind', REMOTE4)
        record('netsim.%s.L2-07-docker-published-port' % label, published.get('ok', False),
               'a remote client reaches the container through the published port (forwarded replies keep the physical path): %s' % published)
        if not published.get('ok'):
            dump = []
            for command in (('ip', 'rule'), ('ip', 'route', 'get', REMOTE4, 'from', CTR, 'iif', 'alp-b'),
                            ('ip', 'route', 'get', REMOTE4, 'from', CTR, 'iif', 'alp-b', 'mark', '0x1000000'),
                            ('ip', 'route', 'get', CTR, 'from', REMOTE4, 'iif', 'alp-h'),
                            ('nft', '-a', 'list', 'table', 'inet', 'asterlink'), ('iptables-save', '-c'),
                            ('sysctl', 'net.ipv4.ip_forward', 'net.ipv4.conf.all.rp_filter', 'net.ipv4.conf.alp-b.rp_filter',
                             'net.ipv4.conf.all.src_valid_mark')):
                result = sh(*command, ns=NS_HOST, check=False)
                dump.append('$ %s\n%s%s' % (' '.join(command), result.stdout, result.stderr))
            # one more attempt while the conntrack table is read (marks show as mark=)
            retry = subprocess.Popen([IP, 'netns', 'exec', NS_OUT, 'python3', str(NETSIM), 'http-once', '--url',
                                      'http://%s:%d/' % (HOST4, PUBLISHED_PORT), '--bind', REMOTE4, '--timeout', '6'], stdout=subprocess.PIPE, text=True)
            time.sleep(1.5)
            conntrack = sh('sh', '-c', 'grep -h "dport=%d\\|sport=%d" /proc/net/nf_conntrack || echo "(no /proc/net/nf_conntrack entries)"'
                           % (PUBLISHED_PORT, PUBLISHED_PORT), ns=NS_HOST, check=False)
            dump.append('$ conntrack entries during a second attempt\n%s%s' % (conntrack.stdout, conntrack.stderr))
            dump.append('$ second attempt\n%s' % retry.communicate(timeout=20)[0])
            (out / ('%s-published-port-debug.txt' % label)).write_text('\n'.join(dump))
        seen = sh('python3', NETSIM, 'get', 'http://%s/whoami' % WEB4, ns=NS_CTR, check=False).stdout.strip()
        before_bytes = topo.node_bytes()
        size = 8 << 20
        got = sh('python3', '-c', 'import sys,urllib.request;print(len(urllib.request.urlopen(sys.argv[1],timeout=60).read()))',
                 topo.sink_url(size), ns=NS_CTR, check=False, timeout=120).stdout.strip()
        time.sleep(2)
        after_bytes = topo.node_bytes()
        counted = (after_bytes.get('download', 0) - before_bytes.get('download', 0)) if before_bytes and after_bytes else None
        record('netsim.%s.L2-07-docker-egress' % label, seen not in ('', HOST4) and got == str(size) and counted is not None and counted >= size,
               'container traffic: web site saw %r (direct would be %s); %s of %d bytes downloaded; the node carried %s bytes meanwhile'
               % (seen, HOST4, got, size, counted))

    if throughput_seconds > 0:
        tp_out = out / ('%s-throughput' % label)
        tp = sh(topo.tools / 'asterlink-throughput', '--url', topo.sink_url(256 << 20), '--streams', '4', '--duration', '%ds' % throughput_seconds,
                '--warmup', '30s', '--window', '10s', '--contention-for', '0', '--limit-mbps', '200', '--core-pid', str(engine.pid),
                '--out', tp_out, '--label', 'linux netsim %s (veth, path MTU %d)' % (label, PATH_MTU), ns=NS_HOST, check=False, timeout=throughput_seconds + 120)
        (out / ('%s-throughput.log' % label)).write_text(tp.stdout + tp.stderr)
        windows = []
        csv_path = tp_out / 'throughput.csv'
        if csv_path.exists():
            import csv
            rows = list(csv.DictReader(csv_path.open()))
            windows = [float(r.get('mbit_s') or 0) for r in rows if r.get('phase') != 'warmup']
        lowest = min(windows) if windows else 0.0
        record('netsim.%s.L2-08-throughput' % label, tp.returncode == 0 and lowest >= 1.0,
               'asterlink-throughput exit %d (plateau rule, capped at 200 Mbit/s); %d windows, lowest %.1f Mbit/s, median %.1f Mbit/s'
               % (tp.returncode, len(windows), lowest, sorted(windows)[len(windows) // 2] if windows else 0.0))

    remaining = soak_seconds - (time.time() - up_at)
    if remaining > 0:
        time.sleep(remaining)
    held = time.time() - up_at
    code = stop(engine)
    time.sleep(3)
    after = topo.snapshot()
    artefacts = []
    left = diff(before, after, artefacts)
    note = '' if not artefacts else ' (firewalld kept %d line(s) of the trusted-zone chains it created; its configuration is identical)' % len(artefacts)
    record('netsim.%s.L2-02-restored' % label, code == 0 and not left,
           ('disconnect (SIGTERM) exit %d; snapshot after equals before' % code + note) if not left else 'leftovers: %s' % '; '.join(left[:12]))
    for family, (process, stop_file, report) in sessions.items():
        stop_file.write_text('')
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
        result = json.loads(report.read_text()) if report.exists() else {'survived': False, 'error': 'no report'}
        record('netsim.%s.L2-05-ssh-%s' % (label, family), result.get('survived', False),
               'SSH-like session from before connect through %.0fs connected and the disconnect: %d/%d echoes, error=%s'
               % (held, result.get('echoed', 0), result.get('sent', 0), result.get('error')))
    poll_stop.write_text('')
    try:
        poller.wait(timeout=20)
    except subprocess.TimeoutExpired:
        poller.kill()
    polled = json.loads(poll_report.read_text()) if poll_report.exists() else {'all_ok': False}
    record('netsim.%s.L2-05-web' % label, polled.get('all_ok', False),
           'remote user polled the server web service every 2 s: %d/%d ok, failures %s' % (polled.get('ok', 0), polled.get('requests', 0), polled.get('failures', [])[:3]))


def recovery(topo, record, label):
    """L2-03: kill -9 while connected, then the recovery entry; kill -9, then a restart that recovers by itself."""
    before = topo.snapshot()
    for case, restart in (('recover-entry', 'recover'), ('core-start', 'core-start'), ('reconnect', 'reconnect')):
        engine, line = topo.hold('%s-%s-hold.log' % (label, case))
        if line != 'READY':
            record('netsim.%s.L2-03-%s' % (label, case), False, 'did not connect: %r' % line)
            stop(engine)
            continue
        stop(engine, signal.SIGKILL)
        time.sleep(1)
        dirty = diff(before, topo.snapshot())
        if restart == 'recover':
            result = sh(topo.tools / 'asterlink-core', '--recover-network', ns=NS_HOST, check=False)
            how = '`asterlink-core --recover-network` exit %d %s' % (result.returncode, (result.stdout + result.stderr).strip()[:200])
        elif restart == 'core-start':
            # A Core start with no supervisor: it recovers first, then finds its channel closed and exits.
            result = sh(topo.tools / 'asterlink-core', ns=NS_HOST, check=False, stdin=subprocess.DEVNULL)
            how = 'a Core start (recovers before serving) exit %d' % result.returncode
        else:
            again, line = topo.hold('%s-%s-again.log' % (label, case))
            how = 'a new connect after the crash: %s' % line
            stop(again)
        time.sleep(2)
        left = diff(before, topo.snapshot())
        record('netsim.%s.L2-03-%s' % (label, case), bool(dirty) and not left,
               'kill -9 left %d changed lines (record, guard, rules, resolv.conf); %s; afterwards %s'
               % (len(dirty), how, 'identical to before' if not left else 'leftovers: ' + '; '.join(left[:10])))


def firewall_setup(kind):
    """Installs one firewall in the server namespace, allowing the SSH-like and web services like a real server would."""
    ports = (ECHO_PORT, HOSTWEB_PORT, HOST_UDP_PORT)
    if kind == 'ufw':
        sh('ufw', '--force', 'reset', ns=NS_HOST, check=False)
        for port in ports:
            sh('ufw', 'allow', str(port), ns=NS_HOST)
        sh('ufw', '--force', 'enable', ns=NS_HOST)
        return sh('ufw', 'status', 'verbose', ns=NS_HOST, check=False).stdout
    if kind == 'firewalld':
        daemon = subprocess.Popen(['ip', 'netns', 'exec', NS_HOST, 'firewalld', '--nofork', '--nopid'], stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        if not wait_for(lambda: sh('firewall-cmd', '--state', ns=NS_HOST, check=False).stdout.strip() == 'running', 60, 1):
            raise RuntimeError('firewalld did not start')
        for port in ports:
            sh('firewall-cmd', '--add-port=%d/tcp' % port, ns=NS_HOST)
            sh('firewall-cmd', '--add-port=%d/udp' % port, ns=NS_HOST)
        return 'firewalld pid %d; ' % daemon.pid + sh('firewall-cmd', '--list-all', ns=NS_HOST, check=False).stdout
    if kind == 'nftables':
        rules = ('table inet filter {\n chain input {\n  type filter hook input priority 0; policy drop;\n'
                 '  ct state established,related accept\n  iif "lo" accept\n  meta l4proto { 1, 58 } accept\n'
                 '  tcp dport { %d, %d } accept\n  udp dport %d accept\n }\n}\n' % (ECHO_PORT, HOSTWEB_PORT, HOST_UDP_PORT))
        path = Path('/tmp/asterlink-netsim-firewall.nft')
        path.write_text(rules)
        loaded = sh('nft', '-f', path, ns=NS_HOST, check=False)
        if loaded.returncode != 0:
            raise RuntimeError('nft -f: %s' % loaded.stderr.strip())
        return sh('nft', 'list', 'ruleset', ns=NS_HOST).stdout
    if kind == 'iptables-legacy':
        for tool in ('iptables', 'ip6tables'):
            for rule in (('-A', 'INPUT', '-m', 'conntrack', '--ctstate', 'RELATED,ESTABLISHED', '-j', 'ACCEPT'), ('-A', 'INPUT', '-i', 'lo', '-j', 'ACCEPT'),
                         ('-A', 'INPUT', '-p', 'tcp', '--dport', str(ECHO_PORT), '-j', 'ACCEPT'), ('-A', 'INPUT', '-p', 'tcp', '--dport', str(HOSTWEB_PORT), '-j', 'ACCEPT'),
                         ('-A', 'INPUT', '-p', 'udp', '--dport', str(HOST_UDP_PORT), '-j', 'ACCEPT'), ('-P', 'INPUT', 'DROP')):
                # ip6tables fails where IPv6 is disabled (the IPv4-only variant); IPv4 must succeed.
                sh(tool, *rule, ns=NS_HOST, check=tool == 'iptables')
        return sh('iptables', '-V', ns=NS_HOST).stdout + sh('iptables-save', ns=NS_HOST).stdout
    return 'no firewall'


def run_netsim(args, record, linux_native, host_arch):
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or not args.allow_network_changes or not shutil.which('ip'):
        record('netsim.prerequisites', False, 'Linux, root, iproute2 and --allow-network-changes (throw-away namespaces only)', status='BLOCKED')
        return
    out = Path(args.out or 'artifacts/native-linux/netsim').resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit('output exists: %s' % out)
    out.mkdir(parents=True, exist_ok=True)
    tools = Path(args.tools).resolve() if args.tools else build_tools(out, host_arch(), linux_native)
    firewall = args.firewall or 'none'
    full = args.profile == 'full'
    # Variants (handoff_linux.md 5.5): IPv4-only, dual stack with a node that carries IPv6, dual stack without.
    variants = [('v4', False, False), ('dual-node6', True, True), ('dual-no6', True, False)] if full else [('v4', False, False)]
    try:
        for label, ipv6, node_v6 in variants:
            label = label if firewall == 'none' else '%s-%s' % (firewall, label)
            topo = Topology(out / label, tools, ipv6=ipv6, node_v6=node_v6, docker=firewall == 'none')
            topo.out.mkdir(parents=True, exist_ok=True)
            try:
                topo.up()
                facts = firewall_setup(firewall)
                (topo.out / 'firewall.txt').write_text(facts)
                record('netsim.%s.topology' % label, True, 'namespaces up; node ss:%d; firewall %s; ipv6=%s node_ipv6=%s; path MTU %d'
                       % (topo.node['ss_port'], firewall, ipv6, node_v6, PATH_MTU))
                tuntest_full(topo, record, label, cycles=3 if full else 2)
                if label.endswith('v4'):
                    server_scenario(topo, record, label, soak_seconds=args.soak_seconds if full else 60,
                                    throughput_seconds=args.throughput_seconds if full else 0)
                    if full:
                        recovery(topo, record, label)
                elif ipv6:
                    server_scenario(topo, record, label, soak_seconds=45, throughput_seconds=0)
                leaks = (topo.out / 'router-dns.log').read_text().splitlines()
                record('netsim.%s.dns-leak' % label, not leaks, 'the on-link router resolver logged %d queries over the whole variant '
                       '(every name in this topology is looked up while connected; a query there is a leak): %s' % (len(leaks), leaks[:3]))
            finally:
                topo.down()
    finally:
        for secret in out.rglob('node-ready.json'):
            secret.unlink(missing_ok=True)
        if not args.tools:
            shutil.rmtree(out / 'tools', ignore_errors=True)
        record('netsim.cleanup', not any(ns in sh('ip', 'netns', 'list', check=False).stdout for ns in (NS_OUT, NS_HOST, NS_CTR)),
               'throw-away namespaces removed; the runner namespace was never changed')


# ---------------------------------------------------------------------------------------------------------------- dns

def run_dns(args, record, linux_native, host_arch):
    """L2-04, one mechanism, inside a throw-away container whose resolver configuration was prepared for it."""
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or not args.allow_network_changes:
        record('dns.prerequisites', False, 'Linux, root and --allow-network-changes (throw-away containers only)', status='BLOCKED')
        return
    mechanism = args.dns
    out = Path(args.out or 'artifacts/native-linux/dns').resolve()
    out.mkdir(parents=True, exist_ok=True)
    tools = Path(args.tools).resolve() if args.tools else build_tools(out, host_arch(), linux_native)
    # A 'physical' link with its resolver (answers 10.8.8.8) and the tunnel link with the tunnel's resolver (10.9.9.9).
    subprocess.run(['ip', 'link', 'add', 'dnshost', 'type', 'dummy'], capture_output=True)
    for args_ in (('addr', 'add', '10.77.0.53/32', 'dev', 'dnshost'), ('link', 'set', 'dnshost', 'up'),
                  ('link', 'add', 'asterlink0', 'type', 'dummy'), ('addr', 'add', '198.18.0.1/30', 'dev', 'asterlink0'),
                  # on the tunnel link itself: resolved binds a query to the link whose server it is, as on a real TUN
                  ('addr', 'add', '198.18.0.2/32', 'dev', 'asterlink0'), ('link', 'set', 'asterlink0', 'up')):
        subprocess.run(['ip', *args_], capture_output=True)
    if mechanism == 'resolved':
        # the 'physical' link's own server, as networkd or DHCP would give it to resolved
        for args_ in (('dns', 'dnshost', '10.77.0.53'), ('default-route', 'dnshost', 'true')):
            subprocess.run(['resolvectl', *args_], capture_output=True)
    physical_log, tunnel_log = out / 'physical-dns.log', out / 'tunnel-dns.log'
    physical_log.touch()
    tunnel_log.touch()
    actors = [subprocess.Popen(['python3', str(NETSIM), 'dns', '--listen', '10.77.0.53', '--answer', '10.8.8.8', '--log', str(physical_log)]),
              subprocess.Popen(['python3', str(NETSIM), 'dns', '--listen', '198.18.0.2', '--answer', '10.9.9.9', '--log', str(tunnel_log)])]
    try:
        time.sleep(1)
        state = Path(out / 'state')
        result = subprocess.run([str(tools / 'asterlink-linuxnet'), 'dns-cycle', '--allow-network-changes', '--state-dir', str(state),
                                 '--lookup', 'probe-%d.example.com' % os.getpid()], capture_output=True, text=True, timeout=120)
        (out / 'dns-cycle.json').write_text(result.stdout + result.stderr)
        report = json.loads(result.stdout) if result.stdout.strip().startswith('{') else {}
        lookup = report.get('lookup', {})
        captured = report.get('captured', {})
        record('dns.%s.detected' % mechanism, report.get('mechanism') == mechanism and not report.get('check_error'),
               'detected %r (expected %r); preflight check: %s' % (report.get('mechanism'), mechanism, report.get('check_error') or 'ok'))
        record('dns.%s.captured' % mechanism, not report.get('capture_error') and '10.9.9.9' in (lookup.get('addrs') or []),
               'capture error=%r; a system lookup while captured got %s (tunnel resolver answers 10.9.9.9, the physical one 10.8.8.8); state %s'
               % (report.get('capture_error'), lookup.get('addrs'), json.dumps(captured, ensure_ascii=False)[:500]))
        record('dns.%s.restored' % mechanism, not report.get('restore_error') and report.get('restored_identical') and not report.get('record_left'),
               'restore error=%r; configuration identical to before=%s; record left=%s; bootstrap for the Core\'s own lookups=%s'
               % (report.get('restore_error'), report.get('restored_identical'), report.get('record_left'), report.get('bootstrap')))
    finally:
        for process in actors:
            process.kill()
        subprocess.run(['ip', 'link', 'del', 'asterlink0'], capture_output=True)
        subprocess.run(['ip', 'link', 'del', 'dnshost'], capture_output=True)
