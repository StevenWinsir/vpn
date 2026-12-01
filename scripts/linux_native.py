#!/usr/bin/env python3
"""Shared helpers for the Linux client scripts (handoff_linux.md): Go cross builds and ELF facts.

Used by scripts/build-native-linux.py and scripts/test-native-linux.py. Every Linux binary is built with
CGO_ENABLED=0 so that one file runs on every distribution regardless of its C library (handoff_linux.md 1.4);
elf_facts() proves that from the file itself instead of trusting the build flags.
"""
import os
import struct
import subprocess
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
