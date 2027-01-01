// Why this exists: on Wayland, GNOME does not let other programs ask which window is full-screen, and the Shell's own
// window list refuses ordinary callers. hue-wayland-sync needs exactly one fact to start by itself during full-screen
// video: which application has the focused full-screen window. This publishes that fact on the session bus.
//
// It must never publish more than the application's identifier: no window titles, no list of windows. Every program in
// the session can read what is published here.
//
// All decisions are made in watch.py, which is tested; keep this file to reporting.
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Shell from 'gi://Shell';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const NAME = 'io.hue_wayland_sync.FullscreenState';   // a name of its own, not an object under org.gnome.Shell: the watcher sees from it whether the extension is there
const PATH = '/io/hue_wayland_sync/FullscreenState';
const INTERFACE = `<node><interface name="${NAME}"><property name="FullscreenApp" type="s" access="read"/></interface></node>`;

export default class FullscreenStateExtension extends Extension {
    enable() {
        this._app = '';
        this._window = null;
        this._dbus = Gio.DBusExportedObject.wrapJSObject(INTERFACE, this);
        this._dbus.export(Gio.DBus.session, PATH);
        this._name = Gio.DBus.session.own_name(NAME, Gio.BusNameOwnerFlags.NONE, null, null);
        this._focusId = global.display.connect('notify::focus-window', () => this._follow());
        this._follow();
    }

    disable() {
        global.display.disconnect(this._focusId);
        this._unfollow();
        Gio.DBus.session.unown_name(this._name);
        this._dbus.unexport();
        this._dbus = null;
        this._app = '';
    }

    // The application identifier of the focused window if it is full-screen (for example "google-chrome.desktop"), otherwise "".
    get FullscreenApp() {
        return this._app;
    }

    _unfollow() {
        if (this._window) this._window.disconnect(this._fullscreenId);
        this._window = null;
    }

    _follow() {
        this._unfollow();
        this._window = global.display.focus_window;
        if (this._window) this._fullscreenId = this._window.connect('notify::fullscreen', () => this._update());
        this._update();
    }

    _update() {
        const window = this._window;
        let app = '';
        if (window && window.fullscreen) {
            // A window with no desktop file gets a made-up application whose identifier ("window:37") changes at every
            // launch, useless for the auto_ignore setting: report the window class for those.
            // Never empty for a full-screen window: "" means "nothing is full-screen" to the watcher.
            const known = Shell.WindowTracker.get_default().get_window_app(window);
            app = (known && !known.is_window_backed() ? known.get_id() : window.get_wm_class()) || 'unknown';
        }
        if (app === this._app) return;
        this._app = app;
        this._dbus.emit_property_changed('FullscreenApp', new GLib.Variant('s', app));
    }
}
