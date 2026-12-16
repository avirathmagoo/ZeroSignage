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
import hmac
import itertools
import json
import logging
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
}
WEB_READONLY = {"extra_mpv_args"}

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


def clean_item(d):
    dur = d.get("duration")
    return {
        "id": str(d.get("id") or uuid.uuid4().hex[:8]),
        "file": valid_media_name(d.get("file")),
        "duration": None if dur in (None, "") else _int(dur, 1, 86400, "duration"),
        "enabled": _bool(d.get("enabled", True)),
    }


def clean_trigger(d, edit_pin):
    pin = _choice(_int(d.get("pin"), 0, 99, "pin"), ALLOWED_PINS, "pin")
    if pin == edit_pin:
        _fail(f"GPIO {pin} is the edit-mode pin and cannot be a trigger")
    return {
        "id": str(d.get("id") or uuid.uuid4().hex[:8]),
        "pin": pin,
        "file": valid_media_name(d.get("file")),
        "mode": _choice(d.get("mode", "hold"), ("hold", "timed"), "mode"),
        "duration": _int(d.get("duration", 10), 1, 86400, "duration"),
        "enabled": _bool(d.get("enabled", True)),
        "label": str(d.get("label", ""))[:40],
    }


def clean_triggers(lst, edit_pin, lenient=False):
    out, seen = [], set()
    for d in lst or []:
        try:
            t = clean_trigger(d, edit_pin)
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
        self.data = self._load()

    def _load(self):
        raw = {}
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
        playlist = []
        for d in raw.get("playlist", []):
            try:
                playlist.append(clean_item(d))
            except ValueError:
                log.warning("dropping invalid playlist entry %r", d)
        triggers = clean_triggers(raw.get("triggers"), settings["edit_pin"], lenient=True)
        return {"settings": settings, "playlist": playlist, "triggers": triggers}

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

    def set_settings(self, d):
        with self.lock:
            new = clean_settings(d, self.data["settings"], from_web=True)
            triggers = clean_triggers(self.data["triggers"], new["edit_pin"])
            self.data["settings"], self.data["triggers"] = new, triggers
            self._save()

    def set_playlist(self, items):
        with self.lock:
            out = []
            for d in items:
                it = clean_item(d)
                if not (MEDIA_DIR / it["file"]).is_file():
                    _fail(f"file not found: {it['file']}")
                out.append(it)
            self.data["playlist"] = out
            self._save()

    def set_triggers(self, items):
        with self.lock:
            out = clean_triggers(items, self.data["settings"]["edit_pin"])
            for t in out:
                if not (MEDIA_DIR / t["file"]).is_file():
                    _fail(f"file not found: {t['file']}")
            self.data["triggers"] = out
            self._save()

    def add_to_playlist(self, name):
        with self.lock:
            self.data["playlist"].append(clean_item({"file": name}))
            self._save()

    def remove_file(self, name):
        with self.lock:
            self.data["playlist"] = [i for i in self.data["playlist"] if i["file"] != name]
            self.data["triggers"] = [t for t in self.data["triggers"] if t["file"] != name]
            self._save()

    def sync_media(self):
        """Edit mode only: drop entries whose file vanished, append unlisted files."""
        with self.lock:
            if not MEDIA_DIR.is_dir():
                return
            files = [m["name"] for m in list_media()]
            names = set(files)
            pl = [i for i in self.data["playlist"] if i["file"] in names]
            listed = {i["file"] for i in pl}
            pl += [clean_item({"file": n}) for n in files if n not in listed]
            tr = [t for t in self.data["triggers"] if t["file"] in names]
            if pl != self.data["playlist"] or tr != self.data["triggers"]:
                self.data["playlist"], self.data["triggers"] = pl, tr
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
        d.text((m + w // 25, y), ln, font=fl, fill="#94a3b8" if not ln.startswith("http") else "#38bdf8")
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
# mpv wrapper (JSON IPC)
# --------------------------------------------------------------------------
def build_mpv_args(s, plan, sock, level=0):
    """level 0 = configured, 1 = no forced drm-mode, 2 = software fallback (vo=drm, no hwdec)."""
    vo = s["vo"] if level < 2 else "drm"
    hw = s["hwdec"] if level < 2 else "no"
    a = ["mpv", "--idle=yes", "--force-window=yes", "--fs", "--no-terminal", "--no-osc",
         "--osd-level=0", "--no-input-default-bindings", "--input-vo-keyboard=no",
         f"--input-ipc-server={sock}", "--image-display-duration=inf", "--loop-file=no",
         "--keep-open=no", "--audio-display=no", "--msg-level=all=warn", "--profile=fast",
         "--demuxer-max-bytes=24MiB", "--demuxer-max-back-bytes=4MiB",
         f"--vo={vo}", f"--hwdec={hw}", f"--background={s['background']}"]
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

    def load(self, path, loop=False, timeout=25):
        """Load a file, replacing whatever is showing. True once it is on screen."""
        while not self.events.empty():
            self.events.get_nowait()
        try:
            self.cmd("set_property", "loop-file", "inf" if loop else "no")
            self.cmd("loadfile", str(path), "replace")
        except Exception as e:
            log.warning("loadfile failed: %s", e)
            return False
        started = False
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ev = self.get_event(0.25)
            if ev is None:
                if not self.alive():
                    return False
                continue
            name = ev.get("event")
            if name == "start-file":
                started = True
            elif name == "file-loaded":
                return True
            elif name == "end-file" and started:
                log.warning("cannot play %s (%s)", Path(path).name, ev.get("reason"))
                return False
        log.warning("timed out loading %s", Path(path).name)
        return False


# --------------------------------------------------------------------------
# GPIO triggers
# --------------------------------------------------------------------------
class TriggerManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.buttons = {}
        self.by_pin = {}
        self.active = []        # pins currently grounded, oldest first
        self.consumed = set()   # timed triggers already shown for this press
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
                if b.is_pressed:
                    self._pressed(pin)
                log.info("trigger armed on GPIO %d", pin)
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

    def _pressed(self, pin):
        with self.lock:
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
        """Newest grounded trigger that still wants to be shown."""
        with self.lock:
            for pin in reversed(self.active):
                if pin not in self.consumed and pin in self.by_pin:
                    return dict(self.by_pin[pin])
        return None

    def consume(self, pin):
        with self.lock:
            if pin in self.active:
                self.consumed.add(pin)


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

    def wait_media(self, kind, seconds, abort, loop=False):
        """Wait until the current media is finished. Returns done/abort/stop/dead/timeout/error."""
        if kind == "image":
            end = time.monotonic() + (seconds if seconds else float("inf"))
            while True:
                if self.stopping.is_set():
                    return "stop"
                if not self.mpv.alive():
                    return "dead"
                if abort():
                    return "abort"
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return "done"
                self.triggers.event.clear()
                if abort():
                    return "abort"
                self.triggers.event.wait(min(0.5, remaining))
        dur = self.mpv.get_prop("duration")
        limit = float("inf") if loop else (dur + 30 if isinstance(dur, (int, float)) and dur > 0 else 6 * 3600)
        end = time.monotonic() + limit
        while True:
            if self.stopping.is_set():
                return "stop"
            if not self.mpv.alive():
                return "dead"
            if abort():
                return "abort"
            ev = self.mpv.get_event(0.25)
            if ev and ev.get("event") == "end-file":
                return "done" if ev.get("reason") == "eof" else "error"
            if time.monotonic() > end:
                log.warning("video did not finish in time - skipping")
                return "timeout"

    def show_trigger(self, trig):
        pin, name = trig["pin"], trig["file"]
        path, kind = MEDIA_DIR / name, media_type(name)
        hold = trig["mode"] == "hold"
        self.card_key = None
        if not path.is_file() or not self.mpv.load(path, loop=hold and kind == "video"):
            self.triggers.consume(pin)
            return
        log.info("trigger GPIO %d -> %s (%s)", pin, name, trig["mode"])
        if hold:
            def abort():
                cur = self.triggers.current()
                return cur is None or cur["pin"] != pin
            self.wait_media(kind, None, abort, loop=True)
        else:
            def abort():
                cur = self.triggers.current()
                return cur is not None and cur["pin"] != pin
            self.wait_media(kind, trig["duration"], abort)
            self.triggers.consume(pin)

    def run_triggers(self):
        handled = False
        while not self.stopping.is_set() and self.mpv.alive():
            trig = self.triggers.current()
            if not trig:
                break
            handled = True
            self.show_trigger(trig)
        return handled

    def idle_wait(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self.stopping.is_set():
            if self.run_triggers():
                return
            self.triggers.event.clear()
            if self.triggers.current():
                continue
            self.triggers.event.wait(0.5)

    def play_item(self, item, settings):
        name = item["file"]
        path = MEDIA_DIR / name
        if not path.is_file() or not self.mpv.load(path):
            return "error"
        self.card_key = None
        has_trigger = lambda: self.triggers.current() is not None
        if media_type(name) == "image":
            return self.wait_media("image", item.get("duration") or settings["image_duration"], has_trigger)
        return self.wait_media("video", None, has_trigger)

    # -- main loop ---------------------------------------------------------
    def run(self):
        while not self.stopping.is_set():
            if not self.mpv.alive():
                if not self.mpv.start():
                    delay = min(30, 2 * max(1, self.mpv.fail_count))
                    log.warning("display not ready, retrying in %ds", delay)
                    self.stopping.wait(delay)
                    continue
                self.card_key = None
            s = self.cfg.snapshot()
            self.triggers.configure(s["triggers"])
            items = [i for i in s["playlist"] if i["enabled"] and (MEDIA_DIR / i["file"]).is_file()]
            if s["settings"]["shuffle"]:
                random.shuffle(items)
            if not items:
                pin = s["settings"]["edit_pin"]
                self.show_card("empty", "No media to play", [
                    "Connect GPIO %d (pin %d) to a GND pin," % (pin, PHYS.get(pin, 0)),
                    "reboot, then open the web page shown on screen",
                    "to upload images and videos."])
                self.idle_wait(5)
                continue
            i, failures = 0, 0
            while i < len(items) and not self.stopping.is_set() and self.mpv.alive():
                self.run_triggers()
                res = self.play_item(items[i], s["settings"])
                if res == "abort":
                    continue            # a trigger fired: show it, then replay this item
                if res == "error":
                    failures += 1
                i += 1
            if items and failures == len(items) and self.mpv.alive():
                self.show_card("broken", "Cannot play the media", [
                    "Every item failed to load. Check the files in the web UI",
                    "(videos should be H.264, 1080p or lower, 30 fps)."])
                self.idle_wait(10)
        self.triggers.close()
        self.mpv.stop()


# --------------------------------------------------------------------------
# EDIT mode (web UI)
# --------------------------------------------------------------------------
class EditDisplay:
    """Keeps an info card (with the web address) on screen and handles previews."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.mpv = MPV(cfg)
        self.lock = threading.RLock()
        self.stop_evt = threading.Event()
        self.last_key = None
        self.preview_until = 0
        self.timer = None

    def refresh_card(self, force=False):
        with self.lock:
            if not self.mpv.alive():
                return
            ip, host = local_ip(), socket.gethostname()
            port = self.cfg.setting("web_port")
            suffix = "" if port == 80 else f":{port}"
            key = (ip, host, suffix)
            if key == self.last_key and not force:
                return
            lines = ["Open this address in a browser on the same network:"]
            lines.append(f"http://{ip}{suffix}" if ip else "Waiting for network...")
            lines.append(f"or  http://{host}.local{suffix}")
            lines += ["", "When finished: remove the jumper and press 'Start playback'", "in the web page (or just reboot)."]
            card = RUN_DIR / "card.png"
            if make_card(card, self.mpv.plan["target"], "EDIT MODE", lines) and self.mpv.load(card):
                self.last_key = key

    def loop(self):
        while not self.stop_evt.is_set():
            try:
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

    def preview(self, name, seconds=20):
        path, kind = MEDIA_DIR / name, media_type(name)
        with self.lock:
            if not self.mpv.alive():
                raise RuntimeError("the screen is not ready (is a monitor connected?)")
            if not self.mpv.load(path, loop=(kind == "video")):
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


def create_app(cfg, meta, display):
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
        return jsonify(settings=settings, playlist=s["playlist"], triggers=s["triggers"], files=files,
                       pins=ALLOWED_PINS, phys=PHYS, system=system_info(),
                       display={"label": plan["label"], "target": plan["target"],
                                "connected": plan["detected"]["connected"],
                                "detected": [plan["detected"]["width"], plan["detected"]["height"]]})

    @app.post("/api/settings")
    def save_settings():
        cfg.set_settings(request.get_json(force=True) or {})
        return jsonify(ok=True)

    @app.post("/api/playlist")
    def save_playlist():
        cfg.set_playlist((request.get_json(force=True) or {}).get("items", []))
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
        cfg.add_to_playlist(name)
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

    @app.post("/api/preview")
    def preview():
        body = request.get_json(force=True) or {}
        try:
            display.preview(valid_media_name(body.get("file")))
        except RuntimeError as e:
            return jsonify(error=str(e)), 409
        return jsonify(ok=True)

    @app.post("/api/preview/stop")
    def preview_stop():
        display.end_preview()
        return jsonify(ok=True)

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


def run_edit(cfg, stop):
    from werkzeug.serving import make_server
    cfg.sync_media()
    display = EditDisplay(cfg)
    threading.Thread(target=display.loop, daemon=True).start()
    app = create_app(cfg, MetaCache(), display)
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
        display.stop_evt.set()
        time.sleep(0.5)
        display.mpv.stop()


def run_play(cfg, stop):
    player = Player(cfg)
    threading.Thread(target=lambda: (stop.wait(), player.shutdown()), daemon=True).start()
    player.run()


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
