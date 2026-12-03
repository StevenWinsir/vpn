#!/usr/bin/env python3
"""Shared helpers for the Linux client scripts (handoff_linux.md): Go cross builds and ELF facts.

Used by scripts/build-native-linux.py and scripts/test-native-linux.py. Every Linux binary is built with
CGO_ENABLED=0 so that one file runs on every distribution regardless of its C library (handoff_linux.md 1.4);
elf_facts() proves that from the file itself instead of trusting the build flags.
"""
import os
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / 'native' / 'core'

ARCHES = ('amd64', 'arm64')
ELF_MACHINE = {'amd64': 0x3E, 'arm64': 0xB7}
# Product binaries go to public/; test tools to tools/ and never into a package (handoff_linux.md 9.3). From round 3 the
# product is the daemon, which embeds the Core in-process (handoff_linux.md 2.2); asterlink-core is no longer packaged on
# Linux and stays a tool (the round-2 topology uses its --recover-network). Round 4 adds the command line asterlink, a
# remote control of the daemon that links neither the engine nor the session state machine.
PRODUCT = ('asterlinkd', 'asterlink')
TOOLS = ('asterlink-core', 'asterlink-tuntest', 'asterlink-linuxprobe', 'asterlink-testnode', 'asterlink-trafficsink', 'asterlink-linuxnet',
         'asterlink-throughput', 'asterlink-daemontest', 'asterlink-billtest')
# Test-only packages that a product binary must never link (checked from `go list -deps`).
TEST_ONLY_PACKAGES = ('asterlink/core/internal/testapi', 'asterlink/core/internal/harness')
# Build tags per binary. Products carry none. The probe also compiles the gVisor stack, which the product does not
# include, so that round 1 can measure the gvisor/mixed variants for the round-2 stack choice (docs/linux-tun-probe.md).
TAGS = {'asterlink-linuxprobe': 'with_gvisor'}

# The desktop app (handoff_linux.md 8.6, round 7): one self-contained .NET program per architecture, packaged at
# /usr/lib/asterlink/gui/AsterLink (the path the daemon admits as the desktop app). Staged as gui/AsterLink next to the
# Go binaries.
GUI_PROJECT = ROOT / 'apps' / 'linux' / 'AsterLink.Linux.App'
GUI_STAGED = 'gui/AsterLink'
GUI_RID = {'amd64': 'linux-x64', 'arm64': 'linux-arm64'}
# Only the public build parameters go into the program (the env file is embedded whole as a resource).
GUI_ENV_KEYS = ('APP_ENV', 'API_BASE_URL', 'WEBSITE_BASE_URL')


def go_env(arch, **extra):
    env = dict(os.environ)
    env.update(GOOS='linux', GOARCH=arch, CGO_ENABLED='0')
    if arch == 'amd64':
        env['GOAMD64'] = 'v1'
    env.update(extra)
    return env


def go_build(name, arch, target: Path, ldflags='', optimized=True):
    """`go build` of native/core/cmd/<name> for linux/<arch>. Returns the CompletedProcess."""
    target = Path(target).resolve()  # go build runs in native/core; a relative -o would land there
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = ldflags
    if optimized:
        flags = ('-s -w ' + flags).strip()
    command = ['go', 'build', '-trimpath', '-buildvcs=false']
    if TAGS.get(name):
        command += ['-tags', TAGS[name]]
    if flags:
        command += ['-ldflags', flags]
    command += ['-o', str(target), './cmd/' + name]
    return subprocess.run(command, cwd=CORE, capture_output=True, text=True, env=go_env(arch))


def dotnet():
    """The dotnet command (PATH, then ~/.dotnet), or None."""
    found = shutil.which('dotnet')
    if found:
        return found
    home = Path.home() / '.dotnet' / 'dotnet'
    return str(home) if home.exists() else None


def publish_gui(arch, target: Path, version, env_values, timeout=1800):
    """Publishes the desktop app for linux/<arch> to target (a folder; the program is target/AsterLink). The dependencies
    are restored in locked mode first, without a runtime identifier: restoring with one would rewrite the lock files of the
    referenced libraries, which are shared with the Windows app. The publish itself then reuses that restore, never prints
    debug files and is a CI build (no source paths). Returns (ok, detail)."""
    dn = dotnet()
    if not dn:
        return False, 'the .NET SDK is not installed (apps/linux/global.json)'
    target = Path(target).resolve()
    shutil.rmtree(target, ignore_errors=True)
    with tempfile.TemporaryDirectory(prefix='asterlink-gui-env-') as folder:
        # A private runtime folder: .NET 10 keeps the files of a user's named mutexes (the SDK's first-run migration takes one)
        # in $XDG_RUNTIME_DIR, which under sudo -E still names the invoking user's /run/user/<uid> (missing on a CI runner).
        # The same folder serves as $TMPDIR. No build servers stay behind.
        scratch = Path(folder) / 'tmp'
        scratch.mkdir(mode=0o700)
        env = dict(os.environ, DOTNET_CLI_TELEMETRY_OPTOUT='1', AVALONIA_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1',
                   DOTNET_SKIP_FIRST_TIME_EXPERIENCE='1', MSBUILDDISABLENODEREUSE='1', DOTNET_CLI_USE_MSBUILD_SERVER='0',
                   TMPDIR=str(scratch), XDG_RUNTIME_DIR=str(scratch))
        env_file = Path(folder) / 'asterlink-build.env'
        env_file.write_text(''.join('%s=%s\n' % (key, env_values[key]) for key in GUI_ENV_KEYS), encoding='utf-8')
        restore = subprocess.run([dn, 'restore', str(GUI_PROJECT), '--locked-mode', '--nologo'], capture_output=True, text=True,
                                 env=env, timeout=timeout)
        if restore.returncode != 0:
            return False, 'locked-mode restore failed: ' + _ends(restore.stdout + restore.stderr)
        built = subprocess.run([dn, 'publish', str(GUI_PROJECT), '-c', 'Release', '-r', GUI_RID[arch], '--no-restore', '-o', str(target),
                                '--nologo', '-p:AsterLinkEnvFile=%s' % env_file, '-p:Version=%s' % version, '-p:CI=true',
                                '-p:DebugType=none', '-p:DebugSymbols=false'], capture_output=True, text=True, env=env, timeout=timeout)
    program = target / 'AsterLink'
    if built.returncode != 0 or not program.is_file():
        return False, 'publish failed: ' + _ends(built.stdout + built.stderr)
    extra = sorted(p.name for p in target.iterdir() if p.name != 'AsterLink')
    if extra:
        return False, 'publish left more than the single program: %s' % ', '.join(extra)
    facts = elf_facts(program)
    if not facts.get('elf') or facts.get('machine') != ELF_MACHINE[arch]:
        return False, 'the published program is not an ELF for %s' % arch
    return True, '%s, %d bytes' % (GUI_RID[arch], program.stat().st_size)


def _ends(text, head=700, tail=1100):
    """The start (where an unhandled exception names itself) and the end of a long tool output."""
    return text if len(text) <= head + tail else text[:head] + ' [...] ' + text[-tail:]


def elf_facts(path: Path):
    """{'elf', 'machine', 'static', 'stripped'} read from the file, or {'elf': False}."""
    data = Path(path).read_bytes()
    if data[:4] != b'\x7fELF' or data[4] != 2 or data[5] != 1:
        return {'elf': False}
    machine = struct.unpack_from('<H', data, 18)[0]
    phoff = struct.unpack_from('<Q', data, 32)[0]
    shoff = struct.unpack_from('<Q', data, 40)[0]
    phentsize, phnum = struct.unpack_from('<HH', data, 54)
    shentsize, shnum, shstrndx = struct.unpack_from('<HHH', data, 58)
    kinds = [struct.unpack_from('<I', data, phoff + i * phentsize)[0] for i in range(phnum)]
    names = []
    if shoff and shnum and shstrndx < shnum:
        strtab = shoff + shstrndx * shentsize
        str_offset = struct.unpack_from('<Q', data, strtab + 24)[0]
        for i in range(shnum):
            name_offset = struct.unpack_from('<I', data, shoff + i * shentsize)[0]
            start = str_offset + name_offset
            names.append(data[start:data.index(b'\0', start)].decode('ascii', 'replace'))
    return {
        'elf': True,
        'machine': machine,
        # PT_INTERP (3) names a dynamic loader, PT_DYNAMIC (2) a dynamic section: neither may exist.
        'static': 3 not in kinds and 2 not in kinds,
        'stripped': '.symtab' not in names and not any(n.startswith('.debug') or n.startswith('.zdebug') for n in names),
    }


def build_settings(path: Path, arch):
    """The `go version -m` build settings of a binary, as a dict."""
    out = subprocess.run(['go', 'version', '-m', str(path)], cwd=CORE, capture_output=True, text=True, env=go_env(arch)).stdout
    settings = {}
    for line in out.splitlines():
        parts = line.split('\t')
        if len(parts) >= 3 and parts[1] == 'build':
            key, _, value = parts[2].partition('=')
            settings[key] = value
    return settings
