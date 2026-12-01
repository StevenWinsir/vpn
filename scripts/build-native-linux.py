#!/usr/bin/env python3
"""Build the Linux client binaries for linux/amd64 and linux/arm64 (handoff_linux.md round 1).

Round 1 built the shared Go Core and the test tools; from round 3 the product is asterlinkd (the Core in-process), the CLI
joins in round 4, the GUI in round 6, the packages in round 5. Output (a new directory per run, so evidence is never overwritten):

  artifacts/native-linux/<run-id>/<arch>/public/   product binaries (what a package will contain)
  artifacts/native-linux/<run-id>/<arch>/tools/    test tools (never packaged)
  artifacts/native-linux/<run-id>/build-info.json  versions, hashes, ELF facts, release-scrub result (internal)

Every binary is CGO-free and verified to be a static ELF of the right machine. Debug builds stamp the engine revision
(as on macOS/Windows); optimized builds (Release, --internal) strip symbols, stamp nothing and must pass
scripts/release_scrub.py with the 'linux' baseline. The env file is validated with scripts/native_env.py; Release needs
APP_ENV=release, Debug and --internal need development. APP_ENV and API_BASE_URL are compiled into asterlinkd.
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import linux_native  # noqa: E402
import native_env  # noqa: E402
import prepare_mihomo  # noqa: E402
import release_scrub  # noqa: E402

ROOT = linux_native.ROOT


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mihomo_revision() -> str:
    return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT / 'native/third_party/Clash.Meta',
                          capture_output=True, text=True, check=True).stdout.strip()


def build(out: Path, arches, app_version, optimized, tools=True, env_values=None):
    """Builds into out/<arch>/{public,tools}; returns (info, problems). env_values are the validated env file's values: its
    APP_ENV and API_BASE_URL are compiled into asterlinkd (the daemon pins every login to them, handoff_linux.md 6.3)."""
    revision = mihomo_revision()
    ldflags = '-X main.version=%s' % app_version
    if not optimized:
        ldflags += ' -X main.mihomoRevision=%s' % revision
    env_values = env_values or native_env.load_env_file(ROOT / 'apps/linux/.env.example')
    daemon_flags = ldflags + ' -X main.apiBase=%s -X main.channel=%s' % (env_values['API_BASE_URL'], env_values['APP_ENV'])
    info, problems = {'arches': {}}, []
    for arch in arches:
        entry = info['arches'][arch] = {'public': {}, 'tools': {}}
        for kind, names in (('public', linux_native.PRODUCT), ('tools', linux_native.TOOLS if tools else ())):
            for name in names:
                target = out / arch / kind / name
                flags = {'asterlink-core': ldflags, 'asterlinkd': daemon_flags, 'asterlink': '-X main.version=%s' % app_version}.get(name, '')
                process = linux_native.go_build(name, arch, target, flags, optimized=optimized)
                if process.returncode != 0:
                    problems.append('%s/%s: build failed: %s' % (arch, name, process.stderr[-800:]))
                    continue
                facts = linux_native.elf_facts(target)
                settings = linux_native.build_settings(target, arch)
                entry[kind][name] = {'sha256': sha256(target), 'size': target.stat().st_size, 'elf': facts,
                                     'cgo': settings.get('CGO_ENABLED'), 'tags': settings.get('-tags', '')}
                if not facts.get('elf') or facts.get('machine') != linux_native.ELF_MACHINE[arch]:
                    problems.append('%s/%s: not an ELF for %s' % (arch, name, arch))
                if not facts.get('static'):
                    problems.append('%s/%s: not static (it would depend on the C library)' % (arch, name))
                if settings.get('CGO_ENABLED') != '0' or settings.get('-tags', '') != linux_native.TAGS.get(name, ''):
                    problems.append('%s/%s: CGO_ENABLED=%s tags=%r' % (arch, name, settings.get('CGO_ENABLED'), settings.get('-tags')))
                if optimized and not facts.get('stripped'):
                    problems.append('%s/%s: optimized build still has symbols' % (arch, name))
        if optimized:
            found = release_scrub.scan_tree(out / arch / 'public', release_scrub.pinned_revision())
            leaks, residue = release_scrub.judge(found, release_scrub.load_baseline('linux'))
            entry['release_scrub'] = {'problems': leaks, 'accepted_residue': release_scrub.summary(residue)}
            problems += ['%s: release scrub: %s' % (arch, leak) for leak in leaks]
    info['mihomo_revision_stamped'] = not optimized
    return info, problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--configuration', choices=['Debug', 'Release'], default='Debug')
    parser.add_argument('--internal', action='store_true', help='Release-optimized build on the development channel')
    parser.add_argument('--env-file', type=Path, default=ROOT / 'apps/linux/.env')
    parser.add_argument('--app-version', default='0.1.0')
    parser.add_argument('--arch', choices=['amd64', 'arm64', 'all'], default='all')
    parser.add_argument('--no-tools', action='store_true', help='product binaries only')
    parser.add_argument('--run-id', default=time.strftime('%Y%m%d-%H%M%S'))
    parser.add_argument('--out', type=Path, help='output directory (default artifacts/native-linux/<run-id>)')
    args = parser.parse_args()
    release = args.configuration == 'Release' and not args.internal
    optimized = args.configuration == 'Release'
    if args.internal and not optimized:
        raise SystemExit('--internal requires --configuration Release')
    if not re.fullmatch(r'\d+\.\d+\.\d+([.-][0-9A-Za-z.-]+)?', args.app_version):
        raise SystemExit('Invalid --app-version')

    env_file = args.env_file
    if not env_file.exists() and not release:
        env_file = ROOT / 'apps/linux/.env.example'  # public sample values; never for a Release
    try:
        values = native_env.load_env_file(env_file)
    except native_env.EnvError as error:
        raise SystemExit('invalid env file: %s' % error)
    if release and values['APP_ENV'] != 'release':
        raise SystemExit('Release builds require APP_ENV=release')
    if not release and values['APP_ENV'] != 'development':
        raise SystemExit('Debug and --internal builds require APP_ENV=development')

    # go build runs inside native/core, so a relative --out must be anchored to the caller's directory first.
    out = (args.out or ROOT / 'artifacts' / 'native-linux' / args.run_id).resolve()
    if out.exists():
        raise SystemExit('Output exists; use a new --run-id to preserve evidence: %s' % out)
    out.mkdir(parents=True)
    patch = prepare_mihomo.prepare()
    arches = linux_native.ARCHES if args.arch == 'all' else (args.arch,)
    info, problems = build(out, arches, args.app_version, optimized, tools=not args.no_tools, env_values=values)
    info.update({'configuration': args.configuration, 'internal': args.internal, 'app_version': args.app_version,
                 'channel': values['APP_ENV'], 'env_file': env_file.name, 'mihomo_patch': patch['id'],
                 'problems': problems})
    (out / 'build-info.json').write_text(json.dumps(info, indent=2) + '\n', encoding='utf-8')
    for problem in problems:
        print('FAIL ' + problem)
    print('%s: %s (%s)' % ('FAIL' if problems else 'PASS', out, ', '.join(arches)))
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main())
