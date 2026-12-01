#!/usr/bin/env python3
# Anvil CD Ripper - a GTK3 front-end for abcde.
# Copyright (C) 2026  Boorwulf
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE.  See the GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along with
# this program.  If not, see <https://www.gnu.org/licenses/>.
"""Anvil CD Ripper - a GTK3 front-end for abcde.

Rips the audio CD to lossless FLAC. The optical drive and the output folder are
both selectable in the window (persisted in ~/.config/anvil-ripper/settings.json);
defaults are /dev/sr0 and ~/Music/Albums. No terminal, no typing: metadata is
fetched from MusicBrainz automatically (non-interactive).

Controls: Rip CD, Stop (abort a running rip), Start Over (stop + reset the
window to a clean slate), Eject, Next CD (detect the disc you have just loaded),
Get Cover Art, a Drive picker + Rescan,
an Output-folder chooser, folder shortcuts, and a Settings dialog (paths, output
format/quality, multi-disc handling, cover art, the SMB share, behaviour).

When a rip finishes it fetches the album cover from the Cover Art Archive and
stamps it on the album folder: cover.jpg (players), folder.jpg (Windows
Explorer thumbnail) and .directory (GNOME folder icon).

Every session is written to a log file under ~/.local/share/anvil-ripper/logs/
so any future problem can be diagnosed (and patched) from the log alone.
"""

import glob
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gtk, Gdk, GLib, GdkPixbuf  # noqa: E402

APP_NAME = "Anvil CD Ripper"
APP_ID = "anvil-ripper"
APP_VERSION = "1.1.1"
# MusicBrainz throttles generic/anonymous User-Agents — that is exactly why this
# app ships its OWN metadata helper (MB_TOOL_SOURCE below). This is the project
# contact MusicBrainz can reach if the app misbehaves; a user may override it in
# Settings, and a blank value falls back to this default.
MB_CONTACT_DEFAULT = "github.com/gimliagent-ops/anvil-cd-ripper"

DRIVE_DEFAULT = "/dev/sr0"
LIBRARY_DEFAULT = os.path.expanduser("~/Music/Albums")
LOG_DIR_DEFAULT = os.path.expanduser("~/.local/share/anvil-ripper/logs")
SETTINGS_PATH = os.path.expanduser("~/.config/anvil-ripper/settings.json")
ABCDE_CONF = os.path.expanduser("~/.abcde.conf")
# the GNUDB fallback run uses its own config file, handed to abcde with -c
FALLBACK_CONF = os.path.expanduser("~/.config/anvil-ripper/abcde-gnudb.conf")
MB_TOOL_PATH = os.path.expanduser("~/.local/share/anvil-ripper/abcde-musicbrainz-tool")
APP_ICON_PATH = os.path.expanduser("~/.local/share/anvil-ripper/icon.svg")
ICON_THEME_DIR = os.path.expanduser("~/.local/share/icons/hicolor")
HICOLOR_ICON_PATH = os.path.join(ICON_THEME_DIR, "scalable", "apps",
                                 APP_ID + ".svg")
DESKTOP_DIR = os.path.expanduser("~/.local/share/applications")
LAUNCHER_PATH = os.path.join(DESKTOP_DIR, APP_ID + ".desktop")
KILL_GRACE_MS = 5000  # SIGTERM -> SIGKILL grace period

# --- cover art (MusicBrainz + Cover Art Archive) ---
def mb_user_agent(contact=None):
    """The MusicBrainz User-Agent: '<app>/<version> ( <contact> )'."""
    c = (contact if contact is not None else MB_CONTACT_DEFAULT).strip()
    return f"{APP_ID}/{APP_VERSION} ( {c} )" if c else f"{APP_ID}/{APP_VERSION}"


def set_mb_ua(contact):
    """Update the module-wide User-Agent (the cover lookup reads MB_UA)."""
    global MB_UA
    MB_UA = mb_user_agent(contact)
    return MB_UA


MB_UA = mb_user_agent()
COVER_SIZES = ("front-500", "front-250", "front")
# Cover art: MusicBrainz first, but never let a blocked/slow host stall the
# lookup — cap each request and give up on MusicBrainz after this long.
MB_COVER_TIMEOUT = 10
MB_COVER_ATTEMPTS = 1
# MusicBrainz's ws/2 API answers HTTP 503 "busy" on roughly 40% of requests from
# some IPs (measured on Anvil: 8 of 20, each back in ~0.15s). With a single
# attempt the cover lookup gave up INSTANTLY on the first 503 -- before it ever
# reached the Cover Art Archive -- so most end-of-rip fetches failed and only a
# manual retry (a coin-flip, when MB happened to answer) found the art. These
# control the ws/2 SEARCH only: retry a few times with a short pause between.
MB_SEARCH_ATTEMPTS = 4
MB_SEARCH_BACKOFF = 1
COVER_BUDGET_S = 25


def smb_unc_path(share_name):
    r"""\\<this-host>\<share> — the address a client uses, no hardcoded name."""
    return "\\\\%s\\%s" % (socket.gethostname() or "localhost", share_name)


def smb_url_path(share_name):
    """smb://<this-host>/<share> — the SAME share as seen from Linux/macOS."""
    return "smb://%s/%s" % (socket.gethostname() or "localhost", share_name)


def default_subnet():
    """Best-effort local /24 (e.g. 192.168.1.0/24) for the share + firewall."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 80))  # TEST-NET-1; no packets are sent
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip.rsplit(".", 1)[0] + ".0/24"
    except OSError:
        return "192.168.0.0/24"

# abcde prints this seconds into a rip, right after its metadata lookup:
#   Selected: #1 (Black Sabbath / The Best of Black Sabbath)
# We watch for it to fetch the cover art for the window WHILE the disc reads.
SELECTED_RE = re.compile(r"Selected: #\d+\s*\((.*?)\s*/\s*(.*?)\)")


def _ts():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def run_capture(cmd, timeout=25):
    """Run a short command, return (returncode, combined_output)."""
    try:
        p = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, timeout=timeout,
        )
        return p.returncode, p.stdout.decode("utf-8", "replace").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


# --- settings ------------------------------------------------------------
# Everything the Settings dialog can change. A missing key falls back to its
# default, so an older or short settings file can never wedge the app.
SETTINGS_DEFAULTS = {
    "version": 2,
    "drive": DRIVE_DEFAULT,
    "outdir": LIBRARY_DEFAULT,
    "logdir": LOG_DIR_DEFAULT,
    "format": "flac",          # flac | flac_mp3 | mp3 | vorbis
    "verify_flac": True,
    "paranoia": "normal",      # normal | thorough | fast
    "multidisc": "off",        # off | subfolder | sequential
    "disc_number": 0,          # 0 = not set
    "fetch_cover": True,
    "mb_contact": MB_CONTACT_DEFAULT,
    "metadata": "musicbrainz_gnudb",   # musicbrainz_gnudb | musicbrainz | gnudb | gnudb_musicbrainz
    "artwork": "caa",                  # cover-art source order (CAA is CC0)
    "source_order": "auto",            # auto | manual (auto = most reliable first)
    "eject": True,
    "keep_logs": 20,
    "share_name": "Music",
    "share_path": "",          # blank -> the output folder
    "share_readonly": True,
    "share_subnet": default_subnet(),
    "setup_done": False,       # the first-run wizard has been shown
    # --- abcde options the app did not previously expose -------------------
    "replaygain": False,       # loudness tags so albums play at one volume
    "embed_art": False,        # put the cover inside each file, not just beside it
    "playlist": False,         # write an .m3u next to the album
    "pipes": False,            # read+encode through a pipe (no temp WAVs)
    "keep_wavs": False,        # -k: keep the intermediate WAVs
    "single_file": False,      # -1: one file for the whole disc
    "low_disk": False,         # -l: low-disk-space algorithm
    "ascii_tags": False,       # -U: plain ASCII tags, no UTF-8
    "maxprocs": 0,             # -j N: encoder processes at once (0 = abcde default)
    "cd_speed": 0,             # -S N: cap the drive speed (0 = leave alone)
    "comment": "",             # -w: extra comment tag on every track
    "lookup_extra": False,     # -Q: also try cddb/cdtext after musicbrainz
    "va_format": "",           # blank -> same as the normal output format
    "normalize": False,        # -b: level every track's volume (needs a normalizer)
}

# Where metadata comes from. abcde speaks MusicBrainz (via the bundled helper)
# and the older CDDB protocol; GNUDB is the live successor to freedb.
GNUDB_URL = "http://gnudb.gnudb.org/~cddb/cddb.cgi"
METADATA_LABELS = [
    ("musicbrainz_gnudb", "MusicBrainz, then GNUDB (recommended)"),
    ("musicbrainz", "MusicBrainz only"),
    ("gnudb", "GNUDB only (freedb successor)"),
    ("gnudb_musicbrainz", "GNUDB, then MusicBrainz"),
]
METADATA_CHAINS = {
    "musicbrainz_gnudb": ["musicbrainz", "gnudb"],
    "musicbrainz": ["musicbrainz"],
    "gnudb": ["gnudb"],
    "gnudb_musicbrainz": ["gnudb", "musicbrainz"],
}

# Cover art sources, tried in order.
#
# LICENSING: only the Cover Art Archive is enabled by default. Its images come
# from MusicBrainz, which publishes them under CC0, so there is nothing to
# clear. Deezer is offered as an explicit opt-in and is NOT used unless the
# user picks it: Deezer's developer terms limit their API to personal,
# non-commercial use "within a family scope", which a publicly distributed
# application is not. The iTunes Search API is deliberately absent for the same
# reason — Apple's terms permit album art "only to promote store content and
# not for entertainment purposes", which a personal music library is not.
ARTWORK_LABELS = [
    ("caa", "Cover Art Archive only (MusicBrainz, CC0) \u2014 recommended"),
    ("caa_deezer", "Cover Art Archive, then Deezer"),
    ("deezer", "Deezer only (personal, non-commercial use)"),
]
ARTWORK_CHAINS = {
    "caa": ["caa"],
    "caa_deezer": ["caa", "deezer"],
    "deezer": ["deezer"],
}
SOURCE_NAMES = {
    "musicbrainz": "MusicBrainz",
    "gnudb": "GNUDB",
    "caa": "Cover Art Archive",
    "deezer": "Deezer",
}
SOURCE_STATS_PATH = os.path.expanduser(
    "~/.config/anvil-ripper/source-stats.json")


def metadata_chain(settings):
    """The metadata sources to try, in order, for the chosen mode."""
    return METADATA_CHAINS.get(settings.get("metadata", "musicbrainz_gnudb"),
                               METADATA_CHAINS["musicbrainz_gnudb"])


def artwork_chain(settings):
    """The cover-art sources to try, in order, for the chosen mode."""
    return ARTWORK_CHAINS.get(settings.get("artwork", "caa"),
                              ARTWORK_CHAINS["caa"])


# the cover lookup reads these; set from Settings so both the preview and the
# finish-time fetch honour the chosen sources
COVER_SOURCES = list(ARTWORK_CHAINS["caa"])
COVER_AUTO = True


def set_cover_sources(settings):
    global COVER_SOURCES, COVER_AUTO
    COVER_SOURCES = list(artwork_chain(settings))
    COVER_AUTO = settings.get("source_order", "auto") == "auto"
    return COVER_SOURCES


def order_by_reliability(kind, chain):
    """Reorder `chain` so the most reliable source is tried FIRST.

    Ranked by a Laplace-smoothed success rate, (ok + 1) / (total + 2). That puts
    a source with no data yet at 0.5 — mid-table, ABOVE one that keeps failing
    and BELOW one that keeps working — instead of assuming an unknown source is
    either best or worst. Ties break on number of attempts, then configured
    order. The whole chain is ordered, so the fallback is simply the next most
    reliable source; nothing is ever dropped.
    """
    def key(item):
        i, name = item
        ok, fail = STATS.counts(kind, name)
        rate = (ok + 1.0) / (ok + fail + 2.0)
        return (-rate, -(ok + fail), i)

    return [name for _i, name in sorted(enumerate(chain), key=key)]


class SourceStats:
    """Success/failure tallies per metadata and artwork source.

    The point is to let the user SEE which source actually works on their
    network instead of guessing — the Settings dialog shows a smiley, neutral
    or sad face plus ok/total per source. Persisted as JSON.
    """

    KINDS = ("metadata", "artwork")

    def __init__(self, path=SOURCE_STATS_PATH):
        self.path = path
        self.data = {k: {} for k in self.KINDS}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                blob = json.load(fh)
        except (OSError, ValueError):
            return
        for kind in self.KINDS:
            if isinstance(blob.get(kind), dict):
                self.data[kind] = blob[kind]

    def save(self):
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def record(self, kind, name, ok):
        """One attempt against `name`: it either returned data or it did not."""
        if kind not in self.KINDS or not name:
            return
        rec = self.data[kind].setdefault(name, {"ok": 0, "fail": 0})
        key = "ok" if ok else "fail"
        rec[key] = int(rec.get(key, 0)) + 1
        self.save()

    def counts(self, kind, name):
        rec = (self.data.get(kind) or {}).get(name) or {}
        return int(rec.get("ok", 0)), int(rec.get("fail", 0))

    def face(self, kind, name):
        """🙂 mostly works · 😐 mixed · 🙁 mostly fails · ➖ no data yet."""
        ok, fail = self.counts(kind, name)
        if ok + fail == 0:
            return "\u2796"
        rate = ok / float(ok + fail)
        if rate >= 0.75:
            return "\U0001f642"
        if rate >= 0.4:
            return "\U0001f610"
        return "\U0001f641"

    def line(self, kind, names=None):
        """'🙂 MusicBrainz 8/9   🙂 GNUDB 2/2' — only sources with data."""
        names = names if names is not None else list(self.data.get(kind, {}))
        parts = []
        for name in names:
            ok, fail = self.counts(kind, name)
            if ok + fail == 0:
                continue
            parts.append("%s %s %d/%d" % (self.face(kind, name),
                                          SOURCE_NAMES.get(name, name),
                                          ok, ok + fail))
        return "   ".join(parts)


STATS = SourceStats()


def health_text():
    """The scoreboard shown in Settings: a face + ok/total for each source."""
    md = STATS.line("metadata", ["musicbrainz", "gnudb"]) or "no data yet"
    art = (STATS.line("artwork", ["caa", "deezer"]) or "no data yet")
    return ("Metadata:  %s\nArtwork:   %s\n"
            "\U0001f642 good \u00b7 \U0001f610 mixed \u00b7 \U0001f641 poor "
            "\u00b7 shown as ok/total" % (md, art))


FORMAT_LABELS = [
    ("flac", "FLAC (lossless)"),
    ("flac_mp3", "FLAC + MP3 320"),
    ("mp3", "MP3 320"),
    ("vorbis", "Ogg Vorbis"),
]


# --------------------------------------------------------------------------
# What this machine can actually do
# --------------------------------------------------------------------------
# abcde drives far more encoders and actions than any one host has installed,
# and offering a format whose encoder is missing produces a rip that dies at
# the ENCODE step — long after the disc was read. So every optional format and
# tool-backed option is offered only when its tool is really on PATH, and the
# list is rebuilt per machine rather than hard-coded.

def have_tool(name):
    """Is this tool on PATH? Cached — the Settings dialog asks repeatedly."""
    if not name:
        return True                     # no external tool needed (wav, aiff)
    hit = _TOOL_CACHE.get(name)
    if hit is None:
        hit = shutil.which(name) is not None
        _TOOL_CACHE[name] = hit
    return hit


_TOOL_CACHE = {}

# abcde output type -> the encoder it needs (None = abcde needs no encoder)
FORMAT_TOOLS = {
    "flac": None, "mp3": "lame", "vorbis": "oggenc", "opus": "opusenc",
    "spx": "speexenc", "mpc": "mpcenc", "wv": "wavpack", "ape": "mac",
    "mp2": "twolame", "tta": "ttaenc", "m4a": "ffmpeg", "mka": "ffmpeg",
    "wav": None, "aiff": None,
}
FORMAT_NAMES = {
    "flac": "FLAC (lossless)",
    "mp3": "MP3 320",
    "vorbis": "Ogg Vorbis",
    "opus": "Opus (smallest at a given quality)",
    "spx": "Speex (speech)",
    "mpc": "Musepack",
    "wv": "WavPack (lossless)",
    "ape": "Monkey's Audio (lossless)",
    "mp2": "MP2",
    "tta": "TTA (lossless)",
    "m4a": "AAC / m4a",
    "mka": "Matroska audio",
    "wav": "WAV (uncompressed)",
    "aiff": "AIFF (uncompressed)",
}


def available_formats():
    """FORMAT_LABELS plus every optional format whose encoder is installed."""
    labels = list(FORMAT_LABELS)
    seen = {"flac", "mp3", "vorbis", "flac_mp3"}
    for fmt, tool in FORMAT_TOOLS.items():
        if fmt in seen or not have_tool(tool):
            continue
        seen.add(fmt)
        labels.append((fmt, FORMAT_NAMES.get(fmt, fmt)))
    return labels

PARANOIA_LABELS = [
    ("normal", "Normal (default)"),
    ("thorough", "Thorough \u2014 never skip (-z)"),
    ("fast", "Fast \u2014 no repair (-Z)"),
]
MULTIDISC_LABELS = [
    ("off", "Off \u2014 one folder, track numbers restart each disc"),
    ("prefixed", "Flat \u2014 disc-prefixed numbers (disc 2 = 201, 202, \u2026) + DISCNUMBER tag"),
    ("subfolder", "Disc subfolder \u2014 Disc 1/, Disc 2/ \u2026"),
]


def log_dir_of(settings):
    return os.path.expanduser(settings.get("logdir") or LOG_DIR_DEFAULT)


def load_settings():
    """All persisted choices; defaults fill in any missing key.

    A drive that no longer exists falls back to the default, so a stale
    setting can never wedge the app.
    """
    data = {}
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            data = json.load(fh) or {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    s = dict(SETTINGS_DEFAULTS)
    s.update({k: v for k, v in data.items() if k in SETTINGS_DEFAULTS})
    s["version"] = SETTINGS_DEFAULTS["version"]
    if not s.get("drive") or not os.path.exists(s["drive"]):
        s["drive"] = DRIVE_DEFAULT
    if not s.get("outdir"):
        s["outdir"] = LIBRARY_DEFAULT
    if not s.get("logdir"):
        s["logdir"] = LOG_DIR_DEFAULT
    try:
        s["disc_number"] = int(s.get("disc_number") or 0)
    except (TypeError, ValueError):
        s["disc_number"] = 0
    # a short-lived earlier key for the flat disc-prefixed mode
    if s.get("multidisc") == "sequential":
        s["multidisc"] = "prefixed"
    return s


def save_settings(settings):
    """Write the choices out atomically; failure is non-fatal."""
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(settings, fh, indent=2, sort_keys=True)
        os.replace(tmp, SETTINGS_PATH)
    except OSError:
        pass


def _outputtype(fmt):
    """The abcde OUTPUTTYPE literal for a format key.

    Every key is already abcde's own name for the type, except the combined
    FLAC+MP3 choice, which is two types in one run.
    """
    if fmt == "flac_mp3":
        return "flac,mp3"
    return fmt if fmt in FORMAT_TOOLS else "flac"


# abcde's stock mungefilename() rewrites EVERY space to "_" (see /usr/bin/abcde
# ~line 3712), so "Red Hot Chili Peppers" lands as "Red_Hot_Chili_Peppers".
# abcde sources the config AFTER defining its own copy, so defining it here wins,
# and mungetrackname/mungeartistname/mungealbumname all delegate to it. This is
# abcde's own function minus the space-to-underscore rule, so folders and files
# keep real spaces like a normal music library.
MUNGE_OVERRIDE = (
    "# Keep SPACES in folder and file names \u2014 abcde's stock mungefilename()",
    "# rewrites every space to \"_\"; this is that function minus the rule.",
    "mungefilename ()",
    "{",
    "\t" + r'''echo "$@" | sed -e 's/^\.*//' | tr -d ":><|*/\"'?[:cntrl:]"''',
    "}",
)


def _outputformat(settings):
    """The abcde OUTPUTFORMAT literal for the current settings.

    abcde 2.9.3 documents only ARTISTFILE/ALBUMFILE/TRACKFILE/TRACKNUM (plus
    GENRE/YEAR); ${ARTIST}/${ALBUM}/${TITLE} do NOT exist and expand to
    nothing, scattering untitled files in the library root. ${DISCNUMBER} is
    not documented either, but it IS a real shell variable abcde sets and it
    expands here (verified live: 'Disc ${DISCNUMBER}' -> 'Disc 2'), so it is
    safe for the disc-subfolder layout.
    """
    base = "${ARTISTFILE}/${ALBUMFILE}"
    if settings.get("multidisc") == "subfolder":
        base += "/Disc ${DISCNUMBER}"
    return base + "/${TRACKNUM} ${TRACKFILE}"


# The MusicBrainz helper, embedded so a fresh clone needs no separate install.
# The GUI writes it to MB_TOOL_PATH on first run and points abcde at it. It
# sends a real User-Agent (from the MB_UA env the GUI passes) and exits
# non-zero on a failed lookup, so abcde ABORTS rather than writing junk.
MB_TOOL_SOURCE = r'''#!/usr/bin/env python3
"""abcde-musicbrainz-tool replacement that sends a PROPER User-Agent.

abcde's stock helper sends a generic "Mojolicious (Perl)" User-Agent, which
MusicBrainz throttles with HTTP 503; the stock tool then exits 0, so abcde sees
"no matches" and silently writes untitled junk (Unknown_Artist/Unknown_Album).
This helper sends a real User-Agent (MB_UA env var), retries, and exits
NON-ZERO on a failed lookup so abcde aborts instead of writing junk. A disc that
simply is not in MusicBrainz still returns "no matches" and exits 0.

Every command except the network `data` command is handed to the real tool.
Output is byte-compatible: cddbread.<n> + mbid.<n> + asin.<n> per release.
"""

import json
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request

REAL = shutil.which("abcde-musicbrainz-tool") or "/usr/bin/abcde-musicbrainz-tool"
UA = os.environ.get("MB_UA") or "anvil-ripper/1.1.1"
WS = "https://musicbrainz.org/ws/2"


def arg_value(args, name, default=None):
    if name in args:
        i = args.index(name)
        if i + 1 < len(args):
            return args[i + 1]
    return default


def http_json(url, attempts=3, timeout=15):
    """GET json, retrying ONLY on a throttle (429/503).

    A socket timeout or DNS failure means MusicBrainz is unreachable — blocked,
    down or filtering this network. Retrying that as well (the old code retried
    every exception 5x with a 30s timeout) burned 165 seconds before abcde gave
    up, which makes the GUI look hung. Unreachable now fails in ~30s and the
    caller falls back to GNUDB.
    """
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (429, 503) and attempt < attempts - 1:
                time.sleep(min(2 ** attempt, 15))
                continue
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < 1:            # ONE quick retry, for a transient blip
                time.sleep(1)
                continue
            raise
    raise last


def credit_names(credits):
    out = ""
    for i, c in enumerate(credits or []):
        if i > 0:
            out += (credits[i - 1].get("joinphrase") or "")
        out += c.get("name") or ""
    return out


def write_cddbread(path, discid, offsets, artist, title, year, tracks, va):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# xmcd style database file\n#\n# Track frame offsets:\n")
        for off in offsets:
            fh.write("#       %d\n" % off)
        total = sum((t.get("length") or 0) for t in tracks) / 1000.0
        fh.write("#\n# Disc length: %d seconds\n#\n" % int(total))
        fh.write("# Submitted via: XXXXXX\n#\n")
        fh.write("#blues,classical,country,data,folk,jazz,newage,reggae,"
                 "rock,soundtrack,misc\n")
        fh.write("#CATEGORY=none\n")
        fh.write("DISCID=%s\n" % discid)
        fh.write("DTITLE=%s / %s\n" % (artist, title))
        fh.write("DYEAR=%s\n" % year)
        fh.write("DGENRE=\n")
        for i, t in enumerate(tracks):
            name = t.get("title") or ""
            if va:
                t_artist = credit_names((t.get("recording") or {})
                                        .get("artist-credit"))
                if t_artist:
                    fh.write("TTITLE%d=%s / %s\n" % (i, t_artist, name))
                    continue
            fh.write("TTITLE%d=%s\n" % (i, name))
        fh.write("EXTD=\n")
        for i in range(len(tracks)):
            fh.write("EXTT%d=\n" % i)
        fh.write("PLAYORDER=\n.\n")


def main():
    args = sys.argv[1:]
    cmd = arg_value(args, "--command", "id")
    if cmd != "data":
        os.execv(REAL, [REAL] + args)

    discid = arg_value(args, "--discid")
    workdir = arg_value(args, "--workdir", "/tmp")
    start = int(arg_value(args, "--start", "0") or 0)
    if not discid:
        sys.stderr.write("Discid undefined.\n")
        return 1

    url = "%s/discid/%s?inc=artists+artist-credits+recordings&fmt=json" % (
        WS, urllib.parse.quote(discid))
    try:
        data = http_json(url)
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write('MusicBrainz lookup returned an error "%s"\n' % exc)
        return 2

    if data.get("error"):
        sys.stderr.write('MusicBrainz lookup returned an error "%s"\n'
                         % data["error"])
        return 2

    offsets = data.get("offsets") or []
    releases = data.get("releases") or []
    n = start
    for rel in releases:
        media = [m for m in (rel.get("media") or [])
                 if any((d.get("id") == discid) for d in (m.get("discs") or []))]
        if not media:
            continue
        tracks = media[0].get("tracks") or []
        if not tracks:
            continue
        artist = credit_names(rel.get("artist-credit"))
        events = rel.get("release-events") or []
        year = ((events[0].get("date") or "")[:4]) if events else ""
        n += 1
        write_cddbread(os.path.join(workdir, "cddbread.%d" % n), discid,
                       offsets, artist, rel.get("title") or "", year, tracks,
                       "Various Artists" in artist)
        with open(os.path.join(workdir, "mbid.%d" % n), "w") as fh:
            fh.write(rel.get("id") or "")
        with open(os.path.join(workdir, "asin.%d" % n), "w") as fh:
            fh.write(rel.get("asin") or "")

    sys.stderr.write("abcde-musicbrainz-tool(wrapper): %d match(es) for %s\n"
                     % (n - start, discid))
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def ensure_mb_tool():
    """Write the bundled MusicBrainz helper so a fresh clone needs no install."""
    try:
        os.makedirs(os.path.dirname(MB_TOOL_PATH), exist_ok=True)
        if os.path.exists(MB_TOOL_PATH):
            try:
                with open(MB_TOOL_PATH, encoding="utf-8") as fh:
                    if fh.read() == MB_TOOL_SOURCE:
                        return True
            except OSError:
                pass
        tmp = MB_TOOL_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(MB_TOOL_SOURCE)
        os.chmod(tmp, 0o755)
        os.replace(tmp, MB_TOOL_PATH)
        return True
    except OSError:
        return False


# The app icon, embedded so a fresh clone gets it with no extra files.
APP_ICON_SVG = '''<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#3a424d"/>
      <stop offset="1" stop-color="#1a1f26"/>
    </linearGradient>
    <linearGradient id="disc" x1="0.1" y1="0" x2="0.9" y2="1">
      <stop offset="0" stop-color="#f2f5f9"/>
      <stop offset="0.45" stop-color="#c2ccd8"/>
      <stop offset="0.75" stop-color="#93a0af"/>
      <stop offset="1" stop-color="#c9d3de"/>
    </linearGradient>
    <linearGradient id="steel" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#eef3f9"/>
      <stop offset="0.45" stop-color="#aab6c4"/>
      <stop offset="1" stop-color="#5f6b79"/>
    </linearGradient>
  </defs>
  <rect x="6" y="6" width="244" height="244" rx="54" fill="url(#bg)"/>
  <circle cx="128" cy="120" r="88" fill="url(#disc)"/>
  <circle cx="128" cy="120" r="88" fill="none" stroke="#6d7987" stroke-width="2"/>
  <circle cx="128" cy="120" r="66" fill="none" stroke="#ffffff" stroke-width="1.4" opacity="0.55"/>
  <circle cx="128" cy="120" r="46" fill="none" stroke="#8b98a6" stroke-width="1.4" opacity="0.6"/>
  <path d="M52 96 A88 88 0 0 1 204 96" fill="none" stroke="#79d0c4" stroke-width="7" opacity="0.30" stroke-linecap="round"/>
  <path d="M60 154 A88 88 0 0 0 196 154" fill="none" stroke="#d68fd0" stroke-width="7" opacity="0.20" stroke-linecap="round"/>
  <g transform="translate(58,74) scale(0.79)" fill="url(#steel)" stroke="#3f4954" stroke-width="3" stroke-linejoin="round">
    <path d="M0,40 L30,22 L150,22 L178,32 L150,48 L128,48 L128,74 L164,92 L164,112 L36,112 L36,92 L72,74 L72,48 L30,48 Z"/>
  </g>
</svg>
'''


def _launcher_text():
    """A .desktop entry for this app, so the dock/app menu match the window and
    show the right icon (StartupWMClass == the window's app-id)."""
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        f"Name={APP_NAME}\n"
        "GenericName=CD Ripper\n"
        "Comment=Rip a CD into your music library\n"
        f"Exec=python3 {os.path.abspath(__file__)}\n"
        f"Icon={APP_ID}\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Audio;\n"
        "StartupNotify=true\n"
        f"StartupWMClass={APP_ID}\n"
        "Keywords=rip;cd;flac;music;\n"
    )


def ensure_assets():
    """Write the bundled icon, launcher and MB helper so a fresh clone just works."""
    ensure_mb_tool()
    wrote_icon = False
    for path in (APP_ICON_PATH, HICOLOR_ICON_PATH):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(APP_ICON_SVG)
                wrote_icon = True
        except OSError:
            pass
    # launcher in ~/.local/share/applications so the dock and app menu can match
    # the running window (by app-id / StartupWMClass) and show the icon
    try:
        os.makedirs(DESKTOP_DIR, exist_ok=True)
        text = _launcher_text()
        cur = None
        if os.path.exists(LAUNCHER_PATH):
            try:
                with open(LAUNCHER_PATH, encoding="utf-8") as fh:
                    cur = fh.read()
            except OSError:
                cur = None
        if cur != text:
            with open(LAUNCHER_PATH, "w", encoding="utf-8") as fh:
                fh.write(text)
    except OSError:
        pass
    if wrote_icon:
        # refresh the theme cache so the icon name resolves without a re-login
        try:
            subprocess.run(["gtk-update-icon-cache", "-f", "-t", ICON_THEME_DIR],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=15)
        except Exception:  # noqa: BLE001
            pass
    return APP_ICON_PATH


def button_icon(btn, name):
    """Attach a themed toolbar icon to a button (icon + label)."""
    try:
        btn.set_image(Gtk.Image.new_from_icon_name(name, Gtk.IconSize.BUTTON))
        btn.set_always_show_image(True)
        btn.set_image_position(Gtk.PositionType.LEFT)
    except Exception:  # noqa: BLE001
        pass
    return btn


def write_abcde_conf(settings, disc_number=None, method=None, path=None):
    """Generate the abcde config (default ~/.abcde.conf) from the settings.

    Written from Python so the exact bytes \u2014 especially the single-quoted
    OUTPUTFORMAT \u2014 never pass through a shell and get mangled. The GUI always
    passes RIP_OUTPUTDIR, so a hand-run abcde still lands in the saved folder.

    `method` forces the metadata source for this file ("musicbrainz"/"gnudb");
    the default comes from settings["metadata"]. `path` writes elsewhere \u2014 the
    GNUDB fallback run writes a temp config and passes it with abcde -c.
    """
    fmt = settings.get("format", "flac")
    ensure_mb_tool()  # make sure the bundled metadata helper exists
    par = settings.get("paranoia", "normal")
    par_opts = {"normal": "", "thorough": "-z", "fast": "-Z"}.get(par, "")
    outdir = settings.get("outdir") or LIBRARY_DEFAULT
    if method is None:
        method = settings.get("metadata", "musicbrainz_gnudb")
    if method == "musicbrainz_gnudb":
        method = "musicbrainz"  # the fallback is driven by the app, not abcde
    lines = [
        "# abcde config \u2014 GENERATED by %s." % APP_NAME,
        "# Change these in the app's Settings dialog; manual edits are",
        "# overwritten the next time a rip starts.",
        'OUTPUTDIR="${RIP_OUTPUTDIR:-%s}"' % outdir,
        "OUTPUTTYPE=%s" % _outputtype(fmt),
    ]
    if method == "gnudb":
        # GNUDB is the live successor to freedb (freedb.org closed in 2020);
        # abcde's built-in CDDBURL still points at that dead host.
        lines += [
            "CDDBMETHOD=cddb",
            'CDDBURL="%s"' % GNUDB_URL,
            "CDDBPROTO=6",
            'HELLOINFO="%s@%s"' % (os.environ.get("USER") or "user",
                                   socket.gethostname() or "localhost"),
        ]
    else:
        lines += [
            "CDDBMETHOD=musicbrainz",
            "MUSICBRAINZ=%s" % MB_TOOL_PATH,
        ]
    lines += [
        "EJECTCD=%s" % ("y" if settings.get("eject", True) else "n"),
        "PADTRACKS=y",
    ]
    if fmt in ("flac", "flac_mp3"):
        lines.append("FLACOPTS=%s" % ("'-V'" if settings.get("verify_flac", True)
                                      else "''"))
    if fmt in ("mp3", "flac_mp3"):
        lines.append("MP3ENCODERSYNTAX=lame")
        lines.append("MP3OPTS='-b 320'")
    if par_opts:
        lines.append("CDPARANOIAOPTS='%s'" % par_opts)
    if settings.get("multidisc") == "subfolder" and disc_number:
        lines.append('DISCNUMBER="%s"' % disc_number)
    lines.append("# <Artist>/<Album>[/Disc N]/NN Title.flac")
    lines.append("OUTPUTFORMAT='%s'" % _outputformat(settings))
    lines.append("VAOUTPUTFORMAT='%s'"
                 % (settings.get("va_format") or _outputformat(settings)))

    # --- optional abcde behaviour, all off unless asked for ----------------
    # Only REAL abcde config variables are set here (checked against
    # /usr/bin/abcde): ACTIONS, MAXPROCS, PLAYLISTFORMAT, ONETRACKOUTPUTFORMAT,
    # COMMENT, KEEPWAVS, BATCHNORM. Options that abcde only accepts as
    # command-line flags (-B -P -U -l -k -1 -j -S -w -b -Q) are passed on the
    # command line instead — setting them here as variables would be silently
    # ignored, which is exactly the kind of quiet no-op that hides a bug.
    actions = ["cddb", "read"]
    if settings.get("embed_art"):
        # -B embeds art, so abcde must fetch some first. The ordinary artwork
        # path does NOT go through here: the app fetches and writes cover.jpg
        # itself, and abcde's own default action list has no getalbumart.
        actions.append("getalbumart")
        actions.append("embedalbumart")
    if settings.get("replaygain"):
        actions.append("replaygain")
    actions += ["encode", "tag", "move"]
    if settings.get("playlist"):
        actions.append("playlist")
    actions.append("clean")
    # Only override abcde's own default when something extra was asked for.
    # Emitting ACTIONS unconditionally would silently replace the default
    # list — and abcde changes it between versions.
    if actions != ["cddb", "read", "encode", "tag", "move", "clean"]:
        lines.append("ACTIONS=%s" % ",".join(actions))
    if settings.get("playlist"):
        # one playlist per album, named after the album, inside its own folder
        lines.append('PLAYLISTFORMAT="${OUTPUTDIR}/${ARTISTFILE}/${ALBUMFILE}/'
                     '${ALBUMFILE}.m3u"')
    if settings.get("single_file"):
        # -1 writes the whole disc to one file, whose name comes from this
        lines.append("ONETRACKOUTPUTFORMAT='${OUTPUTDIR}/${ARTISTFILE}/"
                     "${ALBUMFILE}/${ALBUMFILE}.${OUTPUT}'")
    if settings.get("maxprocs"):
        lines.append("MAXPROCS=%d" % int(settings["maxprocs"]))
    if settings.get("keep_wavs"):
        lines.append("KEEPWAVS=y")
    if settings.get("normalize"):
        lines.append("BATCHNORM=y")
    if settings.get("comment"):
        lines.append("COMMENT=%s" % _shq(settings["comment"]))
    lines.append("PAGER=cat")
    lines.extend(MUNGE_OVERRIDE)
    text = "\n".join(lines) + "\n"
    try:
        target = path or ABCDE_CONF
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)  # e.g. ~/.config/<app>/ may not exist yet
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, target)
        return True
    except OSError:
        return False


def write_share_setup(settings):
    """Stage a double-click Desktop launcher that (re)creates the SMB share.

    The share config lives under /etc and needs root, and the agent/user hold
    no password on the rip host \u2014 so this is delivered as a launcher he runs
    once. The launcher writes a DROP-IN (never edits the main smb.conf body),
    backs up smb.conf, validates with testparm and restores on failure.
    """
    name = settings.get("share_name") or "Music"
    path = settings.get("share_path") or settings.get("outdir") or LIBRARY_DEFAULT
    readonly = "yes" if settings.get("share_readonly", True) else "no"
    subnet = settings.get("share_subnet") or default_subnet()
    script = "\n".join([
        "#!/bin/bash",
        "# %s share setup \u2014 generated by %s." % (APP_NAME, APP_NAME),
        "# Double-click to run; it will ask for your password once.",
        '[ "$(id -u)" -ne 0 ] && exec sudo bash "$0" "$@"',
        "set -e",
        'RUN_USER="${SUDO_USER:-$(id -un)}"',
        'SHARE_NAME=%s' % _shq(name),
        'SHARE_PATH=%s' % _shq(path),
        'READONLY=%s' % _shq(readonly),
        'SUBNET=%s' % _shq(subnet),
        'DROPIN=/etc/samba/smb.conf.d/%s.conf' % APP_ID,
        'echo "== %s share setup =="' % APP_NAME,
        'mkdir -p "$SHARE_PATH"',
        'chown "$RUN_USER":"$RUN_USER" "$SHARE_PATH" 2>/dev/null || true',
        'mkdir -p /etc/samba/smb.conf.d',
        'STAMP=$(date +%Y%m%d-%H%M%S)',
        'cp -a /etc/samba/smb.conf "/etc/samba/smb.conf.bak-$STAMP"',
        'cat > "$DROPIN" <<CONF',
        "[global]",
        "   hosts allow = $SUBNET 127.0.0.1",
        "   hosts deny = 0.0.0.0/0",
        "[$SHARE_NAME]",
        "   path = $SHARE_PATH",
        "   comment = Audio CD rips (FLAC)",
        "   browseable = yes",
        "   read only = $READONLY",
        "   guest ok = yes",
        "   force user = $RUN_USER",
        "   create mask = 0644",
        "   directory mask = 0755",
        "CONF",
        'grep -q "smb.conf.d/\\*.conf" /etc/samba/smb.conf || '
        "sed -i '1i include = /etc/samba/smb.conf.d/*.conf' /etc/samba/smb.conf",
        'if ! testparm -s >/dev/null 2>&1; then',
        '  echo "testparm rejected the config \u2014 restoring the backup."',
        '  cp -a "/etc/samba/smb.conf.bak-$STAMP" /etc/samba/smb.conf',
        '  rm -f "$DROPIN"',
        "  exit 1",
        "fi",
        'ufw allow from "$SUBNET" to any port 137,138 proto udp || true',
        'ufw allow from "$SUBNET" to any port 139,445 proto tcp || true',
        "systemctl restart smbd nmbd",
        'echo',
        'echo "Done. Share [$SHARE_NAME] -> $SHARE_PATH  (read only = $READONLY)"',
        'echo "Reachable as \\\\\\\\$(hostname)\\\\$SHARE_NAME from Windows."',
        'echo "Linux:   smb://$(hostname)/$SHARE_NAME"',
    ]) + "\n"
    desktop = os.path.expanduser("~/Desktop/%s-share-setup.desktop" % APP_ID)
    sh_path = os.path.expanduser("~/%s-share-setup.sh" % APP_ID)
    try:
        os.makedirs(os.path.dirname(desktop), exist_ok=True)
        with open(sh_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        os.chmod(sh_path, 0o755)
        with open(desktop, "w", encoding="utf-8") as fh:
            fh.write(
                "[Desktop Entry]\nType=Application\n"
                "Name=%s Share Setup\n"
                "Comment=Create the Music SMB share (asks for your password once)\n"
                "Exec=gnome-terminal --title=\"%s Share Setup\" -- "
                "bash -lc '%s; echo; read -n1 -p \"Press a key to close\"'\n"
                "Terminal=false\nIcon=network-workgroup\n"
                "Categories=System;\n" % (APP_NAME, APP_NAME, sh_path))
        os.chmod(desktop, 0o755)
        run_capture(["gio", "set", desktop, "metadata::trusted", "true"])
        return desktop
    except OSError as exc:
        return f"ERROR: {exc}"


def _shq(text):
    """Single-quote a value for the generated shell script."""
    return "'" + str(text).replace("'", "'\\''") + "'"


def list_optical_drives():
    """Every optical (type 'rom') block device, e.g. ['/dev/sr0'].

    Falls back to globbing /dev/sr* when lsblk is unavailable.
    """
    drives = []
    rc, out = run_capture(
        ["/usr/bin/env", "sh", "-c",
         "lsblk -dn -o NAME,TYPE | awk '$2==\"rom\"{print \"/dev/\"$1}'"],
        timeout=15)
    if rc == 0:
        drives = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not drives:
        drives = sorted(glob.glob("/dev/sr*"))
    return drives


def discid_from_probe(probe):
    """Pull the disc id (first token of cd-discid's output) out of a probe blob."""
    for line in reversed((probe or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        first = line.split()[0]
        # a disc id is an 8-char hex string; skip lsblk rows like 'sr0'
        if len(first) >= 8 and all(c in "0123456789abcdef" for c in first.lower()):
            return first
    return None


FAIL_WATCH_MS = 2000          # how often to poll abcde's errors file
READTRACK_RE = re.compile(r"^readtrack-(\d+)")

# A track that FAILS (cdparanoia returns an error) is recorded by abcde in its
# errors file and caught by the failure watch. A track that STALLS never errors
# at all: the drive stops delivering data and cdparanoia blocks forever, so the
# errors file stays empty and nothing notices. cdparanoia writes the track WAV
# continuously while it reads, so a WAV that has not grown for STALL_MS means
# the drive is wedged mid-read. That file-growth test is the only reliable
# signal — the process sits in state 'D' during NORMAL reads too.
STALL_MS = 90_000


def newest_track_wav(workdir):
    """The track WAV abcde is writing right now (newest one in its work dir)."""
    if not workdir:
        return None
    cands = glob.glob(os.path.join(workdir, "track*.wav"))
    if not cands:
        return None
    try:
        return max(cands, key=os.path.getmtime)
    except OSError:
        return cands[0]


SWEEP_MIN_AGE_S = 300  # a work dir touched within this window counts as LIVE


def workdir_in_use(path, freshness=True):
    """True if a rip is still using this abcde work dir.

    NEVER sweep or wipe a work dir whose rip is alive: the reader is writing
    its WAVs into it, and deleting it out from under the run makes every
    remaining track fail. Observed: a reopened window's startup sweep deleted
    a live rip's ~/abcde.<discid>, so a 13-track disc died 4 tracks in.

    Two signals, either is enough:
      * a process with the dir path in its command line (cdparanoia/flac
        children carry the full output path);
      * `freshness` only: a file inside it modified within SWEEP_MIN_AGE_S —
        a rip briefly has no child between tracks, and the WAV is rewritten
        continuously, so the newest file's mtime betrays a live read.
    """
    target = os.path.abspath(path).rstrip("/")
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        pids = []
    for pid in pids:
        try:
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if target in cmd:
            return True
    if not freshness:
        return False
    newest = 0.0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(root, f)))
            except OSError:
                pass
    return bool(newest) and (time.time() - newest) < SWEEP_MIN_AGE_S


def sweep_stale_workdirs(keep=None):
    """Delete abcde work dirs left behind by an aborted rip.

    abcde removes its ~/abcde.<discid> dir on a clean exit but leaves it behind
    when a rip is killed or a track stalls and the process is ejected — so they
    accumulate, tens of MB each. Returns (count, bytes_freed). A dir whose rip
    is STILL RUNNING is skipped (see workdir_in_use).
    """
    n = 0
    freed = 0
    for p in glob.glob(os.path.expanduser("~/abcde.*")):
        if not os.path.isdir(p) or (keep and os.path.abspath(p) == os.path.abspath(keep)):
            continue
        if workdir_in_use(p):
            continue
        try:
            size = sum(os.path.getsize(os.path.join(root, f))
                       for root, _dirs, files in os.walk(p) for f in files)
            shutil.rmtree(p)
            n += 1
            freed += size
        except OSError:
            pass
    return n, freed


def newest_abcde_workdir():
    """abcde's per-disc work dir (~/abcde.<discid>) — the most recently touched."""
    cands = [p for p in glob.glob(os.path.expanduser("~/abcde.*"))
             if os.path.isdir(p)]
    if not cands:
        return None
    try:
        return max(cands, key=os.path.getmtime)
    except OSError:
        return cands[0]


def read_abcde_errors(workdir):
    """The failed-step lines abcde has recorded so far.

    abcde writes e.g. `readtrack-09: cdparanoia returned code 73` into
    <workdir>/errors the MOMENT a read fails, but only prints the file when the
    whole disc is done. Polling it is therefore the only way to know about a bad
    track while the disc is still in the drive.
    """
    if not workdir:
        return []
    try:
        with open(os.path.join(workdir, "errors"),
                  encoding="utf-8", errors="replace") as fh:
            return [ln.strip() for ln in fh if ln.strip()]
    except OSError:
        return []


def truncate_abcde_errors(discid=None):
    """Empty abcde's failure list so a RETRY starts from a clean slate.

    abcde APPENDS to <workdir>/errors and only prints it once the disc is done.
    A failure left over from the first attempt would otherwise (a) re-trigger
    the bad-track dialog the instant the retry starts, and (b) make a retry that
    actually SUCCEEDED still look like it failed.
    """
    home = os.path.expanduser("~")
    pats = ([os.path.join(home, f"abcde.{discid}*")] if discid
            else [os.path.join(home, "abcde.*")])
    n = 0
    for pat in pats:
        for d in glob.glob(pat):
            p = os.path.join(d, "errors")
            if os.path.isfile(p):
                try:
                    open(p, "w").close()
                    n += 1
                except OSError:
                    pass
    return n


def clear_stale_workdirs(discid=None):
    """Remove abcde's leftover working dir(s) so a rip always starts clean.

    abcde keeps a per-disc work dir (~/abcde.<discid>) and RESUMES from it on
    the next run, silently skipping tracks it thinks are already done. Left
    behind by an interrupted/aborted rip, that makes a 'fresh' rip jump
    straight to the last incomplete track. Wipe it before every rip.
    """
    home = os.path.expanduser("~")
    pats = ([os.path.join(home, f"abcde.{discid}*")] if discid
            else [os.path.join(home, "abcde.*")])
    removed = []
    for pat in pats:
        for path in glob.glob(pat):
            if os.path.isdir(path) and not workdir_in_use(path, freshness=False):
                try:
                    shutil.rmtree(path)
                    removed.append(path)
                except OSError:
                    pass
    return removed


# ---------------------------------------------------------------- cover art
def http_get(url, timeout=30, attempts=4, backoff=3):
    """GET with backoff.

    MusicBrainz answers HTTP 503 {"error": "The MusicBrainz web server is
    currently busy. Please try again later."} under load — a single attempt
    makes a transient outage look like "no artwork exists". Retry 429/503 (and
    plain network errors) with a growing pause; 404 is final.
    """
    last = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": MB_UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (429, 503) and attempt < attempts - 1:
                time.sleep(backoff * (attempt + 1))
                continue
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < attempts - 1:
                time.sleep(2)
                continue
            raise
    if last is not None:
        raise last
    raise RuntimeError(f"GET failed: {url}")


def _is_mb_discid(text):
    return bool(text) and len(text) == 28 and all(
        c.isalnum() or c in "._-" for c in text)


def musicbrainz_discid(device=None, attempts=2, per_attempt_timeout=5):
    """MusicBrainz DiscID of the disc in the drive, via libdiscid.

    The 8-hex id from cd-discid is the CDDB id and is REJECTED by the
    MusicBrainz web service ("Invalid discid"); the MB id is a 28-char base64
    string. Must be read while the disc is still in the drive — abcde ejects
    it when the rip finishes. Retries: a disc that has only just been loaded is
    often not ready on the first attempt.

    NOTE: on this class of slim drive (e.g. PLDS DU8AESH) it ALWAYS fails and burns the entire
    budget timing out (measured ~39s), so it is no longer called on the rip or
    cover-art hot paths — see _prepare_rip. Kept, time-boxed tightly, for
    drives where it genuinely works.
    """
    device = device or DRIVE_DEFAULT
    for attempt in range(attempts):
        rc, out = run_capture(
            ["perl", "-MMusicBrainz::DiscID", "-e",
             'my $d = MusicBrainz::DiscID->new(); '
             'if ($d->read("' + device + '")) { print $d->id }'],
            timeout=per_attempt_timeout)
        if rc == 0:
            for token in reversed((out or "").split()):
                if _is_mb_discid(token):
                    return token
        if attempt < attempts - 1:
            time.sleep(1)
    return None


def tags_from_flac(album_dir):
    """(ARTIST, ALBUM) from the album's own FLAC tags.

    The FOLDER names are sanitised by abcde (spaces -> underscores, so
    `Orange_Goblin/Coup_de_Grace`), and an underscored name finds NOTHING in a
    MusicBrainz search. Always prefer the real tags.
    """
    try:
        names = sorted(os.listdir(album_dir))
    except OSError:
        return None, None
    for name in names:
        if not name.lower().endswith(".flac"):
            continue
        rc, out = run_capture(
            ["metaflac", "--show-tag=ARTIST", "--show-tag=ALBUM",
             os.path.join(album_dir, name)], timeout=20)
        if rc != 0:
            continue
        artist = album = None
        for line in out.splitlines():
            if line.startswith("ARTIST="):
                artist = line.split("=", 1)[1].strip()
            elif line.startswith("ALBUM="):
                album = line.split("=", 1)[1].strip()
        if artist or album:
            return artist, album
    return None, None


def _norm(text):
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def _read_tag(path, tag):
    """One tag value from a FLAC or Ogg file, or None."""
    low = path.lower()
    if low.endswith(".flac"):
        rc, out = run_capture(["metaflac", "--show-tag=" + tag, path], timeout=20)
    elif low.endswith((".ogg", ".oga")):
        rc, out = run_capture(["vorbiscomment", "-l", path], timeout=20)
    else:
        return None
    if rc != 0:
        return None
    for line in out.splitlines():
        if line.upper().startswith(tag.upper() + "="):
            return line.split("=", 1)[1].strip()
    return None


def _write_albumartist(path, value):
    """Set (replacing) ALBUMARTIST on a FLAC or Ogg file. True on success."""
    low = path.lower()
    if low.endswith(".flac"):
        rc, _ = run_capture(["metaflac", "--remove-tag=ALBUMARTIST",
                             "--set-tag=ALBUMARTIST=" + value, path], timeout=30)
    elif low.endswith((".ogg", ".oga")):
        rc, _ = run_capture(["vorbiscomment", "-w", "-t",
                             "ALBUMARTIST=" + value, path], timeout=30)
    else:
        return False
    return rc == 0


def stamp_albumartist(album_dir):
    """Give every track in a finished album an ALBUMARTIST tag.

    Players group a library by ALBUMARTIST when it is present, and fall back to
    ARTIST when it is not. So a disc whose metadata spells the artist
    differently from the rest of the library ("Prodigy" next to "The Prodigy")
    splits into two artists in every player, and correcting the folder name
    alone does not fix it. abcde never writes ALBUMARTIST, so the ripper does.

    The value is the album's own ARTIST, and only when EVERY track agrees on
    it. A disc that disagrees is a genuine various-artists release, where the
    album artist is a judgement call this must not invent — it is left alone
    and reported instead. Idempotent: a file already carrying the right value
    is untouched. Returns (checked, tagged, skipped_va).
    """
    try:
        names = sorted(os.listdir(album_dir))
    except OSError:
        return 0, 0, False
    tracks = [os.path.join(album_dir, n) for n in names
              if n.lower().endswith((".flac", ".ogg", ".oga"))]
    if not tracks:
        return 0, 0, False

    artists = {}
    for path in tracks:
        artist = _read_tag(path, "ARTIST")
        if artist:
            artists.setdefault(artist, []).append(path)
    if len(artists) != 1:
        # nothing tagged, or a real various-artists disc: do not guess
        return len(tracks), 0, bool(artists)

    albumartist, paths = next(iter(artists.items()))
    tagged = 0
    for path in paths:
        if _read_tag(path, "ALBUMARTIST") == albumartist:
            continue
        if _write_albumartist(path, albumartist):
            tagged += 1
    return len(tracks), tagged, False


def _release_matches(rel, artist, album):
    credit = "".join(c.get("name", "") for c in rel.get("artist-credit", [])
                     if isinstance(c, dict))
    return (_norm(rel.get("title")) == _norm(album)
            and _norm(credit) == _norm(artist))


def mb_releases_for_discid(mbdiscid):
    """Every MusicBrainz release carrying this disc id."""
    url = ("https://musicbrainz.org/ws/2/discid/"
           + urllib.parse.quote(mbdiscid)
           + "?inc=artists+release-groups&fmt=json")
    try:
        return json.loads(http_get(url, timeout=MB_COVER_TIMEOUT,
                                   attempts=MB_SEARCH_ATTEMPTS,
                                   backoff=MB_SEARCH_BACKOFF)
                          .decode("utf-8", "replace")).get("releases", [])
    except Exception:  # noqa: BLE001
        return []


def mb_search_releases(artist, album, limit=5):
    """Fallback when the disc id gives nothing (disc re-pressed, re-release)."""
    query = f'release:"{album}" AND artist:"{artist}"'
    url = ("https://musicbrainz.org/ws/2/release/?query="
           + urllib.parse.quote(query) + f"&fmt=json&limit={limit}")
    try:
        return json.loads(http_get(url, timeout=MB_COVER_TIMEOUT,
                                   attempts=MB_SEARCH_ATTEMPTS,
                                   backoff=MB_SEARCH_BACKOFF)
                          .decode("utf-8", "replace")).get("releases", [])
    except Exception:  # noqa: BLE001
        return []


def cover_bytes(mbid, timeout=30):
    """Front cover art for a release MBID, or None. CAA 404s are normal."""
    for size in COVER_SIZES:
        try:
            data = http_get(
                f"https://coverartarchive.org/release/{mbid}/{size}",
                timeout=min(timeout, MB_COVER_TIMEOUT),
                attempts=MB_COVER_ATTEMPTS)
        except Exception:  # noqa: BLE001
            continue
        if data[:2] == b"\xff\xd8":  # JPEG magic; guards against an HTML error page
            return data
    return None


def album_dir_from_files(listing):
    """The album folder = directory holding the first .flac abcde just wrote."""
    for line in (listing or "").splitlines():
        path = line.strip()
        if path.lower().endswith(".flac"):
            return os.path.dirname(path)
    return None


def newest_album_dir(library=LIBRARY_DEFAULT):
    """Most recently written Album folder (Artist/Album) under `library`."""
    best, best_m = None, -1.0
    for root, _dirs, files in os.walk(library):
        if any(f.lower().endswith(".flac") for f in files):
            try:
                m = os.path.getmtime(root)
            except OSError:
                continue
            if m > best_m:
                best, best_m = root, m
    return best


def _cover_candidate_mbids(mbdiscid=None, artist=None, album=None):
    """Release MBIDs worth trying for cover art: exact artist/album match first."""
    seen, candidates = set(), []
    if mbdiscid:
        rels = mb_releases_for_discid(mbdiscid)
        exact = ([r for r in rels if _release_matches(r, artist, album)]
                 if (artist or album) else [])
        for rel in exact + rels:  # exact artist/album match first
            rid = rel.get("id")
            if rid and rid not in seen:
                seen.add(rid)
                candidates.append(rid)
    if artist and album:
        for rel in mb_search_releases(artist, album):
            rid = rel.get("id")
            if rid and rid not in seen:
                seen.add(rid)
                candidates.append(rid)
    return candidates[:8]


def deezer_cover(artist, album, timeout=15):
    """Cover art from Deezer's keyless public API — NOT MetaBrainz.

    Used when MusicBrainz / Cover Art Archive has nothing, or is unreachable
    (e.g. MetaBrainz rate-limiting this IP). Returns JPEG bytes or None.
    """
    query = 'artist:"%s" album:"%s"' % (artist, album)
    url = ("https://api.deezer.com/search/album?q="
           + urllib.parse.quote(query) + "&limit=5")
    try:
        data = json.loads(http_get(url, timeout=timeout, attempts=2)
                          .decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None
    for item in (data.get("data") or []):
        for key in ("cover_xl", "cover_big", "cover_medium"):
            img_url = item.get(key)
            if not img_url:
                continue
            try:
                img = http_get(img_url, timeout=timeout, attempts=1)
            except Exception:  # noqa: BLE001
                continue
            if img[:2] == b"\xff\xd8":  # JPEG magic
                return img
    return None


def find_cover(mbdiscid=None, artist=None, album=None):
    """Resolve (jpeg_bytes, source) for the album, or (None, None).

    Sources are tried in the order chosen in Settings (COVER_SOURCES):
    MusicBrainz / Cover Art Archive by default (release-specific art, CC0),
    optionally followed by Deezer if the user opts in — a non-MetaBrainz
    source so a MusicBrainz outage or IP block no longer means no artwork at
    all. Every attempt is tallied in STATS. `source` is the release MBID for
    CAA, else the source name.

    Nothing is written to disk — this is used both to PREVIEW the art in the
    window while a rip runs and, via attach_cover, to stamp it on the finished
    album folder.
    """
    sources = (order_by_reliability("artwork", COVER_SOURCES)
               if COVER_AUTO else list(COVER_SOURCES))
    deadline = time.time() + COVER_BUDGET_S
    if "caa" in sources:
        mbid, data = None, None
        try:
            for mbid in _cover_candidate_mbids(mbdiscid, artist, album):
                if time.time() > deadline:
                    break
                data = cover_bytes(mbid)
                if data:
                    break
        except Exception:  # noqa: BLE001
            data = None
        STATS.record("artwork", "caa", bool(data))
        if data:
            return data, mbid
    if artist and album:
        for key, fetch in (("deezer", deezer_cover),):
            if key not in sources:
                continue
            try:
                data = fetch(artist, album)
            except Exception:  # noqa: BLE001
                data = None
            STATS.record("artwork", key, bool(data))
            if data:
                return data, SOURCE_NAMES.get(key, key)
    return None, None


def set_folder_icon(folder, cover):
    """Make `cover` the folder's icon in MODERN Nautilus.

    Nautilus 50 does not read the freedesktop `.directory` convention at all --
    its binary contains no reference to ".directory" -- it takes a folder's
    custom icon from GVFS metadata. Best effort: no `gio` just means the folder
    keeps its default icon.
    """
    try:
        return subprocess.call(
            ["gio", "set", "-t", "string", folder,
             "metadata::custom-icon", "file://" + cover],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    except OSError:
        return False


def repair_album_icons(settings):
    """Re-stamp the folder icon on every album that has art.

    The icon is normally set at the moment the artwork is written, so an album
    whose cover arrived from an older build — or was copied into the library by
    hand — is left with artwork but a plain folder icon, and nothing ever
    notices. This walks the library and re-stamps them all. Idempotent.

    Returns (checked, fixed, failed).
    """
    root = settings.get("outdir") or LIBRARY_DEFAULT
    checked = fixed = failed = 0
    if not os.path.isdir(root):
        return 0, 0, 0
    for dirpath, _dirnames, filenames in os.walk(root):
        cover = None
        for cand in ("cover.jpg", "folder.jpg"):
            if cand in filenames:
                cover = os.path.join(dirpath, cand)
                break
        if not cover:
            continue
        checked += 1
        if set_folder_icon(dirpath, cover):
            fixed += 1
        else:
            failed += 1
    return checked, fixed, failed


def _write_cover_files(album_dir, data):
    """Stamp the artwork on the album folder.

    cover.jpg   - the artwork (media players pick this up by convention)
    folder.jpg  - Windows Explorer uses this as the folder thumbnail
    .directory  - Icon= for file managers that honour it (Thunar, Dolphin)
    plus the GVFS metadata that modern Nautilus actually reads (see above).
    """
    cover = os.path.join(album_dir, "cover.jpg")
    with open(cover, "wb") as fh:
        fh.write(data)
    with open(os.path.join(album_dir, "folder.jpg"), "wb") as fh:
        fh.write(data)
    with open(os.path.join(album_dir, ".directory"), "w") as fh:
        fh.write(f"[Desktop Entry]\nIcon={cover}\n")
    set_folder_icon(album_dir, cover)


def attach_cover(album_dir, mbdiscid=None, artist=None, album=None):
    """Fetch the album cover and make it the album folder's icon.

    Writes into the album folder:
      cover.jpg   - the artwork (media players pick this up by convention)
      folder.jpg  - Windows Explorer uses this as the folder thumbnail
      .directory  - Icon= for file managers that honour it (Thunar, Dolphin)
      + GVFS metadata::custom-icon, which is what modern Nautilus reads

    Returns a short summary string, or None when no artwork could be found.
    """
    if not os.path.isdir(album_dir):
        return None
    # Prefer the real FLAC tags: the folder names are sanitised (spaces become
    # underscores) and an underscored artist/album finds nothing on MusicBrainz.
    tag_artist, tag_album = tags_from_flac(album_dir)
    if not artist:
        artist = tag_artist or os.path.basename(
            os.path.dirname(album_dir)).replace("_", " ")
    if not album:
        album = tag_album or os.path.basename(album_dir).replace("_", " ")

    data, source = find_cover(mbdiscid, artist, album)
    if not data:
        return None
    _write_cover_files(album_dir, data)
    return (f"{len(data) // 1024} KB cover.jpg + folder.jpg + .directory "
            f"(source: {source})")


# ------------------------------------------------------- share redacted logs
# A user hitting a fault cannot hand over a raw log: it carries their home
# folder, user name, host name, network addresses and the tracks they own.
# This produces ONE text file, scrubbed of every personal identifier but
# keeping everything needed to diagnose a fault -- the session banner, abcde's
# full output, exit codes, SCSI/media errors, versions, timings, source-health
# counters and the generated abcde config. Album and track names are KEPT on
# purpose so a metadata or artwork lookup can be reproduced; nothing that
# identifies the PERSON or their network survives.
REDACT_NOTE = (
    "This copy was REDACTED on the machine that produced it, so no personal\n"
    "detail leaves the computer. Placeholders:\n"
    "  <home>  your home folder (and everything under it)\n"
    "  <user>  your login name        <host>  this computer's name\n"
    "  <ip>    network addresses      <mac>   hardware addresses\n"
    "  <email> any e-mail address\n"
    "Album and track names are KEPT on purpose so a lookup or artwork fault\n"
    "can be reproduced. Read it through before sending if that matters.\n")


def _redaction_pairs():
    """(compiled pattern, replacement) built from THIS machine's identity.

    Nothing is hard-coded, so the file carries no name of its own. Ordered so
    the home folder (a whole path) is replaced before the host and banner
    rules that could otherwise leave fragments behind.
    """
    home = os.path.expanduser("~")
    host = (socket.gethostname() or "").strip()
    short = host.split(".")[0]
    pairs = [
        (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
         "<email>"),
        (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<ip>"),
        (re.compile(r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b"), "<mac>"),
    ]
    if home and home not in ("/", "/root"):
        pairs.append((re.compile(re.escape(home)), "<home>"))
    if host:
        pairs.append((re.compile(r"\b" + re.escape(host) + r"\b", re.I),
                      "<host>"))
    if short and short != host:
        pairs.append((re.compile(r"\b" + re.escape(short) + r"\b", re.I),
                      "<host>"))
    # the run-log banner's "host/user : <host> / <name>" tail (host already
    # scrubbed above), plus any "force user <name>" echoed by a share step
    pairs.append((re.compile(r"(host/user\s*:\s*\S+\s*/\s*)\S+"),
                  r"\1<user>"))
    pairs.append((re.compile(r"((?:force\s+user|user=)\s*)\S+"), r"\1<user>"))
    return pairs


def redact_text(text, pairs=None):
    """Apply every redaction rule to `text`."""
    for pat, rep in (pairs if pairs is not None else _redaction_pairs()):
        text = pat.sub(rep, text)
    return text


def _system_summary(settings):
    """Versions, tools and drives -- the machine facts a fault needs."""
    out = [
        "platform : %s" % platform.platform(),
        "python   : %s" % sys.version.split()[0],
    ]
    try:
        out.append("gtk      : %d.%d.%d" % (
            Gtk.get_major_version(), Gtk.get_minor_version(),
            Gtk.get_micro_version()))
    except Exception:  # noqa: BLE001
        pass
    out.append("flatpak  : %s" % ("yes" if in_flatpak() else "no"))
    out.append("session  : %s" % (os.environ.get("XDG_SESSION_TYPE")
                                  or ("x11" if os.environ.get("DISPLAY")
                                      else "?")))
    rc, txt = run_capture(["abcde", "-v"], timeout=10)
    out.append("abcde    : %s" % (txt.strip().splitlines()[0]
                                  if txt.strip() else "not found (rc=%s)" % rc))
    for tool in ("cdparanoia", "cd-discid", "flac", "lame", "metaflac",
                 "eject", "gio"):
        out.append("%-9s: %s" % (tool, shutil.which(tool) or "MISSING"))
    rc, txt = run_capture(["lsblk", "-dn", "-o", "NAME,SIZE,TYPE,RM"],
                          timeout=10)
    out.append("block devices:\n%s" % (txt or "(lsblk returned nothing)"))
    return "\n".join(out)


def _file_if_exists(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _recent_logs(logdir, limit=3, max_bytes=600000):
    """The newest `limit` run logs, newest first, capped to `max_bytes`."""
    try:
        names = sorted(f for f in os.listdir(logdir)
                       if f.startswith("rip-") and f.endswith(".log"))
    except OSError:
        return []
    out, total = [], 0
    for name in reversed(names[-limit:]):  # newest first
        text = _file_if_exists(os.path.join(logdir, name))
        if text is None:
            continue
        if total + len(text) > max_bytes:
            text = text[:max(0, max_bytes - total)] + "\n[... truncated ...]\n"
        total += len(text)
        out.append((name, text))
    return out


def build_diagnostics(settings):
    """The whole redacted diagnostics bundle as one string."""
    pairs = _redaction_pairs()
    # The app's own name can share a word with the host name (e.g. the host
    # "anvil" inside "Anvil CD Ripper"), so the host rule would rewrite it to
    # "<host> CD Ripper" and the shared file would read as broken. Shield the
    # name with a sentinel while the scrubbers run, then put it back.
    _name = APP_NAME
    _sentinel = "\x00APPNAME\x00"

    def scrub(t):
        return redact_text(t.replace(_name, _sentinel), pairs).replace(
            _sentinel, _name)

    settings = settings or {}
    logdir = log_dir_of(settings)
    bar = "=" * 68
    doc = [
        scrub("%s - diagnostics bundle" % APP_NAME),
        "Generated : %s" % time.strftime("%Y-%m-%d %H:%M:%S %z"),
        scrub("App       : %s v%s" % (APP_NAME, APP_VERSION)),
        "",
        bar, "HOW TO SHARE THIS", bar, REDACT_NOTE.strip(),
        "", bar, "SYSTEM", bar, scrub(_system_summary(settings)),
        "", bar, "SETTINGS (settings.json)", bar,
        scrub(json.dumps(settings, indent=2, sort_keys=True)),
    ]
    conf = _file_if_exists(ABCDE_CONF)
    if conf is not None:
        doc += ["", bar, "GENERATED abcde CONFIG (%s)"
                % os.path.basename(ABCDE_CONF), bar, scrub(conf)]
    stats = _file_if_exists(SOURCE_STATS_PATH)
    if stats is not None:
        doc += ["", bar, "SOURCE HEALTH (source-stats.json)", bar,
                scrub(stats)]
    logs = _recent_logs(logdir)
    if logs:
        doc += ["", bar, "RUN LOGS (newest %d of %s)"
                % (len(logs), scrub(logdir)), bar]
        for name, text in logs:
            doc += ["", "----- %s -----" % name, scrub(text)]
    else:
        doc += ["", "(no run logs found under %s)" % scrub(logdir)]
    return "\n".join(doc) + "\n"


def export_diagnostics(settings, dest_dir=None):
    """Write the redacted bundle and return the path it landed at.

    Default location is the Desktop (easiest for the user to find and attach)
    falling back to the home folder. One file, no terminal step.
    """
    text = build_diagnostics(settings)
    if not dest_dir:
        desk = os.path.join(os.path.expanduser("~"), "Desktop")
        dest_dir = desk if os.path.isdir(desk) else os.path.expanduser("~")
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except OSError:
        pass
    path = os.path.join(dest_dir, "anvil-ripper-diagnostics-%s.txt"
                        % time.strftime("%Y%m%d-%H%M%S"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


class SessionLog:
    """Append-only run log with a stable 'latest.log' pointer."""

    def __init__(self, logdir=LOG_DIR_DEFAULT, keep_logs=20):
        self.dir = os.path.expanduser(logdir or LOG_DIR_DEFAULT)
        self.keep = max(1, int(keep_logs or 20))
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, time.strftime("rip-%Y%m%d-%H%M%S.log"))
        self.fh = open(self.path, "w", buffering=1)  # line-buffered
        latest = os.path.join(self.dir, "latest.log")
        try:
            if os.path.islink(latest) or os.path.exists(latest):
                os.remove(latest)
            os.symlink(os.path.basename(self.path), latest)
        except OSError:
            pass
        self._rotate()

    def _rotate(self):
        try:
            logs = sorted(f for f in os.listdir(self.dir)
                          if f.startswith("rip-") and f.endswith(".log"))
            for old in logs[:-self.keep]:
                try:
                    os.remove(os.path.join(self.dir, old))
                except OSError:
                    pass
        except OSError:
            pass

    def write(self, text):
        try:
            self.fh.write(text if text.endswith("\n") else text + "\n")
        except (OSError, ValueError):
            pass

    def section(self, text):
        self.write("")
        self.write(f"===== {text} =====")

    def close(self):
        try:
            self.fh.flush()
            self.fh.close()
        except (OSError, ValueError):
            pass


def in_flatpak():
    """True when running inside a Flatpak sandbox.

    The SMB share config lives under /etc and needs root on the HOST, which a
    sandbox cannot reach — so the share step is always staged as a launcher the
    user double-clicks rather than applied in-process.
    """
    return os.path.exists("/.flatpak-info")


class SetupWizard(Gtk.Dialog):
    """First-run setup: library folder, log folder, and the network share.

    Shown once on a fresh install. Every choice is also editable later in
    Settings — the network share in particular can be skipped now and turned on
    at any time, so nobody who does not want LAN playback is ever blocked.
    """

    def __init__(self, parent, settings):
        super().__init__(title="%s — first-time setup" % APP_NAME,
                         transient_for=parent, modal=True)
        self.set_default_size(680, 640)
        self.settings = dict(settings)
        self.out = dict(settings)
        self.add_buttons("Skip for now", Gtk.ResponseType.CANCEL,
                         "Save and start", Gtk.ResponseType.OK)
        self.w = {}
        self._build()
        self.connect("response", self._on_response)

    # ------------------------------------------------------------- helpers
    @staticmethod
    def _heading(box, text):
        lbl = Gtk.Label()
        lbl.set_markup("<b>%s</b>" % GLib.markup_escape_text(text))
        lbl.set_xalign(0)
        lbl.set_margin_top(12)
        box.pack_start(lbl, False, False, 0)

    @staticmethod
    def _body(box, text):
        lbl = Gtk.Label()
        lbl.set_markup("<small>%s</small>" % GLib.markup_escape_text(text))
        lbl.set_xalign(0)
        lbl.set_line_wrap(True)
        lbl.set_max_width_chars(74)
        box.pack_start(lbl, False, False, 0)

    def _path_row(self, grid, r, label, key, current):
        lbl = Gtk.Label(label=label)
        lbl.set_xalign(0)
        grid.attach(lbl, 0, r, 1, 1)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        entry = Gtk.Entry()
        entry.set_text(current)
        entry.set_width_chars(32)
        btn = Gtk.Button(label="Choose…")

        def choose(*_):
            dlg = Gtk.FileChooserDialog(
                title="Choose a folder", transient_for=self,
                action=Gtk.FileChooserAction.SELECT_FOLDER)
            dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL,
                            "Use this folder", Gtk.ResponseType.OK)
            try:
                dlg.set_current_folder(os.path.expanduser(entry.get_text()))
            except Exception:  # noqa: BLE001
                pass
            resp = dlg.run()
            chosen = dlg.get_filename()
            dlg.destroy()
            if resp == Gtk.ResponseType.OK and chosen:
                entry.set_text(chosen)

        btn.connect("clicked", choose)
        box.pack_start(entry, True, True, 0)
        box.pack_start(btn, False, False, 0)
        grid.attach(box, 1, r, 1, 1)
        self.w[key] = entry

    # --------------------------------------------------------------- build
    def _build(self):
        area = self.get_content_area()
        area.set_spacing(6)
        area.set_margin_start(18)
        area.set_margin_end(18)
        area.set_margin_top(14)
        area.set_margin_bottom(14)

        head = Gtk.Label()
        head.set_markup("<big><b>Welcome to %s</b></big>"
                        % GLib.markup_escape_text(APP_NAME))
        head.set_xalign(0)
        area.pack_start(head, False, False, 0)
        self._body(area, "Two quick questions before your first disc. "
                         "Everything here can be changed later in Settings.")

        # ---- 1. where the music goes ----------------------------------
        self._heading(area, "1.  Where should ripped music be saved?")
        g = Gtk.Grid(column_spacing=12, row_spacing=6)
        g.set_halign(Gtk.Align.FILL)
        area.pack_start(g, False, False, 0)
        self._path_row(g, 0, "Music library", "outdir",
                       self.settings.get("outdir") or LIBRARY_DEFAULT)
        self._path_row(g, 1, "Log files", "logdir",
                       self.settings.get("logdir") or LOG_DIR_DEFAULT)
        self._body(area, "Each album is filed as <library>/Artist/Album/ and "
                         "gets its cover art applied automatically.")

        # ---- 2. the network share -------------------------------------
        self._heading(area, "2.  Share the library on your network?")
        self._body(area, "Lets another machine — a Windows PC, a phone, a "
                         "media player — play the music. It asks for your "
                         "password once, to add the share to the system.")
        self.w["share_on"] = Gtk.RadioButton.new_with_label_from_widget(
            None, "Yes — set up the share")
        self.w["share_on"].set_halign(Gtk.Align.START)
        area.pack_start(self.w["share_on"], False, False, 0)
        self.w["share_off"] = Gtk.RadioButton.new_with_label_from_widget(
            self.w["share_on"],
            "Skip for now — I can turn it on later in Settings")
        self.w["share_off"].set_halign(Gtk.Align.START)
        area.pack_start(self.w["share_off"], False, False, 0)

        sg = Gtk.Grid(column_spacing=12, row_spacing=6)
        sg.set_halign(Gtk.Align.FILL)
        area.pack_start(sg, False, False, 0)

        lbl = Gtk.Label(label="Share name")
        lbl.set_xalign(0)
        sg.attach(lbl, 0, 0, 1, 1)
        entry = Gtk.Entry()
        entry.set_width_chars(24)
        entry.set_text(self.settings.get("share_name") or "Music")
        sg.attach(entry, 1, 0, 1, 1)
        self.w["share_name"] = entry

        lbl = Gtk.Label(label="Shared folder (blank = the library)")
        lbl.set_xalign(0)
        sg.attach(lbl, 0, 1, 1, 1)
        entry = Gtk.Entry()
        entry.set_width_chars(24)
        entry.set_text(self.settings.get("share_path") or "")
        sg.attach(entry, 1, 1, 1, 1)
        self.w["share_path"] = entry

        chk = Gtk.CheckButton(
            label="Read-only (untick to allow deleting from the client)")
        chk.set_halign(Gtk.Align.START)
        chk.set_active(bool(self.settings.get("share_readonly", True)))
        sg.attach(chk, 0, 2, 2, 1)
        self.w["share_ro"] = chk

        lbl = Gtk.Label(label="LAN subnet")
        lbl.set_xalign(0)
        sg.attach(lbl, 0, 3, 1, 1)
        entry = Gtk.Entry()
        entry.set_width_chars(24)
        entry.set_text(self.settings.get("share_subnet") or default_subnet())
        sg.attach(entry, 1, 3, 1, 1)
        self.w["share_subnet"] = entry

        hint = Gtk.Label()
        hint.set_xalign(0)
        hint.get_style_context().add_class("dim-label")
        sg.attach(hint, 0, 4, 2, 1)
        self.w["share_hint"] = hint

        self._share_widgets = [self.w["share_name"], self.w["share_path"],
                               self.w["share_ro"], self.w["share_subnet"],
                               hint]

        def _upd_hint(*_):
            nm = self.w["share_name"].get_text().strip() or "Music"
            hint.set_text("Windows: %s\nLinux:   %s"
                          % (smb_unc_path(nm), smb_url_path(nm)))
        self.w["share_name"].connect("changed", _upd_hint)
        _upd_hint()

        self.w["share_on"].connect("toggled", self._sync_share)
        self._sync_share()

    def _sync_share(self, *_):
        on = self.w["share_on"].get_active()
        for wid in self._share_widgets:
            wid.set_sensitive(on)

    # -------------------------------------------------------------- result
    def _collect(self):
        out = dict(self.out)
        out["outdir"] = self.w["outdir"].get_text().strip() or LIBRARY_DEFAULT
        out["logdir"] = self.w["logdir"].get_text().strip() or LOG_DIR_DEFAULT
        out["share_name"] = self.w["share_name"].get_text().strip() or "Music"
        out["share_path"] = self.w["share_path"].get_text().strip()
        out["share_readonly"] = self.w["share_ro"].get_active()
        out["share_subnet"] = (self.w["share_subnet"].get_text().strip()
                               or default_subnet())
        out["setup_done"] = True
        return out

    def _on_response(self, _dlg, resp):
        if resp != Gtk.ResponseType.OK:
            # "Skip for now": keep the defaults but do not ask again — the
            # Settings dialog can re-run this wizard at any time.
            self.out["setup_done"] = True
            return
        self.out = self._collect()
        if self.w["share_on"].get_active():
            try:
                self.out["_share_msg"] = write_share_setup(self.out)
            except Exception as exc:  # noqa: BLE001
                self.out["_share_msg"] = "ERROR: %s" % exc


class SettingsDialog(Gtk.Dialog):
    """The Settings window.

    Paths, output format/quality, multi-disc handling, cover art, the SMB
    share and behaviour. Applying saves to settings.json, regenerates
    ~/.abcde.conf and hands the new dict back to the main window.
    """

    def __init__(self, parent, settings, on_apply):
        super().__init__(title="Settings", transient_for=parent, modal=True)
        self.set_default_size(660, 780)
        self.settings = dict(settings)
        self.on_apply = on_apply
        self.add_buttons("Restore Defaults", 1,
                         "Cancel", Gtk.ResponseType.CANCEL,
                         "Apply", Gtk.ResponseType.OK)
        self.w = {}
        self._build()
        self._fill(self.settings)
        self.connect("response", self._on_response)

    # ------------------------------------------------------------- helpers
    def _heading(self, box, text):
        lbl = Gtk.Label()
        lbl.set_markup("<b>%s</b>" % GLib.markup_escape_text(text))
        lbl.set_xalign(0)
        box.pack_start(lbl, False, False, 0)

    def _grid(self, box):
        g = Gtk.Grid(column_spacing=12, row_spacing=6)
        g.set_halign(Gtk.Align.FILL)
        box.pack_start(g, False, False, 0)
        return g

    @staticmethod
    def _lab(grid, r, text):
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        lbl.get_style_context().add_class("dim-label")
        grid.attach(lbl, 0, r, 1, 1)

    @staticmethod
    def _set_combo(combo, choices, key):
        for i, (k, _lbl) in enumerate(choices):
            if k == key:
                combo.set_active(i)
                return
        combo.set_active(0)

    @staticmethod
    def _combo_key(combo, choices):
        i = combo.get_active()
        return choices[i][0] if 0 <= i < len(choices) else choices[0][0]

    def _path_row(self, grid, r, label, key, current):
        self._lab(grid, r, label)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        entry = Gtk.Entry()
        entry.set_text(current)
        entry.set_width_chars(34)
        btn = Gtk.Button(label="Choose\u2026")

        def choose(*_):
            dlg = Gtk.FileChooserDialog(
                title="Choose a folder", transient_for=self,
                action=Gtk.FileChooserAction.SELECT_FOLDER)
            dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL,
                            "Use this folder", Gtk.ResponseType.OK)
            try:
                dlg.set_current_folder(os.path.expanduser(entry.get_text()))
            except Exception:  # noqa: BLE001
                pass
            resp = dlg.run()
            chosen = dlg.get_filename()
            dlg.destroy()
            if resp == Gtk.ResponseType.OK and chosen:
                entry.set_text(chosen)

        btn.connect("clicked", choose)
        box.pack_start(entry, True, True, 0)
        box.pack_start(btn, False, False, 0)
        grid.attach(box, 1, r, 1, 1)
        self.w[key] = entry

    def _combo_row(self, grid, r, label, key, choices):
        self._lab(grid, r, label)
        combo = Gtk.ComboBoxText()
        for _k, lbl in choices:
            combo.append_text(lbl)
        grid.attach(combo, 1, r, 1, 1)
        self.w[key] = combo

    def _check_row(self, grid, r, key, text):
        chk = Gtk.CheckButton(label=text)
        chk.set_halign(Gtk.Align.START)
        grid.attach(chk, 0, r, 2, 1)
        self.w[key] = chk

    # -------------------------------------------------------------- build
    def _build(self):
        area = self.get_content_area()
        area.set_spacing(8)
        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        area.pack_start(sw, True, True, 0)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_border_width(12)
        sw.add(box)

        self._heading(box, "Paths")
        g = self._grid(box)
        self._path_row(g, 0, "Output / library folder", "outdir",
                       self.settings.get("outdir", LIBRARY_DEFAULT))
        self._path_row(g, 1, "Log folder (next launch)", "logdir",
                       log_dir_of(self.settings))

        self._heading(box, "Format & quality")
        g = self._grid(box)
        self._combo_row(g, 0, "Format", "format", available_formats())
        self._check_row(g, 1, "verify", "Verify each FLAC as it is written (-V)")
        self._combo_row(g, 2, "cdparanoia level", "paranoia", PARANOIA_LABELS)

        self._heading(box, "Multi-disc")
        g = self._grid(box)
        self._combo_row(g, 0, "Handling", "multidisc", MULTIDISC_LABELS)
        self._lab(g, 1, "This disc is number")
        spin = Gtk.SpinButton.new_with_range(0, 99, 1)
        spin.set_tooltip_text("Which disc of the set is in the drive")
        g.attach(spin, 1, 1, 1, 1)
        self.w["disc"] = spin

        # --- abcde's own options, previously unreachable from the GUI -------
        # Anything whose tool is missing from this machine is not shown at all:
        # a setting that silently cannot work is worse than no setting.
        self._heading(box, "Library extras (abcde)")
        g = self._grid(box)
        r = 0
        if have_tool("metaflac"):
            self._check_row(g, r, "replaygain",
                            "ReplayGain \u2014 store loudness tags so every album "
                            "plays at the same volume")
            r += 1
        self._check_row(g, r, "embed_art",
                        "Embed the cover art inside each file (-B), not just "
                        "beside it")
        r += 1
        self._check_row(g, r, "playlist", "Write an .m3u playlist per album")
        r += 1
        self._check_row(g, r, "pipes",
                        "Pipe read \u2192 encode (-P): faster, and no large temp "
                        "WAV files")
        r += 1
        self._check_row(g, r, "keep_wavs", "Keep the intermediate WAV files (-k)")
        r += 1
        self._check_row(g, r, "single_file",
                        "Whole CD as one file (-1) instead of one per track")
        r += 1
        self._check_row(g, r, "low_disk",
                        "Low-disk-space algorithm (-l) for a nearly full drive")
        r += 1
        self._check_row(g, r, "ascii_tags",
                        "Plain ASCII tags, no UTF-8 (-U) for older players")
        r += 1
        if have_tool("normalize-audio") or have_tool("normalize"):
            self._check_row(g, r, "normalize",
                            "Normalize volume (-b): level every track "
                            "(permanent, unlike ReplayGain)")
            r += 1
        self._check_row(g, r, "lookup_extra",
                        "Also try the older lookup services after MusicBrainz")
        r += 1
        self._lab(g, r, "Encoder processes (-j)")
        spin = Gtk.SpinButton.new_with_range(0, 16, 1)
        spin.set_tooltip_text("0 = let abcde decide. More than 1 encodes "
                              "several tracks at once.")
        g.attach(spin, 1, r, 1, 1)
        self.w["maxprocs"] = spin
        r += 1
        self._lab(g, r, "Limit drive speed (-S)")
        spin = Gtk.SpinButton.new_with_range(0, 72, 4)
        spin.set_tooltip_text("0 = leave the drive alone. A lower speed can "
                              "help a disc that keeps erroring.")
        g.attach(spin, 1, r, 1, 1)
        self.w["cd_speed"] = spin
        r += 1
        self._lab(g, r, "Comment tag (-w)")
        entry = Gtk.Entry()
        entry.set_width_chars(30)
        entry.set_tooltip_text("Added to every track. Leave blank for none.")
        g.attach(entry, 1, r, 1, 1)
        self.w["comment"] = entry
        r += 1
        self._lab(g, r, "Various-artists format")
        entry = Gtk.Entry()
        entry.set_width_chars(30)
        entry.set_tooltip_text("Folder layout for a compilation disc. Blank = "
                               "the same as a normal album.")
        g.attach(entry, 1, r, 1, 1)
        self.w["va_format"] = entry

        self._heading(box, "Cover art & metadata")
        g = self._grid(box)
        self._check_row(g, 0, "cover", "Fetch cover art automatically")
        self._lab(g, 1, "MusicBrainz contact")
        entry = Gtk.Entry()
        entry.set_width_chars(30)
        g.attach(entry, 1, 1, 1, 1)
        self.w["mb_contact"] = entry
        self._combo_row(g, 2, "Metadata source", "metadata", METADATA_LABELS)
        self._combo_row(g, 3, "Cover art source", "artwork", ARTWORK_LABELS)
        self._check_row(g, 4, "source_auto",
                        "Prefer the most reliable source (use the scores below)")

        # --- its own section so the scores are actually noticed ------------
        self._heading(box, "Source reliability")
        g = self._grid(box)
        self.w["health"] = Gtk.Label()
        self.w["health"].set_xalign(0)
        self.w["health"].set_line_wrap(True)
        self.w["health"].set_selectable(True)
        g.attach(self.w["health"], 0, 0, 2, 1)

        self._heading(box, "SMB share (LAN)")
        g = self._grid(box)
        self._lab(g, 0, "Share name")
        entry = Gtk.Entry()
        entry.set_width_chars(24)
        g.attach(entry, 1, 0, 1, 1)
        self.w["share_name"] = entry
        self._path_row(g, 1, "Shared folder (blank = output)", "share_path",
                       self.settings.get("share_path", ""))
        self._check_row(g, 2, "share_ro",
                        "Read-only (untick to allow deleting from the client)")
        self._lab(g, 3, "LAN subnet")
        entry = Gtk.Entry()
        entry.set_width_chars(24)
        g.attach(entry, 1, 3, 1, 1)
        self.w["share_subnet"] = entry
        hint = Gtk.Label()
        hint.set_xalign(0)
        hint.get_style_context().add_class("dim-label")
        g.attach(hint, 0, 4, 2, 1)

        def _upd_hint(*_):
            nm = self.w["share_name"].get_text().strip() or "Music"
            hint.set_text("Windows: %s\nLinux:   %s"
                          % (smb_unc_path(nm), smb_url_path(nm)))
        self.w["share_name"].connect("changed", _upd_hint)
        _upd_hint()

        share_btn = Gtk.Button(label="Write share setup to Desktop\u2026")
        share_btn.set_tooltip_text(
            "Stages a double-click launcher that (re)creates the SMB share \u2014 "
            "you run it once and it asks for your password")
        share_btn.connect("clicked", self._on_write_share)
        box.pack_start(share_btn, False, False, 0)

        setup_btn = Gtk.Button(label="Run the first-time setup again…")
        setup_btn.set_tooltip_text(
            "Re-opens the wizard that asks where music and logs go, and "
            "offers the network share")
        setup_btn.connect("clicked", self._on_run_setup)
        box.pack_start(setup_btn, False, False, 0)

        repair_btn = Gtk.Button(label="Repair album artwork icons")
        repair_btn.set_tooltip_text(
            "Re-stamp the folder icon on every album that has cover art — "
            "fixes albums whose artwork was added by an older version")
        repair_btn.connect("clicked", self._on_repair_icons)
        box.pack_start(repair_btn, False, False, 0)
        self.w["repair_btn"] = repair_btn

        diag_btn = Gtk.Button(label="Export redacted logs to share\u2026")
        diag_btn.set_tooltip_text(
            "Write ONE text file to your Desktop holding the run logs, the "
            "config and your system details \u2014 your home folder, user name, "
            "host name, IP/MAC and e-mail are replaced with placeholders "
            "first, so the file is safe to send for troubleshooting")
        diag_btn.connect("clicked", self._on_share_logs)
        box.pack_start(diag_btn, False, False, 0)
        self.w["diag_btn"] = diag_btn

        self._heading(box, "Behaviour")
        g = self._grid(box)
        self._check_row(g, 0, "eject", "Eject the disc when finished")
        self._lab(g, 1, "Keep last N logs")
        spin = Gtk.SpinButton.new_with_range(1, 500, 1)
        g.attach(spin, 1, 1, 1, 1)
        self.w["keep_logs"] = spin

    # --------------------------------------------------------------- fill
    def _fill(self, s):
        self.w["outdir"].set_text(s.get("outdir", LIBRARY_DEFAULT))
        self.w["logdir"].set_text(log_dir_of(s))
        self._set_combo(self.w["format"], available_formats(),
                        s.get("format", "flac"))
        self.w["verify"].set_active(bool(s.get("verify_flac", True)))
        self._set_combo(self.w["paranoia"], PARANOIA_LABELS,
                        s.get("paranoia", "normal"))
        self._set_combo(self.w["multidisc"], MULTIDISC_LABELS,
                        s.get("multidisc", "off"))
        self.w["disc"].set_value(int(s.get("disc_number") or 0))
        self.w["cover"].set_active(bool(s.get("fetch_cover", True)))
        self.w["mb_contact"].set_text(s.get("mb_contact", MB_CONTACT_DEFAULT))
        self._set_combo(self.w["metadata"], METADATA_LABELS,
                        s.get("metadata", "musicbrainz_gnudb"))
        self._set_combo(self.w["artwork"], ARTWORK_LABELS,
                        s.get("artwork", "caa"))
        self.w["source_auto"].set_active(
            s.get("source_order", "auto") == "auto")
        self.w["health"].set_text(health_text())
        self.w["share_name"].set_text(s.get("share_name", "Music"))
        self.w["share_path"].set_text(s.get("share_path", ""))
        self.w["share_ro"].set_active(bool(s.get("share_readonly", True)))
        self.w["share_subnet"].set_text(s.get("share_subnet", default_subnet()))
        self.w["eject"].set_active(bool(s.get("eject", True)))
        self.w["keep_logs"].set_value(int(s.get("keep_logs", 20) or 20))
        # the optional abcde widgets — absent when their tool is missing
        for key in ("replaygain", "embed_art", "playlist", "pipes", "keep_wavs",
                    "single_file", "low_disk", "ascii_tags", "normalize",
                    "lookup_extra"):
            w = self.w.get(key)
            if w is not None:
                w.set_active(bool(s.get(key, False)))
        for key in ("maxprocs", "cd_speed"):
            w = self.w.get(key)
            if w is not None:
                w.set_value(int(s.get(key) or 0))
        for key in ("comment", "va_format"):
            w = self.w.get(key)
            if w is not None:
                w.set_text(s.get(key) or "")

    def _collect(self):
        s = dict(self.settings)
        s["outdir"] = (os.path.expanduser(self.w["outdir"].get_text().strip())
                       or LIBRARY_DEFAULT)
        s["logdir"] = (os.path.expanduser(self.w["logdir"].get_text().strip())
                       or LOG_DIR_DEFAULT)
        s["format"] = self._combo_key(self.w["format"], available_formats())
        s["verify_flac"] = self.w["verify"].get_active()
        s["paranoia"] = self._combo_key(self.w["paranoia"], PARANOIA_LABELS)
        s["multidisc"] = self._combo_key(self.w["multidisc"], MULTIDISC_LABELS)
        s["disc_number"] = int(self.w["disc"].get_value())
        s["fetch_cover"] = self.w["cover"].get_active()
        s["mb_contact"] = (self.w["mb_contact"].get_text().strip()
                           or SETTINGS_DEFAULTS["mb_contact"])
        s["metadata"] = self._combo_key(self.w["metadata"], METADATA_LABELS)
        s["artwork"] = self._combo_key(self.w["artwork"], ARTWORK_LABELS)
        s["source_order"] = ("auto" if self.w["source_auto"].get_active()
                             else "manual")
        s["share_name"] = (self.w["share_name"].get_text().strip() or "Music")
        s["share_path"] = os.path.expanduser(self.w["share_path"].get_text().strip())
        s["share_readonly"] = self.w["share_ro"].get_active()
        s["share_subnet"] = (self.w["share_subnet"].get_text().strip()
                             or default_subnet())
        s["eject"] = self.w["eject"].get_active()
        s["keep_logs"] = int(self.w["keep_logs"].get_value())
        # optional abcde behaviour. A widget is absent when its tool is missing,
        # so read it defensively and fall back to the stored default.
        def _chk(key):
            w = self.w.get(key)
            return w.get_active() if w is not None else bool(s.get(key))
        for key in ("replaygain", "embed_art", "playlist", "pipes", "keep_wavs",
                    "single_file", "low_disk", "ascii_tags", "normalize",
                    "lookup_extra"):
            s[key] = _chk(key)
        for key in ("maxprocs", "cd_speed"):
            w = self.w.get(key)
            s[key] = int(w.get_value()) if w is not None else int(s.get(key) or 0)
        for key in ("comment", "va_format"):
            w = self.w.get(key)
            s[key] = (w.get_text().strip() if w is not None
                      else (s.get(key) or ""))
        return s

    def _on_write_share(self, *_):
        result = write_share_setup(self._collect())
        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.INFO,
            buttons=Gtk.ButtonsType.OK, text="Share setup staged")
        if str(result).startswith("ERROR"):
            dlg.format_secondary_text(str(result))
        else:
            dlg.format_secondary_text(
                "A launcher is on the Desktop: \u201c%s Share Setup\u201d.\n"
                "Double-click it to create/update the share \u2014 it asks for your "
                "password once.\n\nScript: %s" % (APP_NAME, result))
        dlg.run()
        dlg.destroy()

    def _on_run_setup(self, *_):
        """Re-open the first-run wizard; its answers feed this dialog."""
        wiz = SetupWizard(self, self._collect())
        wiz.show_all()
        resp = wiz.run()
        got = dict(wiz.out)
        wiz.destroy()
        if resp != Gtk.ResponseType.OK:
            return
        msg = got.pop("_share_msg", None)
        self._fill(got)
        self.on_apply(self._collect())
        if msg:
            dlg = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK, text="Share setup staged")
            if str(msg).startswith("ERROR"):
                dlg.format_secondary_text(str(msg))
            else:
                dlg.format_secondary_text(
                    "A launcher is on the Desktop. Double-click it once to "
                    "create the share — it asks for your password.\n\n"
                    "Script: %s" % msg)
            dlg.run()
            dlg.destroy()

    def _on_repair_icons(self, *_):
        """Re-stamp the folder icon on every album that has artwork.

        Runs off the main loop because it shells out to `gio` per album.
        """
        settings = self._collect()
        btn = self.w.get("repair_btn")
        if btn:
            btn.set_sensitive(False)
            btn.set_label("Repairing…")

        def done(res, err):
            if btn:
                btn.set_sensitive(True)
                btn.set_label("Repair album artwork icons")
            dlg = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK, text="Album artwork icons")
            if err is not None:
                dlg.format_secondary_text("Repair failed: %s" % err)
            else:
                checked, fixed, failed = res
                dlg.format_secondary_text(
                    "Checked %d album folder(s) with artwork.\n"
                    "Re-stamped %d icon(s).%s"
                    % (checked, fixed,
                       "" if not failed else
                       "\n%d could not be stamped." % failed))
            dlg.run()
            dlg.destroy()
            return False

        def work():
            err = None
            res = (0, 0, 0)
            try:
                res = repair_album_icons(settings)
            except Exception as exc:  # noqa: BLE001
                err = exc
            GLib.idle_add(done, res, err)

        threading.Thread(target=work, daemon=True).start()

    def _on_share_logs(self, *_):
        """Write a redacted diagnostics bundle off the main loop.

        Everything identifying the person (home folder, user, host, IP/MAC,
        e-mail) is replaced before the file is written, so the user can hand
        it over without exposing themselves.
        """
        settings = self._collect()
        btn = self.w.get("diag_btn")
        if btn:
            btn.set_sensitive(False)
            btn.set_label("Writing\u2026")

        def done(path, err):
            if btn:
                btn.set_sensitive(True)
                btn.set_label("Export redacted logs to share\u2026")
            dlg = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=(Gtk.MessageType.ERROR if err is not None
                              else Gtk.MessageType.INFO),
                buttons=Gtk.ButtonsType.OK,
                text=("Export failed" if err is not None
                      else "Redacted logs written"))
            if err is not None:
                dlg.format_secondary_text(str(err))
            else:
                dlg.format_secondary_text(
                    "Saved a redacted copy to:\n%s\n\n"
                    "Send that ONE file for troubleshooting. Your home "
                    "folder, user name, host name, IP/MAC and e-mail are "
                    "replaced with placeholders; album and track names are "
                    "kept so a lookup problem can be reproduced." % path)
            dlg.run()
            dlg.destroy()
            return False

        def work():
            err, path = None, None
            try:
                path = export_diagnostics(settings)
            except Exception as exc:  # noqa: BLE001
                err = exc
            GLib.idle_add(done, path, err)

        threading.Thread(target=work, daemon=True).start()

    def _on_response(self, _dlg, resp):
        if resp == 1:  # Restore Defaults
            self._fill(SETTINGS_DEFAULTS)
            self.stop_emission_by_name("response")
            return
        if resp == Gtk.ResponseType.OK:
            self.on_apply(self._collect())


class RipperWindow(Gtk.Window):
    def __init__(self, log):
        super().__init__(title=APP_NAME)
        self.log_obj = log
        self.set_default_size(740, 640)
        self.set_border_width(12)
        self.proc = None
        self.reader_id = None
        self.pulse_id = None
        self.kill_id = None
        self.rip_start = None
        self.stopping = False
        self.reset_pending = False
        self.mb_discid = None
        self.probing = False
        self.busy = False
        self.rip_output = []
        self.cover_shown = False   # cover preview already kicked off for this disc
        self.cover_ok = False      # artwork is currently displayed in the window
        self.prep_id = None        # GLib ticker id for the prepare phase
        self.prep_start = None
        self.prep_stage = "starting"
        self.settings = load_settings()
        self.drive = self.settings["drive"]
        self.outdir = self.settings["outdir"]
        self.disc_number = self.settings.get("disc_number", 0)
        self.mb_ua = set_mb_ua(self.settings.get("mb_contact"))
        set_cover_sources(self.settings)
        self.rip_chain = []           # metadata sources to try, in order
        self.rip_method = "musicbrainz"
        self._lookup_done = False     # abcde matched a release this run
        self._pending = ""            # partial output line (for the noise filter)
        self._swallow_answer = False
        self.workdir = None           # abcde's per-disc work dir for this run
        self.resume_pending = False   # retry after a bad track: keep the work dir
        self._seen_failures = set()   # tracks we have already offered to retry
        self._fail_watch_id = None
        self._fail_dialog_open = False
        self._stall_wav = None        # track WAV the stall watchdog is watching
        self._stall_size = -1         # its size at the last poll
        self._stall_since = None      # when that size last CHANGED
        self._stall_dialog_open = False
        self._loading = True
        self._build_ui()
        self._populate_drives()
        self._loading = False
        self.connect("delete-event", self.on_delete)
        self.connect("destroy", self.on_destroy)
        self._write_banner()
        self._refresh_source_health()
        self._setup_shortcuts()
        GLib.idle_add(self.check_disc)

    # ---------------------------------------------------------------- log
    def log(self, text, to_file=True):
        """Show in the window AND write to the run log."""
        self.buf.insert(self.buf.get_end_iter(), text)
        mark = self.buf.create_mark(None, self.buf.get_end_iter(), False)
        self.textview.scroll_mark_onscreen(mark)
        if to_file:
            self.log_obj.write(text.rstrip("\n"))

    # abcde prints these two questions and then answers them ITSELF when
    # non-interactive (INTERACTIVE=n) — that is the stray "n" in the output. It
    # reads like the app is waiting for input, so the WINDOW hides them; the log
    # file still receives every raw byte.
    NOISE_PROMPTS = ("Edit selected CDDB data [y/N]?",
                     "Is the CD multi-artist [y/N]?")

    def _show_output(self, text):
        """Buffer abcde's output, hide its cosmetic self-prompts from the window,
        and always write the raw bytes to the log file."""
        self.log_obj.write(text.rstrip("\n"))
        self._pending += text
        if "\n" not in self._pending:
            return
        parts = self._pending.split("\n")
        self._pending = parts.pop()          # keep the partial last line
        kept = []
        for line in parts:
            clean, was_prompt = line, False
            for prompt in self.NOISE_PROMPTS:
                if prompt in clean:
                    was_prompt = True
                    clean = clean.replace(prompt, "")
            if was_prompt and not clean.strip():
                self._swallow_answer = True  # abcde's own answer comes next
                continue
            if self._swallow_answer and clean.strip() in ("n", "N"):
                self._swallow_answer = False
                continue
            self._swallow_answer = False
            kept.append(clean)
        if kept:
            out = "\n".join(kept) + "\n"
            self.buf.insert(self.buf.get_end_iter(), out)
            mark = self.buf.create_mark(None, self.buf.get_end_iter(), False)
            self.textview.scroll_mark_onscreen(mark)

    # ---------------------------------------------------------- full screen
    def _setup_shortcuts(self):
        """F11 toggles full screen, Esc leaves it. The button icon follows the
        REAL window state, so a WM-driven change stays in sync."""
        self.connect("window-state-event", self._on_window_state)
        accel = Gtk.AccelGroup()
        self.add_accel_group(accel)
        key, mod = Gtk.accelerator_parse("F11")
        if key:
            accel.connect(key, mod, Gtk.AccelFlags.VISIBLE,
                          self._accel_fullscreen)
        key, mod = Gtk.accelerator_parse("Escape")
        if key:
            accel.connect(key, mod, Gtk.AccelFlags.VISIBLE, self._accel_escape)
        self._sync_fullscreen_button()

    def _is_fullscreen(self):
        win = self.get_window()
        return bool(win and (win.get_state() & Gdk.WindowState.FULLSCREEN))

    def _sync_fullscreen_button(self):
        if getattr(self, "fs_btn", None) is None:
            return False
        full = self._is_fullscreen()
        self.fs_btn.set_image(Gtk.Image.new_from_icon_name(
            "view-restore-symbolic" if full else "view-fullscreen-symbolic",
            Gtk.IconSize.BUTTON))
        self.fs_btn.set_tooltip_text("Leave full screen (Esc or F11)" if full
                                     else "Full screen (F11)")
        return False

    def _accel_fullscreen(self, *_):
        self.on_toggle_fullscreen()
        return True

    def _accel_escape(self, *_):
        if self._is_fullscreen():
            self.unfullscreen()
            return True
        return False

    def _on_window_state(self, _widget, event):
        if event.changed_mask & Gdk.WindowState.FULLSCREEN:
            self._sync_fullscreen_button()
        return False

    def on_toggle_fullscreen(self, *_):
        if self._is_fullscreen():
            self.unfullscreen()
        else:
            self.fullscreen()
        GLib.timeout_add(150, self._sync_fullscreen_button)

    def _refresh_source_health(self):
        """Show which metadata/artwork sources actually work (🙂/😐/🙁 + ok/total)."""
        lbl = getattr(self, "health_label", None)
        if lbl is None:
            return False
        bits = []
        md = STATS.line("metadata")
        art = STATS.line("artwork")
        if md:
            bits.append("Metadata: " + md)
        if art:
            bits.append("Artwork: " + art)
        lbl.set_text("Source health:   " + "     ".join(bits) if bits
                     else "Source health: no lookups recorded yet.")
        return False

    def _write_banner(self):
        _rc, abcde_v = run_capture(["abcde", "-v"])
        _rc2, uname = run_capture(["uname", "-a"])
        self.log_obj.section("SESSION")
        self.log_obj.write(f"started    : {_ts()} (local)")
        self.log_obj.write(f"host/user  : {platform.node()} / {os.environ.get('USER', '?')}")
        self.log_obj.write(f"python/gtk : {platform.python_version()} / "
                           f"{Gtk.get_major_version()}.{Gtk.get_minor_version()}")
        self.log_obj.write(f"kernel     : {uname}")
        self.log_obj.write(f"display    : {os.environ.get('XDG_SESSION_TYPE', '?')} "
                           f"({os.environ.get('WAYLAND_DISPLAY', os.environ.get('DISPLAY', '?'))})")
        self.log_obj.write(f"PATH       : {os.environ.get('PATH', '')}")
        self.log_obj.write(f"abcde      : {abcde_v.splitlines()[0] if abcde_v else 'NOT FOUND'}")
        self.log_obj.write(f"log file   : {self.log_obj.path}")
        self.log_obj.write(f"drive      : {self.drive}")
        self.log_obj.write(f"output dir : {self.outdir}")
        self.log_obj.write("=" * 46)
        self.log(f"[{_ts()}] {APP_NAME} opened.  Log: {self.log_obj.path}\n")

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.add(vbox)

        # --- top: album cover preview on the left, info on the right --------
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        vbox.pack_start(top, False, False, 0)

        cover_frame = Gtk.Frame()
        cover_frame.set_shadow_type(Gtk.ShadowType.IN)
        cover_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        cover_box.set_border_width(8)
        self.cover_img = Gtk.Image()
        self.cover_img.set_size_request(220, 220)
        cover_box.pack_start(self.cover_img, False, False, 0)
        self.cover_caption = Gtk.Label()
        self.cover_caption.set_line_wrap(True)
        self.cover_caption.set_max_width_chars(32)
        self.cover_caption.set_justify(Gtk.Justification.CENTER)
        self.cover_caption.get_style_context().add_class("dim-label")
        cover_box.pack_start(self.cover_caption, False, False, 0)
        cover_frame.add(cover_box)
        top.pack_start(cover_frame, False, False, 0)
        self._set_cover_placeholder("No disc")

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        top.pack_start(right, True, True, 0)

        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label()
        title.set_markup("<span size='x-large' weight='bold'>%s</span>" % APP_NAME)
        title.set_xalign(0)
        title_row.pack_start(title, True, True, 0)
        # --- full screen toggle, top right ---------------------------------
        self.fs_btn = Gtk.Button()
        self.fs_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.fs_btn.set_tooltip_text("Full screen (F11)")
        self.fs_btn.connect("clicked", self.on_toggle_fullscreen)
        title_row.pack_end(self.fs_btn, False, False, 0)
        right.pack_start(title_row, False, False, 0)

        grid = Gtk.Grid(column_spacing=12, row_spacing=4)
        grid.set_halign(Gtk.Align.START)

        def row(r, label, value):
            lbl = Gtk.Label(label=label)
            lbl.set_xalign(0)
            lbl.get_style_context().add_class("dim-label")
            val = Gtk.Label(label=value)
            val.set_xalign(0)
            val.set_selectable(True)
            grid.attach(lbl, 0, r, 1, 1)
            grid.attach(val, 1, r, 1, 1)

        # --- Drive: combo of detected optical devices + rescan -------------
        dlbl = Gtk.Label(label="Drive:")
        dlbl.set_xalign(0)
        dlbl.get_style_context().add_class("dim-label")
        grid.attach(dlbl, 0, 0, 1, 1)
        drv_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.drive_combo = Gtk.ComboBoxText()
        self.drive_combo.set_size_request(200, -1)
        self.drive_combo.connect("changed", self.on_drive_changed)
        self.rescan_btn = Gtk.Button(label="Rescan")
        self.rescan_btn.connect("clicked", lambda *_: self._populate_drives(log=True))
        drv_box.pack_start(self.drive_combo, False, False, 0)
        drv_box.pack_start(self.rescan_btn, False, False, 0)
        grid.attach(drv_box, 1, 0, 1, 1)

        # --- Output folder: editable path + folder chooser -----------------
        flbl = Gtk.Label(label="Output folder:")
        flbl.set_xalign(0)
        flbl.get_style_context().add_class("dim-label")
        grid.attach(flbl, 0, 1, 1, 1)
        out_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.out_entry = Gtk.Entry()
        self.out_entry.set_text(self.outdir)
        self.out_entry.set_width_chars(36)
        self.out_entry.set_tooltip_text(
            "Where albums are written (abcde OUTPUTDIR). Type a path or "
            "press Choose…")
        self.out_entry.connect("activate", self.on_outdir_changed)
        self.out_entry.connect("focus-out-event",
                               lambda *_: self.on_outdir_changed())
        self.choose_btn = Gtk.Button(label="Choose…")
        self.choose_btn.connect("clicked", self.on_choose_folder)
        out_box.pack_start(self.out_entry, True, True, 0)
        out_box.pack_start(self.choose_btn, False, False, 0)
        grid.attach(out_box, 1, 1, 1, 1)

        share = self.settings.get("share_name", "Music")
        row(2, "Network \u2014 Windows:", smb_unc_path(share))
        row(3, "Network \u2014 Linux:", smb_url_path(share))
        row(4, "Log folder:", log_dir_of(self.settings))
        right.pack_start(grid, False, False, 0)

        # --- multi-disc: which disc is in the drive (only when enabled) ---
        self.disc_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        dnlbl = Gtk.Label(label="This disc is number:")
        dnlbl.set_xalign(0)
        dnlbl.get_style_context().add_class("dim-label")
        self.disc_spin = Gtk.SpinButton.new_with_range(0, 99, 1)
        self.disc_spin.set_value(self.disc_number)
        self.disc_spin.set_tooltip_text(
            "Which disc of the set is in the drive \u2014 used when Multi-disc "
            "handling is on (Settings)")
        self.disc_spin.connect("value-changed", self.on_disc_number_changed)
        self.disc_box.pack_start(dnlbl, False, False, 0)
        self.disc_box.pack_start(self.disc_spin, False, False, 0)
        right.pack_start(self.disc_box, False, False, 0)

        self.disc_label = Gtk.Label(label="Checking for a disc…")
        self.disc_label.set_xalign(0)
        vbox.pack_start(self.disc_label, False, False, 0)

        self.progress = Gtk.ProgressBar()
        self.progress.set_show_text(True)
        self.progress.set_text("Idle")
        vbox.pack_start(self.progress, False, False, 0)

        # --- primary action row ---
        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.rip_btn = Gtk.Button(label="Rip CD")
        self.rip_btn.get_style_context().add_class("suggested-action")
        self.rip_btn.connect("clicked", self.on_rip)
        button_icon(self.rip_btn, "media-optical")
        self.stop_btn = Gtk.Button(label="Stop")
        self.stop_btn.connect("clicked", self.on_stop)
        self.stop_btn.set_sensitive(False)
        button_icon(self.stop_btn, "media-playback-stop")
        self.over_btn = Gtk.Button(label="Start Over")
        self.over_btn.connect("clicked", self.on_start_over)
        button_icon(self.over_btn, "edit-undo")
        for b in (self.rip_btn, self.stop_btn, self.over_btn):
            b.set_size_request(150, -1)
            row1.pack_start(b, True, True, 0)
        vbox.pack_start(row1, False, False, 0)

        # --- utility row ---
        row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.eject_btn = Gtk.Button(label="Eject")
        self.eject_btn.connect("clicked", self.on_eject)
        button_icon(self.eject_btn, "media-eject")
        self.refresh_btn = Gtk.Button(label="Next CD")
        self.refresh_btn.set_tooltip_text(
            "Loaded the next disc? Click this to detect it "
            "(re-reads the drive)")
        self.refresh_btn.connect("clicked", lambda *_: self.check_disc())
        button_icon(self.refresh_btn, "media-optical")
        self.open_btn = Gtk.Button(label="Open Library")
        self.open_btn.connect("clicked", self.on_open_library)
        button_icon(self.open_btn, "folder-open")
        self.log_btn = Gtk.Button(label="Open Logs")
        self.log_btn.connect("clicked", self.on_open_logs)
        button_icon(self.log_btn, "text-x-generic")
        self.cover_btn = Gtk.Button(label="Get Cover Art")
        self.cover_btn.connect("clicked", self.on_get_cover)
        button_icon(self.cover_btn, "image-x-generic")
        self.settings_btn = Gtk.Button(label="Settings\u2026")
        self.settings_btn.connect("clicked", self.on_settings)
        button_icon(self.settings_btn, "preferences-system")
        for b in (self.eject_btn, self.refresh_btn, self.open_btn,
                  self.log_btn, self.cover_btn, self.settings_btn):
            row2.pack_start(b, True, True, 0)
        vbox.pack_start(row2, False, False, 0)

        # --- source health: 🙂/😐/🙁 + ok/total per metadata & artwork source
        self.health_label = Gtk.Label()
        self.health_label.set_xalign(0)
        self.health_label.set_line_wrap(True)
        self.health_label.get_style_context().add_class("dim-label")
        vbox.pack_start(self.health_label, False, False, 0)

        sw = Gtk.ScrolledWindow()
        sw.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        sw.set_vexpand(True)
        self.textview = Gtk.TextView()
        self.textview.set_editable(False)
        self.textview.set_cursor_visible(False)
        self.textview.set_monospace(True)
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.buf = self.textview.get_buffer()
        sw.add(self.textview)
        vbox.pack_start(sw, True, True, 0)

    # ------------------------------------------------------------ disc state
    def _populate_drives(self, log=False):
        """Fill the drive combo from the optical devices the kernel reports."""
        current = self.drive
        drives = list_optical_drives()
        if current and current not in drives:
            drives.insert(0, current)  # keep the saved device selectable
        self.drive_combo.remove_all()
        if drives:
            for dev in drives:
                self.drive_combo.append_text(dev)
            self.drive_combo.set_active(drives.index(current)
                                        if current in drives else 0)
        else:
            self.drive_combo.append_text("(no optical drive found)")
            self.drive_combo.set_active(0)
        if log:
            self.log_obj.write(f"[{_ts()}] drives: {drives or '(none found)'}")
        return False

    def on_drive_changed(self, *_):
        """A different optical device was picked."""
        if self._loading:
            return
        dev = self.drive_combo.get_active_text()
        if not dev or dev.startswith("(") or dev == self.drive:
            return
        self.drive = dev
        self.settings["drive"] = dev
        self.log_obj.write(f"[{_ts()}] drive set to {dev}")
        save_settings(self.settings)
        self.check_disc()

    def on_outdir_changed(self, *_):
        """Output folder edited by hand (Enter or focus-out)."""
        path = os.path.expanduser(self.out_entry.get_text().strip())
        if not path or path == self.outdir:
            return False
        self.outdir = path
        self.settings["outdir"] = path
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            self.log(f"[{_ts()}] could not create {path}: {exc}\n")
        self.log_obj.write(f"[{_ts()}] output folder set to {path}")
        save_settings(self.settings)
        self.out_entry.set_text(path)
        return False

    def on_choose_folder(self, *_):
        """Pick the output folder with a native folder chooser."""
        dlg = Gtk.FileChooserDialog(
            title="Choose the output folder",
            transient_for=self, action=Gtk.FileChooserAction.SELECT_FOLDER)
        dlg.add_buttons("Cancel", Gtk.ResponseType.CANCEL,
                        "Use this folder", Gtk.ResponseType.OK)
        try:
            dlg.set_current_folder(self.outdir)
        except Exception:  # noqa: BLE001
            pass
        resp = dlg.run()
        chosen = dlg.get_filename()
        dlg.destroy()
        if resp == Gtk.ResponseType.OK and chosen:
            self.out_entry.set_text(chosen)
            self.on_outdir_changed()
        return False

    def _set_controls(self, rip, stop, others):
        """One place for widget sensitivity, so the states cannot drift apart."""
        self.rip_btn.set_sensitive(rip)
        self.stop_btn.set_sensitive(stop)
        for btn in (self.eject_btn, self.refresh_btn, self.cover_btn,
                    self.rescan_btn, self.choose_btn, self.settings_btn):
            btn.set_sensitive(others)
        # drive + output folder can only be changed when nothing is running
        self.drive_combo.set_sensitive(others)
        self.out_entry.set_sensitive(others)

    def check_disc(self):
        """Probe the drive in a WORKER THREAD — never on the GTK main loop.

        `cd-discid` blocks for many seconds while a freshly loaded disc spins up.
        Run on the main loop it froze the whole window, which is what made GNOME
        pop up "Wait / Force Quit" every time a new CD was loaded.
        """
        if self.proc is not None or self.probing:
            return False
        self.probing = True
        self.disc_label.set_text("Checking for a disc…")
        self.rip_btn.set_sensitive(False)
        threading.Thread(target=self._disc_probe_worker, daemon=True).start()
        return False

    def _disc_probe_worker(self):
        rc, out = run_capture(["cd-discid", self.drive], timeout=40)
        GLib.idle_add(self._apply_disc_probe, rc, out)

    def _apply_disc_probe(self, rc, out):
        self.probing = False
        self.log_obj.write(f"[{_ts()}] disc probe: rc={rc} out={out!r}")
        if rc == 0 and out:
            parts = out.split()
            info = "Audio CD detected"
            try:
                ntracks = int(parts[1])
                # cd-discid: discid, ntracks, <track offsets...>, TOTAL SECONDS.
                # parts[2] is the FIRST TRACK'S OFFSET (always 150), not the
                # length — using it makes every disc read "2m30s".
                total = int(parts[-1])
                mins, secs = divmod(total, 60)
                info = f"Audio CD detected — {ntracks} tracks, {mins}m{secs:02d}s"
            except (IndexError, ValueError):
                pass
            self.disc_label.set_markup(f"<b>{info}</b>")
            self.rip_btn.set_sensitive(True)
        else:
            self.disc_label.set_text("No audio CD detected in the drive.")
            self.rip_btn.set_sensitive(False)
        return False

    # ----------------------------------------------------------------- rip
    def on_rip(self, *_):
        """Read the disc + look up metadata in a WORKER THREAD, then launch.

        cd-discid and the libdiscid read both block for many seconds while a
        freshly loaded disc spins up. On the GTK main loop that froze the window
        and made GNOME offer "Wait / Force Quit" — so the probe runs off-thread
        and the window stays live.
        """
        if self.proc is not None or self.busy:
            return
        self.buf.set_text("")
        self.stopping = False
        self.reset_pending = False
        self.rip_start = time.time()
        self.rip_output = []
        self.log_obj.section(f"RIP  {_ts()}")
        self.log_obj.write(
            "settings: format=%s multidisc=%s disc=%s eject=%s cover=%s" % (
                self.settings.get("format"), self.settings.get("multidisc"),
                self.disc_number, self.settings.get("eject"),
                self.settings.get("fetch_cover")))
        self.log(f"[{_ts()}] Reading the disc…  (the window stays live)\n")
        self.busy = True
        self.cover_shown = False
        self.cover_ok = False
        self._set_controls(rip=False, stop=False, others=False)
        self.progress.set_text("Preparing…")
        self.progress.set_fraction(0.0)
        self._set_cover_placeholder("Identifying disc…")
        self.prep_start = time.time()
        self.prep_stage = "starting"
        if self.prep_id is None:
            self.prep_id = GLib.timeout_add(500, self._prep_tick)
        threading.Thread(target=self._prepare_rip, daemon=True).start()

    def _prep(self, stage):
        """Show + log a prepare-phase stage (so the window never looks frozen)."""
        self.prep_stage = stage
        self.log_obj.write(f"[{_ts()}] prepare: {stage}")
        GLib.idle_add(self.log, f"[{_ts()}] {stage}\n", False)

    def _prep_tick(self):
        """Ticking elapsed clock + current stage while the drive spins up."""
        if self.prep_start is None:
            return False
        secs = int(time.time() - self.prep_start)
        self.progress.set_text(f"Preparing… {secs}s — {self.prep_stage}")
        return True

    def _stop_prep_ticker(self):
        if self.prep_id is not None:
            try:
                GLib.source_remove(self.prep_id)
            except Exception:  # noqa: BLE001
                pass
            self.prep_id = None
        self.prep_start = None

    def _prepare_rip(self):
        """Preflight, work-dir clean and MusicBrainz disc id — off the main loop.

        Logs a line at every stage (and the window shows a ticking elapsed
        clock) so a slow drive spinning up never looks like a frozen window.
        """
        try:
            self._prep("Probing the drive…")
            _rc, probe = run_capture(
                ["/usr/bin/env", "sh", "-c",
                 f"lsblk -o NAME,SIZE,TYPE,RM {self.drive}; cd-discid {self.drive}"],
                timeout=40)
            self.log_obj.write(f"preflight: {probe}")
            discid = discid_from_probe(probe)
            if self.resume_pending:
                # a bad track: KEEP abcde's work dir so the retry re-reads only
                # the tracks that did not complete
                self._prep(f"Disc id {discid or '?'} — resuming the previous run…")
                self.log_obj.write(
                    f"[{_ts()}] resume: keeping abcde's work dir so the tracks "
                    f"already ripped are skipped")
                if truncate_abcde_errors(discid):
                    self.log_obj.write(
                        f"[{_ts()}] resume: cleared the old failure list so a "
                        f"successful retry is not reported as a failure")
            else:
                self._prep(f"Disc id {discid or '?'} — clearing stale work dirs…")
                cleared = clear_stale_workdirs(discid)
                if cleared:
                    self.log_obj.write(
                        "cleared stale abcde work dir(s): " + ", ".join(cleared))
            # Read the MusicBrainz disc id NOW — abcde ejects the disc when it
            # finishes, and the cover art lookup needs this id afterwards.
            # NOTE: we deliberately do NOT read the MusicBrainz disc id here.
            # libdiscid (MusicBrainz::DiscID) FAILS on this drive (PLDS
            # DU8AESH) and burns 30-90s timing out on every attempt — that is
            # what made "Preparing…" crawl. Cover art is found from the
            # artist/album instead (abcde's own lookup during the rip, or the
            # FLAC tags after it), which is fast and reliable.
            self._prep("Ready — starting the rip…")
            mb_discid = None
        except Exception as exc:  # noqa: BLE001
            GLib.idle_add(self._rip_prep_failed, exc)
            return
        GLib.idle_add(self._launch_rip, mb_discid)

    def _rip_prep_failed(self, exc):
        self._stop_prep_ticker()
        self.busy = False
        self.log(f"[{_ts()}] \u2717 Could not read the disc: "
                 f"{type(exc).__name__}: {exc}\n")
        self.progress.set_text("Could not read the disc")
        self._set_controls(rip=True, stop=False, others=True)
        return False

    def _launch_rip(self, mb_discid, method=None):
        """Back on the GTK main thread — spawn abcde and wire up its watches."""
        self._stop_prep_ticker()
        self.busy = False
        self.mb_discid = mb_discid
        if method is None:
            chain = metadata_chain(self.settings)
            if self.settings.get("source_order", "auto") == "auto":
                chain = order_by_reliability("metadata", chain)
            self.rip_chain = chain
            method = chain[0]
        self.rip_method = method
        self.rip_start = time.time()
        self.rip_output = []
        self._lookup_done = False
        self.log(f"[{_ts()}] Starting rip…  (details are being written to the log)\n")
        self._set_controls(rip=False, stop=True, others=False)
        self.progress.set_text("Ripping…")
        self.progress.set_fraction(0.0)
        self.pulse_id = GLib.timeout_add(200, self._pulse)

        # Regenerate the abcde config from the current settings so format,
        # multi-disc layout, eject and paranoia always match the dialog. The
        # GNUDB fallback writes its own config and passes it with -c.
        conf_args = []
        if method == "gnudb":
            if not write_abcde_conf(self.settings, self.disc_number,
                                    method="gnudb", path=FALLBACK_CONF):
                self.log(f"[{_ts()}] \u26a0 could not write {FALLBACK_CONF}; "
                         "using the existing one.\n")
            conf_args = ["-c", FALLBACK_CONF]
        elif not write_abcde_conf(self.settings, self.disc_number,
                                  method="musicbrainz"):
            self.log(f"[{_ts()}] \u26a0 could not write {ABCDE_CONF}; "
                     "using the existing one.\n")

        env = dict(os.environ)
        env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
        env["PAGER"] = "cat"  # never page the CDDB list
        # the config reads OUTPUTDIR from this, so the UI's folder choice wins
        env["RIP_OUTPUTDIR"] = self.outdir
        env["MB_UA"] = self.mb_ua  # the bundled helper sends this User-Agent

        cmd = ["abcde", "-d", self.drive, "-N"] + conf_args  # -N = non-interactive
        # abcde only accepts these as FLAGS — they are not config variables, so
        # setting them in the generated config would be a silent no-op.
        if self.settings.get("embed_art"):
            cmd.append("-B")                 # embed the cover inside each file
        if self.settings.get("pipes"):
            cmd.append("-P")                 # read+encode via a pipe, no temp WAVs
        if self.settings.get("low_disk"):
            cmd.append("-l")
        if self.settings.get("ascii_tags"):
            cmd.append("-U")
        if self.settings.get("keep_wavs"):
            cmd.append("-k")
        if self.settings.get("single_file"):
            cmd.append("-1")
        if self.settings.get("normalize"):
            cmd.append("-b")                 # batch normalization
        if self.settings.get("maxprocs"):
            cmd += ["-j", str(int(self.settings["maxprocs"]))]
        if self.settings.get("cd_speed"):
            cmd += ["-S", str(int(self.settings["cd_speed"]))]
        if self.settings.get("comment"):
            cmd += ["-w", str(self.settings["comment"])]
        if self.settings.get("lookup_extra"):
            # musicbrainz first (abcde's default), then the older services
            extra = ["musicbrainz"]
            if have_tool("icedax"):
                extra.append("cdtext")       # cdtext needs icedax/cdda2wav
            extra.append("cddb")
            cmd += ["-Q", ",".join(extra)]
        if self.settings.get("multidisc") == "prefixed" and self.disc_number:
            # -W prefixes the track numbers with the disc number (disc 2 ->
            # 201, 202, ...) and writes a DISCNUMBER tag; files stay FLAT.
            cmd += ["-W", str(self.disc_number)]
        self.log_obj.write("command: " + " ".join(cmd))

        try:
            # own process group so Stop can kill abcde AND its children
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, env=env, bufsize=0,
                start_new_session=True,
            )
        except Exception as exc:  # noqa: BLE001
            self.log(f"[{_ts()}] Failed to start abcde: {exc}\n")
            self._finish(1, reason="spawn-failed")
            return

        # abcde only PRINTS a failed track once the whole disc is done, but it
        # records it in its work dir the moment it happens — poll that file so a
        # bad track is caught while the disc is still in the drive.
        self._seen_failures = set()
        self._stall_wav, self._stall_size, self._stall_since = None, -1, None
        self._start_fail_watch()

        self.log_obj.write(f"abcde pid: {self.proc.pid}")
        fd = self.proc.stdout.fileno()
        os.set_blocking(fd, False)
        self.reader_id = GLib.io_add_watch(
            fd, GLib.IO_IN | GLib.IO_HUP, self._on_output
        )
        GLib.child_watch_add(self.proc.pid, self._on_child)

    def _pulse(self):
        if self.progress:
            self.progress.pulse()
        return True

    def _on_output(self, fd, _cond):
        try:
            data = os.read(fd, 4096)
        except BlockingIOError:
            return True
        except OSError as exc:
            self.log_obj.write(f"[{_ts()}] read error: {exc}")
            self.reader_id = None
            return False
        if not data:
            self.reader_id = None
            return False
        text = data.decode("utf-8", "replace")
        self.rip_output.append(text)  # kept so failures can be detected
        self._show_output(text)
        if not self._lookup_done and SELECTED_RE.search("".join(self.rip_output)):
            # abcde matched a release — score it against the source in use
            self._lookup_done = True
            STATS.record("metadata", self.rip_method, True)
        self._maybe_show_cover()
        return True

    def _maybe_show_cover(self):
        """Fetch art for the window as soon as abcde names the album.

        abcde prints `Selected: #N (Artist / Album)` seconds into the rip,
        right after its lookup — so the cover appears while the disc is still
        being read, not only at the end.
        """
        if self.cover_shown or not self.settings.get("fetch_cover", True):
            return
        m = SELECTED_RE.search("".join(self.rip_output))
        if not m:
            return
        artist, album = m.group(1).strip(), m.group(2).strip()
        self.cover_shown = True
        self.log_obj.write(
            f"[{_ts()}] cover: abcde identified {artist} / {album}; "
            f"fetching artwork for the window…")
        threading.Thread(target=self._ui_cover_worker, args=(artist, album),
                         daemon=True).start()

    def _on_child(self, _pid, status, *_):
        try:
            code = os.waitstatus_to_exitcode(status)
        except (AttributeError, ValueError):
            code = status
        if self.reader_id is not None:
            try:
                GLib.source_remove(self.reader_id)
            except Exception:  # noqa: BLE001
                pass
            self.reader_id = None
        self._drain()
        self._finish(code)

    def _drain(self):
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            fd = proc.stdout.fileno()
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                self.log(chunk.decode("utf-8", "replace"))
        except (BlockingIOError, OSError, ValueError):
            pass

    # -------------------------------------------------------------- stop
    def _signal_group(self, sig):
        proc = self.proc
        if proc is None:
            return
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid
        try:
            os.killpg(pgid, sig)
        except OSError as exc:
            self.log_obj.write(f"[{_ts()}] killpg({sig}) failed: {exc}")

    # ------------------------------------------- a track that will not read
    def _start_fail_watch(self):
        if self._fail_watch_id is None:
            self._fail_watch_id = GLib.timeout_add(FAIL_WATCH_MS,
                                                   self._watch_failures)

    def _stop_fail_watch(self):
        if self._fail_watch_id is not None:
            try:
                GLib.source_remove(self._fail_watch_id)
            except Exception:  # noqa: BLE001
                pass
            self._fail_watch_id = None

    def _watch_failures(self):
        """Poll abcde's errors file for a read that failed (read_abcde_errors).

        Also runs the STALL watchdog: a track whose WAV has stopped growing is
        wedged, which never shows up in the errors file.
        """
        if self.proc is None:
            self._fail_watch_id = None
            return False
        if self._fail_dialog_open:
            return True
        wd = newest_abcde_workdir()
        if wd:
            self.workdir = wd
        for line in read_abcde_errors(self.workdir):
            m = READTRACK_RE.match(line)
            if m and m.group(1) not in self._seen_failures:
                self._seen_failures.add(m.group(1))
                self._on_track_failed(m.group(1), line)
                break
        self._check_stall()
        return True

    # ------------------------------------------------ a track that will not move
    def _check_stall(self):
        """Flag a track whose WAV has not grown for STALL_MS (drive wedged)."""
        if self._stall_dialog_open:
            return
        wav = newest_track_wav(self.workdir)
        if wav is None:
            self._stall_wav, self._stall_size, self._stall_since = None, -1, None
            return
        try:
            size = os.path.getsize(wav)
        except OSError:
            size = -1
        now = time.time()
        if wav != self._stall_wav or size != self._stall_size:
            self._stall_wav, self._stall_size, self._stall_since = wav, size, now
        elif (self._stall_since is not None
              and (now - self._stall_since) * 1000.0 >= STALL_MS):
            self._on_track_stalled(wav)

    def _on_track_stalled(self, wav):
        """The drive stopped delivering data mid-track. Offer to break it.

        Unlike a read failure, a stall produces no error from cdparanoia, so
        nothing else here would ever notice. The process is normally in
        uninterruptible I/O (state D) by now, where signals are queued and
        ignored — so ejecting the drive is the one lever that clears it.
        """
        self._stall_dialog_open = True
        m = re.search(r"track(\d+)\.wav$", wav)
        num = int(m.group(1)) if m else 0
        mins = STALL_MS // 60000
        self.log(f"\n[{_ts()}] \u26a0 Track {num:02d} has STALLED \u2014 the drive "
                 f"has sent no data for {mins} min.\n"
                 f"   Usually a damaged patch on the disc. A stalled read cannot "
                 f"be stopped with a signal;\n   ejecting the drive is what "
                 f"breaks it.\n")
        self.log_obj.write(f"[{_ts()}] track {num} stalled: {wav} frozen")
        self.progress.set_text(f"Track {num:02d} stalled \u2014 drive not responding")

        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.WARNING,
            text=f"Track {num:02d} has stalled",
            secondary_text=(
                "The drive has stopped sending data, so the rip is frozen. "
                "This is usually a damaged or dirty patch on the disc.\n\n"
                "A stalled read cannot be stopped normally, so the drive has to "
                "be ejected to break it."))
        keep = dlg.add_button("Eject and keep what's ripped", 1)
        keep.get_style_context().add_class("suggested-action")
        dlg.add_button("Eject and stop the rip", 2)
        dlg.add_button("Keep waiting", 3)
        choice = dlg.run()
        dlg.destroy()
        self._stall_dialog_open = False

        if choice == 3:
            # restart the clock so we ask again in another STALL_MS, not now
            self._stall_since = time.time()
            self.log(f"[{_ts()}] \u21b3 still waiting on track {num:02d}\u2026\n")
            return

        self._break_stall()
        if choice == 2:
            self.on_stop()
        else:
            self.log(f"[{_ts()}] \u21b3 stall broken \u2014 the tracks already "
                     f"ripped are kept; track {num:02d} was not ripped.\n")

    def _break_stall(self):
        """Eject the drive to break a read wedged in uninterruptible I/O."""
        dev = self.settings.get("drive") or DRIVE_DEFAULT
        self.log(f"[{_ts()}] ejecting {dev} to break the stalled read\u2026\n")
        try:
            subprocess.run(["eject", dev], timeout=20, check=False)
        except Exception as exc:  # noqa: BLE001
            self.log(f"[{_ts()}] eject failed: {exc}\n")
        # the read is unblocked now, so a signal will finally be delivered
        self._signal_group(signal.SIGCONT)
        self._signal_group(signal.SIGTERM)

    def _on_track_failed(self, track, line):
        """A track could not be read: pause the rip and let the user choose.

        abcde has already recorded the failure and would skip the track and
        carry on, so the real decision is whether to stop and let the disc be
        cleaned first. SIGSTOPping the process group holds the disc at that
        point instead of racing on to the next track.
        """
        self._fail_dialog_open = True
        num = int(track)
        why = line.split(":", 1)[-1].strip() or "read error"
        self._signal_group(signal.SIGSTOP)
        self.log(f"\n[{_ts()}] \u26a0 Track {num:02d} could not be read \u2014 "
                 f"{why}\n   The rip is PAUSED. Clean the disc and retry, "
                 f"or skip this track.\n")
        self.log_obj.write(f"[{_ts()}] track {track} failed: {line} (rip paused)")
        self.progress.set_text(f"Track {num:02d} failed \u2014 waiting for you")

        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.WARNING,
            text=f"Track {num:02d} could not be read",
            secondary_text=(
                "cdparanoia could not read this track \u2014 usually a scratch, "
                "smudge or dust on the disc.\n\nThe rip is paused. You can clean "
                "the disc and retry, or let it continue and skip this track."))
        dlg.add_button("Skip this track", 1)
        dlg.add_button("Stop the rip", 2)
        retry = dlg.add_button("Clean the disc and retry", 3)
        retry.get_style_context().add_class("suggested-action")
        choice = dlg.run()
        dlg.destroy()
        self._fail_dialog_open = False

        if choice == 3:
            self._clean_and_retry(num)
        elif choice == 2:
            self._signal_group(signal.SIGCONT)
            self.on_stop()
        else:
            # dismissing the dialog counts as skip
            self._signal_group(signal.SIGCONT)
            self.log(f"[{_ts()}] \u21b3 skipping track {num:02d} \u2014 abcde "
                     f"carries on with the next track.\n")

    def _clean_and_retry(self, num):
        """Stop the run, eject so the disc can be cleaned, then re-run abcde in
        RESUME mode: its work dir marks the good tracks done, so only the tracks
        that did not finish are read again."""
        self.log(f"\n[{_ts()}] \u21ba Stopping so the disc can be cleaned. "
                 f"Tracks already ripped are kept \u2014 the retry reads only "
                 f"what is missing.\n")
        self.resume_pending = True
        self._signal_group(signal.SIGKILL)
        run_capture(["eject", self.drive], timeout=30)

        dlg = Gtk.MessageDialog(
            transient_for=self, modal=True,
            message_type=Gtk.MessageType.INFO,
            text="Disc ejected \u2014 clean it, then put it back",
            secondary_text=(
                "Wipe the disc from the centre outwards with a soft cloth, put "
                "it back in the drive, then press Retry.\n\nOnly the tracks that "
                "did not finish will be read again."))
        dlg.add_button("Not now", Gtk.ResponseType.CANCEL)
        go = dlg.add_button("Retry", Gtk.ResponseType.OK)
        go.get_style_context().add_class("suggested-action")
        start = dlg.run() == Gtk.ResponseType.OK
        dlg.destroy()

        if not start:
            self.resume_pending = False
            self.log(f"[{_ts()}] Retry cancelled \u2014 the disc is out; press "
                     f"Rip CD when you are ready.\n")
            self._set_controls(rip=True, stop=False, others=True)
            return
        GLib.timeout_add(500, self._retry_when_disc_returns)

    def _retry_when_disc_returns(self):
        """Wait for the disc to be put back, then re-run in resume mode."""
        _rc, _out = run_capture(["cd-discid", self.drive], timeout=20)
        if _rc != 0:
            self.log(f"[{_ts()}] waiting for the disc to be put back\u2026\n")
            GLib.timeout_add(1500, self._retry_when_disc_returns)
            return False
        self.log(f"[{_ts()}] Disc is back \u2014 retrying the missing tracks.\n")
        self.on_rip()
        return False

    def on_stop(self, *_):
        if self.proc is None:
            return
        self.stopping = True
        self.stop_btn.set_sensitive(False)
        self.progress.set_text("Stopping…")
        self.log(f"\n[{_ts()}] Stop requested — terminating abcde…\n")
        self.log_obj.write(f"[{_ts()}] STOP requested (SIGTERM to process group)")
        self._signal_group(signal.SIGTERM)
        if self.kill_id is None:
            self.kill_id = GLib.timeout_add(KILL_GRACE_MS, self._force_kill)

    def _force_kill(self):
        self.kill_id = None
        proc = self.proc
        if proc is None:
            return False
        if proc.poll() is None:
            self.log(f"[{_ts()}] abcde still running — force-killing.\n")
            self.log_obj.write(f"[{_ts()}] SIGKILL to process group")
            self._signal_group(signal.SIGKILL)
        return False

    # --------------------------------------------------------- start over
    def on_start_over(self, *_):
        if self.proc is not None:
            # stop first; the window is reset once the process has exited
            self.reset_pending = True
            self.stopping = True
            self.stop_btn.set_sensitive(False)
            self.progress.set_text("Stopping…")
            self.log(f"\n[{_ts()}] Start over — stopping the rip first…\n")
            self.log_obj.write(f"[{_ts()}] START OVER requested (stopping rip)")
            self._signal_group(signal.SIGTERM)
            if self.kill_id is None:
                self.kill_id = GLib.timeout_add(KILL_GRACE_MS, self._force_kill)
        else:
            self._reset_view()

    def _reset_view(self):
        self.buf.set_text("")
        self.progress.set_fraction(0.0)
        self.progress.set_text("Idle")
        self.disc_label.set_text("Checking for a disc…")
        self.cover_shown = False
        self._set_cover_placeholder("No disc")
        self.rip_start = None
        self.stopping = False
        self.reset_pending = False
        self.log_obj.section(f"RESET {_ts()}")
        self.log_obj.write("window cleared for a fresh start")
        self.log(f"[{_ts()}] Cleared. Ready to rip again.\n")
        self.check_disc()

    def _finish(self, code, reason=""):
        if self.reader_id is not None:
            try:
                GLib.source_remove(self.reader_id)
            except Exception:  # noqa: BLE001
                pass
            self.reader_id = None
        if self.pulse_id is not None:
            try:
                GLib.source_remove(self.pulse_id)
            except Exception:  # noqa: BLE001
                pass
            self.pulse_id = None
        if self.kill_id is not None:
            try:
                GLib.source_remove(self.kill_id)
            except Exception:  # noqa: BLE001
                pass
            self.kill_id = None
        self.proc = None
        dur = time.time() - self.rip_start if self.rip_start else 0
        self.log_obj.write(f"[{_ts()}] rip finished: exit={code} "
                           f"duration={dur:.1f}s{(' - ' + reason) if reason else ''}")
        _rc, listing = run_capture(
            ["/usr/bin/env", "sh", "-c",
             f"find {self.outdir} -newermt '-10 minutes' -type f 2>/dev/null | head -20"])
        self.log_obj.write(f"new files: {listing or '(none)'}")

        self._stop_fail_watch()
        if self.resume_pending:
            # killed deliberately, to retry after a bad track — do not report a
            # failure, the retry is already queued
            self.log(f"\n[{_ts()}] \u21ba Run stopped so the disc could be cleaned. "
                     f"Tracks already ripped are kept.\n")
            self.progress.set_text("Waiting for the disc\u2026")
            self._set_controls(rip=False, stop=False, others=False)
            return

        if self.stopping:
            self.log(f"\n[{_ts()}] \u25a0 Stopped (exit {code}). "
                     "Any partial files are left in the library.\n")
            self.progress.set_text("Stopped")
            self.progress.set_fraction(0.0)
        elif code == 0:
            failed = self._failed_steps()
            if failed:
                # abcde exits 0 even when a track errors out — never claim success
                self.log(f"\n[{_ts()}] \u26a0 Rip finished, but {len(failed)} "
                         f"step(s) FAILED: {', '.join(failed)}\n"
                         f"   abcde still reports success. The tracks it did "
                         f"finish are in the library; those are missing.\n")
                self.progress.set_text(f"Finished — {len(failed)} track(s) failed")
                self.progress.set_fraction(0.0)
            else:
                self.log(f"\n[{_ts()}] \u2713 Rip finished. Files are in the shared library.\n")
                self.progress.set_text("Done")
                self.progress.set_fraction(1.0)
            # Grab the cover art and stamp it on the album folder.
            if self.settings.get("fetch_cover", True):
                threading.Thread(target=self._cover_worker, args=(listing,),
                                 daemon=True).start()
            else:
                self.log(f"[{_ts()}] cover art fetch is off (Settings) \u2014 "
                         "press \u201cGet Cover Art\u201d to fetch it.\n")
        elif self._should_fallback(code):
            STATS.record("metadata", self.rip_method, False)
            self._refresh_source_health()
            self._start_fallback()
            return
        else:
            if code != 0 and not self._lookup_done:
                STATS.record("metadata", self.rip_method, False)
                self._refresh_source_health()
            self.log(f"\n[{_ts()}] \u2717 abcde exited with code {code}. "
                     "Read the messages above \u2014 this session is saved in the log.\n")
            self.progress.set_text("Finished with errors")
            self.progress.set_fraction(0.0)

        self._refresh_source_health()
        self._set_controls(rip=True, stop=False, others=True)
        if self.reset_pending:
            self._reset_view()
        else:
            self.stopping = False
            GLib.idle_add(self.check_disc)

    # -------------------------------------------------------------- actions
    def _next_metadata_source(self):
        """The next source in the chosen chain after the one that just failed."""
        chain = getattr(self, "rip_chain", []) or []
        try:
            i = chain.index(self.rip_method)
        except ValueError:
            return None
        return chain[i + 1] if i + 1 < len(chain) else None

    def _should_fallback(self, code):
        """The metadata lookup died and the chain has another source to try."""
        return (code != 0 and not self.stopping
                and not self._lookup_done      # abcde never matched a release
                and self._next_metadata_source() is not None)

    def _start_fallback(self):
        """Try the next metadata source \u2014 the disc is not re-read."""
        nxt = self._next_metadata_source()
        if not nxt:
            return
        self.log(f"\n[{_ts()}] \u26a0 {SOURCE_NAMES.get(self.rip_method, self.rip_method)}"
                 f" did not answer \u2014 retrying the lookup with "
                 f"{SOURCE_NAMES.get(nxt, nxt)}\u2026\n")
        self.log_obj.write(
            f"[{_ts()}] fallback: {self.rip_method} failed; retrying with {nxt}")
        self.cover_shown = False
        self.cover_ok = False
        self.progress.set_text("Lookup failed \u2014 trying another source\u2026")
        self.progress.set_fraction(0.0)
        self._launch_rip(self.mb_discid, method=nxt)

    def _failed_steps(self):
        """abcde exits 0 even when a track fails, so read its own output."""
        names = []
        for line in "".join(self.rip_output).splitlines():
            line = line.strip()
            if line.startswith(("readtrack-", "encodetrack-", "tagtrack-",
                                "movetrack-")):
                names.append(line.split(":")[0].strip())
        return names

    # ------------------------------------------------------------ cover art
    def _set_cover_caption(self, text):
        """Update just the caption under the cover (main thread)."""
        if getattr(self, "cover_caption", None) is not None:
            self.cover_caption.set_text(text)
        return False

    def _set_cover_placeholder(self, caption="No artwork yet"):
        """Reset the window's cover panel to an icon + caption."""
        self.cover_ok = False
        try:
            self.cover_img.set_from_icon_name("media-optical",
                                              Gtk.IconSize.DIALOG)
        except Exception:  # noqa: BLE001
            pass
        cap = getattr(self, "cover_caption", None)
        if cap is not None:
            cap.set_text(caption)
        return False

    def _set_cover_pixbuf(self, data, caption=None):
        """Show album art in the window (always called on the GTK main thread)."""
        try:
            loader = GdkPixbuf.PixbufLoader()
            loader.write(data)
            loader.close()
            pb = loader.get_pixbuf()
        except Exception as exc:  # noqa: BLE001
            self.log_obj.write(f"[{_ts()}] cover display failed: {exc}")
            return False
        if pb is None:
            return False
        w, h = pb.get_width(), pb.get_height()
        scale = 220.0 / max(w, h, 1)
        pb = pb.scale_simple(max(1, int(w * scale)), max(1, int(h * scale)),
                             GdkPixbuf.InterpType.BILINEAR)
        self.cover_img.set_from_pixbuf(pb)
        self.cover_ok = True
        if caption and self.cover_caption is not None:
            self.cover_caption.set_text(caption)
        return False

    def _ui_cover_worker(self, artist=None, album=None):
        """Fetch art for the window preview (background thread)."""
        GLib.idle_add(self._set_cover_caption, "Fetching artwork…")
        started = time.time()
        try:
            data, _mbid = find_cover(self.mb_discid, artist, album)
        except Exception as exc:  # noqa: BLE001
            self.log_obj.write(f"[{_ts()}] cover lookup error: {exc}")
            if not self.cover_ok:
                GLib.idle_add(self._set_cover_placeholder,
                              "No artwork yet \u2014 retrying when the rip finishes")
            return
        took = time.time() - started
        label = f"{artist}\n{album}" if artist else None
        self.log_obj.write(
            f"[{_ts()}] cover preview: {'found' if data else 'none'} "
            f"in {took:.1f}s")
        if data:
            GLib.idle_add(self._set_cover_pixbuf, data, label)
        elif not self.cover_ok:
            # never wipe art the finish-time lookup already put on screen
            GLib.idle_add(self._set_cover_placeholder,
                          "No artwork yet \u2014 retrying when the rip finishes")
        GLib.idle_add(self._refresh_source_health)

    def _cover_worker(self, listing):
        """Fetch the cover art and stamp it on the album folder (background)."""
        def say(text):
            self.log_obj.write(text.rstrip("\n"))
            GLib.idle_add(self.log, text, False)  # False = don't write to the file twice
        if not self.cover_ok:
            # the in-window preview found nothing (or was skipped) — make the
            # end-of-rip fetch VISIBLE instead of leaving a bare "no artwork"
            GLib.idle_add(self._set_cover_caption, "Fetching artwork\u2026")
        try:
            album_dir = album_dir_from_files(listing) or newest_album_dir(self.outdir)
            if not album_dir:
                say(f"[{_ts()}] cover: no album folder found to decorate.\n")
                return
            artist = os.path.basename(os.path.dirname(album_dir))
            album = os.path.basename(album_dir)
            say(f"[{_ts()}] cover: looking for art for {artist} / {album} …\n")
            # Stamp ALBUMARTIST before the artwork: a library groups by it, and
            # abcde never writes one, so an artist spelled two ways on two
            # discs becomes two artists in every player.
            try:
                checked, tagged, was_va = stamp_albumartist(album_dir)
                if tagged:
                    say(f"[{_ts()}] \u2713 tags: set ALBUMARTIST on "
                        f"{tagged} of {checked} track(s).\n")
                elif was_va:
                    say(f"[{_ts()}] tags: {checked} track(s) credit different "
                        f"artists \u2014 left ALBUMARTIST alone (looks like a "
                        f"various-artists disc).\n")
            except Exception as exc:  # noqa: BLE001
                say(f"[{_ts()}] \u2717 tags: {type(exc).__name__}: {exc}\n")
            # no blocking libdiscid read here (it fails on this drive — see
            # _prepare_rip); the name search from the FLAC tags finds the art
            mbid = self.mb_discid
            res = attach_cover(album_dir, mbdiscid=mbid)
            if res:
                say(f"[{_ts()}] \u2713 cover: {res}\n")
                # Mirror the same artwork into the window (it may have shown
                # "No artwork found" earlier if MusicBrainz was busy then).
                try:
                    with open(os.path.join(album_dir, "cover.jpg"), "rb") as fh:
                        data = fh.read()
                    GLib.idle_add(self._set_cover_pixbuf, data,
                                  f"{artist.replace('_', ' ')}\n"
                                  f"{album.replace('_', ' ')}")
                except OSError:
                    pass
            else:
                if not self.cover_ok:
                    GLib.idle_add(self._set_cover_placeholder,
                                  "No artwork found")
                say(f"[{_ts()}] \u2717 cover: no artwork found for that album "
                    f"\u2014 MusicBrainz may have been busy; press "
                    f"\u201cGet Cover Art\u201d to retry.\n")
        except Exception as exc:  # noqa: BLE001
            say(f"[{_ts()}] \u2717 cover: {type(exc).__name__}: {exc}\n")
        GLib.idle_add(self._refresh_source_health)

    def on_get_cover(self, *_):
        if self.proc is not None:
            return
        self.log_obj.section(f"COVER  {_ts()}")
        self.log(f"[{_ts()}] Looking for the album cover…\n")
        threading.Thread(target=self._cover_worker, args=("",),
                         daemon=True).start()

    def on_eject(self, *_):
        if self.proc is not None:
            return
        self.log_obj.write(f"[{_ts()}] eject requested")
        self.disc_label.set_text("Ejecting…")
        self.rip_btn.set_sensitive(False)
        threading.Thread(target=self._eject_worker, daemon=True).start()

    def _eject_worker(self):
        run_capture(["eject", self.drive], timeout=30)
        GLib.idle_add(self._after_eject)

    def _after_eject(self):
        GLib.timeout_add(1500, self.check_disc)
        return False

    def on_open_library(self, *_):
        subprocess.Popen(["xdg-open", self.outdir],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def on_open_logs(self, *_):
        subprocess.Popen(["xdg-open", log_dir_of(self.settings)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ------------------------------------------------------------ settings
    def _sync_disc_row(self):
        """Show the disc-number row only when multi-disc handling is on.

        Must run AFTER show_all(), which would otherwise force it visible.
        """
        self.disc_spin.set_value(self.disc_number)
        self.disc_box.set_visible(self.settings.get("multidisc", "off") != "off")

    def on_disc_number_changed(self, spin):
        """The 'This disc is number' spinner (multi-disc mode only)."""
        if self._loading:
            return
        self.disc_number = int(spin.get_value())
        self.settings["disc_number"] = self.disc_number
        save_settings(self.settings)
        self.log_obj.write(f"[{_ts()}] disc number set to {self.disc_number}")

    def on_settings(self, *_):
        """Open the Settings dialog (blocked while a rip is running)."""
        if self.proc is not None or self.busy:
            return
        dlg = SettingsDialog(self, self.settings, self.on_settings_applied)
        dlg.show_all()
        dlg.run()
        dlg.destroy()

    def on_settings_applied(self, new_settings):
        """Adopt the dialog's settings: save, rewrite the conf, refresh the UI."""
        self.settings = new_settings
        self.drive = self.settings["drive"]
        self.outdir = self.settings["outdir"]
        self.disc_number = self.settings.get("disc_number", 0)
        self.mb_ua = set_mb_ua(self.settings.get("mb_contact"))
        set_cover_sources(self.settings)
        save_settings(self.settings)
        write_abcde_conf(self.settings, self.disc_number)
        self.out_entry.set_text(self.outdir)
        self._sync_disc_row()
        self._refresh_source_health()
        self.log_obj.write(
            "[%s] settings applied: format=%s multidisc=%s disc=%s eject=%s "
            "cover=%s outdir=%s" % (
                _ts(), self.settings.get("format"),
                self.settings.get("multidisc"), self.disc_number,
                self.settings.get("eject"), self.settings.get("fetch_cover"),
                self.outdir))
        self.log(f"[{_ts()}] Settings saved.\n")
        self._populate_drives()
        self.check_disc()

    def on_delete(self, *_):
        if self.proc is not None:
            dlg = Gtk.MessageDialog(
                transient_for=self, modal=True,
                message_type=Gtk.MessageType.QUESTION,
                buttons=Gtk.ButtonsType.OK_CANCEL,
                text="A rip is in progress.",
            )
            dlg.format_secondary_text("Quit anyway and abandon the rip?")
            resp = dlg.run()
            dlg.destroy()
            if resp != Gtk.ResponseType.OK:
                return True
            self._signal_group(signal.SIGTERM)
        Gtk.main_quit()
        return False

    def on_destroy(self, *_):
        self.log_obj.write(f"[{_ts()}] window closed")
        self.log_obj.close()
        Gtk.main_quit()


def _other_instance_pid():
    """PID of another running window, or None.

    Single-window by design: two windows both poll /dev/sr0 and both run the
    startup work-dir sweep, so a second one is a hazard. Only look at python
    processes whose command line names this very script.
    """
    me = os.getpid()
    marker = os.path.basename(__file__ or "rip-cd-gui.py")
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except OSError:
        return None
    for p in pids:
        if int(p) == me:
            continue
        try:
            with open("/proc/%s/cmdline" % p, "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if marker in cmd and "python" in cmd:
            return p
    return None


def main():
    # Headless: `--export-diagnostics [--out DIR]` writes the redacted bundle
    # and exits, so a user can still produce logs to send when the window
    # itself will not open. No display required.
    _args = sys.argv[1:]
    if "--export-diagnostics" in _args or "--share-logs" in _args:
        dest = None
        if "--out" in _args:
            i = _args.index("--out")
            if i + 1 < len(_args):
                dest = _args[i + 1]
        try:
            path = export_diagnostics(load_settings(), dest)
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("export failed: %s\n" % exc)
            return 1
        print(path)
        return 0
    # One window at a time: a second would fight the first over the drive and
    # both run the work-dir sweep.
    other = _other_instance_pid()
    if other:
        try:
            dlg = Gtk.MessageDialog(
                message_type=Gtk.MessageType.INFO,
                buttons=Gtk.ButtonsType.OK,
                text="%s is already running." % APP_NAME)
            dlg.format_secondary_text(
                "Only one window runs at a time \u2014 a second would fight the "
                "first over the disc drive.\n\nSwitch to the window already "
                "open (process %s)." % other)
            dlg.run()
            dlg.destroy()
        except Exception:  # noqa: BLE001
            sys.stderr.write("%s is already running (pid %s)\n" % (APP_NAME, other))
        return 0
    # name the process so GNOME matches the window to our .desktop (dock icon)
    try:
        GLib.set_prgname(APP_ID)
        Gdk.set_program_class(APP_ID)
    except Exception:  # noqa: BLE001
        pass
    settings = load_settings()
    # Fresh install: ask where the music and logs go, and offer the network
    # share (skippable — Settings can turn it on later).
    share_msg = None
    if not settings.get("setup_done"):
        wiz = SetupWizard(None, settings)
        wiz.show_all()
        wiz.run()
        got = dict(wiz.out)
        wiz.destroy()
        share_msg = got.pop("_share_msg", None)
        settings.update(got)
        save_settings(settings)

    log = SessionLog(log_dir_of(settings), settings.get("keep_logs", 20))
    win = RipperWindow(log)

    # Aborted rips leave their ~/abcde.<discid> work dir behind (tens of MB
    # each), so clear any orphans before a new rip can start.
    n_swept, bytes_swept = sweep_stale_workdirs()
    if n_swept:
        win.log(f"[{_ts()}] swept {n_swept} leftover rip work dir(s), "
                f"freed {bytes_swept / 1e6:.0f} MB\n")

    def excepthook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            win.log(f"\n[{_ts()}] !!! UNCAUGHT ERROR !!!\n{text}\n")
        except Exception:  # noqa: BLE001
            pass
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = excepthook
    ensure_assets()
    try:
        win.set_icon_from_file(APP_ICON_PATH)
    except Exception:  # noqa: BLE001
        pass
    win.show_all()
    win._sync_disc_row()
    if share_msg:
        win.log(f"[{_ts()}] share setup staged: {share_msg}\n"
                f"[{_ts()}] double-click it once to create the share "
                f"(it asks for your password).\n")
    Gtk.main()


if __name__ == "__main__":
    main()
