#!/usr/bin/env python3
"""hue-wayland-sync: the Hue strip behind the monitor follows the left, top and right edges of the screen.

  sync.py start | stop | toggle    switch the background service on or off (this is what the keyboard shortcut calls)
  sync.py auto on | off            switch on or off starting the sync by itself while a video plays full-screen and the strip is already on
  sync.py watch      what the automatic mode runs in the background: watches for full-screen video and starts and stops the service
  sync.py run        capture and stream in the foreground until stopped (Ctrl-C); the strip then returns to what it showed before
  sync.py walk [s]   light one zone at a time, bottom-left round to bottom-right, to see the zones (no screen capture)
  sync.py status     whether the service runs, and what the bridge reports for the area
  sync.py pair <bridge address>    first-time setup: shows the bridge's certificate for you to confirm, then waits for the bridge's button; stores key, streaming secret and certificate fingerprint
  sync.py trust      show the certificate fingerprint of the configured bridge and pin it after you confirm
"""
import json, os, signal, socket, subprocess, sys, threading, time
import numpy as np
from hue_stream import Bridge, CONFIG_DIR, CREDENTIALS, pair, presented
from zones import channel_points, zone_labels, zone_means, Shaper
from watch import EXTENSION_UUID, watch

CONFIG_FILE = os.path.join(CONFIG_DIR, 'settings.json')
DEFAULTS = {'area': None,          # entertainment area name; null = the first one
            'brightness': 1.0,     # 0-1, limit for the whole strip
            'smoothing': 0.35,     # 0 = follow instantly, 0.9 = very slow
            'saturation': 1.3,     # 1 = as on screen
            'edge_depth': 0.15,    # how far into the screen each zone looks, as a fraction of the screen height, the same on all three sides
            'fps': 30,
            'auto_ignore': []}   # applications that never start the sync by themselves, by the name the watcher's log shows
SERVICE = 'hue-wayland-sync.service'
WATCH_SERVICE = 'hue-wayland-sync-watch.service'   # the automatic mode; enabled = on
WIDTH, HEIGHT = 160, 90    # size of the picture the zones are averaged from
FLOWING_SECONDS = 2.0      # packets sent this recently count as "the stream was alive"
GAP_MEMORY_SECONDS = 20    # a pause in our packets this recently explains an ended stream (the bridge drops it after about ten silent seconds)
FIRST_FRAME_SECONDS = 10   # no captured frame at all after this long means capture never started
POLL_SECONDS = 3           # how often the bridge is asked whether the stream is still ours
STATS_SECONDS = 5          # how often a line goes to the service log


def settings():
    s = dict(DEFAULTS)
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as f: s.update(json.load(f))
    if not 1 <= s['fps'] <= 60: sys.exit(f'{CONFIG_FILE}: fps must be between 1 and 60')
    if not (isinstance(s['auto_ignore'], list) and all(isinstance(a, str) for a in s['auto_ignore'])):
        sys.exit(f'{CONFIG_FILE}: auto_ignore must be a list of application names, for example ["steam_app_1234.desktop"]')
    return s


def clock():
    """Seconds that keep counting while the PC sleeps, so a suspend shows up as a gap."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def ended_by_takeover(status, seconds_since_last_packet, seconds_since_last_gap):
    """The bridge reports the area inactive. Did something else take the strip (a scene button, the Hue app), or did the bridge
    drop the stream because we went silent (suspend, network loss)? Only a take-over while our packets were flowing without a
    recent pause leaves the strip as it is; after a silence the earlier state is restored. (After a suspend the sender resumes
    at once, so "a packet went out just now" is not enough: the pause itself has to be remembered.)"""
    return status != 'active' and seconds_since_last_packet < FLOWING_SECONDS and seconds_since_last_gap > GAP_MEMORY_SECONDS


class Session:
    """Starts streaming on the area and guarantees it is stopped again, and the strip put back, however the block ends."""
    def __init__(self, cfg):
        self.taken_over = False   # set when something else took the strip: it already shows what they asked for
        self.last_packet = clock(); self.last_gap = float('-inf')
        self.bridge = Bridge()
        self.area = self.bridge.area(cfg['area'])
        self.ids = sorted(c['channel_id'] for c in self.area['channels'])

    def _stop_streaming(self):
        try: self.bridge.set_streaming(self.area['id'], False)
        except Exception as e: print(f'could not tell the bridge to stop streaming ({e}); it ends the stream itself after about ten seconds', file=sys.stderr, flush=True)

    def __enter__(self):
        self.before = self.bridge.light_states(self.area)
        self.bridge.set_streaming(self.area['id'], True)
        self.last_packet = clock()
        try:
            time.sleep(0.3)
            self.stream = self.bridge.open_stream(self.area['id'])
        except BaseException:   # also Ctrl-C: the area must not stay started
            self._stop_streaming()
            raise
        return self

    def send(self, colours):
        self.stream.send({ch: tuple(c) for ch, c in zip(self.ids, colours)})
        now = clock()
        if now - self.last_packet > FLOWING_SECONDS: self.last_gap = now
        self.last_packet = now

    def lost(self):
        """True when the bridge no longer streams for us; records whether that was a take-over. Asked while running only."""
        status = self.bridge.area_status(self.area['id'])
        if status == 'active': return False
        now = clock()
        self.taken_over = ended_by_takeover(status, now - self.last_packet, now - self.last_gap)
        return True

    def __exit__(self, *exc):
        # Whether something else took the strip is decided while running (lost()), never here by asking the bridge:
        # closing our own stream makes the area inactive at once, which would look like a take-over and skip the restore.
        try: self.stream.close()
        finally:
            self._stop_streaming()
            if self.taken_over:
                print('stream ended; taken over by something else, strip left as it is', flush=True)
            else:
                print(f'stream ended; restoring {list(self.before.values())}', flush=True)
                time.sleep(0.3)
                self.bridge.restore_lights(self.before)
                print('restore sent', flush=True)


def run(cfg):
    from gi.repository import GLib
    from capture import ScreenCapture
    loop = GLib.MainLoop()

    def finish(why=None):
        """End the run through the normal clean-up. Safe from any thread, and before the loop runs (the request is then queued)."""
        if why: print(why, file=sys.stderr, flush=True)
        GLib.idle_add(loop.quit)

    # Installed before the area is started, so a stop arriving during start-up does not kill the process with the area still active.
    for sig in (signal.SIGINT, signal.SIGTERM): signal.signal(sig, lambda *_: finish())

    with Session(cfg) as s:
        n = len(s.ids)
        labels = zone_labels(channel_points(s.area), WIDTH, HEIGHT, cfg['edge_depth'])
        shaper = Shaper(n, cfg['smoothing'], cfg['saturation'], cfg['brightness'])
        latest = {'means': np.zeros((n, 3)), 'frames': 0, 'frame_mean': None}
        stop = threading.Event()

        def on_frame(frame):   # called on a capture thread
            latest['means'] = zone_means(frame, labels, n)
            latest['frame_mean'] = frame.reshape(-1, 3).mean(axis=0)
            latest['frames'] += 1

        def stop_if_lost():
            if not s.lost(): return False
            finish('the bridge ended the stream' + ('' if s.taken_over else ' after a silence') + '; stopping')
            return True

        def sender():   # a steady beat, independent of capture: the bridge drops the stream after about ten silent seconds, and a still screen sends no new frames
            try:
                while not stop.wait(1 / cfg['fps']): s.send(shaper.step(latest['means']))
            except ConnectionError as e:
                try: lost = stop_if_lost()
                except Exception: lost = False
                if not lost: finish(str(e))

        def still_ours():   # something else took the strip, or the stream died: stop instead of fighting or streaming into nothing
            try:
                if stop_if_lost(): return False
            except Exception as e:   # one bad reply must not end the watching: an exception escaping a timer removes it
                print(f'could not ask the bridge about the area: {e}', file=sys.stderr, flush=True)
            return True

        def first_frame_arrived():
            if latest['frame_mean'] is None: finish(f'no screen picture arrived within {FIRST_FRAME_SECONDS} s; stopping')
            return False

        def stats():   # to the service log: enough to tell "no frames arriving" from "frames arrive but look the same"
            f = latest['frame_mean']
            print(f"{latest['frames'] / STATS_SECONDS:.0f} frames/s captured; picture average rgb {None if f is None else [round(float(x)) for x in f]}; "
                  f"zones {[round(float(x), 2) for x in latest['means'].mean(axis=1)]}", flush=True)
            latest['frames'] = 0
            return True

        cap = ScreenCapture(on_frame, WIDTH, HEIGHT, cfg['fps'], on_error=finish)
        GLib.idle_add(lambda: cap.start() or False)
        GLib.timeout_add_seconds(POLL_SECONDS, still_ours)
        GLib.timeout_add_seconds(STATS_SECONDS, stats)
        GLib.timeout_add_seconds(FIRST_FRAME_SECONDS, first_frame_arrived)
        t = threading.Thread(target=sender, daemon=True); t.start()
        try:
            loop.run()
        finally:
            stop.set(); t.join(1); cap.stop()


def walk(cfg, seconds):
    """Soft fades, `seconds` per zone; nothing switches abruptly."""
    with Session(cfg) as s:
        n = len(s.ids); level = np.zeros((n, 3))
        for k in list(range(n)) + [None]:   # the final None fades the last zone out
            target = np.zeros((n, 3))
            if k is not None: target[k] = (0.6, 0.5, 0.35); print('zone', k + 1, 'of', n, flush=True)
            for _ in range(int(seconds * 30)):
                level += (target - level) * 0.15
                s.send(level)
                time.sleep(1 / 30)


def service_active():
    return subprocess.run(['systemctl', '--user', 'is-active', '--quiet', SERVICE]).returncode == 0


def service(action):
    if action == 'toggle': action = 'stop' if service_active() else 'start'
    subprocess.run(['systemctl', '--user', action, SERVICE], check=True)
    print('sync', 'on' if action == 'start' else 'off')


def automatic():
    return subprocess.run(['systemctl', '--user', 'is-enabled', '--quiet', WATCH_SERVICE]).returncode == 0


def extension_enabled():
    try: return EXTENSION_UUID in subprocess.run(['gnome-extensions', 'list', '--enabled'], capture_output=True, text=True).stdout.split()
    except OSError: return False


def auto(action):
    try: subprocess.run(['systemctl', '--user', 'enable' if action == 'on' else 'disable', '--now', WATCH_SERVICE], check=True)
    except subprocess.CalledProcessError:
        raise FileNotFoundError(f'could not switch the automatic mode {action}: copy contrib/{WATCH_SERVICE} to ~/.config/systemd/user/ and run "systemctl --user daemon-reload" first (README, Setup step 5)')
    print('automatic sync', action)
    if action == 'on' and not extension_enabled():
        print(f'The Shell extension {EXTENSION_UUID} is not enabled, so nothing will be seen as full-screen yet. Install it as the README says (Setup step 5), log out and in, and run: gnome-extensions enable {EXTENSION_UUID}')


def status(cfg):
    a = Bridge().area(cfg['area'])
    print(f"service {'running' if service_active() else 'stopped'}; automatic {'on' if automatic() else 'off'}; area {a['metadata']['name']!r}: {len(a['channels'])} channels, streaming {a['status']}")


BRIDGE_ID_HINT = 'On a genuine bridge the subject\'s CN is the bridge ID: the serial number printed under the bridge, in lower case, with "fffe" inserted in the middle.'
NOT_VERIFIED = 'This certificate is NOT verified against the manufacturer\'s certificate authority, so a matching CN alone proves little: an impostor that knows the ID could present it.'


def show_certificate(host, fp, subject):
    print(f'The device at {host} presents this certificate:\n  subject: {subject}\n  SHA-256: {fp}')


def cmd_pair(host):
    def confirm(fp, subject):
        show_certificate(host, fp, subject)
        print(f'{BRIDGE_ID_HINT}\n{NOT_VERIFIED}\nPair only on a network you trust, with the bridge at the address you gave it.')
        if input('Does the CN match your bridge? Type yes to pair: ').strip() != 'yes': return False
        print('Press the round button on the bridge now (waiting up to a minute)...', flush=True)
        return True
    pair(host, 'hue_wayland_sync#' + socket.gethostname()[:19], confirm)
    print(f'paired; credentials stored in {CREDENTIALS}')


def cmd_trust():
    b = Bridge(); fp, subject = presented(b.host)
    if b.pin and fp == b.pin:
        print('The bridge presents the certificate that is already pinned; nothing to do.')
        return
    show_certificate(b.host, fp, subject)
    if b.pin:
        phrase = 'replace the pin'
        print(f'\nWARNING: this is NOT the pinned certificate ({b.pin}).\n'
              'Unless you replaced or reset the bridge yourself, something else is answering at its address, and pinning it would hand it your key.\n'
              f'The safe course after replacing a bridge is "pair", which issues a new key. To pin this certificate anyway, type: {phrase}')
    else:
        phrase = 'pin unverified'
        print(f'\nWARNING: no certificate is pinned. {NOT_VERIFIED}\n{BRIDGE_ID_HINT}\n'
              'Pinning will send your stored key to this device from then on.\n'
              f'The safe course is "pair", which issues a new key. To pin this certificate anyway, type: {phrase}')
    if input('> ').strip() != phrase: sys.exit('not pinned')
    b.trust(fp)
    print('pinned')


def main(argv):
    cmd, args = (argv[1] if len(argv) > 1 else ''), argv[2:]
    try:
        if cmd in ('start', 'stop', 'toggle'): service(cmd)
        elif cmd == 'pair' and args: cmd_pair(args[0])
        elif cmd == 'trust': cmd_trust()
        elif cmd == 'run': run(settings())
        elif cmd == 'watch': watch(settings(), SERVICE, service_active)
        elif cmd == 'auto':
            if args not in (['on'], ['off']): sys.exit('usage: auto on | off')
            auto(args[0])
        elif cmd == 'status': status(settings())
        elif cmd == 'walk':
            try: seconds = float(args[0]) if args else 1.5
            except ValueError: sys.exit('usage: walk [seconds per zone]')
            walk(settings(), seconds)
        else: sys.exit(__doc__)
    except (ConnectionError, LookupError, PermissionError, TimeoutError, FileNotFoundError) as e:
        # what the bridge, the pairing or a missing credentials file had to say, as one line instead of a traceback
        sys.exit(str(e))


if __name__ == '__main__':
    main(sys.argv)
