# Anvil CD Ripper

A single-file GTK3 front-end for [`abcde`](https://abcde.einval.com/) that turns
audio CDs into a tidy, correctly tagged FLAC library — no terminal needed.

Load a disc, click **Rip CD**, done. The application detects the disc, looks the
album up online, rips with `cdparanoia`, writes lossless FLAC into a library
folder of your choosing, and stamps the album's cover art on the folder.

## Features

- **One-click rip to FLAC**, with optional MP3 or Ogg Vorbis copies.
- **Automatic metadata** from MusicBrainz, with a GNUDB fallback when the first
  lookup fails, so a busy server never leaves you with an untitled album.
- **Cover art** from the Cover Art Archive (CC0), with an optional Deezer
  fallback, written as `cover.jpg` / `folder.jpg` and stamped as the folder icon.
- **Multi-disc sets**: flat, per-disc subfolders, or continuous track numbering.
- **Optional SMB share** setup, so the library is reachable from other machines.
- **Configurable** drive, output folder, format, quality and paranoia level.
- **Backs itself up with logs**: every run is written to a session log, and
  Settings → *Export redacted logs to share* writes a single troubleshooting
  file with your home folder, user name, host name, IP/MAC and e-mail replaced
  by placeholders first.

## Requirements

- Linux with GTK3 + PyGObject (`python3-gi`, `gir1.2-gtk-3.0`).
- `abcde`, `cdparanoia`, `flac`, `lame` and `eject`.
- Python 3 (standard library only otherwise).

Debian/Ubuntu:

```sh
sudo apt-get install -y python3-gi gir1.2-gtk-3.0 abcde cdparanoia flac lame eject
```

## Install

### Native

```sh
install -Dm755 rip-cd-gui.py ~/.local/bin/anvil-cd-ripper
install -Dm644 anvil-cd-ripper.desktop ~/.local/share/applications/anvil-cd-ripper.desktop
python3 rip-cd-gui.py
```

A Desktop launcher and an Activities entry are created on first run.

### Flatpak

The GNOME runtime already ships `flac`, `lame`, `eject`, `python3`, GTK3 and
PyGObject, so only `abcde`, `cdparanoia` and `cd-discid` are bundled.

```sh
flatpak install flathub org.gnome.Platform//50
flatpak-builder --user --install --force-clean build-dir io.github.anvilripper.AnvilCDRipper.yml
flatpak run io.github.anvilripper.AnvilCDRipper
```

To build the `flatpak-builder` tool without root, extract it from its package:

```sh
apt-get download flatpak-builder && dpkg-deb -x flatpak-builder_*.deb /tmp/fb
PATH=/tmp/fb/usr/bin:$PATH flatpak-builder …
```

### Build a distributable bundle

```sh
flatpak-builder --force-clean --disable-rofiles-fuse --repo=repo build-dir io.github.anvilripper.AnvilCDRipper.yml
flatpak build-export --arch=x86_64 repo build-dir master
flatpak build-bundle repo anvil-cd-ripper.flatpak io.github.anvilripper.AnvilCDRipper master
flatpak install --user --no-deps anvil-cd-ripper.flatpak
```

## Files

| File | Purpose |
| --- | --- |
| `rip-cd-gui.py` | the application (single file) |
| `io.github.anvilripper.AnvilCDRipper.yml` | Flatpak manifest |
| `io.github.anvilripper.AnvilCDRipper.metainfo.xml` | AppStream metadata |
| `anvil-cd-ripper.desktop` | desktop launcher |
| `icon.svg` | application icon |
| `install-tests.sh` | install-cycle test harness |
| `LICENSE` | GNU GPL v3 |

## Configuration

Everything is set in the in-app **Settings** dialog and persisted to
`~/.config/anvil-ripper/settings.json`. On first run a short wizard asks where
the music and logs should go and offers the network share (which can be skipped
and enabled later).

## Diagnostics

Every run is logged under `~/.local/share/anvil-ripper/logs/` (or your chosen
log folder), with `latest.log` pointing at the newest. To send a log without
leaking personal details:

```sh
python3 rip-cd-gui.py --export-diagnostics
```

…or use **Settings → Export redacted logs to share**. Either writes one text
file to your Desktop with the logs, config and system details, scrubbed of the
home folder, user name, host name, IP/MAC and e-mail addresses.

## Licence

GNU General Public License v3.0 or later — see [`LICENSE`](LICENSE).

Anvil CD Ripper invokes `abcde`, `cdparanoia` and `cd-discid` as subprocesses;
their own licences apply to them.
