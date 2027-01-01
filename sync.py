#!/usr/bin/env python3
"""hue-wayland-sync: the Hue strip behind the monitor follows the left, top and right edges of the screen.

  sync.py start | stop | toggle    switch the background service on or off (this is what the keyboard shortcut calls)
  sync.py run        capture and stream in the foreground until stopped (Ctrl-C); the strip then returns to what it showed before
  sync.py walk [s]   light one zone at a time, bottom-left round to bottom-right, to see the zones (no screen capture)
  sync.py status     whether the service runs, and what the bridge reports for the area
  sync.py pair <bridge address>    first-time setup: shows the bridge's certificate for you to confirm, then waits for the bridge's button; stores key, streaming secret and certificate fingerprint
  sync.py trust      show the certificate fingerprint of the configured bridge and pin it after you confirm
"""
import json, os, signal, subprocess, sys, threading, time
import numpy as np
from hue_stream import Bridge
from zones import channel_points, zone_labels, zone_means, Shaper

CONFIG_FILE = os.path.expanduser('~/.config/hue-wayland-sync/settings.json')
DEFAULTS = {'area': None,          # entertainment area name; null = the first one
            'brightness': 1.0,     # 0-1, limit for the whole strip
            'smoothing': 0.35,     # 0 = follow instantly, 0.9 = very slow
            'saturation': 1.3,     # 1 = as on screen
            'edge_depth': 0.15,    # how far into the screen each zone looks, as a fraction of the screen height, the same on all three sides
            'fps': 30}

def settings():
    s = dict(DEFAULTS)
    if os.path.exists(CONFIG_FILE): s.update(json.load(open(CONFIG_FILE)))
    return s

class Session:
    """Starts streaming on the area and guarantees it is stopped again."""
    def __init__(self, cfg):
        self.taken_over = False; self.bridge = Bridge(); self.area = self.bridge.area(cfg['area']); self.ids = sorted(c['channel_id'] for c in self.area['channels'])
    def __enter__(self):
        self.before = self.bridge.light_states(self.area)
        self.bridge.set_streaming(self.area['id'], True); time.sleep(0.3)
        try: self.stream = self.bridge.open_stream(self.area['id'])
        except Exception: self.bridge.set_streaming(self.area['id'], False); raise
        return self
    def send(self, colours): self.stream.send({ch: tuple(c) for ch, c in zip(self.ids, colours)})
    def __exit__(self, *exc):
        try: self.stream.close()
        finally:
            taken_over = self.taken_over   # set by run() when a scene button or the Hue app ended the stream: the strip already shows what they asked for.
            # (It must not be judged here by asking the bridge: closing our own stream makes the area inactive at once, which looked like a take-over and skipped the restore.)
            self.bridge.set_streaming(self.area['id'], False)
            print('stream ended;', 'taken over by something else, strip left as it is' if taken_over else f'restoring {list(self.before.values())}', flush=True)
            if not taken_over: time.sleep(0.3); self.bridge.restore_lights(self.before); print('restore sent', flush=True)

def run(cfg):
    from gi.repository import GLib
    from capture import ScreenCapture
    W, H = 160, 90
    with Session(cfg) as s:
        labels, ids = zone_labels(channel_points(s.area), W, H, cfg['edge_depth'])
        shaper = Shaper(len(ids), cfg['smoothing'], cfg['saturation'], cfg['brightness'])
        latest = {'means': np.zeros((len(ids), 3)), 'frames': 0}
        def on_frame(frame): latest['means'] = zone_means(frame, labels, len(ids)); latest['frames'] += 1; latest['frame_mean'] = frame.reshape(-1, 3).mean(axis=0)
        loop = GLib.MainLoop(); cap = ScreenCapture(on_frame, W, H, cfg['fps'], on_error=lambda: loop.quit()); stop = threading.Event()
        def sender():   # a steady beat, independent of capture: the bridge drops the stream after about ten silent seconds, and a still screen sends no new frames
            try:
                while not stop.wait(1 / cfg['fps']): s.send(shaper.step(latest['means']))
            except ConnectionError as e: print(e, file=sys.stderr); GLib.idle_add(loop.quit)
        for sig in (signal.SIGINT, signal.SIGTERM): signal.signal(sig, lambda *_: GLib.idle_add(loop.quit))
        def still_ours():   # something else took the strip (a scene button, the Hue app): yield instead of fighting it
            try:
                if s.bridge.area(cfg['area'])['status'] != 'active': s.taken_over = True; print('the bridge ended the stream; stopping', file=sys.stderr); loop.quit(); return False
            except OSError: pass
            return True
        GLib.timeout_add_seconds(3, still_ours)
        GLib.idle_add(lambda: cap.start() or False)
        t = threading.Thread(target=sender, daemon=True); t.start()
        def stats():   # every 5 s to the service log: enough to tell "no frames arriving" from "frames arrive but look the same"
            f = latest.get('frame_mean'); print(f"{latest['frames'] / 5:.0f} frames/s captured; picture average rgb {None if f is None else [round(float(x)) for x in f]}; zones {[round(float(x), 2) for x in latest['means'].mean(axis=1)]}", flush=True)
            latest['frames'] = 0; return True
        GLib.timeout_add_seconds(5, stats)
        try: loop.run()
        finally: stop.set(); t.join(1); cap.stop()

def walk(cfg):
    with Session(cfg) as s:
        n = len(s.ids); level = np.zeros((n, 3)); seconds = float(sys.argv[2]) if len(sys.argv) > 2 else 1.5   # per zone
        for k in list(range(n)) + [None]:   # soft fades of 1.5 s per zone, nothing switches abruptly
            target = np.zeros((n, 3));
            if k is not None: target[k] = (0.6, 0.5, 0.35); print('zone', k + 1, 'of', n, flush=True)
            for _ in range(int(seconds * 30)): level += (target - level) * 0.15; s.send(level); time.sleep(1 / 30)

SERVICE = 'hue-wayland-sync.service'
def service_active(): return subprocess.run(['systemctl', '--user', 'is-active', '--quiet', SERVICE]).returncode == 0
def service(action):
    if action == 'toggle': action = 'stop' if service_active() else 'start'
    subprocess.run(['systemctl', '--user', action, SERVICE], check=True); print('sync', 'on' if action == 'start' else 'off')

def status(cfg):
    a = Bridge().area(cfg['area']); print(f"service {'running' if service_active() else 'stopped'}; area {a['metadata']['name']!r}: {len(a['channels'])} channels, streaming {a['status']}")

if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else ''
    if cmd in ('start', 'stop', 'toggle'): service(cmd); sys.exit(0)
    if cmd == 'pair':
        if len(sys.argv) < 3: sys.exit('usage: pair <bridge address>')
        import socket; from hue_stream import pair, CREDENTIALS
        def confirm(fp, subject):
            print(f'The device at {sys.argv[2]} presents this certificate:\n  subject: {subject}\n  SHA-256: {fp}\n'
                  'On a genuine bridge the subject\'s CN is the bridge ID: the serial number printed under the bridge, in lower case, with "fffe" inserted in the middle.\n'
                  'This certificate is NOT verified against the manufacturer\'s certificate authority, so a matching CN alone proves little: an impostor that knows the ID could present it.\n'
                  'Pair only on a network you trust, with the bridge at the address you gave it.')
            return input('Does the CN match your bridge? Type yes to pair: ').strip() == 'yes'
        try:
            fp = pair(sys.argv[2], 'hue_wayland_sync#' + socket.gethostname()[:19], lambda f, subj: confirm(f, subj) and (print("Press the round button on the bridge now (waiting up to a minute)...", flush=True) or True))
        except (PermissionError, TimeoutError, ConnectionError) as e: sys.exit(str(e))
        print(f'paired; credentials stored in {CREDENTIALS}'); sys.exit(0)
    if cmd == 'trust':
        b = Bridge(); fp, subject = b.presented()
        if b.pin and fp == b.pin: print('The bridge presents the certificate that is already pinned; nothing to do.'); sys.exit(0)
        print(f'The device at {b.host} presents this certificate:\n  subject: {subject}\n  SHA-256: {fp}')
        if b.pin:
            print(f'\nWARNING: this is NOT the pinned certificate ({b.pin}).\nUnless you replaced or reset the bridge yourself, something else is answering at its address, and pinning it would hand it your key.\n'
                  'The safe course after replacing a bridge is "pair", which issues a new key. To pin this certificate anyway, type: replace the pin')
            ok = input('> ').strip() == 'replace the pin'
        else:
            print('\nWARNING: no certificate is pinned, and this one is NOT verified against the manufacturer\'s certificate authority.\n'
                  'On a genuine bridge the subject\'s CN is the bridge ID (the serial number under the bridge, lower case, with "fffe" inserted in the middle),\n'
                  'but a matching CN alone proves little, and pinning will send your stored key to this device from then on.\n'
                  'The safe course is "pair", which issues a new key. To pin this certificate anyway, type: pin unverified')
            ok = input('> ').strip() == 'pin unverified'
        if not ok: sys.exit('not pinned')
        b.trust(fp); print('pinned'); sys.exit(0)
    if cmd not in ('run', 'walk', 'status'): sys.exit(__doc__)
    {'run': run, 'walk': walk, 'status': status}[cmd](settings())
