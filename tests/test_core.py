import hashlib, json, os, struct, subprocess, sys
import numpy as np
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import capture, hue_stream, sync, watch
from hue_stream import Bridge, message
from sync import ended_by_takeover
from zones import channel_points, zone_labels, zone_means, Shaper

AREA = {'channels': [{'channel_id': i, 'position': {'x': x, 'y': 0.8, 'z': z}} for i, (x, z) in enumerate(
    [(-0.4, -0.4), (-0.4, 0.0), (-0.4, 0.4), (-0.22, 0.4), (0.0, 0.4), (0.22, 0.4), (0.4, 0.4), (0.4, 0.0), (0.4, -0.4)])]}
ID = '01234567-89ab-cdef-0123-456789abcdef'

def test_message_layout():
    m = message(ID, 258, {1: (1.0, 0.5, 0.0), 0: (0.0, 0.0, 0.0)})
    assert m[:9] == b'HueStream' and m[9:11] == b'\x02\x00' and m[11] == 2 and m[14] == 0   # version 2.0, sequence wraps, RGB colour space
    assert m[16:52] == ID.encode() and len(m) == 52 + 2 * 7
    assert m[52] == 0 and m[59] == 1 and struct.unpack('>HHH', m[60:66]) == (65535, 32768, 0)

def test_message_clamps():
    assert struct.unpack('>HHH', message(ID, 0, {0: (2.0, -1.0, 1.0)})[53:59]) == (65535, 0, 65535)

def test_points_follow_bridge_positions():
    p = channel_points(AREA)
    assert p[0] == (0.0, 1.0) and p[2] == (0.0, 0.0) and p[4] == (0.5, 0.0) and p[8] == (1.0, 1.0)

def test_each_zone_reads_its_own_screen_region():
    labels = zone_labels(channel_points(AREA), 64, 36)
    assert set(np.unique(labels)) == set(range(9)) | {-1}
    assert labels[18, 32] == -1 and labels[35, 32] == -1          # screen centre and bottom centre belong to no zone
    frame = np.zeros((36, 64, 3), np.uint8)
    frame[:, :32, 0] = 255; frame[:, 32:, 2] = 255                # left half red, right half blue
    m = zone_means(frame, labels, 9)
    assert m[0, 0] == 1 and m[0, 2] == 0 and m[8, 2] == 1 and m[8, 0] == 0   # bottom-left red, bottom-right blue
    assert 0.3 < m[4, 0] < 0.7 and 0.3 < m[4, 2] < 0.7                         # top centre sees both
    frame[:] = 0; frame[:6, :6] = 255                                            # only the top-left corner lit
    m = zone_means(frame, labels, 9)
    assert m[2].min() > 0.3 and m[0].max() < 0.05 and m[6].max() == 0 and m[8].max() == 0

def test_dark_screen_gives_dark_strip_and_shaper_converges():
    s = Shaper(9, smoothing=0.5, saturation=1.3, brightness=0.8)
    assert s.step(np.zeros((9, 3))).max() == 0
    for _ in range(40): out = s.step(np.tile([1.0, 0.5, 0.5], (9, 1)))
    assert abs(out[0, 0] - 0.8) < 1e-3 and out[0, 1] < out[0, 0] * 0.5 + 0.1 and out.max() <= 0.8 + 1e-9
    first = Shaper(9, smoothing=0.5).step(np.ones((9, 3)))
    assert 0.4 < first[0, 0] < 0.6                                # one step moves halfway: no jump

def test_band_is_equally_deep_on_all_three_sides():
    labels = zone_labels(channel_points(AREA), 160, 90, 0.10)
    used = labels >= 0
    assert used[45, :].sum() == 18 and used[45, :9].all() and used[45, -9:].all()   # mid-height: 9 points left and 9 right
    assert used[:, 80].sum() == 9 and used[:9, 80].all()                            # mid-width: 9 points from the top, none at the bottom

def test_bridge_certificate_is_pinned(tmp_path):
    p = tmp_path / 'c.json'; p.write_text(json.dumps({'bridge': 'h', 'username': 'u', 'clientkey': '00'}))
    with pytest.raises(ConnectionError, match='no certificate fingerprint'): Bridge(str(p))._check_pin(b'certificate one')   # no pin: refused, nothing recorded
    assert 'cert_sha256' not in json.loads(p.read_text())
    Bridge(str(p)).trust(hashlib.sha256(b'certificate one').hexdigest())                    # an explicit confirmation pins it
    assert (p.stat().st_mode & 0o777) == 0o600
    Bridge(str(p))._check_pin(b'certificate one')                                           # the pinned certificate is accepted
    with pytest.raises(ConnectionError, match='different certificate'): Bridge(str(p))._check_pin(b'another certificate')

def test_pairing_needs_confirmation_and_a_stable_certificate(tmp_path, monkeypatch):
    p = str(tmp_path / 'c.json'); sent = []
    class FakeConn:
        cert = b'genuine'
        def __init__(self, *a, **k): pass
        def connect(self): self.sock = type('S', (), {'getpeercert': lambda _s, binary_form: FakeConn.cert})()
        def request(self, *a, **k): sent.append(a)
        def getresponse(self): return type('R', (), {'read': lambda _s: b'[{"success": {"username": "u", "clientkey": "00"}}]'})()
        def close(self): pass
    monkeypatch.setattr(hue_stream.http.client, 'HTTPSConnection', FakeConn)
    monkeypatch.setattr(hue_stream, 'presented', lambda host: (hue_stream.hashlib.sha256(b'genuine').hexdigest(), 'CN=id'))
    with pytest.raises(PermissionError): hue_stream.pair('h', 'n', lambda fp, subj: False, path=p)
    assert not sent and not os.path.exists(p)                                 # declined: nothing requested, nothing stored
    FakeConn.cert = b'impostor'
    with pytest.raises(ConnectionError): hue_stream.pair('h', 'n', lambda fp, subj: True, path=p)
    assert not sent and not os.path.exists(p)                                 # certificate changed after confirmation: stopped before the request
    FakeConn.cert = b'genuine'
    fp = hue_stream.pair('h', 'n', lambda fp, subj: True, path=p)
    assert hue_stream.Bridge(p).pin == fp and (os.stat(p).st_mode & 0o777) == 0o600


class FakeStream:
    def send(self, colours): pass
    def close(self): pass


class FakeBridge:
    """Records what the program asks of the bridge; `fail` names calls that raise."""
    def __init__(self, fail=()): self.calls, self.fail, self.restored = [], set(fail), None
    def area(self, name=None): return {'id': 'a', 'channels': [{'channel_id': 0}], 'light_services': []}
    def area_status(self, area_id): return 'inactive'   # what the real bridge says once our stream is closed
    def light_states(self, area): return {'light': {'on': {'on': True}}}
    def set_streaming(self, area_id, on):
        action = 'start' if on else 'stop'
        self.calls.append(action)
        if action in self.fail: raise ConnectionError('bridge answered 503')
    def open_stream(self, area_id):
        if 'open' in self.fail: raise ConnectionError('no handshake')
        return FakeStream()
    def restore_lights(self, states): self.calls.append('restore'); self.restored = states


def session_with(monkeypatch, bridge):
    monkeypatch.setattr(sync, 'Bridge', lambda: bridge); monkeypatch.setattr(sync.time, 'sleep', lambda s: None)
    return sync.Session({'area': None})


def test_own_stop_restores_but_takeover_does_not(monkeypatch):
    b = FakeBridge()
    with session_with(monkeypatch, b): pass
    assert b.calls[-1] == 'restore' and b.restored == b.light_states(None)
    b = FakeBridge()
    with session_with(monkeypatch, b) as s: s.taken_over = True
    assert 'restore' not in b.calls


def test_strip_is_restored_even_if_the_stop_call_fails(monkeypatch):
    b = FakeBridge(fail={'stop'})
    with session_with(monkeypatch, b): pass
    assert b.calls == ['start', 'stop', 'restore']


def test_area_is_stopped_when_the_stream_cannot_be_opened(monkeypatch):
    b = FakeBridge(fail={'open'})
    with pytest.raises(ConnectionError, match='no handshake'):
        with session_with(monkeypatch, b): pass
    assert b.calls == ['start', 'stop']                       # stopped again, and the real error is the one reported
    b = FakeBridge(fail={'open', 'stop'})
    with pytest.raises(ConnectionError, match='no handshake'):   # a failing stop must not hide it either
        with session_with(monkeypatch, b): pass


def test_takeover_is_told_apart_from_a_dropped_stream():
    assert not ended_by_takeover('active', 0.03, 1e9)        # still streaming
    assert ended_by_takeover('inactive', 0.03, 1e9)          # packets flowing, no pause: something else took the strip
    assert not ended_by_takeover('inactive', 40.0, 1e9)      # we had gone silent: the bridge dropped us, so restore
    assert not ended_by_takeover('inactive', 0.03, 2.5)      # sending again right after a suspend: still a drop, not a take-over


def test_a_pause_in_our_packets_is_remembered(monkeypatch):
    now = [100.0]; monkeypatch.setattr(sync, 'clock', lambda: now[0])
    s = session_with(monkeypatch, FakeBridge()); s.stream = FakeStream()
    s.send([(0, 0, 0)]); assert s.last_gap == float('-inf')
    now[0] += 60; s.send([(0, 0, 0)])                        # as after a suspend
    assert s.last_gap == now[0] and s.last_packet == now[0]


def test_capture_failures_are_reported_not_raised():
    failed = []
    c = capture.ScreenCapture.__new__(capture.ScreenCapture); c.on_error = lambda: failed.append(1)
    def broken(): raise RuntimeError('portal missing')
    c._guarded(broken)                                       # must not raise: in a GLib callback that would hang or kill the program
    assert failed == [1]


def test_stream_setup_failure_frees_everything(monkeypatch):
    closed = []
    monkeypatch.setattr(hue_stream.Stream, 'close', lambda self: closed.append(1))
    with pytest.raises(OSError): hue_stream.Stream('name.invalid', b'id', b'k', 'a')   # a name that does not resolve
    assert closed == [1]


class FakeService:
    """Stands in for systemd and the bridge: everything Auto asks and does."""
    def __init__(self, lit=True): self.active = False; self.run = 0; self.lit = lit; self.stops = 0; self.log = []; self.start_fails = False; self.dies = False
    def running(self): return self.active
    def invocation(self): return f'run{self.run}' if self.active else ''
    def strip_on(self):
        if isinstance(self.lit, Exception): raise self.lit
        return self.lit
    def start(self):
        if self.start_fails: raise subprocess.CalledProcessError(5, 'systemctl')
        self.run += 1; self.active = not self.dies
    def stop(self): self.active = False; self.stops += 1


def auto(svc, ignore=()):
    return watch.Auto(ignore, svc.running, svc.invocation, svc.strip_on, svc.start, svc.stop, svc.log.append)


def playing(a, app='chrome.desktop'): a.update(app=app); a.update(inhibited=True)


def test_auto_starts_only_when_full_screen_inhibited_and_lit():
    svc = FakeService(); a = auto(svc)
    a.update(app='chrome.desktop'); assert not svc.active      # full-screen, nothing playing
    a.update(inhibited=True); assert svc.active
    svc = FakeService(); a = auto(svc)
    a.update(inhibited=True); assert not svc.active            # playing in a window
    svc = FakeService(lit=False); playing(auto(svc)); assert not svc.active   # strip off stays off


def test_auto_stops_at_once_what_it_started():
    svc = FakeService(); a = auto(svc); playing(a)
    a.update(inhibited=False); assert not svc.active and svc.stops == 1
    playing(a); a.update(app=''); assert not svc.active and svc.stops == 2   # leaving full-screen while playing


def test_auto_never_stops_a_sync_started_by_hand():
    svc = FakeService(); a = auto(svc)
    svc.start(); playing(a); assert svc.run == 1               # already running: not started again
    a.update(inhibited=False); assert svc.active and svc.stops == 0
    svc = FakeService(); a = auto(svc); playing(a)
    svc.active = False; svc.start()                            # stopped and started again by hand during the video
    a.update(inhibited=False); assert svc.active and svc.stops == 0


def test_a_manual_stop_holds_until_full_screen_ends():
    svc = FakeService(); a = auto(svc); playing(a)
    svc.active = False                                         # the shortcut
    a.update(inhibited=False); a.update(inhibited=True); assert not svc.active   # pause and play: stays off
    a.update(app=''); a.update(app='chrome.desktop'); assert svc.active          # left full-screen and came back


def test_auto_holds_after_a_sync_that_died_at_once():
    svc = FakeService(); svc.dies = True; a = auto(svc); playing(a)
    a.update(inhibited=False); assert svc.stops == 0
    svc.dies = False; a.update(inhibited=True); assert not svc.active


def test_auto_ignores_listed_applications():
    svc = FakeService(); playing(auto(svc, ignore=['game.desktop']), app='game.desktop'); assert not svc.active


def test_auto_survives_a_bridge_error_and_tries_again():
    svc = FakeService(lit=ConnectionError('bridge unreachable')); a = auto(svc); playing(a)
    assert not svc.active and any('bridge unreachable' in line for line in svc.log)
    svc.lit = True; a.update(inhibited=False); a.update(inhibited=True); assert svc.active


def test_auto_survives_a_failing_start():
    svc = FakeService(); svc.start_fails = True; a = auto(svc); playing(a)
    assert not svc.active and svc.log
    svc.start_fails = False; a.update(inhibited=False); a.update(inhibited=True); assert svc.active


def test_strip_counts_as_on_if_any_light_is_on():
    class B:
        def __init__(self, *on): self.on = on
        def area(self, name): return {'name': name}
        def light_states(self, area): return {i: {'on': {'on': o}} for i, o in enumerate(self.on)}
    assert watch.strip_on(None, B(False, True)) and not watch.strip_on(None, B(False, False)) and not watch.strip_on(None, B())


def test_no_extension_reads_as_nothing_full_screen():
    class Proxy:
        def __init__(self, owner, value): self.owner, self.value = owner, value
        def get_name_owner(self): return self.owner
        def get_cached_property(self, name): return self.value
    class Value:
        def unpack(self): return 'chrome.desktop'
    assert watch.fullscreen_app(Proxy(':1.5', Value())) == 'chrome.desktop'
    assert watch.fullscreen_app(Proxy(None, Value())) == ''      # extension gone, stale cache
    assert watch.fullscreen_app(Proxy(':1.5', None)) == ''       # present, property not loaded yet


def test_auto_ignore_must_be_a_list_of_strings(tmp_path, monkeypatch):
    f = tmp_path / 'settings.json'; monkeypatch.setattr(sync, 'CONFIG_FILE', str(f))
    f.write_text('{"auto_ignore": ["game.desktop"]}'); assert sync.settings()['auto_ignore'] == ['game.desktop']
    f.write_text('{"auto_ignore": "game.desktop"}')
    with pytest.raises(SystemExit, match='auto_ignore'): sync.settings()
    f.write_text('{}'); assert sync.settings()['auto_ignore'] == []


def test_leaving_full_screen_after_a_manual_stop_frees_the_next_video():
    svc = FakeService(); a = auto(svc); playing(a)
    svc.active = False                                         # the shortcut, then straight out of full-screen while still playing
    a.update(app=''); a.update(app='chrome.desktop'); assert svc.active


def test_a_failing_systemctl_says_what_to_do(monkeypatch):
    def fail(*a, **k): raise subprocess.CalledProcessError(5, 'systemctl')
    monkeypatch.setattr(subprocess, 'run', fail)
    with pytest.raises(FileNotFoundError, match='Setup'): watch.systemctl('start', 'hue-wayland-sync.service')
