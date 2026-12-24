# Sunshine helpers for a KDE Plasma worker host (optional)

For the `sunshine` integration (Moonlight streaming of the worker host's desktop). Both are generic for KDE Plasma 6
on Wayland; nothing in them is installation-specific.

| File | What it does | Install |
|---|---|---|
| `sunshine-resolution` | Matches the display to the Moonlight client's resolution when a stream starts and restores it afterwards. On a real monitor it only uses modes the monitor advertises; on KWin's virtual display it adds the client's exact size as a custom mode. Always exits 0, so a resolution problem never stops a stream. | `install -m 755 sunshine-resolution ~/.local/bin/`, then in Sunshine's app settings: *Do command* `sunshine-resolution do`, *Undo command* `sunshine-resolution undo` |
| `sunshine-headless` + `sunshine-headless.service` | Keeps Sunshine streamable while the monitor is off or disconnected: switches Sunshine to `capture = kwin` on a KWin virtual display and back to `kms` when the monitor returns (restarting Sunshine each time). | `install -m 755 sunshine-headless ~/.local/bin/`, `cp sunshine-headless.service ~/.config/systemd/user/`, `systemctl --user enable --now sunshine-headless` |

Requirements: `kscreen-doctor` (Plasma), Sunshine as the Flatpak user unit `app-dev.lizardbyte.app.Sunshine.service`
(edit the unit name in `sunshine-headless` for another install). `sunshine-headless` also needs a small helper that holds
a KWin virtual output open while no real display is connected, at `~/.local/libexec/kwin-virtual-output`; it is **not**
in this repo yet (see "Known gaps" in the main README). Without it, use `sunshine-resolution` alone.
