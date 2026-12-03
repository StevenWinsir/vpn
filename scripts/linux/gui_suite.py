"""The Linux desktop app (handoff_linux.md round 6), used by scripts/test-native-linux.py --suite gui / gui-desktop / gui-container.

gui (any Linux runner with the .NET SDK; no root, changes nothing on the machine):
  L6-01.*   locked restore, Release build of the app, the platform library and the tests with warnings as errors; the Linux unit
            tests (platform, keyring protocol, view model, plaintext scan) and the shared session logic's tests on Linux
  L6-02.*   the design preview: every page and state light and dark, 200 %, minimum size and the tray menu, drawn headless; the
            expected words on each; every visible string against the app copy rules; no one-line text cut short
  L6-03.*   the real window on a virtual display (Xvfb) without a Secret Service: "记住密码" off with its reason; with a real
            GNOME keyring on the session bus: on; the encrypted Secret Service session against gnome-keyring (secret-tool
            reads back what the app stored, and nothing in the user's folders holds the password)
  L6-04.*   the brand and copy guards cover the Linux app (scripts/test-brand-assets.py, scripts/test-app-copy.py)
  gui.*     the UI framework's statistics task stays disabled; the test build of the window for gui-container is published

gui-desktop (root INSIDE the throw-away systemd machine of rounds 3-4, with the real backend world):
  L6-05.*   the installed window (/usr/lib/asterlink/gui/AsterLink, the path the daemon admits as the desktop app) as a group
            member on an Xvfb display, driven only through AT-SPI as assistive technology sees it: the background service card
            turns ready, sign-in, line selection, connect, real traffic through the test node, disconnect with the server ledger
            equal to the counters; with a desktop panel stand-in (StatusNotifierWatcher and notification server) the tray menu,
            "close keeps running" with its one-time notification, show again and exit from the tray; without a panel, closing
            asks first and then disconnects and quits; the held session ends with the window
  L6-03.plaintext / L6-03.processes  no password or token in the user's folders, any process's arguments or environment

  round 7 (the same machine):
  L7-04.*   the connected window killed (SIGKILL: a crash) or ended as a logout ends it (SIGTERM): the daemon ends the held session,
            the backend's lease is released (the account shows offline) and the tunnel is gone
  L7.attach / L7.attach_exit_keeps  a command-line session of the same user: the window attaches to it (no sign-in) and says
            so; leaving the window leaves the session and the connection connected
  L7.second_user  another group member's window while that session runs: "another user is using AsterLink", no sign-in form
  L7.single_instance_container  a second start of the window brings the running one back and ends

gui-container: builds the tools and runs gui-desktop inside the privileged throw-away container (see run_systemd_container).
"""
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import cli_suite
import daemon_suite as ds
import netsim_suite as ns
from daemon_suite import GUI, systemctl
from netsim_suite import NS_HOST, WEB4, sh, wait_for

ROOT = Path(__file__).resolve().parent.parent.parent
LINUX = ROOT / 'apps' / 'linux'
APP = LINUX / 'AsterLink.Linux.App'
TESTS = LINUX / 'AsterLink.Linux.Tests'
SHARED_TESTS = ROOT / 'apps' / 'windows' / 'AsterLink.Tests'
VERSION = (LINUX / 'VERSION').read_text().strip()
DISPLAY = ':99'
SESSION_SCRIPT = Path('/usr/local/lib/asterlink-test/gui_session.py')
MIB = 1 << 20

# ------------------------------------------------------------------------------------------------ design preview
PREVIEW_BASE = ['01-login', '02-login-service-install', '03-login-service-permission', '04-login-service-start', '05-login-minimum-size',
                '06-login-no-keyring', '07-login-other-user', '08-login-command-line-session', '09-login-updated',
                '10-connect-ready', '11-connect-no-line-selected', '12-connect-connected', '13-connect-connecting', '14-connect-admin-no-plan',
                '15-connect-expired', '16-connect-quota-exhausted', '17-connect-error', '18-connect-minimum-size', '19-connect-command-line-session',
                '20-lines', '21-lines-empty-no-plan', '22-lines-empty-none', '23-lines-search-no-match', '24-lines-connected', '25-lines-minimum-size',
                '30-account', '31-account-admin-no-plan', '32-account-service-problem', '33-account-lower', '34-account-no-tray',
                '35-account-command-line-no-tray', '36-connect-updated',
                '40-tray-signed-out', '41-tray-ready', '42-tray-connected']
# Round 7 (HiDPI, 8.4): the wide pages also at 150 % (the common fractional desktop setting) next to 200 %.
PREVIEW_WIDE = ['01-login', '12-connect-connected', '20-lines', '30-account']
PREVIEW_SCALES = {'150pct': 1.5, '200pct': 2}
PREVIEW_SCENARIOS = [n for b in PREVIEW_BASE for n in (b, b + '-dark')] + [
    n for b in PREVIEW_WIDE for scale in PREVIEW_SCALES for n in ('%s-%s' % (b, scale), '%s-dark-%s' % (b, scale))]
PREVIEW_EXPECT = {
    '01-login': ['登录 AsterLink', '邮箱', '密码', '记住密码', '登录', '注册账号', '忘记密码', '购买套餐'],
    '02-login-service-install': ['未安装后台服务', '重新检测'],
    '03-login-service-permission': ['当前用户无权使用 AsterLink', 'asterlink 用户组'],
    '04-login-service-start': ['后台服务未运行', 'sudo systemctl start asterlinkd', '复制命令'],
    '06-login-no-keyring': ['未检测到系统密钥环', '无法记住密码'],
    '07-login-other-user': ['本机的另一位用户正在使用 AsterLink'],
    '08-login-command-line-session': ['本机已通过命令行登录'],
    '09-login-updated': ['AsterLink 已更新', '重新打开'],
    '19-connect-command-line-session': ['由命令行登录', '连接会保持', '断开'],
    '35-account-command-line-no-tray': ['命令行的登录和连接会保持'],
    '36-connect-updated': ['AsterLink 已更新', '重新打开'],
    '10-connect-ready': ['当前线路', '套餐', '实时速率'],
    '11-connect-no-line-selected': ['未选择线路', '选择线路'],
    '12-connect-connected': ['已连接', '断开', '下载', '上传', '最近 60 秒'],
    '13-connect-connecting': ['正在连接'],
    '14-connect-admin-no-plan': ['管理员账号', '需要有效的付费套餐'],
    '15-connect-expired': ['套餐已到期'],
    '16-connect-quota-exhausted': ['套餐流量已用完'],
    '17-connect-error': ['连接失败'],
    '20-lines': ['搜索线路或地区', '全部', '专线', '普通线路', '已选', '线路倍率 0.5×'],
    '21-lines-empty-no-plan': ['购买套餐'],
    '23-lines-search-no-match': ['没有符合条件的线路', '清除筛选'],
    '24-lines-connected': ['已连接'],
    '30-account': ['外观', '跟随系统', '后台服务', '复制诊断信息', '退出登录', '退出 AsterLink', '系统托盘'],
    '32-account-service-problem': ['后台服务暂时不可用', '重新检测'],
    '34-account-no-tray': ['关闭窗口即退出 AsterLink'],
    '40-tray-signed-out': ['未登录', '显示窗口', '退出'],
    '41-tray-ready': ['连接', '显示窗口', '退出'],
    '42-tray-connected': ['已连接', '断开', '显示窗口', '退出'],
}
CLIP_ALLOWED = ['一个特别长的线路名称', '@example.com']


def dotnet():
    return shutil.which('dotnet') or (str(Path.home() / '.dotnet' / 'dotnet') if (Path.home() / '.dotnet' / 'dotnet').exists() else None)


def run(command, timeout=1800, env=None, cwd=ROOT, **kwargs):
    environment = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', AVALONIA_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1', **(env or {}))
    return subprocess.run([str(c) for c in command], capture_output=True, text=True, timeout=timeout, env=environment, cwd=cwd, **kwargs)


def test_summary(output):
    found = re.findall(r'Failed:\s*(\d+), Passed:\s*(\d+), Skipped:\s*(\d+), Total:\s*(\d+)', output)
    if not found:
        return None
    return [sum(int(x[i]) for x in found) for i in range(4)]


def app_dll():
    return APP / 'bin' / 'Release' / 'net10.0' / 'AsterLink.dll'


def check_build(record, dn):
    restore = run([dn, 'restore', TESTS, '--locked-mode', '--nologo'])
    record('L6-01.restore', restore.returncode == 0, 'locked-mode restore of the app, the platform library and the tests%s' % (
        '' if restore.returncode == 0 else ': ' + (restore.stdout + restore.stderr)[-1200:]))
    if restore.returncode != 0:
        return False
    build = run([dn, 'build', TESTS, '-c', 'Release', '--no-restore', '--nologo', '-p:CI=true'])
    warnings = re.search(r'(\d+) Warning\(s\)', build.stdout)
    record('L6-01.build', build.returncode == 0 and (not warnings or warnings.group(1) == '0'),
           'Release build, warnings as errors (Directory.Build.props): exit %d, %s warning(s)%s' % (
               build.returncode, warnings.group(1) if warnings else '?', '' if build.returncode == 0 else ': ' + build.stdout[-1500:]))
    return build.returncode == 0 and app_dll().exists()


def check_tests(record, dn):
    tests = run([dn, 'test', TESTS, '-c', 'Release', '--no-build', '--nologo'])
    summary = test_summary(tests.stdout + tests.stderr)
    ok = tests.returncode == 0 and summary and summary[0] == 0 and summary[1] > 0
    record('L6-01.tests_linux', bool(ok), 'AsterLink.Linux.Tests on %s: %s' % (
        os_name(), 'failed=%d passed=%d skipped=%d total=%d' % tuple(summary) if summary else 'no summary: ' + (tests.stdout + tests.stderr)[-1500:]))
    shared = run([dn, 'test', SHARED_TESTS, '-c', 'Release', '--nologo'], cwd=ROOT / 'apps' / 'windows')
    summary = test_summary(shared.stdout + shared.stderr)
    ok = shared.returncode == 0 and summary and summary[0] == 0 and summary[1] > 0
    record('L6-01.tests_shared', bool(ok), 'the shared session logic (apps/windows/AsterLink.Shared) and its tests built and run on %s: %s' % (
        os_name(), 'failed=%d passed=%d skipped=%d total=%d' % tuple(summary) if summary else 'no summary: ' + (shared.stdout + shared.stderr)[-1500:]))


def os_name():
    try:
        for line in Path('/etc/os-release').read_text().splitlines():
            if line.startswith('PRETTY_NAME='):
                return line.split('=', 1)[1].strip('"')
    except OSError:
        pass
    return sys.platform


def check_preview(record, dn, out):
    preview = out / 'preview'
    shutil.rmtree(preview, ignore_errors=True)
    drawn = run([dn, app_dll(), '--preview', preview], timeout=900)
    if drawn.returncode != 0 or not (preview / 'index.json').exists():
        record('L6-02.render', False, 'the preview did not finish (exit %d): %s' % (drawn.returncode, (drawn.stdout + drawn.stderr)[-1500:]))
        return
    index = json.loads((preview / 'index.json').read_text(encoding='utf-8'))
    texts = json.loads((preview / 'texts.json').read_text(encoding='utf-8'))
    rendered = {entry['scenario']: entry for entry in index['scenarios']}
    missing = [n for n in PREVIEW_SCENARIOS if n not in rendered]
    extra = [n for n in rendered if n not in PREVIEW_SCENARIOS]
    bad_png = [n for n, e in rendered.items() if not (preview / e['file']).is_file()
               or not (preview / e['file']).read_bytes().startswith(b'\x89PNG\r\n\x1a\n') or (preview / e['file']).stat().st_size < (500 if '-tray-' in n else 3000)]
    record('L6-02.render', not missing and not extra and not bad_png,
           '%d of %d scenarios drawn by %s on %s (light, dark, 200 %%, minimum size, tray menu); missing %s; unexpected %s; bad PNG %s' % (
               len(rendered), len(PREVIEW_SCENARIOS), index.get('renderer'), index.get('os'), missing or '-', extra or '-', bad_png or '-'))
    scaled = [n for n, e in rendered.items() for suffix, factor in PREVIEW_SCALES.items() if n.endswith('-' + suffix) and e.get('scale') != factor]
    small = [n for n, e in rendered.items() if 'minimum-size' in n and (e['width'], e['height']) != (820, 560)]
    record('L6-02.sizes', not scaled and not small, 'the -150pct and -200pct scenarios are drawn at 1.5 and 2 times the pixels and the '
           'minimum-size ones at the 820 x 560 window minimum%s' % (': wrong %s' % (scaled + small) if scaled or small else ''))
    absent = []
    for name, words in PREVIEW_EXPECT.items():
        for variant in (name, name + '-dark'):
            seen = '\n'.join(texts.get(variant, []))
            absent += ['%s: %s' % (variant, w) for w in words if w not in seen]
    empty = [n for n in rendered if len(texts.get(n, [])) < 3]
    record('L6-02.text', not absent and not empty, 'expected words on every page and state; missing: %s; scenarios without text: %s' % (
        absent[:12] or '-', empty or '-'))
    copy = load_copy_rules()
    hits = []
    for name, strings in sorted(texts.items()):
        for text in strings:
            hits += ['%s: "%s" in %r' % (name, w, text) for w in copy.FORBIDDEN_ZH if re.search(w, text)]
            hits += ['%s: "%s" in %r' % (name, w, text) for w in copy.FORBIDDEN_EN + copy.FORBIDDEN_DESKTOP_EN
                     if re.search(r'(?<![A-Za-z])%s(?![a-z])' % re.escape(w), text)]
    record('L6-02.copy', not hits, '%d strings a user sees or hears on the drawn pages, %d forbidden word(s)%s' % (
        sum(len(v) for v in texts.values()), len(hits), (': ' + '; '.join(hits[:8])) if hits else ''))
    clipped = [c for c in index.get('clipped', []) if not any(a in c['text'] for a in CLIP_ALLOWED)]
    record('L6-02.no_clipping', not clipped, '%d one-line text(s) cut short (a test line name made too long on purpose is allowed to end in '
           '"…")%s' % (len(clipped), (': ' + '; '.join('%s: %r (%s > %s)' % (c['scenario'], c['text'], c['need'], c['have']) for c in clipped[:8])) if clipped else ''))


def load_copy_rules():
    import importlib.util
    spec = importlib.util.spec_from_file_location('app_copy', ROOT / 'scripts' / 'test-app-copy.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


KEYRING_UNLOCK = 'printf %s "$ASTERLINK_TEST_KEYRING_PASSWORD" | gnome-keyring-daemon --unlock --components=secrets >/dev/null 2>&1'


def check_window(record, dn, out):
    """L6-03: the real window (X11, not the headless renderer) with and without a Secret Service on the session bus."""
    needed = [t for t in ('Xvfb', 'xvfb-run', 'dbus-run-session', 'gnome-keyring-daemon', 'secret-tool') if not shutil.which(t)]
    if needed:
        record('L6-03.window', False, 'missing on this runner: %s' % ', '.join(needed), status='BLOCKED')
        return
    home = out / 'home'
    shutil.rmtree(home, ignore_errors=True)
    home.mkdir(parents=True)
    keyring_password = os.urandom(9).hex()
    env = {'HOME': str(home), 'XDG_CONFIG_HOME': str(home / '.config'), 'XDG_DATA_HOME': str(home / '.local' / 'share'),
           'XDG_CACHE_HOME': str(home / '.cache'), 'ASTERLINK_TEST_KEYRING_PASSWORD': keyring_password}
    # A session bus that starts nothing on demand: the runner has gnome-keyring installed, and the ordinary session bus would
    # start it as soon as anyone asks for the Secret Service (which is right on a real desktop, and not "no keyring").
    bare = out / 'session-bus-without-services.conf'
    bare.write_text('<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN" '
                    '"http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">\n<busconfig><type>session</type><keep_umask/>'
                    '<listen>unix:tmpdir=/tmp</listen><auth>EXTERNAL</auth><policy context="default"><allow send_destination="*" eavesdrop="true"/>'
                    '<allow eavesdrop="true"/><allow own="*"/></policy></busconfig>\n')
    reports = {}
    for label, prefix, bus in (('no_keyring', '', ['--config-file=%s' % bare]), ('keyring', KEYRING_UNLOCK + '; ', [])):
        report = out / ('self-test-%s.json' % label)
        report.unlink(missing_ok=True)
        script = '%sexec "%s" "%s" --self-test "%s"' % (prefix, dn, app_dll(), report)
        started = run(['xvfb-run', '-a', '-s', '-screen 0 1280x800x24', 'dbus-run-session'] + bus + ['--', 'bash', '-c', script], timeout=180, env=env)
        reports[label] = json.loads(report.read_text()) if report.exists() else {'exit': started.returncode, 'output': (started.stdout + started.stderr)[-800:]}
    off, on = reports['no_keyring'], reports['keyring']
    record('L6-03.no_keyring', off.get('rendered') is True and off.get('keyring_available') is False and off.get('remember_enabled') is False
           and '密钥环' in (off.get('remember_unavailable') or ''),
           'real window on Xvfb, a session bus with no Secret Service and nothing to start one: drawn %s at %sx%s, keyring found %s, "记住密码" '
           'enabled %s, reason shown %r, tray %s, background service %s' % (
               off.get('rendered'), off.get('width'), off.get('height'), off.get('keyring_available'), off.get('remember_enabled'),
               off.get('remember_unavailable'), off.get('tray_available'), off.get('daemon')) if 'rendered' in off else 'no report: %s' % off)
    record('L6-03.keyring_present', on.get('rendered') is True and on.get('keyring_available') is True and not on.get('remember_unavailable'),
           'the same window with gnome-keyring-daemon (secrets component, unlocked) on the session bus: keyring found %s, no reason shown (%r); '
           'the checkbox itself also waits for a ready background service (here %s, so it stays off: %s)' % (
               on.get('keyring_available'), on.get('remember_unavailable'), on.get('daemon'), on.get('remember_enabled'))
           if 'rendered' in on else 'no report: %s' % on)
    # The Secret Service protocol against a real gnome-keyring: store through the app's own encrypted session, read back with
    # secret-tool, delete; then nothing in the user's folders holds the stored password.
    live = run(['dbus-run-session', '--', 'bash', '-c', '%s; exec "%s" test "%s" -c Release --no-build --nologo --filter "FullyQualifiedName~LiveKeyringTests"' % (
        KEYRING_UNLOCK, dn, TESTS)], timeout=600, env=dict(env, ASTERLINK_KEYRING_TEST='1'))
    summary = test_summary(live.stdout + live.stderr)
    ok = live.returncode == 0 and summary and summary[0] == 0 and summary[1] >= 1
    record('L6-03.secret_service', bool(ok), 'LiveKeyringTests against gnome-keyring-daemon in a private session (dh-ietf1024-sha256-aes128-cbc-pkcs7 '
           'session, secret-tool reads the item back, delete removes it): %s' % (
               'failed=%d passed=%d skipped=%d total=%d' % tuple(summary) if summary else 'no summary: ' + (live.stdout + live.stderr)[-1500:]))
    hits = [str(p) for p in home.rglob('*') if p.is_file() and plaintext_hit(p, [keyring_password.encode()])]
    record('L6-03.home_clean', not hits, 'the throw-away home of these runs (%d files): the keyring password appears in none' % sum(
        1 for p in home.rglob('*') if p.is_file()) if not hits else 'found in %s' % hits[:5])


def plaintext_hit(path, secrets):
    try:
        data = path.read_bytes()
    except OSError:
        return False
    return any(s and (s in data or s.decode().encode('utf-16-le') in data) for s in secrets)


def check_guards(record):
    for case, script in (('L6-04.brand', 'test-brand-assets.py'), ('L6-04.copy', 'test-app-copy.py')):
        done = run([sys.executable, ROOT / 'scripts' / script], timeout=600)
        tail = (done.stdout + done.stderr).strip().splitlines()
        linux = 'apps/linux' in done.stdout + done.stderr or case == 'L6-04.brand'
        record(case, done.returncode == 0, '%s (covers apps/linux): exit %d, %s' % (script, done.returncode, ' | '.join(tail[-3:])[:600]) if linux else
               '%s: exit %d' % (script, done.returncode))
    targets = (LINUX / 'Directory.Build.targets').read_text()
    record('gui.no_statistics', re.search(r'<Target Name="AvaloniaStats"\s*/>', targets) is not None,
           'apps/linux/Directory.Build.targets replaces the UI framework\'s statistics task with an empty target')


def publish(record, dn, out, arch):
    """The window for gui-container: self-contained, built for the world of the cli suite (loopback API, development channel)."""
    env_file = out / 'gui-test.env'
    env_file.write_text('APP_ENV=development\nAPI_BASE_URL=%s\nWEBSITE_BASE_URL=http://127.0.0.1:%d\n' % (cli_suite.API_BASE, cli_suite.API_PORT))
    target = out / 'publish'
    shutil.rmtree(target, ignore_errors=True)
    rid = {'amd64': 'linux-x64', 'arm64': 'linux-arm64'}[arch]
    built = run([dn, 'publish', APP, '-c', 'Release', '-r', rid, '-o', target, '--nologo', '-p:AsterLinkEnvFile=%s' % env_file], timeout=1800)
    ok = built.returncode == 0 and (target / 'AsterLink').is_file()
    record('gui.publish', ok, 'self-contained %s build of the window with the test parameters (loopback API of the backend world, development '
           'channel): %s' % (rid, ', '.join(sorted(p.name for p in target.iterdir()))[:400] if ok else (built.stdout + built.stderr)[-1500:]))


def run_gui(args, record, arch):
    if not sys.platform.startswith('linux'):
        record('gui.host', False, 'the gui suite runs on a Linux runner', status='BLOCKED')
        return
    dn = dotnet()
    if not dn:
        record('gui.dotnet', False, 'the .NET SDK is not installed; nothing was built', status='BLOCKED')
        return
    out = Path(args.out or 'artifacts/native-linux/gui').resolve()
    out.mkdir(parents=True, exist_ok=True)
    check_guards(record)
    if not check_build(record, dn):
        return
    check_tests(record, dn)
    check_preview(record, dn, out)
    check_window(record, dn, out)
    publish(record, dn, out, arch)


# ------------------------------------------------------------------------------------------------ the installed window
def build_tools(out: Path, arch, linux_native, gui_publish):
    """The cli suite's tools with the daemon and the command line at the app's version (the daemon admits only its own version),
    plus the published window."""
    if not gui_publish or not (Path(gui_publish) / 'AsterLink').is_file():
        raise RuntimeError('--gui-publish must name the output of the gui suite (a folder with AsterLink)')
    saved = cli_suite.VERSION
    cli_suite.VERSION = VERSION
    try:
        tools = cli_suite.build_tools(out, arch, linux_native)
    finally:
        cli_suite.VERSION = saved
    shutil.copytree(gui_publish, tools / 'gui', dirs_exist_ok=True)
    return tools


class Session:
    """One desktop session of the test user: Xvfb is shared, the session bus and the app are this session's."""

    def __init__(self, run, user, label, tray, script=SESSION_SCRIPT, log=None, env=None):
        self.run, self.label = run, label
        entry = pwd.getpwnam(user)
        runtime = Path('/run/user/%d' % entry.pw_uid)
        runtime.mkdir(parents=True, exist_ok=True)
        os.chown(runtime, entry.pw_uid, entry.pw_gid)
        os.chmod(runtime, 0o700)
        environment = {'HOME': entry.pw_dir, 'USER': user, 'LOGNAME': user, 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'DISPLAY': DISPLAY,
                       'XDG_RUNTIME_DIR': str(runtime), 'ASTERLINK_GUI_LOG': log or '/tmp/asterlink-gui-%s.log' % label, 'NO_AT_BRIDGE': '0'}
        environment.update(env or {})
        env = environment
        command = ['setpriv', '--reuid', str(entry.pw_uid), '--regid', str(entry.pw_gid), '--init-groups', '--',
                   'dbus-run-session', '--', 'python3', str(script)] + (['--tray'] if tray else [])
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(run.out / ('session-%s.log' % label), 'w'),
                                        text=True, bufsize=1, env=env, cwd='/')
        self.lines = []
        self.cond = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()
        self.hello = self._next(90)

    def _read(self):
        for line in self.process.stdout:
            with self.cond:
                self.lines.append(line)
                self.cond.notify_all()
        with self.cond:
            self.lines.append(None)
            self.cond.notify_all()

    def _next(self, timeout):
        deadline = time.time() + timeout
        with self.cond:
            while not self.lines:
                left = deadline - time.time()
                if left <= 0:
                    return {'error': 'no answer'}
                self.cond.wait(min(left, 1))
            line = self.lines.pop(0)
        if line is None:
            with self.cond:
                self.lines.insert(0, None)
            return {'error': 'session ended'}
        try:
            answer = json.loads(line)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            # Something else in the session wrote to the shared standard output (the bus daemon's activation notes): not an
            # answer, so it must not shift the answers that follow.
            with open(self.run.out / ('session-%s.log' % self.label), 'a') as log:
                log.write('[stdout] %s' % line)
            return self._next(max(1, deadline - time.time()))
        return answer

    def call(self, command, **body):
        """One command; the helper's own 'timeout' (for wait) is part of the body, the answer is awaited 30 s longer."""
        try:
            self.process.stdin.write(json.dumps(dict(body, command=command)) + '\n')
            self.process.stdin.flush()
        except (BrokenPipeError, ValueError):
            return {'error': 'session ended'}
        return self._next(body.get('timeout', 30) + 30)

    def wait(self, ident, timeout=30, text=None):
        body = {'id': ident, 'timeout': timeout}
        if text:
            body['text'] = text
        return self.call('wait', **body)

    def shot(self, name):
        path = self.run.out / 'shots' / ('%s-%s.png' % (self.label, name))
        path.parent.mkdir(exist_ok=True)
        os.chmod(path.parent, 0o777)
        self.call('shot', path=str(path))

    def end(self):
        if self.process.poll() is None:
            self.call('quit', timeout=30)
        try:
            self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.process.kill()


class Run(cli_suite.Run):
    def install(self):
        super().install()
        # The real window at the path the daemon admits as the desktop app (round 3 put the test client there).
        shutil.rmtree(GUI.parent, ignore_errors=True)
        shutil.copytree(self.tools / 'gui', GUI.parent)
        os.chmod(GUI, 0o755)
        SESSION_SCRIPT.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / 'scripts' / 'linux' / 'gui_session.py', SESSION_SCRIPT)
        os.chmod(SESSION_SCRIPT, 0o755)

    def start_display(self):
        process = subprocess.Popen(['Xvfb', DISPLAY, '-screen', '0', '1280x800x24', '-nolisten', 'tcp', '-ac', '-noreset'],
                                   stdout=subprocess.DEVNULL, stderr=open(self.out / 'xvfb.log', 'w'))
        self.processes.append(process)
        return wait_for(lambda: Path('/tmp/.X11-unix/X99').exists() or process.poll() is not None, 20) and process.poll() is None

    def status(self):
        return self.state('alice')

    def sign_in(self, s, user):
        """The login page as a person uses it: email, password, the button; the connect page comes up."""
        s.call('set', id='Email', value=self.email(user))
        typed = s.call('set', id='Password', value=self.world['password'])
        s.shot('login-filled')
        pressed = s.call('press', id='Login')
        page = s.wait('ConnectionState', 60)
        return typed, pressed, page

    def select_line(self, s, line):
        s.call('press', id='NavNodes')
        row = s.call('wait', timeout=30, name_contains=line)
        pressed = s.call('press', name_contains=line)
        s.shot('lines')
        s.call('press', id='NavConnect')
        chosen = s.wait('SelectedNode', 20, text=line)
        return row, pressed, chosen

    def desktop_a(self):
        """With a desktop panel: the tray, close keeps running, the notification, exit from the tray."""
        names = self.world['names']
        s = Session(self, 'alice', 'tray', tray=True)
        try:
            hello = s.hello
            card = s.wait('Email', 60)
            s.shot('login')
            remember = s.call('text', id='Remember')
            reason = s.call('text', id='RememberUnavailable')
            self.record('L6-05.window', hello.get('ready') is True and card.get('found'),
                        'the installed %s started as group member alice on Xvfb %s (session bus of its own, accessibility on): %s; the background '
                        'service card turned ready and the login form came up: %s' % (GUI, DISPLAY, hello, card.get('found')))
            self.record('L6-03.window_without_keyring', remember.get('found') and not remember.get('enabled') and '密钥环' in reason.get('text', '') + reason.get('name', ''),
                        'no Secret Service on this desktop: "记住密码" enabled=%s, the reason on screen %r' % (remember.get('enabled'), reason.get('text') or reason.get('name')))
            typed, pressed, page = self.sign_in(s, 'meter')
            status = self.status()
            s.shot('signed-in')
            self.record('L6-05.login', page.get('found') and status.get('account') == self.email('meter') and status.get('session_mode') == 'held',
                        'password field via %s, "登录" pressed %s; the connect page appeared (%r); the daemon holds a desktop session for this '
                        'account: %s, mode %s' % (typed.get('via'), pressed.get('ok'), page.get('text') or page.get('name'), status.get('state'), status.get('session_mode')))
            row, chosen_press, chosen = self.select_line(s, names['ordinary'])
            self.record('L6-05.select', chosen.get('found'), 'the line list showed %r; pressing it selected it; the connect page shows %r' % (
                row.get('name'), chosen.get('text') or chosen.get('name')))
            tray_idle = s.call('tray').get('tray') or {}
            before, ledger_before = self.status(), self.control('ledger', user='meter')
            s.call('press', id='Connect')
            connected = s.wait('Disconnect', 120)
            self.wait_state(lambda st: st.get('state') == 'connected', 90)
            whoami = sh('python3', ns.NETSIM, 'get', 'http://%s/whoami' % WEB4, ns=NS_HOST, check=False, timeout=30).stdout.strip()
            live = self.status()
            self.record('L6-05.connect', connected.get('found') and live.get('state') == 'connected' and (live.get('line') or {}).get('name') == names['ordinary']
                        and whoami and whoami != ns.HOST4,
                        '"连接" pressed: the window offers "断开" (%s); the daemon is %s on %s; the web site saw %r (the server itself is %s, so traffic goes '
                        'through the test node)' % (connected.get('found'), live.get('state'), (live.get('line') or {}).get('name'), whoami, ns.HOST4))
            got, sent = self.traffic(12 * MIB, 3 * MIB)
            wait_for(lambda: self.status().get('download_bytes', 0) > before.get('download_bytes', 0) + 8 * MIB, 20, step=1.0)
            deadline = time.time() + 20
            totals = s.wait('SessionTotals', 20)
            while time.time() < deadline and '本次已用 0 B' in (totals.get('text') or totals.get('name') or ''):
                time.sleep(1)
                totals = s.call('text', id='SessionTotals')
            state_text = s.call('text', id='ConnectionState')
            s.shot('connected')
            tray_live = s.call('tray').get('tray') or {}
            labels_idle = [e['label'].replace('_', '') for e in tray_idle.get('entries', [])]
            labels_live = [e['label'].replace('_', '') for e in tray_live.get('entries', [])]
            self.record('L6-05.tray_menu', '显示窗口' in labels_idle and '连接' in labels_idle and '退出' in labels_idle and '断开' in labels_live
                        and any('已连接' in l for l in labels_live) and '已连接' in (tray_live.get('tooltip') or '').strip() + (tray_live.get('title') or ''),
                        'the app registered a status notifier item with the panel; menu before connecting %s, while connected %s; the text a panel '
                        'shows on hover: title %r, tool tip %r' % (labels_idle, labels_live, tray_live.get('title'), (tray_live.get('tooltip') or '').strip()))
            s.call('press', id='Disconnect')
            idle = s.wait('Connect', 90)
            _, settled = self.wait_state(lambda st: st.get('state') == 'ready', 90)
            ledger_after = self.control('ledger', user='meter')
            up = settled.get('upload_bytes', 0) - before.get('upload_bytes', 0)
            down = settled.get('download_bytes', 0) - before.get('download_bytes', 0)
            server_up = ledger_after.get('upload_bytes', 0) - ledger_before.get('upload_bytes', 0)
            server_down = ledger_after.get('download_bytes', 0) - ledger_before.get('download_bytes', 0)
            units = ledger_after.get('used_units', 0) - ledger_before.get('used_units', 0)
            self.record('L6-05.traffic', got.get('ok') and sent.get('ok') and bool(totals.get('found'))
                        and '本次已用 0 B' not in (totals.get('text') or totals.get('name') or '') and '已连接' in (state_text.get('text') or state_text.get('name') or ''),
                        'through the tunnel: %s bytes down, %s up; the window showed %r and %r' % (
                            got.get('bytes'), sent.get('bytes'), state_text.get('text') or state_text.get('name'), totals.get('text') or totals.get('name')))
            self.record('L6-05.disconnect_ledger', idle.get('found') and settled.get('state') == 'ready' and up > 0 and down > 0
                        and server_up == up and server_down == down and units == (up + down) * 500,
                        '"断开" pressed: the window offers "连接" again (%s), the daemon is %s; the counters moved +%d up / +%d down, the server ledger '
                        '+%d / +%d and charged %d units = (up + down) x 500 (line rate 0.5x) = %d' % (
                            idle.get('found'), settled.get('state'), up, down, server_up, server_down, units, (up + down) * 500))
            # Close keeps running (a panel is there), with the one-time notification; the tray brings the window back.
            s.call('close')
            time.sleep(3)
            hidden = s.call('text', id='NavConnect')
            alive = s.call('alive')
            notes = s.call('notifications').get('notifications', [])
            still = self.status()
            s.call('close')
            time.sleep(2)
            notes_again = s.call('notifications').get('notifications', [])
            self.record('L6-05.close_to_tray', alive.get('alive') and not hidden.get('found') and still.get('account') == self.email('meter')
                        and len(notes) == 1 and 'AsterLink 已在后台运行' in notes[0].get('summary', '') and len(notes_again) == 1,
                        'the window\'s close button with a panel: window gone %s, app running %s, session kept (%s); notifications %s, after a '
                        'second close still %d' % (not hidden.get('found'), alive.get('alive'), still.get('state'),
                                                   [(n.get('summary'), n.get('body')) for n in notes], len(notes_again)))
            shown = s.call('tray_click', label='显示窗口')
            back = s.wait('NavConnect', 20)
            self.record('L6-05.tray_show', shown.get('ok') and back.get('found'), 'tray "显示窗口": window back %s' % back.get('found'))
            s.call('tray_click', label='退出')
            exited = wait_for(lambda: not s.call('alive').get('alive', False), 30)
            _, after = self.wait_state(lambda st: st.get('ok') and not st.get('signed_in'), 60)
            self.record('L6-05.tray_exit', exited and not after.get('signed_in') and after.get('ok'),
                        'tray "退出": the app ended %s; its held session ended with it: the daemon says %s' % (exited, after.get('state')))
        finally:
            s.shot('end')
            s.end()

    def desktop_b(self):
        """Without a panel: closing the window asks first when connected, then disconnects and quits."""
        names = self.world['names']
        s = Session(self, 'alice', 'no-tray', tray=False)
        try:
            s.wait('Email', 60)
            self.sign_in(s, 'idle')
            self.select_line(s, names['ordinary'])
            s.call('press', id='Connect')
            connected = s.wait('Disconnect', 120)
            _, live = self.wait_state(lambda st: st.get('state') == 'connected', 90)
            s.call('close')
            asked = s.wait('ConfirmAccept', 20)
            s.shot('close-confirm')
            cancel = s.call('press', id='ConfirmCancel')
            time.sleep(2)
            kept = self.status()
            s.call('close')
            again = s.wait('ConfirmAccept', 20)
            accepted = s.call('press', id='ConfirmAccept')
            exited = wait_for(lambda: not s.call('alive').get('alive', False), 60)
            _, after = self.wait_state(lambda st: st.get('ok') and not st.get('signed_in'), 60)
            link = subprocess.run([ns.IP, 'netns', 'exec', NS_HOST, ns.IP, '-o', 'link'], capture_output=True, text=True).stdout
            self.record('L6-05.close_without_tray', connected.get('found') and live.get('state') == 'connected' and asked.get('found') and cancel.get('ok')
                        and kept.get('state') == 'connected' and exited and after.get('ok') and not after.get('signed_in') and 'asterlink0' not in link,
                        'no panel on this desktop, connected (%s): the close button asked %r; "取消" kept the connection (%s); "退出" disconnected and '
                        'quit (asked again %s, pressed %s; app ended %s, daemon %s, no tunnel interface left %s)' % (
                            live.get('state'), asked.get('name') or asked.get('text'), kept.get('state'), again.get('found'), accepted.get('ok', accepted),
                            exited, after.get('state'), 'asterlink0' not in link))
        finally:
            s.end()

    # ------------------------------------------------------------------------------------------- round 7
    def lease_view(self, user):
        view = self.control('presence', user=user)
        return [l for l in view.get('live', []) if not l.get('holder')], view.get('ended', [])

    def window_ends(self, signal_name, label):
        """L7-04: a connected window ends without a word (SIGKILL: a crash, the out-of-memory killer) or as a logout ends it
        (SIGTERM, what logind sends the session's processes): the daemon ends the held session, the lease is released on the
        backend and the account shows offline."""
        names = self.world['names']
        s = Session(self, 'alice', label, tray=True)
        try:
            s.wait('Email', 60)
            self.sign_in(s, 'idle')
            self.select_line(s, names['ordinary'])
            s.call('press', id='Connect')
            connected = s.wait('Disconnect', 120)
            ok_live, live_state = self.wait_state(lambda st: st.get('state') == 'connected', 90)
            live, _ = self.lease_view('idle')
            pid = s.call('exe').get('pid')
            began = time.time()
            s.call('signal', name=signal_name)
            exited = wait_for(lambda: not s.call('alive').get('alive', False), 30)
            ended, after = self.wait_state(lambda st: st.get('ok') and not st.get('signed_in'), 60)
            took = time.time() - began
            released = wait_for(lambda: not self.lease_view('idle')[0], 30, step=1.0)
            now, finished = self.lease_view('idle')
            link = subprocess.run([ns.IP, 'netns', 'exec', NS_HOST, ns.IP, '-o', 'link'], capture_output=True, text=True).stdout
            self.record('L7-04.%s' % label, connected.get('found') and ok_live and live and exited and ended and released and not now
                        and 'asterlink0' not in link,
                        'connected through the window (%s, %d live lease(s) on the backend: %s); %s to the window (pid %s): it ended %s; within %.0f s '
                        'the daemon says %s (held session over) and the backend has %d live lease(s) for the account (latest ended: %s); tunnel '
                        'interface gone %s' % (live_state.get('state'), len(live), [l.get('label') for l in live], signal_name, pid, exited, took,
                                               after.get('state'), len(now), [(l.get('label'), l.get('reason')) for l in finished[:2]],
                                               'asterlink0' not in link))
        finally:
            s.end()

    def window_kill(self):
        self.window_ends('SIGKILL', 'killed')

    def window_logout(self):
        self.window_ends('SIGTERM', 'logout')

    def attach_and_others(self):
        """The window and a command-line session of the same user (handoff_linux.md 8.4): it attaches instead of replacing it,
        shows that it is the command line's, and leaving the window leaves the session and the connection alone. One window per
        user; another user of the machine sees that AsterLink is in use and cannot take it over."""
        names = self.world['names']
        exit_login, login = self.login('idle', as_user='alice')
        self.cli_json('use', names['ordinary'])
        exit_connect, connect = self.cli_json('connect', timeout=200)
        mode = self.state().get('session_mode')
        s = Session(self, 'alice', 'attach', tray=True)
        try:
            note = s.wait('AttachedSession', 60)
            shown = s.wait('Disconnect', 30)
            s.shot('attached')
            self.record('L7.attach', exit_login == 0 and exit_connect == 0 and mode == 'resident' and note.get('found') and shown.get('found')
                        and '命令行' in (note.get('text') or note.get('name') or ''),
                        'command line: login %d, connect %d (%s, session %s); the window started by the same user attached to it without '
                        'signing in: note %r, it offers "断开" %s' % (exit_login, exit_connect, connect.get('state'), mode,
                                                                    note.get('text') or note.get('name'), shown.get('found')))
            s.call('close')
            time.sleep(2)
            again = s.call('second', timeout=40)
            back = s.wait('NavConnect', 20)
            self.record('L7.single_instance_container', again.get('exit') == 0 and again.get('first_alive') and back.get('found'),
                        'a second start of the installed window by the same user: exit %s after %s s; the running window came back (%s)' % (
                            again.get('exit'), again.get('seconds'), back.get('found')))
            # Another user of the machine while alice's command-line session is connected.
            other = Session(self, 'carol', 'other-user', tray=False)
            try:
                card = other.wait('ServiceState', 60, text='另一位用户')
                form = other.call('text', id='Email')
                other.shot('other-user')
                still = self.state()
                self.record('L7.second_user', card.get('found') and not form.get('enabled') and still.get('state') == 'connected'
                            and still.get('session_mode') == 'resident',
                            'carol (also in the asterlink group) opened her own window: %r, sign-in form enabled %s; alice\'s session untouched (%s, %s)' % (
                                card.get('text') or card.get('name'), form.get('enabled'), still.get('state'), still.get('session_mode')))
            finally:
                other.end()
            s.call('tray_click', label='退出')
            exited = wait_for(lambda: not s.call('alive').get('alive', False), 30)
            time.sleep(3)
            kept = self.state()
            live, _ = self.lease_view('idle')
            self.record('L7.attach_exit_keeps', exited and kept.get('state') == 'connected' and kept.get('session_mode') == 'resident' and live,
                        'tray "退出" of the attached window: the app ended %s; the command-line session is still %s (%s) with %d live lease(s)' % (
                            exited, kept.get('state'), kept.get('session_mode'), len(live)))
        finally:
            s.end()
            self.cli_json('disconnect', timeout=120)
            self.cli_json('logout')

    def scan_user_files(self):
        """L6-03: the password and the issued tokens appear in no file the desktop user owns or can write to."""
        entry = pwd.getpwnam('alice')
        roots = [Path(entry.pw_dir), Path('/tmp'), Path('/run/user/%d' % entry.pw_uid), Path('/dev/shm'), Path('/var/tmp')]
        shape = re.compile(rb'(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{43}(?![A-Za-z0-9_-])')
        secret = self.world['password'].encode()
        files, hits, candidates = 0, [], set()
        for root in roots:
            for path in root.rglob('*') if root.exists() else []:
                try:
                    if not path.is_file() or path.is_symlink() or path.stat().st_size > 64 * MIB:
                        continue
                    data = path.read_bytes()
                except OSError:
                    continue
                files += 1
                if secret in data or secret.decode().encode('utf-16-le') in data:
                    hits.append(str(path))
                candidates.update(c.decode() for c in shape.findall(data))
        check = self.control('token_check', candidates=sorted(candidates)[:5000])
        prefs = sorted(str(p.relative_to(entry.pw_dir)) for p in Path(entry.pw_dir, '.config', 'asterlink').rglob('*') if p.is_file()) \
            if Path(entry.pw_dir, '.config', 'asterlink').exists() else []
        self.record('L6-03.plaintext', not hits and check.get('tokens') == 0 and check.get('issued', 0) > 0,
                    '%d files under %s after two desktop sessions: the password in none; %d token-shaped strings checked against the %d client '
                    'tokens the server issued: %d matches; the app\'s own files: %s' % (
                        files, ', '.join(str(r) for r in roots), check.get('checked', 0), check.get('issued', 0), check.get('tokens', -1), prefs or 'none')
                    if not hits else 'the password is in %s' % hits[:5])

    def run(self):
        self.out.mkdir(parents=True, exist_ok=True)
        os.chmod(self.out, 0o755)
        self.topo = ns.Topology(self.out, self.tools, ipv6=False, node_v6=False, docker=False, private_etc=True)
        scanner = None
        try:
            self.resolver()
            self.topo.up()
            self.install()
            pg = self.start_postgres()
            if not self.start_world():
                self.record('gui.world', False, 'the backend world did not start: %s' % (self.out / 'world.log').read_text(errors='replace')[-1500:])
                return
            started = systemctl('restart', 'asterlinkd', timeout=90)
            if started.returncode != 0:
                self.record('gui.daemon', False, 'asterlinkd did not start: %s' % self.journal()[-1500:])
                return
            if not self.start_display():
                self.record('gui.display', False, 'Xvfb did not start: %s' % (self.out / 'xvfb.log').read_text(errors='replace')[-800:])
                return
            self.record('gui.setup', True, 'topology up; PostgreSQL (%s) and the backend billing world on %s; asterlinkd %s running; the window '
                        'installed as %s; Xvfb on %s' % (pg.parent.name, cli_suite.API_BASE, VERSION, GUI, DISPLAY))
            self.scanning = True
            scanner = threading.Thread(target=self.scan_processes, daemon=True)
            scanner.start()
            for phase in (self.desktop_a, self.desktop_b, self.window_kill, self.window_logout, self.attach_and_others):
                try:
                    if ds.show('SubState').get('SubState') != 'running':
                        systemctl('start', 'asterlinkd', timeout=90)
                    phase()
                except Exception as error:  # noqa: BLE001 - recorded as a failure of that phase
                    self.record('gui.%s' % phase.__name__, False, 'the phase raised %s: %s' % (type(error).__name__, str(error)[:300]))
            self.scanning = False
            scanner.join(timeout=5)
            self.record('L6-03.processes', not self.scan_hits and getattr(self, 'samples', 0) > 50,
                        '%d samples of every process\'s arguments and environment during both desktop sessions: the password in none' % getattr(self, 'samples', 0)
                        if not self.scan_hits else '; '.join(self.scan_hits[:6]))
            self.scan_user_files()
            journal = self.journal()
            admitted = re.findall(r'admitted \(([^)]*)\)', journal)
            gui_lines = [line for line in journal.splitlines() if ' gui admitted' in line]
            self.record('L6-05.admitted_as_desktop', bool(gui_lines), 'the daemon admitted the window as the desktop app %d time(s) (%s)' % (
                len(gui_lines), sorted(set(admitted))))
        finally:
            self.scanning = False
            if scanner:
                scanner.join(timeout=5)
            for log in Path('/tmp').glob('asterlink-gui-*.log'):
                shutil.copyfile(log, self.out / log.name)
            systemctl('stop', 'asterlinkd', timeout=60)
            (self.out / 'asterlinkd-journal-full.txt').write_text(self.journal())
            try:
                self.control('stop')
            except Exception:  # noqa: BLE001
                pass
            for process in self.processes:
                try:
                    process.terminate()
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
            pg_ctl = sorted(Path('/usr/lib/postgresql').glob('*/bin/pg_ctl'))
            if pg_ctl:
                subprocess.run(['runuser', '-u', 'postgres', '--', str(pg_ctl[-1]), '-D', str(cli_suite.PG_DATA), '-m', 'fast', 'stop'], capture_output=True)
            self.topo.down()
            for secret in ('world.json', 'node-ready.json'):
                (self.out / secret).unlink(missing_ok=True)


def run_desktop(args, record):
    if not sys.platform.startswith('linux') or os.geteuid() != 0 or not args.allow_network_changes or not args.tools:
        record('gui-desktop.prerequisites', False, 'Linux, root, --tools and --allow-network-changes inside a throw-away systemd machine', status='BLOCKED')
        return
    if Path('/proc/1/comm').read_text().strip() != 'systemd':
        record('gui-desktop.prerequisites', False, 'PID 1 is not systemd', status='BLOCKED')
        return
    missing = [t for t in ('Xvfb', 'dbus-run-session', 'xdotool', 'import') if not shutil.which(t)]
    if missing:
        record('gui-desktop.prerequisites', False, 'missing in the machine image: %s' % missing, status='BLOCKED')
        return
    Run(args, record).run()
