#!/usr/bin/env python3
"""Package the Linux client: .deb, .rpm and .tar.gz for x64 and arm64 (handoff_linux.md round 5, sections 9.1-9.3).

    python3 scripts/package-native-linux.py --configuration Release --env-file apps/linux/.env --rpm-signing key
    python3 scripts/package-native-linux.py --configuration Release --internal --rpm-signing test   # rehearsal

One description (apps/linux/packaging/nfpm.yaml) makes the deb and the rpm of each architecture with nfpm (pinned and
hash-checked by apps/linux/toolchain.lock.json); the tar.gz carries exactly the same files at the same paths under
files/, the same maintainer scripts under scripts/, and install.sh / uninstall.sh. Output (a new folder per run):

  <release-dir>/            the public folder: the six packages and SHA256SUMS, nothing else (handoff 9.3, D15)
  <release-dir>-private/    internal, never published: release-info.json, download-entry.txt (the console form, D17),
                            THIRD_PARTY_LICENSES.txt, SOURCE.txt, dependencies.cdx.json, the corresponding-source archives
                            and the rpm signing public key to publish on the website (D8)

rpm signing (D8; the key never enters the repository or a command line):
  none   unsigned rpm (local iteration only)
  test   a throw-away key made here with gpg: proves the pipeline, trusted by nobody; release-info says so
  key    ASTERLINK_RPM_SIGNING_KEY names an ASCII-armoured private key FILE outside the repository and NFPM_RPM_PASSPHRASE
         holds its passphrase, both in the environment; gpg derives the public key for the private folder
The deb is not signed (D8). The release audit (scripts/release_scrub.py, 'linux' baseline) opens every package and must
find nothing; the copy guard judges the file names. Debug builds cannot be packaged (they stamp the engine revision).
"""
import argparse
import gzip
import hashlib
import io
import json
import os
import platform
import re
import secrets
import shutil
import string
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINUX = ROOT / 'apps' / 'linux'
PACKAGING = LINUX / 'packaging'
sys.path.insert(0, str(ROOT / 'scripts'))
import download_entry  # noqa: E402
import linux_native  # noqa: E402
import native_env  # noqa: E402
import release_scrub  # noqa: E402

FORMATS = ('deb', 'rpm', 'tar.gz')
# Website and console names of the architectures (backend downloads.go: linux x64/arm64) and the machine names uname -m
# prints (the tar installer compares them).
ARCH_LABEL = {'amd64': 'x64', 'arm64': 'arm64'}
MACHINE = {'amd64': 'x86_64', 'arm64': 'aarch64'}
SIGNING = ('none', 'test', 'key')
TAR_SCRIPTS = ('postinstall.sh', 'preremove.sh', 'postremove.sh')


def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def app_version():
    return (LINUX / 'VERSION').read_text().strip()


def file_name(version, arch, fmt):
    return 'AsterLink-%s-linux-%s.%s' % (version, ARCH_LABEL[arch], fmt)


# ---------------------------------------------------------------- nfpm

def nfpm_binary(cache: Path = None):
    """The pinned nfpm for this host, downloaded once and checked against the lock's sha256."""
    lock = json.loads((LINUX / 'toolchain.lock.json').read_text())['nfpm']
    system = {'linux': 'linux', 'darwin': 'darwin'}.get(sys.platform)
    machine = {'x86_64': 'x86_64', 'amd64': 'x86_64', 'aarch64': 'arm64', 'arm64': 'arm64'}.get(platform.machine().lower())
    entry = lock['downloads'].get('%s_%s' % (system, machine))
    if not entry:
        raise RuntimeError('no pinned nfpm for %s/%s in apps/linux/toolchain.lock.json' % (sys.platform, platform.machine()))
    cache = Path(cache or ROOT / 'artifacts' / 'tools' / ('nfpm-' + lock['version']) / ('%s_%s' % (system, machine)))
    binary = cache / 'nfpm'
    if binary.is_file():
        return binary
    cache.mkdir(parents=True, exist_ok=True)
    url = 'https://github.com/goreleaser/nfpm/releases/download/v%s/%s' % (lock['version'], entry['file'])
    archive = cache / entry['file']
    with urllib.request.urlopen(url, timeout=120) as response:
        archive.write_bytes(response.read())
    if sha256(archive) != entry['sha256']:
        archive.unlink()
        raise RuntimeError('nfpm download %s does not match the pinned sha256' % entry['file'])
    with tarfile.open(archive) as bundle:
        member = bundle.getmember('nfpm')
        binary.write_bytes(bundle.extractfile(member).read())
    binary.chmod(0o755)
    archive.unlink()
    return binary


def contents(rendered_yaml):
    """[(src or None, dst, mode, type)] of the description's contents list: the single file list of all three formats."""
    items, current, inside = [], None, False
    for line in rendered_yaml.splitlines():
        if line.startswith('contents:'):
            inside = True
            continue
        if inside and line and not line.startswith(' '):
            break
        if not inside:
            continue
        stripped = line.strip()
        if stripped.startswith('- '):
            current = {}
            items.append(current)
            stripped = stripped[2:]
        key, _, value = stripped.partition(':')
        if current is not None and key in ('src', 'dst', 'type', 'mode'):
            current[key] = value.strip()
    return [(i.get('src'), i['dst'], int(i.get('mode', '0644'), 8), i.get('type', 'file')) for i in items]


def render_description(stage: Path, version, arch, website, mtime, key_file=''):
    template = string.Template((PACKAGING / 'nfpm.yaml').read_text(encoding='utf-8'))
    return template.substitute(ARCH=arch, VERSION=version, WEBSITE=website.rstrip('/'), MTIME=mtime, STAGE=str(stage),
                               PACKAGING=str(PACKAGING), RPM_KEY_FILE=key_file)


def source_mtime():
    """The commit time (or SOURCE_DATE_EPOCH): the same source gives byte-identical packages."""
    epoch = os.environ.get('SOURCE_DATE_EPOCH')
    if not epoch:
        epoch = subprocess.run(['git', 'log', '-1', '--format=%ct', 'HEAD'], cwd=ROOT, capture_output=True, text=True).stdout.strip() or '0'
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(int(epoch))), int(epoch)


# ---------------------------------------------------------------- tar.gz

def _fill(text, values):
    for key, value in values.items():
        text = text.replace('@%s@' % key, value)
    if re.search(r'@ASTERLINK_[A-Z_]+@', text):
        raise RuntimeError('unfilled field in a tar script: %s' % re.findall(r'@ASTERLINK_[A-Z_]+@', text))
    return text


def make_tar(target: Path, items, version, arch, website, epoch):
    """The tar.gz: <top>/files/<the package's files>, <top>/scripts/<maintainer scripts>, install.sh, uninstall.sh, README.txt.
    Deterministic: sorted entries, root ownership, the source time, a gzip header without a time stamp."""
    top = target.name[:-len('.tar.gz')]
    files = [(dst, mode, Path(src).read_bytes()) for src, dst, mode, kind in items if kind == 'file']
    values = {'ASTERLINK_VERSION': version, 'ASTERLINK_MACHINE': MACHINE[arch], 'ASTERLINK_WEBSITE': website,
              'ASTERLINK_FILES': ' '.join(dst for dst, _, _ in files)}
    entries = [('files' + dst, mode, body) for dst, mode, body in files]
    entries += [('scripts/' + name, 0o755, (PACKAGING / 'scripts' / name).read_bytes()) for name in TAR_SCRIPTS]
    for name, mode in (('install.sh', 0o755), ('uninstall.sh', 0o755), ('README.txt', 0o644)):
        entries.append((name, mode, _fill((PACKAGING / 'tar' / name).read_text(encoding='utf-8'), values).encode('utf-8')))
    directories = sorted({str(Path(name).parent) for name, _, _ in entries if str(Path(name).parent) != '.'} |
                         {str(p) for name, _, _ in entries for p in Path(name).parents if str(p) != '.'})
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w', format=tarfile.PAX_FORMAT) as archive:
        def add(name, mode, body=None):
            info = tarfile.TarInfo('%s/%s' % (top, name) if name else top)
            info.uid = info.gid = 0
            info.uname = info.gname = 'root'
            info.mtime = epoch
            info.mode = mode
            if body is None:
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
        add('', 0o755)
        for directory in directories:
            add(directory, 0o755)
        for name, mode, body in sorted(entries):
            add(name, mode, body)
    with open(target, 'wb') as raw, gzip.GzipFile(fileobj=raw, mode='wb', mtime=0, filename='') as packed:
        packed.write(stream.getvalue())


# ---------------------------------------------------------------- packages

def package_set(public_by_arch, out: Path, version, website, nfpm, signing=None, formats=FORMATS, scratch: Path = None):
    """Packages the binaries of public_by_arch {arch: folder with asterlinkd, asterlink and gui/AsterLink} into out. signing: None or
    {'key_file': path, 'passphrase': str} for the rpm. Returns one entry per file (the download sheet's fields)."""
    mtime, epoch = source_mtime()
    out.mkdir(parents=True, exist_ok=True)
    scratch = Path(scratch or tempfile.mkdtemp(prefix='asterlink-linux-package-'))
    entries = []
    for arch, public in sorted(public_by_arch.items()):
        stage = scratch / ('stage-' + arch)
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True)
        for name in linux_native.PRODUCT + (linux_native.GUI_STAGED,):
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(public) / name, stage / name)
            (stage / name).chmod(0o755)
        description = render_description(stage, version, arch, website, mtime, (signing or {}).get('key_file', ''))
        config = scratch / ('nfpm-%s.yaml' % arch)
        config.write_text(description, encoding='utf-8')
        env = {k: v for k, v in os.environ.items() if not k.startswith('NFPM_')}
        if signing:
            env['NFPM_RPM_PASSPHRASE'] = signing['passphrase']
        for fmt in formats:
            target = out / file_name(version, arch, fmt)
            if fmt == 'tar.gz':
                make_tar(target, contents(description), version, arch, website.rstrip('/'), epoch)
            else:
                built = subprocess.run([str(nfpm), 'package', '--config', str(config), '--packager', fmt, '--target', str(target)],
                                       capture_output=True, text=True, env=env, cwd=scratch)
                if built.returncode != 0 or not target.is_file():
                    raise RuntimeError('nfpm %s %s: %s' % (fmt, arch, (built.stdout + built.stderr)[-1500:]))
            entries.append({'platform': 'linux', 'arch': ARCH_LABEL[arch], 'format': fmt, 'app_version': version, 'file': target.name,
                            'sha256': sha256(target), 'size_bytes': target.stat().st_size})
    return entries


def test_signing_key(scratch: Path):
    """A throw-away rpm signing key (signing mode 'test'): {'key_file', 'passphrase', 'public', 'fingerprint'}. Needs gpg."""
    gpg = shutil.which('gpg')
    if not gpg:
        raise RuntimeError('gpg is not installed: the test signing key cannot be made')
    home = _gpg_home()
    try:
        passphrase = secrets.token_hex(16)
        base = [gpg, '--batch', '--homedir', str(home), '--pinentry-mode', 'loopback', '--passphrase-fd', '0']
        made = subprocess.run(base + ['--quick-gen-key', 'AsterLink test package signing (CI, not trusted) <packages@test.invalid>',
                                      'rsa3072', 'sign', '2d'], input=passphrase, capture_output=True, text=True)
        if made.returncode != 0:
            raise RuntimeError('gpg key generation failed: %s' % made.stderr[-600:])
        secret = subprocess.run(base + ['--armor', '--export-secret-keys'], input=passphrase, capture_output=True, text=True, check=True).stdout
        key_file = scratch / 'rpm-signing-key.asc'
        key_file.touch(mode=0o600)
        key_file.write_text(secret)
        return dict(key_file=str(key_file), passphrase=passphrase, **_public_key(gpg, home))
    finally:
        _drop_gpg_home(home)


def _gpg_home():
    """A throw-away GNUPGHOME with a short path under /tmp: gpg-agent puts its socket in it, and a deep checkout path
    exceeds the 108-byte socket limit (the agent then fails to start)."""
    return Path(tempfile.mkdtemp(prefix='alk-gpg-', dir='/tmp' if Path('/tmp').is_dir() else None))


def _drop_gpg_home(home):
    if shutil.which('gpgconf'):
        subprocess.run(['gpgconf', '--homedir', str(home), '--kill', 'all'], capture_output=True)
    shutil.rmtree(home, ignore_errors=True)


def _public_key(gpg, home):
    public = subprocess.run([gpg, '--batch', '--homedir', str(home), '--armor', '--export'], capture_output=True, text=True, check=True).stdout
    listing = subprocess.run([gpg, '--batch', '--homedir', str(home), '--with-colons', '--fingerprint'], capture_output=True, text=True).stdout
    fingerprint = next((line.split(':')[9] for line in listing.splitlines() if line.startswith('fpr:')), '')
    return {'public': public, 'fingerprint': fingerprint}


def release_signing_key(scratch: Path):
    """The operator's key (signing mode 'key'), named by the environment only."""
    key_file = os.environ.get('ASTERLINK_RPM_SIGNING_KEY', '')
    passphrase = os.environ.get('NFPM_RPM_PASSPHRASE', '')
    if not key_file or not Path(key_file).is_file():
        raise RuntimeError('ASTERLINK_RPM_SIGNING_KEY must name the armoured private key file (kept outside the repository)')
    if Path(key_file).resolve().is_relative_to(ROOT):
        raise RuntimeError('the signing key file must not be inside the repository')
    gpg = shutil.which('gpg')
    if not gpg:
        raise RuntimeError('gpg is needed to derive the public key of the signing key')
    home = _gpg_home()
    try:
        imported = subprocess.run([gpg, '--batch', '--homedir', str(home), '--pinentry-mode', 'loopback', '--passphrase-fd', '0', '--import', key_file],
                                  input=passphrase, capture_output=True, text=True)
        if imported.returncode != 0:
            raise RuntimeError('the signing key could not be read: %s' % imported.stderr[-400:])
        return dict(key_file=key_file, passphrase=passphrase, **_public_key(gpg, home))
    finally:
        _drop_gpg_home(home)


# ---------------------------------------------------------------- private folder

def go_modules(goarch='amd64'):
    env = linux_native.go_env(goarch)
    text = subprocess.run(['go', 'list', '-deps', '-f', '{{if .Module}}{{.Module.Path}}\t{{.Module.Version}}{{end}}', './cmd/asterlinkd', './cmd/asterlink'],
                          cwd=linux_native.CORE, capture_output=True, text=True, check=True, env=env).stdout
    modules = {}
    for line in text.splitlines():
        path, _, version = line.partition('\t')
        if path:
            modules[path] = version
    return modules


def inventory(version, commit):
    lock = json.loads((LINUX / 'toolchain.lock.json').read_text())
    components = [{'type': 'library', 'name': path, 'version': ver or 'local', 'purl': 'pkg:golang/%s@%s' % (path, ver) if ver else None,
                   'scope': 'required', 'origin': 'asterlinkd, asterlink'}
                  for path, ver in sorted(go_modules().items()) if path != 'asterlink/core' and not path.startswith('github.com/StevenWinsir')]
    components.append({'type': 'application', 'name': 'Mihomo (Clash.Meta fork)', 'version': lock['mihomo']['commit'],
                       'origin': 'embedded in asterlinkd', 'license': 'GPL-3.0'})
    for c in dotnet_components():
        components.append({'type': 'library', 'name': c['name'], 'version': c['version'], 'purl': 'pkg:nuget/%s@%s' % (c['name'], c['version']),
                           'scope': 'required', 'origin': 'AsterLink (desktop app)', 'license': c['license']})
    components.append({'type': 'application', 'name': 'nfpm', 'version': lock['nfpm']['version'], 'origin': 'build tool, not shipped'})
    return {'bomFormat': 'CycloneDX', 'specVersion': '1.5', 'version': 1,
            'metadata': {'component': {'type': 'application', 'name': 'AsterLink for Linux', 'version': version},
                         'properties': [{'name': 'source_commit', 'value': commit}]},
            'components': [{k: v for k, v in c.items() if v is not None} for c in components]}


# Packages of the desktop app's lock file that are not inside the Linux program: the UI framework's build tool and the
# native parts for Windows, macOS and the browser.
_NOT_SHIPPED = re.compile(r'^(Avalonia\.BuildServices|Avalonia\.Native|Avalonia\.Win32|Avalonia\.Angle\.Windows\.Natives|'
                          r'.*\.NativeAssets\.(Win32|macOS|WebAssembly))$')
_NOTICE_FILES = ('license.txt', 'license.md', 'license', 'third-party-notices.txt')
# The MIT terms, for packages whose nupkg carries only the licence expression (the copyright line comes from the nuspec).
_MIT = ('Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated\n'
        'documentation files (the "Software"), to deal in the Software without restriction, including without limitation the\n'
        'rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit\n'
        'persons to whom the Software is furnished to do so, subject to the following conditions:\n\n'
        'The above copyright notice and this permission notice shall be included in all copies or substantial portions of the\n'
        'Software.\n\n'
        'THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE\n'
        'WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR\n'
        'COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR\n'
        'OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.')


def _nuget_root():
    return Path(os.environ.get('NUGET_PACKAGES') or Path.home() / '.nuget' / 'packages')


def _nuspec_facts(folder: Path, package):
    nuspec = folder / ('%s.nuspec' % package.lower())
    text = nuspec.read_text(encoding='utf-8', errors='replace') if nuspec.is_file() else ''
    expression = re.search(r'<license type="expression">([^<]+)</license>', text)
    url = re.search(r'<licenseUrl>([^<]+)</licenseUrl>', text)
    holder = re.search(r'<copyright>([^<]+)</copyright>', text)
    return (expression.group(1).strip() if expression else (url.group(1).strip() if url else 'see package')), (holder.group(1).strip() if holder else '')


def dotnet_components(arch='amd64'):
    """The .NET parts inside /usr/lib/asterlink/gui/AsterLink (round 7): the NuGet packages of the desktop app's lock file that
    ship for linux/<arch>, and the .NET runtime it carries (self-contained). Each with its licence, copyright and the licence
    and notice files found in the restored package. Read from the restore the publish used."""
    lock = json.loads((linux_native.GUI_PROJECT / 'packages.lock.json').read_text(encoding='utf-8'))['dependencies']
    rid = linux_native.GUI_RID[arch]
    packages = {}
    for section in ('net10.0', 'net10.0/' + rid):
        for name, entry in lock.get(section, {}).items():
            if entry.get('type') in ('Direct', 'Transitive') and not _NOT_SHIPPED.match(name):
                packages[name] = entry['resolved']
    assets = json.loads((linux_native.GUI_PROJECT / 'obj' / 'project.assets.json').read_text(encoding='utf-8'))
    for item in assets['project']['frameworks']['net10.0'].get('downloadDependencies', []):
        if item['name'] == 'Microsoft.NETCore.App.Runtime.' + rid:
            packages[item['name']] = item['version'].strip('[]').split(',')[0].strip()
    root, components = _nuget_root(), []
    for name, version in sorted(packages.items(), key=lambda kv: kv[0].lower()):
        folder = root / name.lower() / version
        licence, holder = _nuspec_facts(folder, name)
        present = {p.name.lower(): p for p in folder.iterdir() if p.is_file()} if folder.is_dir() else {}
        notices = [present[n] for n in _NOTICE_FILES if n in present]
        components.append({'name': name, 'version': version, 'license': licence, 'copyright': holder, 'notices': notices,
                           'found': folder.is_dir()})
    return components


def dotnet_license_text(components):
    sections = ['=' * 78 + '\nThe desktop app /usr/lib/asterlink/gui/AsterLink is a self-contained .NET program. It contains the .NET\n'
                'runtime and the packages below, each under its own licence.\n']
    for c in components:
        body = '\n\n'.join(p.read_text(encoding='utf-8', errors='replace').strip() for p in c['notices'])
        sections.append('-' * 78 + '\n%s %s\nLicence: %s\n%s\n\n%s\n' % (c['name'], c['version'], c['license'], c['copyright'],
                                                                         body or (_MIT if c['license'] == 'MIT' else '(licence: %s)' % c['license'])))
    return '\n'.join(sections)


def write_source_notice(private: Path, commit, mihomo_commit, dirty):
    import prepare_mihomo
    patch = prepare_mihomo.prepare(check=True)
    (private / 'SOURCE.txt').write_text(
        'AsterLink for Linux (x64, arm64) - corresponding source\n\n'
        'asterlinkd (inside every .deb, .rpm and .tar.gz) embeds Mihomo (Clash.Meta fork, GNU GPL v3).\n'
        'This repository commit:  %s%s\nMihomo commit:           %s\n\n'
        'The two tar.gz archives next to this file are `git archive` outputs of exactly these commits.\n'
        'The Mihomo archive is the unchanged upstream base; the AsterLink archive includes the reviewed patch.\n'
        'Mihomo patch: %s (SHA-256 %s).\n'
        'To rebuild: unpack both, place the mihomo tree at native/third_party/Clash.Meta, then at repository root run\n'
        '  python3 scripts/prepare_mihomo.py\n'
        '  python3 scripts/package-native-linux.py --configuration Release --env-file <env file> --rpm-signing none\n'
        'or in native/core, for each GOARCH in amd64 (GOAMD64=v1) and arm64:\n'
        '  GOOS=linux CGO_ENABLED=0 go build -trimpath -buildvcs=false -ldflags "-s -w -X main.version=<version> '
        '-X main.apiBase=<API_BASE_URL> -X main.channel=release" ./cmd/asterlinkd\n'
        'The Go toolchain, nfpm and the dependency versions are pinned in apps/linux/toolchain.lock.json and native/core/go.sum.\n'
        % (commit, ' (WORKING TREE HAD UNCOMMITTED CHANGES)' if dirty else '', mihomo_commit, patch['id'], patch['patch_sha256']),
        encoding='utf-8')


def write_checksums(folder: Path):
    lines = ['%s *%s' % (sha256(p), p.name) for p in sorted(folder.iterdir()) if p.is_file() and p.name != 'SHA256SUMS']
    (folder / 'SHA256SUMS').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return lines


def verify_checksums(folder: Path):
    problems, listed = [], set()
    for line in (folder / 'SHA256SUMS').read_text(encoding='utf-8').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64}) \*(.+)', line)
        if not match:
            problems.append('malformed line %r' % line)
            continue
        digest, name = match.groups()
        listed.add(name)
        if not (folder / name).is_file() or sha256(folder / name) != digest:
            problems.append('does not verify: ' + name)
    problems += ['not listed: ' + p.name for p in folder.iterdir() if p.is_file() and p.name != 'SHA256SUMS' and p.name not in listed]
    return problems


def audit(public: Path, private: Path, names, required):
    """(problems, accepted residue) of the release audit (handoff_linux.md 9.3): the public folder holds exactly the
    packages and SHA256SUMS, nothing inside any package leaks, no private-only file is packaged, the private folder is complete."""
    problems = release_scrub.public_problems(public, names)
    found = release_scrub.scan_tree(public, release_scrub.pinned_revision())
    leaks, residue = release_scrub.judge(found, release_scrub.load_baseline('linux'))
    problems += leaks
    problems += ['private-only file inside a package: %s' % n for n in release_scrub.named_leaks(found)]
    problems += release_scrub.private_problems(private, required)
    return problems, residue


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--configuration', choices=['Release'], default='Release')
    parser.add_argument('--internal', action='store_true', help='development channel (a rehearsal; APP_ENV=development)')
    parser.add_argument('--env-file', type=Path, default=LINUX / '.env')
    parser.add_argument('--app-version', default=None, help='default: apps/linux/VERSION')
    parser.add_argument('--arch', choices=['amd64', 'arm64', 'all'], default='all')
    parser.add_argument('--formats', default=','.join(FORMATS))
    parser.add_argument('--rpm-signing', choices=SIGNING, default='none')
    parser.add_argument('--nfpm', type=Path, help='an nfpm binary (default: the pinned one, downloaded and hash-checked)')
    parser.add_argument('--release-dir', type=Path, help='the public folder (default artifacts/native-linux/release-<run-id>)')
    parser.add_argument('--run-id', default=time.strftime('%Y%m%d-%H%M%S'))
    parser.add_argument('--skip-source-archives', action='store_true', help='faster local iteration; never for a published release')
    args = parser.parse_args()

    version = args.app_version or app_version()
    if not re.fullmatch(r'\d+\.\d+\.\d+([.-][0-9A-Za-z.-]+)?', version):
        raise SystemExit('invalid version %r' % version)
    formats = tuple(f for f in args.formats.split(',') if f)
    if not formats or set(formats) - set(FORMATS):
        raise SystemExit('formats must be among %s' % ', '.join(FORMATS))
    release = not args.internal
    env_file = args.env_file
    if not env_file.exists() and args.internal:
        env_file = LINUX / '.env.example'
    try:
        values = native_env.load_env_file(env_file)
    except native_env.EnvError as error:
        raise SystemExit('invalid env file: %s' % error)
    if values['APP_ENV'] != ('release' if release else 'development'):
        raise SystemExit('Release packages require APP_ENV=release; --internal requires development')

    public = (args.release_dir or ROOT / 'artifacts' / 'native-linux' / ('release-' + args.run_id)).resolve()
    private = release_scrub.private_dir(public)
    for folder in (public, private):
        if folder.exists():
            raise SystemExit('Output exists; use a new --run-id to preserve evidence: %s' % folder)
    work = Path(tempfile.mkdtemp(prefix='asterlink-linux-release-'))
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location('build_native_linux', ROOT / 'scripts' / 'build-native-linux.py')
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        import prepare_mihomo
        patch = prepare_mihomo.prepare()
        arches = linux_native.ARCHES if args.arch == 'all' else (args.arch,)
        build, problems = builder.build(work / 'build', arches, version, optimized=True, tools=False, env_values=values)
        for arch in arches:
            ok, detail = linux_native.publish_gui(arch, work / 'build' / arch / 'public' / 'gui', version, values)
            if not ok:
                problems.append('%s/gui: %s' % (arch, detail))
                continue
            program = work / 'build' / arch / 'public' / linux_native.GUI_STAGED
            build['arches'][arch]['public'][linux_native.GUI_STAGED] = {'sha256': sha256(program), 'size': program.stat().st_size, 'publish': detail}
        if problems:
            raise SystemExit('build failed:\n  ' + '\n  '.join(problems))
        signing = None
        if args.rpm_signing == 'test':
            signing = test_signing_key(work)
        elif args.rpm_signing == 'key':
            signing = release_signing_key(work)
        nfpm = args.nfpm or nfpm_binary()
        public.mkdir(parents=True)
        private.mkdir(parents=True)
        entries = package_set({arch: work / 'build' / arch / 'public' for arch in arches}, public, version, values['WEBSITE_BASE_URL'],
                              nfpm, signing=signing, formats=formats, scratch=work)

        commit = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
        dirty = prepare_mihomo.source_dirty()
        import collect_licenses
        text, missing, count = collect_licenses.collect('linux', 'amd64')
        gui_parts = dotnet_components()
        text += '\n' + dotnet_license_text(gui_parts)
        missing += ['nuget:%s %s' % (c['name'], c['version']) for c in gui_parts if not c['found']]
        (private / 'THIRD_PARTY_LICENSES.txt').write_text(text, encoding='utf-8')
        (private / 'dependencies.cdx.json').write_text(json.dumps(inventory(version, commit), indent=2) + '\n')
        archives, mihomo_commit = [], 'not archived (--skip-source-archives)'
        if not args.skip_source_archives:
            import windows_release  # the corresponding-source archives are made the same way on every desktop platform
            archives, mihomo_commit = windows_release.source_archives(private, commit)
        write_source_notice(private, commit, mihomo_commit, dirty)
        key_name = None
        if signing:
            key_name = 'RPM-GPG-KEY-asterlink%s.asc' % ('-test' if args.rpm_signing == 'test' else '')
            (private / key_name).write_text(signing['public'])
        info = {
            'format_version': 1, 'version': version, 'channel': values['APP_ENV'], 'api_base': values['API_BASE_URL'],
            'packages': entries, 'rpm_signing': args.rpm_signing, 'rpm_key_fingerprint': (signing or {}).get('fingerprint'),
            'rpm_public_key': key_name, 'deb_signing': 'none (D8)',
            # A test key proves the pipeline only; only the operator's key published on the website counts.
            'trusted_rpm_signature': args.rpm_signing == 'key',
            'binaries': {arch: build['arches'][arch]['public'] for arch in arches},
            'release_scrub_binaries': {arch: build['arches'][arch].get('release_scrub') for arch in arches},
            'source_commit': commit, 'source_dirty': dirty, 'mihomo_commit': mihomo_commit, 'mihomo_patch': patch['id'],
            'third_party_modules': count, 'gui_packages': len(gui_parts), 'modules_without_license_file': missing, 'source_archives': [a.name for a in archives],
            'open_gates': ['real Linux machines (handoff_linux.md 13.1, R-01..R-10)', 'the operator\'s rpm signing key and its '
                           'publication on the website (U-82)', 'download console entries and website (U-83, round 8)'],
        }
        (private / 'release-info.json').write_text(json.dumps(info, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        download_entry.write(private, entries, note='Linux 的 .deb（Ubuntu / Debian）、.rpm（Fedora / Rocky / AlmaLinux / openSUSE）、.tar.gz（其他发行版）各占一条（下载后台按 平台 + 架构 + 适用系统 区分）。')
        release_scrub.write_private_note(private)
        required = ['THIRD_PARTY_LICENSES.txt', 'SOURCE.txt', 'dependencies.cdx.json', 'release-info.json', download_entry.NAME]
        required += [a.name for a in archives] + ([key_name] if key_name else [])
        names = [e['file'] for e in entries]
        for folder in (public, private):
            write_checksums(folder)
        problems, residue = audit(public, private, names, required)
        problems += ['SHA256SUMS of %s: %s' % (f.name, p) for f in (public, private) for p in verify_checksums(f)]
        for problem in problems:
            print('FAIL ' + problem)
        print('accepted residue (D16): %s' % release_scrub.summary(residue))
        print('release folder: %s (%d packages and SHA256SUMS, rpm signing %s)' % (public, len(entries), args.rpm_signing))
        print('internal, do not publish: %s' % private)
        return 1 if problems else 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
