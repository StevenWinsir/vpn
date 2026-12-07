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
    * on a Linux host of the same architecture: `asterlinkd --version` prints the version and no engine revision,
      and the probe's own unit tests run
  netsim (round 2; Linux only, root and --allow-network-changes; CI runners or throw-away containers only)
    * the CI substitute of handoff_linux.md 11.1 (scripts/linux/netsim_suite.py): a server topology in throw-away
      namespaces where the PRODUCT engine connects to a controlled node: forwarding, bound control plane, DNS, IPv6
      (IPv4-only, dual stack with and without node IPv6), snapshot equality after disconnect, kill -9 recovery,
      a 10-minute SSH-like session and web service, cloud metadata, Docker-like forwarding, rp_filter=1, throughput.
      --firewall ufw|firewalld|nftables|iptables-legacy adds that firewall (used inside containers, see container)
  dns (round 2; inside a throw-away container prepared for one mechanism): --dns resolved|networkmanager|static
  container (round 2; Linux runner with Docker): builds the tools once and runs one netsim firewall variant or one
    dns mechanism inside a privileged container of the matching distribution (--container NAME, see CONTAINERS)
  systemd (round 3; root INSIDE a throw-away machine whose PID 1 is systemd, see scripts/linux/daemon_suite.py)
    * asterlinkd's packaged unit under real systemd: READY, files, hardening, connect, SIGTERM settles and restores, a crash
      restarts with the network restored (L3-02); read_snapshot during a long connect (L3-03); D4/D5 with real kernel
      credentials (L3-04); --machine container adds the logind stand-in (L3-05), --machine vm the SELinux checks (L3-06)
  systemd-container (round 3; Linux runner with Docker): builds the tools and an Ubuntu 24.04 image with systemd, boots it
    as a privileged throw-away container and runs the systemd suite inside it (--machine container)
  selinux-vm (round 3; Linux runner with QEMU): boots a Rocky Linux 9 cloud image (SELinux enforcing) in a throw-away
    virtual machine and runs the systemd suite inside it (--machine vm)
  cli (round 4; root INSIDE the throw-away systemd machine, see scripts/linux/cli_suite.py)
    * the asterlink command line and the server loop against the REAL backend (the billing world of backend/internal/api on
      a private PostgreSQL): login, lines, connect, traffic, disconnect with an exact ledger at 1x and 0.5x (L4-01); quota,
      plan end, device limit, full line, reassignment (L4-02); remembered account, one automatic sign-in, a refused password
      never retried (L4-03); connect at start across a daemon restart (L4-04); no password or token anywhere (L4-05); the
      exit codes (L4-06); asterlink-billtest B01/B02 on Linux
  cli-container (round 4; Linux runner with Docker): builds the tools and the backend world, boots the systemd image with
    PostgreSQL as a privileged throw-away container and runs the cli suite inside it
  gui (round 6; a Linux runner with the .NET SDK, Xvfb, dbus and gnome-keyring; see scripts/linux/gui_suite.py)
    * the Avalonia desktop app: locked restore, Release build with warnings as errors, the Linux and the shared C# tests
      (L6-01); every page and state drawn by the design preview with its words, the copy rules and no clipping (L6-02); the
      real window on Xvfb with and without a Secret Service, the encrypted session against gnome-keyring (L6-03); the brand
      and copy guards (L6-04); publishes the test build of the window for gui-container
  gui-desktop (round 6; root INSIDE the throw-away systemd machine with the backend world, the window from gui)
    * the installed window driven through AT-SPI on Xvfb: sign-in, line, connect, traffic, disconnect with an exact ledger,
      tray menu, close to tray with its notification, close without a tray asks and quits (L6-05); no plaintext (L6-03)
  gui-container (round 6; Linux runner with Docker): runs gui-desktop inside the privileged throw-away container
  probe (Linux only, root and --allow-network-changes; CI runners only)
    * builds a throw-away namespace topology (an 'internet' namespace with the controlled node, a traffic sink and
      an on-link 'router' resolver; a 'server' namespace whose only interface leads there) and runs
      asterlink-linuxprobe in the server namespace once per TUN variant. Meanwhile an SSH-like established session
      and fresh inbound connections come from a remote (not on-link) address. The runner's own namespace is never
      changed; its DNS/firewall facts are only read. Reports go to --output; docs/linux-tun-probe.md explains them.

Exit codes: 0 = PASS, 1 = FAIL, 3 = BLOCKED (a prerequisite is missing, so nothing was proven).
"""
import argparse
import hashlib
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
sys.path.insert(0, str(ROOT / 'scripts' / 'linux'))
import netsim_suite  # noqa: E402
import daemon_suite  # noqa: E402
import cli_suite  # noqa: E402
import package_suite  # noqa: E402
import soak_linux  # noqa: E402
import gui_suite  # noqa: E402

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

    # Round 6: the desktop app builds with exactly the locked UI framework and D-Bus library (and restores them in locked mode).
    packages = {}
    for project in ('AsterLink.Linux.App', 'AsterLink.Linux.Platform'):
        for name, version in re.findall(r'<PackageReference Include="([^"]+)" Version="([^"]+)"', (LINUX / project / ('%s.csproj' % project)).read_text()):
            packages.setdefault(name, set()).add(version)
    avalonia = {v for n, vs in packages.items() if n.startswith('Avalonia') for v in vs}
    record('lock.desktop', avalonia == {lock['avalonia']['version']} and packages.get('Tmds.DBus.Protocol') == {lock['tmds_dbus_protocol']['version']}
           and all((LINUX / p / 'packages.lock.json').is_file() for p in ('AsterLink.Linux.App', 'AsterLink.Linux.Platform', 'AsterLink.Linux.Tests')),
           'Avalonia packages %s, Tmds.DBus.Protocol %s; lock pins %s / %s; packages.lock.json for the app, the platform library and the tests' % (
               sorted(avalonia), sorted(packages.get('Tmds.DBus.Protocol', [])), lock['avalonia']['version'], lock['tmds_dbus_protocol']['version']))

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
    # handoff_linux.md 5.8: the network managers leave the Core's device alone (packaged in round 5).
    nm = (LINUX / 'packaging' / 'networkmanager' / '90-asterlink.conf').read_text()
    networkd = (LINUX / 'packaging' / 'systemd-networkd' / '10-asterlink.network').read_text()
    record('packaging.unmanaged', 'unmanaged-devices=interface-name:asterlink*' in nm and 'Name=asterlink*' in networkd
           and 'Unmanaged=yes' in networkd, 'NetworkManager and systemd-networkd fragments mark asterlink* unmanaged')
    # handoff_linux.md 6.1/6.2: the unit and the polkit action the daemon asks for.
    unit = (LINUX / 'packaging' / 'systemd' / 'asterlinkd.service').read_text()
    directives = {}
    for line in unit.splitlines():
        if '=' in line and not line.startswith('#'):
            key, _, value = line.partition('=')
            directives.setdefault(key.strip(), value.strip())
    caps = set(directives.get('CapabilityBoundingSet', '').split())
    unit_ok = (directives.get('Type') == 'notify' and directives.get('ExecStart') == '/usr/libexec/asterlink/asterlinkd'
               and directives.get('ExecStopPost') == '/usr/libexec/asterlink/asterlinkd --recover-network' and directives.get('Restart') == 'on-failure'
               and caps == {'CAP_NET_ADMIN', 'CAP_NET_RAW', 'CAP_NET_BIND_SERVICE', 'CAP_SYS_PTRACE'} and '@debug' in directives.get('SystemCallFilter', '')
               and directives.get('WantedBy') == 'multi-user.target' and directives.get('NoNewPrivileges') == 'yes'
               and int(directives.get('OOMScoreAdjust', '0')) < 0 and directives.get('ProtectKernelTunables') is None)
    record('packaging.systemd_unit', unit_ok, 'Type=notify, ExecStopPost recovery, Restart=on-failure, capabilities %s, ptrace refused by the '
           'filter, NoNewPrivileges, negative OOMScoreAdjust, /proc/sys writable' % sorted(caps))
    policy = (LINUX / 'packaging' / 'polkit' / 'vip.asterlink.daemon.policy').read_text()
    action = re.search(r'PolkitAction = "([^"]+)"', (linux_native.CORE / 'internal' / 'linuxd' / 'linuxd.go').read_text())
    record('packaging.polkit', bool(action) and '<action id="%s">' % action.group(1) in policy and '<allow_active>yes</allow_active>' in policy
           and '<allow_any>no</allow_any>' in policy and '<allow_inactive>no</allow_inactive>' in policy,
           'action %s: active local session yes, others no' % (action.group(1) if action else 'missing'))
    # Round 5: one description for deb, rpm and tar.gz; its file list is the one the matrix checks after installing.
    packager = package_suite.packager()
    description = packager.render_description(Path('/stage'), '1.0.0', 'amd64', 'https://www.example.invalid', '2026-01-01T00:00:00Z')
    listed = {dst: mode for _, dst, mode, kind in packager.contents(description) if kind != 'dir'}
    sources = [src for src, _, _, kind in packager.contents(description) if src and src.startswith(str(LINUX / 'packaging'))]
    record('packaging.description', listed == package_suite.OWNED and all(Path(s).is_file() for s in sources)
           and re.fullmatch(r'\d+\.\d+\.\d+', packager.app_version()) is not None,
           'nfpm.yaml lists %d files with the modes the matrix checks; every packaging source exists; apps/linux/VERSION %s' % (
               len(listed), packager.app_version()))
    # Round 7: the desktop app is staged next to the Go binaries and its system needs are weak dependencies only.
    staged = [src for src, dst, _, kind in packager.contents(description) if dst == str(package_suite.GUI)]
    weak = {}
    for fmt in ('deb', 'rpm'):
        block = re.search(r'(?ms)^  %s:\n(.*?)(?=^  \w|^\S)' % fmt, description.split('overrides:', 1)[1])
        items = re.search(r'(?ms)^    recommends:\n((?:      - .*\n)+)', block.group(1)) if block else None
        weak[fmt] = [line.strip()[2:] for line in items.group(1).splitlines() if line.strip()[2:]] if items else []
        weak[fmt + '_depends'] = re.findall(r'(?m)^      - (systemd.*)$', block.group(1).split('recommends:')[0]) if block else []
    record('packaging.desktop', staged == ['/stage/gui/AsterLink'] and weak['deb'] == package_suite.WEAK['deb'] and weak['rpm'] == package_suite.WEAK['rpm']
           and weak['deb_depends'] == ['systemd (>= 239)'] and weak['rpm_depends'] == ['systemd >= 239'],
           'the desktop app %s from the stage; deb recommends %s; rpm recommends %s; hard dependencies still only %s / %s' % (
               staged, weak['deb'], weak['rpm'], weak['deb_depends'], weak['rpm_depends']))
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


# handoff_linux.md 5.1: what a linux build must and must not link (round 1 recorded that it linked the macOS files).
LINUX_SPLIT = {
    './internal/network': ({'network_linux.go', 'linuxroutes.go', 'network.go'}, {'network_other.go', 'network_darwin.go', 'network_android.go'}),
    './internal/engine': ({'platform_linux.go', 'sysdns_linux.go', 'ipv6_linux.go', 'linuxcheck.go'},
                          {'platform_darwin.go', 'sysdns_darwin.go', 'ipv6_route_darwin.go', 'hooks_other.go', 'platform_other.go', 'platform_android.go'}),
}


def run_core(args):
    if not shutil.which('go'):
        record('go.toolchain', False, 'go not found; nothing was built', status='BLOCKED')
        return
    for arch in linux_native.ARCHES:
        problems = []
        for package, (must, never) in LINUX_SPLIT.items():
            listed = go_run(['list', '-f', '{{join .GoFiles " "}}', package], arch)
            files = set(listed.stdout.split())
            if listed.returncode != 0:
                problems.append('%s: %s' % (package, listed.stderr[-300:]))
            problems += ['%s lacks %s' % (package, f) for f in sorted(must - files)]
            problems += ['%s links %s' % (package, f) for f in sorted(never & files)]
        record('split.linux_%s' % arch, not problems, 'linux/%s links the Linux platform files only' % arch if not problems else '; '.join(problems))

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
        core = entry.get('public', {}).get('asterlinkd', {})
        record('build.%s' % arch, not mine and bool(core),
               'asterlinkd %s bytes, ELF %s, static, stripped, CGO off, %d tools; scrub residue: %s' % (
                   core.get('size'), hex(linux_native.ELF_MACHINE[arch]), len(entry.get('tools', {})),
                   entry.get('release_scrub', {}).get('accepted_residue')) if not mine else '; '.join(mine)[-1500:])
    for arch in linux_native.ARCHES:
        deps = go_run(['list', '-deps', './cmd/asterlinkd'], arch)
        linked = [p for p in linux_native.TEST_ONLY_PACKAGES if p in deps.stdout.split()]
        record('deps.asterlinkd_%s' % arch, deps.returncode == 0 and not linked and 'asterlink/core/internal/engine' in deps.stdout.split(),
               'asterlinkd links the engine in-process and no test-only package' if not linked else 'links %s' % linked)
        cli = go_run(['list', '-deps', './cmd/asterlink'], arch)
        heavy = [p for p in linux_native.TEST_ONLY_PACKAGES + ('asterlink/core/internal/engine', 'asterlink/core/internal/managed',
                                                              'asterlink/core/internal/meter', 'asterlink/core/internal/linuxd')
                 if p in cli.stdout.split()]
        record('deps.asterlink_%s' % arch, cli.returncode == 0 and not heavy and 'asterlink/core/internal/linuxcli' in cli.stdout.split(),
               'the command line is a remote control: no engine, no session state machine, no daemon code, no test-only package'
               if not heavy else 'links %s' % heavy)
    for arch in linux_native.ARCHES:
        vet = go_run(['vet', './...'], arch)
        record('vet.linux_%s' % arch, vet.returncode == 0, 'go vet ./... for linux/%s' % arch if vet.returncode == 0 else vet.stderr[-1500:])

    arch = host_arch()
    if sys.platform.startswith('linux') and arch in linux_native.ARCHES:
        daemon = out / arch / 'public' / 'asterlinkd'
        version = subprocess.run([str(daemon), '--version'], capture_output=True, text=True)
        printed = version.stdout.strip()
        record('core.version_output', version.returncode == 0 and printed == '0.0.0-ci',
               'native %s run of asterlinkd --version printed %r (version only, no engine revision)' % (arch, printed))
        cli = out / arch / 'public' / 'asterlink'
        printed = subprocess.run([str(cli), 'version'], capture_output=True, text=True)
        unreachable = subprocess.run([str(cli), 'status', '--json'], capture_output=True, text=True)
        record('cli.version_output', printed.returncode == 0 and printed.stdout.strip() == 'AsterLink 0.0.0-ci'
               and unreachable.returncode == 7 and '"daemon_unreachable"' in unreachable.stdout,
               'native %s run: `asterlink version` printed %r; with no daemon `asterlink status --json` exited %d with %s' % (
                   arch, printed.stdout.strip(), unreachable.returncode, unreachable.stdout.strip()))
        refused = subprocess.run([str(daemon)], capture_output=True, text=True) if os.geteuid() != 0 else None
        if refused is not None:
            record('daemon.refuses_non_root', refused.returncode == 1 and 'must run as root' in refused.stderr,
                   'started as uid %d: exit %d, %r' % (os.geteuid(), refused.returncode, refused.stderr.strip()[-120:]))
        tests = subprocess.run(['go', 'test', '-count=1', './cmd/asterlink-linuxprobe'], cwd=linux_native.CORE, capture_output=True, text=True)
        record('probe.unit_tests', tests.returncode == 0, 'DNS encode/parse, snapshot diff, variants' if tests.returncode == 0 else tests.stdout[-1200:])
        packages = ['./internal/linuxnet', './internal/network', './internal/engine', './internal/managed', './mobile',
                    './cmd/asterlink-tuntest', './cmd/asterlink-throughput', './cmd/asterlink-linuxnet',
                    './internal/linuxd', './internal/testapi', './cmd/asterlinkd', './cmd/asterlink-daemontest',
                    './internal/linuxcli', './cmd/asterlink', './cmd/asterlink-billtest']
        tests = subprocess.run(['go', 'test', '-count=1'] + packages, cwd=linux_native.CORE, capture_output=True, text=True)
        record('platform.unit_tests', tests.returncode == 0,
               'Linux platform layer, daemon and command-line unit tests (unprivileged: netlink reads, bound dial, resolver decisions, '
               'file capture, kernel peer credentials, daemon policy over a real socket, unattended sign-in, exit codes, no-echo '
               'password prompt on a pseudo-terminal) %s' % ' '.join(packages)
               if tests.returncode == 0 else (tests.stdout + tests.stderr)[-1500:])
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


# ---------------------------------------------------------------- container (round 2)

APT = 'export DEBIAN_FRONTEND=noninteractive; apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends %s >/dev/null'
DNF = 'dnf -y -q install %s >/dev/null'
# name: (image, setup shell, inner arguments). Each runs in its own privileged container: the container IS the throw-away
# machine whose firewall or resolver is configured (handoff_linux.md 11.1); the runner keeps its own configuration. The
# server topology itself runs in one as well: on the runners /etc/resolv.conf is a link into systemd-resolved's directory,
# and `ip netns exec` mounts the namespace's file onto the link's TARGET, so a namespace on the runner still looks like a
# resolved host and reaches the runner's own resolver (first CI run of round 2). The kernel and its TUN are the runner's.
CONTAINERS = {
    'fw-ufw': ('ubuntu:24.04', APT % 'python3 iproute2 iptables nftables ufw procps kmod',
               ['--suite', 'netsim', '--firewall', 'ufw', '--profile', 'short']),
    'fw-firewalld': ('rockylinux/rockylinux:9', DNF % 'python3 iproute firewalld nftables procps-ng dbus-daemon kmod'
                     + ' && mkdir -p /run/dbus && dbus-daemon --system --fork',
                     ['--suite', 'netsim', '--firewall', 'firewalld', '--profile', 'short']),
    'fw-nftables': ('debian:12', APT % 'python3 iproute2 nftables procps kmod',
                    ['--suite', 'netsim', '--firewall', 'nftables', '--profile', 'short']),
    'fw-iptables-legacy': ('ubuntu:22.04', APT % 'python3 iproute2 iptables nftables procps kmod'
                           + ' && update-alternatives --set iptables /usr/sbin/iptables-legacy >/dev/null'
                           + ' && update-alternatives --set ip6tables /usr/sbin/ip6tables-legacy >/dev/null',
                           ['--suite', 'netsim', '--firewall', 'iptables-legacy', '--profile', 'short']),
    'netsim-ubuntu-24.04': ('ubuntu:24.04', APT % 'python3 iproute2 iptables nftables procps kmod',
                            ['--suite', 'netsim', '--profile', 'full']),
    'netsim-ubuntu-22.04': ('ubuntu:22.04', APT % 'python3 iproute2 iptables nftables procps kmod',
                            ['--suite', 'netsim', '--profile', 'full']),
    'netsim-short': ('ubuntu:24.04', APT % 'python3 iproute2 iptables nftables procps kmod',
                     ['--suite', 'netsim', '--profile', 'short']),
    'dns-resolved': ('ubuntu:24.04', APT % 'python3 iproute2 systemd-resolved dbus kmod'
                     + '; mkdir -p /run/dbus && dbus-daemon --system --fork'
                     + ' && (umount /etc/resolv.conf || true) && rm -f /etc/resolv.conf'
                     + ' && ln -s ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf'
                     # the package's install script leaves a root-owned copy of the old resolv.conf there; resolved refuses it
                     + ' && rm -rf /run/systemd/resolve && (/usr/lib/systemd/systemd-resolved >/out/resolved.log 2>&1 &)'
                     + ' && for i in $(seq 30); do resolvectl status >/dev/null 2>&1 && break; sleep 0.5; done && resolvectl status | head -5',
                     ['--suite', 'dns', '--dns', 'resolved']),
    'dns-networkmanager': ('fedora:latest', DNF % 'python3 iproute NetworkManager dbus-daemon kmod'
                           + ' && mkdir -p /run/dbus /etc/NetworkManager/conf.d && dbus-daemon --system --fork'
                           + " && printf '[main]\\ndns=default\\nrc-manager=file\\nno-auto-default=*\\n[keyfile]\\n"
                           + "unmanaged-devices=interface-name:eth0;interface-name:dnshost;interface-name:asterlink0\\n' > /etc/NetworkManager/conf.d/90-asterlink-test.conf"
                           + ' && (umount /etc/resolv.conf || true) && rm -f /etc/resolv.conf && touch /etc/resolv.conf'
                           + ' && (NetworkManager --no-daemon >/out/nm.log 2>&1 &) && sleep 4'
                           + ' && nmcli con add type dummy ifname phys0 con-name phys0 ipv4.method manual ipv4.addresses 10.77.0.2/24'
                           + ' ipv4.gateway 10.77.0.1 ipv4.dns 10.77.0.53 ipv6.method disabled >/dev/null && nmcli con up phys0 >/dev/null && sleep 2',
                           ['--suite', 'dns', '--dns', 'networkmanager']),
    'dns-static': ('debian:12', APT % 'python3 iproute2 kmod'
                   + " && (umount /etc/resolv.conf || true) && printf 'nameserver 10.77.0.53\\noptions edns0\\n' > /etc/resolv.conf",
                   ['--suite', 'dns', '--dns', 'static']),
}


def run_container(args):
    name = args.container
    if not shutil.which('docker') or not sys.platform.startswith('linux'):
        record('container.%s' % name, False, 'needs a Linux runner with Docker', status='BLOCKED')
        return
    image, setup, inner = CONTAINERS[name]
    out = Path(args.out or 'artifacts/native-linux/container-' + name).resolve()
    out.mkdir(parents=True, exist_ok=True)
    tools = netsim_suite.build_tools(out, host_arch(), linux_native)
    script = 'set -e; %s; PYTHONDONTWRITEBYTECODE=1 python3 /src/scripts/test-native-linux.py %s --tools /tools --allow-network-changes ' \
             '--out /out/run --report /out/inner-results.json' % (setup, ' '.join(inner))
    command = ['docker', 'run', '--rm', '--privileged', '-v', '%s:/src:ro' % ROOT, '-v', '%s:/tools:ro' % tools, '-v', '%s:/out' % out,
               image, 'bash', '-c', script]
    began = time.time()
    run = subprocess.run(command, capture_output=True, text=True, timeout=3300)
    (out / 'container.log').write_text(run.stdout + run.stderr)
    inner_results = out / 'inner-results.json'
    if not inner_results.exists():
        record('container.%s' % name, False, 'no results from %s (exit %d): %s' % (image, run.returncode, (run.stdout + run.stderr)[-1500:]))
    else:
        for result in json.loads(inner_results.read_text()):
            record('%s.%s' % (name, result['case_id']), result['status'] == 'PASS', result['observed'], status=result['status'])
        record('container.%s' % name, True, '%s, %.0f s (setup and suite inside the container)' % (image, time.time() - began))
    shutil.rmtree(out / 'tools', ignore_errors=True)


# ---------------------------------------------------------------- systemd machines (round 3)

SYSTEMD_IMAGE = 'asterlink-systemd:ubuntu-24.04'
SYSTEMD_DOCKERFILE = """FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive container=docker
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends systemd systemd-sysv dbus python3 iproute2 nftables \\
    iptables procps kmod util-linux passwd >/dev/null && rm -rf /var/lib/apt/lists/*
RUN systemctl mask getty.target console-getty.service systemd-firstboot.service >/dev/null 2>&1; true
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
"""
# Round 4: the same machine with PostgreSQL for the backend world (its packaged cluster stays off; the suite runs its own).
CLI_IMAGE = 'asterlink-systemd-pg:ubuntu-24.04'
CLI_DOCKERFILE = SYSTEMD_DOCKERFILE.replace('passwd >/dev/null', 'passwd postgresql >/dev/null').replace(
    'console-getty.service systemd-firstboot.service', 'console-getty.service systemd-firstboot.service postgresql.service')
# Round 6: the same machine with a desktop for the window: a virtual display, a session bus, the accessibility bus and its
# Python bindings (the test drives the window as assistive technology does), xdotool and ImageMagick for input fallback and
# screenshots, the fonts the app's font chain names first, and the libraries the UI framework loads.
GUI_IMAGE = 'asterlink-systemd-gui:ubuntu-24.04'
GUI_DOCKERFILE = CLI_DOCKERFILE.replace('passwd postgresql >/dev/null', 'passwd postgresql xvfb xauth dbus-x11 at-spi2-core python3-gi gir1.2-atspi-2.0 '
                                        'python3-xlib xdotool imagemagick fonts-noto-cjk fontconfig libfontconfig1 libice6 libsm6 libx11-6 '
                                        'libxcursor1 libxrandr2 libxi6 libxext6 libxrender1 libgl1 >/dev/null')


def hand_back_tree(out: Path):
    uid, gid = os.environ.get('SUDO_UID'), os.environ.get('SUDO_GID')
    if uid and gid:
        for path in [out, *out.rglob('*')]:
            os.chown(path, int(uid), int(gid), follow_symlinks=False)


def import_results(path: Path, prefix, image):
    if not path.exists():
        return False
    for result in json.loads(path.read_text()):
        record('%s.%s' % (prefix, result['case_id']), result['status'] == 'PASS', result['observed'], status=result['status'])
    return True


def run_systemd_container(args, suite='systemd'):
    """L3-02..L3-05: the systemd suite inside a privileged Ubuntu 24.04 container booted with systemd as PID 1. The container is
    the throw-away machine; the runner's own systemd and network are never touched. Round 4 runs the cli suite the same way, in
    an image that also has PostgreSQL."""
    label = {'systemd': 'systemd-container', 'cli': 'cli-container', 'soak': 'soak-container', 'gui-desktop': 'gui-container'}[suite]
    if not shutil.which('docker') or not sys.platform.startswith('linux'):
        record(label, False, 'needs a Linux runner with Docker', status='BLOCKED')
        return
    out = Path(args.out or 'artifacts/native-linux/' + label).resolve()
    out.mkdir(parents=True, exist_ok=True)
    try:
        if suite == 'gui-desktop':
            tools = gui_suite.build_tools(out, host_arch(), linux_native, args.gui_publish and Path(args.gui_publish).resolve())
        else:
            tools = {'systemd': daemon_suite, 'cli': cli_suite, 'soak': soak_linux}[suite].build_tools(out, host_arch(), linux_native)
    except RuntimeError as error:
        record(label + '.build', False, str(error)[-1500:])
        return
    image, dockerfile = {'systemd': (SYSTEMD_IMAGE, SYSTEMD_DOCKERFILE), 'gui-desktop': (GUI_IMAGE, GUI_DOCKERFILE)}.get(suite, (CLI_IMAGE, CLI_DOCKERFILE))
    built = subprocess.run(['docker', 'build', '-q', '-t', image, '-'], input=dockerfile, capture_output=True, text=True, timeout=900)
    if built.returncode != 0:
        record(label + '.image', False, built.stderr[-1500:])
        return
    name = 'asterlink-systemd-%d' % os.getpid()
    subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
    run = subprocess.run(['docker', 'run', '-d', '--name', name, '--privileged', '--cgroupns=private', '--tmpfs', '/run', '--tmpfs', '/run/lock',
                          '-v', '%s:/src:ro' % ROOT, '-v', '%s:/tools:ro' % tools, '-v', '%s:/out' % out, image],
                         capture_output=True, text=True)
    if run.returncode != 0:
        record('systemd-container.boot', False, run.stderr[-1500:])
        return
    began = time.time()
    try:
        state = ''
        while time.time() - began < 120:
            state = subprocess.run(['docker', 'exec', name, 'systemctl', 'is-system-running'], capture_output=True, text=True).stdout.strip()
            if state in ('running', 'degraded'):
                break
            time.sleep(1)
        failed = subprocess.run(['docker', 'exec', name, 'systemctl', '--failed', '--no-legend', '--plain'], capture_output=True, text=True).stdout.strip()
        record(label + '.boot', state in ('running', 'degraded'), 'Ubuntu 24.04 container booted with systemd as PID 1 in %.0f s: %s%s' % (
            time.time() - began, state, ' (failed units: %s)' % failed.replace('\n', '; ') if failed else ''))
        if state not in ('running', 'degraded'):
            return
        extra = ' --soak-seconds %d' % args.soak_seconds if suite == 'soak' else ''
        script = ('PYTHONDONTWRITEBYTECODE=1 python3 /src/scripts/test-native-linux.py --suite %s --machine container --tools /tools%s '
                  '--allow-network-changes --out /out/run --report /out/inner-results.json' % (suite, extra))
        inner = subprocess.run(['docker', 'exec', name, 'bash', '-c', script], capture_output=True, text=True,
                               timeout=max(3600, args.soak_seconds + 2400) if suite == 'soak' else 3600)
        (out / 'container.log').write_text(inner.stdout + inner.stderr)
        if not import_results(out / 'inner-results.json', suite, 'ubuntu-24.04'):
            record(label + '.suite', False, 'no results (exit %d): %s' % (inner.returncode, (inner.stdout + inner.stderr)[-1500:]))
    finally:
        journal = subprocess.run(['docker', 'exec', name, 'journalctl', '-b', '--no-pager', '-o', 'short-precise'], capture_output=True, text=True)
        (out / 'machine-journal.txt').write_text(journal.stdout)
        subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
        shutil.rmtree(out / 'tools', ignore_errors=True)
        hand_back_tree(out)


ROCKY_IMAGE = 'https://dl.rockylinux.org/pub/rocky/9/images/x86_64/Rocky-9-GenericCloud-Base.latest.x86_64.qcow2'
SSH_PORT = 2222


def run_selinux_vm(args):
    """L3-06: the systemd suite inside a Rocky Linux 9 virtual machine (the distribution's own cloud image, SELinux enforcing
    by default) on QEMU, KVM when the runner offers it. The image is verified against the checksum published next to it."""
    needed = ('qemu-system-x86_64', 'qemu-img', 'cloud-localds', 'ssh', 'scp', 'ssh-keygen', 'curl')
    missing = [tool for tool in needed if not shutil.which(tool)]
    if missing or not sys.platform.startswith('linux') or host_arch() != 'amd64':
        record('selinux-vm', False, 'needs an x86_64 Linux runner with %s (missing %s)' % (', '.join(needed), missing), status='BLOCKED')
        return
    out = Path(args.out or 'artifacts/native-linux/selinux-vm').resolve()
    work = out / 'vm'
    work.mkdir(parents=True, exist_ok=True)
    tools = daemon_suite.build_tools(out, 'amd64', linux_native)
    base = work / 'rocky9.qcow2'
    if not base.exists():
        fetched = subprocess.run(['curl', '-fsSL', '--retry', '3', '-o', str(base), ROCKY_IMAGE], capture_output=True, text=True, timeout=1200)
        sums = subprocess.run(['curl', '-fsSL', '--retry', '3', ROCKY_IMAGE + '.CHECKSUM'], capture_output=True, text=True, timeout=120)
        if fetched.returncode != 0 or sums.returncode != 0:
            record('selinux-vm.image', False, 'download failed: %s %s' % (fetched.stderr[-300:], sums.stderr[-300:]), status='BLOCKED')
            return
        import hashlib
        digest = hashlib.sha256()
        with open(base, 'rb') as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b''):
                digest.update(chunk)
        published = re.findall(r'SHA256 \(([^)]+)\) = ([0-9a-f]{64})', sums.stdout)
        if not any(value == digest.hexdigest() for _, value in published):
            record('selinux-vm.image', False, 'sha256 %s is not in the published checksum file %s' % (digest.hexdigest(), published))
            return
        record('selinux-vm.image', True, 'Rocky Linux 9 GenericCloud image, sha256 %s matches the published %s' % (
            digest.hexdigest()[:16], [name for name, value in published if value == digest.hexdigest()]))
    overlay = work / 'disk.qcow2'
    overlay.unlink(missing_ok=True)
    subprocess.run(['qemu-img', 'create', '-q', '-f', 'qcow2', '-F', 'qcow2', '-b', str(base), str(overlay), '20G'], check=True)
    key = work / 'id_ed25519'
    for path in (key, Path(str(key) + '.pub')):
        path.unlink(missing_ok=True)
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
    (work / 'user-data').write_text('#cloud-config\nusers:\n  - name: ci\n    sudo: ALL=(ALL) NOPASSWD:ALL\n    lock_passwd: true\n'
                                    '    ssh_authorized_keys:\n      - %s\nssh_pwauth: false\n' % Path(str(key) + '.pub').read_text().strip())
    subprocess.run(['cloud-localds', str(work / 'seed.img'), str(work / 'user-data')], check=True)
    kvm = os.access('/dev/kvm', os.R_OK | os.W_OK)
    qemu = subprocess.Popen(['qemu-system-x86_64', '-machine', 'q35,accel=%s' % ('kvm' if kvm else 'tcg'), '-cpu', 'host' if kvm else 'max',
                             '-m', '3072', '-smp', '2', '-display', 'none', '-serial', 'file:%s' % (out / 'vm-console.log'), '-monitor', 'none',
                             '-drive', 'file=%s,if=virtio' % overlay, '-drive', 'file=%s,if=virtio,format=raw' % (work / 'seed.img'),
                             '-netdev', 'user,id=n0,hostfwd=tcp:127.0.0.1:%d-:22' % SSH_PORT, '-device', 'virtio-net-pci,netdev=n0'],
                            stdout=subprocess.DEVNULL, stderr=open(out / 'qemu.log', 'w'))
    ssh = ['ssh', '-q', '-o', 'StrictHostKeyChecking=no', '-o', 'UserKnownHostsFile=/dev/null', '-o', 'ConnectTimeout=5', '-i', str(key),
           '-p', str(SSH_PORT), 'ci@127.0.0.1']
    began = time.time()
    try:
        up = False
        while time.time() - began < (600 if kvm else 1500) and qemu.poll() is None:
            if subprocess.run(ssh + ['true'], capture_output=True, timeout=30).returncode == 0:
                up = True
                break
            time.sleep(5)
        record('selinux-vm.boot', up, 'Rocky Linux 9 booted (%s) and answered SSH after %.0f s' % ('KVM' if kvm else 'TCG emulation', time.time() - began))
        if not up:
            return
        setup = ('set -e; cat /etc/rocky-release; getenforce; sudo mkdir -p /src /tools /out; '
                 'sudo dnf -y -q install firewalld >/dev/null 2>&1 && sudo systemctl enable --now firewalld >/dev/null 2>&1 && echo firewalld-on || echo firewalld-unavailable')
        prepared = subprocess.run(ssh + [setup], capture_output=True, text=True, timeout=900)
        (out / 'vm-setup.log').write_text(prepared.stdout + prepared.stderr)
        record('selinux-vm.setup', prepared.returncode == 0, ' / '.join(prepared.stdout.split('\n')[:3]) + ('; ' + prepared.stdout.split('\n')[-2] if prepared.stdout.count('\n') > 2 else ''))
        archive = subprocess.run(['tar', '-C', str(ROOT), '-cz', 'scripts', 'apps/linux'], capture_output=True, check=True).stdout
        subprocess.run(ssh + ['sudo tar -C /src -xz'], input=archive, check=True, capture_output=True)
        archive = subprocess.run(['tar', '-C', str(tools), '-cz', '.'], capture_output=True, check=True).stdout
        subprocess.run(ssh + ['sudo tar -C /tools -xz'], input=archive, check=True, capture_output=True)
        script = ('sudo env PYTHONDONTWRITEBYTECODE=1 python3 /src/scripts/test-native-linux.py --suite systemd --machine vm --tools /tools '
                  '--allow-network-changes --out /out/run --report /out/inner-results.json; sudo chmod -R a+rX /out')
        inner = subprocess.run(ssh + [script], capture_output=True, text=True, timeout=2400)
        (out / 'vm-suite.log').write_text(inner.stdout + inner.stderr)
        fetched = subprocess.run(ssh + ['tar -C /out -cz .'], capture_output=True, timeout=300)
        if fetched.returncode == 0:
            subprocess.run(['tar', '-C', str(out), '-xz'], input=fetched.stdout, capture_output=True)
        if not import_results(out / 'inner-results.json', 'selinux', 'rocky-9'):
            record('selinux-vm.suite', False, 'no results (exit %d): %s' % (inner.returncode, (inner.stdout + inner.stderr)[-1500:]))
    finally:
        qemu.kill()
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(out / 'tools', ignore_errors=True)
        hand_back_tree(out)


# ---------------------------------------------------------------- packages (round 5)

def run_package(args):
    """L5-02 and the static half of L5-03: a release of both architectures exactly as an operator makes it (the CLI of
    scripts/package-native-linux.py with a release env file, rpm signed with a throw-away key when gpg is present), then an
    independent look at what came out: the audit, the private folder, the console sheet, each package's metadata and files."""
    sys.path.insert(0, str(ROOT / 'scripts'))
    import release_scrub
    import download_entry
    if not shutil.which('go'):
        record('package.toolchain', False, 'go not found; nothing was built', status='BLOCKED')
        return
    out = Path(args.out or tempfile.mkdtemp(prefix='asterlink-linux-package-')).resolve()
    out.mkdir(parents=True, exist_ok=True)
    env_file = out / 'release.env'
    example = (LINUX / '.env.example').read_text()
    env_file.write_text(re.sub(r'(?m)^APP_ENV=.*$', 'APP_ENV=release', example))
    signing = 'test' if shutil.which('gpg') else 'none'
    public = out / 'release'
    private = release_scrub.private_dir(public)
    for folder in (public, private):
        shutil.rmtree(folder, ignore_errors=True)
    began = time.time()
    made = subprocess.run([sys.executable, str(ROOT / 'scripts' / 'package-native-linux.py'), '--env-file', str(env_file), '--rpm-signing', signing,
                           '--release-dir', str(public)], capture_output=True, text=True, timeout=3000)
    (out / 'package.log').write_text(made.stdout + made.stderr)
    residue = next((line for line in made.stdout.splitlines() if line.startswith('accepted residue')), '')
    record('L5-02.package_script', made.returncode == 0, 'scripts/package-native-linux.py --env-file <APP_ENV=release> --rpm-signing %s: exit %d '
           'in %.0f s%s' % (signing, made.returncode, time.time() - began, '' if made.returncode == 0 else '; ' + (made.stdout + made.stderr)[-1500:]))
    if not public.is_dir():
        return
    packager = package_suite.packager()
    version = packager.app_version()
    names = [packager.file_name(version, arch, fmt) for arch in linux_native.ARCHES for fmt in packager.FORMATS]
    info = json.loads((private / 'release-info.json').read_text()) if (private / 'release-info.json').exists() else {}
    required = ['THIRD_PARTY_LICENSES.txt', 'SOURCE.txt', 'dependencies.cdx.json', 'release-info.json', download_entry.NAME] + \
        list(info.get('source_archives') or []) + ([info['rpm_public_key']] if info.get('rpm_public_key') else [])
    problems, accepted = packager.audit(public, private, names, required)
    record('L5-02.audit', not problems and info.get('channel') == 'release',
           'independent re-run of the audit over %s: public folder = the six packages and SHA256SUMS; every file, deb control file, maintainer '
           'script and rpm header inside them scanned with the linux baseline; zero problems; accepted residue: %s' % (
               ', '.join(names), release_scrub.summary(accepted)) if not problems else '; '.join(problems[:12]))
    private_names = sorted(p.name for p in private.iterdir())
    record('L5-02.private', not release_scrub.private_problems(private, required) and info.get('rpm_signing') == signing
           and len(info.get('packages', [])) == 6 and not info.get('modules_without_license_file') and info.get('gui_packages', 0) > 0,
           '%s: %s; rpm signing %s (trusted: %s); %d third-party modules and %d .NET packages of the desktop app (with its runtime), none '
           'without a licence' % (private.name, private_names, info.get('rpm_signing'), info.get('trusted_rpm_signature'),
                                  info.get('third_party_modules', 0), info.get('gui_packages', 0)))
    sheet = (private / download_entry.NAME).read_text(encoding='utf-8') if (private / download_entry.NAME).exists() else ''
    sheet_ok = all(('SHA-256：%s' % packager.sha256(public / n)) in sheet and ('文件大小（字节）：%d' % (public / n).stat().st_size) in sheet
                   for n in names if (public / n).exists())
    systems_ok = all(sheet.count('适用系统：%s' % download_entry.system_choice(f)) == 2 for f in packager.FORMATS) and '格式：' not in sheet
    record('L5-02.download_entry', sheet_ok and systems_ok and sheet.count('平台：linux') == 6,
           'the console sheet has 6 linux blocks (x64/arm64 x Ubuntu / Debian, the rpm family, other systems) filed by '
           '"适用系统" as the console lists it, whose SHA-256 and size equal the files')

    # Each package, opened like the audit does: the same files in all three formats, the declared metadata.
    for arch in linux_native.ARCHES:
        deb = release_scrub.deb_parts((public / packager.file_name(version, arch, 'deb')).read_bytes())
        rpm = release_scrub.rpm_parts((public / packager.file_name(version, arch, 'rpm')).read_bytes())
        tar_files, _ = release_scrub._tar_files((public / packager.file_name(version, arch, 'tar.gz')).read_bytes())
        top = packager.file_name(version, arch, 'tar.gz')[:-len('.tar.gz')] + '/'
        digest = lambda files, cut='': {p[len(cut):]: (m & 0o7777, hashlib.sha256(b).hexdigest()) for p, m, b in files if p.startswith(cut)}
        deb_files, rpm_files = digest(deb['files']), digest(rpm['files'])
        tar_payload = digest(tar_files, top + 'files/')
        tar_payload = {k.lstrip('/'): v for k, v in tar_payload.items()}
        record('package.same_content_%s' % arch, deb_files == rpm_files == tar_payload and len(deb_files) == len(package_suite.OWNED)
               and sorted('/' + p for p in deb_files) == sorted(package_suite.OWNED),
               '%d files, identical bytes and modes in the deb, the rpm and the tar.gz: %s' % (len(deb_files), sorted(deb_files)))
        control = deb['control'].get('control', '')
        header = rpm['header']
        fields = dict(line.split(': ', 1) for line in control.splitlines() if ': ' in line and not line.startswith(' '))
        requires = [n for n in header.get(1049, []) if not n.startswith('rpmlib(')]
        # Round 7: the desktop app's display libraries, fontconfig, a CJK font and the web-page opener are recommended, never required.
        record('package.metadata_%s' % arch, fields.get('Depends') == 'systemd (>= 239)' and fields.get('Recommends') == ', '.join(package_suite.WEAK['deb'])
               and requires == ['systemd'] and header.get(1050, [''])[0] == '239' and header.get(1007) == 'asterlink'
               and header.get(1014, '').startswith('Copyright AsterLink') and list(header.get(5046) or []) == package_suite.WEAK['rpm']
               and not header.get(5049) and 'Suggests' not in fields and fields.get('Architecture') == arch and header.get(1022) == packager.MACHINE[arch]
               and sorted(deb['control']) == ['control', 'md5sums', 'postinst', 'postrm', 'prerm'],
               'deb Depends %r, Recommends %r; rpm Requires %s >= %s, Recommends %s, License %r, build host %r, arch %s/%s; maintainer scripts %s' % (
                   fields.get('Depends'), fields.get('Recommends'), requires, header.get(1050, ['?'])[0], header.get(5046) or 'none',
                   header.get(1014), header.get(1007), fields.get('Architecture'), header.get(1022), sorted(deb['control'])))
        signature = rpm['signature']
        signed = 268 in signature or 1002 in signature
        record('package.rpm_signed_%s' % arch, signed if signing == 'test' else False,
               'rpm signature header tags %s (%s)' % (sorted(signature), 'RSA header and PGP signatures present' if signed else 'unsigned')
               if signing == 'test' else 'gpg is not installed here, so the package was not signed; CI signs it', status=None if signing == 'test' else 'BLOCKED')
        scripts = {p[len(top):]: (m, b) for p, m, b in tar_files if p.startswith(top) and not p.startswith(top + 'files/')}
        filled = all(b'@ASTERLINK_' not in b for _, b in scripts.values())
        executable = all(scripts.get(n, (0,))[0] & 0o111 for n in ('install.sh', 'uninstall.sh', 'scripts/postinstall.sh', 'scripts/preremove.sh', 'scripts/postremove.sh'))
        same_scripts = all(scripts.get('scripts/' + n, (0, b''))[1] == (LINUX / 'packaging' / 'scripts' / n).read_bytes()
                           for n in ('postinstall.sh', 'preremove.sh', 'postremove.sh'))
        same_maint = deb['control'].get('postinst', '').encode() == (LINUX / 'packaging' / 'scripts' / 'postinstall.sh').read_bytes() and \
            header.get(1024, '').strip() == (LINUX / 'packaging' / 'scripts' / 'postinstall.sh').read_text().strip()
        record('package.tar_layout_%s' % arch, filled and executable and same_scripts and same_maint and 'README.txt' in scripts,
               'tar.gz: %s; every @...@ field filled, scripts executable, the maintainer scripts byte-identical to the deb postinst and rpm %%post' % sorted(scripts))
    # The key and its passphrase reach the script through the environment only.
    source = (ROOT / 'scripts' / 'package-native-linux.py').read_text()
    options = re.findall(r"add_argument\('(--[\w-]+)'", source)
    record('package.no_key_on_command_line', not [o for o in options if re.search(r'key|pass|secret', o)] and 'NFPM_RPM_PASSPHRASE' in source,
           'options %s: none takes a key or a passphrase (ASTERLINK_RPM_SIGNING_KEY and NFPM_RPM_PASSPHRASE come from the environment)' % options)
    shutil.rmtree(public, ignore_errors=True)  # the evidence is the record and the private folder's metadata, not 100 MB of packages
    for name in private_names:
        if name.endswith('.tar.gz'):
            (private / name).unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--suite', action='append', choices=['foundation', 'core', 'probe', 'netsim', 'dns', 'container', 'systemd', 'package', 'package-matrix', 'package-machine',
                                                             'soak', 'soak-container',
                                                             'systemd-container', 'selinux-vm', 'cli', 'cli-container',
                                                             'gui', 'gui-desktop', 'gui-container'], required=True)
    parser.add_argument('--out', help='output directory for build products / probe reports')
    parser.add_argument('--allow-network-changes', action='store_true', help='probe/netsim/dns: allowed to build throw-away namespaces')
    parser.add_argument('--report', help='write the results as JSON here')
    parser.add_argument('--tools', help='netsim/dns: prebuilt tools directory (inside containers)')
    parser.add_argument('--firewall', choices=['none', 'ufw', 'firewalld', 'nftables', 'iptables-legacy'], default='none')
    parser.add_argument('--profile', choices=['full', 'short'], default='full', help='netsim: full = all IPv6 variants, 10-minute hold, recovery, throughput')
    parser.add_argument('--soak-seconds', type=int, default=600, help='netsim full: how long the SSH-like session is held connected (L2-05)')
    parser.add_argument('--throughput-seconds', type=int, default=240, help='netsim full: throughput run inside the hold (L2-08)')
    parser.add_argument('--dns', choices=['resolved', 'networkmanager', 'static'], help='dns: the mechanism this container was prepared for')
    parser.add_argument('--container', choices=sorted(CONTAINERS), help='container: which matrix entry')
    parser.add_argument('--machine', choices=['container', 'vm'], default='container', help='systemd: the kind of throw-away machine it runs in')
    parser.add_argument('--distro', choices=sorted(package_suite.DISTROS), help='package-matrix / package-machine: which distribution')
    parser.add_argument('--gui-publish', help='gui-container: the published window the gui suite wrote (OUT/publish)')
    args = parser.parse_args()
    for suite in args.suite:
        {'foundation': run_foundation, 'core': lambda: run_core(args), 'probe': lambda: run_probe(args),
         'netsim': lambda: netsim_suite.run_netsim(args, record, linux_native, host_arch),
         'dns': lambda: netsim_suite.run_dns(args, record, linux_native, host_arch),
         'container': lambda: run_container(args), 'systemd': lambda: daemon_suite.run_systemd(args, record),
         'systemd-container': lambda: run_systemd_container(args), 'selinux-vm': lambda: run_selinux_vm(args),
         'cli': lambda: cli_suite.run_cli(args, record), 'cli-container': lambda: run_systemd_container(args, 'cli'),
         'package': lambda: run_package(args),
         'package-matrix': lambda: package_suite.run_matrix(args, record, linux_native, host_arch,
                                                            lambda path, prefix, image: import_results(path, prefix, image), hand_back_tree),
         'package-machine': lambda: package_suite.run_machine(args, record),
         'soak': lambda: soak_linux.run_soak(args, record), 'soak-container': lambda: run_systemd_container(args, 'soak'),
         'gui': lambda: gui_suite.run_gui(args, record, host_arch()), 'gui-desktop': lambda: gui_suite.run_desktop(args, record),
         'gui-container': lambda: run_systemd_container(args, 'gui-desktop')}[suite]()
        if suite in ('netsim', 'dns', 'container', 'systemd', 'cli', 'package-machine', 'soak', 'gui-desktop') and args.out:
            hand_back(Path(args.out).resolve())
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
