#!/bin/sh
# AsterLink package: after install or upgrade (handoff_linux.md 9.2; docs/linux-release.md section 3).
#
# One script for every format, called as
#   deb postinst      configure [<previously configured version>] | abort-upgrade | abort-remove | abort-deconfigure ...
#   rpm %post         1 (first install) | 2 or more (upgrade)
#   tar install.sh    configure [<version found on the machine>]
#
# First install: create the asterlink group, reload systemd, enable and start asterlinkd, refresh the desktop menu and icon
# caches. Upgrade: restart asterlinkd if it runs (a machine with connect-at-start switched on comes back connected by itself, D3). It never signs in and never
# connects. The device identity is created by the daemon at its first start. No step may fail the package transaction:
# problems are reported and the package stays installed (asterlink diagnose explains what is missing).
set -u
UNIT=asterlinkd.service
# Written by preremove.sh when a deb is removed but not purged: the next configure is a first install again (the service
# was disabled by the removal), although dpkg still passes the old version.
REMOVED=/var/lib/asterlink/.package-removed

case "${1:-}" in
    configure)
        if [ -n "${2:-}" ] && [ ! -e "$REMOVED" ]; then mode=upgrade; else mode=install; fi ;;
    [0-9]*)
        if [ "$1" -ge 2 ] 2>/dev/null; then mode=upgrade; else mode=install; fi ;;
    *)
        # abort-upgrade and the like: dpkg put the previous files back; the service was never stopped for an upgrade.
        exit 0 ;;
esac
rm -f "$REMOVED"

# The desktop app's menu entry and icons (round 7): refresh the menu and icon caches where the desktop tools exist (a server
# has neither, and dpkg and rpm triggers do the same on most desktops; running them twice is harmless).
refresh_desktop() {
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
}
refresh_desktop

if ! getent group asterlink >/dev/null 2>&1; then
    if command -v systemd-sysusers >/dev/null 2>&1; then
        systemd-sysusers /usr/lib/sysusers.d/asterlink.conf >/dev/null 2>&1 || true
    fi
    getent group asterlink >/dev/null 2>&1 || groupadd --system asterlink >/dev/null 2>&1 || true
fi

if [ -d /run/systemd/system ]; then
    systemctl daemon-reload >/dev/null 2>&1 || true
    # The network managers learn that the AsterLink network device is not theirs (handoff_linux.md 5.8).
    if systemctl -q is-active NetworkManager.service 2>/dev/null; then
        nmcli general reload conf >/dev/null 2>&1 || true
    fi
    if systemctl -q is-active systemd-networkd.service 2>/dev/null; then
        networkctl reload >/dev/null 2>&1 || true
    fi
    if [ "$mode" = install ]; then
        systemctl enable "$UNIT" >/dev/null 2>&1 || true
        if ! systemctl start "$UNIT" >/dev/null 2>&1; then
            echo "AsterLink 后台服务未能启动。请运行 asterlink diagnose 或 journalctl -u asterlinkd 查看原因。" >&2
        fi
    else
        systemctl try-restart "$UNIT" >/dev/null 2>&1 || \
            echo "AsterLink 后台服务未能重新启动。请运行 asterlink diagnose 或 journalctl -u asterlinkd 查看原因。" >&2
    fi
else
    # No running systemd (an image build or a chroot): only enable, so the service starts at the next boot.
    if [ "$mode" = install ]; then
        systemctl enable "$UNIT" >/dev/null 2>&1 || true
    fi
fi
exit 0
