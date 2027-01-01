"""Screen capture on Wayland through the desktop's screen-sharing portal (PipeWire), delivered as small RGB frames."""
import os, random, sys, time
import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gio, GLib, Gst
import numpy as np
from hue_stream import CONFIG_DIR, write_private

TOKEN_FILE = os.path.join(CONFIG_DIR, 'screencast-token')
PORTAL = ('org.freedesktop.portal.Desktop', '/org/freedesktop/portal/desktop', 'org.freedesktop.portal.ScreenCast')


def _token():
    return 'hws%d' % random.randrange(1 << 30)


class ScreenCapture:
    """Asks for the monitor once (the permission is remembered in TOKEN_FILE), then calls on_frame(array height x width x 3)
    for every captured frame. Must be driven by a running GLib main loop."""
    def __init__(self, on_frame, width, height, fps, on_error):
        Gst.init(None)
        self.on_frame, self.size, self.fps = on_frame, (width, height), fps; self.on_error = on_error
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender = self.bus.get_unique_name()[1:].replace('.', '_')
        self.pipeline = None; self.session = None; self._closed_sub = None; self._last = 0.0

    def _fail(self, why):
        """Report and hand over to on_error. Never raise from here: an exception in a GLib callback is either swallowed (the
        program would run on, streaming black) or, for SystemExit, ends the process on the spot without any clean-up."""
        print('screen capture failed:', why, file=sys.stderr, flush=True)
        if self.on_error: self.on_error()

    def _guarded(self, step, *args):
        try: step(*args)
        except Exception as e: self._fail(f'{type(e).__name__}: {e}')

    def _request(self, method, args, options, done):
        token = _token()
        path = f'{PORTAL[1]}/request/{self.sender}/{token}'
        sub = []
        def response(_c, _s, _p, _i, _sig, params):
            self.bus.signal_unsubscribe(sub[0]); code, results = params.unpack()
            if code != 0: return self._fail('not granted (the dialog was cancelled or the saved permission was refused)')
            self._guarded(done, results)
        sub.append(self.bus.signal_subscribe(PORTAL[0], 'org.freedesktop.portal.Request', 'Response', path, None, Gio.DBusSignalFlags.NONE, response))
        options = dict(options, handle_token=GLib.Variant('s', token))
        self.bus.call_sync(*PORTAL, method, GLib.Variant.new_tuple(*args, GLib.Variant('a{sv}', options)), None, Gio.DBusCallFlags.NONE, -1, None)

    def start(self):
        self._guarded(self._request, 'CreateSession', [], {'session_handle_token': GLib.Variant('s', _token())}, self._created)

    def _created(self, results):
        self.session = results['session_handle']
        # the user can end the share from the desktop's screen-sharing indicator; frames would then simply stop, so it is reported as a failure
        self._closed_sub = self.bus.signal_subscribe(PORTAL[0], 'org.freedesktop.portal.Session', 'Closed', self.session, None,
                                                     Gio.DBusSignalFlags.NONE, lambda *_: self._fail('the screen share was ended from the desktop'))
        opts = {'types': GLib.Variant('u', 1), 'multiple': GLib.Variant('b', False), 'cursor_mode': GLib.Variant('u', 1), 'persist_mode': GLib.Variant('u', 2)}   # monitors only, no cursor, remember until revoked
        if os.path.exists(TOKEN_FILE): opts['restore_token'] = GLib.Variant('s', open(TOKEN_FILE).read().strip())
        self._request('SelectSources', [GLib.Variant('o', self.session)], opts,
                      lambda _r: self._request('Start', [GLib.Variant('o', self.session), GLib.Variant('s', '')], {}, self._started))

    def _started(self, results):
        if results.get('restore_token'):
            write_private(TOKEN_FILE, results['restore_token'].encode())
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
        bus.connect('message::error', lambda _bus, msg: self._fail(msg.parse_error()[0].message))
        bus.connect('message::eos', lambda *_: self._fail('the capture stream ended'))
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
        if self._closed_sub is not None: self.bus.signal_unsubscribe(self._closed_sub); self._closed_sub = None
        if self.pipeline: self.pipeline.set_state(Gst.State.NULL); self.pipeline = None
