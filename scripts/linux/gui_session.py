"""One desktop session for the Linux app's window test (handoff_linux.md round 6, L6-05), used by scripts/linux/gui_suite.py.

Runs as the desktop user INSIDE `dbus-run-session` on an Xvfb display: turns the accessibility bus on (as a screen reader
would), starts the installed app, then answers one JSON command per line on standard input with one JSON line on standard
output. The window is driven only through what assistive technology sees (AT-SPI: the AutomationId of each control, its
actions, its text); the keyboard (xdotool) is the fallback for text a field does not accept through AT-SPI. Secrets come in on
standard input, never as arguments, and are never echoed back.

With --tray the session also has a desktop panel stand-in: a StatusNotifierWatcher with a registered host (what GNOME's
AppIndicator extension, KDE Plasma and XFCE provide) and a notification server, both recording what the app sends them.

Commands: wait {id, timeout, showing}, text {id}, set {id, value}, press {id} | press {name_contains}, focus {id},
          tray {} (the registered item and its menu labels), tray_click {label}, tray_activate {}, notifications {},
          ids {} (every AutomationId on screen), shot {path}, tree {path}, alive {}, close {} (WM_DELETE_WINDOW), quit {},
          round 7: second {timeout} (start the app once more, as a menu click would, and report how that start ended),
          signal {name} (SIGKILL, SIGTERM... to the app: a logout or a crash), exe {} (the app's pid and /proc/<pid>/exe),
          adopt {timeout} (the app reopened itself after an update: follow the new process of this user).

ASTERLINK_GUI names the program (default: the installed path); the package test passes the Exec line of the installed
desktop entry, so the window is started exactly as a desktop's application menu starts it.
"""
import json
import os
import shlex
import signal as signals
import subprocess
import sys
import threading
import time

import gi

gi.require_version('Atspi', '2.0')
gi.require_version('Gio', '2.0')
from gi.repository import Atspi, Gio, GLib  # noqa: E402

APP = shlex.split(os.environ.get('ASTERLINK_GUI', '/usr/lib/asterlink/gui/AsterLink'))


class Adopted:
    """A process this session did not start (the app restarted itself), with the part of Popen the commands use."""

    def __init__(self, pid):
        self.pid, self.returncode = pid, None

    def poll(self):
        try:
            with open('/proc/%d/stat' % self.pid) as stat:
                alive = stat.read().rsplit(')', 1)[1].split()[0] != 'Z'
        except OSError:
            alive = False
        if not alive and self.returncode is None:
            self.returncode = 0
        return None if alive else self.returncode

    def send_signal(self, number):
        try:
            os.kill(self.pid, number)
        except OSError:
            pass

    def terminate(self):
        self.send_signal(signals.SIGTERM)

    def kill(self):
        self.send_signal(signals.SIGKILL)

    def wait(self, timeout=None):
        deadline = time.time() + (timeout or 0)
        while self.poll() is None:
            if timeout is not None and time.time() > deadline:
                raise subprocess.TimeoutExpired(str(self.pid), timeout)
            time.sleep(0.2)
        return self.returncode


def own_programs():
    """pids of this user's processes running the app's program (also when its file was replaced: "(deleted)")."""
    found = []
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            if os.stat('/proc/' + entry).st_uid != os.getuid():
                continue
            exe = os.readlink('/proc/%s/exe' % entry)
        except OSError:
            continue
        if exe.split(' (deleted)')[0] == APP[0]:
            found.append(int(entry))
    return found


def enable_accessibility():
    """What a screen reader does when it starts: org.a11y.Status IsEnabled and ScreenReaderEnabled on the session bus."""
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    for name in ('IsEnabled', 'ScreenReaderEnabled'):
        try:
            bus.call_sync('org.a11y.Bus', '/org/a11y/bus', 'org.freedesktop.DBus.Properties', 'Set',
                          GLib.Variant('(ssv)', ('org.a11y.Status', name, GLib.Variant('b', True))), None, Gio.DBusCallFlags.NONE, 10000, None)
        except GLib.Error:
            # Some at-spi2-core builds (Fedora's) have no ScreenReaderEnabled; IsEnabled alone switches the bridges on.
            if name == 'IsEnabled':
                raise
    address = bus.call_sync('org.a11y.Bus', '/org/a11y/bus', 'org.a11y.Bus', 'GetAddress', None, GLib.VariantType('(s)'),
                            Gio.DBusCallFlags.NONE, 10000, None).unpack()[0]
    return bool(address)


def application():
    desktop = Atspi.get_desktop(0)
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app is None:
            continue
        try:
            if app.get_process_id() == process.pid:
                return app
        except GLib.Error:
            continue
    return None


def walk(node, depth=0):
    if node is None or depth > 60:
        return
    yield node, depth
    try:
        count = node.get_child_count()
    except GLib.Error:
        return
    for i in range(count):
        try:
            child = node.get_child_at_index(i)
        except GLib.Error:
            continue
        yield from walk(child, depth + 1)


def showing(node):
    try:
        states = node.get_state_set()
        return states.contains(Atspi.StateType.SHOWING) or states.contains(Atspi.StateType.VISIBLE)
    except GLib.Error:
        return False


def ident(node):
    try:
        return node.get_accessible_id() or ''
    except (GLib.Error, AttributeError):
        return ''


def name_of(node):
    try:
        return node.get_name() or ''
    except GLib.Error:
        return ''


def text_of(node):
    try:
        count = node.get_character_count()
        return Atspi.Text.get_text(node, 0, count) if count else ''
    except (GLib.Error, AttributeError, TypeError):
        return ''


def find(request, need_showing=True):
    app = application()
    if app is None:
        return None
    for node, _ in walk(app):
        if need_showing and not showing(node):
            continue
        if 'id' in request and ident(node) == request['id']:
            return node
        if 'name_contains' in request and request['name_contains'] in name_of(node) and role(node) in ('push button', 'button', 'toggle button'):
            return node
    return None


def role(node):
    try:
        return node.get_role_name() or ''
    except GLib.Error:
        return ''


def describe(node):
    enabled = False
    try:
        enabled = node.get_state_set().contains(Atspi.StateType.ENABLED)
    except GLib.Error:
        pass
    return {'found': True, 'id': ident(node), 'name': name_of(node), 'role': role(node), 'text': text_of(node), 'enabled': enabled}


def press(node):
    try:
        if node.get_n_actions() > 0:
            return node.do_action(0)
    except (GLib.Error, AttributeError):
        pass
    return click(node)


def click(node):
    try:
        rect = node.get_extents(Atspi.CoordType.SCREEN)
    except GLib.Error:
        return False
    x, y = rect.x + rect.width // 2, rect.y + rect.height // 2
    return subprocess.run(['xdotool', 'mousemove', str(x), str(y), 'click', '1'], capture_output=True).returncode == 0


def set_text(node, value):
    """EditableText first (what an on-screen keyboard uses); if the field did not take it, focus and type it."""
    try:
        if node.set_text_contents(value) and (text_of(node) == value or role(node) == 'password text'):
            return 'editable-text'
    except (GLib.Error, AttributeError):
        pass
    click(node)  # no window manager on the test display: the pointer over the field gives the window the keyboard
    try:
        node.grab_focus()
    except (GLib.Error, AttributeError):
        pass
    subprocess.run(['xdotool', 'key', '--clearmodifiers', 'ctrl+a', 'BackSpace'], capture_output=True)
    typed = subprocess.run(['xdotool', 'type', '--delay', '20', '--file', '-'], input=value, capture_output=True, text=True)
    return 'keyboard' if typed.returncode == 0 else 'failed'


def close_window():
    from Xlib import X, display, protocol
    found = subprocess.run(['xdotool', 'search', '--onlyvisible', '--pid', str(process.pid)], capture_output=True, text=True).stdout.split()
    found = found or subprocess.run(['xdotool', 'search', '--onlyvisible', '--class', 'AsterLink'], capture_output=True, text=True).stdout.split()
    if not found:
        return {'ok': False, 'windows': 0}
    screen = display.Display()
    # The app's main window is its largest visible one: the framework may map small helper windows for
    # the same process, and xdotool lists them in no fixed order (on Fedora the last one was not the
    # main window, so the close went nowhere; main run 47132122598, L7-02.tray).
    sizes = {}
    for wid in found:
        try:
            geometry = screen.create_resource_object('window', int(wid)).get_geometry()
            sizes[wid] = geometry.width * geometry.height
        except Exception:  # noqa: BLE001 - a window that went away meanwhile is not a candidate
            sizes[wid] = -1
    chosen = max(found, key=lambda wid: sizes[wid])
    window = screen.create_resource_object('window', int(chosen))
    message = protocol.event.ClientMessage(window=window, client_type=screen.intern_atom('WM_PROTOCOLS'),
                                           data=(32, [screen.intern_atom('WM_DELETE_WINDOW'), X.CurrentTime, 0, 0, 0]))
    window.send_event(message)
    screen.flush()
    screen.close()
    return {'ok': True, 'windows': len(found), 'area': sizes[chosen]}


# ---------------------------------------------------------------------------------------------- desktop panel stand-in
WATCHER_XML = '''<node><interface name="org.kde.StatusNotifierWatcher">
<method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>
<method name="RegisterStatusNotifierHost"><arg type="s" direction="in"/></method>
<property name="RegisteredStatusNotifierItems" type="as" access="read"/>
<property name="IsStatusNotifierHostRegistered" type="b" access="read"/>
<property name="ProtocolVersion" type="i" access="read"/>
<signal name="StatusNotifierItemRegistered"><arg type="s"/></signal>
<signal name="StatusNotifierHostRegistered"/>
</interface></node>'''
NOTIFY_XML = '''<node><interface name="org.freedesktop.Notifications">
<method name="Notify"><arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="s" direction="in"/><arg type="s" direction="in"/>
<arg type="s" direction="in"/><arg type="as" direction="in"/><arg type="a{sv}" direction="in"/><arg type="i" direction="in"/><arg type="u" direction="out"/></method>
<method name="GetCapabilities"><arg type="as" direction="out"/></method>
<method name="GetServerInformation"><arg type="s" direction="out"/><arg type="s" direction="out"/><arg type="s" direction="out"/><arg type="s" direction="out"/></method>
<method name="CloseNotification"><arg type="u" direction="in"/></method>
</interface></node>'''


class Panel:
    """The tray watcher and the notification server of a desktop, on their own thread's main loop."""

    def __init__(self):
        self.items, self.notes, self.lock = [], [], threading.Lock()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.context = GLib.MainContext.new()
        self.ready = threading.Event()
        threading.Thread(target=self.loop, daemon=True).start()
        self.ready.wait(10)

    def loop(self):
        self.context.push_thread_default()
        watcher = Gio.DBusNodeInfo.new_for_xml(WATCHER_XML).interfaces[0]
        notify = Gio.DBusNodeInfo.new_for_xml(NOTIFY_XML).interfaces[0]
        self.bus.register_object('/StatusNotifierWatcher', watcher, self.watcher_call, self.watcher_property, None)
        self.bus.register_object('/org/freedesktop/Notifications', notify, self.notify_call, None, None)
        for name in ('org.kde.StatusNotifierWatcher', 'org.freedesktop.Notifications'):
            self.bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus', 'RequestName',
                               GLib.Variant('(su)', (name, 4)), GLib.VariantType('(u)'), Gio.DBusCallFlags.NONE, 5000, None)
        self.ready.set()
        GLib.MainLoop.new(self.context, False).run()

    def watcher_call(self, connection, sender, path, interface, method, parameters, invocation):
        if method == 'RegisterStatusNotifierItem':
            service = parameters.unpack()[0]
            with self.lock:
                self.items.append((sender, service))
            connection.emit_signal(None, '/StatusNotifierWatcher', 'org.kde.StatusNotifierWatcher', 'StatusNotifierItemRegistered',
                                   GLib.Variant('(s)', (sender + service if service.startswith('/') else service,)))
        invocation.return_value(None)

    def watcher_property(self, connection, sender, path, interface, name):
        if name == 'RegisteredStatusNotifierItems':
            with self.lock:
                return GLib.Variant('as', [a + b if b.startswith('/') else b for a, b in self.items])
        if name == 'IsStatusNotifierHostRegistered':
            return GLib.Variant('b', True)
        return GLib.Variant('i', 0)

    def notify_call(self, connection, sender, path, interface, method, parameters, invocation):
        if method == 'Notify':
            values = parameters.unpack()
            with self.lock:
                self.notes.append({'app': values[0], 'icon': values[2], 'summary': values[3], 'body': values[4]})
                number = len(self.notes)
            invocation.return_value(GLib.Variant('(u)', (number,)))
        elif method == 'GetCapabilities':
            invocation.return_value(GLib.Variant('(as)', (['body'],)))
        elif method == 'GetServerInformation':
            invocation.return_value(GLib.Variant('(ssss)', ('panel', 'test', '1', '1.2')))
        else:
            invocation.return_value(None)

    def item(self):
        with self.lock:
            if not self.items:
                return None
            sender, service = self.items[-1]
        if service.startswith('/'):
            return sender, service
        return service, '/StatusNotifierItem'

    def call(self, name, path, interface, method, args, reply=None):
        return self.bus.call_sync(name, path, interface, method, args, GLib.VariantType(reply) if reply else None,
                                  Gio.DBusCallFlags.NONE, 10000, None)

    def menu(self):
        found = self.item()
        if not found:
            return None
        name, path = found
        props = self.call(name, path, 'org.freedesktop.DBus.Properties', 'GetAll', GLib.Variant('(s)', ('org.kde.StatusNotifierItem',)), '(a{sv})').unpack()[0]
        menu_path = props.get('Menu')
        entries = []

        def collect(node):
            ident, properties, children = node
            if ident != 0 and properties.get('type') != 'separator':
                entries.append({'id': ident, 'label': properties.get('label', ''), 'enabled': properties.get('enabled', True),
                                'visible': properties.get('visible', True)})
            for child in children:
                collect(child)
        if menu_path:
            layout = self.call(name, menu_path, 'com.canonical.dbusmenu', 'GetLayout', GLib.Variant('(iias)', (0, -1, [])), '(u(ia{sv}av))').unpack()
            collect(layout[1])
        tooltip = props.get('ToolTip')
        return {'name': name, 'path': path, 'menu_path': menu_path, 'title': props.get('Title'), 'status': props.get('Status'),
                'tooltip': ' '.join(str(x) for x in tooltip[2:4]) if isinstance(tooltip, (tuple, list)) and len(tooltip) >= 4 else str(tooltip),
                'entries': [e for e in entries if e['visible']]}

    def click(self, label):
        state = self.menu()
        if not state:
            return {'ok': False, 'error': 'no item'}
        entry = next((e for e in state['entries'] if e['label'].replace('_', '') == label), None)
        if entry is None:
            return {'ok': False, 'error': 'no entry %r in %s' % (label, [e['label'] for e in state['entries']])}
        self.call(state['name'], state['menu_path'], 'com.canonical.dbusmenu', 'Event',
                  GLib.Variant('(isvu)', (entry['id'], 'clicked', GLib.Variant('i', 0), 0)))
        return {'ok': True}

    def activate(self):
        found = self.item()
        if not found:
            return {'ok': False}
        self.call(found[0], found[1], 'org.kde.StatusNotifierItem', 'Activate', GLib.Variant('(ii)', (0, 0)))
        return {'ok': True}


panel = None


def answer(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + '\n')
    sys.stdout.flush()


def main():
    global process, panel
    try:
        enabled = enable_accessibility()
        if '--tray' in sys.argv:
            panel = Panel()
    except GLib.Error as error:
        answer({'ready': False, 'error': 'accessibility bus: %s' % error.message})
        return 1
    log = open(os.environ.get('ASTERLINK_GUI_LOG', os.devnull), 'w')
    process = subprocess.Popen(APP, stdout=log, stderr=subprocess.STDOUT)
    began = time.time()
    while time.time() - began < 60 and application() is None and process.poll() is None:
        time.sleep(0.5)
    app = application()
    answer({'ready': app is not None, 'accessibility': enabled, 'panel': panel is not None, 'pid': process.pid, 'exit': process.poll(), 'seconds': round(time.time() - began, 1)})
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            answer({'error': 'bad request'})
            continue
        command = request.get('command')
        try:
            if command == 'wait':
                deadline = time.time() + request.get('timeout', 30)
                node = None
                while time.time() < deadline:
                    node = find(request, request.get('showing', True))
                    if node is not None and ('text' not in request or request['text'] in text_of(node) + name_of(node)):
                        break
                    node = None
                    time.sleep(0.5)
                answer(describe(node) if node is not None else {'found': False})
            elif command == 'text':
                node = find(request)
                answer(describe(node) if node is not None else {'found': False})
            elif command == 'set':
                node = find(request)
                answer({'found': node is not None, 'via': set_text(node, request['value']) if node is not None else ''})
            elif command == 'focus':
                node = find(request)
                answer({'found': node is not None, 'ok': bool(node and node.grab_focus())})
            elif command == 'press':
                node = find(request)
                answer({'found': node is not None, 'ok': bool(node is not None and press(node)), 'name': name_of(node) if node is not None else ''})
            elif command == 'ids':
                app = application()
                answer({'ids': sorted({ident(n) for n, _ in walk(app) if ident(n) and showing(n)}) if app else []})
            elif command == 'shot':
                shot = subprocess.run(['import', '-window', 'root', request['path']], capture_output=True, text=True)
                answer({'ok': shot.returncode == 0, 'error': shot.stderr[-200:]})
            elif command == 'tree':
                app = application()
                with open(request['path'], 'w') as out:
                    for node, depth in walk(app):
                        out.write('%s%s id=%r name=%r showing=%s\n' % ('  ' * depth, role(node), ident(node), name_of(node)[:80], showing(node)))
                answer({'ok': app is not None})
            elif command == 'tray':
                answer({'tray': panel.menu() if panel else None})
            elif command == 'tray_click':
                answer(panel.click(request['label']) if panel else {'ok': False})
            elif command == 'tray_activate':
                answer(panel.activate() if panel else {'ok': False})
            elif command == 'notifications':
                with panel.lock if panel else threading.Lock():
                    answer({'notifications': list(panel.notes) if panel else []})
            elif command == 'alive':
                answer({'alive': process.poll() is None, 'exit': process.poll()})
            elif command == 'close':
                # The title bar's close button as a window manager delivers it: WM_DELETE_WINDOW to the app's top-level window.
                answer(close_window())
            elif command == 'second':
                began_second = time.time()
                second = subprocess.run(APP, stdout=log, stderr=subprocess.STDOUT, timeout=request.get('timeout', 20))
                answer({'exit': second.returncode, 'seconds': round(time.time() - began_second, 1), 'first_alive': process.poll() is None})
            elif command == 'signal':
                process.send_signal(getattr(signals, request['name']))
                answer({'ok': True, 'pid': process.pid})
            elif command == 'exe':
                try:
                    exe = os.readlink('/proc/%d/exe' % process.pid)
                except OSError:
                    exe = ''
                answer({'pid': process.pid, 'exe': exe, 'alive': process.poll() is None})
            elif command == 'adopt':
                old = process.pid
                deadline = time.time() + request.get('timeout', 30)
                fresh = []
                while time.time() < deadline:
                    fresh = [pid for pid in own_programs() if pid != old]
                    if fresh:
                        break
                    time.sleep(0.3)
                if fresh:
                    process = Adopted(fresh[0])
                    while time.time() < deadline and application() is None:
                        time.sleep(0.5)
                answer({'old': old, 'pid': process.pid, 'adopted': bool(fresh), 'old_alive': old in own_programs(), 'accessible': application() is not None})
            elif command == 'quit':
                break
            else:
                answer({'error': 'unknown command'})
        except Exception as error:  # noqa: BLE001 - one failed command is reported and the session goes on
            answer({'error': '%s: %s' % (type(error).__name__, str(error)[:300])})
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
    answer({'ended': True, 'exit': process.returncode})
    return 0


process = None

if __name__ == '__main__':
    sys.exit(main())
