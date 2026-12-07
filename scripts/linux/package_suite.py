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
import pwd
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
GUI = Path('/usr/lib/asterlink/gui/AsterLink')
DESKTOP_FILE = Path('/usr/share/applications/vip.asterlink.AsterLink.desktop')
ICON_SIZES = (16, 22, 24, 32, 48, 64, 128, 256, 512)
ICONS = ['/usr/share/icons/hicolor/%dx%d/apps/asterlink.png' % (n, n) for n in ICON_SIZES] + ['/usr/share/icons/hicolor/scalable/apps/asterlink.svg']
OWNED = {  # path: mode (the package's files)
    '/usr/libexec/asterlink/asterlinkd': 0o755, '/usr/bin/asterlink': 0o755, '/usr/lib/systemd/system/asterlinkd.service': 0o644,
    '/usr/share/polkit-1/actions/vip.asterlink.daemon.policy': 0o644, '/usr/lib/NetworkManager/conf.d/90-asterlink.conf': 0o644,
    '/usr/lib/systemd/network/10-asterlink.network': 0o644, '/usr/lib/sysusers.d/asterlink.conf': 0o644,
    # Round 7: the desktop app, its menu entry and its icons.
    str(GUI): 0o755, str(DESKTOP_FILE): 0o644, **{icon: 0o644 for icon in ICONS},
}
# The desktop app's weak dependencies exactly as each format states them (apps/linux/packaging/nfpm.yaml, round 7): the X11
# client libraries, fontconfig, a CJK font and the web-page opener. Nothing else is recommended, and the only hard dependency
# stays systemd, so a server installed without recommended packages gets none of them (L5-03.no_recommends).
WEAK = {
    'deb': ['libx11-6', 'libice6', 'libsm6', 'libxrandr2', 'libxi6', 'libxcursor1', 'libxext6', 'libxfixes3', 'libfontconfig1', 'fonts-noto-cjk | fonts-wqy-microhei', 'xdg-utils'],
    'rpm': ['libX11', 'libICE', 'libSM', 'libXrandr', 'libXi', 'libXcursor', 'libXext', 'libXfixes', 'fontconfig', '(google-noto-sans-cjk-fonts or google-noto-sans-cjk-ttc-fonts or google-noto-sans-sc-fonts '
            'or noto-sans-sc-fonts or noto-sans-cjk-fonts)', 'xdg-utils'],
}
# The distributions whose machine also gets a desktop (Xvfb, a session bus, the accessibility bus): the round-7 desktop phase
# (L7-01 on Ubuntu with the deb, L7-02 on Fedora with the rpm, L7-03 and L7-05 on both).
DESKTOP_DISTROS = ('ubuntu-24.04', 'fedora')
DESKTOP_DISPLAY = ':98'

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
# What a desktop machine has before AsterLink comes (round 7): a virtual display and its resource tool, the session bus, the
# accessibility bus with its Python bindings (the test drives the window as assistive technology does), xdotool and ImageMagick,
# the desktop-file and icon-cache tools of a desktop, and the Chinese locale. Deliberately NO CJK font and none of the
# app's recommended packages beyond the X11 client libraries and fontconfig every desktop has: installing AsterLink with its
# recommendations must bring the font (L7-03 measures the missing glyphs before and after).
def _first_choices(kind):
    """The package each recommendation resolves to on a machine that has none of them: the first alternative."""
    return [item.strip('()').replace(' or ', '|').split('|')[0].strip() for item in WEAK[kind]]


# Inside the test machine the network is the test topology, with no way to the distribution's mirrors. So the recommended
# packages (and what they need) are downloaded into the package manager's own cache while the image is built, NOT installed;
# at install time the package manager still resolves the recommendations itself and only takes the files from its cache
# (dnf: cache only; apt: the archive cache, kept by removing the Docker image's clean-up hook). Then every font that can draw
# Chinese (any that has U+4E2D) is taken off the control desktop (Fedora's base has Droid Sans Fallback), so "before" really has no CJK font.
_NO_CJK_FONT = ('fc-list :charset=4e2d file | cut -d: -f1 | sort -u > /tmp/cjk-fonts '
                '&& { [ ! -s /tmp/cjk-fonts ] || cat /tmp/cjk-fonts | @OWNER@ | sort -u | xargs -r @REMOVE@; } '
                '&& rm -f /tmp/cjk-fonts && { fc-cache -f >/dev/null 2>&1 || true; } && test -z "$(fc-list :charset=4e2d)"')
DESKTOP_SETUP = {
    'deb': 'RUN apt-get install -y -qq --no-install-recommends xvfb xauth x11-xserver-utils dbus-x11 at-spi2-core python3-gi gir1.2-atspi-2.0 '
           'python3-xlib xdotool imagemagick desktop-file-utils gtk-update-icon-cache locales fontconfig libx11-6 libice6 libsm6 libfontconfig1 '
           '>/dev/null && sed -i "s/^# *zh_CN.UTF-8/zh_CN.UTF-8/" /etc/locale.gen && locale-gen >/dev/null '
           '&& rm -f /etc/apt/apt.conf.d/docker-clean && apt-get install -y -qq --download-only %s >/dev/null && %s' % (
               ' '.join(_first_choices('deb')),
               _NO_CJK_FONT.replace('@OWNER@', 'xargs -r dpkg -S | cut -d: -f1 | tr , "\\n" | tr -d " "')
               .replace('@REMOVE@', 'dpkg --remove --force-depends >/dev/null')),
    'dnf': 'RUN dnf -y -q install --setopt=install_weak_deps=False xorg-x11-server-Xvfb xrdb dbus-daemon at-spi2-core python3-gobject python3-xlib '
           'gobject-introspection xdotool ImageMagick desktop-file-utils gtk-update-icon-cache glibc-langpack-zh gsettings-desktop-schemas libX11 libICE libSM fontconfig >/dev/null '
           '&& echo keepcache=True >> /etc/dnf/dnf.conf && dnf -y -q install --downloadonly --setopt=install_weak_deps=False %s >/dev/null '
           '&& %s' % (' '.join(_first_choices('rpm')),
                      _NO_CJK_FONT.replace('@OWNER@', "xargs -r rpm -qf --qf '%{NAME}\\n'").replace('@REMOVE@', 'rpm -e --nodeps')),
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
        linux_native = _module('linux_native', 'linux_native.py')
        for version in versions:
            info, problems = builder.build(scratch / version, (arch,), version, optimized=True, tools=False, env_values=values)
            if problems:
                raise RuntimeError('build %s: %s' % (version, '; '.join(problems)))
            # The desktop app at the same version (the daemon admits only its own version) with the same public parameters.
            ok, detail = linux_native.publish_gui(arch, scratch / version / arch / 'public' / 'gui', version, values)
            if not ok:
                raise RuntimeError('desktop app %s: %s' % (version, detail))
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
        setup = SETUP[family] + ('\n' + DESKTOP_SETUP['deb' if family == 'deb' else 'dnf'] if distro in DESKTOP_DISTROS else '')
        dockerfile = DOCKERFILE.format(image=image, setup=setup)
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
            inner = subprocess.run(['docker', 'exec', name, 'bash', '-c', script], capture_output=True, text=True, timeout=4200)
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
            # --allow-unsigned-rpm is the website's openSUSE command (the release rpm is unsigned until U-82); using it here
            # proves this zypper knows the option, and it changes nothing for the signed test package.
            return self._run(['zypper', '-n', '-q', 'install', '--allow-unsigned-rpm', '--no-recommends', str(path)])
        return self._run(['dnf', '-y', '-q', 'install', '--setopt=install_weak_deps=False', str(path)])

    def install_recommended(self, path):
        """As a desktop user installs it: the distribution's default, recommended packages included."""
        if self.family == 'deb':
            return self._run(['apt-get', 'install', '-y', '-q', str(path)], timeout=1800)
        if self.family == 'zypper':
            return self._run(['zypper', '-n', '-q', 'install', '--allow-unsigned-rpm', str(path)], timeout=1800)
        # Cache only: the image build downloaded the recommendations (no mirror is reachable from the test topology).
        return self._run(['dnf', '-y', '-q', '-C', 'install', '--setopt=install_weak_deps=True', str(path)], timeout=1800)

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
        self.record('L5-03.metadata', names == ['systemd'] and weak == WEAK[self.pm.kind],
                    'hard dependencies %s; weak dependencies %s (only the desktop app\'s: X11 client libraries, fontconfig, a CJK font, the '
                    'web-page opener)' % (hard, weak or 'none'))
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
        left = [p for p in list(OWNED) + ['/usr/libexec/asterlink', '/usr/lib/asterlink'] if Path(p).exists()]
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

    # ------------------------------------------------------------------------------------------- desktop (round 7)
    DESKTOP_USER = 'carol'
    SESSION = Path('/usr/local/lib/al-test/gui_session.py')  # not named after the product: the residue check looks for that name

    def desktop_env(self, user, lang):
        entry = pwd.getpwnam(user)
        runtime = Path('/run/user/%d' % entry.pw_uid)
        runtime.mkdir(parents=True, exist_ok=True)
        os.chown(runtime, entry.pw_uid, entry.pw_gid)
        os.chmod(runtime, 0o700)
        return entry, {'HOME': entry.pw_dir, 'USER': user, 'LOGNAME': user, 'PATH': '/usr/bin:/bin', 'LANG': lang, 'DISPLAY': DESKTOP_DISPLAY,
                       'XDG_RUNTIME_DIR': str(runtime), 'NO_AT_BRIDGE': '1'}

    def as_user(self, user, command, lang='C.UTF-8', timeout=900, bus=True):
        entry, env = self.desktop_env(user, lang)
        prefix = ['setpriv', '--reuid', str(entry.pw_uid), '--regid', str(entry.pw_gid), '--init-groups', '--']
        return subprocess.run(prefix + (['dbus-run-session', '--'] if bus else []) + [str(c) for c in command], capture_output=True, text=True,
                              timeout=timeout, env=env, cwd='/')

    def self_test(self, user, program, report, lang, texts=None, shot=None):
        """The program's own report of one real window (handoff_linux.md L7-03): render scale, the fonts that drew the app's copy
        and every character no font could draw; with shot, a screenshot of the display while the window is up."""
        entry, env = self.desktop_env(user, lang)
        Path(report).unlink(missing_ok=True)
        command = ['setpriv', '--reuid', str(entry.pw_uid), '--regid', str(entry.pw_gid), '--init-groups', '--', 'dbus-run-session', '--',
                   str(program), '--self-test', str(report), '--hold', '5'] + (['--glyph-text', str(texts)] if texts else [])
        log = open(self.desktop_out / ('self-test-%s.log' % Path(report).stem), 'w')
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env, cwd='/')
        if shot:
            seen = wait_for(lambda: subprocess.run(['xdotool', 'search', '--onlyvisible', '--class', 'AsterLink'], capture_output=True,
                                                   env=dict(os.environ, DISPLAY=DESKTOP_DISPLAY)).returncode == 0 or process.poll() is not None, 90, step=0.5)
            if seen and process.poll() is None:
                time.sleep(2)
                Path(shot).parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(['import', '-window', 'root', str(shot)], capture_output=True, env=dict(os.environ, DISPLAY=DESKTOP_DISPLAY))
        try:
            process.wait(timeout=180)
        except subprocess.TimeoutExpired:
            process.kill()
        try:
            return json.loads(Path(report).read_text())
        except (OSError, ValueError):
            return {'exit': process.returncode}

    def extract_gui(self, package, target: Path):
        """The desktop program out of a package, without installing it (the scrub's own readers of deb and rpm)."""
        import sys
        sys.path.insert(0, str(ROOT / 'scripts'))
        import release_scrub
        data = Path(package).read_bytes()
        parts = release_scrub.deb_parts(data) if str(package).endswith('.deb') else release_scrub.rpm_parts(data)
        body = next(b for p, _, b in parts['files'] if p.lstrip('./').endswith('usr/lib/asterlink/gui/AsterLink'))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)
        target.chmod(0o755)
        return target

    def desktop_entry(self):
        values = {}
        for line in DESKTOP_FILE.read_text(encoding='utf-8').splitlines():
            if '=' in line and not line.startswith('#'):
                key, _, value = line.partition('=')
                values.setdefault(key.strip(), value.strip())
        command = ' '.join(word for word in values.get('Exec', '').split() if not re.fullmatch(r'%[fFuUdDnNickvm]', word))
        return values, command

    @staticmethod
    def png_size(path):
        data = Path(path).read_bytes()[:24]
        if data[:8] != b'\x89PNG\r\n\x1a\n' or data[12:16] != b'IHDR':
            return None
        return int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')

    def set_resources(self, text):
        """Replaces the display's resource database with text and returns the Xft.dpi it then holds (or what went wrong)."""
        program = ('import sys\nfrom Xlib import X, Xatom, display\nd = display.Display(sys.argv[1])\nroot = d.screen().root\n'
                   'atom = d.intern_atom("RESOURCE_MANAGER")\nif sys.argv[2]:\n    root.change_property(atom, Xatom.STRING, 8, sys.argv[2].encode())\n'
                   'else:\n    root.delete_property(atom)\nd.sync()\nvalue = root.get_full_property(atom, X.AnyPropertyType)\n'
                   'print(value.value.decode() if value else "")\n')
        done = subprocess.run(['python3', '-c', program, DESKTOP_DISPLAY, text], capture_output=True, text=True, timeout=30)
        if done.returncode != 0:
            return 'nothing (%s)' % done.stderr.strip()[-300:]
        found = re.search(r'^Xft\.dpi:\s*(\S+)', done.stdout, re.M)
        return found.group(1) if found else ('nothing' if not text else 'nothing (%r)' % done.stdout[:200])

    def weak_satisfied(self):
        installed = self.pm.packages()
        missing = []
        for item in WEAK[self.pm.kind]:
            names = [n.strip(' ()') for n in re.split(r'\||\bor\b', item)]
            if not any(n in installed for n in names):
                missing.append(item)
        return missing

    def desktop(self):
        """Round 7 on a desktop machine (Ubuntu with the deb: L7-01; Fedora with the rpm: L7-02; both: L7-03, L7-05): the package
        installed as a desktop user installs it, its menu entry and icons, the window started from the menu entry's Exec line as a
        member of the asterlink group, the tray, closing to the tray, one window per user, the window without a panel, the app's copy
        in Chinese with no missing glyph, 150 % scaling, the update while the window is open, and the removal."""
        import gui_suite
        prefix = 'L7-01' if self.pm.kind == 'deb' else 'L7-02'
        user = self.DESKTOP_USER
        first, second = self.package(VERSIONS[0], self.pm.kind), self.package(VERSIONS[1], self.pm.kind)
        work = Path('/var/tmp/al-desktop')
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        self.desktop_out = self.out / 'desktop'
        self.desktop_out.mkdir(parents=True, exist_ok=True)
        os.chmod(self.out, 0o755)
        os.chmod(self.desktop_out, 0o777)
        self.SESSION.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / 'scripts' / 'linux' / 'gui_session.py', self.SESSION)
        os.chmod(self.SESSION, 0o755)
        gui_suite.DISPLAY = DESKTOP_DISPLAY
        # -noreset: by default the server resets (dropping the root window's resources) whenever its last client leaves,
        # which is every moment between two windows of this phase.
        xvfb = subprocess.Popen(['Xvfb', DESKTOP_DISPLAY, '-screen', '0', '1920x1200x24', '-nolisten', 'tcp', '-ac', '-noreset'], stdout=subprocess.DEVNULL,
                                stderr=open(self.desktop_out / 'xvfb.log', 'w'))
        self.processes.append(xvfb)
        if not wait_for(lambda: Path('/tmp/.X11-unix/X%s' % DESKTOP_DISPLAY[1:]).exists() or xvfb.poll() is not None, 20) or xvfb.poll() is not None:
            self.record('L7.display', False, 'Xvfb did not start: %s' % (self.desktop_out / 'xvfb.log').read_text(errors='replace')[-600:])
            return
        subprocess.run(['useradd', '-m', '-s', '/bin/bash', user], capture_output=True)
        uid = pwd.getpwnam(user).pw_uid
        try:
            # 1. Control: the program out of the package on this desktop before AsterLink and its recommended packages are installed.
            #    The app's own copy (every string of every page, from its design preview) has characters no installed font draws.
            control = self.extract_gui(first, work / 'control' / 'AsterLink')
            shutil.chown(work / 'control', user)
            preview = work / 'preview'
            preview.mkdir()
            shutil.chown(preview, user)
            drawn = self.as_user(user, [control, '--preview', preview], bus=False, timeout=1200)
            texts = preview / 'texts.json'
            if drawn.returncode != 0 or not texts.exists():
                self.record('L7-03.texts', False, 'the design preview of the packaged program did not finish (exit %d): %s' % (
                    drawn.returncode, (drawn.stdout + drawn.stderr)[-800:]))
                return
            strings = sum(len(v) for v in json.loads(texts.read_text(encoding='utf-8')).values())
            before = self.self_test(user, control, self.desktop_out / 'glyphs-before.json', 'zh_CN.UTF-8', texts,
                                    shot=self.out / 'shots' / 'desktop-before-fonts.png')
            glyphs = before.get('glyphs') or {}
            self.record('L7-03.control_without_font', glyphs.get('missing_count', 0) > 0 and glyphs.get('cjk', 0) > 0,
                        'the same program on this desktop before installing (no CJK font): %d strings of the app (%d distinct characters, %d '
                        'CJK) shaped as the window shapes them; %d cannot be drawn (e.g. %s); fonts used %s - the measurement sees tofu when '
                        'there is tofu' % (strings, glyphs.get('characters', 0), glyphs.get('cjk', 0), glyphs.get('missing_count', 0),
                                           (glyphs.get('missing') or [])[:4], glyphs.get('families')) if glyphs else 'no report: %s' % before)

            # 2. Installed as a desktop user installs it: the distribution's tool, recommended packages included.
            installed_before = self.pm.packages()
            began = time.time()
            done = self.pm.install_recommended(first)
            added = sorted(self.pm.packages() - installed_before)
            fonts = [p for p in added if re.search(r'cjk|wqy|noto-sans-sc', p, re.I)]
            missing_weak = self.weak_satisfied()
            self.record(prefix + '.install_recommended', done.returncode == 0 and 'asterlink' in added and fonts and not missing_weak,
                        '%s with recommended packages: exit %d in %.0f s; added %s; the CJK font %s; every recommendation satisfied: %s' % (
                            ' '.join(done.args[:3]), done.returncode, time.time() - began, added, fonts or 'NONE',
                            'yes' if not missing_weak else 'no, missing %s' % missing_weak))
            if done.returncode != 0:
                self.record(prefix + '.install_output', False, (done.stdout + done.stderr)[-800:])
                return
            subprocess.run(['usermod', '-a', '-G', 'asterlink', user], capture_output=True)
            self.wait_running(60)

            # 3. The menu entry and the icons.
            validate = subprocess.run(['desktop-file-validate', str(DESKTOP_FILE)], capture_output=True, text=True)
            problems = [l for l in (validate.stdout + validate.stderr).splitlines() if 'error' in l.lower() or 'warning' in l.lower()]
            entry, command = self.desktop_entry()
            self.record(prefix + '.desktop_entry', validate.returncode == 0 and not problems and command == str(GUI) and os.access(command, os.X_OK)
                        and entry.get('Icon') == 'asterlink' and entry.get('StartupWMClass') == 'AsterLink' and entry.get('Terminal') == 'false',
                        'desktop-file-validate %s: exit %d%s; Name %r, Comment %r, Categories %r; Exec %r is the installed program; Icon %r; '
                        'StartupWMClass %r' % (DESKTOP_FILE.name, validate.returncode, ', %s' % problems if problems else ', no error or warning',
                                               entry.get('Name'), entry.get('Comment'), entry.get('Categories'), command, entry.get('Icon'),
                                               entry.get('StartupWMClass')))
            sizes = {n: self.png_size('/usr/share/icons/hicolor/%dx%d/apps/asterlink.png' % (n, n)) for n in ICON_SIZES}
            wrong = [n for n, size in sizes.items() if size != (n, n)]
            svg = Path(ICONS[-1])
            svg_ok = svg.exists() and b'<svg' in svg.read_bytes()[:400]
            cache = Path('/usr/share/icons/hicolor/icon-theme.cache')
            cache_fresh = cache.exists() and cache.stat().st_mtime >= began - 1 and b'asterlink' in cache.read_bytes()
            self.record(prefix + '.icons', not wrong and svg_ok and cache_fresh,
                        'hicolor %s px PNGs each of their size%s, scalable SVG %s; the icon cache rebuilt by the install (%s)' % (
                            ', '.join(str(n) for n in ICON_SIZES), '' if not wrong else ' EXCEPT %s (%s)' % (wrong, [sizes[n] for n in wrong]),
                            'present' if svg_ok else 'MISSING', 'fresh and names the app' if cache_fresh else 'not rebuilt or without the app'))

            # 4. Started from the menu entry with a desktop panel; the tray; closing keeps it running; one window per user.
            s = gui_suite.Session(self, user, 'menu', tray=True, script=self.SESSION, log=str(self.desktop_out / 'gui-menu.log'),
                                  env={'ASTERLINK_GUI': command, 'LANG': 'zh_CN.UTF-8', 'NO_AT_BRIDGE': '0', 'DISPLAY': DESKTOP_DISPLAY})
            try:
                form = s.wait('Email', 90)
                exe = s.call('exe')
                s.shot('menu-start')
                self.record(prefix + '.launch', s.hello.get('ready') is True and form.get('found') and form.get('enabled') and exe.get('exe') == str(GUI),
                            'the Exec line %r started by group member %s on Xvfb %s: %s; the process runs %r; the daemon admitted it and is ready '
                            '(login form enabled %s)' % (command, user, DESKTOP_DISPLAY, s.hello, exe.get('exe'), form.get('enabled')))
                tray = s.call('tray').get('tray') or {}
                labels = [e['label'].replace('_', '') for e in tray.get('entries', [])]
                closed = s.call('close')
                # Hiding and the notification follow the close asynchronously: wait for them (up to 15 s) rather than a
                # fixed 3 s, which a loaded runner can outlast.
                hidden = wait_for(lambda: not s.call('text', id='Email').get('found'), 15)
                if not hidden:
                    # On Fedora the window manager stand-in's WM_DELETE_WINDOW was once neither hidden nor exited after
                    # 15 s (PR #131 run 47278817970): the app's Closing never ran, so the message did not arrive. Press
                    # the close button again, as a user would; the detail says how many presses it took.
                    closed = dict(s.call('close'), presses=2)
                    hidden = wait_for(lambda: not s.call('text', id='Email').get('found'), 15)
                wait_for(lambda: len(s.call('notifications').get('notifications', [])) >= 1, 10)
                alive = s.call('alive').get('alive')
                notes = s.call('notifications').get('notifications', [])
                self.record(prefix + '.tray', '显示窗口' in labels and '退出' in labels and hidden and alive and len(notes) == 1,
                            'status notifier item registered with the panel: title %r, menu %s; the close button (%s) hid the window (%s) '
                            'and the app kept running (%s) with one notification %s' % (tray.get('title'), labels, closed, hidden, alive,
                                                                                         [(n.get('summary'), n.get('body')) for n in notes]))
                again = s.call('second', timeout=40)
                back = s.wait('Email', 20)
                self.record('L7.single_instance', again.get('exit') == 0 and again.get('seconds', 99) < 15 and again.get('first_alive') and back.get('found'),
                            'starting the menu entry again while the window is hidden: the second start ended at once (exit %s after %s s), the '
                            'first window is still the one running (%s) and came back on screen (%s)' % (
                                again.get('exit'), again.get('seconds'), again.get('first_alive'), back.get('found')))
                s.shot('zh-CN')

                # 5. L7-05: the newer package arrives while the window is open.
                old = s.call('exe')
                upgraded = self.pm.upgrade(second)
                self.wait_running(60)
                notice = s.wait('ServiceState', 45, text='AsterLink 已更新')
                message = s.call('text', id='ServiceMessage')
                action = s.call('text', id='ServiceAction')
                s.shot('update-notice')
                pressed = s.call('press', id='ServiceAction')
                adopted = s.call('adopt', timeout=45)
                ready = s.wait('Email', 90)
                new = s.call('exe')
                state = self.cli('status')[1]
                s.shot('reopened')
                # The button is judged by what it did: the old window ends at once (it hands over and exits), so the accessibility
                # action's own answer can be lost with the process (main run 47132122598: everything happened, the press said no).
                daemon_now = self.daemon_version()
                self.record('L7-05.reopen', upgraded.returncode == 0 and notice.get('found') and pressed.get('found') and adopted.get('adopted')
                            and not adopted.get('old_alive') and adopted.get('pid') != old.get('pid') and new.get('exe') == str(GUI)
                            and ready.get('found') and ready.get('enabled') and daemon_now == VERSIONS[1],
                            '%s -> %s while the window was open (upgrade exit %s; old window pid %s running %r): it said %r / %r with the button %r; '
                            'pressed (%s): the old window ended (%s) and a new one started (pid %s, %r) which the upgraded daemon (%s, %s) admitted '
                            '(login form enabled %s)' % (
                                VERSIONS[0], VERSIONS[1], upgraded.returncode, old.get('pid'), old.get('exe'), notice.get('text') or notice.get('name'),
                                message.get('text') or message.get('name'), action.get('name') or action.get('text'), pressed,
                                not adopted.get('old_alive'), new.get('pid'), new.get('exe'), daemon_now, state.get('state'), ready.get('enabled')))
            finally:
                s.end()

            # 6. Without a panel the window cannot hide in a tray: closing it (signed out, nothing to lose) ends the app.
            s = gui_suite.Session(self, user, 'no-panel', tray=False, script=self.SESSION, log=str(self.desktop_out / 'gui-no-panel.log'),
                                  env={'ASTERLINK_GUI': command, 'LANG': 'zh_CN.UTF-8', 'NO_AT_BRIDGE': '0', 'DISPLAY': DESKTOP_DISPLAY})
            try:
                form = s.wait('Email', 90)
                presses = 1
                s.call('close')
                ended = wait_for(lambda: not s.call('alive').get('alive', False), 30)
                if not ended:
                    # The same Fedora window-manager stand-in loss as the tray case above (PR #132 run 47751135254: one
                    # WM_DELETE_WINDOW, the app neither closed nor logged a Closing): press close again, as a user would.
                    presses = 2
                    s.call('close')
                    ended = wait_for(lambda: not s.call('alive').get('alive', False), 30)
                self.record(prefix + '.no_tray', s.hello.get('ready') is True and form.get('found') and ended,
                            'no status notifier host on this desktop: the window came up (%s) and its close button ended the app (%s, '
                            'presses %d) instead of hiding it where nobody could find it' % (form.get('found'), ended, presses))
            finally:
                s.end()

            # 7. L7-03: the installed app with the recommended font, in Chinese, at 100 % and at 150 % (Xft.dpi 144).
            after = self.self_test(user, GUI, self.desktop_out / 'glyphs-after.json', 'zh_CN.UTF-8', texts, shot=self.out / 'shots' / 'desktop-zh-CN-100pct.png')
            glyphs = after.get('glyphs') or {}
            self.record('L7-03.no_tofu', glyphs.get('missing_count', 1) == 0 and glyphs.get('cjk', 0) > 0 and after.get('scaling') == 1,
                        'LANG=zh_CN.UTF-8 with the recommended font installed: %d distinct characters (%d CJK) of the app\'s %d strings, %d cannot be '
                        'drawn%s; fonts that drew them %s; render scale %s (screenshot shots/desktop-zh-CN-100pct.png)' % (
                            glyphs.get('characters', 0), glyphs.get('cjk', 0), strings, glyphs.get('missing_count', -1),
                            ' (%s)' % glyphs.get('missing')[:6] if glyphs.get('missing') else '', glyphs.get('families'), after.get('scaling'))
                        if glyphs else 'no report: %s' % after)
            # The display's resource database (the root window's RESOURCE_MANAGER property, what xrdb and the desktops' settings
            # daemons write) gets Xft.dpi 144 and is read back (the display runs with -noreset, so it stays after the writer leaves).
            dpi = self.set_resources('Xft.dpi:\t144\n')
            shot = self.out / 'shots' / 'desktop-zh-CN-150pct.png'
            scaled = self.self_test(user, GUI, self.desktop_out / 'scale-150.json', 'zh_CN.UTF-8', shot=shot)
            self.set_resources('')
            # The X11 libraries the windowing layer loads at run time (a missing libXrandr means no per-screen scale at all).
            known = subprocess.run(['ldconfig', '-p'], capture_output=True, text=True).stdout
            x11_libs = {name: name in known for name in ('libXrandr.so.2', 'libXi.so.6', 'libXcursor.so.1', 'libXext.so.6', 'libXfixes.so.3')}
            self.record('L7-03.scale_150', dpi == '144' and scaled.get('scaling') == 1.5
                        and scaled.get('rendered') is True and shot.exists() and shot.stat().st_size > 20000,
                        'Xft.dpi 144 in the display\'s resources (what GNOME and KDE write for 150 %%; the display says %s): the window '
                        'rendered %s at %sx%s logical pixels with render scale %s at %s; screens %s; X11 libraries %s; screenshot %s (%d bytes)' % (
                            dpi, scaled.get('rendered'), scaled.get('width'), scaled.get('height'), scaled.get('scaling'), scaled.get('position'),
                            scaled.get('screens'), x11_libs, shot.name, shot.stat().st_size if shot.exists() else 0))

            # 8. Removal: the menu entry, the icons and the program leave with the package; the caches forget them.
            done = self.pm.remove()
            if self.pm.kind == 'deb':
                done = self.pm.purge()
            gone = [p for p in [str(GUI), str(DESKTOP_FILE)] + ICONS + ['/usr/lib/asterlink'] if Path(p).exists()]
            # What matters is that the icon cache no longer names the app (a stale cache would point the menu at missing files).
            cached = cache.read_bytes() if cache.exists() else b''
            forgotten = b'asterlink' not in cached
            age = '%.0f s old' % (time.time() - cache.stat().st_mtime) if cache.exists() else 'absent'
            self.record(prefix + '.desktop_removed', done.returncode == 0 and not gone and forgotten,
                        '%s: program, menu entry and icons left %s; the icon cache (%s) %s the app' % (
                            ' '.join(done.args[:3]), gone or 'none', age, 'no longer names' if forgotten else 'STILL NAMES'))
        finally:
            for pid_dir in Path('/proc').iterdir():
                try:
                    if pid_dir.name.isdigit() and pid_dir.stat().st_uid == uid:
                        os.kill(int(pid_dir.name), 9)
                except OSError:
                    pass
            time.sleep(1)
            subprocess.run(['userdel', '-r', user], capture_output=True)
            shutil.rmtree('/run/user/%d' % uid, ignore_errors=True)
            shutil.rmtree(work, ignore_errors=True)
            shutil.rmtree(self.SESSION.parent, ignore_errors=True)
            xvfb.terminate()
        self.clean(prefix + '.desktop_purge', 'the desktop user\'s removal of the package (and the test user)')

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
            if self.distro in DESKTOP_DISTROS:
                phases.append(self.desktop)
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
