#!/usr/bin/env python3
"""Linux client test entry point (handoff_linux.md).

Implemented suites (round 1):
  foundation (runs anywhere)
    * apps/linux/toolchain.lock.json agrees with ci.yml, linux.yml, native/core/go.mod, the Mihomo gitlink and the
      Windows global.json (the GUI shares AsterLink.Shared and therefore the SDK)
    * apps/linux/.env.example is accepted by scripts/native_env.py and has exactly the macOS public keys
  core (runs on macOS and Linux)
    * the Go files linux/amd64 selects today are recorded (round 2 replaces the macOS/placeholder files)
    * Release-optimized linux/amd64 and linux/arm64 builds (scripts/build-native-linux.py): static ELF of the right
      machine, CGO off, no build tags, stripped, release-scrub clean with the 'linux' baseline
    * `go vet ./...` for linux/amd64 and linux/arm64
    * on a Linux host of the same architecture: `asterlink-core --version` prints the version and no engine revision,
      and the probe's own unit tests run
  probe (Linux only, root and --allow-network-changes; CI runners only)
    * builds a throw-away namespace topology (an 'internet' namespace with the controlled node, a traffic sink and
      an on-link 'router' resolver; a 'server' namespace whose only interface leads there) and runs
      asterlink-linuxprobe in the server namespace once per TUN variant. Meanwhile an SSH-like established session
      and fresh inbound connections come from a remote (not on-link) address. The runner's own namespace is never
      changed; its DNS/firewall facts are only read. Reports go to --output; docs/linux-tun-probe.md explains them.

Exit codes: 0 = PASS, 1 = FAIL, 3 = BLOCKED (a prerequisite is missing, so nothing was proven).
"""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINUX = ROOT / 'apps' / 'linux'
sys.path.insert(0, str(ROOT / 'scripts'))
import linux_native  # noqa: E402
import native_env  # noqa: E402

EXIT_PASS, EXIT_FAIL, EXIT_BLOCKED = 0, 1, 3
results = []


def record(case_id, ok, observed, status=None):
    status = status or ('PASS' if ok else 'FAIL')
    results.append({'case_id': case_id, 'status': status, 'observed': observed})
    print('%-8s %-34s %s' % (status, case_id, observed), flush=True)


# ---------------------------------------------------------------- foundation

def workflow_env(path, key):
    match = re.search(r"^\s*%s:\s*'([^']+)'" % key, path.read_text(), re.M)
    return match.group(1) if match else None


def run_foundation():
    lock = json.loads((LINUX / 'toolchain.lock.json').read_text())
    ci = ROOT / '.github' / 'workflows' / 'ci.yml'
    linux_yml = ROOT / '.github' / 'workflows' / 'linux.yml'
    go = lock['go']['version']
    record('lock.go', workflow_env(ci, 'GO_VERSION') == go == workflow_env(linux_yml, 'GO_VERSION'),
           'lock=%s ci.yml=%s linux.yml=%s' % (go, workflow_env(ci, 'GO_VERSION'), workflow_env(linux_yml, 'GO_VERSION')))

    tree = subprocess.run(['git', 'ls-tree', 'HEAD', 'native/third_party/Clash.Meta'], cwd=ROOT, capture_output=True, text=True).stdout.split()
    record('lock.mihomo', len(tree) >= 3 and tree[2] == lock['mihomo']['commit'],
           'lock=%s tree=%s' % (lock['mihomo']['commit'][:12], tree[2][:12] if len(tree) >= 3 else 'n/a'))

    gomod = (ROOT / 'native' / 'core' / 'go.mod').read_text()
    record('lock.sing_tun', re.search(r'github\.com/metacubex/sing-tun %s\b' % re.escape(lock['sing_tun']['version']), gomod) is not None,
           'lock=%s in native/core/go.mod' % lock['sing_tun']['version'])

    sdk = json.loads((ROOT / 'apps' / 'windows' / 'global.json').read_text())['sdk']['version']
    record('lock.dotnet', lock['dotnet']['sdk'] == sdk, 'lock=%s apps/windows/global.json=%s' % (lock['dotnet']['sdk'], sdk))

    workflow = linux_yml.read_text()
    runners = set(re.findall(r'\bubuntu-\d\d\.\d\d(?:-arm)?\b', workflow))
    pinned = set(lock['ci']['runners'])
    record('lock.runners', pinned <= runners and 'latest' not in workflow.replace('ubuntu-latest-', ''),
           'linux.yml uses %s; lock pins %s; no *-latest alias' % (sorted(runners), sorted(pinned)))

    nfpm = lock['nfpm']['downloads']
    record('lock.nfpm', all(re.fullmatch(r'[0-9a-f]{64}', d['sha256']) and lock['nfpm']['version'] in d['file'] for d in nfpm.values()),
           'nfpm %s with a sha256 per architecture' % lock['nfpm']['version'])
    unverified = [name for name, item in lock.items() if isinstance(item, dict) and not item.get('verified')]
    record('lock.verified', not unverified, 'every entry states how it was verified' if not unverified else 'missing: %s' % unverified)

    try:
        values = native_env.load_env_file(LINUX / '.env.example')
        record('env.example', set(values) == set(native_env.ALLOWED), 'accepted: ' + ', '.join(sorted(values)))
    except native_env.EnvError as error:
        record('env.example', False, str(error))
    strip = lambda text: [line for line in text.splitlines() if line and not line.startswith('#')]
    macos = (ROOT / 'apps' / 'macos' / '.env.example').read_text()
    record('env.same_keys_as_macos', strip(macos) == strip((LINUX / '.env.example').read_text()), 'public build values identical to macOS')


# ---------------------------------------------------------------- core

def go_run(args, arch='amd64'):
    return subprocess.run(['go', *args], cwd=linux_native.CORE, capture_output=True, text=True, env=linux_native.go_env(arch))


def host_arch():
    return {'x86_64': 'amd64', 'amd64': 'amd64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine().lower())


def load_build_script():
    """scripts/build-native-linux.py as a module (its file name has dashes)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('build_native_linux', ROOT / 'scripts' / 'build-native-linux.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_core(args):
    if not shutil.which('go'):
        record('go.toolchain', False, 'go not found; nothing was built', status='BLOCKED')
        return
    listed = go_run(['list', '-f', '{{join .GoFiles " "}}', './internal/network', './internal/engine', './cmd/asterlink-core'])
    record('split.linux_today', listed.returncode == 0,
           'linux/amd64 selects (round 2 replaces the macOS/placeholder ones): ' + ' | '.join(listed.stdout.split('\n')[:3]).strip()
           if listed.returncode == 0 else listed.stderr[-600:])

    build = load_build_script()
    out = Path(args.out).resolve() / 'build' if args.out else Path(tempfile.mkdtemp(prefix='asterlink-linux-build-'))
    if out.exists() and any(out.iterdir()):
        record('build.release', False, 'output %s exists and is not empty' % out)
        return
    out.mkdir(parents=True, exist_ok=True)
    info, problems = build.build(out, linux_native.ARCHES, '0.0.0-ci', optimized=True, tools=True)
    (out / 'build-info.json').write_text(json.dumps(info, indent=2) + '\n')
    for arch in linux_native.ARCHES:
        mine = [p for p in problems if p.startswith(arch + '/') or p.startswith(arch + ':')]
        entry = info['arches'].get(arch, {})
        core = entry.get('public', {}).get('asterlink-core', {})
        record('build.%s' % arch, not mine and bool(core),
               'asterlink-core %s bytes, ELF %s, static, stripped, CGO off, %d tools; scrub residue: %s' % (
                   core.get('size'), hex(linux_native.ELF_MACHINE[arch]), len(entry.get('tools', {})),
                   entry.get('release_scrub', {}).get('accepted_residue')) if not mine else '; '.join(mine)[-1500:])
    for arch in linux_native.ARCHES:
        vet = go_run(['vet', './...'], arch)
        record('vet.linux_%s' % arch, vet.returncode == 0, 'go vet ./... for linux/%s' % arch if vet.returncode == 0 else vet.stderr[-1500:])

    arch = host_arch()
    if sys.platform.startswith('linux') and arch in linux_native.ARCHES:
        core = out / arch / 'public' / 'asterlink-core'
        version = subprocess.run([str(core), '--version'], capture_output=True, text=True)
        printed = version.stdout.strip()
        record('core.version_output', version.returncode == 0 and printed == '0.0.0-ci',
               'native %s run printed %r (version only, no engine revision)' % (arch, printed))
        tests = subprocess.run(['go', 'test', '-count=1', './cmd/asterlink-linuxprobe'], cwd=linux_native.CORE, capture_output=True, text=True)
        record('probe.unit_tests', tests.returncode == 0, 'DNS encode/parse, snapshot diff, variants' if tests.returncode == 0 else tests.stdout[-1200:])
    else:
        record('core.version_output', False, 'needs a Linux host of the built architecture (this is %s/%s); CI runs it' % (sys.platform, platform.machine()), status='BLOCKED')


# ---------------------------------------------------------------- probe

NS_OUTER, NS_HOST = 'alp-outer', 'alp-host'
OUTER_IP, HOST_IP, LAN_DNS, LAN_ANSWER, REMOTE_IP = '10.200.0.1', '10.200.0.2', '10.200.0.53', '10.200.0.99', '203.0.113.7'
SINK_PORT, ECHO_PORT = 18088, 18022
MIN_UP_SECONDS = 10  # each tunnel stays up at least this long while the established session keeps echoing
VARIANTS = ('system', 'gvisor', 'mixed', 'system-strict', 'gvisor-strict', 'system-redirect')
NETSIM = ROOT / 'scripts' / 'linux' / 'netsim.py'


def sh(*command, check=True, ns=None, **kwargs):
    if ns:
        command = ('ip', 'netns', 'exec', ns) + command
    return subprocess.run(command, check=check, capture_output=True, text=True, **kwargs)


def spawn(ns, *command, env=None, log=None):
    return subprocess.Popen(('ip', 'netns', 'exec', ns) + command, env=env, stdout=log or subprocess.DEVNULL, stderr=subprocess.STDOUT)


def read_only_facts():
    """The runner's own (root namespace) DNS and firewall facts. Nothing is changed here."""
    facts = {'kernel': platform.release(), 'machine': platform.machine()}
    try:
        facts['os_release'] = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line).get('PRETTY_NAME', '').strip('"')
    except OSError:
        facts['os_release'] = 'unknown'
    resolv = Path('/etc/resolv.conf')
    facts['resolv_conf'] = 'symlink -> %s' % os.readlink(resolv) if resolv.is_symlink() else ('regular file' if resolv.exists() else 'missing')
    for unit in ('systemd-resolved', 'NetworkManager', 'systemd-networkd', 'ufw', 'firewalld', 'docker'):
        state = subprocess.run(['systemctl', 'is-active', unit], capture_output=True, text=True).stdout.strip()
        facts['unit.' + unit] = state or 'unknown'
    for tool, flag in (('nft', '--version'), ('iptables', '--version'), ('resolvectl', '--version'), ('ip', '-V')):
        if shutil.which(tool):
            out = subprocess.run([tool, flag], capture_output=True, text=True)
            facts['tool.' + tool] = (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr).strip() else 'present'
        else:
            facts['tool.' + tool] = 'absent'
    facts['rp_filter.default'] = Path('/proc/sys/net/ipv4/conf/default/rp_filter').read_text().strip()
    return facts


def topology_down():
    for ns in (NS_OUTER, NS_HOST):
        pids = sh('ip', 'netns', 'pids', ns, check=False).stdout.split()
        for pid in pids:
            subprocess.run(['kill', '-9', pid], capture_output=True)
        sh('ip', 'netns', 'del', ns, check=False)
    shutil.rmtree('/etc/netns/' + NS_HOST, ignore_errors=True)


def topology_up():
    topology_down()
    sh('ip', 'netns', 'add', NS_OUTER)
    sh('ip', 'netns', 'add', NS_HOST)
    sh('ip', 'link', 'add', 'alp-o', 'netns', NS_OUTER, 'type', 'veth', 'peer', 'name', 'alp-h', 'netns', NS_HOST)
    for args in (('addr', 'add', OUTER_IP + '/24', 'dev', 'alp-o'), ('addr', 'add', LAN_DNS + '/24', 'dev', 'alp-o'),
                 ('link', 'set', 'alp-o', 'up'), ('link', 'set', 'lo', 'up'), ('addr', 'add', REMOTE_IP + '/32', 'dev', 'lo')):
        sh('ip', *args, ns=NS_OUTER)
    for args in (('addr', 'add', HOST_IP + '/24', 'dev', 'alp-h'), ('link', 'set', 'alp-h', 'up'), ('link', 'set', 'lo', 'up'),
                 ('route', 'add', 'default', 'via', OUTER_IP)):
        sh('ip', *args, ns=NS_HOST)
    Path('/etc/netns/' + NS_HOST).mkdir(parents=True, exist_ok=True)
    Path('/etc/netns/%s/resolv.conf' % NS_HOST).write_text('nameserver %s\n' % LAN_DNS)
    # IPv6 duplicate address detection on the new veth ends a second or two later; the first variant's 'before'
    # snapshot must not catch a tentative link-local address, or its settling shows up as a TUN leftover.
    wait_for(lambda: all('tentative' not in sh('ip', '-6', 'addr', 'show', ns=ns, check=False).stdout for ns in (NS_OUTER, NS_HOST)), 15)


def wait_for(predicate, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def echo_once(bind):
    out = sh('python3', str(NETSIM), 'echo-once', '--bind', bind, '--connect', '%s:%d' % (HOST_IP, ECHO_PORT), ns=NS_OUTER, check=False).stdout
    try:
        return json.loads(out)
    except ValueError:
        return {'ok': False, 'error': 'no verdict: %r' % out[-200:]}


def hand_back(out: Path):
    """The probe runs under sudo: drop the node's throw-away secrets and give the evidence back to the invoking user,
    so that the artifact upload (which runs as that user) can read every file."""
    for secret in (out / 'node-ready.json', ):
        secret.unlink(missing_ok=True)
    shutil.rmtree(out / 'tools', ignore_errors=True)
    uid, gid = os.environ.get('SUDO_UID'), os.environ.get('SUDO_GID')
    if not uid or not gid:
        return
    for path in [out, *out.rglob('*')]:
        os.chown(path, int(uid), int(gid), follow_symlinks=False)


def run_probe(args):
    if not sys.platform.startswith('linux'):
        record('probe.prerequisites', False, 'Linux only (CI runners)', status='BLOCKED')
        return
    if os.geteuid() != 0 or not args.allow_network_changes or not shutil.which('ip'):
        record('probe.prerequisites', False, 'needs root, iproute2 and --allow-network-changes (it builds throw-away namespaces)', status='BLOCKED')
        return
    out = Path(args.out or 'artifacts/native-linux/probe').resolve()
    if out.exists():
        raise SystemExit('output exists: %s' % out)
    out.mkdir(parents=True)
    facts = read_only_facts()
    (out / 'runner-facts.json').write_text(json.dumps(facts, indent=2) + '\n')
    record('probe.runner_facts', True, '%s, kernel %s, resolv.conf %s, resolved %s, nft %s' % (
        facts['os_release'], facts['kernel'], facts['resolv_conf'], facts['unit.systemd-resolved'], facts['tool.nft']))

    arch = host_arch()
    tools = out / 'tools'
    for name in ('asterlink-linuxprobe', 'asterlink-testnode', 'asterlink-trafficsink'):
        built = linux_native.go_build(name, arch, tools / name, optimized=False)
        if built.returncode != 0:
            record('probe.build', False, '%s: %s' % (name, built.stderr[-800:]))
            return
    token = os.urandom(16).hex()
    env = dict(os.environ, ASTERLINK_SINK_TOKEN=token)
    processes, summary = [], {'runner': facts, 'variants': {}}
    try:
        topology_up()
        record('probe.topology', True, 'namespaces %s (node, sink, router DNS %s, remote %s) and %s (server %s)' % (
            NS_OUTER, LAN_DNS, REMOTE_IP, NS_HOST, HOST_IP))
        dns_log = out / 'router-dns.log'
        dns_log.touch()
        processes.append(spawn(NS_OUTER, 'python3', str(NETSIM), 'dns', '--listen', LAN_DNS, '--answer', LAN_ANSWER, '--log', str(dns_log)))
        processes.append(spawn(NS_OUTER, str(tools / 'asterlink-trafficsink'), '--listen', '127.0.0.1:%d' % SINK_PORT, env=env,
                               log=open(out / 'sink.log', 'w')))
        ready = out / 'node-ready.json'
        processes.append(spawn(NS_OUTER, str(tools / 'asterlink-testnode'), '--listen', OUTER_IP, '--status-listen', '127.0.0.1:0',
                               '--reality-dest', '', '--ready-file', str(ready), '--max-seconds', '1800', log=open(out / 'node.log', 'w')))
        processes.append(spawn(NS_HOST, 'python3', str(NETSIM), 'echo-server', '--listen', '%s:%d' % (HOST_IP, ECHO_PORT)))
        if not wait_for(lambda: ready.exists() and ready.stat().st_size > 0, 20) or not wait_for(lambda: echo_once(OUTER_IP).get('ok'), 10):
            record('probe.actors', False, 'test node or echo service did not come up (see node.log)')
            return
        node = json.loads(ready.read_text())
        record('probe.actors', True, 'node ss:%d, sink :%d, echo :%d, router DNS answering' % (node['ss_port'], SINK_PORT, ECHO_PORT))

        def node_bytes():
            text = sh('python3', str(NETSIM), 'get', 'http://%s/stats?t=%s' % (node['status_addr'], node['status_token']), ns=NS_OUTER, check=False).stdout
            try:
                return json.loads(text)
            except ValueError:
                return {}

        forwarded = 0
        for variant in VARIANTS:
            folder = out / variant
            stop_file, session_report = out / ('%s.session-stop' % variant), out / ('%s.session.json' % variant)
            session = spawn(NS_OUTER, 'python3', str(NETSIM), 'echo-client', '--bind', REMOTE_IP, '--connect', '%s:%d' % (HOST_IP, ECHO_PORT),
                            '--stop-file', str(stop_file), '--report', str(session_report), '--max-seconds', '400')
            time.sleep(1.5)  # the 'SSH session' is established before the tunnel comes up
            queries_before = len(dns_log.read_text().splitlines())
            node_before = node_bytes()
            probe = spawn(NS_HOST, str(tools / 'asterlink-linuxprobe'), '--allow-network-changes', '--variant', variant,
                          '--ready-file', str(ready), '--sink-port', str(SINK_PORT), '--lan-dns', LAN_DNS, '--output', str(folder),
                          '--hold-seconds', '30', '--max-seconds', '240',
                          env=dict(os.environ, ASTERLINK_PROBE_SINK_TOKEN=token), log=open(out / ('%s.probe.log' % variant), 'w'))
            inbound = {}
            if wait_for(lambda: (folder / 'ready').exists() or probe.poll() is not None, 120) and (folder / 'ready').exists():
                up_since = time.time()
                inbound['remote_new_connection'] = echo_once(REMOTE_IP)
                inbound['onlink_new_connection'] = echo_once(OUTER_IP)
                time.sleep(max(0.0, MIN_UP_SECONDS - (time.time() - up_since)))  # the SSH-like session keeps pinging
                (folder / 'release').write_text('')
            try:
                probe.wait(timeout=180)
            except subprocess.TimeoutExpired:
                probe.kill()
            inbound['remote_after_stop'] = echo_once(REMOTE_IP)
            stop_file.write_text('')
            try:
                session.wait(timeout=15)
            except subprocess.TimeoutExpired:
                session.kill()
            established = json.loads(session_report.read_text()) if session_report.exists() else {'survived': False, 'error': 'no report'}
            router_queries = len(dns_log.read_text().splitlines()) - queries_before
            node_after = node_bytes()
            report = json.loads((folder / 'report.json').read_text()) if (folder / 'report.json').exists() else {}
            checks = report.get('checks', {})
            entry = {
                'probe_exit': probe.returncode, 'device': report.get('device'), 'start_error': report.get('start_error'),
                'forward': checks.get('forward_download'), 'dns_system_resolver': checks.get('dns_system_resolver'),
                'dns_lan_resolver_direct': checks.get('dns_lan_resolver_direct'), 'dns_public_resolver_direct': checks.get('dns_public_resolver_direct'),
                'router_dns_queries_during_run': router_queries,
                'node_download_bytes': (node_after.get('download', 0) - node_before.get('download', 0)) if node_after and node_before else None,
                'established_inbound_session': established, 'inbound': inbound, 'min_up_seconds': MIN_UP_SECONDS,
                'leftovers_after_stop': sorted(report.get('leftovers_after_stop', {}).keys()),
                'changed_while_up': sorted(report.get('changes_while_up', {}).keys()),
            }
            summary['variants'][variant] = entry
            ok_forward = bool(entry['forward'] and entry['forward'].get('ok'))
            forwarded += ok_forward
            record('probe.%s' % variant, probe.returncode == 0 and bool(report) and not entry['start_error'],
                   'device=%s forward=%s system_dns=%s lan_dns=%s ssh_like=%s remote_new=%s leftovers=%s%s' % (
                       entry['device'], (entry['forward'] or {}).get('observed', 'n/a'),
                       (entry['dns_system_resolver'] or {}).get('observed', 'n/a'), (entry['dns_lan_resolver_direct'] or {}).get('observed', 'n/a'),
                       'kept' if established.get('survived') else 'broken(%s)' % established.get('error'),
                       inbound.get('remote_new_connection', {}).get('ok'), entry['leftovers_after_stop'] or 'none',
                       ' start_error=' + entry['start_error'] if entry['start_error'] else ''))
        record('probe.feasible', forwarded > 0, '%d of %d variants forwarded through the node' % (forwarded, len(VARIANTS)))
    finally:
        for process in processes:
            process.kill()
        topology_down()
        (out / 'probe-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
        hand_back(out)
        record('probe.cleanup', not any(ns in sh('ip', 'netns', 'list', check=False).stdout for ns in (NS_OUTER, NS_HOST)),
               'throw-away namespaces removed; the runner namespace was never changed')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--suite', action='append', choices=['foundation', 'core', 'probe'], required=True)
    parser.add_argument('--out', help='output directory for build products / probe reports')
    parser.add_argument('--allow-network-changes', action='store_true', help='probe: allowed to build throw-away namespaces')
    parser.add_argument('--report', help='write the results as JSON here')
    args = parser.parse_args()
    for suite in args.suite:
        {'foundation': run_foundation, 'core': lambda: run_core(args), 'probe': lambda: run_probe(args)}[suite]()
    if args.report:
        report = Path(args.report)
        report.write_text(json.dumps(results, indent=2) + '\n')
        if os.environ.get('SUDO_UID') and os.environ.get('SUDO_GID'):
            os.chown(report, int(os.environ['SUDO_UID']), int(os.environ['SUDO_GID']))
    statuses = {r['status'] for r in results}
    code = EXIT_FAIL if 'FAIL' in statuses else EXIT_BLOCKED if 'BLOCKED' in statuses else EXIT_PASS
    print('\n%s: %d case(s)' % ({EXIT_PASS: 'PASS', EXIT_FAIL: 'FAIL', EXIT_BLOCKED: 'BLOCKED'}[code], len(results)))
    return code


if __name__ == '__main__':
    sys.exit(main())
