"""Screen capture on Wayland through the desktop's screen-sharing portal (PipeWire), delivered as small RGB frames."""
import os, random, time
import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gio, GLib, Gst
import numpy as np

TOKEN_FILE = os.path.expanduser('~/.config/hue-wayland-sync/screencast-token')
PORTAL = ('org.freedesktop.portal.Desktop', '/org/freedesktop/portal/desktop', 'org.freedesktop.portal.ScreenCast')


class ScreenCapture:
    """Asks for the monitor once (the permission is remembered in TOKEN_FILE), then calls on_frame(array height x width x 3)
    for every captured frame. Must be driven by a running GLib main loop."""
    def __init__(self, on_frame, width=160, height=90, fps=30, on_error=None):
        Gst.init(None)
        self.on_frame, self.size, self.fps = on_frame, (width, height), fps; self.on_error = on_error
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace('.', '_')
        self.pipeline = None; self._last = 0.0

    def _request(self, method, args, options, done):
        token = 'hws%d' % random.randrange(1 << 30)
        path = f'/org/freedesktop/portal/desktop/request/{self.sender}/{token}'
        sub = []
        def response(_c, _s, _p, _i, _sig, params):
            self.bus.signal_unsubscribe(sub[0]); code, results = params.unpack()
            if code != 0: raise SystemExit('screen capture was not granted (the dialog was cancelled or the saved permission was refused)')
            done(results)
        sub.append(self.bus.signal_subscribe('org.freedesktop.portal.Desktop', 'org.freedesktop.portal.Request', 'Response', path, None, Gio.DBusSignalFlags.NONE, response))
        options = dict(options, handle_token=GLib.Variant('s', token))
        self.bus.call_sync(*PORTAL, method, GLib.Variant.new_tuple(*args, GLib.Variant('a{sv}', options)), None, Gio.DBusCallFlags.NONE, -1, None)

    def start(self):
        st = 'hws%d' % random.randrange(1 << 30)
        self._request('CreateSession', [], {'session_handle_token': GLib.Variant('s', st)}, self._created)

    def _created(self, results):
        self.session = results['session_handle']
        opts = {'types': GLib.Variant('u', 1), 'multiple': GLib.Variant('b', False), 'cursor_mode': GLib.Variant('u', 1), 'persist_mode': GLib.Variant('u', 2)}   # monitors only, no cursor, remember until revoked
        if os.path.exists(TOKEN_FILE): opts['restore_token'] = GLib.Variant('s', open(TOKEN_FILE).read().strip())
        self._request('SelectSources', [GLib.Variant('o', self.session)], opts,
                      lambda _r: self._request('Start', [GLib.Variant('o', self.session), GLib.Variant('s', '')], {}, self._started))

    def _started(self, results):
        if results.get('restore_token'):
            fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, results['restore_token'].encode()); os.close(fd)
        node = results['streams'][0][0]
        reply, fds = self.bus.call_with_unix_fd_list_sync(*PORTAL, 'OpenPipeWireRemote', GLib.Variant('(oa{sv})', (self.session, {})), None, Gio.DBusCallFlags.NONE, -1, None, None)
        pw_fd = fds.get(reply.unpack()[0])
        w, h = self.size
        # Frames are taken as graphics memory (DMABuf) and shrunk on the graphics card. That matters beyond speed: GNOME only keeps
        # delivering frames of a full-screen video (which it passes straight to the monitor) to captures that use graphics memory;
        # with ordinary memory frames the capture froze on one picture for the whole film (seen 2026-12-31).
        self.pipeline = Gst.parse_launch(
            f'pipewiresrc fd={pw_fd} path={node} do-timestamp=true keepalive-time=1000 ! video/x-raw(memory:DMABuf) ! glupload ! glcolorconvert '
            f'! glcolorscale ! video/x-raw(memory:GLMemory),width={w * 4},height={h * 4} ! gldownload '
            f'! videoscale method=bilinear ! video/x-raw,width={w},height={h} ! videoconvert ! video/x-raw,format=RGB ! appsink name=sink emit-signals=true max-buffers=1 drop=true sync=false')
        bus = self.pipeline.get_bus(); bus.add_signal_watch()
        def failed(_bus, msg):
            import sys; print('screen capture failed:', msg.parse_error()[0].message, file=sys.stderr, flush=True)
            if self.on_error: self.on_error()
        bus.connect('message::error', failed)
        self.pipeline.get_by_name('sink').connect('new-sample', self._sample)
        self.pipeline.set_state(Gst.State.PLAYING)

    def _sample(self, sink):
        buf = sink.emit('pull-sample').get_buffer(); w, h = self.size
        now = time.monotonic()   # the screen may deliver 60 frames a second or more; surplus ones are skipped here
        if now - self._last < 0.9 / self.fps: return Gst.FlowReturn.OK
        self._last = now
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                stride = len(info.data) // h   # rows are padded to a multiple of four bytes
                self.on_frame(np.frombuffer(info.data, np.uint8).reshape(h, stride)[:, :w * 3].reshape(h, w, 3))
            finally: buf.unmap(info)
        return Gst.FlowReturn.OK

    def stop(self):
        if self.pipeline: self.pipeline.set_state(Gst.State.NULL); self.pipeline = None
