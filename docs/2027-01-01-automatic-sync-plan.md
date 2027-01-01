# Automatic sync during full-screen video: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When a video plays full-screen and the strip is already on, the sync starts by itself and stops the moment the video pauses, ends or leaves full-screen; switchable with `sync.py auto on | off`.

**Architecture:** A small GNOME Shell extension publishes on D-Bus which application has the focused full-screen window. A watcher process (`sync.py watch`, its own systemd user unit) combines that with the session manager's idle inhibitors, asks the bridge whether the strip is on, and starts or stops the existing `hue-wayland-sync.service`. All decisions sit in one class with no D-Bus, systemd or bridge code, which the tests exercise.

**Tech stack:** Python 3 with PyGObject (Gio, GLib), `systemctl --user`, GNOME Shell 50 extension in JavaScript (ES modules).

**Spec:** `docs/2027-01-01-automatic-sync-design.md`. Read it with this plan.

## Global constraints

- No new dependencies: Python 3 with numpy and PyGObject, GStreamer, OpenSSL 3, and what GNOME ships.
- **No commits.** Leave finished work in the working tree and say it is uncommitted. (Repository rule; this replaces the usual commit step in every task.)
- Ask Daniel before anything that drives the real strip: `sync.py run | walk | start | toggle`, and from this plan `sync.py watch` and `sync.py auto on`.
- Never read or copy anything from `~/.config/hue-wayland-sync/` into the repository, tests or logs. No test touches the bridge, D-Bus, systemd or the config directory.
- Nothing raises out of a GLib callback. Expected failures elsewhere are raised as `ConnectionError`, `LookupError`, `PermissionError`, `TimeoutError` or `FileNotFoundError` with a message for the user; no `sys.exit` deep in the code.
- `gi` is imported inside the function that needs it, never at module level in `sync.py` or `watch.py`.
- The bridge is reached only through `hue_stream.Bridge`. No second way to connect.
- Code style as in the repository: compact, one-line `if` and `try` bodies, long lines unwrapped, a `return` or `raise` on its own line, intervals and limits as named constants at the top of the module, comments say why. User-facing text in plain British English, saying what to do next.
- Exact names: bus name and interface `io.hue_wayland_sync.FullscreenState`, object path `/io/hue_wayland_sync/FullscreenState`, property `FullscreenApp` (string), extension UUID `fullscreen-state@hue-wayland-sync`, unit `hue-wayland-sync-watch.service`, setting `auto_ignore`.
- Idle inhibitors are flag 8 of `org.gnome.SessionManager`.
- The extension publishes the application identifier only, never a window title.

## Review focus

Conditions the spec implies that a user is likely to meet. Each has a test in the task named.

1. **The service dies right after the watcher starts it** (capture refused, driver updated without a restart): no stop is sent later, and it is not started again until full-screen ends. Task 2, `test_auto_holds_after_a_sync_that_died_at_once`.
2. **The unit is not installed or `systemctl` fails:** one log line, no exception, and the next video still works. Task 2, `test_auto_survives_a_failing_start`.
3. **The bridge cannot be reached when the video starts:** no start, one log line, and the next play tries again. Task 2, `test_auto_survives_a_bridge_error_and_tries_again`.
4. **The extension is absent, disabled, or the Shell restarts:** treated as "nothing is full-screen", so a sync the watcher started is stopped and nothing crashes. Task 3, `test_no_extension_reads_as_nothing_full_screen`.
5. **`auto_ignore` is written as a single string instead of a list:** refused with a message naming the file and the key, instead of silently matching substrings. Task 3, `test_auto_ignore_must_be_a_list_of_strings`.

## Files

- Create `watch.py`: the rule (`Auto`), the three things it asks of the outside (`strip_on`, `invocation`, `fullscreen_app`) and the GLib wiring (`watch`). Imports `hue_stream` only.
- Modify `sync.py`: commands `watch` and `auto on | off`, the `status` line, the `auto_ignore` setting, the usage text.
- Create `contrib/hue-wayland-sync-watch.service`.
- Create `contrib/gnome-extension/fullscreen-state@hue-wayland-sync/metadata.json` and `extension.js`.
- Modify `tests/test_core.py`, `README.md`, `CLAUDE.md`.

---

### Task 1: Measure the stop before building (needs Daniel)

The design gates the build on this. Nothing in the repository changes.

- [ ] **Step 1: Time the inhibitor's release.** In the scratchpad, write a throw-away script that polls `org.gnome.SessionManager.IsInhibited(8)` every 0.05 s through Gio and runs `canberra-gtk-play -i bell` the moment it goes from true to false. Ask Daniel to play a video full-screen and pause it three times, and to say whether the bell comes with the pause or noticeably after it.
- [ ] **Step 2: Time the existing stop path.** Ask Daniel first (this drives the real strip). Then: `python3 sync.py start`, wait five seconds, `time systemctl --user stop hue-wayland-sync.service`. Repeat three times and note the wall-clock times.
- [ ] **Step 3: Decide.** Pass: the bell comes with the pause as far as Daniel can tell, and the stop takes under one second. On a pass, go on to Task 2. Otherwise stop and give Daniel the numbers; do not build further.

### Task 2: The rule

**Files:**
- Create: `watch.py`
- Test: `tests/test_core.py`

**Interfaces:**
- Produces: `watch.Auto(ignore, running, invocation, strip_on, start, stop, log=print)` where `ignore` is a collection of application identifiers, `running() -> bool`, `invocation() -> str` (empty when the service is not running), `strip_on() -> bool` (may raise), `start()` and `stop()` (may raise), `log(str)`. One method: `update(app=None, inhibited=None)`, called with whichever input changed; `app` is the extension's `FullscreenApp` value, `''` for none.

- [ ] **Step 1: Write the failing tests.** Add `import subprocess` and `import watch` to the imports of `tests/test_core.py`, and at the end:

```python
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
```

- [ ] **Step 2: Run them and see them fail.** `python3 -m pytest tests -k auto -q`. Expected: collection error, `No module named 'watch'`.

- [ ] **Step 3: Implement `Auto` in `watch.py`.** Module docstring says what the watcher is for. State: the two inputs, `wanted`, the remembered invocation (`None` when none; an empty string is a remembered run that is gone), and `hold`. `update` must do these in this order, because the hold clears on an application change but a falling edge caused by that same change may set it:

```python
was, self.wanted = self.wanted, bool(self.app) and self.app not in self.ignore and self.inhibited
if was and not self.wanted: self._fall()
if app_changed: self.hold = False
if self.wanted and not was: self._rise()
```

`_rise` and `_fall` follow "The rule" in the spec. Each is wrapped so that any `Exception` becomes one `log` line and nothing else; after a failed start nothing is remembered. Log one line per decision, with the application identifier in the "started" and "not started" lines.

- [ ] **Step 4: Run all tests.** `python3 -m pytest tests -q`. Expected: all pass (15 existing plus 8 new).

### Task 3: Wiring, commands and the unit

**Files:**
- Modify: `watch.py`, `sync.py`
- Create: `contrib/hue-wayland-sync-watch.service`
- Test: `tests/test_core.py`

**Interfaces:**
- Consumes: `watch.Auto` from Task 2; `Bridge().area(name)` and `Bridge().light_states(area)` (a dict of light id to `{'on': {'on': bool}, ...}`); `sync.service_active()`, `sync.SERVICE`.
- Produces in `watch.py`: `strip_on(area_name, bridge=None) -> bool`, `invocation(unit) -> str`, `fullscreen_app(proxy) -> str`, `watch(cfg, unit, running)`; constants `EXTENSION_BUS = EXTENSION_IFACE = 'io.hue_wayland_sync.FullscreenState'`, `EXTENSION_PATH = '/io/hue_wayland_sync/FullscreenState'`, `IDLE = 8`.
- Produces in `sync.py`: `WATCH_SERVICE = 'hue-wayland-sync-watch.service'`, `EXTENSION_UUID = 'fullscreen-state@hue-wayland-sync'`, `DEFAULTS['auto_ignore'] = []`, commands `watch` and `auto on | off`.

- [ ] **Step 1: Write the failing tests.**

```python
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
```

- [ ] **Step 2: Run them and see them fail.** `python3 -m pytest tests -k "strip_counts or no_extension or auto_ignore" -q`. Expected: three failures (`AttributeError` on `watch.strip_on` and `watch.fullscreen_app`, `KeyError: 'auto_ignore'`).

- [ ] **Step 3: Implement the three helpers in `watch.py`.** `strip_on` creates `Bridge()` when none is given, so a re-pairing is picked up without restarting the watcher. `invocation(unit)` returns the stripped output of `systemctl --user show -p InvocationID --value <unit>`.

- [ ] **Step 4: Implement `watch(cfg, unit, running)` in `watch.py`.** `gi` imported inside. One GLib main loop with:
  - a `Gio.DBusProxy` on the session bus for the extension (flag `DO_NOT_AUTO_START`); on `g-properties-changed` and `notify::g-name-owner` call `auto.update(app=fullscreen_app(proxy))`;
  - a `Gio.DBusProxy` for `org.gnome.SessionManager` at `/org/gnome/SessionManager`; on its `g-signal` for `InhibitorAdded` and `InhibitorRemoved`, call `IsInhibited(IDLE)` and pass the result to `auto.update(inhibited=...)`; a failed call is logged and read as "not inhibited";
  - `Auto(cfg['auto_ignore'], running, lambda: invocation(unit), lambda: strip_on(cfg['area']), start, stop)` where `start` and `stop` run `systemctl --user start|stop <unit>` with `check=True`;
  - both inputs read once before the loop runs, so a video already playing is picked up;
  - if the extension's name has no owner at start, one log line: enable the extension `fullscreen-state@hue-wayland-sync`, and log out and in if it was just installed;
  - SIGINT and SIGTERM through `GLib.unix_signal_add` quit the loop. Ending the watcher does not stop a running sync.
  Every callback body is guarded so nothing raises into GLib. All output with `flush=True`.

- [ ] **Step 5: Extend `sync.py`.**
  - `settings()`: after the `fps` check, exit with `f'{CONFIG_FILE}: auto_ignore must be a list of application names, for example ["steam_app_1234.desktop"]'` unless it is a list of strings.
  - `main`: `watch` does `from watch import watch` inside the branch and calls `watch(settings(), SERVICE, service_active)`. `auto on` runs `systemctl --user enable --now WATCH_SERVICE`, prints `automatic sync on`, and if `EXTENSION_UUID` is not in the output of `gnome-extensions list --enabled` prints what to do (see README, Setup step 5). `auto off` runs `disable --now` and prints `automatic sync off`. Anything else after `auto` exits with `usage: auto on | off`.
  - `status`: the line becomes `service running|stopped; automatic on|off; area ...`, with "automatic" from `systemctl --user is-enabled --quiet WATCH_SERVICE`.
  - Usage text at the top: add `sync.py auto on | off` (switch on or off starting the sync by itself while a video plays full-screen and the strip is on) and `sync.py watch` (what the automatic mode runs in the background).

- [ ] **Step 6: Create `contrib/hue-wayland-sync-watch.service`.**

```ini
[Unit]
Description=hue-wayland-sync: start the sync by itself while a video plays full-screen
After=graphical-session.target
PartOf=graphical-session.target

[Service]
# adjust to where the repository lives
ExecStart=/usr/bin/python3 %h/projects/hue-wayland-sync/sync.py watch
Restart=on-failure
RestartSec=5

[Install]
WantedBy=graphical-session.target
```

- [ ] **Step 7: Run all tests.** `python3 -m pytest tests -q`. Expected: all pass (26). Also `python3 sync.py auto` prints the usage line and exits non-zero, and `python3 -c "import watch"` loads without importing `gi` (`python3 -c "import sys, watch; assert 'gi' not in sys.modules"`).

### Task 4: The Shell extension

**Files:**
- Create: `contrib/gnome-extension/fullscreen-state@hue-wayland-sync/metadata.json`
- Create: `contrib/gnome-extension/fullscreen-state@hue-wayland-sync/extension.js`

**Interfaces:**
- Produces: bus name `io.hue_wayland_sync.FullscreenState`, object `/io/hue_wayland_sync/FullscreenState`, interface `io.hue_wayland_sync.FullscreenState` with one read-only property `FullscreenApp` of type `s` that emits `PropertiesChanged`.

- [ ] **Step 1: Check the current extension form on this machine.** Read `~/.local/share/gnome-shell/extensions/wsmatrix@martin.zurowietz.de/extension.js` and one extension under `/usr/share/gnome-shell/extensions/` for how a Shell 50 extension is declared, imports `Gio`, `Shell` and `Meta`, and is enabled and disabled. Follow what they do where it differs from the steps below.

- [ ] **Step 2: Write `metadata.json`.** `uuid` `fullscreen-state@hue-wayland-sync`, `name` "Full-screen state for hue-wayland-sync", a one-sentence `description` saying that it publishes which application is full-screen and nothing else, `shell-version` `["50"]`.

- [ ] **Step 3: Write `extension.js`.** A default-exported class extending `Extension`.
  - `enable()`: export the object with `Gio.DBusExportedObject.wrapJSObject` on `Gio.DBus.session`, own the name on that connection, connect `notify::focus-window` on `global.display`, and compute the first value.
  - On a focus change: disconnect `notify::fullscreen` from the previous window, connect it on the new one, recompute.
  - The value: `''` unless the focused window exists and is full-screen; then the identifier from `Shell.WindowTracker.get_default().get_window_app(window)`, or the window class when there is no application. Emit the property change only when the value differs from the last one.
  - `disable()`: disconnect both signals, unexport, release the name, and drop every reference.
  - A comment at the top says why it exists (GNOME does not let other programs ask which window is full-screen) and that it must never publish titles.

- [ ] **Step 4: Check that it parses.** `cp extension.js /tmp/.../scratchpad/check.mjs && node --check /tmp/.../scratchpad/check.mjs` and `python3 -c "import json; json.load(open('.../metadata.json'))"`. Expected: no output. This proves syntax only; the extension is proven in Task 6.

### Task 5: Documentation

**Files:**
- Modify: `README.md`, `CLAUDE.md`

- [ ] **Step 1: README.**
  - "Use": a paragraph on the automatic mode: what triggers it, that a strip that is off stays off, that the shortcut always wins and a manual stop holds until the video leaves full-screen, `hue-wayland-sync auto on | off`, and the watcher's log (`journalctl --user -u hue-wayland-sync-watch.service`).
  - "Setup": a step 5, optional: link `contrib/gnome-extension/fullscreen-state@hue-wayland-sync` into `~/.local/share/gnome-shell/extensions/`, log out and in, `gnome-extensions enable fullscreen-state@hue-wayland-sync`, copy `contrib/hue-wayland-sync-watch.service` to `~/.config/systemd/user/` (adjust the path), `systemctl --user daemon-reload`, `hue-wayland-sync auto on`.
  - "How it works": `watch.py` and the extension, one bullet each.
  - "Facts": `auto_ignore` added to the settings list, with where to find an application's name (the watcher's log).
  - "Known limits": the five from the spec, and "Tests" extended to say the rule is covered while the extension and the D-Bus wiring are only proven by running.
  - Replace "It does not start at login." with a sentence that stays true: the sync does not start at login; with the automatic mode on, the watcher does.

- [ ] **Step 2: CLAUDE.md.** The rule on the real light names `watch` and `auto on` too. "What this is" says five modules. "Structure" gains `watch.py` (the rule, and that it only asks the bridge one read-only question and drives the service) and the extension. "Invariants" gains one: the watcher stops only the run it started, identified by the systemd `InvocationID`, and a run that ended any other way sets the hold. "Tests" mentions the rule.

- [ ] **Step 3: Read both files through once** for anything the change made untrue.

### Task 6: Run it for real (needs Daniel)

Ask before each part: installing the extension needs Daniel to log out and in, and `auto on` drives the real strip.

- [ ] **Step 1: Install.** Follow README Setup step 5 exactly as written; fix the README if a step is wrong. After the log-in, check `gdbus call --session --dest io.hue_wayland_sync.FullscreenState --object-path /io/hue_wayland_sync/FullscreenState --method org.freedesktop.DBus.Properties.Get io.hue_wayland_sync.FullscreenState FullscreenApp` returns `''` with no full-screen window and Chrome's identifier with one.
- [ ] **Step 2: Check list, strip on, `auto on`:**
  1. Play full-screen: the sync starts. Pause: the strip is back within about a second. Play again: it starts again.
  2. Skip forward while playing: the sync keeps running.
  3. Leave full-screen while playing: the sync stops.
  4. Stop with the shortcut mid-video, then pause and play: it stays off. Leave full-screen, enter it again and play: it starts.
  5. Start with the shortcut, then play and pause a full-screen video: it keeps running.
  6. Strip off, play full-screen: nothing happens, and the strip stays off.
  7. `gnome-extensions disable fullscreen-state@hue-wayland-sync` during an automatic sync: it stops, and the watcher keeps running. Enable it again.
  8. During an automatic sync, open and close the overview, then Alt-Tab away and back: note whether the sync stops and restarts. Then stop with the shortcut and do the same: note whether it restarts. (From the review: the Shell may report no focused window during its own screens. If the sync restarts here, return to Daniel before changing the extension.)
  9. `auto off`: the watcher is gone (`systemctl --user is-active hue-wayland-sync-watch.service`), and a full-screen video changes nothing.
- [ ] **Step 3: Report** which points passed, with the watcher's log lines for any that did not, and say plainly that the work is uncommitted.
