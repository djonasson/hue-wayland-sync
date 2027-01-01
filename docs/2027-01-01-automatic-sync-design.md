# Automatic sync during full-screen video: design

1 January 2027. Status: proposed, not built.

## Intent

The strip normally serves as ordinary light behind the monitor. When a video plays full-screen, it should switch by itself to following the screen, and switch back the moment the video pauses, ends or leaves full-screen. This happens only if the strip was already on when the video started: a strip that is off stays off. It is an option that can be switched on and off; with it off, the program behaves exactly as today.

YouTube in Chrome was the example, but it should work for any full-screen video in any application. Games are switched on by hand with the existing shortcut.

## Goals

- Start the sync when a full-screen video starts and the strip is on.
- Stop it without a deliberate delay when the video pauses, ends or leaves full-screen; the strip returns to what it showed before (the existing restore).
- The keyboard shortcut and `start | stop | toggle` keep working unchanged and always win over the automatic mode.
- One command switches the option on or off.

## Non-goals

- Turning on a strip that is off.
- Telling apart what the video shows, or per-site rules.
- More than one monitor (see Known limits).
- Installing the Shell extension automatically.

## Anti-goals

- The automatic mode must never stop a sync the user started by hand, and never restart one the user stopped by hand during the same video.
- The watcher must not load GStreamer, capture the screen or open the entertainment stream. It only asks the bridge one read-only question and starts or stops the existing service.
- The extension must not publish window titles or anything beyond the application's identifier.

## What was observed on this machine (GNOME Shell 50.1, Chrome, 1 January 2027)

- Chrome's media player interface on D-Bus (MPRIS) stayed at `Stopped` and sent no signal during three minutes of playing, pausing and skipping a YouTube video. It cannot be used.
- While the video played, GNOME's session manager listed two idle inhibitors (flag 8): `/usr/bin/google-chrome-stable` with reason `Video Wake Lock`, and `mutter` with reason `idle-inhibit`. Both appeared on play and vanished on pause, and stayed in place through a skip forward. Sampled every 0.1 s.
- `org.gnome.Shell.Introspect.GetWindows` refuses ordinary callers ("GetWindows is not allowed"), so window state needs a Shell extension.
- Not observed: other browsers and video players, and how quickly the inhibitor is released after the click on pause.

## Approaches considered

1. **A small Shell extension plus a Python watcher (chosen).** The extension only publishes which application has the focused full-screen window. A watcher process makes every decision. The logic is in Python and tested; the extension is small enough that a GNOME upgrade has little to break.
2. **Everything in the Shell extension.** No second process, and enabling the extension would be the switch. Rejected: the logic would be untested JavaScript running inside the desktop shell, where a mistake affects the whole desktop, and the "is the strip on" check would still need Python.
3. **No extension, "something keeps the screen awake" only.** Simplest, but it would also switch on for a small windowed video, which is not what was asked.

Daniel chose approach 1 and asked for the stop to be faster than "a few seconds".

## The rule

`wanted` is true when all of these hold:

- the focused window is full-screen (reported by the extension),
- its application is not in the `auto_ignore` setting,
- at least one idle inhibitor exists (`org.gnome.SessionManager.IsInhibited(8)`).

The watcher acts only when `wanted` changes:

- **false to true:** if the hold (below) is set, or the sync service is already running (it is the user's), do nothing. Otherwise ask the bridge whether any light of the entertainment area is on. If yes, start the service and remember its systemd `InvocationID`. If no, or if the bridge cannot be asked, do nothing until the next change.
- **true to false:** if a remembered `InvocationID` exists and the service is running with that same ID, stop the service. If a remembered ID exists but the service is no longer running with it, set the hold. Forget the ID either way.

**The hold.** A sync the watcher started and that ended some other way (the user stopped it with the shortcut, the Hue app took the strip, the capture failed) is not started again for the rest of that full-screen session. It clears when the extension's `FullscreenApp` changes, that is when the window leaves full-screen or another window takes the focus. The watcher cannot tell a manual stop from the service ending by itself, and does not need to: in both cases coming back on unasked would be wrong. (Claude's proposal, raised by the design review; Daniel to confirm.)

Consequences, all intended:

- A sync the user stops mid-video is not restarted, neither while the video plays on nor after a pause and play, until the video has left full-screen once.
- A sync the user started, before or during the video, is never stopped by the watcher, because its `InvocationID` is not the remembered one.
- If the strip is off when the video starts and is switched on mid-video, nothing happens until the next pause and play. (Claude's call: it is the literal reading of "only if the strip was already on before".)
- If the service fails or ends by itself (capture failure, take-over by the Hue app), the watcher does not retry until the video has left full-screen once.
- When the watcher starts, the first evaluation counts as a change from false.
- There is no stop delay. Skipping did not interrupt the inhibitor in the observation above. If real use shows the strip flashing back between videos of a playlist, add a named constant for a short delay then, not before.

## How fast the stop has to be, and measuring it first

The time from the click on pause to the strip being back is the time Chrome takes to release the inhibitor, plus the existing stop path (end the service, close the stream, stop the area, a 0.3 s wait, restore). Neither has been measured. Leaving full-screen does not depend on the inhibitor: the extension reports it directly.

The plan therefore starts with a measurement, before anything is built: Daniel pauses a playing full-screen video while a small recorder sounds a bell the moment the inhibitor vanishes, and judges the gap by ear; separately `stop` is timed on the running service (this drives the real strip, so it is asked for first). Pass mark, Claude's proposal: the strip is back within about one second of the pause. If the measurement misses that, the builder stops and returns to Daniel with the numbers instead of building on.

## Parts

### Shell extension: `contrib/gnome-extension/fullscreen-state@hue-wayland-sync/`

`metadata.json` and `extension.js`, in the module form GNOME 45 and later use, declared for Shell 50 only (the one version it has been run on).

- Owns the session bus name `io.hue_wayland_sync.FullscreenState` and exports one object with one read-only string property, `FullscreenApp`: the application identifier of the focused window if that window is full-screen (for example `google-chrome.desktop`), otherwise the empty string. Falls back to the window class when the Shell knows no application for the window.
- Sends the standard `PropertiesChanged` signal when the value changes.
- Recomputes when the focused window changes and when the focused window's full-screen state changes.
- `disable()` disconnects every signal, unexports the object and releases the name.

Owning a separate bus name, instead of exporting under `org.gnome.Shell`, lets the watcher see whether the extension is present.

Claude's knowledge of the Shell 50 extension interface is from before its release; the builder checks the current form against the installed Shell (an installed extension such as `wsmatrix` shows it) before writing.

### Watcher: new module `watch.py`, command `sync.py watch`

- A class holding the rule above with no D-Bus, systemd or bridge code in it: it is given the two inputs as they change, and functions for "is the service running", "current InvocationID", "is the strip on", "start" and "stop". This is what the tests exercise.
- `watch(cfg)` wires it to a GLib main loop: a `Gio.DBusProxy` for the extension (cached property, change signal, and whether the name has an owner) and the session manager's `InhibitorAdded` and `InhibitorRemoved` signals, after each of which it asks `IsInhibited(8)`.
- "Is the strip on" creates a `Bridge()` and uses the existing `area()` and `light_states()`: on if any light reports `on`. No new way to connect to the bridge (invariant 1).
- Start, stop, running and `InvocationID` go through `systemctl --user` on the existing `hue-wayland-sync.service`.
- Nothing raises out of a GLib callback (invariant 2): a failed bridge call or `systemctl` call is logged in one line and treated as "do nothing".
- `gi` is imported inside `watch()`, as in `run()` (invariant 7). SIGINT and SIGTERM quit the loop. Ending the watcher does not stop a running sync.
- It logs one line per decision, including the application identifier, so the user can see what to put in `auto_ignore`.
- If the extension's name has no owner, it logs once what to do (enable the extension; log out and in if it was just installed) and keeps waiting.

### Switching the option

- `contrib/hue-wayland-sync-watch.service`: runs `sync.py watch`, part of and wanted by `graphical-session.target`, restarts on failure.
- `sync.py auto on | off` enables and starts, or disables and stops, that unit (`systemctl --user enable --now` / `disable --now`). `auto on` also says so if the extension is not present. With the option off no watcher process runs.
- `sync.py status` gains "automatic on/off".
- `settings.json` gains `auto_ignore`: a list of application identifiers that never trigger, empty by default. Read when the watcher starts.

### Documentation

- README: "Use" (the option and what it does), "Setup" (link the extension into `~/.local/share/gnome-shell/extensions/`, log out and in, `gnome-extensions enable`, copy the second unit, `auto on`), "How it works", "Facts" (`auto_ignore`), "Known limits".
- CLAUDE.md: the new module and command, and `watch` and `auto on` added to the commands that can change the real light.

## Tests

In `tests/test_core.py`, with stand-ins, no D-Bus, systemd or bridge:

- starts only when full-screen, inhibited and the strip is on; not when any one is missing
- does not start when the service already runs
- stops only the invocation it started; a manual restart during the video is left running
- a manual stop during the video is not followed by a restart, also not after a pause and play; after leaving full-screen and entering it again it starts as normal
- a service that ended by itself is treated the same way
- an application in `auto_ignore` does not trigger
- a bridge error means no start and no exception

Not covered by tests, proven only by running: the extension, the D-Bus wiring and the systemd calls. A manual check list goes in the plan: play and pause full-screen, leave full-screen while playing, strip off beforehand, manual stop mid-video, manual start then video end, extension disabled.

## Known limits

- **Games and video calls.** Anything full-screen that keeps the screen awake triggers, which includes many games and a full-screen video call. `auto_ignore` excludes an application.
- **The inhibitor is not matched to the window.** A video playing in one application while a different application is focused and full-screen would trigger. The identifiers the two sources give do not correspond reliably (`/usr/bin/google-chrome-stable`, `mutter`, `google-chrome.desktop`), so no match is attempted.
- **One monitor.** Only the focused window counts. With two monitors, focusing a window on the other one stops the sync.
- **Only Chrome was observed.** Other browsers and players are expected to behave the same way but have not been run.
- **A new extension needs a log-out** before GNOME on Wayland loads it.

## Left to the builder

- The exact wording of log lines and messages (plain British English, saying what to do next).
- How the extension finds the application identifier on Shell 50.
- Whether `watch.py` reuses `service_active()` from `sync.py` or the helpers move; no import cycle.
