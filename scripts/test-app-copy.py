#!/usr/bin/env python3
"""User-visible wording of the native clients (handoff_app_standardization.md 7.1, 7.4).

Everything a user can read in the apps must be commercial copy: no internals (core engine, tunnel,
helper service, protocol, metering, settlement), no development leftovers, no open source or licence
information (D10), no unit notes such as GiB. This scans the sources of every client that has been
converted so far; the runtime guards of the UI tests use the same word lists (the lists in
AsterLinkUITests/CopyGuard.swift and the Android CopyGuard.kt are compared with this file below).

Scanned: Core messages.go values; the Chinese string literals of iOS, AsterLinkKit and the tunnel
extension; the Android strings.xml files (Chinese and English) and Chinese literals in Kotlin; the
macOS app and its shared module (round 3), where "VPN" is forbidden as well (7.1 item 7); the Windows
app (round 4): the user-visible attributes of its XAML (Text, Content, Header, ToolTip, the accessible
name and help text, the empty-box hint) and the Chinese C# literals of the app and of the display text
in AsterLink.Shared, plus the installer's messages (setup.iss [CustomMessages] and the language file
named there. Round 6 adds the delivered text that is not application code: the note and the uninstall script on
the macOS disk image, the properties the operating system itself shows (bundle and extension display names,
the Windows service name and description, the installer's product and publisher, the company and product of the .NET
assemblies) and, through hits_in_name(), the file names of the public release folders (scripts/release_scrub.py
calls it for every platform). The macOS and Windows design previews check the text of every rendered screen against these
same lists at run time (scripts/test-native-macos.py and scripts/test-native-windows.py --suite ui import
them from this file).

A line is exempt when it, or the line above it, contains the marker "copy-guard" followed by the
reason. Whole files are exempt only when listed in DEBUG_ONLY_FILES (they are not compiled into
release builds). Standard library only.
"""
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Chinese words and phrases (regular expressions) a user must never read. 7.1 items 2, 3, 3a, 4, 5, 6.
FORBIDDEN_ZH = [
    '内核', '隧道', '代理', '特权服务', '握手', '协议版本', '构建渠道', '渠道', '通道', '代次', '批次', '账本',
    '会话交接', '节点计量', '客户端上报', '计量', '幂等', '请求标识', '数据通路', '转发', '校验', '清单', '构建',
    '签名', '令牌', '进程', '运行时', '架构', '退出码', '错误代码',
    '开发版', '调试', '联调', '测试线路', '内部', '第.轮', '仓库',
    '开源', '许可证', '第三方组件', '源代码', '源码',
    '管理员(?!账号|权限)', '结算', '2³⁰', '1024³',
]
# English technical words (case-sensitive) in any user-visible string. 3a has no exemptions for the open
# source names; "VPN" is not listed because iOS and Android must say it when the system asks for a VPN
# configuration (7.1 item 7); the desktop clients add it to their own scans.
FORBIDDEN_EN = [
    'Core', 'Mihomo', 'Clash', 'Helper', 'GiB', 'MiB', 'KiB', 'GPL', 'Apache', 'sing-tun', 'GitHub', 'handoff',
    'channel', 'generation', 'handshake', 'protocol', 'metering', 'settle', 'ledger', 'tunnel', 'Tunnel',
    '.env', 'localhost', 'debug', 'Debug',
]
# The desktop clients never ask the system for a VPN configuration, so they never say it (7.1 item 7).
FORBIDDEN_DESKTOP_EN = ['VPN']
# English words for the English strings.xml, case-insensitive whole words.
FORBIDDEN_EN_TEXT = [
    'core', 'mihomo', 'clash', 'helper', 'gib', 'gpl', 'apache', 'github', 'channel', 'generation', 'handshake',
    'protocol', 'metering', 'settle', 'settled', 'settlement', 'ledger', 'tunnel', 'batch', 'idempotent',
    'licence', 'license', 'licences', 'licenses', 'open source', 'source code', 'debug', 'handoff',
    'administrator', 'admin',
]
# Never compiled into a release build (checked by the release artefact audit of round 5).
DEBUG_ONLY_FILES = {
    'apps/ios/AsterLink/TunnelDebugView.swift',
    'apps/ios/AsterLink/UIFixtures.swift',
    'apps/macos/Sources/AsterLinkApp/DirectCoreTransport.swift',
    'apps/macos/Sources/AsterLinkApp/PreviewRunner.swift',
}
MARKER = 'copy-guard'

failures = []
scanned = 0
exempted = 0


def text(path):
    return (ROOT / path).read_text(encoding='utf-8-sig')


def report(path, line, word, literal):
    failures.append('%s:%d  "%s" in %r' % (path, line, word, literal))


def hits_in(literal, extra_en=()):
    """The forbidden words found in one user-visible string."""
    hits = [w for w in FORBIDDEN_ZH if re.search(w, literal)]
    hits += [w for w in FORBIDDEN_EN + list(extra_en) if re.search(r'(?<![A-Za-z])%s(?![a-z])' % re.escape(w), literal)]
    return hits


def hits_in_name(name):
    """The forbidden words in a file name a customer sees (an installer in a public release folder); the desktop
    clients may not say VPN either. Separators count as word edges."""
    return hits_in(re.sub(r'[-_.]', ' ', name), FORBIDDEN_DESKTOP_EN)


def scan_literal(path, line_no, literal, lines, extra_en=()):
    """Check one user-visible string; lines is the source so the exemption marker can be found."""
    global scanned, exempted
    scanned += 1
    here = lines[line_no - 1]
    above = lines[line_no - 2] if line_no > 1 else ''
    hits = hits_in(literal, extra_en)
    if not hits:
        return
    if MARKER in here or MARKER in above:
        exempted += 1
        return
    for word in hits:
        report(path, line_no, word, literal)


CJK = re.compile('[一-龥]')
# An English-only literal is user-visible only when a view displays it; log lines and error details are not.
VIEW_CALL = re.compile(r'\b(Text|Label|Button|Section|Toggle|TextField|SecureField|Link|navigationTitle|accessibilityLabel|'
                       r'accessibilityHint|accessibilityValue|alert|confirmationDialog|Picker|Menu|ShareLink|LabeledContent)\b')


def literals(source):
    """[(line, text)] of every string literal of a Swift or Kotlin source, with the \\(...) interpolations
    cut out (their inner literals are returned on their own) and comments skipped."""
    found = []
    length = len(source)

    def parse_string(i, line):
        """source[i] is the opening quote; returns (index after the closing quote, line)."""
        start_line, parts = line, []
        i += 1
        while i < length and source[i] != '"':
            char = source[i]
            if char == '\\' and source[i + 1:i + 2] == '(':
                depth, i = 1, i + 2
                while i < length and depth:
                    if source[i] == '"':
                        i, line = parse_string(i, line)
                        continue
                    depth += (source[i] == '(') - (source[i] == ')')
                    line += source[i] == '\n'
                    i += 1
                parts.append(' ')
                continue
            if char == '\\':
                parts.append(source[i + 1:i + 2])
                i += 2
                continue
            line += char == '\n'
            parts.append(char)
            i += 1
        found.append((start_line, ''.join(parts)))
        return i + 1, line

    i, line = 0, 1
    while i < length:
        char = source[i]
        if source.startswith('//', i):
            while i < length and source[i] != '\n':
                i += 1
        elif source.startswith('/*', i):
            end = source.find('*/', i + 2)
            end = length if end < 0 else end + 2
            line += source.count('\n', i, end)
            i = end
        elif char == '"':
            if source.startswith('"""', i):
                raise SystemExit('multi-line string literals are not supported by the copy guard (line %d)' % line)
            i, line = parse_string(i, line)
        else:
            line += char == '\n'
            i += 1
    return sorted(found)


def debug_lines(source):
    """Line numbers inside `#if DEBUG` (up to its #else or #endif): never compiled into a release build."""
    inside, stack, depth_of_debug = set(), [], None
    for number, line in enumerate(source.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith('#if'):
            stack.append(stripped)
            if stripped in ('#if DEBUG', '#if DEBUG && !targetEnvironment(simulator)') and depth_of_debug is None:
                depth_of_debug = len(stack)
        elif stripped.startswith('#else') or stripped.startswith('#elseif'):
            if depth_of_debug == len(stack):
                depth_of_debug = None
        elif stripped.startswith('#endif'):
            if depth_of_debug == len(stack):
                depth_of_debug = None
            stack.pop()
        elif depth_of_debug is not None:
            inside.add(number)
    return inside


def scan_code(path, extra_en=()):
    """Scan the user-visible string literals of a Swift or Kotlin file."""
    source = text(path)
    lines = source.splitlines()
    skipped = debug_lines(source) if path.endswith('.swift') else set()
    for number, literal in literals(source):
        if number in skipped:
            continue
        literal = literal.strip()
        if CJK.search(literal) or (path.endswith('.swift') and VIEW_CALL.search(lines[number - 1])
                                   and re.search('[A-Za-z]{3}', literal)):
            scan_literal(path, number, literal, lines, extra_en)


def scan_core():
    source = text('native/core/internal/apiclient/messages.go')
    lines = source.splitlines()
    for number, line in enumerate(lines, 1):
        match = re.match(r'\s*"([a-z_0-9]+)":\s+"([^"]*)",', line)
        if match:
            scan_literal('native/core/internal/apiclient/messages.go', number, match.group(2), lines)
    fallback = re.search(r'return "([^"]+)"', source)
    if fallback:
        scan_literal('native/core/internal/apiclient/messages.go', source[:fallback.start()].count('\n') + 1, fallback.group(1), lines)


def scan_strings_xml(path):
    lines = text(path).splitlines()
    english = '/values-en/' in path
    root = ET.fromstring(text(path))
    for element in root.iter('string'):
        value = ''.join(element.itertext())
        number = next((i for i, l in enumerate(lines, 1) if 'name="%s"' % element.get('name') in l), 1)
        if english:
            global scanned, exempted
            scanned += 1
            hits = [w for w in FORBIDDEN_EN_TEXT if re.search(r'(?<![a-z])%s(?![a-z])' % re.escape(w), value.lower())]
            hits += [w for w in FORBIDDEN_ZH if re.search(w, value)]
            if hits:
                if MARKER in lines[number - 1] or (number > 1 and MARKER in lines[number - 2]):
                    exempted += 1
                else:
                    for word in hits:
                        report(path, number, word, value)
        else:
            scan_literal(path, number, value, lines)


def list_in(path, name):
    """The quoted entries of the array literal that follows `name` in a Swift or Kotlin file."""
    source = text(path)
    start = source.index(name)
    body = source[source.index('[', start) if '[' in source[start:start + 80] else source.index('listOf(', start):]
    end = body.index(']') if body.startswith('[') else body.index('\n    )')
    return re.findall(r'"((?:[^"\\]|\\.)*)"', body[:end])


XAML_ATTRIBUTE = re.compile(r'\b(Text|Content|Header|ToolTip|ToolTip\.Tip|Title|AutomationProperties\.Name|AutomationProperties\.HelpText|ui:Ui\.Placeholder|'
                            r'PlaceholderText|ActionText)="([^"{][^"]*)"')
CS_LITERAL = re.compile(r'\$?@?"((?:[^"\\\n]|\\.)*)"')


def scan_xaml(path):
    """The user-visible attributes and the sys:String elements of a XAML file."""
    lines = text(path).splitlines()
    for number, line in enumerate(lines, 1):
        if line.strip().startswith('<!--'):
            continue
        for _, value in XAML_ATTRIBUTE.findall(line):
            scan_literal(path, number, value.replace('&#x0a;', ' '), lines, FORBIDDEN_DESKTOP_EN)
        for value in re.findall(r'<sys:String>([^<]*)</sys:String>', line):
            scan_literal(path, number, value, lines, FORBIDDEN_DESKTOP_EN)


def scan_csharp(path):
    """The Chinese string literals of a C# file (comments skipped); interpolation holes stay in, so a field name such as
    CoreVersion inside a displayed string is caught too."""
    lines = text(path).splitlines()
    for number, line in enumerate(lines, 1):
        if line.strip().startswith(('//', '*')):
            continue
        for value in CS_LITERAL.findall(line):
            if CJK.search(value):
                scan_literal(path, number, value, lines, FORBIDDEN_DESKTOP_EN)


def scan_installer():
    """The installer's own messages and the language file it names (round 4: Chinese interface, 6.6)."""
    path = 'apps/windows/Packaging/setup.iss'
    lines = text(path).splitlines()
    section = ''
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith('['):
            section = stripped
            continue
        if section == '[CustomMessages]' and '=' in stripped and not stripped.startswith(';'):
            scan_literal(path, number, stripped.split('=', 1)[1].replace('%n', ' '), lines, FORBIDDEN_DESKTOP_EN)
    for language in re.findall(r'MessagesFile: "([^"]+\.isl)"', text(path)):
        if language.startswith('compiler:'):
            failures.append('%s: the installer still uses a stock language file (%s); the interface must be Simplified Chinese' % (path, language))
            continue
        isl = (Path(path).parent / language.replace('\\', '/')).as_posix()
        isl_lines = text(isl).splitlines()
        section = ''
        for number, line in enumerate(isl_lines, 1):
            stripped = line.strip()
            if stripped.startswith('['):
                section = stripped
            elif section in ('[Messages]', '[CustomMessages]') and '=' in stripped and not stripped.startswith(';'):
                scan_literal(isl, number, stripped.split('=', 1)[1].replace('%n', ' '), isl_lines, FORBIDDEN_DESKTOP_EN)


def scan_plain(path, content, extra_en=FORBIDDEN_DESKTOP_EN, every_line=False):
    """Delivered prose that a customer can open: every line with Chinese text in it (every line when every_line is
    set). Shell comments and echo lines count; they can be read by opening the file."""
    lines = content.splitlines()
    for number, line in enumerate(lines, 1):
        if every_line or CJK.search(line):
            scan_literal(path, number, line.strip(), lines, extra_en)


def python_constant(path, name):
    """The value of a module-level string constant, read without importing the module."""
    import ast
    for node in ast.parse(text(path)).body:
        if isinstance(node, ast.Assign) and any(getattr(t, 'id', None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    failures.append('%s: constant %s not found' % (path, name))
    return ''


def scan_dmg_text():
    """The note and the uninstall script on the macOS disk image (round 5 cleaned them, round 6 guards them)."""
    scan_plain('scripts/package-native-macos.py (INSTALL_README)', python_constant('scripts/package-native-macos.py', 'INSTALL_README'),
               every_line=True)
    scan_plain('scripts/uninstall-asterlink.sh', text('scripts/uninstall-asterlink.sh'))
    # Messages printed by the script must be Chinese sentences; an English echo would slip past the line filter above.
    for number, line in enumerate(text('scripts/uninstall-asterlink.sh').splitlines(), 1):
        if re.search(r'\becho\b', line) and re.search('[A-Za-z]{4,} [A-Za-z]{4,}', re.sub(r'\$\{?\w+\}?|AsterLink', '', line.split('echo', 1)[1])):
            failures.append('scripts/uninstall-asterlink.sh:%d  English message %r' % (number, line.strip()))


def scan_metadata():
    """What the operating system shows about the product without the app running: display names of bundles and
    extensions, usage descriptions, the Windows service entry, the installer's publisher, assembly company and product."""
    import plistlib
    key = re.compile(r'^(CFBundleDisplayName|CFBundleName|NS\w*UsageDescription|NSHumanReadableCopyright)$')
    for path in ('apps/ios/Config/App-Info.plist', 'apps/ios/Config/Tunnel-Info.plist'):
        lines = text(path).splitlines()
        for name, value in plistlib.loads(text(path).encode('utf-8')).items():
            if key.match(name) and isinstance(value, str) and not value.startswith('$('):
                number = next((i for i, l in enumerate(lines, 1) if name in l), 1)
                scan_literal(path, number, value, lines)
    source = text('scripts/build-native-macos.py')
    lines = source.splitlines()
    for number, line in enumerate(lines, 1):
        for name, value in re.findall(r"'(CFBundleDisplayName|CFBundleName|NS\w*UsageDescription|NSHumanReadableCopyright)':\s*'([^']*)'", line):
            if not name == 'CFBundleName' or value != 'AsterLinkHelper':  # D17: the Helper keeps its file name
                scan_literal('scripts/build-native-macos.py', number, value, lines, FORBIDDEN_DESKTOP_EN)
    path = 'apps/windows/AsterLink.Shared/Service/ServiceConstants.cs'
    lines = text(path).splitlines()
    for number, line in enumerate(lines, 1):
        match = re.search(r'\b(DisplayName|Description)\s*=\s*"([^"]*)"', line)
        if match:
            scan_literal(path, number, match.group(2), lines, FORBIDDEN_DESKTOP_EN)
    path = 'apps/windows/Directory.Build.props'
    lines = text(path).splitlines()
    for number, line in enumerate(lines, 1):
        match = re.search(r'<(Company|Product|Description|Copyright)>([^<]*)<', line)
        if match:
            scan_literal(path, number, match.group(2), lines, FORBIDDEN_DESKTOP_EN)
    path = 'apps/windows/Packaging/setup.iss'
    lines = text(path).splitlines()
    section = ''
    for number, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith('['):
            section = stripped
        elif section == '[Setup]' and re.match(r'(AppName|AppPublisher|AppComments|AppCopyright|UninstallDisplayName)=', stripped):
            scan_literal(path, number, stripped.split('=', 1)[1], lines, FORBIDDEN_DESKTOP_EN)
        elif section == '[Code]' and re.search(r'(Caption|Msg(Box)?)\s*:?=?\s*\(?\'', stripped):
            for literal in re.findall(r"'([^']{3,})'", stripped):
                if 'AsterLink' in literal or CJK.search(literal):
                    scan_literal(path, number, literal, lines, FORBIDDEN_DESKTOP_EN)


def scan_public(directory):
    """File names (and SHA256SUMS) of a public release folder given on the command line."""
    for item in sorted(Path(directory).iterdir()):
        for word in hits_in_name(item.name):
            failures.append('%s: file name contains "%s"' % (item, word))


def scan_linux():
    """Linux (handoff_linux.md 7, 9.3; round 4): every Chinese literal of the command line (its help text included), the
    systemd unit's Description and the polkit action's description and message. Error sentences come from messages.go,
    scanned above. Like the other desktop clients, the command line never says VPN."""
    for path in sorted((ROOT / 'native/core/internal/linuxcli').glob('*.go')):
        if path.name.endswith('_test.go'):
            continue
        relative = str(path.relative_to(ROOT))
        source = text(relative)
        lines = source.splitlines()
        for number, literal in literals(source):
            if CJK.search(literal):
                scan_literal(relative, number, literal.strip(), lines, FORBIDDEN_DESKTOP_EN)
    unit = 'apps/linux/packaging/systemd/asterlinkd.service'
    lines = text(unit).splitlines()
    for number, line in enumerate(lines, 1):
        if line.startswith('Description='):
            scan_literal(unit, number, line.split('=', 1)[1], lines, FORBIDDEN_DESKTOP_EN)
    policy = 'apps/linux/packaging/polkit/vip.asterlink.daemon.policy'
    lines = text(policy).splitlines()
    for number, line in enumerate(lines, 1):
        for value in re.findall(r'<(?:description|message)>([^<]*)<', line):
            scan_literal(policy, number, value, lines, FORBIDDEN_DESKTOP_EN)
    # Round 5 (handoff_linux.md 9.3): what the packages show. The package description and rpm summary (apt show, dnf info),
    # the messages of the maintainer scripts and of the tar installer, and the tar's README, which is read whole.
    description = 'apps/linux/packaging/nfpm.yaml'
    lines = text(description).splitlines()
    for number, line in enumerate(lines, 1):
        if not line.lstrip().startswith('#') and (CJK.search(line) or line.strip().startswith(('summary:', 'vendor:', 'maintainer:', 'license:'))):
            scan_literal(description, number, line.strip(), lines, FORBIDDEN_DESKTOP_EN)
    shell = ['apps/linux/packaging/scripts/%s' % n for n in ('postinstall.sh', 'preremove.sh', 'postremove.sh')]
    shell += ['apps/linux/packaging/tar/install.sh', 'apps/linux/packaging/tar/uninstall.sh']
    for path in shell:
        scan_plain(path, text(path))
        for number, line in enumerate(text(path).splitlines(), 1):
            if re.search(r'\b(echo|fail)\b', line) and not line.lstrip().startswith('#'):
                said = re.sub(r'\$\{?\w+[^}]*\}?|AsterLink|asterlink\w*|journalctl -u|/[\w./-]+|--\w+|sudo|apt|dnf|yum|zypper|systemd|WSL|TUN/TAP|'
                              r'x86_64|aarch64|Linux', '', line.split('echo', 1)[-1] if 'echo' in line else line.split('fail', 1)[-1])
                if re.search('[A-Za-z]{4,} [A-Za-z]{4,}', said) and not CJK.search(said):
                    failures.append('%s:%d  English message %r' % (path, number, line.strip()))
    scan_plain('apps/linux/packaging/tar/README.txt', text('apps/linux/packaging/tar/README.txt'), every_line=True)
    # Round 7: the desktop menu entry. What a desktop shows of it (the menu name, the generic name, the tooltip, the search
    # words) is customer copy; the rest are paths and machine keys.
    entry = 'apps/linux/packaging/desktop/vip.asterlink.AsterLink.desktop'
    lines = text(entry).splitlines()
    for number, line in enumerate(lines, 1):
        key, _, value = line.partition('=')
        if re.fullmatch(r'(Name|GenericName|Comment|Keywords)(\[[\w@.-]+\])?', key.strip()):
            scan_literal(entry, number, value.strip(), lines, FORBIDDEN_DESKTOP_EN)


WINDOWS_CODE = ['apps/windows/AsterLink.App', 'apps/windows/AsterLink.Shared/Client', 'apps/windows/AsterLink.Shared/Service/ServiceHealth.cs']
# The Linux desktop app (handoff_linux.md 8, round 6): its views and every Chinese literal of its code, scanned like Windows.
LINUX_CODE = ['apps/linux/AsterLink.Linux.App', 'apps/linux/AsterLink.Linux.Platform']


def check_runtime_lists():
    """The UI tests carry their own copy of the word lists; they must not drift from this file."""
    expected = {'forbiddenZh': FORBIDDEN_ZH, 'forbiddenEn': FORBIDDEN_EN}
    for path in ('apps/ios/AsterLinkUITests/CopyGuard.swift', 'apps/android/app/src/test/java/com/asterlink/vpn/ui/CopyGuard.kt'):
        if not (ROOT / path).is_file():
            failures.append('%s is missing (the runtime copy guard)' % path)
            continue
        for name, words in expected.items():
            got = [w.replace('\\\\', '\\') for w in list_in(path, name)]
            if got != words:
                failures.append('%s: %s differs from scripts/test-app-copy.py' % (path, name))


def main():
    scan_core()
    ios = [p for p in (ROOT / 'apps/ios').rglob('*.swift')
           if '/AsterLinkTests/' not in str(p) and '/AsterLinkUITests/' not in str(p) and '/Tests/' not in str(p)
           and '/.build/' not in str(p) and '/.swiftpm/' not in str(p) and '/Harness/' not in str(p)]
    for path in sorted(ios):
        relative = str(path.relative_to(ROOT))
        if relative not in DEBUG_ONLY_FILES:
            scan_code(relative)
    for path in sorted((ROOT / 'apps/android/app/src/main').rglob('strings.xml')):
        scan_strings_xml(str(path.relative_to(ROOT)))
    for path in sorted((ROOT / 'apps/android/app/src/main/java').rglob('*.kt')):
        source = path.read_text(encoding='utf-8')
        if CJK.search(source):
            scan_code(str(path.relative_to(ROOT)))
    for module in ('AsterLinkApp', 'AsterLinkShared'):
        for path in sorted((ROOT / 'apps/macos/Sources' / module).glob('*.swift')):
            relative = str(path.relative_to(ROOT))
            if relative not in DEBUG_ONLY_FILES:
                scan_code(relative, FORBIDDEN_DESKTOP_EN)
    for root in WINDOWS_CODE + LINUX_CODE:
        base = ROOT / root
        files = [base] if base.is_file() else sorted(base.rglob('*'))
        for path in files:
            if '/bin/' in str(path) or '/obj/' in str(path):
                continue
            relative = str(path.relative_to(ROOT))
            if path.suffix in ('.xaml', '.axaml'):
                scan_xaml(relative)
            elif path.suffix == '.cs':
                scan_csharp(relative)
    scan_installer()
    scan_linux()
    scan_dmg_text()
    scan_metadata()
    for directory in sys.argv[1:]:
        scan_public(directory)
    check_runtime_lists()

    for failure in failures:
        print('FAIL  ' + failure)
    print('\n%d user-visible string(s) scanned, %d exempted by a "%s" marker, %d problem(s)' % (scanned, exempted, MARKER, len(failures)))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
