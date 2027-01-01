# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Rules

- **Commit only when asked**, and never push unless asked. Leave finished work in the working tree and say that it is uncommitted.
- **No attribution lines** in commit messages or pull requests: no `Co-Authored-By`, no "Generated with" line.
- **Ask before anything that changes the real light.** `sync.py run`, `walk`, `start` and `toggle` drive the actual strip, and so can `watch` and `auto on` (they start the sync when a video is playing full-screen); `status` only reads. `pair` and `trust` are interactive and can rewrite the credentials file.
- **Do not add dependencies.** The program uses only what the system already has: Python 3 with numpy and PyGObject, GStreamer with the PipeWire and OpenGL plugins, and OpenSSL 3 (loaded through `ctypes`).
- **Never copy secrets into the repository, tests or logs.** Everything under `~/.config/hue-wayland-sync/` stays there: `credentials.json` (bridge address, application key, streaming secret, certificate fingerprint), `screencast-token`, `settings.json`.
- **Say what was not run.** Capture, the real stream, the Shell extension and the watcher's D-Bus wiring have no automated tests. If a change touches them and has not been run against the real screen and bridge, say so.

## What this is

A Philips Hue Play gradient lightstrip behind a monitor follows the left, top and right edges of the screen, on GNOME with Wayland. Five modules in the repository root, plus a small GNOME Shell extension under `contrib/`; no package, no build step.

## Commands

    python3 -m pytest tests                                    # all tests, under a second, no bridge or display needed
    python3 -m pytest tests/test_core.py::test_message_layout  # one test
    python3 sync.py status                                     # service state and what the bridge reports (read-only)
    journalctl --user -u hue-wayland-sync.service              # log of the background service

`start | stop | toggle` call `systemctl --user` on `hue-wayland-sync.service`, the installed copy of `contrib/hue-wayland-sync.service`, which runs `sync.py run`. `auto on | off` enables or disables `hue-wayland-sync-watch.service`, which runs `sync.py watch`; its log is `journalctl --user -u hue-wayland-sync-watch.service`.

## Structure

Data flows one way: `capture.py` → `zones.py` → `hue_stream.py`, wired together in `sync.py`. `watch.py` stands beside that: it decides when the service runs and takes no part in the stream.

- **`hue_stream.py`** is the bottom of the import graph. `Bridge` makes the REST calls (CLIP v2 over HTTPS), `pair` and `presented` serve first-time setup, `Stream` is the Hue Entertainment stream (DTLS with a pre-shared key on UDP 2100), and `message` builds one packet. It also owns `CONFIG_DIR` and `write_private`, the only way files in the config directory are written.
- **`zones.py`** is pure numpy: bridge channel positions to screen coordinates, a per-pixel map of which zone each edge pixel belongs to, per-zone averages, and `Shaper` (smoothing, saturation, brightness limit). The zone layout always comes from the bridge, never from fixed positions.
- **`capture.py`** gets the screen through the xdg-desktop-portal ScreenCast interface and a GStreamer pipeline on the PipeWire node, and calls `on_frame` with a 160x90 RGB array. It needs a running GLib main loop.
- **`watch.py`** is the automatic mode. `Auto` holds the whole rule with everything outside it passed in, which is what the tests exercise; `watch()` connects it to the Shell extension and the session manager's idle inhibitors on a GLib main loop. It asks the bridge one read-only question through `Bridge` (is any light of the area on) and otherwise only starts and stops the service. It never captures the screen or opens the stream.
- **`contrib/gnome-extension/fullscreen-state@hue-wayland-sync/`** publishes the application identifier of the focused full-screen window on the session bus, and must never publish more (no titles). It makes no decisions. It is declared for Shell 50 only and has no automated test.
- **`sync.py`** is the command line. `Session` records the lights' state, starts the entertainment area and opens the stream, and on exit closes it, stops the area and restores the state. `run` puts capture callbacks, a sender thread and timers on one GLib main loop.

## Invariants that are easy to break

1. **The pin is checked before the key is sent.** The bridge's certificate is issued for its ID, not its address, so it is pinned by SHA-256 fingerprint instead of verified. `_connect` is the only place an unverified connection is opened, and it sends nothing; every caller compares the fingerprint first. Do not add a second way to connect to the bridge.
2. **Nothing raises out of a GLib callback.** An ordinary exception there is swallowed and the program runs on streaming black; `SystemExit` ends the process without clean-up. Report through `ScreenCapture._fail` or `finish()` instead.
3. **Every way out of `run` goes through `finish()`**, which queues `loop.quit` so that `Session.__exit__` stops the area and restores the strip. Signal handlers are installed before the session starts for the same reason.
4. **The restore always runs unless something else took the strip.** `Session.lost()` decides that while running: a take-over is assumed only if our packets were flowing with no recent pause; after a suspend or network loss the earlier state is restored. `__exit__` must not ask the bridge itself, because closing our own stream makes the area inactive at once.
5. **The sender keeps a steady beat independent of capture.** A still screen delivers no new frames, and the bridge drops a stream that is silent for about ten seconds.
6. **Capture uses graphics-memory (DMABuf) frames.** With ordinary memory frames GNOME stops delivering pictures during full-screen video. Keep that when touching the pipeline.
7. **`gi` and `capture` are imported inside `run()`**, so `stop`, `toggle` and the other commands do not load GStreamer. `watch.py` is imported at the top of `sync.py` and therefore imports `gi` only inside `watch()`.
8. **The watcher stops only the run it started.** It remembers systemd's `InvocationID` of the run it started and compares before stopping, so a sync started by hand is never stopped. A run of its own that ended any other way (shortcut, take-over, failure) sets the hold: no new start until the window leaves full-screen. The watcher acts only when "a video is playing full-screen" changes, never on a timer.

Expected failures are raised as `ConnectionError`, `LookupError`, `PermissionError`, `TimeoutError` or `FileNotFoundError` with a message written for the user, and `main` turns them into a one-line exit. Raise one of those; do not call `sys.exit` deep in the code.

## Tests

`tests/test_core.py` covers the packet layout, the zone mapping, the shaping, the certificate pin and pairing, the clean-up paths, and the automatic mode's rule, all with stand-ins: no test touches the bridge, the screen or the config directory. The tests import `capture`, so PyGObject and the GStreamer typelib must be installed.

## Conventions

- Compact code: short functions, one-line `if` and `try` bodies, long lines left unwrapped. A `return`, `raise` or quit goes on its own line.
- Comments and docstrings say why, often naming a failure that was observed. Keep them when editing.
- Intervals and limits are named constants at the top of the module.
- User-facing text (README, messages, log lines) is plain British English and says what to do next.
- The README's "How it works", "Facts" and "Known limits" are current; update them when behaviour changes. `docs/2026-12-31-design.md` is the original design and is partly superseded.
