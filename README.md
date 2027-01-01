# hue-wayland-sync

A Philips Hue Play gradient lightstrip behind a monitor follows the left, top and right edges of the screen, on Linux with GNOME on Wayland.

## Use

**Ctrl+Alt+Shift+L** toggles the sync (GNOME custom shortcut "Hue Wayland sync", Settings → Keyboard → View and Customise Shortcuts → Custom Shortcuts). From a terminal:

    hue-wayland-sync start | stop | toggle | status
    hue-wayland-sync walk 5      # light the nine zones one at a time, 5 s each
    hue-wayland-sync run         # in the foreground, Ctrl-C to stop

Stopping puts the strip back to what it showed before. If a scene button or the Hue app takes the strip while syncing, the program stops by itself within three seconds and leaves their result in place. It does not start at login.

Log: `journalctl --user -u hue-wayland-sync.service`. Every five seconds it records frames per second, the picture's average colour and each zone's level.

## Setup

1. In the Hue app, create an entertainment area of type "monitor" containing the strip.
2. Run `python3 sync.py pair <bridge address>`. It shows the certificate the device presents; compare the CN with the bridge ID (the serial number under the bridge, lower case, with `fffe` inserted in the middle), confirm, and press the bridge's button when asked. This stores the application key, the streaming secret and the certificate fingerprint in `~/.config/hue-wayland-sync/credentials.json` (mode 600).
3. Link `sync.py` as `~/.local/bin/hue-wayland-sync`, copy `contrib/hue-wayland-sync.service` to `~/.config/systemd/user/` (adjust the path in it), and run `systemctl --user daemon-reload`.
4. Optionally bind a key to `hue-wayland-sync toggle`.

Needs Python 3 with numpy and PyGObject, GStreamer with the PipeWire and OpenGL plugins, and OpenSSL 3. No other packages.

## How it works

- `capture.py`: screen capture through GNOME's screen-sharing portal (PipeWire). The permission is asked once and remembered in `~/.config/hue-wayland-sync/screencast-token`. Frames are taken as graphics memory and shrunk on the graphics card; with ordinary memory frames GNOME stops delivering pictures during full-screen video.
- `zones.py`: each zone averages the screen pixels nearest to the position the bridge reports for it, within `edge_depth` of the left, top or right edge (a fraction of the screen height, default 0.15 = 324 pixels on all three sides); then smoothing, saturation boost and brightness limit.
- `hue_stream.py`: Hue Entertainment stream (DTLS with a pre-shared key, UDP 2100) to the Hue Bridge named in the credentials file, through the system's OpenSSL.
- `sync.py`: the commands.

## Facts

- The strip this was built for (gradient lightstrip for PC, the 32-34 inch model, on a 32-inch monitor) has 9 zones, fixed (confirmed by eye): 2 left, top-left corner, 3 top, top-right corner, 2 right. One colour per zone per update, 30 updates a second.
- Entertainment area: the first one on the bridge, or the one named by `area` in the settings file. Create it in the Hue app (type "monitor") before first use.
- The bridge's certificate is pinned. Pairing shows the certificate first and asks you to compare its bridge ID with the label on the device; the fingerprint is stored with the key, and the program refuses to send the key to anything presenting a different certificate, or when no fingerprint is stored. `trust` reports whether the presented certificate is the pinned one; replacing a pin needs a typed phrase and shows both fingerprints. Limit: the certificate is not validated against Signify's root certificate authority, so at pairing time the identity shown is the device's own claim. Pair on a network you trust. After pairing, the pin protects every later connection.
- Bridge key and streaming secret: `~/.config/hue-wayland-sync/credentials.json` (mode 600), never part of this repository. See Setup.
- Settings (optional): `~/.config/hue-wayland-sync/settings.json` with any of `brightness` (0-1), `smoothing` (0-0.9), `saturation`, `edge_depth`, `fps`, `area`.

## Known limits

- If the graphics driver was updated and the PC not restarted, the capture cannot start; the log says "screen capture failed".
- After a stream ends the bridge leaves the strip on its last streamed colours; the program restores the earlier state itself.
- If the stream ends because the program itself went silent (the PC slept, the network dropped), the earlier state is restored; only a take-over while it was streaming leaves the strip as it is.
- If the screen capture fails, is refused, is ended from the desktop's screen-sharing indicator, or delivers no picture within ten seconds, the program stops and restores the strip; the log says why.
- Not handled: another entertainment application starting to stream to the same area while this one runs is not noticed (the bridge still reports the area as active).
- Tests: `python3 -m pytest tests`. They cover the packet layout, the zone mapping, the shaping, the certificate pin and pairing, and the clean-up when something fails; capture and streaming themselves are only proven by running.

## Licence and disclaimer

MIT, see [LICENSE](LICENSE).

This project is not affiliated with, endorsed by or supported by Signify or Philips. "Philips Hue" and "Hue" are trademarks of their respective owners and are used here only to say which devices the program works with.
