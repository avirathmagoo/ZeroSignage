#!/usr/bin/env python3
"""PiSignage - lightweight digital signage for the Raspberry Pi Zero 2 W.

PLAY mode (default): loops a playlist of images and videos through mpv
    (DRM/KMS, no desktop needed). GPIO triggers can pop up specific media.
EDIT mode (edit pin grounded at boot): no playback; serves a web UI on port 80
    to upload media, set durations, configure GPIO triggers and settings.

See README.md for installation and usage.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import itertools
import json
import logging
import math
import os
import queue
import random
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

log = logging.getLogger("pisignage")

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("PISIGNAGE_DATA", APP_DIR / "data"))
MEDIA_DIR = DATA_DIR / "media"
CONFIG_PATH = DATA_DIR / "config.json"
META_PATH = DATA_DIR / "meta.json"
RUN_DIR = Path(os.environ.get("PISIGNAGE_RUN", "/run/pisignage"))
WEB_DIR = APP_DIR / "web"

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
VIDEO_EXT = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm"}
# BCM numbers offered for the edit pin and triggers (GPIO 0/1 = HAT EEPROM, 14/15 = serial console)
ALLOWED_PINS = [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 16, 17, 18, 19,
                20, 21, 22, 23, 24, 25, 26, 27]
PHYS = {2: 3, 3: 5, 4: 7, 5: 29, 6: 31, 7: 26, 8: 24, 9: 21, 10: 19, 11: 23,
        12: 32, 13: 33, 16: 36, 17: 11, 18: 12, 19: 35, 20: 38, 21: 40,
        22: 15, 23: 16, 24: 18, 25: 22, 26: 37, 27: 13}
FONT_PATHS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]


# --------------------------------------------------------------------------
# Validation helpers
# --------------------------------------------------------------------------
def _fail(msg):
    raise ValueError(msg)


def _int(v, lo, hi, name):
    try:
        v = int(v)
    except (TypeError, ValueError):
        _fail(f"{name} must be a number")
    if not lo <= v <= hi:
        _fail(f"{name} must be between {lo} and {hi}")
    return v


def _bool(v):
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _choice(v, options, name):
    if v not in options:
        _fail(f"{name} must be one of {list(options)}")
    return v


DEFAULT_SETTINGS = {
    "edit_pin": 17,            # BCM pin; ground at boot => edit mode
    "image_duration": 10,      # default seconds per image
    "shuffle": False,
    "mute": False,
    "fit": "fit",              # fit | fill | stretch
    "rotate": 0,               # 0 | 90 | 180 | 270
    "background": "#000000",
    "resolution": "auto",      # auto | 720 | 1080
    "optimize_images": True,   # downscale uploads to screen size
    "web_port": 80,
    "web_password": "",        # empty = no login
    "vo": "gpu",               # gpu | drm
    "hwdec": "v4l2m2m-copy",
    "extra_mpv_args": "",      # editable in config.json only (not via web)
    "power_enabled": True,     # long-press button => shut down
    "power_pin": 3,            # GPIO3 can also wake a halted Pi
    "power_hold": 3,           # seconds to hold
    "hotspot_enabled": True,   # edit mode: make a Wi-Fi hotspot when no network
    "hotspot_ssid": "PiSignage-Setup",
    "hotspot_password": "",    # generated on first start
}
WEB_READONLY = {"extra_mpv_args"}


def _hotspot_name(v):
    v = str(v).strip()
    return v if 1 <= len(v) <= 32 else _fail("hotspot name must be 1-32 characters")


def _hotspot_pw(v):
    v = str(v)
    return v if v == "" or 8 <= len(v) <= 63 else _fail("hotspot password must be 8-63 characters")


SETTING_RULES = {
    "edit_pin": lambda v: _choice(_int(v, 0, 99, "edit_pin"), ALLOWED_PINS, "edit_pin"),
    "image_duration": lambda v: _int(v, 1, 86400, "image_duration"),
    "shuffle": _bool,
    "mute": _bool,
    "optimize_images": _bool,
    "fit": lambda v: _choice(v, ("fit", "fill", "stretch"), "fit"),
    "rotate": lambda v: _choice(_int(v, 0, 360, "rotate"), (0, 90, 180, 270), "rotate"),
    "background": lambda v: str(v) if re.fullmatch(r"#[0-9a-fA-F]{6}", str(v)) else _fail("background must look like #000000"),
    "resolution": lambda v: _choice(str(v), ("auto", "720", "1080"), "resolution"),
    "web_port": lambda v: _int(v, 1, 65535, "web_port"),
    "web_password": lambda v: str(v)[:64],
    "vo": lambda v: _choice(v, ("gpu", "drm"), "vo"),
    "hwdec": lambda v: str(v) if re.fullmatch(r"[a-z0-9_,\-]{1,40}", str(v)) else _fail("invalid hwdec"),
    "extra_mpv_args": lambda v: str(v)[:300],
    "power_enabled": _bool,
    "power_pin": lambda v: _choice(_int(v, 0, 99, "power_pin"), ALLOWED_PINS, "power_pin"),
    "power_hold": lambda v: _int(v, 1, 10, "power_hold"),
    "hotspot_enabled": _bool,
    "hotspot_ssid": _hotspot_name,
    "hotspot_password": _hotspot_pw,
}


def clean_settings(d, base, from_web=False, lenient=False):
    out = dict(base)
    for k, v in (d or {}).items():
        if k not in SETTING_RULES or (from_web and k in WEB_READONLY):
            continue
        try:
            out[k] = SETTING_RULES[k](v)
        except ValueError:
            if not lenient:
                raise
            log.warning("ignoring invalid setting %s=%r", k, v)
    return out


def reserved_pins(settings):
    """Pins that cannot be used by triggers."""
    r = {settings["edit_pin"]}
    if settings["power_enabled"]:
        r.add(settings["power_pin"])
    return r


def check_settings_pins(settings):
    if settings["power_enabled"] and settings["power_pin"] == settings["edit_pin"]:
        _fail("The power button and the edit-mode pin must be different pins")


def new_password():
    return "signage%04d" % random.randrange(10000)


def media_type(name):
    ext = os.path.splitext(str(name))[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    return None


def valid_media_name(name):
    name = str(name or "")
    if not name or name != Path(name).name or name.startswith("."):
        _fail("invalid file name")
    if media_type(name) is None:
        _fail(f"unsupported file type: {name}")
    return name


def clean_color(v, default):
    if v in (None, ""):
        return default
    if re.fullmatch(r"#[0-9a-fA-F]{6}", str(v)):
        return str(v).lower()
    _fail("colours must look like #1e293b")


def clean_id(v):
    s = re.sub(r"[^A-Za-z0-9_-]", "", str(v or ""))[:20]
    return s or uuid.uuid4().hex[:8]


def clean_item(d):
    """A playlist entry: an image/video file ('media') or a text slide ('text')."""
    kind = d.get("kind") or "media"
    dur = d.get("duration")
    item = {"id": clean_id(d.get("id")), "kind": kind,
            "duration": None if dur in (None, "") else _int(dur, 1, 86400, "duration"),
            "enabled": _bool(d.get("enabled", True))}
    if kind == "media":
        item.update(file=valid_media_name(d.get("file")),
                    loop=_int(d.get("loop", 1), 1, 99, "loop"),
                    mute=_bool(d.get("mute", False)))
    elif kind == "text":
        text = str(d.get("text", "")).replace("\r", "").strip()[:500]
        if not text:
            _fail("a text slide needs some text")
        item.update(file=None, text=text, bg=clean_color(d.get("bg"), "#0f172a"),
                    fg=clean_color(d.get("fg"), "#ffffff"))
    else:
        _fail("unknown playlist item type")
    return item


def clean_playlist(d, lenient=False):
    items = []
    for x in d.get("items", []):
        try:
            items.append(clean_item(x))
        except ValueError:
            if not lenient:
                raise
            log.warning("dropping invalid playlist entry %r", x)
    return {"id": clean_id(d.get("id")), "name": str(d.get("name") or "").strip()[:40] or "Playlist",
            "items": items}


TRIGGER_ACTIONS = ("media", "next", "prev", "pause", "playlist")


def clean_trigger(d, reserved):
    pin = _choice(_int(d.get("pin"), 0, 99, "pin"), ALLOWED_PINS, "pin")
    if pin in reserved:
        _fail(f"GPIO {pin} is already used by the edit-mode pin or the power button")
    action = _choice(d.get("action") or "media", TRIGGER_ACTIONS, "action")
    t = {"id": clean_id(d.get("id")), "pin": pin, "action": action,
         "enabled": _bool(d.get("enabled", True)), "label": str(d.get("label", ""))[:40],
         "file": "", "mode": _choice(d.get("mode", "hold"), ("hold", "timed"), "mode"),
         "duration": _int(d.get("duration", 10), 1, 86400, "duration"), "playlist": ""}
    if action == "media":
        t["file"] = valid_media_name(d.get("file"))
    elif action == "playlist":
        if not d.get("playlist"):
            _fail("choose a playlist for the trigger")
        t["playlist"] = clean_id(d.get("playlist"))
    return t


def clean_triggers(lst, reserved, lenient=False):
    out, seen = [], set()
    for d in lst or []:
        try:
            t = clean_trigger(d, reserved)
            if t["pin"] in seen:
                _fail(f"GPIO {t['pin']} is used by more than one trigger")
        except ValueError:
            if lenient:
                log.warning("dropping invalid trigger %r", d)
                continue
            raise
        seen.add(t["pin"])
        out.append(t)
    return out


# --------------------------------------------------------------------------
# Config store
# --------------------------------------------------------------------------
class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self.lock = threading.RLock()
        self.data, changed = self._load()
        if changed:
            try:
                self._save()
            except OSError:
                log.exception("could not write config")

    def _load(self):
        raw, changed = {}, False
        try:
            raw = json.loads(self.path.read_text())
            if not isinstance(raw, dict):
                raise ValueError("config root must be an object")
        except FileNotFoundError:
            pass
        except Exception:
            log.exception("config unreadable - starting from defaults (old file kept)")
            try:
                self.path.rename(self.path.with_name(f"config.corrupt-{int(time.time())}.json"))
            except OSError:
                pass
            raw = {}
        settings = clean_settings(raw.get("settings"), DEFAULT_SETTINGS, lenient=True)
        try:
            check_settings_pins(settings)
        except ValueError:
            log.warning("power button pin equals the edit pin - power button disabled")
            settings["power_enabled"] = False
        if not settings["hotspot_password"]:
            settings["hotspot_password"], changed = new_password(), True

        pls_raw = raw.get("playlists")
        if not isinstance(pls_raw, list) or not pls_raw:       # migrate the old single playlist
            pls_raw = [{"id": "main", "name": "Main", "items": raw.get("playlist", [])}]
            changed = True
        playlists, ids = [], set()
        for p in pls_raw:
            if isinstance(p, dict):
                pl = clean_playlist(p, lenient=True)
                if pl["id"] not in ids:
                    ids.add(pl["id"])
                    playlists.append(pl)
        if not playlists:
            playlists = [{"id": "main", "name": "Main", "items": []}]
        active = raw.get("active_playlist")
        if active not in {p["id"] for p in playlists}:
            active = playlists[0]["id"]

        triggers = clean_triggers(raw.get("triggers"), reserved_pins(settings), lenient=True)
        known = raw.get("known_files")
        if not isinstance(known, list) and not ("playlist" in raw or "playlists" in raw):
            known, changed = [], True          # brand-new install: existing media joins the active playlist
        elif not isinstance(known, list):      # upgrading an older config: keep the playlist exactly as it was
            known = sorted({m["name"] for m in list_media()}
                           | {i["file"] for p in playlists for i in p["items"] if i["kind"] == "media"}
                           | {t["file"] for t in triggers if t["file"]})
            changed = True
        return ({"settings": settings, "playlists": playlists, "active_playlist": active,
                 "triggers": triggers, "known_files": known}, changed)

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

    def setting(self, name):
        with self.lock:
            return self.data["settings"][name]

    def _playlist(self, pid):
        for p in self.data["playlists"]:
            if p["id"] == (pid or self.data["active_playlist"]):
                return p
        return self.data["playlists"][0]

    def set_settings(self, d):
        with self.lock:
            new = clean_settings(d, self.data["settings"], from_web=True)
            check_settings_pins(new)
            triggers = clean_triggers(self.data["triggers"], reserved_pins(new))
            if not new["hotspot_password"]:
                new["hotspot_password"] = new_password()
            self.data["settings"], self.data["triggers"] = new, triggers
            self._save()

    def set_playlists(self, playlists, active):
        with self.lock:
            if not isinstance(playlists, list) or not playlists:
                _fail("at least one playlist is required")
            out, ids = [], set()
            for p in playlists:
                pl = clean_playlist(p)
                if pl["id"] in ids:
                    _fail("duplicate playlist id")
                ids.add(pl["id"])
                for it in pl["items"]:
                    if it["kind"] == "media" and not (MEDIA_DIR / it["file"]).is_file():
                        _fail(f"file not found: {it['file']}")
                out.append(pl)
            self.data["playlists"] = out
            self.data["active_playlist"] = active if active in ids else out[0]["id"]
            self.data["triggers"] = [t for t in self.data["triggers"]
                                     if t["action"] != "playlist" or t["playlist"] in ids]
            self._save()

    def set_triggers(self, items):
        with self.lock:
            out = clean_triggers(items, reserved_pins(self.data["settings"]))
            ids = {p["id"] for p in self.data["playlists"]}
            for t in out:
                if t["action"] == "media" and not (MEDIA_DIR / t["file"]).is_file():
                    _fail(f"file not found: {t['file']}")
                if t["action"] == "playlist" and t["playlist"] not in ids:
                    _fail("the playlist chosen for a trigger no longer exists")
            self.data["triggers"] = out
            self._save()

    def add_to_playlist(self, name, pid=None):
        with self.lock:
            self._playlist(pid)["items"].append(clean_item({"file": name}))
            if name not in self.data["known_files"]:
                self.data["known_files"].append(name)
            self._save()

    def remove_files(self, names):
        """Forget deleted media files everywhere (playlists, triggers, known list) in one write."""
        names = set(names)
        with self.lock:
            for p in self.data["playlists"]:
                p["items"] = [i for i in p["items"] if i.get("file") not in names]
            self.data["triggers"] = [t for t in self.data["triggers"] if t["file"] not in names]
            self.data["known_files"] = [n for n in self.data["known_files"] if n not in names]
            self._save()

    def remove_file(self, name):
        self.remove_files([name])

    def sync_media(self):
        """Edit mode only: drop entries whose file vanished; add brand-new files to the active playlist."""
        with self.lock:
            if not MEDIA_DIR.is_dir():
                return
            names = {m["name"] for m in list_media()}
            changed = False
            for p in self.data["playlists"]:
                keep = [i for i in p["items"] if i["kind"] != "media" or i["file"] in names]
                if len(keep) != len(p["items"]):
                    p["items"], changed = keep, True
            tr = [t for t in self.data["triggers"] if t["action"] != "media" or t["file"] in names]
            if len(tr) != len(self.data["triggers"]):
                self.data["triggers"], changed = tr, True
            known = set(self.data["known_files"])
            new = sorted(names - known)
            if new:
                act = self._playlist(None)
                act["items"] += [clean_item({"file": n}) for n in new]
            kn = sorted((known & names) | set(new))
            if kn != sorted(known):
                self.data["known_files"], changed = kn, True
            if changed:
                self._save()


# --------------------------------------------------------------------------
# Media helpers
# --------------------------------------------------------------------------
def list_media():
    out = []
    try:
        entries = sorted(MEDIA_DIR.iterdir(), key=lambda p: p.name.lower())
    except FileNotFoundError:
        return out
    for p in entries:
        if p.name.startswith(".") or not p.is_file():
            continue
        t = media_type(p.name)
        if t:
            st = p.stat()
            out.append({"name": p.name, "type": t, "size": st.st_size, "mtime": int(st.st_mtime)})
    return out


def safe_name(filename):
    base = Path(str(filename or "").replace("\\", "/")).name
    stem, ext = os.path.splitext(base)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:80] or "media"
    return stem + ext.lower()


def unique_name(name):
    stem, ext = os.path.splitext(name)
    n, i = name, 2
    while (MEDIA_DIR / n).exists():
        n = f"{stem}_{i}{ext}"
        i += 1
    return n


def probe_video(path):
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,width,height,r_frame_rate,pix_fmt:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=25)
        j = json.loads(out.stdout)
        st = j["streams"][0]
        num, _, den = st.get("r_frame_rate", "0/1").partition("/")
        fps = float(num) / float(den or 1) if float(den or 1) else 0
        return {"codec": st.get("codec_name"), "width": st.get("width"), "height": st.get("height"),
                "fps": round(fps, 1), "pix_fmt": st.get("pix_fmt"),
                "duration": float(j.get("format", {}).get("duration") or 0)}
    except Exception:
        return None


class MetaCache:
    """Caches ffprobe results per file (keyed by size + mtime)."""

    def __init__(self):
        self.lock = threading.Lock()
        try:
            self.data = json.loads(META_PATH.read_text())
        except Exception:
            self.data = {}

    def get(self, name):
        p = MEDIA_DIR / name
        try:
            st = p.stat()
        except OSError:
            return None
        sig = f"{st.st_size}-{st.st_mtime_ns}"
        with self.lock:
            e = self.data.get(name)
            if e and e.get("sig") == sig:
                return e.get("info")
        info = probe_video(p)
        with self.lock:
            self.data[name] = {"sig": sig, "info": info}
            try:
                META_PATH.write_text(json.dumps(self.data))
            except OSError:
                pass
        return info


def video_warnings(info):
    if not info:
        return []
    w = []
    if info.get("codec") != "h264":
        w.append(f"{(info.get('codec') or 'unknown').upper()} has no hardware decoding on the Zero 2 W - may stutter. Convert to H.264.")
    if (info.get("height") or 0) > 1088 or (info.get("width") or 0) > 1920:
        w.append("Larger than 1080p - convert to 1920x1080 or smaller.")
    if (info.get("fps") or 0) > 31:
        w.append("Over 30 fps - frames may be dropped. Convert to 30 fps.")
    if info.get("pix_fmt") not in (None, "yuv420p"):
        w.append(f"Pixel format {info.get('pix_fmt')} (10-bit/other) is not hardware decodable. Convert to yuv420p.")
    return w


def process_image(src, dst, target, rotate):
    """Move src to dst, downscaling to the screen size (and applying EXIF rotation) if needed."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        os.replace(src, dst)
        return
    Image.MAX_IMAGE_PIXELS = 50_000_000
    tw, th = target
    if rotate in (90, 270):
        tw, th = th, tw
    try:
        with Image.open(src) as im:
            fmt = (im.format or "").upper()
            orient = im.getexif().get(0x0112, 1)
            if im.width <= tw and im.height <= th and orient in (0, 1):
                os.replace(src, dst)        # already fine: keep original bytes
                return
            if fmt == "JPEG":
                im.draft("RGB", (tw, th))   # decode at reduced size (saves RAM/time)
            img = ImageOps.exif_transpose(im)
            if img.width > tw or img.height > th:
                img.thumbnail((tw, th), Image.LANCZOS)
            ext = os.path.splitext(dst)[1].lower()
            if ext in (".jpg", ".jpeg"):
                img.convert("RGB").save(dst, "JPEG", quality=88, optimize=True)
            elif ext == ".png":
                img.save(dst, "PNG", optimize=True)
            elif ext == ".webp":
                img.save(dst, "WEBP", quality=88)
            else:
                img.convert("RGB").save(dst, "BMP")
        os.unlink(src)
    except Exception as e:
        raise ValueError(f"not a valid image ({e.__class__.__name__})")


# --------------------------------------------------------------------------
# Display detection / info cards
# --------------------------------------------------------------------------
def detect_display():
    fake = os.environ.get("PISIGNAGE_FAKE_DISPLAY")
    if fake:
        m = re.match(r"(\d+)x(\d+)", fake)
        return {"connected": True, "width": int(m[1]), "height": int(m[2]), "card": 0}
    found = None
    for st in sorted(Path("/sys/class/drm").glob("card*-HDMI-A-*/status")):
        card = re.match(r"card(\d+)-", st.parent.name)
        card = int(card[1]) if card else 0
        try:
            connected = st.read_text().strip() == "connected"
            modes = (st.parent / "modes").read_text().split()
        except OSError:
            continue
        found = found or {"connected": False, "width": 0, "height": 0, "card": card}
        if connected and modes:
            m = re.match(r"(\d+)x(\d+)", modes[0])      # first mode = preferred
            if m:
                return {"connected": True, "width": int(m[1]), "height": int(m[2]), "card": card}
    return found or {"connected": False, "width": 0, "height": 0, "card": 0}


def plan_resolution(settings):
    """Decide the output size. Auto: follow the monitor, capped at 1080p."""
    det = detect_display()
    w, h = (det["width"], det["height"]) if det["connected"] else (1920, 1080)
    pref = settings["resolution"]
    if pref == "720":
        target = (1280, 720)
    elif pref == "1080":
        target = (1920, 1080)
    elif w > 1920 or h > 1080:
        target = (1920, 1080)
    else:
        target = (w, h)
    mode = None
    if det["connected"] and target != (w, h):
        mode = f"{target[0]}x{target[1]}"       # force a lower mode than the monitor's preferred
    label = "1080p" if target[1] >= 1000 else "720p" if target[1] >= 700 else f"{target[1]}p"
    return {"target": target, "mode": mode, "label": label, "detected": det, "card": det["card"]}


def make_card(path, size, title, lines):
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    w, h = size

    def font(px):
        for p in FONT_PATHS:
            try:
                return ImageFont.truetype(p, px)
            except OSError:
                pass
        return ImageFont.load_default()

    img = Image.new("RGB", size, "#0b1220")
    d = ImageDraw.Draw(img)
    m = w // 12
    d.rectangle([m, h // 5, m + w // 90, h * 4 // 5], fill="#38bdf8")
    y = h // 5
    ft, fl = font(h // 11), font(max(14, h // 24))
    d.text((m + w // 25, y), title, font=ft, fill="#f1f5f9")
    y += h // 7
    for ln in lines:
        d.text((m + w // 25, y), ln, font=fl, fill="#38bdf8" if "http://" in ln else "#94a3b8")
        y += h // 16
    img.save(path, "PNG")
    return True


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        pass
    finally:
        s.close()
    try:
        out = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=3).stdout.split()
        return out[0] if out else None
    except Exception:
        return None


def system_info():
    info = {"hostname": socket.gethostname(), "ip": local_ip()}
    try:
        du = shutil.disk_usage(DATA_DIR)
        info.update(disk_free=du.free, disk_total=du.total)
    except OSError:
        pass
    try:
        info["cpu_temp"] = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except (OSError, ValueError):
        pass
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                info["mem_free"] = int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return info


def edit_pin_grounded(pin, samples=8, interval=0.04):
    """True if the pin is held at GND for the whole sampling window (debounced)."""
    try:
        from gpiozero import Button
        b = Button(pin, pull_up=True)
    except Exception as e:
        log.warning("cannot read GPIO %s (%s) - assuming not grounded", pin, e)
        return False
    try:
        time.sleep(0.05)
        for _ in range(samples):
            if not b.is_pressed:
                return False
            time.sleep(interval)
        return True
    finally:
        b.close()


# --------------------------------------------------------------------------
# Text slides
# --------------------------------------------------------------------------
def _wrap_text(text, font, max_w):
    lines = []
    for para in text.split("\n"):
        words, cur = para.split(), ""
        if not words:
            lines.append("")
            continue
        for w in words:
            while font.getlength(w) > max_w and len(w) > 1:     # a single over-long word
                k = len(w) - 1
                while k > 1 and font.getlength(w[:k]) > max_w:
                    k -= 1
                if cur:
                    lines.append(cur)
                    cur = ""
                lines.append(w[:k])
                w = w[k:]
            trial = f"{cur} {w}".strip()
            if cur and font.getlength(trial) > max_w:
                lines.append(cur)
                cur = w
            else:
                cur = trial
        lines.append(cur)
    return lines


def render_text_slide(item, target, rotate):
    """Render a text slide to a PNG sized for the screen (cached in RUN_DIR). Returns its path."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise RuntimeError("Pillow is not installed (sudo apt install python3-pil)")
    w, h = target
    if rotate in (90, 270):
        w, h = h, w
    key = hashlib.sha1(json.dumps([item["text"], item["bg"], item["fg"], w, h]).encode()).hexdigest()[:12]
    path = RUN_DIR / f"ts_{key}.png"
    if path.exists():
        return path

    def font(px):
        for p in FONT_PATHS:
            try:
                return ImageFont.truetype(p, px)
            except OSError:
                pass
        return ImageFont.load_default()

    box_w, box_h = int(w * 0.84), int(h * 0.80)
    chosen = None
    for px in range(int(h * 0.28), 15, -6):             # biggest text that fits
        f = font(px)
        lines = _wrap_text(item["text"], f, box_w)
        lh = int(px * 1.25)
        if lh * len(lines) <= box_h:
            chosen = (f, lines, lh)
            break
    if chosen is None:
        f = font(16)
        chosen = (f, _wrap_text(item["text"], f, box_w)[: max(1, box_h // 20)], 20)
    f, lines, lh = chosen
    img = Image.new("RGB", (w, h), item["bg"])
    d = ImageDraw.Draw(img)
    y = (h - lh * len(lines)) // 2
    for ln in lines:
        d.text(((w - f.getlength(ln)) / 2, y), ln, font=f, fill=item["fg"])
        y += lh
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG")
    return path


# --------------------------------------------------------------------------
# systemd watchdog heartbeat
# --------------------------------------------------------------------------
_last_beat = 0.0


def sd_notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError:
        pass


def beat():
    """Tell systemd we are alive (called from every loop; sent at most once a second)."""
    global _last_beat
    now = time.monotonic()
    if now - _last_beat >= 1.0:
        _last_beat = now
        sd_notify("WATCHDOG=1")


# --------------------------------------------------------------------------
# Wi-Fi setup hotspot (NetworkManager / nmcli)
# --------------------------------------------------------------------------
HOTSPOT_CON = "PiSignage-Hotspot"


def _nm(*args, timeout=25):
    try:
        return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        return subprocess.CompletedProcess(args, 1, "", str(e))


def _split_t(line, n):
    """Split a line of `nmcli -t` output on unescaped colons into at most n fields."""
    parts, cur, i = [], "", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur += line[i + 1]
            i += 2
            continue
        if c == ":" and len(parts) < n - 1:
            parts.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    parts.append(cur)
    return parts


def wifi_status():
    out = _nm("-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "device")
    for line in out.stdout.splitlines():
        p = _split_t(line, 4)
        if len(p) == 4 and p[1] == "wifi":
            up = p[2] == "connected"
            return {"dev": p[0], "connected": up and p[3] != HOTSPOT_CON,
                    "hotspot": up and p[3] == HOTSPOT_CON, "connection": p[3] if up else ""}
    return {"dev": None, "connected": False, "hotspot": False, "connection": ""}


def wifi_ip(dev):
    r = _nm("-g", "IP4.ADDRESS", "device", "show", dev)
    lines = r.stdout.strip().splitlines()
    return lines[0].split("/")[0].strip() if lines and lines[0].strip() else None


def wifi_scan(dev):
    r = _nm("-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", dev, "--rescan", "yes", timeout=40)
    best = {}
    for line in r.stdout.splitlines():
        p = _split_t(line, 3)
        if len(p) != 3 or not p[0]:
            continue
        try:
            sig = int(p[1])
        except ValueError:
            sig = 0
        if p[0] not in best or sig > best[p[0]]["signal"]:
            best[p[0]] = {"ssid": p[0], "signal": sig, "secure": bool(p[2].strip())}
    return sorted(best.values(), key=lambda n: -n["signal"])


def delete_hotspot_profile():
    if shutil.which("nmcli"):
        _nm("connection", "delete", HOTSPOT_CON)


class WifiManager:
    """Edit mode only: if no Wi-Fi connection appears, open a setup hotspot so the
    Wi-Fi name/password can be entered from a phone."""
    GRACE = 45  # seconds without a connection before the hotspot starts

    def __init__(self, cfg):
        self.cfg = cfg
        self.available = shutil.which("nmcli") is not None
        self.stop_evt = threading.Event()
        self.lock = threading.RLock()
        self.dev, self.client, self.hotspot = None, False, False
        self.connection, self.ip = "", None
        self.networks, self.last_result, self.busy = [], "", False
        self.t0 = time.monotonic()

    def state(self):
        s = self.cfg.snapshot()["settings"]
        return {"available": self.available and self.dev is not None, "connected": self.client,
                "connection": self.connection, "hotspot": self.hotspot, "hotspot_ssid": s["hotspot_ssid"],
                "hotspot_password": s["hotspot_password"], "ip": self.ip, "networks": list(self.networks),
                "busy": self.busy, "message": self.last_result}

    def poll(self):
        st = wifi_status()
        with self.lock:
            self.dev, self.client, self.hotspot, self.connection = st["dev"], st["connected"], st["hotspot"], st["connection"]
            self.ip = wifi_ip(self.dev) if self.dev and (self.client or self.hotspot) else None
        return st

    def loop(self):
        if not self.available:
            log.info("nmcli not found - Wi-Fi setup hotspot disabled")
            return
        delete_hotspot_profile()
        while not self.stop_evt.is_set():
            try:
                self.poll()
                if self.dev is None:
                    pass
                elif self.client:
                    self.t0 = time.monotonic()
                elif (not self.hotspot and not self.busy and self.cfg.setting("hotspot_enabled")
                      and time.monotonic() - self.t0 > self.GRACE):
                    self.start_hotspot()
            except Exception:
                log.exception("wifi manager")
            self.stop_evt.wait(5)

    def scan(self):
        if self.dev and not self.hotspot:       # scanning while the hotspot is up is unreliable
            try:
                self.networks = wifi_scan(self.dev)
            except Exception:
                log.exception("wifi scan")

    def start_hotspot(self):
        s = self.cfg.snapshot()["settings"]
        self.scan()                              # remember nearby networks for the setup page
        log.warning("no Wi-Fi connection - starting setup hotspot %r", s["hotspot_ssid"])
        _nm("connection", "delete", HOTSPOT_CON)
        r = _nm("device", "wifi", "hotspot", "ifname", self.dev, "con-name", HOTSPOT_CON,
                "ssid", s["hotspot_ssid"], "password", s["hotspot_password"], timeout=40)
        if r.returncode != 0:
            log.error("hotspot failed: %s", (r.stderr or r.stdout).strip())
            self.t0 = time.monotonic()           # try again after another grace period
            return
        _nm("connection", "modify", HOTSPOT_CON, "connection.autoconnect", "no")
        self.poll()

    def stop_hotspot(self):
        _nm("connection", "down", HOTSPOT_CON)
        delete_hotspot_profile()

    def connect(self, ssid, password):
        ssid, password = str(ssid or "").strip(), str(password or "")
        if not 1 <= len(ssid) <= 32:
            _fail("The network name must be 1-32 characters")
        if password and not 8 <= len(password) <= 63:
            _fail("A Wi-Fi password must be 8-63 characters (leave it empty for an open network)")
        if not self.available or not self.dev:
            _fail("No Wi-Fi adapter was found")
        if self.busy:
            _fail("Already connecting - please wait a moment")
        self.busy, self.last_result = True, f"Connecting to {ssid}..."
        threading.Thread(target=self._connect, args=(ssid, password), daemon=True).start()

    def _connect(self, ssid, password):
        try:
            time.sleep(2)                        # let the HTTP answer reach the phone first
            if self.hotspot:
                self.stop_hotspot()
            args = ["device", "wifi", "connect", ssid, "ifname", self.dev]
            if password:
                args += ["password", password]
            r = _nm(*args, timeout=60)
            if r.returncode == 0:
                self.last_result = f"Connected to {ssid}."
                log.info("connected to Wi-Fi %r", ssid)
            else:
                self.last_result = "Could not connect: " + (r.stderr or r.stdout).strip()[:150]
                log.warning(self.last_result)
                _nm("connection", "delete", ssid)
                self.t0 = time.monotonic() - self.GRACE + 10   # bring the hotspot back soon
        except Exception:
            log.exception("wifi connect")
        finally:
            self.busy = False
            try:
                self.poll()
            except Exception:
                pass

    def shutdown(self):
        self.stop_evt.set()
        if self.available:
            if self.hotspot:
                _nm("connection", "down", HOTSPOT_CON)
            delete_hotspot_profile()


# --------------------------------------------------------------------------
# mpv wrapper (JSON IPC)
# --------------------------------------------------------------------------
_MPV_VER = None


def mpv_version():
    """(major, minor) of the installed mpv; assumes a recent one if it cannot be read."""
    global _MPV_VER
    if _MPV_VER is None:
        try:
            out = subprocess.run(["mpv", "--version"], capture_output=True, text=True, timeout=10).stdout
            m = re.search(r"mpv[ -]v?(\d+)\.(\d+)", out)
            _MPV_VER = (int(m[1]), int(m[2])) if m else (0, 40)
        except Exception:
            _MPV_VER = (0, 40)
    return _MPV_VER


def build_mpv_args(s, plan, sock, level=0):
    """level 0 = configured, 1 = no forced drm-mode, 2 = software fallback (vo=drm, no hwdec)."""
    vo = s["vo"] if level < 2 else "drm"
    hw = s["hwdec"] if level < 2 else "no"
    a = ["mpv", "--idle=yes", "--force-window=yes", "--fs", "--input-terminal=no", "--no-osc",
         "--osd-level=0", "--no-input-default-bindings", "--input-vo-keyboard=no",
         f"--input-ipc-server={sock}", "--image-display-duration=inf", "--loop-file=no",
         "--keep-open=no", "--audio-display=no", "--msg-level=all=warn", "--profile=fast",
         "--demuxer-max-bytes=24MiB", "--demuxer-max-back-bytes=4MiB",
         "--osd-font-size=48", "--osd-align-x=center", "--osd-align-y=center",
         f"--vo={vo}", f"--hwdec={hw}"]
    if mpv_version() >= (0, 38):
        # mpv 0.38+: --background only picks the type; the colour is --background-color
        a += ["--background=color", f"--background-color={s['background']}"]
    else:
        a.append(f"--background={s['background']}")
    if vo == "gpu":
        a.append("--gpu-context=drm")
    a.append(f"--drm-device=/dev/dri/card{plan['card']}")
    if plan["mode"] and level == 0:
        a.append(f"--drm-mode={plan['mode']}")
    if s["fit"] == "fill":
        a.append("--panscan=1.0")
    elif s["fit"] == "stretch":
        a.append("--keepaspect=no")
    if s["rotate"]:
        a.append(f"--video-rotate={s['rotate']}")
    if s["mute"]:
        a.append("--no-audio")
    if s["extra_mpv_args"]:
        a += shlex.split(s["extra_mpv_args"])
    return a


class MPV:
    def __init__(self, cfg):
        self.cfg = cfg
        self.proc = None
        self.sock = None
        self.connected = False
        self.events = queue.Queue()
        self.plan = plan_resolution(cfg.snapshot()["settings"])
        self.sock_path = RUN_DIR / "mpv.sock"
        self.log_path = RUN_DIR / "mpv.log"
        self.level = 0
        self.fail_count = 0
        self._ids = itertools.count(1)
        self._pending = {}
        self._plock = threading.Lock()
        self._send_lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        self.stop()
        s = self.cfg.snapshot()["settings"]
        self.plan = plan_resolution(s)
        args = build_mpv_args(s, self.plan, self.sock_path, self.level)
        log.info("starting mpv (level %d, %s): %s", self.level, self.plan["label"], " ".join(args))
        try:
            self.sock_path.unlink()
        except FileNotFoundError:
            pass
        try:
            logf = open(self.log_path, "wb")
            self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf)
        except FileNotFoundError:
            log.error("mpv is not installed (sudo apt install mpv)")
            self.fail_count += 1
            return False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.proc.poll() is None:
            beat()
            if self.sock_path.exists():
                try:
                    s_ = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s_.connect(str(self.sock_path))
                    self.sock = s_
                    break
                except OSError:
                    s_.close()
            time.sleep(0.1)
        if not self.sock:
            self._log_tail()
            self.stop()
            self.fail_count += 1
            self.level = min(2, self.fail_count // 2)
            return False
        self.connected = True
        while not self.events.empty():
            self.events.get_nowait()
        threading.Thread(target=self._read_loop, args=(self.sock,), daemon=True).start()
        self.fail_count = 0
        return True

    def _log_tail(self):
        try:
            tail = self.log_path.read_text(errors="replace").strip().splitlines()[-12:]
            log.error("mpv failed to start. Last output:\n  %s", "\n  ".join(tail))
        except OSError:
            log.error("mpv failed to start")

    def stop(self):
        if self.sock:
            try:
                self.cmd("quit", timeout=1)
            except Exception:
                pass
        self.connected = False
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(3)
            except Exception:
                try:
                    self.proc.kill()
                    self.proc.wait(2)
                except Exception:
                    pass
            self.proc = None

    def alive(self):
        return bool(self.proc and self.proc.poll() is None and self.connected)

    # -- IPC ---------------------------------------------------------------
    def _read_loop(self, s):
        buf = b""
        try:
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if "request_id" in msg:
                        with self._plock:
                            slot = self._pending.get(msg["request_id"])
                        if slot:
                            slot[1] = msg
                            slot[0].set()
                    elif "event" in msg:
                        self.events.put(msg)
        except OSError:
            pass
        finally:
            if s is self.sock:
                self.connected = False

    def cmd(self, *args, timeout=8):
        rid = next(self._ids)
        slot = [threading.Event(), None]
        with self._plock:
            self._pending[rid] = slot
        try:
            with self._send_lock:
                self.sock.sendall(json.dumps({"command": list(args), "request_id": rid}).encode() + b"\n")
            if not slot[0].wait(timeout):
                raise TimeoutError(f"mpv did not answer {args[0]}")
            if slot[1].get("error") != "success":
                raise RuntimeError(f"mpv: {slot[1].get('error')}")
            return slot[1].get("data")
        finally:
            with self._plock:
                self._pending.pop(rid, None)

    def get_prop(self, name):
        try:
            return self.cmd("get_property", name, timeout=3)
        except Exception:
            return None

    def get_event(self, timeout):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty:
            return None

    def set_prop(self, name, value):
        """Best-effort property change (never raises)."""
        try:
            self.cmd("set_property", name, value, timeout=3)
            return True
        except Exception:
            return False

    def load(self, path, loop="no", mute=None, paused=False, timeout=25):
        """Load a file, replacing whatever is showing. True once it is on screen.
        loop: "no", "inf" or a number of EXTRA repeats; mute: per-file mute; paused: freeze on the first frame."""
        while not self.events.empty():
            self.events.get_nowait()
        if isinstance(loop, bool):
            loop = "inf" if loop else "no"
        self.set_prop("pause", False)
        if mute is not None:
            self.set_prop("mute", bool(mute))
        try:
            self.cmd("set_property", "loop-file", str(loop))
            self.cmd("loadfile", str(path), "replace")
        except Exception as e:
            log.warning("loadfile failed: %s", e)
            return False
        started = False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            beat()
            ev = self.get_event(0.25)
            if ev is None:
                if not self.alive():
                    return False
                continue
            name = ev.get("event")
            if name == "start-file":
                started = True
            elif name == "file-loaded":
                if paused:
                    self.set_prop("pause", True)
                return True
            elif name == "end-file" and started:
                log.warning("cannot play %s (%s)", Path(path).name, ev.get("reason"))
                return False
        log.warning("timed out loading %s", Path(path).name)
        return False


# --------------------------------------------------------------------------
# GPIO triggers
# --------------------------------------------------------------------------
POWERING_OFF = threading.Event()
POWEROFF_CMD = ["systemctl", "poweroff"]


class TriggerManager:
    """Pins that, when grounded, either show a media file (hold/timed) or run an action
    (next / prev / pause / switch playlist)."""
    SIMPLE = ("next", "prev", "pause", "playlist")

    def __init__(self):
        self.lock = threading.Lock()
        self.buttons = {}
        self.by_pin = {}
        self.active = []        # media-trigger pins currently grounded, oldest first
        self.consumed = set()   # timed triggers already shown for this press
        self.commands = collections.deque(maxlen=8)
        self.last_cmd = 0.0
        self.event = threading.Event()
        self.armed_for = None   # pin set we last tried to arm (avoids retry/log spam)

    def configure(self, triggers):
        wanted = {t["pin"]: t for t in triggers if t["enabled"]}
        with self.lock:
            self.by_pin = wanted
        if set(wanted) == self.armed_for:
            return
        self.close()
        self.armed_for = set(wanted)
        with self.lock:
            self.by_pin = wanted
        if not wanted:
            return
        try:
            from gpiozero import Button
        except Exception as e:
            log.warning("GPIO unavailable (%s) - triggers disabled", e)
            return
        for pin in wanted:
            try:
                b = Button(pin, pull_up=True, bounce_time=0.05)
                b.when_pressed = lambda p=pin: self._pressed(p)
                b.when_released = lambda p=pin: self._released(p)
                self.buttons[pin] = b
                if b.is_pressed and wanted[pin]["action"] == "media":
                    self._pressed(pin)
                log.info("trigger armed on GPIO %d (%s)", pin, wanted[pin]["action"])
            except Exception:
                log.exception("cannot use GPIO %s as trigger", pin)

    def close(self):
        for b in self.buttons.values():
            try:
                b.close()
            except Exception:
                pass
        self.buttons = {}
        with self.lock:
            self.active, self.consumed = [], set()
            self.commands.clear()

    def _pressed(self, pin):
        with self.lock:
            t = self.by_pin.get(pin)
            if t and t["action"] in self.SIMPLE:
                now = time.monotonic()
                if now - self.last_cmd < 0.25:
                    return
                self.last_cmd = now
                self.commands.append({"action": t["action"], "playlist": t.get("playlist")})
            else:
                self.consumed.discard(pin)
                if pin in self.active:
                    self.active.remove(pin)
                self.active.append(pin)
        log.info("GPIO %d grounded", pin)
        self.event.set()

    def _released(self, pin):
        with self.lock:
            if pin in self.active:
                self.active.remove(pin)
            self.consumed.discard(pin)
        self.event.set()

    def current(self):
        """Newest grounded media trigger that still wants to be shown."""
        with self.lock:
            for pin in reversed(self.active):
                t = self.by_pin.get(pin)
                if pin not in self.consumed and t and t["action"] == "media":
                    return dict(t)
        return None

    def consume(self, pin):
        with self.lock:
            if pin in self.active:
                self.consumed.add(pin)

    def pop_command(self):
        with self.lock:
            return self.commands.popleft() if self.commands else None

    def has_command(self):
        with self.lock:
            return bool(self.commands)

    def clear_commands(self):
        with self.lock:
            self.commands.clear()


# --------------------------------------------------------------------------
# Power button
# --------------------------------------------------------------------------
class PowerButton:
    """Hold a button on power_pin to shut the Pi down. On GPIO3 a short press
    wakes a halted Pi again (built-in Raspberry Pi behaviour)."""

    def __init__(self, get_mpv):
        self.get_mpv = get_mpv
        self.btn = None
        self.pin, self.hold = None, 3
        self.holding = False
        self.lock = threading.Lock()

    def start(self, settings):
        if not settings["power_enabled"]:
            return
        self.pin, self.hold = settings["power_pin"], settings["power_hold"]
        try:
            from gpiozero import Button
            self.btn = Button(self.pin, pull_up=True, bounce_time=0.05)
            self.btn.when_pressed = self._down
            log.info("power button on GPIO %d (hold %d s to shut down)", self.pin, self.hold)
        except Exception as e:
            log.warning("power button unavailable: %s", e)

    def stop(self):
        if self.btn:
            try:
                self.btn.close()
            except Exception:
                pass
            self.btn = None

    def pressed(self):
        return bool(self.btn and self.btn.is_pressed)

    def _down(self):
        with self.lock:
            if self.holding or POWERING_OFF.is_set():
                return
            self.holding = True
        threading.Thread(target=self._watch, daemon=True).start()

    def _osd(self, text):
        mpv = self.get_mpv()
        if mpv and mpv.alive():
            try:
                mpv.cmd("show-text", text, 700, timeout=2)
            except Exception:
                pass

    def _watch(self):
        t0 = time.monotonic()
        try:
            while self.pressed():
                el = time.monotonic() - t0
                if el >= self.hold:
                    self.power_off()
                    return
                if el >= 0.6:
                    self._osd(f"Hold to power off...  {math.ceil(self.hold - el)}")
                time.sleep(0.2)
        finally:
            self.holding = False

    def power_off(self):
        POWERING_OFF.set()
        log.warning("power button held for %d s - shutting down", self.hold)
        mpv = self.get_mpv()
        try:
            if mpv and mpv.alive():
                lines = ["Wait until the green LED stops blinking,", "then it is safe to unplug the power."]
                if self.pin == 3:
                    lines.append("To switch on again, press the power button briefly.")
                card = RUN_DIR / "poweroff.png"
                if make_card(card, mpv.plan["target"], "Shutting down...", lines):
                    mpv.load(card, timeout=10)
        except Exception:
            log.exception("power-off card")
        time.sleep(2.0)
        subprocess.Popen(POWEROFF_CMD)


# --------------------------------------------------------------------------
# PLAY mode
# --------------------------------------------------------------------------
class Player:
    def __init__(self, cfg):
        self.cfg = cfg
        self.mpv = MPV(cfg)
        self.triggers = TriggerManager()
        self.stopping = threading.Event()
        self.card_key = None
        self.paused = False
        self.active_id = cfg.snapshot()["active_playlist"]

    def shutdown(self):
        self.stopping.set()
        self.triggers.event.set()

    # -- helpers -----------------------------------------------------------
    def show_card(self, key, title, lines):
        if self.card_key == key:
            return
        card = RUN_DIR / "card.png"
        if make_card(card, self.mpv.plan["target"], title, lines) and self.mpv.load(card):
            self.card_key = key

    def switch_playlist(self, pid):
        if any(p["id"] == pid for p in self.cfg.snapshot()["playlists"]):
            log.info("switching to playlist %s", pid)
            self.active_id, self.paused = pid, False

    def build_queue(self, s):
        pl = next((p for p in s["playlists"] if p["id"] == self.active_id), None) or s["playlists"][0]
        items = [i for i in pl["items"] if i["enabled"] and
                 (i["kind"] == "text" or (MEDIA_DIR / i["file"]).is_file())]
        if s["settings"]["shuffle"]:
            random.shuffle(items)
        return items, pl["name"]

    def wait_media(self, kind, seconds, abort, loops=1, loop=False, nav=True):
        """Wait until the current media has finished.
        Returns done/abort/stop/dead/timeout/error, or next/prev/switch (GPIO actions)."""
        if kind == "image":
            end = time.monotonic() + (seconds if seconds else float("inf"))
        else:
            dur = self.mpv.get_prop("duration")
            if loop:
                limit = float("inf")
            elif isinstance(dur, (int, float)) and dur > 0:
                limit = dur * max(1, loops) + 30
            else:
                limit = 6 * 3600
            end = time.monotonic() + limit
        last = time.monotonic()
        while True:
            beat()
            now = time.monotonic()
            if nav and self.paused:
                end += now - last          # the clock stands still while paused
            last = now
            if self.stopping.is_set() or POWERING_OFF.is_set():
                return "stop"
            if not self.mpv.alive():
                return "dead"
            if abort():
                return "abort"
            if nav:
                cmd = self.triggers.pop_command()
                if cmd:
                    a = cmd["action"]
                    if a == "pause":
                        self.paused = not self.paused
                        log.info("paused" if self.paused else "resumed")
                        if kind == "video":
                            self.mpv.set_prop("pause", self.paused)
                    elif a == "playlist":
                        self.switch_playlist(cmd["playlist"])
                        return "switch"
                    else:
                        return a           # "next" or "prev"
            if now >= end:
                if kind == "image":
                    return "done"
                log.warning("video did not finish in time - skipping")
                return "timeout"
            if kind == "image":
                self.triggers.event.clear()
                if abort() or self.triggers.has_command():
                    continue
                self.triggers.event.wait(min(0.5, end - now))
            else:
                ev = self.mpv.get_event(0.25)
                if ev and ev.get("event") == "end-file":
                    return "done" if ev.get("reason") == "eof" else "error"

    def show_trigger(self, trig):
        pin, name = trig["pin"], trig["file"]
        path, kind = MEDIA_DIR / name, media_type(name)
        hold = trig["mode"] == "hold"
        self.card_key = None
        if not path.is_file() or not self.mpv.load(path, loop="inf" if hold and kind == "video" else "no", mute=False):
            self.triggers.consume(pin)
            return
        log.info("trigger GPIO %d -> %s (%s)", pin, name, trig["mode"])
        if hold:
            def abort():
                cur = self.triggers.current()
                return cur is None or cur["pin"] != pin
            self.wait_media(kind, None, abort, loop=True, nav=False)
        else:
            def abort():
                cur = self.triggers.current()
                return cur is not None and cur["pin"] != pin
            self.wait_media(kind, trig["duration"], abort, nav=False)
            self.triggers.consume(pin)
        self.triggers.clear_commands()

    def run_triggers(self):
        handled = False
        while not self.stopping.is_set() and not POWERING_OFF.is_set() and self.mpv.alive():
            trig = self.triggers.current()
            if not trig:
                break
            handled = True
            self.show_trigger(trig)
        return handled

    def idle_wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self.stopping.is_set() and not POWERING_OFF.is_set():
            beat()
            if self.run_triggers():
                return
            cmd = self.triggers.pop_command()
            if cmd and cmd["action"] == "playlist":
                self.switch_playlist(cmd["playlist"])
                return
            self.triggers.event.clear()
            if self.triggers.current() or self.triggers.has_command():
                continue
            self.triggers.event.wait(0.5)

    def play_item(self, item, s):
        if item["kind"] == "text":
            try:
                path = render_text_slide(item, self.mpv.plan["target"], s["settings"]["rotate"])
            except Exception as e:
                log.warning("cannot render text slide: %s", e)
                return "error"
            kind = "image"
        else:
            path, kind = MEDIA_DIR / item["file"], media_type(item["file"])
        if not Path(path).is_file():
            return "error"
        loops = item.get("loop", 1) if kind == "video" else 1
        paused_video = self.paused and kind == "video"
        if not self.mpv.load(path, loop=str(loops - 1) if loops > 1 else "no",
                             mute=bool(item.get("mute")) and kind == "video", paused=paused_video):
            return "error"
        self.card_key = None
        interrupted = lambda: self.triggers.current() is not None
        if kind == "image":
            return self.wait_media("image", item.get("duration") or s["settings"]["image_duration"], interrupted)
        return self.wait_media("video", None, interrupted, loops=loops)

    # -- main loop ---------------------------------------------------------
    def run(self):
        queue_, idx, fails, name = [], 0, 0, ""
        while not self.stopping.is_set():
            beat()
            if POWERING_OFF.is_set():
                self.stopping.wait(1)
                continue
            if not self.mpv.alive():
                if not self.mpv.start():
                    delay = min(30, 2 * max(1, self.mpv.fail_count))
                    log.warning("display not ready, retrying in %ds", delay)
                    for _ in range(delay):
                        beat()
                        if self.stopping.wait(1):
                            break
                    continue
                self.card_key = None
            s = self.cfg.snapshot()
            self.triggers.configure(s["triggers"])
            if not queue_:
                queue_, name = self.build_queue(s)
                idx, fails = 0, 0
            if not queue_:
                pin = s["settings"]["edit_pin"]
                self.show_card(("empty", self.active_id), "No media to play", [
                    f"The playlist '{name}' has nothing to show yet.",
                    "Connect GPIO %d (pin %d) to a GND pin," % (pin, PHYS.get(pin, 0)),
                    "reboot, then open the web page shown on screen."])
                self.idle_wait(5)
                continue
            if idx >= len(queue_):
                idx = 0
                if s["settings"]["shuffle"]:
                    queue_, name = self.build_queue(s)
                    if not queue_:
                        continue
            if idx < 0:
                idx = len(queue_) - 1
            self.run_triggers()
            res = self.play_item(queue_[idx], s)
            if res == "abort":
                continue                    # a trigger fired: show it, then replay this item
            if res == "switch":
                queue_ = []
                continue
            if res == "prev":
                idx, fails = idx - 1, 0
                continue
            if res == "next":
                idx, fails = idx + 1, 0
                continue
            fails = fails + 1 if res == "error" else 0
            idx += 1
            if fails >= len(queue_) and self.mpv.alive() and not self.stopping.is_set():
                self.show_card("broken", "Cannot play the media", [
                    "Every item failed to load. Check the files in the web UI",
                    "(videos should be H.264, 1080p or lower, 30 fps)."])
                self.idle_wait(10)
                fails = 0
        self.triggers.close()
        self.mpv.stop()


# --------------------------------------------------------------------------
# EDIT mode (web UI)
# --------------------------------------------------------------------------
class EditDisplay:
    """Keeps an info card (with the web address) on screen and handles previews."""

    def __init__(self, cfg, wifi=None):
        self.cfg = cfg
        self.wifi = wifi
        self.mpv = MPV(cfg)
        self.lock = threading.RLock()
        self.stop_evt = threading.Event()
        self.last_key = None
        self.preview_until = 0
        self.timer = None

    def card_content(self):
        port = self.cfg.setting("web_port")
        suffix = "" if port == 80 else f":{port}"
        w = self.wifi.state() if self.wifi else None
        if w and w["hotspot"]:
            hip = w["ip"] or "10.42.0.1"
            return (("hotspot", w["hotspot_ssid"], w["hotspot_password"], hip), "EDIT MODE - Wi-Fi setup", [
                "No Wi-Fi network was found, so this device made its own.",
                "",
                f"1. On your phone, join Wi-Fi:  {w['hotspot_ssid']}",
                f"    password:  {w['hotspot_password']}",
                f"2. Then open  http://{hip}{suffix}/wifi",
                "    and enter your Wi-Fi name and password.",
                "",
                f"(Or just upload media at http://{hip}{suffix})"])
        ip, host = local_ip(), socket.gethostname()
        return (("edit", ip, host, suffix), "EDIT MODE", [
            "Open this address in a browser on the same network:",
            f"http://{ip}{suffix}" if ip else "Waiting for network...",
            f"or  http://{host}.local{suffix}",
            "",
            "When finished: remove the jumper and press 'Start playback'",
            "in the web page (or just reboot)."])

    def refresh_card(self, force=False):
        with self.lock:
            if not self.mpv.alive() or POWERING_OFF.is_set():
                return
            key, title, lines = self.card_content()
            if key == self.last_key and not force:
                return
            card = RUN_DIR / "card.png"
            if make_card(card, self.mpv.plan["target"], title, lines) and self.mpv.load(card):
                self.last_key = key

    def loop(self):
        while not self.stop_evt.is_set():
            try:
                if not POWERING_OFF.is_set():
                    if not self.mpv.alive():
                        self.last_key = None
                        if not self.mpv.start():
                            self.stop_evt.wait(min(30, 2 * max(1, self.mpv.fail_count)))
                            continue
                    if time.monotonic() >= self.preview_until:
                        self.refresh_card()
            except Exception:
                log.exception("edit display loop")
            self.stop_evt.wait(5)
        self.mpv.stop()

    def preview_path(self, path, kind, seconds=20):
        with self.lock:
            if not self.mpv.alive():
                raise RuntimeError("the screen is not ready (is a monitor connected?)")
            if not self.mpv.load(path, loop="inf" if kind == "video" else "no", mute=False):
                raise RuntimeError("could not play this file")
            self.preview_until = time.monotonic() + seconds
            if self.timer:
                self.timer.cancel()
            self.timer = threading.Timer(seconds, self.end_preview)
            self.timer.daemon = True
            self.timer.start()

    def end_preview(self):
        self.preview_until = 0
        self.refresh_card(force=True)


def create_app(cfg, meta, display, wifi):
    from flask import Flask, Response, jsonify, request, send_from_directory

    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 ** 3
    detect_lock = threading.Lock()

    @app.before_request
    def _auth():
        pw = cfg.setting("web_password")
        if not pw:
            return None
        a = request.authorization
        if a and hmac.compare_digest((a.password or "").encode(), pw.encode()):
            return None
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="PiSignage"'})

    @app.errorhandler(ValueError)
    def _bad(e):
        return jsonify(error=str(e)), 400

    @app.errorhandler(413)
    def _big(e):
        return jsonify(error="file too large"), 413

    @app.get("/")
    def index():
        return send_from_directory(WEB_DIR, "index.html", max_age=0)

    @app.get("/wifi")
    def wifi_page():
        return send_from_directory(WEB_DIR, "wifi.html", max_age=0)

    @app.get("/media/<path:name>")
    def media(name):
        return send_from_directory(MEDIA_DIR, valid_media_name(name))

    @app.get("/api/state")
    def state():
        cfg.sync_media()
        s = cfg.snapshot()
        files = []
        for m in list_media():
            info = meta.get(m["name"]) if m["type"] == "video" else None
            files.append({**m, "info": info, "warnings": video_warnings(info)})
        settings = {k: v for k, v in s["settings"].items() if k not in ("web_password", "extra_mpv_args")}
        settings["web_password_set"] = bool(s["settings"]["web_password"])
        plan = plan_resolution(s["settings"])
        return jsonify(settings=settings, playlists=s["playlists"], active=s["active_playlist"],
                       triggers=s["triggers"], files=files, pins=ALLOWED_PINS, phys=PHYS,
                       system=system_info(), wifi=wifi.state(),
                       display={"label": plan["label"], "target": plan["target"],
                                "connected": plan["detected"]["connected"],
                                "detected": [plan["detected"]["width"], plan["detected"]["height"]]})

    @app.post("/api/settings")
    def save_settings():
        cfg.set_settings(request.get_json(force=True) or {})
        return jsonify(ok=True)

    @app.post("/api/playlists")
    def save_playlists():
        body = request.get_json(force=True) or {}
        cfg.set_playlists(body.get("playlists"), body.get("active"))
        return jsonify(ok=True)

    @app.post("/api/triggers")
    def save_triggers():
        cfg.set_triggers((request.get_json(force=True) or {}).get("triggers", []))
        return jsonify(ok=True)

    @app.post("/api/upload")
    def upload():
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify(error="no file received"), 400
        name = safe_name(f.filename)
        kind = media_type(name)
        if kind is None:
            return jsonify(error="unsupported type - use jpg, png, webp, bmp, mp4, m4v, mov, mkv, avi or webm"), 400
        MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        need = (request.content_length or 0) + 100 * 1024 ** 2
        if shutil.disk_usage(MEDIA_DIR).free < need:
            return jsonify(error="not enough free space on the SD card"), 507
        tmp = MEDIA_DIR / f".upload-{uuid.uuid4().hex}.part"
        try:
            f.save(tmp)
            name = unique_name(name)
            dst = MEDIA_DIR / name
            if kind == "image" and cfg.setting("optimize_images"):
                plan = plan_resolution(cfg.snapshot()["settings"])
                process_image(tmp, dst, plan["target"], cfg.setting("rotate"))
            else:
                os.replace(tmp, dst)
        finally:
            if tmp.exists():
                tmp.unlink()
        cfg.add_to_playlist(name, request.form.get("playlist"))
        if kind == "video":
            meta.get(name)
        return jsonify(ok=True, name=name)

    @app.delete("/api/media/<path:name>")
    def delete_media(name):
        name = valid_media_name(name)
        p = MEDIA_DIR / name
        if p.is_file():
            p.unlink()
        cfg.remove_file(name)
        return jsonify(ok=True)

    @app.post("/api/media/delete")
    def delete_many():
        """Bulk delete: {"names": [...]} or {"all": true}. Text slides are not files and are left alone."""
        body = request.get_json(force=True) or {}
        if body.get("all"):
            names = [m["name"] for m in list_media()]
        else:
            names = [valid_media_name(n) for n in (body.get("names") or [])]
        deleted = 0
        for n in names:
            try:
                p = MEDIA_DIR / n
                if p.is_file():
                    p.unlink()
                    deleted += 1
            except OSError as e:
                log.warning("could not delete %s: %s", n, e)
        cfg.remove_files(names)
        return jsonify(ok=True, deleted=deleted)

    @app.post("/api/preview")
    def preview():
        body = request.get_json(force=True) or {}
        try:
            if body.get("slide") is not None:
                item = clean_item({**body["slide"], "kind": "text"})
                path = render_text_slide(item, display.mpv.plan["target"], cfg.setting("rotate"))
                display.preview_path(path, "image")
            else:
                name = valid_media_name(body.get("file"))
                display.preview_path(MEDIA_DIR / name, media_type(name))
        except RuntimeError as e:
            return jsonify(error=str(e)), 409
        return jsonify(ok=True)

    @app.post("/api/preview/stop")
    def preview_stop():
        display.end_preview()
        return jsonify(ok=True)

    @app.get("/api/wifi")
    def wifi_info():
        if request.args.get("scan"):
            wifi.scan()
        return jsonify(wifi.state())

    @app.post("/api/wifi/connect")
    def wifi_connect():
        body = request.get_json(force=True) or {}
        wifi.connect(body.get("ssid"), body.get("password"))
        return jsonify(ok=True, message="Connecting... If it works, this Wi-Fi network disappears: "
                       "reconnect your phone to your normal Wi-Fi and open the address shown on the Pi's screen.")

    @app.post("/api/detect_pin")
    def detect_pin():
        """Wait up to 15 s for any allowed pin to be grounded and report which one."""
        try:
            from gpiozero import Button
        except Exception:
            return jsonify(error="GPIO library not available"), 501
        if not detect_lock.acquire(blocking=False):
            return jsonify(error="already listening"), 409
        devs = []
        try:
            for p in ALLOWED_PINS:
                try:
                    devs.append((p, Button(p, pull_up=True)))
                except Exception:
                    pass
            end = time.monotonic() + 15
            while time.monotonic() < end:
                for p, d in devs:
                    if d.is_pressed:
                        time.sleep(0.06)
                        if d.is_pressed:
                            return jsonify(pin=p)
                time.sleep(0.03)
            return jsonify(pin=None)
        finally:
            for _, d in devs:
                try:
                    d.close()
                except Exception:
                    pass
            detect_lock.release()

    @app.post("/api/system")
    def system():
        action = (request.get_json(force=True) or {}).get("action")
        if action == "start-playback":
            if edit_pin_grounded(cfg.setting("edit_pin")):
                return jsonify(error="The edit jumper is still connected. Remove it first, then press the button again."), 409
            cmd = ["systemctl", "restart", "pisignage.service"]
        elif action == "reboot":
            cmd = ["systemctl", "reboot"]
        elif action == "shutdown":
            cmd = ["systemctl", "poweroff"]
        else:
            return jsonify(error="unknown action"), 400
        threading.Timer(0.8, lambda: subprocess.Popen(cmd)).start()
        return jsonify(ok=True)

    return app


def _heartbeat_loop(stop):
    while not stop.is_set():
        sd_notify("WATCHDOG=1")
        stop.wait(5)


def run_edit(cfg, stop):
    from werkzeug.serving import make_server
    for junk in MEDIA_DIR.glob(".upload-*.part"):
        try:
            junk.unlink()
        except OSError:
            pass
    cfg.sync_media()
    wifi = WifiManager(cfg)
    display = EditDisplay(cfg, wifi)
    power = PowerButton(lambda: display.mpv)
    power.start(cfg.snapshot()["settings"])
    threading.Thread(target=_heartbeat_loop, args=(stop,), daemon=True).start()
    threading.Thread(target=display.loop, daemon=True).start()
    threading.Thread(target=wifi.loop, daemon=True).start()
    app = create_app(cfg, MetaCache(), display, wifi)
    port = cfg.setting("web_port")
    try:
        server = make_server("0.0.0.0", port, app, threaded=True)
    except OSError as e:
        log.warning("cannot bind port %s (%s) - using 8080", port, e)
        server = make_server("0.0.0.0", 8080, app, threaded=True)
    log.info("web UI on port %d", server.server_port)
    threading.Thread(target=lambda: (stop.wait(), server.shutdown()), daemon=True).start()
    try:
        server.serve_forever()
    finally:
        power.stop()
        wifi.shutdown()
        display.stop_evt.set()
        time.sleep(0.5)
        display.mpv.stop()


def run_play(cfg, stop):
    delete_hotspot_profile()        # never leave the setup hotspot behind
    player = Player(cfg)
    power = PowerButton(lambda: player.mpv)
    power.start(cfg.snapshot()["settings"])
    threading.Thread(target=lambda: (stop.wait(), player.shutdown()), daemon=True).start()
    try:
        player.run()
    finally:
        power.stop()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mode", choices=("auto", "play", "edit"), default="auto",
                    help="auto = decide from the edit pin (default)")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(levelname)s %(message)s")
    for d in (DATA_DIR, MEDIA_DIR, RUN_DIR):
        d.mkdir(parents=True, exist_ok=True)
    cfg = Config()
    mode = args.mode
    if mode == "auto":
        mode = "edit" if edit_pin_grounded(cfg.setting("edit_pin")) else "play"
    log.info("starting in %s mode", mode.upper())
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    (run_edit if mode == "edit" else run_play)(cfg, stop)


if __name__ == "__main__":
    sys.exit(main())
