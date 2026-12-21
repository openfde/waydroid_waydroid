# Copyright 2021 Erfan Abdi
# SPDX-License-Identifier: GPL-3.0-or-later
import logging
import threading
from tools.interfaces import IClipboard
import os 
import json
import re
import shutil
import subprocess
from urllib.parse import quote

try:
    if 'DISPLAY' in os.environ:
        if 'WAYLAND_DISPLAY' in os.environ:
            del os.environ['WAYLAND_DISPLAY']
    import pyclip
    canClip = True
except Exception as e:
    logging.debug(str(e))
    canClip = False

stopping = False

# ---------------------------------------------------------------------------
# File uri-list handling
#
# Android and Linux exchange FILES as a newline separated "text/uri-list"
# (file:// URIs). pyclip only copies/pastes *text*, so it never advertises the
# text/uri-list target: when a Linux file manager copies files and Android reads
# them it works by accident, but when Android pushes a file the file manager
# asks the clipboard for "text/uri-list" and gets NOTHING -> "paste does nothing".
#
# To fix that we bypass pyclip for uri-lists and talk to the clipboard tools
# directly so we can set/query the  text/uri-list mime type explicitly.
# ---------------------------------------------------------------------------

FILE_URI_PREFIX = "file://"

# Hard cap for any subprocess we spawn on behalf of a gbinder transaction.  Without
# this, a hung wl-copy/wl-paste/xclip (unresponsive compositor or X selection owner)
# would block the single-threaded service forever, and every Android clipboard caller
# waiting on the reply would stall with it -> system-wide ANRs.  With it, the host
# transaction always answers within this bound and callers degrade gracefully instead
# of hanging.  Tune up if very large clipboards ever need it.
CLIP_TOOL_TIMEOUT = 3.0


def _is_file_uri_list(value):
    """True when every non-empty line of value is a file:// URL.

    Matches the Android side's detection (android.openfde.Clipboard): CRLF or LF
    separated, optional surrounding quotes, a real uri-list contains nothing else.
    """
    if not isinstance(value, str) or not value:
        return False
    any_file = False
    for line in re.split(r'[\r\n]+', value):
        entry = line.strip().strip("'\"")
        if not entry:
            continue
        if not entry.startswith(FILE_URI_PREFIX):
            return False
        any_file = True
    return any_file


def _run(cmd, data=None, timeout=CLIP_TOOL_TIMEOUT):
    """Runs a clipboard tool, feeding `data` on stdin. Returns stdout bytes or None.

    `timeout` bounds the call so a stuck clipboard tool can never wedge the single
    gbinder service thread (returning None degrades the operation gracefully).
    """
    try:
        proc = subprocess.run(
            cmd,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        if proc.returncode == 0:
            return proc.stdout
    except subprocess.TimeoutExpired as e:
        logging.debug("clipboard tool timed out after %ss: %s", timeout, cmd)
        try:
            if e.stderr:
                logging.debug("clipboard tool stderr: %s", e.stderr)
        except Exception:
            pass
    except Exception as e:
        logging.debug("clipboard tool failed %s: %s", cmd, e)
    return None


def _copy_with_mime(value, mime):
    """Writes `value` to the OS clipboard announcing `mime`.

    Uses wl-copy on Wayland and xclip on X11 directly (instead of pyclip, which is
    text-only). Returns True on success.
    """
    payload = value.encode('utf-8') if isinstance(value, str) else value
    if os.environ.get('WAYLAND_DISPLAY'):
        wl_copy = shutil.which('wl-copy')
        if wl_copy:
            return _run([wl_copy, '--type', mime], data=payload) is not None
    xclip = shutil.which('xclip')
    if xclip:
        return _run([xclip, '-selection', 'clipboard', '-t', mime], data=payload) is not None
    return False


# text/uri-list convention: one URI per line, CRLF separated and newline
# terminated (matches what a Linux file manager itself puts on the clipboard).
URI_LIST_EOL = "\r\n"


def _encode_uri_list(value):
    """Rewrites a raw file:// uri-list into one host file managers will paste.

    A text/uri-list is one file:// URI per line, CRLF separated and newline
    terminated. Non-ASCII bytes (Chinese filenames/folders) and spaces MUST be
    percent-encoded (e.g. 桌面 -> %E6%A1%8C%E9%9D%A2) or Nautilus/Dolphin reject
    the whole list and "paste does nothing": Android hands over the raw path
    (file:///home/openfde/桌面/x.png) while the host clipboard always uses the
    encoded form (file:///home/openfde/%E6%A1%8C%E9%9D%A2/x.png).

    URIs that are already percent-encoded (e.g. a list copied back out of a
    Linux file manager) are left untouched to avoid double-encoding (%%20).
    """
    uris = []
    for line in re.split(r'[\r\n]+', value):
        entry = line.strip().strip("'\"")
        if not entry:
            continue
        if entry.startswith(FILE_URI_PREFIX):
            path = entry[len(FILE_URI_PREFIX):]
            if not re.search(r'%[0-9A-Fa-f]{2}', path):
                path = quote(path, safe="/")
            uris.append(FILE_URI_PREFIX + path)
    return URI_LIST_EOL.join(uris) + URI_LIST_EOL


# ---------------------------------------------------------------------------
# Android media dir -> host user dir mapping
#
# The Android side hands over the container's on-disk path to its media:
#   file://<home>/.local/share/openfde17/data/media/0/Music/x.mp4
# Pointing the host clipboard at that path "works" only because the container
# data dir happens to be visible, but files land deep inside the container's
# private data. Instead we translate the well-known Android media subfolders to
# the *host's* localized user folders (音乐 / Pictures / ...) taken from
# ~/.config/user-dirs.dirs, so a file copied from Android lands exactly where
# the user expects and is pasted by the file manager.
# ---------------------------------------------------------------------------

# Android media dir kind -> (XDG user-dirs key, English fallback folder name)
ANDROID_MEDIA_DIRS = {
    "Music": ("XDG_MUSIC_DIR", "Music"),
    "Pictures": ("XDG_PICTURES_DIR", "Pictures"),
    "DCIM": ("XDG_PICTURES_DIR", "Pictures"),
    "Movies": ("XDG_VIDEOS_DIR", "Videos"),
    "Download": ("XDG_DOWNLOAD_DIR", "Downloads"),
    "Documents": ("XDG_DOCUMENTS_DIR", "Documents"),
    "Recordings": ("XDG_MUSIC_DIR", "Music"),
}

# Separates the container data dir from the Android media layout:
#   .../data/media/0/<Kind>/<rest>
ANDROID_MEDIA_MARKER = "/data/media/0/"


def _user_home():
    return os.path.expanduser("~")


def _xdg_user_dir(key, home):
    """Reads a localized XDG user dir (XDG_MUSIC_DIR etc.) from the host's
    ~/.config/user-dirs.dirs, resolving $HOME. Returns the absolute path or
    None when the config is missing/unknown."""
    config_home = os.environ.get('XDG_CONFIG_HOME', os.path.join(home, ".config"))
    path = os.path.join(config_home, "user-dirs.dirs")
    try:
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                m = re.match(r'\s*{}\s*=\s*"(.*)"\s*'.format(re.escape(key)), line)
                if m:
                    value = m.group(1).replace("$HOME", home)
                    value = os.path.expanduser(value)
                    if not os.path.isabs(value):
                        value = os.path.join(home, value)
                    return value
    except OSError:
        logging.debug("no %s, keeping default folder names", path)
    return None


def _host_media_dir(kind, home):
    """Returns the host's localized folder for an Android media dir `kind`, or
    None when `kind` is not a known media dir (caller keeps the original path)."""
    xdg_key, fallback = ANDROID_MEDIA_DIRS.get(kind, (None, None))
    if fallback is None:
        return None
    value = _xdg_user_dir(xdg_key, home) if xdg_key else None
    return value or os.path.join(home, fallback)


def _translate_uri(uri, home):
    """Maps one file:// URI pointing into the Android media dir to the host's
    corresponding localized user folder. Unrelated URIs are returned as-is."""
    if not uri.startswith(FILE_URI_PREFIX):
        return uri
    path = uri[len(FILE_URI_PREFIX):]
    idx = path.find(ANDROID_MEDIA_MARKER)
    if idx == -1:
        return uri
    after = path[idx + len(ANDROID_MEDIA_MARKER):]  # e.g. "Music/x.mp4"
    kind, _, rest = after.partition("/")
    target = _host_media_dir(kind, home)
    if target is None:
        return uri  # unknown kind: keep the (still host-reachable) original
    new_path = target
    if rest:
        new_path += "/" + rest
    return FILE_URI_PREFIX + new_path


def _translate_uri_list(value, home):
    """Rewrites every line of a uri-list so Android media paths point at the
    host's localized user folders instead of the container's private data."""
    lines = []
    for line in re.split(r'[\r\n]+', value):
        entry = line.strip().strip("'\"")
        if not entry:
            continue
        lines.append(_translate_uri(entry, home))
    return "\n".join(lines)


def _copy_text_uri_list(value):
    """Pushes a file uri-list with the correct text/uri-list target so Linux file
    managers treat it as actual files. Falls back to pyclip (text only) otherwise."""
    home = _user_home()
    translated = _translate_uri_list(value, home)
    logging.debug("_copy_text_uri_list "+translated)
    if not _copy_with_mime(_encode_uri_list(translated), 'text/uri-list'):
        logging.debug("no wl-copy/xclip available, falling back to pyclip")
        pyclip.copy(value)


def _paste_bytes():
    """Reads the clipboard, preferring the text/uri-list target (a file copy made on
    Linux), then falling back to text. Returns raw bytes."""
    if os.environ.get('WAYLAND_DISPLAY'):
        wl_paste = shutil.which('wl-paste')
        if wl_paste:
            try:
                types = subprocess.check_output([wl_paste, '--list-types'], text=True,
                                                timeout=CLIP_TOOL_TIMEOUT) or ""
                if 'text/uri-list' in types:
                    out = _run([wl_paste])
                    if out is not None:
                        return out
                    # wl-paste hung/timeout: do not stack another timeout on the
                    # fallback below; report empty so callers degrade gracefully.
                    return b""
            except subprocess.TimeoutExpired:
                # Compositor is unresponsive; bail out immediately instead of
                # chaining a second 3s wait on wl-paste --no-newline.
                logging.debug("wl-paste --list-types timed out")
                return b""
            except Exception as e:
                logging.debug("wl-paste --list-types failed: %s", e)
            out = _run([wl_paste, '--no-newline'])
            if out is not None:
                return out
        return b""
    xclip = shutil.which('xclip')
    if xclip:
        # Prefer the uri-list target when a file copy is on the clipboard.
        out = _run([xclip, '-o', '-selection', 'clipboard', '-t', 'text/uri-list'])
        if out is not None and out.strip():
            return out
        out = _run([xclip, '-o', '-selection', 'clipboard'])
        if out is not None:
            return out
    return b""


def start(args):
    def sendClipboardData(value):
        try:
            logging.debug("sendClipboardData "+value)
            if _is_file_uri_list(value):
                _copy_text_uri_list(value)
            else:
                pyclip.copy(value)
        except Exception as e:
            logging.debug(str(e))

    def getClipboardData():
        try:
            text = _paste_bytes()
            if isinstance(text, bytes):
                text = text.decode('utf-8') 
            has_unicode_escape = bool(re.search(r'\\u[0-9a-fA-F]{4}', text))
            has_other_escape = bool(re.search(r'\\[ntr"\'\\]', text))
            if has_unicode_escape or has_other_escape:
                text = text.encode('utf-8').decode('unicode_escape')
            return text
        except Exception as e:
            logging.debug(str(e))
        return ""

    def service_thread():
        while not stopping:
            IClipboard.add_service(args, sendClipboardData, getClipboardData)

    if canClip:
        global stopping
        stopping = False
        args.clipboard_manager = threading.Thread(target=service_thread, daemon=True)
        args.clipboard_manager.start()
    else:
        logging.warning("Failed to start Clipboard manager service, check logs")

def stop(args):
    global stopping
    stopping = True
    try:
        if args.clipboardLoop:
            args.clipboardLoop.quit()
    except AttributeError:
        logging.debug("Clipboard service is not even started")
