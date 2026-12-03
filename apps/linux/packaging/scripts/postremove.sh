#!/bin/sh
# AsterLink package: after the files are removed (handoff_linux.md 9.2; docs/linux-release.md section 3).
#
#   deb postrm        remove | purge | upgrade <new version> | disappear | abort-* ...
#   rpm %postun       0 (erase) | 1 or more (upgrade)
#   tar uninstall.sh  remove | purge
#
# remove: systemd and the network managers forget the removed files. purge (deb purge, tar uninstall --purge) and rpm
# erase (rpm has no separate purge, so the data goes with the package): also delete /var/lib/asterlink (device identity,
# remembered account, recovery record) and the asterlink group. Per-user files of the desktop app are not reachable from
# here (docs/linux-release.md). Never fails the package transaction.
set -u
UNIT=asterlinkd.service

case "${1:-}" in
    remove) purge=no ;;
    purge|0) purge=yes ;;
    *) exit 0 ;;
esac

if [ -d /run/systemd/system ]; then
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl reset-failed "$UNIT" >/dev/null 2>&1 || true
    if systemctl -q is-active NetworkManager.service 2>/dev/null; then
        nmcli general reload conf >/dev/null 2>&1 || true
    fi
    if systemctl -q is-active systemd-networkd.service 2>/dev/null; then
        networkctl reload >/dev/null 2>&1 || true
    fi
fi
# The desktop app's menu entry and icons are gone: the menu and icon caches forget them (where the desktop tools exist).
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi
if [ -d /usr/share/icons/hicolor ]; then
    touch /usr/share/icons/hicolor >/dev/null 2>&1 || true
    for cache in gtk-update-icon-cache gtk4-update-icon-cache; do
        if command -v "$cache" >/dev/null 2>&1; then
            "$cache" -q -t -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
            break
        fi
    done
fi
if [ "$purge" = yes ]; then
    rm -rf /var/lib/asterlink
    if getent group asterlink >/dev/null 2>&1; then
        groupdel asterlink >/dev/null 2>&1 || true
    fi
fi
exit 0
