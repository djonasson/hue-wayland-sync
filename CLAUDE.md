# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A small Python program that makes a Philips Hue Play gradient lightstrip behind a monitor follow the left, top and right screen edges, on GNOME/Wayland. Four flat modules in the repository root, no package, no build step, no linter configuration.

## Commands

    python3 -m pytest tests                                   # all tests (well under a second)
    python3 -m pytest tests/test_core.py::test_message_layout # one test
    python3 sync.py run          # capture and stream in the foreground, Ctrl-C stops and restores the strip
    python3 sync.py walk 5       # light the zones one at a time (no screen capture): checks bridge, stream and zone order
    python3 sync.py status       # service state and what the bridge reports for the area
    journalctl --user -u hue-wayland-sync.service             # log of the background service

`start | stop | toggle` only call `systemctl --user` on `hue-wayland-sync.service` (the installed copy of `contrib/hue-wayland-sync.service`, which runs `sync.py run`). `run`, `walk` and `status` talk to the real bridge and change the real light; `pair` and `trust` are interactive and rewrite the credentials file.

Dependencies are deliberately limited to what the system already has: Python 3 with numpy and PyGObject, GStreamer with the PipeWire and OpenGL plugins, and OpenSSL 3 (loaded through `ctypes` as `libssl.so.3`). Do not add packages.

## Architecture

Data flows one way: `capture.py` → `zones.py` → `hue_stream.py`, wired together in `sync.py`.

- **`capture.py`** asks the xdg-desktop-portal ScreenCast interface over D-Bus for the monitor (chain of `CreateSession` → `SelectSources` → `Start`, each answered by a `Response` signal), then runs a GStreamer pipeline on the PipeWire node and calls `on_frame` with a 160x90 RGB numpy array. It needs a running GLib main loop. The pipeline takes DMABuf frames and scales on the GPU on purpose: with ordinary memory frames GNOME stops delivering pictures during full-screen video. Keep that property when touching the pipeline.
- **`zones.py`** is pure numpy and holds everything testable about colour: `channel_points` turns the bridge's channel positions into screen coordinates, `zone_labels` builds a per-pixel label map (nearest channel, only within `edge_depth` of the left/top/right edge, `-1` elsewhere), `zone_means` averages per zone, `Shaper` does smoothing, saturation and the brightness limit. The zone layout always comes from the bridge, never from hard-coded positions.
- **`hue_stream.py`** has two halves: `Bridge` (REST over HTTPS to the CLIP v2 API, plus `pair`) and `Stream` (the Hue Entertainment stream: DTLS with a pre-shared key on UDP 2100, through OpenSSL via `ctypes` so the secret never appears on a command line). `message` builds one HueStream v2 packet.
- **`sync.py`** is the command line. `Session` is the context manager that records the lights' state, starts the entertainment area, opens the stream, and on exit closes it and restores the earlier state. `run` combines three things on one GLib main loop: the capture callbacks, a sender thread, and timers.

Things in `sync.py` that are easy to break:

- The sender thread sends at a fixed rate independent of capture. A still screen delivers no new frames, and the bridge drops a stream that is silent for about ten seconds.
- Every 3 s `still_ours` asks the bridge whether the area is still active. If a scene button or the Hue app took the strip, `run` sets `Session.taken_over` and quits, and `__exit__` then skips the restore. `__exit__` must not decide this by asking the bridge itself: closing our own stream makes the area inactive at once. `test_own_stop_restores_but_takeover_does_not` guards this.
- `gi` and `capture` are imported inside `run()`, not at module level, so `import sync` works in the tests without a display or GStreamer. Keep it that way.

## Certificate pinning

The bridge's certificate cannot be verified the ordinary way (it is issued for the bridge ID, not the address), so TLS verification is off and the SHA-256 fingerprint stored in the credentials file is checked instead. The invariant: `Bridge._call` checks the pin after connecting and **before** the request with the application key is sent; a missing or different pin raises and nothing is sent. `pair` shows the certificate for the user to confirm first and checks that every pairing request sees the same one. `trust` requires a typed phrase to set or replace a pin. Changes here need care: the previous commit was a fix in exactly this area.

## Files outside the repository

All under `~/.config/hue-wayland-sync/`: `credentials.json` (bridge address, application key, streaming secret, certificate fingerprint; mode 600), `screencast-token` (the portal's remembered permission), `settings.json` (optional overrides of `DEFAULTS` in `sync.py`). These names are in `.gitignore`; never copy their contents into the repository, tests or logs.

## Tests

`tests/test_core.py` covers the packet layout, the zone mapping, the shaping and the restore/take-over logic with a fake bridge. Capture and the DTLS stream have no tests and are only proven by running against the real bridge and screen (`walk` for the stream, `run` plus the five-second log line for capture). Say so when a change touches them and has not been run.

## Conventions

- The code is dense: short functions, several statements per line joined with `;`, and comments that record why something is the way it is (often an observed failure). Match that and keep those comments when editing.
- User-facing text (README, messages, log lines) is plain British English and says what the user should do next.
- `docs/2026-12-31-design.md` is the original design and is partly superseded (capture method, restore on stop); the README's "How it works", "Facts" and "Known limits" are current. Update the README when behaviour changes.
