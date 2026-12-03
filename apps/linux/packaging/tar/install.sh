#!/bin/sh
# AsterLink tar.gz installer (handoff_linux.md 9.2; docs/linux-release.md section 4). Usage, inside the unpacked folder:
#
#     sudo ./install.sh
#
# Installs exactly the files of the deb and rpm packages (from files/ beside this script) at the same paths, plus
# uninstall.sh and the two removal scripts in /usr/libexec/asterlink, then runs the same postinstall.sh as the packages:
# first install enables and starts the service, a second run over an older tar installation is an upgrade (restart).
# Refuses, with the reason, on a machine the client does not support: not root, no systemd as the init system, systemd or
# Linux older than the support floor, no TUN device, WSL, another processor type, or AsterLink installed by apt/dnf/zypper.
# @ASTERLINK_VERSION@ and the other @...@ fields are filled in by scripts/package-native-linux.py.
set -eu

VERSION='@ASTERLINK_VERSION@'
MACHINE='@ASTERLINK_MACHINE@'
FILES='@ASTERLINK_FILES@'
HERE=$(cd "$(dirname "$0")" && pwd)

fail() {
    echo "无法安装 AsterLink：$*" >&2
    exit 1
}

[ "$(id -u)" = 0 ] || fail "请使用 root 权限运行，例如 sudo ./install.sh"
[ -d "$HERE/files" ] && [ -f "$HERE/scripts/postinstall.sh" ] || fail "安装包不完整，请重新下载并解压后再试"

machine=$(uname -m)
case "$machine" in
    amd64) machine=x86_64 ;;
    arm64) machine=aarch64 ;;
esac
[ "$machine" = "$MACHINE" ] || fail "此安装包适用于 $MACHINE 设备，本机是 $machine。请下载对应的安装包"

if grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null; then
    fail "不支持在 WSL 中运行"
fi
[ -d /run/systemd/system ] || fail "本机没有使用 systemd 管理系统服务，AsterLink 需要 systemd"
systemd_version=$(systemctl --version 2>/dev/null | awk 'NR == 1 { print $2 }' | sed 's/[^0-9].*//')
[ -n "$systemd_version" ] && [ "$systemd_version" -ge 239 ] || fail "systemd 版本过低（需要 239 或更新，本机为 ${systemd_version:-未知}）"

release=$(uname -r)
major=${release%%.*}
rest=${release#*.}
minor=${rest%%[!0-9]*}
if [ "$major" -lt 4 ] 2>/dev/null || { [ "$major" -eq 4 ] && [ "${minor:-0}" -lt 18 ]; }; then
    fail "系统版本过低（需要 Linux 4.18 或更新，本机为 $release）"
fi
if [ ! -c /dev/net/tun ]; then
    modprobe tun >/dev/null 2>&1 || true
fi
[ -c /dev/net/tun ] || fail "本机没有虚拟网卡设备 /dev/net/tun。云主机请在控制台开启 TUN/TAP，或联系服务商"

if command -v dpkg-query >/dev/null 2>&1 && dpkg-query -W -f='${Status}' asterlink 2>/dev/null | grep -q 'ok installed'; then
    fail "本机已通过 apt 安装 AsterLink，请用 apt 升级或卸载"
fi
if command -v rpm >/dev/null 2>&1 && rpm -q asterlink >/dev/null 2>&1; then
    fail "本机已通过 dnf、yum 或 zypper 安装 AsterLink，请用同一工具升级或卸载"
fi

previous=''
if [ -x /usr/libexec/asterlink/asterlinkd ]; then
    previous=$(/usr/libexec/asterlink/asterlinkd --version 2>/dev/null | awk '{ print $1 }') || previous='unknown'
    [ -n "$previous" ] || previous='unknown'
fi

for path in $FILES; do
    mode=$(stat -c %a "$HERE/files$path")
    install -D -m "$mode" "$HERE/files$path" "$path"
done
for name in uninstall.sh; do
    install -D -m 0755 "$HERE/$name" "/usr/libexec/asterlink/$name"
done
for name in preremove.sh postremove.sh; do
    install -D -m 0755 "$HERE/scripts/$name" "/usr/libexec/asterlink/$name"
done
if command -v restorecon >/dev/null 2>&1; then
    # The labels a package install gives: the daemon must run as an ordinary service, not in the init domain.
    restorecon -F $FILES /usr/libexec/asterlink >/dev/null 2>&1 || true
    restorecon -RF /usr/libexec/asterlink >/dev/null 2>&1 || true
fi

sh "$HERE/scripts/postinstall.sh" configure "$previous"

if [ -n "$previous" ]; then
    echo "AsterLink 已更新到 $VERSION。"
else
    echo "AsterLink $VERSION 已安装，后台服务已启动。"
    echo "桌面：从应用菜单打开 AsterLink    命令行登录：asterlink login    连接：asterlink connect    帮助：asterlink --help"
    echo "卸载：sudo /usr/libexec/asterlink/uninstall.sh（加 --purge 同时删除本机保存的数据）"
fi
