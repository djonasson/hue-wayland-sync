import struct, sys, os
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hue_stream import message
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
    labels, ids = zone_labels(channel_points(AREA), 64, 36)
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

def test_own_stop_restores_but_takeover_does_not(monkeypatch):
    import sync
    calls = []
    class FakeStream:
        def close(self): calls.append('close')
    class FakeBridge:
        def area(self, name=None): return {'id': 'A', 'metadata': {'name': 'x'}, 'channels': [], 'status': 'inactive'}   # what the real bridge says once our stream is closed
        def light_states(self, area): return {'L': {'on': {'on': True}}}
        def set_streaming(self, i, on): calls.append(('stream', on))
        def open_stream(self, i): return FakeStream()
        def restore_lights(self, st): calls.append(('restore', st))
    monkeypatch.setattr(sync, 'Bridge', FakeBridge); monkeypatch.setattr(sync.time, 'sleep', lambda s: None)
    with sync.Session({'area': None}): pass
    assert calls[-1] == ('restore', {'L': {'on': {'on': True}}})
    calls.clear()
    with sync.Session({'area': None}) as s: s.taken_over = True
    assert not [c for c in calls if c[0] == 'restore']

def test_band_is_equally_deep_on_all_three_sides():
    labels, _ = zone_labels(channel_points(AREA), 160, 90, 0.10)
    used = labels >= 0
    assert used[45, :].sum() == 18 and used[45, :9].all() and used[45, -9:].all()   # mid-height: 9 points left and 9 right
    assert used[:, 80].sum() == 9 and used[:9, 80].all()                            # mid-width: 9 points from the top, none at the bottom

def test_bridge_certificate_is_pinned(tmp_path):
    import json, pytest, hashlib
    from hue_stream import Bridge
    p = tmp_path / 'c.json'; p.write_text(json.dumps({'bridge': 'h', 'username': 'u', 'clientkey': '00'}))
    with pytest.raises(ConnectionError, match='no certificate fingerprint'): Bridge(str(p))._check_pin(b'certificate one')   # no pin: refused, nothing recorded
    assert 'cert_sha256' not in json.loads(p.read_text())
    Bridge(str(p)).trust(hashlib.sha256(b'certificate one').hexdigest())                    # an explicit confirmation pins it
    assert (p.stat().st_mode & 0o777) == 0o600
    Bridge(str(p))._check_pin(b'certificate one')                                           # the pinned certificate is accepted
    with pytest.raises(ConnectionError, match='different certificate'): Bridge(str(p))._check_pin(b'another certificate')

def test_pairing_needs_confirmation_and_a_stable_certificate(tmp_path, monkeypatch):
    import pytest, hue_stream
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
