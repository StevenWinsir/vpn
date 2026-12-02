"""The Linux packages on every supported distribution (handoff_linux.md round 5, L5-01 and L5-03), used by
scripts/test-native-linux.py --suite package-matrix (on a CI runner with Docker) and --suite package-machine (inside the
throw-away machine).

package-matrix builds, on the runner, two versions (VERSIONS) of the real packages of the runner's architecture with
scripts/package-native-linux.py (the same description, scripts and audit as a release; the daemon is the test build pinned to
the miniature API of round 3, the rpm signed with a throw-away key), then boots a privileged container of the distribution
with systemd as PID 1 and runs package-machine inside it. It also unpacks the tar.gz in the same distribution WITHOUT systemd
as init and checks that install.sh refuses. Nothing is installed on the runner itself.

package-machine (root inside the machine) goes through the life of a package with the distribution's own tools (apt, dnf,
zypper) and then of the tar.gz:

  L5-03.metadata    the only hard dependency is systemd; no weak dependency pulls a desktop library or a font
  L5-03.no_recommends  install without recommended packages: the package set grows by asterlink alone
  L5-01.rpm_signature  (rpm) the signature does not verify without the published key and verifies with it
  L5-01.install     service enabled and running (systemctl start returned after READY), files, modes, the group
  L5-01.preflight   `asterlink diagnose --json`: the daemon answers and every check of the machine passes
  L5-01.d3_connected  (systemd >= 242) remembered account, connect at start on, connected through the test node
  L5-01.upgrade     the newer package restarts the service (new process, new version on both sides of the socket)
  L5-01.d3_resumed  (systemd >= 242) after the upgrade the daemon signs in once by itself and is connected again
  L5-01.uninstall   removal while connected: service and files gone, the network (rules, routes, nftables, the
                    resolver file) equal to before connecting, lease released; deb keeps the data until purge, rpm does not
  L5-01.reinstall   (deb) removed but not purged, installed again: enabled and running again (the removal marker)
  L5-01.purge       nothing named asterlink left anywhere, no group, no unit, no package record
  L5-01.tar_*       the tar.gz: refused while the package is installed, install, upgrade, uninstall, uninstall --purge

Where systemd is older than 242 (Rocky and AlmaLinux 8, systemd 239) a unit cannot be put into a network namespace
(NetworkNamespacePath=), so the daemon there runs in the container's own namespace and the connect-at-start checks are not
run (the record says so); everything else is the same.
"""
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import daemon_suite as ds
import netsim_suite as ns
from daemon_suite import show, systemctl
from netsim_suite import NS_HOST, wait_for

ROOT = Path(__file__).resolve().parent.parent.parent
VERSIONS = ('0.9.0', '0.9.1')  # first install, then the upgrade
HELPERS = ('asterlink-daemontest', 'asterlink-testnode', 'asterlink-trafficsink', 'asterlink-linuxnet')
TEST_KEY = 'RPM-GPG-KEY-asterlink-test.asc'
CLI = Path('/usr/bin/asterlink')
DAEMON = Path('/usr/libexec/asterlink/asterlinkd')
STATE = Path('/var/lib/asterlink')
OWNED = {  # path: mode (the package's files)
    '/usr/libexec/asterlink/asterlinkd': 0o755, '/usr/bin/asterlink': 0o755, '/usr/lib/systemd/system/asterlinkd.service': 0o644,
    '/usr/share/polkit-1/actions/vip.asterlink.daemon.policy': 0o644, '/usr/lib/NetworkManager/conf.d/90-asterlink.conf': 0o644,
    '/usr/lib/systemd/network/10-asterlink.network': 0o644, '/usr/lib/sysusers.d/asterlink.conf': 0o644,
}
# Package names that a desktop dependency would bring (round 7 adds the GUI's weak dependencies; L5-03 keeps them out).
DESKTOP = re.compile(r'^(lib)?(x11|xcb|xext|xrender|xrandr|xi|xcursor|icu|fontconfig|freetype|gtk|gdk|cairo|pango|wayland|mesa|gl|egl|'
                     r'fonts?-|google-noto|noto|dejavu|adwaita|harfbuzz|libsecret|gnome|kde|qt)', re.I)

# name: (image, family). Tier 1 of handoff_linux.md section 3 plus openSUSE (L5-01).
DISTROS = {
    'ubuntu-22.04': ('ubuntu:22.04', 'deb'),
    'ubuntu-24.04': ('ubuntu:24.04', 'deb'),
    'debian-12': ('debian:12', 'deb'),
    'debian-13': ('debian:13', 'deb'),
    'rocky-8': ('rockylinux/rockylinux:8', 'dnf8'),
    'rocky-9': ('rockylinux/rockylinux:9', 'dnf'),
    'alma-8': ('almalinux:8', 'dnf8'),
    'alma-9': ('almalinux:9', 'dnf'),
    'fedora': ('fedora:latest', 'dnf'),
    'opensuse-leap-16': ('opensuse/leap:16.0', 'zypper'),
}
SETUP = {
    'deb': 'ENV DEBIAN_FRONTEND=noninteractive\nRUN apt-get update -qq && apt-get install -y -qq --no-install-recommends systemd systemd-sysv dbus '
           'python3 iproute2 nftables procps kmod util-linux passwd findutils gawk >/dev/null',
    'dnf': 'RUN dnf -y -q install systemd dbus python3 iproute nftables procps-ng kmod util-linux shadow-utils findutils gawk >/dev/null',
    # Rocky/Alma 8: the platform python is 3.6; the suite needs 3.8 or newer. The package itself needs no python.
    'dnf8': 'RUN dnf -y -q install systemd dbus python3.11 iproute nftables procps-ng kmod util-linux shadow-utils findutils gawk >/dev/null '
            '&& ln -sf /usr/bin/python3.11 /usr/local/bin/python3',
    'zypper': 'RUN zypper -n -q install --no-recommends systemd dbus-1 python3 iproute2 nftables procps kmod util-linux shadow findutils gawk >/dev/null',
}
DOCKERFILE = """FROM {image}
ENV container=docker
{setup}
RUN systemctl mask getty.target console-getty.service systemd-firstboot.service >/dev/null 2>&1; true
STOPSIGNAL SIGRTMIN+3
CMD ["/usr/lib/systemd/systemd"]
"""


def _module(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts' / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def packager():
    return _module('package_native_linux', 'package-native-linux.py')


# ------------------------------------------------------------------------------------------------ runner side

def build_packages(folder: Path, arch, versions=VERSIONS, formats=None, scratch: Path = None):
    """folder/<version>/<packages> for this architecture: the real description and scripts, a test daemon pinned to API_BASE
    on the development channel, the rpm signed with a throw-away key whose public half is folder/TEST_KEY. Needs gpg."""
    pkg = packager()
    builder = _module('build_native_linux', 'build-native-linux.py')
    scratch = Path(scratch or folder.parent / 'package-scratch')
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    try:
        signing = pkg.test_signing_key(scratch)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / TEST_KEY).write_text(signing['public'])
        nfpm = pkg.nfpm_binary()
        values = {'APP_ENV': 'development', 'API_BASE_URL': ds.API_BASE, 'WEBSITE_BASE_URL': 'https://www.asterlink.vip'}
        entries = []
        for version in versions:
            info, problems = builder.build(scratch / version, (arch,), version, optimized=True, tools=False, env_values=values)
            if problems:
                raise RuntimeError('build %s: %s' % (version, '; '.join(problems)))
            entries += pkg.package_set({arch: scratch / version / arch / 'public'}, folder / version, version, values['WEBSITE_BASE_URL'], nfpm,
                                       signing=signing, formats=formats or pkg.FORMATS, scratch=scratch / ('p-' + version))
        (folder / 'packages.json').write_text(json.dumps(entries, indent=2) + '\n')
        return entries
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def build_tools(out: Path, arch, linux_native):
    tools = out / 'tools'
    for name in HELPERS:
        built = linux_native.go_build(name, arch, tools / name, optimized=False)
        if built.returncode != 0:
            raise RuntimeError('%s: %s' % (name, built.stderr[-800:]))
    build_packages(tools / 'packages', arch)
    return tools


def run_matrix(args, record, linux_native, host_arch, import_results, hand_back_tree):
    import sys
    distro = args.distro
    if not shutil.which('docker') or not sys.platform.startswith('linux'):
        record('package-matrix', False, 'needs a Linux runner with Docker', status='BLOCKED')
        return
    image, family = DISTROS[distro]
    out = Path(args.out or 'artifacts/native-linux/package-' + distro).resolve()
    out.mkdir(parents=True, exist_ok=True)
    arch = host_arch()
    try:
        tools = build_tools(out, arch, linux_native)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        record('package.build', False, str(error)[-1500:])
        return
    entries = json.loads((tools / 'packages' / 'packages.json').read_text())
    record('package.build', True, '%d packages of %s for %s (versions %s), rpm signed with a throw-away key' % (
        len(entries), ', '.join(sorted({e['format'] for e in entries})), arch, ' and '.join(VERSIONS)))
    try:
        tar = next(e['file'] for e in entries if e['format'] == 'tar.gz' and e['app_version'] == VERSIONS[0])
        top = tar[:-len('.tar.gz')]
        # The same distribution without systemd as its init system: the tar installer must refuse and say why.
        refused = subprocess.run(['docker', 'run', '--rm', '-v', '%s:/pkg:ro' % (tools / 'packages' / VERSIONS[0]), image, 'sh', '-c',
                                  'cd /tmp && tar xzf /pkg/%s && ./%s/install.sh' % (tar, top)], capture_output=True, text=True, timeout=600)
        record('L5-01.tar_refuses_without_systemd', refused.returncode == 1 and 'systemd' in refused.stderr,
               '%s with a shell as PID 1: install.sh exited %d: %r' % (image, refused.returncode, refused.stderr.strip()[-200:]))
        dockerfile = DOCKERFILE.format(image=image, setup=SETUP[family])
        tag = 'asterlink-package:%s' % distro
        built = subprocess.run(['docker', 'build', '-q', '-t', tag, '-'], input=dockerfile, capture_output=True, text=True, timeout=1500)
        if built.returncode != 0:
            record('package.image', False, built.stderr[-1500:])
            return
        name = 'asterlink-package-%d' % os.getpid()
        subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
        started = subprocess.run(['docker', 'run', '-d', '--name', name, '--privileged', '--cgroupns=private', '--tmpfs', '/run', '--tmpfs', '/run/lock',
                                  '-v', '%s:/src:ro' % ROOT, '-v', '%s:/tools:ro' % tools, '-v', '%s:/out' % out, tag], capture_output=True, text=True)
        if started.returncode != 0:
            record('package.boot', False, started.stderr[-1500:])
            return
        began = time.time()
        try:
            state = ''
            while time.time() - began < 180:
                state = subprocess.run(['docker', 'exec', name, 'systemctl', 'is-system-running'], capture_output=True, text=True).stdout.strip()
                if state in ('running', 'degraded'):
                    break
                time.sleep(1)
            failed = subprocess.run(['docker', 'exec', name, 'systemctl', '--failed', '--no-legend', '--plain'], capture_output=True, text=True).stdout.strip()
            record('package.boot', state in ('running', 'degraded'), '%s booted with systemd as PID 1 in %.0f s: %s%s' % (
                image, time.time() - began, state, ' (failed units: %s)' % failed.replace('\n', '; ') if failed else ''))
            if state not in ('running', 'degraded'):
                return
            script = ('PYTHONDONTWRITEBYTECODE=1 python3 /src/scripts/test-native-linux.py --suite package-machine --distro %s --tools /tools '
                      '--allow-network-changes --out /out/run --report /out/inner-results.json' % distro)
            inner = subprocess.run(['docker', 'exec', name, 'bash', '-c', script], capture_output=True, text=True, timeout=3000)
            (out / 'container.log').write_text(inner.stdout + inner.stderr)
            if not import_results(out / 'inner-results.json', distro, image):
                record('package.suite', False, 'no results (exit %d): %s' % (inner.returncode, (inner.stdout + inner.stderr)[-1500:]))
        finally:
            journal = subprocess.run(['docker', 'exec', name, 'journalctl', '-b', '--no-pager', '-o', 'short-precise'], capture_output=True, text=True)
            (out / 'machine-journal.txt').write_text(journal.stdout)
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True)
    finally:
        shutil.rmtree(out / 'tools', ignore_errors=True)
        hand_back_tree(out)


# ------------------------------------------------------------------------------------------------ inside the machine

class Manager:
    """The distribution's own package tool."""

    def __init__(self, family):
        self.family = family
        self.kind = 'deb' if family == 'deb' else 'rpm'

    def _run(self, command, timeout=900):
        env = dict(os.environ, DEBIAN_FRONTEND='noninteractive', LC_ALL='C')
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, env=env)

    def packages(self):
        if self.kind == 'deb':
            out = self._run(['dpkg-query', '-W', '-f', '${Package} ${Status}\\n']).stdout
            return {line.split()[0] for line in out.splitlines() if line.endswith(' installed')}
        return set(self._run(['rpm', '-qa', '--qf', '%{NAME}\\n']).stdout.split())

    def installed(self):
        return 'asterlink' in self.packages()

    def install(self, path):
        if self.family == 'deb':
            return self._run(['apt-get', 'install', '-y', '-q', '--no-install-recommends', str(path)])
        if self.family == 'zypper':
            return self._run(['zypper', '-n', '-q', 'install', '--no-recommends', str(path)])
        return self._run(['dnf', '-y', '-q', 'install', '--setopt=install_weak_deps=False', str(path)])

    def upgrade(self, path):
        if self.family in ('dnf', 'dnf8'):
            return self._run(['dnf', '-y', '-q', 'upgrade', '--setopt=install_weak_deps=False', str(path)])
        return self.install(path)

    def remove(self):
        if self.family == 'deb':
            return self._run(['apt-get', 'remove', '-y', '-q', 'asterlink'])
        if self.family == 'zypper':
            return self._run(['zypper', '-n', '-q', 'remove', 'asterlink'])
        return self._run(['dnf', '-y', '-q', 'remove', 'asterlink'])

    def purge(self):
        return self._run(['apt-get', 'purge', '-y', '-q', 'asterlink'])

    def dependencies(self, path):
        """(hard dependencies, weak dependencies) as the package states them."""
        if self.kind == 'deb':
            fields = self._run(['dpkg-deb', '-f', str(path), 'Depends', 'Pre-Depends', 'Recommends', 'Suggests']).stdout
            hard, weak = [], []
            for line in fields.splitlines():
                key, _, value = line.partition(':')
                items = [v.strip() for v in value.split(',') if v.strip()]
                (hard if key in ('Depends', 'Pre-Depends') else weak).extend(items)
            return hard, weak
        hard = [r for r in self._run(['rpm', '-qp', '--requires', str(path)]).stdout.splitlines() if r and not r.startswith('rpmlib(')]
        weak = self._run(['rpm', '-qp', '--recommends', str(path)]).stdout.splitlines() + self._run(['rpm', '-qp', '--suggests', str(path)]).stdout.splitlines()
        return hard, [w for w in weak if w]


def os_release():
    try:
        values = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
    except OSError:
        return {}
    return {k: v.strip('"') for k, v in values.items()}


def systemd_version():
    first = systemctl('--version').stdout.splitlines()[:1]
    match = re.match(r'systemd (\d+)', first[0]) if first else None
    return int(match.group(1)) if match else 0


class Run(ds.Run):
    def __init__(self, args, record):
        super().__init__(args, record)
        self.distro = args.distro
        image, family = DISTROS[self.distro]
        self.image, self.pm = image, Manager(family)
        self.packages = self.tools / 'packages'
        self.netns = False
        self.label = {'x86_64': 'x64', 'aarch64': 'arm64'}[os.uname().machine]

    def package(self, version, fmt):
        return self.packages / version / ('AsterLink-%s-linux-%s.%s' % (version, self.label, fmt))

    # ------------------------------------------------------------------------------------------- helpers
    def cli(self, *args, stdin=None, timeout=180):
        run = subprocess.run([str(CLI)] + [str(a) for a in args] + ['--json'], input=stdin, capture_output=True, text=True, timeout=timeout,
                             env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'})
        try:
            return run.returncode, json.loads(run.stdout.strip().splitlines()[-1]) if run.stdout.strip() else {}
        except ValueError:
            return run.returncode, {'unparsed': run.stdout[-300:], 'stderr': run.stderr[-300:]}

    def unit(self):
        return show('LoadState', 'ActiveState', 'SubState', 'UnitFileState', 'MainPID', 'StatusText')

    def daemon_version(self):
        out = subprocess.run([str(DAEMON), '--version'], capture_output=True, text=True).stdout.strip() if DAEMON.exists() else ''
        return out

    def files(self):
        """{path: (mode, owner)} of the package's files that exist."""
        found = {}
        for path in OWNED:
            p = Path(path)
            if p.exists():
                st = p.stat()
                found[path] = (st.st_mode & 0o7777, st.st_uid, st.st_gid)
        return found

    def group(self):
        return subprocess.run(['getent', 'group', 'asterlink'], capture_output=True, text=True).returncode == 0

    def resolv(self):
        try:
            return Path('/etc/resolv.conf').read_text()
        except OSError:
            return ''

    def root_snapshot(self):
        text = subprocess.run([str(self.tools / 'asterlink-linuxnet'), 'snapshot', '--state-dir', '/var/lib/asterlink-none'], capture_output=True, text=True).stdout
        try:
            return json.loads(text)
        except ValueError:
            return {}

    def root_diff(self):
        """Network differences of the machine namespace since the start. The snapshot also lists /var/lib/asterlink, whose
        content is judged separately by the data rule of each format (kept by remove, gone after purge or rpm erase)."""
        return [line for line in ns.diff(self.root_before, self.root_snapshot()) if not line.startswith('state directory')]

    def residue(self):
        """(left, systemd runtime bookkeeping): every path named *asterlink* outside the test's own folders."""
        # /tmp/asterlink-testnode-*: the test node of the topology (scripts/linux/netsim_suite.py), not the package.
        test = ('/src', '/tools', '/out', '/proc', '/sys', '/etc/netns', '/run/netns', '/run/alp-etc', '/usr/local/bin/python3', '/tmp/asterlink-testnode-')
        found = subprocess.run(['find', '/', '-xdev', '-iname', '*asterlink*'], capture_output=True, text=True).stdout.split()
        found += subprocess.run(['find', '/run', '-xdev', '-iname', '*asterlink*'], capture_output=True, text=True).stdout.split()
        found = sorted({p for p in found if not p.startswith(test)})
        bookkeeping = [p for p in found if p.startswith(('/run/systemd/', '/var/cache/'))]
        return [p for p in found if p not in bookkeeping], bookkeeping

    def drop_in(self, present):
        if present and self.netns:
            ds.DROPIN.parent.mkdir(parents=True, exist_ok=True)
            ds.DROPIN.write_text('# test only (scripts/linux/package_suite.py): the daemon lives in the server namespace of the topology\n'
                                 '[Service]\nNetworkNamespacePath=/run/netns/%s\n' % NS_HOST)
        elif not present:
            shutil.rmtree(ds.DROPIN.parent, ignore_errors=True)
        systemctl('daemon-reload')

    def wait_running(self, seconds=60):
        return wait_for(lambda: self.unit().get('SubState') == 'running', seconds, step=0.5)

    def status(self):
        return self.cli('status')[1]

    def tunnelled(self):
        seen = self.whoami()
        return bool(seen) and seen != ns.HOST4, seen

    # ------------------------------------------------------------------------------------------- phases
    def facts(self):
        info = os_release()
        self.systemd = systemd_version()
        self.netns = self.systemd >= 242
        self.record('package.machine', True, '%s (VERSION_ID %s), systemd %d, kernel %s, %s; %s' % (
            info.get('PRETTY_NAME', '?'), info.get('VERSION_ID', '?'), self.systemd, os.uname().release, os.uname().machine,
            'the daemon runs in the server namespace of the topology (connect-at-start checks run)' if self.netns else
            'systemd < 242 has no NetworkNamespacePath=: the daemon runs in the machine namespace and the connect-at-start checks do not run'))

    def signature(self):
        rpm = self.package(VERSIONS[0], 'rpm')
        before = subprocess.run(['rpm', '-K', str(rpm)], capture_output=True, text=True)
        imported = subprocess.run(['rpm', '--import', str(self.packages / TEST_KEY)], capture_output=True, text=True)
        after = subprocess.run(['rpm', '-K', str(rpm)], capture_output=True, text=True)
        text_before, text_after = (before.stdout + before.stderr).strip(), (after.stdout + after.stderr).strip()
        ok = imported.returncode == 0 and after.returncode == 0 and 'signatures ok' in text_after.lower() and 'not ok' not in text_after.lower() \
            and (before.returncode != 0 or 'not ok' in text_before.lower() or 'missing' in text_before.lower())
        self.record('L5-01.rpm_signature', ok, 'without the key: %r; after rpm --import of the published key: %r' % (
            text_before.split(':', 1)[-1].strip(), text_after.split(':', 1)[-1].strip()))

    def install_first(self):
        first = self.package(VERSIONS[0], self.pm.kind)
        hard, weak = self.pm.dependencies(first)
        names = [re.split(r'[\s(<>=]', h)[0] for h in hard]
        self.record('L5-03.metadata', names == ['systemd'] and not [w for w in weak if DESKTOP.match(w)],
                    'hard dependencies %s; weak dependencies %s (none is a desktop library or font)' % (hard, weak or 'none'))
        before = self.pm.packages()
        began = time.time()
        done = self.pm.install(first)
        took = time.time() - began
        added = sorted(self.pm.packages() - before)
        self.record('L5-03.no_recommends', done.returncode == 0 and added == ['asterlink'],
                    '%s without recommended packages: the installed set grew by %s (%.0f s)%s' % (
                        ' '.join(done.args[:4]), added, took, '' if done.returncode == 0 else '; ' + (done.stdout + done.stderr)[-600:]))
        if done.returncode != 0:
            return False
        return self.check_installed('L5-01.install', VERSIONS[0])

    def check_installed(self, case, version, previous_pid=None):
        unit = self.unit()
        files = self.files()
        modes_ok = all(files.get(p, (None,))[0] == m and files[p][1] == 0 and files[p][2] == 0 for p, m in OWNED.items())
        state_files = {p: oct(Path(p).stat().st_mode & 0o7777) if Path(p).exists() else 'missing'
                       for p in (str(STATE), str(STATE / 'device-id'), '/run/asterlink/control.sock')}
        ok = (unit.get('UnitFileState') == 'enabled' and unit.get('SubState') == 'running' and modes_ok and self.group()
              and state_files[str(STATE / 'device-id')] == '0o644' and state_files['/run/asterlink/control.sock'] == '0o666'
              and self.daemon_version() == version)
        if previous_pid is not None:
            ok = ok and unit.get('MainPID') not in ('0', previous_pid)
        self.record(case, ok, 'unit %s/%s (%s, pid %s%s); asterlinkd --version %r; %d of %d files at their paths with their modes, owned by root; '
                    'group asterlink %s; %s' % (
                        unit.get('UnitFileState'), unit.get('SubState'), unit.get('StatusText'), unit.get('MainPID'),
                        ', was %s' % previous_pid if previous_pid else '', self.daemon_version(),
                        sum(1 for p, m in OWNED.items() if files.get(p, (None,))[0] == m), len(OWNED), 'present' if self.group() else 'MISSING',
                        state_files))
        return ok

    def preflight(self, case='L5-01.preflight'):
        exit_code, report = self.cli('diagnose')
        checks = report.get('checks') or []
        failing = [c for c in checks if not c.get('ok')]
        self.record(case, exit_code == 0 and report.get('daemon') and checks and not failing,
                    'asterlink diagnose: exit %d, daemon %s (%s), system %r, checks %s' % (
                        exit_code, report.get('daemon'), report.get('daemon_version'), report.get('system'),
                        ', '.join('%s=%s' % (c.get('name'), 'ok' if c.get('ok') else c.get('code')) + ('(%s)' % c['value'] if c.get('value') else '')
                                  for c in checks) or report))

    def d3_connect(self):
        self.before_connect = self.topo.snapshot()
        self.resolv_before = self.resolv()
        login = self.cli('login', '--email', ds.EMAIL, '--password-stdin', '--remember', stdin=self.password + '\n')
        use = self.cli('use', '1')
        connect = self.cli('connect', timeout=200)
        auto = self.cli('autoconnect', 'on')
        tunnelled, seen = self.tunnelled()
        status = self.status()
        ok = all(code == 0 for code, _ in (login, use, connect, auto)) and status.get('state') == 'connected' and tunnelled \
            and status.get('remembered') and status.get('autoconnect')
        self.record('L5-01.d3_connected', ok, 'login --remember %d, use 1 %d, connect %d, autoconnect on %d; state %s, line %s, remembered %s, '
                    'connect at start %s; the web site sees %r (the server is %s)' % (
                        login[0], use[0], connect[0], auto[0], status.get('state'), (status.get('line') or {}).get('name'),
                        status.get('remembered'), status.get('autoconnect'), seen, ns.HOST4))
        return ok

    def upgrade(self, connected):
        pid = self.unit().get('MainPID')
        logins = self.api_state().get('logins', 0)
        done = self.pm.upgrade(self.package(VERSIONS[1], self.pm.kind))
        if done.returncode != 0:
            self.record('L5-01.upgrade', False, 'upgrade failed: %s' % (done.stdout + done.stderr)[-800:])
            return
        self.wait_running()
        ok = self.check_installed('L5-01.upgrade', VERSIONS[1], previous_pid=pid)
        exit_code, report = self.cli('diagnose')
        self.record('L5-01.upgrade_versions', ok and exit_code == 0 and report.get('daemon_version') == VERSIONS[1] and report.get('app_version') == VERSIONS[1],
                    'after the upgrade the command line is %s and the daemon answers as %s (exit %d; an old daemon would refuse it)' % (
                        report.get('app_version'), report.get('daemon_version'), exit_code))
        if not connected:
            return
        back = wait_for(lambda: self.status().get('state') == 'connected', 90, step=1.0)
        state = self.api_state()
        tunnelled, seen = self.tunnelled()
        self.record('L5-01.d3_resumed', back and tunnelled and state.get('logins', 0) == logins + 1 and VERSIONS[1] in (state.get('app_versions') or []),
                    'connected again by itself: %s; the API saw %d new sign-in(s), app versions %s; the web site sees %r' % (
                        back, state.get('logins', 0) - logins, state.get('app_versions'), seen))

    def uninstall(self, connected):
        logouts = self.api_state().get('logouts', 0)
        done = self.pm.remove()
        unit = self.unit()
        left = [p for p in OWNED if Path(p).exists()]
        problems = []
        if connected:
            # The snapshot also lists /var/lib/asterlink; its content is judged by the data rule below, not as network state.
            problems = [line for line in ns.diff(self.before_connect, self.topo.snapshot()) if not line.startswith('state directory')]
            if self.resolv() != self.resolv_before:
                problems.append('/etc/resolv.conf differs: %r' % self.resolv()[:200])
        root = self.root_diff()
        state = self.api_state()
        kept = STATE.joinpath('device-id').exists() and self.group()
        data_rule = kept if self.pm.kind == 'deb' else (not STATE.exists() and not self.group())
        released = not connected or (state.get('active_leases') == 0 and state.get('logouts', 0) == logouts + 1)
        self.record('L5-01.uninstall', done.returncode == 0 and unit.get('LoadState') == 'not-found' and not left and not problems and not root
                    and data_rule and released and not self.pm.installed(),
                    'removed %s: unit %s, package files left %s; %s; the machine namespace %s; lease released and signed out %s; %s' % (
                        'while connected' if connected else 'while running', unit.get('LoadState'), left or 'none',
                        ('network of the server namespace and /etc/resolv.conf equal to before connecting' if not problems else '; '.join(problems[:8]))
                        if connected else 'not connected (systemd < 242)', 'unchanged' if not root else '; '.join(root[:6]), released,
                        ('data and group kept until purge (deb)' if kept else 'data or group MISSING before purge') if self.pm.kind == 'deb' else
                        ('data and group removed with the package (rpm has no purge)' if data_rule else 'data or group LEFT after rpm erase')))

    def reinstall_after_remove(self):
        done = self.pm.install(self.package(VERSIONS[1], 'deb'))
        self.wait_running(30)
        unit = self.unit()
        self.record('L5-01.reinstall', done.returncode == 0 and unit.get('UnitFileState') == 'enabled' and unit.get('SubState') == 'running'
                    and not STATE.joinpath('.package-removed').exists(),
                    'removed but not purged, installed again: %s/%s (dpkg passed the old version; the removal marker made it a first install)' % (
                        unit.get('UnitFileState'), unit.get('SubState')))

    def purge(self, label='L5-01.purge'):
        if self.pm.kind == 'deb':
            done = self.pm.purge()
            if done.returncode != 0:
                self.record(label, False, 'apt-get purge failed: %s' % (done.stdout + done.stderr)[-600:])
                return
        self.clean(label, 'purge' if self.pm.kind == 'deb' else 'rpm erase (the uninstall above)')

    def clean(self, label, how):
        self.drop_in(False)
        left, bookkeeping = self.residue()
        units = systemctl('list-unit-files', 'asterlink*', '--no-legend').stdout.strip()
        record = self.pm.installed()
        root = self.root_diff()
        self.record(label, not left and not units and not self.group() and not record and not root and not STATE.exists(),
                    'after %s: files named asterlink %s; unit files %s; group %s; package record %s; /var/lib/asterlink %s; machine network %s%s' % (
                        how, left or 'none', units or 'none', 'present' if self.group() else 'none', 'present' if record else 'none',
                        'present' if STATE.exists() else 'gone', 'unchanged' if not root else '; '.join(root[:6]),
                        ' (systemd runtime bookkeeping, gone at reboot: %s)' % bookkeeping if bookkeeping else ''))
        self.drop_in(True)

    def tar_flow(self):
        work = Path('/var/tmp/asterlink-tar')
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        tops = {}
        for version in VERSIONS:
            subprocess.run(['tar', 'xzf', str(self.package(version, 'tar.gz')), '-C', str(work)], check=True)
            tops[version] = work / ('AsterLink-%s-linux-%s' % (version, self.label))
        run = lambda *c: subprocess.run([str(x) for x in c], capture_output=True, text=True, timeout=300)
        # 1. Refused while the distribution's package is installed.
        self.pm.install(self.package(VERSIONS[0], self.pm.kind))
        refused = run(tops[VERSIONS[0]] / 'install.sh')
        self.record('L5-01.tar_refuses_over_package', refused.returncode == 1 and self.pm.installed() and ('apt' in refused.stderr or 'dnf' in refused.stderr),
                    'install.sh with the %s package installed: exit %d, %r' % (self.pm.kind, refused.returncode, refused.stderr.strip()[-160:]))
        self.pm.remove()
        if self.pm.kind == 'deb':
            self.pm.purge()
        # 2. Install, preflight, upgrade.
        first = run(tops[VERSIONS[0]] / 'install.sh')
        self.wait_running(30)
        if not self.check_installed('L5-01.tar_install', VERSIONS[0]) or first.returncode != 0:
            self.record('L5-01.tar_install_output', False, 'exit %d: %s' % (first.returncode, (first.stdout + first.stderr)[-600:]))
        self.preflight('L5-01.tar_preflight')
        pid = self.unit().get('MainPID')
        second = run(tops[VERSIONS[1]] / 'install.sh')
        self.wait_running(30)
        self.check_installed('L5-01.tar_upgrade', VERSIONS[1], previous_pid=pid)
        self.record('L5-01.tar_upgrade_message', second.returncode == 0 and '已更新' in second.stdout, second.stdout.strip()[-160:])
        # 3. Uninstall (data kept), then uninstall --purge from the unpacked folder (the installed copy is gone).
        removed = run('/usr/libexec/asterlink/uninstall.sh')
        unit = self.unit()
        left = [p for p in list(OWNED) + ['/usr/libexec/asterlink'] if Path(p).exists()]
        root = self.root_diff()
        self.record('L5-01.tar_uninstall', removed.returncode == 0 and unit.get('LoadState') == 'not-found' and not left and not root
                    and STATE.joinpath('device-id').exists() and self.group(),
                    'uninstall.sh: exit %d, unit %s, files left %s, machine network %s, data and group kept: %s' % (
                        removed.returncode, unit.get('LoadState'), left or 'none', 'unchanged' if not root else root[:4],
                        STATE.joinpath('device-id').exists() and self.group()))
        purged = run(tops[VERSIONS[1]] / 'uninstall.sh', '--purge')
        if purged.returncode != 0:
            self.record('L5-01.tar_purge_output', False, (purged.stdout + purged.stderr)[-600:])
        shutil.rmtree(work, ignore_errors=True)
        self.clean('L5-01.tar_purge', 'uninstall.sh --purge')

    # ------------------------------------------------------------------------------------------- driver
    def run(self):
        self.out.mkdir(parents=True, exist_ok=True)
        self.facts()
        self.topo = ns.Topology(self.out, self.tools, ipv6=False, node_v6=False, docker=False, private_etc=True)
        try:
            self.resolver()
            self.root_before = self.root_snapshot()
            if self.netns:
                self.topo.up()
                if not self.start_api():
                    self.record('package.api', False, 'the miniature API did not start (see api.log)')
                    return
            self.drop_in(True)
            if self.pm.kind == 'rpm':
                self.signature()
            if not self.install_first():
                return
            self.preflight()
            connected = False
            for phase in ([self.d3_connect] if self.netns else []):
                try:
                    connected = phase()
                except Exception as error:  # noqa: BLE001 - recorded, the life cycle goes on
                    self.record('package.%s' % phase.__name__, False, 'raised %s: %s' % (type(error).__name__, str(error)[:300]))
            phases = [lambda: self.upgrade(connected), lambda: self.uninstall(connected)]
            if self.pm.kind == 'deb':
                phases.append(self.reinstall_after_remove)
            phases += [self.purge, self.tar_flow]
            for phase in phases:
                try:
                    phase()
                except Exception as error:  # noqa: BLE001
                    self.record('package.phase', False, 'raised %s: %s' % (type(error).__name__, str(error)[:300]))
        finally:
            (self.out / 'asterlinkd-journal-full.txt').write_text(self.journal())
            for process in self.processes:
                process.kill()
            self.topo.down()
            (self.out / 'node-ready.json').unlink(missing_ok=True)


def run_machine(args, record):
    import sys
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or not args.allow_network_changes or not args.tools or not args.distro:
        record('package.prerequisites', False, 'Linux, root, --distro, --tools and --allow-network-changes inside a throw-away systemd machine',
               status='BLOCKED')
        return
    if Path('/proc/1/comm').read_text().strip() != 'systemd':
        record('package.prerequisites', False, 'PID 1 is not systemd', status='BLOCKED')
        return
    Run(args, record).run()
