#!/bin/sh
# AsterLink tar.gz uninstaller (handoff_linux.md 9.2; docs/linux-release.md section 4). install.sh copies it to
# /usr/libexec/asterlink/uninstall.sh; it also runs from the unpacked folder.
#
#     sudo /usr/libexec/asterlink/uninstall.sh            remove the program; keep /var/lib/asterlink and the group
#     sudo /usr/libexec/asterlink/uninstall.sh --purge    also delete /var/lib/asterlink and the asterlink group
#
# Runs the packages' own removal scripts around deleting the files: preremove.sh stops and disables the service and
# restores the network, postremove.sh reloads systemd and, with --purge, deletes the data and the group.
# @ASTERLINK_FILES@ is filled in by scripts/package-native-linux.py.
set -eu

FILES='@ASTERLINK_FILES@'
HERE=$(cd "$(dirname "$0")" && pwd)

fail() {
    echo "无法卸载 AsterLink：$*" >&2
    exit 1
}

action=remove
case "${1:-}" in
    '') ;;
    --purge) action=purge ;;
    *) fail "用法：uninstall.sh [--purge]" ;;
esac
[ "$(id -u)" = 0 ] || fail "请使用 root 权限运行，例如 sudo $0"
if command -v dpkg-query >/dev/null 2>&1 && dpkg-query -W -f='${Status}' asterlink 2>/dev/null | grep -q 'ok installed'; then
    fail "AsterLink 是通过 apt 安装的，请用 apt 卸载"
fi
if command -v rpm >/dev/null 2>&1 && rpm -q asterlink >/dev/null 2>&1; then
    fail "AsterLink 是通过 dnf、yum 或 zypper 安装的，请用同一工具卸载"
fi

if [ -f "$HERE/scripts/preremove.sh" ]; then
    scripts="$HERE/scripts"
else
    scripts="$HERE"
fi
[ -f "$scripts/preremove.sh" ] && [ -f "$scripts/postremove.sh" ] || fail "找不到卸载所需的文件"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$scripts/preremove.sh" "$scripts/postremove.sh" "$work/"

sh "$work/preremove.sh" remove
for path in $FILES /usr/libexec/asterlink/uninstall.sh /usr/libexec/asterlink/preremove.sh /usr/libexec/asterlink/postremove.sh; do
    rm -f "$path"
done
rmdir /usr/libexec/asterlink /usr/lib/asterlink/gui /usr/lib/asterlink 2>/dev/null || true
sh "$work/postremove.sh" "$action"

if [ "$action" = purge ]; then
    echo "AsterLink 已卸载，本机保存的数据已删除。"
else
    echo "AsterLink 已卸载。本机保存的数据仍在 /var/lib/asterlink，如需删除请运行：sudo rm -rf /var/lib/asterlink"
fi
