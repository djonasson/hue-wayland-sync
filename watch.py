"""The automatic mode: start the sync while a video plays full-screen and the strip is already on, stop it when the video does.

Two signals from the desktop are combined. A small GNOME Shell extension says which application has the focused full-screen
window (GNOME does not let other programs ask), and the session manager says whether something is keeping the screen awake,
which browsers and video players do exactly while a video is playing. (The browser's media player interface was tried first:
Chrome left it at "Stopped" throughout.) The watcher asks the bridge one read-only question and otherwise only starts and
stops the sync service; it never captures the screen or opens the stream itself."""
import signal, subprocess
from hue_stream import Bridge

EXTENSION_UUID = 'fullscreen-state@hue-wayland-sync'
EXTENSION_BUS = EXTENSION_IFACE = 'io.hue_wayland_sync.FullscreenState'
EXTENSION_PATH = '/io/hue_wayland_sync/FullscreenState'
IDLE = 8                 # the session manager's flag for "keep the screen awake"
DBUS_TIMEOUT_MS = 2000   # for the one question asked of the session manager


class Auto:
    """The rule, with everything outside it passed in. Acts only when "a video is playing full-screen" changes, so the keyboard
    shortcut always wins: a sync the user stopped is not started again, and a sync the user started is never stopped."""
    def __init__(self, ignore, running, invocation, strip_on, start, stop, log=print):
        self.ignore, self.running, self.invocation, self.strip_on, self.start, self.stop, self.log = ignore, running, invocation, strip_on, start, stop, log
        self.app = ''; self.inhibited = False; self.wanted = False
        self.ours = None    # systemd's ID of the run we started; '' is a run that was already gone when we looked
        self.hold = False   # our run ended some other way (shortcut, take-over, failure): hands off until full-screen ends

    def update(self, app=None, inhibited=None):
        """Called with whichever input changed: the application that is full-screen ('' for none), or whether the screen is kept awake."""
        app_changed = app is not None and app != self.app
        if app is not None: self.app = app
        if inhibited is not None: self.inhibited = inhibited
        was, self.wanted = self.wanted, bool(self.app) and self.app not in self.ignore and self.inhibited
        # Leaving full-screen (or another window taking the focus) ends the hold; a hold set by that same change ends with the next one.
        if was and not self.wanted: self._guarded(self._fall)
        if app_changed: self.hold = False
        if self.wanted and not was: self._guarded(self._rise)

    def _guarded(self, step):
        # update() runs in a GLib callback, where an exception would be swallowed and the watching would silently stop
        try: step()
        except Exception as e: self.log(f'automatic sync: {e}; nothing done until the video next starts or stops')

    def _rise(self):
        if self.hold:
            self.log(f'{self.app} is playing full-screen again; not started, because the sync was stopped during this full-screen session')
            return
        if self.running():
            self.log(f'{self.app} is playing full-screen; the sync is already running, left alone')
            return
        if not self.strip_on():
            self.log(f'{self.app} is playing full-screen; the strip is off, not started')
            return
        self.start()
        self.ours = self.invocation()
        self.log(f'{self.app} is playing full-screen and the strip is on; sync started')

    def _fall(self):
        ours, self.ours = self.ours, None
        if ours is None:
            return
        if self.running() and self.invocation() == ours:
            self.stop()
            self.log('the video stopped or left full-screen; sync stopped')
        else:
            self.hold = True
            self.log('the sync this started has already ended; not starting again until the window leaves full-screen')


def strip_on(area_name, bridge=None):
    """Whether any light of the entertainment area is on. A new Bridge each time, so a re-pairing is picked up without a restart."""
    b = bridge or Bridge()
    return any(st['on']['on'] for st in b.light_states(b.area(area_name)).values())


def invocation(unit):
    """systemd's ID of the unit's current run, '' when it is not running: tells the run we started from one started by hand since."""
    return subprocess.run(['systemctl', '--user', 'show', '-p', 'InvocationID', '--value', unit], capture_output=True, text=True, check=True).stdout.strip()


def systemctl(action, unit):
    try: subprocess.run(['systemctl', '--user', action, unit], check=True)
    except subprocess.CalledProcessError:
        raise FileNotFoundError(f'"systemctl --user {action} {unit}" failed; if the service is not installed, copy it as the README says (Setup step 3)')


def fullscreen_app(proxy):
    """The extension's answer, '' when nothing is full-screen or the extension is not there (the cached value may then be stale)."""
    if not proxy.get_name_owner():
        return ''
    value = proxy.get_cached_property('FullscreenApp')
    return '' if value is None else value.unpack()


def watch(cfg, unit, running):
    """Runs until stopped. Ending the watcher does not stop a running sync."""
    from gi.repository import Gio, GLib
    loop = GLib.MainLoop()
    for sig in (signal.SIGINT, signal.SIGTERM): signal.signal(sig, lambda *_: GLib.idle_add(loop.quit))

    def log(text): print(text, flush=True)
    auto = Auto(cfg['auto_ignore'], running, lambda: invocation(unit), lambda: strip_on(cfg['area']), lambda: systemctl('start', unit), lambda: systemctl('stop', unit), log)

    try:
        extension = Gio.DBusProxy.new_for_bus_sync(Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_AUTO_START, None, EXTENSION_BUS, EXTENSION_PATH, EXTENSION_IFACE, None)
        session = Gio.DBusProxy.new_for_bus_sync(Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES, None, 'org.gnome.SessionManager', '/org/gnome/SessionManager', 'org.gnome.SessionManager', None)
    except GLib.Error as e:
        raise ConnectionError(f'could not reach the desktop session ({e.message}); the automatic mode needs a running GNOME session')

    def inhibited():
        try:
            return session.call_sync('IsInhibited', GLib.Variant('(u)', (IDLE,)), Gio.DBusCallFlags.NONE, DBUS_TIMEOUT_MS, None).unpack()[0]
        except GLib.Error as e:
            log(f'could not ask the session manager whether the screen is kept awake ({e.message}); read as no')
            return False

    def guarded(step):   # nothing may raise out of a GLib callback: it would be swallowed and the watching would go on blind
        try: step()
        except Exception as e: log(f'automatic sync: {e}')

    def extension_present():
        if extension.get_name_owner(): return True
        log(f'the Shell extension is not running, so nothing can be seen as full-screen: run "gnome-extensions enable {EXTENSION_UUID}", and log out and in if it was only just installed (while the screen is locked this is normal: GNOME switches extensions off)')
        return False

    def on_extension(*_): guarded(lambda: auto.update(app=fullscreen_app(extension)))
    def on_owner(*_): extension_present(); on_extension()
    def on_session(_proxy, _sender, name, _parameters):
        if name in ('InhibitorAdded', 'InhibitorRemoved'): guarded(lambda: auto.update(inhibited=inhibited()))

    extension.connect('g-properties-changed', on_extension)
    extension.connect('notify::g-name-owner', on_owner)
    session.connect('g-signal', on_session)
    if extension_present(): log('watching for full-screen video')
    auto.update(app=fullscreen_app(extension), inhibited=inhibited())   # a video already playing is picked up
    loop.run()
