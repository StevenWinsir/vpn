#!/bin/sh
# AsterLink package: before the files are removed (handoff_linux.md 9.2; docs/linux-release.md section 3).
#
#   deb prerm         remove | deconfigure | upgrade <new version> | failed-upgrade ...
#   rpm %preun        0 (erase) | 1 or more (upgrade: the new package is already in place)
#   tar uninstall.sh  remove
#
# On removal: stop and disable asterlinkd (the stop ends the session within its budget and systemd's ExecStopPost runs the
# network recovery), then run the one recovery entry once more in case the service was not running but a recovery record
# was left (power loss while connected). An upgrade does nothing here: postinstall.sh of the new version restarts the
# service. Never fails the package transaction.
set -u
UNIT=asterlinkd.service
DAEMON=/usr/libexec/asterlink/asterlinkd

case "${1:-}" in
    remove|deconfigure|0) ;;
    *) exit 0 ;;
esac

if [ -d /run/systemd/system ]; then
    systemctl disable --now "$UNIT" >/dev/null 2>&1 || true
else
    systemctl disable "$UNIT" >/dev/null 2>&1 || true
fi
if [ -x "$DAEMON" ] && ! "$DAEMON" --recover-network >/dev/null 2>&1; then
    echo "AsterLink 未能完全恢复本机网络设置。请重启电脑，或运行 $DAEMON --recover-network 后再试。" >&2
fi
# deb keeps /var/lib/asterlink until purge: mark that the service was taken down by a removal (see postinstall.sh).
case "$1" in
    remove|deconfigure)
        if [ -d /var/lib/asterlink ]; then : > /var/lib/asterlink/.package-removed; fi ;;
esac
exit 0
