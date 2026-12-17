#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DARIAN MUSIC (نسخه‌ی کروم) - فقط همین فایل را در Pydroid 3 اجرا کنید.

یک سرور محلی کوچک روی گوشی بالا می‌آورد و پخش‌کننده را مستقیم در کروم باز می‌کند.
فقط به کتابخانه‌های داخلی پایتون نیاز دارد (mutagen اختیاری است و خودکار نصب می‌شود).
فایل‌های موسیقی هرگز تغییر یا حذف نمی‌شوند.
"""
import hashlib
import json
import mimetypes
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

PORT = int(os.environ.get("DARIAN_PORT", "8765"))
HOST = "127.0.0.1"
NOISE_DIRS = {"Android", "Ringtones", "Notifications", "Alarms", "Recordings", "WhatsApp", "Voice Recorder",
              "Call", "Sounds", "media_sounds", "Telegram Audio Messages", "Voice Notes"}
EXTS = {".mp3", ".wav", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".wma", ".weba"}
MIMES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg",
         ".oga": "audio/ogg", ".opus": "audio/ogg", ".m4a": "audio/mp4", ".mp4": "audio/mp4",
         ".aac": "audio/aac", ".weba": "audio/webm", ".wma": "audio/x-ms-wma"}
HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else os.getcwd()
IS_ANDROID = "ANDROID_ROOT" in os.environ or os.path.exists("/system/build.prop")
STORAGE = "/storage/emulated/0"


def data_dir():
    cands = ([os.path.join(STORAGE, "DarianMusicWeb")] if os.path.isdir(STORAGE) else []) + \
            [os.path.join(os.path.expanduser("~"), ".darian-music-web"), os.path.join(HERE, "darian_data")]
    if os.environ.get("DARIAN_HOME"):
        cands.insert(0, os.environ["DARIAN_HOME"])
    for c in cands:
        try:
            os.makedirs(c, exist_ok=True)
            t = os.path.join(c, ".w")
            open(t, "w").close()
            os.remove(t)
            return c
        except OSError:
            continue
    return HERE


DATA = data_dir()
CONFIG = os.path.join(DATA, "config.json")
STATE_FILE = os.path.join(DATA, "state.json")
COVERS = os.path.join(DATA, "covers")
SLOCK = threading.Lock()


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_state():
    tmp = STATE_FILE + ".tmp"
    with SLOCK:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)


STATE = load_state()

# ---------------------------------------------------------------- mutagen
try:
    import mutagen
except Exception:
    mutagen = None


def try_install_mutagen():
    global mutagen
    if mutagen:
        return
    print("[نصب] mutagen (برای خواندن نام و جلد آهنگ‌ها) ...")
    try:
        r = subprocess.run([sys.executable, "-m", "pip", "install", "mutagen"], capture_output=True, text=True)
        if r.returncode == 0:
            import importlib
            importlib.invalidate_caches()
            import mutagen as m
            mutagen = m
            print("    نصب شد.")
        else:
            print("    نصب نشد؛ از نام فایل استفاده می‌شود.")
    except Exception as exc:
        print(f"    نصب نشد ({exc}); از نام فایل استفاده می‌شود.")


# ---------------------------------------------------------------- config
def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
            if isinstance(cfg.get("folders"), list):
                if "all" not in cfg:
                    cfg["all"] = True
                return cfg
    except Exception:
        pass
    return {"folders": [], "all": True}


def save_config(cfg):
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    os.replace(tmp, CONFIG)


# ---------------------------------------------------------------- library
class Library:
    def __init__(self):
        self.lock = threading.Lock()
        self.tracks = []          # list of dicts for the client
        self.paths = {}           # id -> path
        self.scanning = False
        self.scanned = 0
        self.error = ""
        self.cfg = load_config()

    @staticmethod
    def tid(path):
        return hashlib.sha1(path.encode("utf-8", "surrogateescape")).hexdigest()[:12]

    def read_tags(self, path):
        base = os.path.splitext(os.path.basename(path))[0]
        title, artist, album, dur, track = base.replace("_", " ").strip(), "", "", 0, 0
        if " - " in title:
            a, t = title.split(" - ", 1)
            if a.strip() and t.strip():
                artist, title = a.strip(), t.strip()
        if mutagen:
            try:
                f = mutagen.File(path, easy=True)
                if f is not None:
                    if f.info is not None and getattr(f.info, "length", None):
                        dur = float(f.info.length)
                    tags = f.tags or {}

                    def first(k):
                        v = tags.get(k)
                        return str(v[0]).strip() if v else ""
                    title = first("title") or title
                    artist = first("artist") or first("albumartist") or artist
                    album = first("album") or album
                    tn = first("tracknumber").split("/")[0]
                    track = int(tn) if tn.isdigit() else 0
            except Exception:
                pass
        return {"title": title, "artist": artist or "نامشخص", "album": album or "نامشخص",
                "dur": round(dur, 1), "no": track}

    def scan(self):
        if self.scanning:
            return
        self.scanning = True
        self.scanned = 0

        def run():
            try:
                tracks, paths, seen = [], {}, set()
                self.error = ""
                roots = [(r, False) for r in self.cfg["folders"]]
                if self.cfg.get("all"):
                    whole = STORAGE if os.path.isdir(STORAGE) else os.path.expanduser("~")
                    try:
                        os.listdir(whole)
                    except OSError:
                        self.error = "دسترسی به حافظه‌ی گوشی داده نشده است"
                    roots.append((whole, True))
                for root, whole_scan in roots:
                    for dp, dn, fn in os.walk(root, followlinks=False):
                        dn[:] = sorted(d for d in dn if not d.startswith(".") and not (whole_scan and d in NOISE_DIRS))
                        for name in sorted(fn):
                            if os.path.splitext(name)[1].lower() not in EXTS or name.startswith("."):
                                continue
                            p = os.path.join(dp, name)
                            if p in seen:
                                continue
                            seen.add(p)
                            try:
                                size = os.path.getsize(p)
                            except OSError:
                                continue
                            if size < (300 * 1024 if whole_scan else 1024):
                                continue
                            t = self.read_tags(p)
                            t["id"] = self.tid(p)
                            t["ext"] = os.path.splitext(name)[1][1:].lower()
                            t["size"] = size
                            tracks.append(t)
                            paths[t["id"]] = p
                            self.scanned += 1
                with self.lock:
                    self.tracks, self.paths = tracks, paths
            finally:
                self.scanning = False
        threading.Thread(target=run, daemon=True).start()

    def path_of(self, tid):
        with self.lock:
            return self.paths.get(tid)

    def lyrics(self, tid):
        p = self.path_of(tid)
        if not p:
            return None
        stem = os.path.splitext(p)[0]
        for ext, kind in ((".lrc", "lrc"), (".txt", "txt")):
            lp = stem + ext
            if os.path.isfile(lp) and os.path.getsize(lp) < 512 * 1024:
                for enc in ("utf-8-sig", "utf-16", "cp1256", "latin-1"):
                    try:
                        with open(lp, encoding=enc) as f:
                            return {"type": kind, "text": f.read()}
                    except Exception:
                        continue
        if mutagen:
            try:
                f = mutagen.File(p)
                if f is not None and f.tags:
                    for k in f.tags.keys():
                        if str(k).startswith("USLT"):
                            return {"type": "txt", "text": str(f.tags[k].text)}
                    for k in ("\xa9lyr", "LYRICS", "lyrics", "UNSYNCEDLYRICS"):
                        v = f.tags.get(k)
                        if v:
                            return {"type": "txt", "text": str(v[0])}
            except Exception:
                pass
        return None

    def cover(self, tid):
        if re.fullmatch(r"[0-9a-f]{12}", tid or ""):
            op = os.path.join(COVERS, tid)
            if os.path.isfile(op):
                with open(op, "rb") as f:
                    data = f.read()
                mime = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
                return data, mime
        p = self.path_of(tid)
        if p and mutagen:
            try:
                f = mutagen.File(p)
                if f is not None:
                    if hasattr(f, "pictures") and f.pictures:
                        pic = f.pictures[0]
                        return pic.data, pic.mime or "image/jpeg"
                    tags = f.tags
                    if tags is not None:
                        for k in tags.keys():
                            if str(k).startswith("APIC"):
                                a = tags[k]
                                return a.data, a.mime or "image/jpeg"
                        covr = tags.get("covr")
                        if covr:
                            c = covr[0]
                            mime = "image/png" if getattr(c, "imageformat", 13) == 14 else "image/jpeg"
                            return bytes(c), mime
            except Exception:
                pass
        if p:
            d = os.path.dirname(p)
            for n in ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "album.jpg"):
                cp = os.path.join(d, n)
                if os.path.isfile(cp) and os.path.getsize(cp) < 8 * 1024 * 1024:
                    with open(cp, "rb") as f:
                        return f.read(), mimetypes.guess_type(cp)[0] or "image/jpeg"
        return None


LIB = Library()


def list_dir(path):
    path = os.path.abspath(path or STORAGE if os.path.isdir(STORAGE) else (path or os.path.expanduser("~")))
    out = {"path": path, "parent": os.path.dirname(path) if path != os.path.dirname(path) else None,
           "dirs": [], "audio": 0, "videos": []}
    try:
        with os.scandir(path) as it:
            for e in sorted(it, key=lambda x: x.name.lower()):
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        out["dirs"].append(e.name)
                    elif os.path.splitext(e.name)[1].lower() in VIDEO_EXTS:
                        out["videos"].append({"name": e.name, "size": e.stat().st_size})
                    elif os.path.splitext(e.name)[1].lower() in EXTS:
                        out["audio"] += 1
                except OSError:
                    pass
    except OSError as exc:
        out["error"] = str(exc)
    return out


# ---------------------------------------------------------------- video -> music
VIDEO_EXTS = {".mp4", ".m4v", ".mov", ".3gp", ".3g2", ".mkv", ".webm", ".avi", ".flv", ".ts",
              ".mpg", ".mpeg", ".wmv", ".ogv", ".m2ts", ".mts"}
MP4_EXTS = {".mp4", ".m4v", ".mov", ".3gp", ".3g2"}


class ConvertError(Exception):
    pass


def conv_dir():
    base = os.path.join(STORAGE, "Music") if os.path.isdir(STORAGE) else os.path.join(DATA, "converted")
    d = os.path.join(base, "DARIAN Converted") if os.path.isdir(STORAGE) else base
    os.makedirs(d, exist_ok=True)
    return d


def _u32(b, o):
    return struct.unpack_from(">I", b, o)[0]


def iter_boxes(buf, start=0, end=None):
    end = len(buf) if end is None else end
    pos = start
    while pos + 8 <= end:
        size = _u32(buf, pos)
        typ = bytes(buf[pos + 4:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            break
        yield typ, pos + hdr, pos + size, pos
        pos += size


def find_box(buf, path, start=0, end=None):
    for typ, ps, pe, _ in iter_boxes(buf, start, end):
        if typ == path[0]:
            if len(path) == 1:
                return ps, pe
            r = find_box(buf, path[1:], ps, pe)
            if r:
                return r
    return None


def _read_moov(f):
    f.seek(0, 2)
    total = f.tell()
    pos = 0
    while pos + 8 <= total:
        f.seek(pos)
        h = f.read(16)
        size = _u32(h, 0)
        typ = h[4:8]
        hdr = 8
        if size == 1 and len(h) >= 16:
            size = struct.unpack(">Q", h[8:16])[0]
            hdr = 16
        elif size == 0:
            size = total - pos
        if size < hdr:
            break
        if typ == b"moov":
            if size > 256 * 1024 * 1024:
                raise ConvertError("ساختار فایل ویدیو غیرعادی است")
            f.seek(pos + hdr)
            return f.read(size - hdr)
        pos += size
    return None


def _box(typ, payload):
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def _parse_audio(f):
    """Parse the first audio track of an MP4-like file."""
    moov = _read_moov(f)
    if not moov:
        raise ConvertError("ساختار MP4 پیدا نشد")
    mvhd, trak_range = None, None
    for typ, ps, pe, bs in iter_boxes(moov):
        if typ == b"mvhd":
            mvhd = bytes(moov[bs:pe])
        elif typ == b"trak" and trak_range is None:
            hd = find_box(moov, [b"mdia", b"hdlr"], ps, pe)
            if hd and bytes(moov[hd[0] + 8:hd[0] + 12]) == b"soun":
                trak_range = (bs, pe)
    if not mvhd or not trak_range:
        raise ConvertError("این ویدیو صدا ندارد")
    trak = bytearray(moov[trak_range[0]:trak_range[1]])
    stbl = find_box(trak, [b"trak", b"mdia", b"minf", b"stbl"])
    if not stbl:
        raise ConvertError("جدول نمونه‌های صدا پیدا نشد")
    boxes = {t: (ps, pe) for t, ps, pe, _ in iter_boxes(trak, stbl[0], stbl[1])}
    if b"stsd" in boxes:
        ps = boxes[b"stsd"][0]
        codec = bytes(trak[ps + 12:ps + 16])
        if codec not in (b"mp4a", b".mp3"):
            raise ConvertError("کدک صدا (%s) مستقیم قابل استخراج نیست" % codec.decode("latin-1"))
    if b"stsz" not in boxes or b"stsc" not in boxes or not (b"stco" in boxes or b"co64" in boxes):
        raise ConvertError("فایل قطعه‌قطعه (fragmented) است")
    ps = boxes[b"stsz"][0]
    ssize, count = _u32(trak, ps + 4), _u32(trak, ps + 8)
    sizes = [ssize] * count if ssize else list(struct.unpack_from(">%dI" % count, trak, ps + 12))
    ps = boxes[b"stsc"][0]
    n = _u32(trak, ps + 4)
    stsc = [struct.unpack_from(">III", trak, ps + 8 + 12 * i) for i in range(n)]
    is64 = b"co64" in boxes
    ps = boxes[b"co64" if is64 else b"stco"][0]
    nch = _u32(trak, ps + 4)
    co_pos = ps + 8
    esz = 8 if is64 else 4
    offs = list(struct.unpack_from(">%d%s" % (nch, "Q" if is64 else "I"), trak, co_pos))
    if not nch or not sizes:
        raise ConvertError("فایل قطعه‌قطعه (fragmented) است")
    chunks, si = [], 0
    for ci in range(nch):
        spc = 0
        for first, per, _ in stsc:
            if first <= ci + 1:
                spc = per
            else:
                break
        chunks.append((offs[ci], spc, sum(sizes[si:si + spc])))
        si += spc
    return {"moov": moov, "mvhd": mvhd, "trak": trak, "boxes": boxes, "sizes": sizes, "chunks": chunks,
            "is64": is64, "co_pos": co_pos, "esz": esz}


def _copy_ranges(f, out, ranges, total, progress):
    done = 0
    for off, sz in ranges:
        f.seek(off)
        left = sz
        while left > 0:
            b = f.read(min(1 << 20, left))
            if not b:
                raise ConvertError("فایل ناقص است")
            out.write(b)
            left -= len(b)
            done += len(b)
        if progress and total:
            progress(done / total)


FTYP = struct.pack(">I4s4sI", 28, b"ftyp", b"M4A ", 0) + b"M4A mp42isom"


def _hdr_fields(box, kind):
    """(timescale_pos, timescale_size, duration_pos, duration_size) for mvhd/mdhd/tkhd box bytes."""
    v = box[8]
    if kind == "tkhd":
        return (None, 0, 36, 8) if v == 1 else (None, 0, 28, 4)
    return (28, 4, 32, 8) if v == 1 else (20, 4, 24, 4)


def _get_ts(box, kind):
    p, sz, _, _ = _hdr_fields(box, kind)
    return struct.unpack_from(">I", box, p)[0]


def _set_dur(box, kind, dur):
    b = bytearray(box)
    _, _, p, sz = _hdr_fields(b, kind)
    struct.pack_into(">Q" if sz == 8 else ">I", b, p, min(dur, 2 ** 32 - 1) if sz == 4 else dur)
    return bytes(b)


def _expand_stts(trak, ps):
    n = _u32(trak, ps + 4)
    out = []
    for i in range(n):
        cnt, delta = struct.unpack_from(">II", trak, ps + 8 + 8 * i)
        out.extend([delta] * cnt)
    return out


def _build_trimmed(P, f, dst, start, end, progress):
    trak, sizes = P["trak"], P["sizes"]
    boxes = P["boxes"]
    if b"stts" not in boxes:
        raise ConvertError("جدول زمان‌بندی پیدا نشد")
    mdhd = find_box(trak, [b"trak", b"mdia", b"mdhd"])
    mdhd_box = bytes(trak[mdhd[0] - 8:mdhd[1]])
    ts = _get_ts(mdhd_box, "mdhd")
    deltas = _expand_stts(trak, boxes[b"stts"][0])
    n = len(sizes)
    if len(deltas) < n:
        deltas += [deltas[-1] if deltas else 1024] * (n - len(deltas))
    # absolute offset of every sample
    sample_off = []
    for off, spc, _ in P["chunks"]:
        pos = off
        for _k in range(spc):
            if len(sample_off) >= n:
                break
            sample_off.append(pos)
            pos += sizes[len(sample_off) - 1]
    t, sel = 0, []
    s_t = None if start is None else start * ts
    e_t = None if end is None else end * ts
    for i in range(n):
        if (s_t is None or t >= s_t) and (e_t is None or t < e_t):
            sel.append(i)
        t += deltas[i]
        if e_t is not None and t >= e_t and sel and sel[-1] != i:
            break
    if not sel:
        raise ConvertError("بازه‌ی انتخاب‌شده خالی است")
    sel_sizes = [sizes[i] for i in sel]
    sel_deltas = [deltas[i] for i in sel]
    total = sum(sel_sizes)
    ranges = []
    for i in sel:
        o, sz = sample_off[i], sizes[i]
        if ranges and ranges[-1][0] + ranges[-1][1] == o:
            ranges[-1][1] += sz
        else:
            ranges.append([o, sz])
    # new sample tables
    rle = []
    for d in sel_deltas:
        if rle and rle[-1][1] == d:
            rle[-1][0] += 1
        else:
            rle.append([1, d])
    dur_media = sum(sel_deltas)
    stts = _box(b"stts", struct.pack(">II", 0, len(rle)) + b"".join(struct.pack(">II", c, d) for c, d in rle))
    stsc = _box(b"stsc", struct.pack(">IIIII", 0, 1, 1, len(sel), 1))
    stsz = _box(b"stsz", struct.pack(">III", 0, 0, len(sel)) + struct.pack(">%dI" % len(sel), *sel_sizes))
    mvhd = P["mvhd"]
    mts = _get_ts(mvhd, "mvhd")
    dur_movie = dur_media * mts // ts

    def new_stbl(offset):
        stco = _box(b"stco", struct.pack(">III", 0, 1, offset))
        stsd = None
        for typ, cps, cpe, cbs in iter_boxes(trak, *find_box(trak, [b"trak", b"mdia", b"minf", b"stbl"])):
            if typ == b"stsd":
                stsd = bytes(trak[cbs:cpe])
        return _box(b"stbl", stsd + stts + stsc + stsz + stco)

    def rebuild_trak(offset):
        out = b""
        tp = find_box(trak, [b"trak"])
        for typ, cps, cpe, cbs in iter_boxes(trak, *tp):
            raw = bytes(trak[cbs:cpe])
            if typ == b"edts":
                continue
            if typ == b"tkhd":
                raw = _set_dur(raw, "tkhd", dur_movie)
            elif typ == b"mdia":
                mo = b""
                for t2, c2s, c2e, c2b in iter_boxes(trak, cps, cpe):
                    r2 = bytes(trak[c2b:c2e])
                    if t2 == b"mdhd":
                        r2 = _set_dur(r2, "mdhd", dur_media)
                    elif t2 == b"minf":
                        mi = b""
                        for t3, c3s, c3e, c3b in iter_boxes(trak, c2s, c2e):
                            r3 = bytes(trak[c3b:c3e])
                            if t3 == b"stbl":
                                r3 = new_stbl(offset)
                            mi += r3
                        r2 = _box(b"minf", mi)
                    mo += r2
                raw = _box(b"mdia", mo)
            out += raw
        return _box(b"trak", out)

    mvhd2 = _set_dur(mvhd, "mvhd", dur_movie)
    moov_len = 8 + len(mvhd2) + len(rebuild_trak(0))
    mdat_hdr = 8 if total + 8 < 2 ** 32 else 16
    data_start = len(FTYP) + moov_len + mdat_hdr
    moov = _box(b"moov", mvhd2 + rebuild_trak(data_start))
    tmp = dst + ".part"
    try:
        with open(tmp, "wb") as out:
            out.write(FTYP)
            out.write(moov)
            out.write(struct.pack(">I4s", total + 8, b"mdat") if mdat_hdr == 8
                      else struct.pack(">I4sQ", 1, b"mdat", total + 16))
            _copy_ranges(f, out, ranges, total, progress)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def mp4_extract_audio(src, dst, progress=None, start=None, end=None):
    """Copy the audio track of an MP4/MOV/3GP file into a new .m4a without re-encoding
    (optionally only the part between start and end seconds)."""
    with open(src, "rb") as f:
        P = _parse_audio(f)
        if start is not None or end is not None:
            return _build_trimmed(P, f, dst, start, end, progress)
        trak, chunks = P["trak"], P["chunks"]
        total = sum(c[2] for c in chunks)
        if total <= 0:
            raise ConvertError("صدایی پیدا نشد")
        moov_len = 8 + len(P["mvhd"]) + len(trak)
        mdat_hdr = 8 if total + 8 < 2 ** 32 else 16
        pos = len(FTYP) + moov_len + mdat_hdr
        for i, (_, _, sz) in enumerate(chunks):
            struct.pack_into(">Q" if P["is64"] else ">I", trak, P["co_pos"] + P["esz"] * i, pos)
            pos += sz
        tmp = dst + ".part"
        try:
            with open(tmp, "wb") as out:
                out.write(FTYP)
                out.write(struct.pack(">I4s", moov_len, b"moov") + P["mvhd"] + bytes(trak))
                out.write(struct.pack(">I4s", total + 8, b"mdat") if mdat_hdr == 8
                          else struct.pack(">I4sQ", 1, b"mdat", total + 16))
                _copy_ranges(f, out, [(o, sz) for o, _, sz in chunks], total, progress)
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


_ff = {"exe": None, "tried": False}


def find_ffmpeg():
    if _ff["exe"]:
        return _ff["exe"]

    def works(exe):
        try:
            return subprocess.run([exe, "-version"], capture_output=True, timeout=15).returncode == 0
        except Exception:
            return False
    cands = [shutil.which("ffmpeg")]
    try:
        import imageio_ffmpeg
        cands.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    for c in cands:
        if c and works(c):
            _ff["exe"] = c
            return c
    if not _ff["tried"]:
        _ff["tried"] = True
        print("[نصب] imageio-ffmpeg (برای تبدیل ویدیوهای غیر MP4) ...")
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "imageio-ffmpeg"],
                           capture_output=True, text=True, timeout=600)
            import importlib
            importlib.invalidate_caches()
            import imageio_ffmpeg
            c = imageio_ffmpeg.get_ffmpeg_exe()
            if works(c):
                _ff["exe"] = c
                return c
        except Exception as exc:
            print("    نصب نشد:", exc)
    return None


def ffmpeg_extract(src, dst_base, opts=None):
    opts = opts or {}
    fmt, kbps = opts.get("fmt", "auto"), int(opts.get("kbps") or 192)
    start, end = opts.get("start"), opts.get("end")
    exe = find_ffmpeg()
    if not exe:
        what = "تبدیل به MP3" if fmt == "mp3" else ("برش" if start is not None or end is not None
                                                  else "این قالب ویدیو")
        raise ConvertError("%s نیاز به ffmpeg دارد و روی این دستگاه در دسترس نیست" % what)
    probe = subprocess.run([exe, "-hide_banner", "-i", src], capture_output=True, text=True, errors="replace")
    m = re.search(r"Audio:\s*(\w+)", probe.stderr)
    if not m:
        raise ConvertError("این ویدیو صدا ندارد")
    codec = m.group(1).lower()
    plans = []
    if fmt == "mp3":
        plans.append((".mp3", ["-c:a", "libmp3lame", "-b:a", "%dk" % kbps]))
    elif fmt == "m4a":
        plans.append((".m4a", ["-c:a", "copy"] if codec == "aac" else ["-c:a", "aac", "-b:a", "%dk" % kbps]))
    else:
        if codec == "aac":
            plans.append((".m4a", ["-c:a", "copy"]))
        elif codec == "mp3":
            plans.append((".mp3", ["-c:a", "copy"]))
        elif codec == "opus":
            plans.append((".opus", ["-c:a", "copy"]))
        elif codec == "vorbis":
            plans.append((".ogg", ["-c:a", "copy"]))
        plans += [(".mp3", ["-c:a", "libmp3lame", "-q:a", "2"])]
    plans.append((".m4a", ["-c:a", "aac", "-b:a", "%dk" % kbps]))
    pre = ["-ss", str(start)] if start else []
    post = ["-t", str((end if end is not None else 1e9) - (start or 0))] if end is not None else []
    last = ""
    for ext, args in plans:
        dst = dst_base + ext
        tmp = dst + ".part" + ext
        r = subprocess.run([exe, "-y", "-hide_banner", "-loglevel", "error"] + pre + ["-i", src] + post +
                           ["-vn", "-map", "0:a:0", "-map_metadata", "0"] + args + [tmp],
                           capture_output=True, text=True, errors="replace")
        if r.returncode == 0 and os.path.isfile(tmp) and os.path.getsize(tmp) > 1024:
            os.replace(tmp, dst)
            return dst
        last = r.stderr.strip()[-200:]
        if os.path.exists(tmp):
            os.remove(tmp)
    raise ConvertError("تبدیل ناموفق بود: " + last)


def safe_stem(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", stem).strip(". ") or "audio"
    return stem[:120]


def _num(v):
    try:
        v = float(v)
        return v if v >= 0 else None
    except (TypeError, ValueError):
        return None


def convert_video(src, progress, opts=None):
    opts = dict(opts or {})
    opts["start"], opts["end"] = _num(opts.get("start")), _num(opts.get("end"))
    if opts["start"] is not None and opts["end"] is not None and opts["end"] <= opts["start"]:
        raise ConvertError("زمان پایان باید بعد از زمان شروع باشد")
    if opts["start"] == 0 and opts["end"] is None:
        opts["start"] = None
    fmt = opts.get("fmt", "auto")
    out_dir = conv_dir()
    stem = safe_stem(src)
    n, base = 0, os.path.join(out_dir, stem)
    while any(os.path.exists(base + e) for e in (".m4a", ".mp3", ".opus", ".ogg")):
        n += 1
        base = os.path.join(out_dir, "%s (%d)" % (stem, n))
    if os.path.splitext(src)[1].lower() in MP4_EXTS and fmt in ("auto", "m4a"):
        try:
            mp4_extract_audio(src, base + ".m4a", progress, opts["start"], opts["end"])
            return base + ".m4a"
        except ConvertError as exc:
            if "صدا ندارد" in str(exc) or "بازه" in str(exc):
                raise
            err = str(exc)
        except Exception as exc:
            err = str(exc)
        try:
            return ffmpeg_extract(src, base, opts)
        except ConvertError as exc:
            raise ConvertError("%s | %s" % (err, exc))
    return ffmpeg_extract(src, base, opts)


VSCAN = {"videos": [], "paths": {}, "scanning": False, "done": False}
VMIMES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".3gp": "video/3gpp",
          ".3g2": "video/3gpp2", ".mkv": "video/x-matroska", ".webm": "video/webm", ".ogv": "video/ogg",
          ".avi": "video/x-msvideo", ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".ts": "video/mp2t"}


def scan_videos():
    if VSCAN["scanning"]:
        return
    VSCAN["scanning"] = True

    def run():
        found = []
        try:
            roots = [STORAGE] if os.path.isdir(STORAGE) else [os.path.expanduser("~")]
            skip = os.path.abspath(conv_dir())
            for root in roots:
                for dp, dn, fn in os.walk(root, followlinks=False):
                    dn[:] = [d for d in dn if not d.startswith(".") and d != "Android"
                             and os.path.abspath(os.path.join(dp, d)) != skip]
                    for name in fn:
                        if name.startswith(".") or os.path.splitext(name)[1].lower() not in VIDEO_EXTS:
                            continue
                        fp = os.path.join(dp, name)
                        try:
                            st = os.stat(fp)
                        except OSError:
                            continue
                        if st.st_size < 50 * 1024:
                            continue
                        vid = Library.tid(fp)
                        VSCAN["paths"][vid] = fp
                        found.append({"id": vid, "ext": os.path.splitext(name)[1][1:].lower(), "path": fp,
                                      "name": name, "dir": os.path.basename(dp),
                                      "size": st.st_size, "mtime": int(st.st_mtime)})
                        VSCAN["videos"] = found
            found.sort(key=lambda v: v["mtime"], reverse=True)
            VSCAN["videos"] = found
        finally:
            VSCAN["scanning"] = False
            VSCAN["done"] = True
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- download from link (yt-dlp)
def dl_dir(kind):
    if os.path.isdir(STORAGE):
        d = os.path.join(STORAGE, "Music" if kind == "audio" else "Movies", "DARIAN Downloads")
    else:
        d = os.path.join(DATA, "downloads", kind)
    os.makedirs(d, exist_ok=True)
    return d


def ensure_ytdlp(update=False):
    import importlib
    try:
        import yt_dlp
        if not update:
            return yt_dlp
    except ImportError:
        pass
    if not sys.executable:
        raise ConvertError("در نسخه‌ی APK به‌روزرسانی yt-dlp با نصب نسخه‌ی جدید برنامه انجام می‌شود")
    print("[نصب] yt-dlp ...")
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-U", "yt-dlp"], capture_output=True,
                       text=True, timeout=900)
    except Exception as exc:
        raise ConvertError("نصب yt-dlp ممکن نشد: %s" % exc)
    importlib.invalidate_caches()
    try:
        import yt_dlp
        if update:
            importlib.reload(yt_dlp)
        return yt_dlp
    except ImportError:
        raise ConvertError("نصب yt-dlp ناموفق بود (اینترنت را بررسی کنید)")


def _clean_err(msg):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(msg)).replace("ERROR: ", "").strip()
    msg = re.split(r";?\s*please report this issue", msg)[0].strip()
    low = msg.lower()
    hint = ""
    if "sign in to confirm" in low or "not a bot" in low:
        hint = " (سایت درخواست ورود یا تأیید ربات نبودن داده است)"
    elif "javascript" in low or "js runtime" in low or "challenge" in low or "n_sig" in low:
        hint = " (این سایت به اجزای جدید نیاز دارد؛ دکمه‌ی «به‌روزرسانی yt-dlp» را بزنید)"
    elif "unsupported url" in low:
        hint = " (لینک پشتیبانی نمی‌شود)"
    elif "urlopen" in low or "resolve" in low or "timed out" in low or "network" in low:
        hint = " (اینترنت را بررسی کنید)"
    return msg[:600] + hint


def download_url(job):
    spec = job["dl"]
    kind, url, playlist = spec["kind"], spec["url"], spec.get("pl")
    try:
        yt = ensure_ytdlp()
    except ConvertError:
        raise
    except Exception as exc:
        raise ConvertError("[%s] بارگذاری yt-dlp ممکن نشد: %s" % (type(exc).__name__, exc))
    out = dl_dir(kind)
    done_files = []

    def hook(d):
        info = d.get("info_dict") or {}
        if d.get("status") == "downloading":
            tot = d.get("total_bytes") or d.get("total_bytes_estimate")
            if tot:
                job["pct"] = min(99, int(d.get("downloaded_bytes", 0) * 100 / tot))
            if info.get("title"):
                job["name"] = str(info["title"])[:80]
        elif d.get("status") == "finished":
            done_files.append((d.get("filename"), info))
    fmt = ("bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best" if kind == "audio"
           else "best[ext=mp4][height<=720]/best[ext=mp4]/best")
    opts = {"outtmpl": os.path.join(out, "%(title).120B.%(ext)s"), "noplaylist": not playlist, "playlistend": 50,
            "quiet": True, "no_warnings": True, "noprogress": True, "progress_hooks": [hook], "format": fmt,
            "socket_timeout": 25, "retries": 3, "windowsfilenames": True}
    # YouTube now needs a JS runtime for the default clients (not available on Android), so try
    # clients that work without it first, then fall back to yt-dlp defaults.
    is_yt = any(h in url for h in ("youtu.be", "youtube.com", "youtube-nocookie.com"))
    attempts = ([{"youtube": {"player_client": ["android_vr"]}}, None,
                 {"youtube": {"player_client": ["tv_simply", "ios", "mweb"]}}] if is_yt else [None])
    last = None
    for ea in attempts:
        o = dict(opts)
        if ea:
            o["extractor_args"] = ea
        del done_files[:]
        try:
            with yt.YoutubeDL(o) as ydl:
                ydl.download([url])
            last = None
            break
        except Exception as exc:
            last = exc
            job["pct"] = 0
    if last is not None:
        raise ConvertError("[%s] %s" % (type(last).__name__, _clean_err(last) or repr(last)))
    if not done_files:
        raise ConvertError("فایلی دانلود نشد")
    final = []
    for fn, info in done_files:
        if not fn or not os.path.isfile(fn):
            continue
        ext = os.path.splitext(fn)[1].lower()
        if kind == "audio" and ext in VIDEO_EXTS:
            if ext == ".webm" and info.get("vcodec") == "none":
                nf = os.path.splitext(fn)[0] + ".weba"
                os.replace(fn, nf)
                fn = nf
            else:
                base = os.path.splitext(fn)[0]
                try:
                    if ext in MP4_EXTS:
                        mp4_extract_audio(fn, base + ".m4a")
                        fn2 = base + ".m4a"
                    else:
                        fn2 = ffmpeg_extract(fn, base)
                    os.remove(fn)
                    fn = fn2
                except ConvertError:
                    pass
        final.append(fn)
    if not final:
        raise ConvertError("فایلی دانلود نشد")
    job["kind"] = kind
    return final[-1] if len(final) == 1 else "%d فایل در %s" % (len(final), os.path.basename(out))


JOBS, JQ, JLOCK = [], queue.Queue(), threading.Lock()
_jid = [0]
_worker = {"t": None}


def _ensure_folder_and_scan():
    for d in (conv_dir(), dl_dir("audio")):
        covered = any(os.path.commonpath([os.path.abspath(f), d]) == os.path.abspath(f)
                      for f in LIB.cfg["folders"] if os.path.isabs(f) and os.path.isdir(f))
        if not covered:
            LIB.cfg["folders"].append(d)
            try:
                save_config(LIB.cfg)
            except OSError:
                pass
    VSCAN["done"] = False
    scan_videos()
    for _ in range(120):
        if not LIB.scanning:
            break
        time.sleep(0.5)
    LIB.scan()


def _work():
    while True:
        try:
            job = JQ.get(timeout=2)
        except queue.Empty:
            if JQ.empty():
                _worker["t"] = None
                return
            continue
        job["state"] = "running"

        def prog(p, j=job):
            j["pct"] = int(p * 100)
        try:
            if job.get("dl"):
                out = download_url(job)
            else:
                out = convert_video(job["src"], prog, job.get("opts"))
            job.update(state="done", pct=100, out=os.path.basename(out))
        except Exception as exc:
            import traceback
            tb = traceback.format_exc()
            try:
                with open(os.path.join(DATA, "last_error.txt"), "w", encoding="utf-8") as _f:
                    _f.write(tb)
            except OSError:
                pass
            job.update(state="error", msg=(str(exc) or repr(exc)) + ("" if isinstance(exc, ConvertError) else " | " + tb.strip().splitlines()[-1][:300]))
        if JQ.empty():
            try:
                _ensure_folder_and_scan()
            except Exception:
                pass


def enqueue_dl(url, kind, playlist):
    if not isinstance(url, str) or not re.match(r"https?://", url.strip()):
        return 0
    with JLOCK:
        _jid[0] += 1
        JOBS.append({"id": _jid[0], "src": "", "name": url.strip()[:80], "state": "queued", "pct": 0,
                     "opts": {}, "dl": {"url": url.strip(), "kind": "video" if kind == "video" else "audio",
                                         "pl": bool(playlist)}})
        del JOBS[:-60]
    JQ.put(JOBS[-1])
    with JLOCK:
        if _worker["t"] is None or not _worker["t"].is_alive():
            _worker["t"] = threading.Thread(target=_work, daemon=True)
            _worker["t"].start()
    return 1


def enqueue(paths, opts=None):
    added = 0
    for p in paths:
        if not isinstance(p, str) or not os.path.isfile(p) or os.path.splitext(p)[1].lower() not in VIDEO_EXTS:
            continue
        with JLOCK:
            _jid[0] += 1
            JOBS.append({"id": _jid[0], "src": p, "name": os.path.basename(p), "state": "queued", "pct": 0,
                         "opts": opts or {}})
            del JOBS[:-60]
        JQ.put(JOBS[-1])
        added += 1
    with JLOCK:
        if added and (_worker["t"] is None or not _worker["t"].is_alive()):
            _worker["t"] = threading.Thread(target=_work, daemon=True)
            _worker["t"].start()
    return added


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DarianMusic"

    def log_message(self, *a):
        pass

    def _host_ok(self):
        h = (self.headers.get("Host") or "").split(":")[0].lower()
        return h in ("127.0.0.1", "localhost", "[::1]")

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path
        try:
            if path == "/":
                return self._send(200, INDEX_HTML, "text/html; charset=utf-8")
            if path == "/api/tracks":
                with LIB.lock:
                    data = {"tracks": LIB.tracks, "scanning": LIB.scanning, "scanned": LIB.scanned,
                            "folders": LIB.cfg["folders"], "tags": bool(mutagen),
                            "all": bool(LIB.cfg.get("all")), "error": LIB.error, "data": DATA}
                return self._json(data)
            if path == "/api/ping":
                return self._json({"ok": True})
            if path == "/api/state":
                return self._json(STATE)
            if path == "/api/status":
                return self._json({"scanning": LIB.scanning, "scanned": LIB.scanned})
            if path == "/api/videos":
                if not VSCAN["done"] and not VSCAN["scanning"]:
                    scan_videos()
                return self._json({"videos": VSCAN["videos"], "scanning": VSCAN["scanning"]})
            if path == "/api/jobs":
                with JLOCK:
                    jobs = [{k: v for k, v in j.items() if k not in ("src", "opts", "dl")} for j in JOBS]
                return self._json({"jobs": jobs, "active": any(j["state"] in ("queued", "running") for j in JOBS),
                                   "out": conv_dir()})
            if path == "/api/ls":
                return self._json(list_dir(q.get("path", [""])[0]))
            if path.startswith("/audio/"):
                return self._audio(path[7:].split(".")[0])
            if path.startswith("/video/"):
                return self._audio(path[7:].split(".")[0], True)
            if path.startswith("/api/lyrics/"):
                return self._json(LIB.lyrics(path[12:]) or {"type": None, "text": ""})
            if path.startswith("/api/cover/"):
                c = LIB.cover(path[11:])
                if not c:
                    return self._send(404, "", "text/plain")
                return self._send(200, c[0], c[1], {"Cache-Control": "max-age=86400"})
            if path == "/manifest.json":
                return self._json({"name": "DARIAN MUSIC", "short_name": "DARIAN", "start_url": "/",
                                   "display": "standalone", "background_color": "#0f1115", "theme_color": "#0f1115"})
            self._send(404, "not found", "text/plain")
        except Exception as exc:
            self._send(500, str(exc), "text/plain")

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        up = urlparse(self.path)
        if up.path.startswith("/api/cover/"):
            tid = up.path[11:]
            if not re.fullmatch(r"[0-9a-f]{12}", tid) or n > 8 * 1024 * 1024:
                self.rfile.read(min(n, 1 << 20))
                return self._json({"error": "bad request"}, 400)
            data = self.rfile.read(n)
            os.makedirs(COVERS, exist_ok=True)
            op = os.path.join(COVERS, tid)
            if parse_qs(up.query).get("del"):
                if os.path.exists(op):
                    os.remove(op)
                return self._json({"ok": True})
            if not (data[:3] == b"\xff\xd8\xff" or data[:4] == b"\x89PNG" or data[8:12] == b"WEBP"):
                return self._json({"error": "فقط تصویر JPG/PNG/WEBP"}, 400)
            with open(op, "wb") as f:
                f.write(data)
            return self._json({"ok": True})
        if n > 8 * 1024 * 1024:
            return self._json({"error": "too large"}, 413)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"error": "bad json"}, 400)
        path = urlparse(self.path).path
        if path == "/api/state":
            for k, v in body.items():
                if isinstance(k, str) and len(k) < 40:
                    STATE[k] = v
            try:
                save_state()
            except OSError as exc:
                return self._json({"error": str(exc)}, 500)
            return self._json({"ok": True})
        if path == "/api/folders":
            folders = []
            for f in body.get("folders", []):
                if isinstance(f, str) and os.path.isdir(f) and f not in folders:
                    folders.append(f)
            LIB.cfg["folders"] = folders
            if "all" in body:
                LIB.cfg["all"] = bool(body["all"])
            try:
                save_config(LIB.cfg)
            except OSError:
                pass
            LIB.scan()
            return self._json({"ok": True, "folders": folders})
        if path == "/api/videos/rescan":
            scan_videos()
            return self._json({"ok": True})
        if path == "/api/download":
            n = enqueue_dl(body.get("url"), body.get("kind"), body.get("pl"))
            return self._json({"ok": bool(n), "added": n, "error": "" if n else "لینک باید با http یا https شروع شود"})
        if path == "/api/ytdlp-update":
            def upd():
                try:
                    ensure_ytdlp(True)
                except Exception as exc:
                    print("update failed:", exc)
            threading.Thread(target=upd, daemon=True).start()
            return self._json({"ok": True})
        if path == "/api/convert":
            paths = [p for p in body.get("paths", [])]
            opts = {"fmt": body.get("fmt", "auto") if body.get("fmt") in ("auto", "mp3", "m4a") else "auto",
                    "kbps": body.get("kbps"), "start": body.get("start"), "end": body.get("end")}
            return self._json({"ok": True, "added": enqueue(paths, opts)})
        if path == "/api/rescan":
            LIB.scan()
            return self._json({"ok": True})
        self._json({"error": "not found"}, 404)

    def _audio(self, tid, video=False):
        p = VSCAN["paths"].get(tid) if video else LIB.path_of(tid)
        if not p or not os.path.isfile(p):
            return self._send(404, "", "text/plain")
        size = os.path.getsize(p)
        ext = os.path.splitext(p)[1].lower()
        ctype = (VMIMES.get(ext) if video else MIMES.get(ext)) or mimetypes.guess_type(p)[0] or "application/octet-stream"
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                s, e = m.groups()
                if s == "" and e:
                    start = max(0, size - int(e))
                else:
                    start = int(s or 0)
                    if e:
                        end = min(int(e), size - 1)
                if start >= size or start > end:
                    return self._send(416, "", "text/plain", {"Content-Range": f"bytes */{size}"})
                code = 206
        length = end - start + 1
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            with open(p, "rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            pass


# ---------------------------------------------------------------- launch
def open_in_chrome(url):
    if IS_ANDROID:
        for cmd in (["am", "start", "-a", "android.intent.action.VIEW", "-d", url, "-p", "com.android.chrome"],
                    ["/system/bin/am", "start", "-a", "android.intent.action.VIEW", "-d", url,
                     "-p", "com.android.chrome"]):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
                if r.returncode == 0 and "Error" not in (r.stdout + r.stderr):
                    return True
            except Exception:
                pass
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def main():
    try_install_mutagen()
    try:
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        url = f"http://{HOST}:{PORT}/"
        print("برنامه از قبل در حال اجراست؛ در کروم باز می‌شود:", url)
        open_in_chrome(url)
        return
    srv.daemon_threads = True
    LIB.scan()
    url = f"http://{HOST}:{PORT}/"
    print("=" * 44)
    print(" DARIAN MUSIC")
    print(f" آدرس: {url}")
    print(" این صفحه را نبندید؛ موقع پخش برنامه باید در حال اجرا بماند.")
    print("=" * 44)
    threading.Timer(0.8, lambda: print("باز کردن کروم..." if open_in_chrome(url)
                                        else "کروم خودکار باز نشد؛ این آدرس را در کروم بزنید: " + url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


INDEX_HTML = r'''<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0f1115">
<link rel="manifest" href="/manifest.json">
<title>DARIAN MUSIC</title>
<style>
:root{--fz:1;--bg:#090b10;--surface:#141821;--surface2:#1a1f2a;--panel:rgba(255,255,255,.05);--panel2:rgba(255,255,255,.09);--line:rgba(255,255,255,.08);--text:#f3f4f8;--mute:#98a0b3;--acc:#f6bb4b;--acc2:#e8932a;--accfg:#1d1304;--danger:#ff6b57;--glow:rgba(246,187,75,.20);--shadow:0 10px 30px rgba(0,0,0,.45);color-scheme:dark}
:root[data-theme=light]{--bg:#f4f2ec;--surface:#ffffff;--surface2:#f0ede5;--panel:rgba(0,0,0,.04);--panel2:rgba(0,0,0,.08);--line:rgba(0,0,0,.09);--text:#16181d;--mute:#667085;--acc:#d08a0b;--acc2:#b87405;--accfg:#ffffff;--danger:#c4402d;--glow:rgba(208,138,11,.18);--shadow:0 10px 30px rgba(40,30,10,.15);color-scheme:light}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font-family:Vazirmatn,"Segoe UI",Tahoma,system-ui,sans-serif;overflow:hidden;-webkit-font-smoothing:antialiased}
body::before{content:"";position:fixed;inset:0;pointer-events:none;background:radial-gradient(110% 45% at 100% 0%,var(--glow),transparent 60%),radial-gradient(80% 40% at 0% 100%,rgba(90,110,255,.09),transparent 65%)}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer;padding:0}
input,select{font:inherit;color:var(--text)}
select{background:var(--surface2);border:1px solid var(--line);border-radius:12px;padding:9px 12px;max-width:100%}
svg{display:block;flex:none}
[data-ic=prev] svg,[data-ic=next] svg{transform:scaleX(-1)}
#app{position:relative;display:flex;flex-direction:column;height:100dvh}
header{padding:calc(12px + env(safe-area-inset-top)) 14px 8px;display:flex;gap:10px;align-items:center}
.brand{display:flex;align-items:center;gap:8px}
.mark{width:32px;height:32px;border-radius:10px;background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--accfg);display:grid;place-items:center;box-shadow:0 4px 14px var(--glow)}
.logo{font-weight:800;letter-spacing:2px;font-size:calc(14px*var(--fz));background:linear-gradient(90deg,var(--acc),var(--acc2));-webkit-background-clip:text;background-clip:text;color:transparent}
.search{flex:1;display:flex;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:0 12px;color:var(--mute);min-width:0;transition:.2s}
.search:focus-within{border-color:var(--acc);box-shadow:0 0 0 3px var(--glow)}
#q{flex:1;background:none;border:0;outline:0;padding:10px 0;min-width:0;color:var(--text);font-size:calc(14px*var(--fz))}
#tabs{display:flex;gap:6px;padding:4px 14px 10px;overflow-x:auto;scrollbar-width:none}
#tabs button{padding:7px 15px;border-radius:99px;background:var(--panel);color:var(--mute);white-space:nowrap;font-size:calc(13.5px*var(--fz));border:1px solid transparent;transition:.2s}
#tabs button.on{background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--accfg);font-weight:700;box-shadow:0 4px 14px var(--glow)}
#main{flex:1;overflow-y:auto;padding:0 10px 14px;-webkit-overflow-scrolling:touch;position:relative}
.row{position:relative;display:flex;align-items:center;gap:12px;padding:8px 8px;border-radius:14px;transition:background .15s}
.row:active{background:var(--panel)}
.row.cur{background:var(--panel)}
.row.cur::before{content:"";position:absolute;inset-inline-start:0;top:14px;bottom:14px;width:3px;border-radius:3px;background:var(--acc)}
.row.cur .t{color:var(--acc);font-weight:600}
.art{position:relative;width:50px;height:50px;border-radius:12px;flex:none;display:grid;place-items:center;color:#fff;overflow:hidden;box-shadow:0 3px 10px rgba(0,0,0,.25)}
.art .ph{opacity:.85}
.art img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.eqb{position:absolute;inset:0;background:rgba(0,0,0,.55);display:none;align-items:flex-end;justify-content:center;gap:3px;padding:15px 0}
.row.cur .eqb{display:flex}
.eqb b{width:3px;height:35%;background:var(--acc);border-radius:2px}
.playing .eqb b{animation:eqa .9s ease-in-out infinite}
.eqb b:nth-child(2){animation-delay:.25s!important}.eqb b:nth-child(3){animation-delay:.5s!important}
@keyframes eqa{0%,100%{height:25%}50%{height:90%}}
.meta{flex:1;min-width:0}
.t{font-size:calc(15px*var(--fz));white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.s{font-size:calc(12px*var(--fz));color:var(--mute);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:3px}
.ib{width:40px;height:40px;border-radius:50%;display:grid;place-items:center;color:var(--mute);flex:none;transition:.15s}
.ib.on{color:var(--acc)}
.ib:active{background:var(--panel2);transform:scale(.92)}
h3{margin:18px 8px 8px;font-size:calc(12px*var(--fz));color:var(--mute);font-weight:700;letter-spacing:.5px}
.bar{display:flex;gap:8px;padding:6px 4px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:6px;background:var(--panel);border:1px solid var(--line);padding:8px 15px;border-radius:99px;font-size:calc(13px*var(--fz));transition:.15s}
.pill:active{transform:scale(.96)}
.pill.pri,.pill.on{background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--accfg);font-weight:700;border-color:transparent;box-shadow:0 4px 14px var(--glow)}
.card{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:6px 14px;margin:0 4px 10px}
.card .dir:last-child{border-bottom:0}
.seg{display:flex;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:3px;margin:6px 4px}
.seg button{flex:1;padding:9px 4px;border-radius:11px;font-size:calc(13px*var(--fz));color:var(--mute)}
.seg button.on{background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--accfg);font-weight:700}
.swrow{display:flex;align-items:center;justify-content:space-between;width:100%;padding:13px 0;border-bottom:1px solid var(--line);text-align:right}
.swrow:last-child{border-bottom:0}
.sw{width:44px;height:26px;border-radius:99px;background:var(--panel2);position:relative;transition:.2s;flex:none}
.sw::after{content:"";position:absolute;top:3px;inset-inline-start:3px;width:20px;height:20px;border-radius:50%;background:#fff;transition:.2s;box-shadow:0 1px 4px #0005}
.sw.on{background:var(--acc)}
.sw.on::after{inset-inline-start:21px}
.empty{color:var(--mute);text-align:center;padding:56px 18px;line-height:2.1}
.note{color:var(--mute);font-size:calc(12px*var(--fz));line-height:1.95;padding:6px 6px}
#dock{position:relative;z-index:5}
#mini{display:none;margin:0 10px 8px;background:var(--surface);border:1px solid var(--line);border-radius:20px;padding:9px 10px 0;box-shadow:var(--shadow);overflow:hidden}
.mrow{display:flex;align-items:center;gap:10px;padding-bottom:9px}
#mini .art{width:44px;height:44px;border-radius:11px}
.mplay{width:42px!important;height:42px!important;background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--accfg)!important;box-shadow:0 4px 14px var(--glow)}
.prog{height:3px;background:var(--panel2);margin:0 -10px}
.prog i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--acc),var(--acc2))}
#bnav{display:flex;background:var(--surface);border-top:1px solid var(--line);padding:6px 6px calc(6px + env(safe-area-inset-bottom))}
#bnav button{flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;padding:6px 0;color:var(--mute);font-size:calc(10.5px*var(--fz));border-radius:14px;transition:.2s}
#bnav button.on{color:var(--acc);font-weight:700}
#bnav button.on svg{filter:drop-shadow(0 0 8px var(--glow))}
#full{position:fixed;inset:0;background:var(--bg);display:none;z-index:10;overflow:hidden}
#full.show{display:block}
#fBg{position:absolute;inset:-40px;background-size:cover;background-position:center;filter:blur(46px) saturate(1.3);opacity:.5;transform:scale(1.2)}
#full::after{content:"";position:absolute;inset:0;background:linear-gradient(180deg,transparent 0%,var(--bg) 92%);pointer-events:none}
.fwrap{position:absolute;inset:0;z-index:2;display:flex;flex-direction:column;padding:calc(10px + env(safe-area-inset-top)) 20px calc(14px + env(safe-area-inset-bottom));overflow-y:auto}
.topbar{display:flex;justify-content:space-between;align-items:center;color:var(--text)}
.fh{color:var(--mute);font-size:13px;letter-spacing:.5px}
.cover{position:relative;width:min(76vw,330px);aspect-ratio:1;border-radius:26px;margin:10px auto 18px;display:grid;place-items:center;color:#fff;overflow:hidden;flex:none;box-shadow:0 24px 60px rgba(0,0,0,.5);transition:transform .5s cubic-bezier(.2,.8,.2,1)}
body:not(.playing) .cover{transform:scale(.92)}
.cover img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.ft{font-size:calc(21px*var(--fz));font-weight:800;text-align:center;padding:0 6px}
.fs{color:var(--mute);text-align:center;margin-top:5px;font-size:calc(14px*var(--fz))}
input[type=range]{-webkit-appearance:none;appearance:none;width:100%;height:24px;background:transparent;direction:ltr;margin:0;--p:0%}
input[type=range]::-webkit-slider-runnable-track{height:5px;border-radius:5px;background:linear-gradient(90deg,var(--acc) var(--p),var(--panel2) var(--p))}
input[type=range]::-moz-range-track{height:5px;border-radius:5px;background:var(--panel2)}
input[type=range]::-moz-range-progress{height:5px;border-radius:5px;background:var(--acc)}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:17px;height:17px;border-radius:50%;background:#fff;margin-top:-6px;box-shadow:0 2px 8px rgba(0,0,0,.45)}
input[type=range]::-moz-range-thumb{width:17px;height:17px;border:0;border-radius:50%;background:#fff}
.fxl{text-align:center;color:var(--acc);font-size:12px;margin-top:6px;min-height:16px;letter-spacing:.3px}
.times{display:flex;justify-content:space-between;color:var(--mute);font-size:12px;direction:ltr;margin-top:2px}
.ctr{display:flex;justify-content:space-between;align-items:center;margin:8px 4px}
.ctr .ib{width:50px;height:50px;color:var(--text)}
.ctr .ib.on{color:var(--acc)}
.ctr.sub .ib{width:44px;height:44px;color:var(--mute)}
.ctr.sub .ib.on{color:var(--acc)}
.play{width:72px!important;height:72px!important;background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--accfg)!important;box-shadow:0 8px 26px var(--glow)}
.vol{display:flex;align-items:center;gap:10px;margin:10px 4px;color:var(--mute)}
#lyr{margin-top:10px;background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:14px;max-height:34vh;overflow-y:auto;line-height:2.1;text-align:center;font-size:calc(15px*var(--fz));white-space:pre-wrap;display:none}
.sheet{position:fixed;inset:auto 0 0 0;background:var(--surface);border-radius:26px 26px 0 0;padding:22px 18px calc(18px + env(safe-area-inset-bottom));z-index:20;display:none;max-height:80vh;overflow-y:auto;box-shadow:0 -10px 40px rgba(0,0,0,.4)}
.sheet::before{content:"";position:absolute;top:8px;left:50%;transform:translateX(-50%);width:40px;height:4px;border-radius:4px;background:var(--panel2)}
.sheet.show{display:block;animation:up .25s cubic-bezier(.2,.8,.2,1)}
@keyframes up{from{transform:translateY(30px);opacity:0}to{transform:none;opacity:1}}
.back{position:fixed;inset:0;background:rgba(0,0,0,.55);backdrop-filter:blur(3px);-webkit-backdrop-filter:blur(3px);z-index:15;display:none}
.back.show{display:block}
.sheet .opt{display:flex;align-items:center;gap:10px;width:100%;text-align:right;padding:14px 6px;border-bottom:1px solid var(--line)}
.sheet .opt:last-of-type{border-bottom:0}
.dir{display:flex;gap:10px;align-items:center;padding:12px 4px;border-bottom:1px solid var(--line)}
.path{direction:ltr;text-align:left;font-size:12px;color:var(--mute);word-break:break-all;margin:6px 0}
.fld{display:flex;align-items:center;gap:8px;margin:10px 0}
.fld label{min-width:70px;color:var(--mute);font-size:calc(13px*var(--fz))}
.fld input:not([type]),.fld input[type=text]{flex:1;min-width:0;background:var(--surface2);border:1px solid var(--line);border-radius:12px;padding:10px 12px;outline:0}
.fld input:focus{border-color:var(--acc)}
.eqr{display:flex;align-items:center;gap:8px;margin:2px 0}
.eqr span{width:46px;font-size:12px;color:var(--mute);text-align:center;direction:ltr;flex:none}
#toast{position:fixed;bottom:calc(150px + env(safe-area-inset-bottom));left:50%;transform:translate(-50%,10px);background:rgba(20,22,28,.92);color:#fff;padding:10px 18px;border-radius:99px;font-size:13px;opacity:0;pointer-events:none;transition:.3s;z-index:40;max-width:90vw;text-align:center;border:1px solid rgba(255,255,255,.1);backdrop-filter:blur(10px)}
#toast.show{opacity:1;transform:translate(-50%,0)}
#off{display:none;position:fixed;top:0;left:0;right:0;background:var(--danger);color:#fff;text-align:center;padding:9px 12px;font-size:13px;z-index:50}
#vid{position:fixed;inset:0;background:#000;z-index:25;display:none;flex-direction:column;padding:calc(8px + env(safe-area-inset-top)) 8px env(safe-area-inset-bottom)}
#vid.show{display:flex}
#vid video{flex:1;min-height:0;width:100%;background:#000;border-radius:12px}
@media (min-width:700px){#app{max-width:560px;margin:0 auto;border-inline:1px solid var(--line)}}

/* ===== v10: cinematic graphics ===== */
:root{--dyn:hsl(38 92% 58%);--dyn2:hsl(28 90% 48%);--dynA:hsl(38 92% 58% / .38)}
#splash{position:fixed;inset:0;z-index:100;background:var(--bg);display:grid;place-items:center;transition:opacity .55s,visibility .55s}
#splash.gone{opacity:0;visibility:hidden}
#splash .mark{width:88px;height:88px;border-radius:28px;margin:0 auto;animation:pop 1s cubic-bezier(.2,.9,.2,1) both;box-shadow:0 12px 50px var(--glow)}
#splash .logo{margin-top:18px;font-size:22px;letter-spacing:7px;text-align:center;animation:pop 1.1s .15s cubic-bezier(.2,.9,.2,1) both}
@keyframes pop{from{transform:scale(.55) rotate(-14deg);opacity:0}to{transform:none;opacity:1}}
#bnav{background:color-mix(in srgb,var(--surface) 78%,transparent);backdrop-filter:blur(22px) saturate(1.5);-webkit-backdrop-filter:blur(22px) saturate(1.5)}
#mini{background:color-mix(in srgb,var(--surface) 80%,transparent);backdrop-filter:blur(22px) saturate(1.5);-webkit-backdrop-filter:blur(22px) saturate(1.5);border-color:color-mix(in srgb,var(--dyn) 35%,var(--line));box-shadow:0 12px 36px var(--dynA),var(--shadow)}
.mplay{background:linear-gradient(135deg,var(--dyn),var(--dyn2))!important;color:#fff!important;box-shadow:0 4px 16px var(--dynA)!important}
.prog i{background:linear-gradient(90deg,var(--dyn),var(--dyn2))}
.hero{position:relative;margin:4px 4px 6px;padding:22px 20px;border-radius:26px;background:linear-gradient(135deg,var(--dyn),var(--dyn2));color:#fff;overflow:hidden;box-shadow:0 16px 44px var(--dynA);transition:background .6s}
.hero::before,.hero::after{content:"";position:absolute;border-radius:50%;background:rgba(255,255,255,.16)}
.hero::before{width:190px;height:190px;inset-block-start:-70px;inset-inline-end:-50px}
.hero::after{width:110px;height:110px;inset-block-end:-50px;inset-inline-end:90px}
.hero h2{margin:0;font-size:calc(26px*var(--fz));font-weight:800;letter-spacing:.3px;position:relative}
.hero p{margin:5px 0 16px;opacity:.92;font-size:calc(13px*var(--fz));position:relative}
.hero .pill{position:relative;background:rgba(255,255,255,.96);color:#1c1405;border:0;font-weight:800;box-shadow:0 6px 18px rgba(0,0,0,.2)}
.sect{display:flex;align-items:center;gap:8px;margin:18px 10px 4px;font-weight:800;font-size:calc(16px*var(--fz))}
.sect::before{content:"";width:4px;height:17px;border-radius:3px;background:linear-gradient(var(--acc),var(--acc2))}
.hs{display:flex;gap:13px;overflow-x:auto;padding:8px 8px 12px;scrollbar-width:none}
.hc{width:124px;flex:none;transition:transform .2s}
.hc:active{transform:scale(.94)}
.hc .art{width:124px;height:124px;border-radius:22px;box-shadow:0 10px 26px rgba(0,0,0,.32)}
.hc .t{margin-top:9px;font-size:calc(13.5px*var(--fz));font-weight:600}
@keyframes rin{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
#main.anim .row,#main.anim .hc,#main.anim .card,#main.anim .hero,#main.anim .sect{animation:rin .5s cubic-bezier(.2,.8,.2,1) both;animation-delay:var(--d,0ms)}
#full{--acc:var(--dyn);--acc2:var(--dyn2);--accfg:#fff;--glow:var(--dynA)}
.aur{position:absolute;width:130vw;height:130vw;max-width:760px;max-height:760px;border-radius:50%;filter:blur(64px);opacity:.6;pointer-events:none;will-change:transform;transition:background 1s}
.a1{top:-28vw;right:-32vw;background:radial-gradient(circle,var(--dyn),transparent 64%);animation:dr1 15s ease-in-out infinite alternate}
.a2{bottom:-40vw;left:-38vw;background:radial-gradient(circle,var(--dyn2),transparent 64%);animation:dr2 19s ease-in-out infinite alternate}
@keyframes dr1{to{transform:translate(-22vw,20vw) scale(1.18)}}
@keyframes dr2{to{transform:translate(24vw,-18vw) scale(1.22)}}
#fBg{opacity:.25}
.stage{position:relative;width:min(90vw,372px);aspect-ratio:1;margin:2px auto 4px;display:grid;place-items:center;flex:none}
#viz{position:absolute;inset:0;width:100%;height:100%;display:block;margin:0}
.pulse{width:68%;aspect-ratio:1;transform:scale(calc(1 + var(--bass,0)*.06));will-change:transform}
.disc{width:100%;height:100%;border-radius:50%;animation:spin 18s linear infinite;animation-play-state:paused;box-shadow:0 22px 60px rgba(0,0,0,.55),0 0 70px var(--dynA)}
.playing .disc{animation-play-state:running}
@keyframes spin{to{transform:rotate(360deg)}}
.cover{margin:0;width:100%;height:100%;border-radius:50%;aspect-ratio:auto;box-shadow:none;transition:none;position:relative;overflow:hidden}
body:not(.playing) .cover{transform:none}
.cover::after{content:"";position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 20deg,transparent 0 18%,rgba(255,255,255,.26) 25%,transparent 33% 68%,rgba(255,255,255,.18) 75%,transparent 83%),repeating-radial-gradient(circle,transparent 0 3px,rgba(0,0,0,.08) 3px 4px);pointer-events:none}
.cover::before{content:"";position:absolute;z-index:2;width:16%;aspect-ratio:1;border-radius:50%;background:var(--bg);box-shadow:0 0 0 5px rgba(0,0,0,.4),inset 0 0 10px rgba(0,0,0,.5);left:42%;top:42%}
.ft{background:linear-gradient(90deg,var(--text),var(--text));-webkit-background-clip:text;background-clip:text}
.play{background:linear-gradient(135deg,var(--dyn),var(--dyn2))!important;box-shadow:0 10px 34px var(--dynA)!important}

/* ===== v11: shader / waveform / cinematic lyrics ===== */
#gl{position:absolute;inset:0;width:100%;height:100%;display:none}
#full.gl #gl{display:block}
#full.gl .aur{display:none}
#full.gl #fBg{opacity:.08}
.gq-low .aur{animation:none;opacity:.4}
.gq-low #fBg,.gq-low .disc{animation-play-state:paused}
.wfwrap{position:relative;height:54px;margin-top:2px}
#wf{position:absolute;inset:0;width:100%;height:100%}
#seek{position:absolute;inset:0;height:100%;margin:0;opacity:0;z-index:2}
#lyr{background:transparent!important;border:0!important;padding:18px 6px!important;max-height:40vh;font-size:calc(19px*var(--fz))!important;line-height:1.9!important;scroll-behavior:smooth;-webkit-mask-image:linear-gradient(transparent,#000 16%,#000 84%,transparent);mask-image:linear-gradient(transparent,#000 16%,#000 84%,transparent)}
#lyr .l{color:var(--text);opacity:.14;filter:blur(2.6px);transform:scale(.92);transition:all .45s cubic-bezier(.2,.8,.2,1);padding:2px 0}
#lyr .l.n2{opacity:.3;filter:blur(1.3px);transform:scale(.95)}
#lyr .l.n1{opacity:.55;filter:blur(.4px);transform:scale(.97)}
#lyr .l.on{opacity:1;filter:none;transform:scale(1.08);color:var(--text)!important;font-weight:800;text-shadow:0 0 28px var(--dynA)}

/* ===== smart mood ===== */
.mood{margin:12px 4px 4px;padding:16px;border-radius:24px;background:linear-gradient(160deg,color-mix(in srgb,var(--dyn) 22%,var(--panel)),var(--panel));border:1px solid var(--line);position:relative;overflow:hidden}
.mood h3{display:flex;align-items:center;gap:7px;margin:0 0 2px;font-size:calc(17px*var(--fz));font-weight:800}
.mood .sub{color:var(--mute);font-size:calc(12px*var(--fz));margin-bottom:12px}
.mood .mrow{display:flex;justify-content:space-between;font-size:calc(12px*var(--fz));color:var(--mute);margin-top:2px}
.mood .big{font-weight:800;font-size:calc(15px*var(--fz));color:var(--text)}
.mood input[type=range]{background:linear-gradient(90deg,#4aa3ff,#6ce0b0,#f6bb4b,#ff5e6c);border-radius:6px;height:8px;margin:10px 0 4px}
.mood input[type=range]::-webkit-slider-runnable-track{background:transparent}
.mood input[type=range]::-webkit-slider-thumb{margin-top:-5px;width:18px;height:18px}
.mood .chips{display:flex;gap:7px;flex-wrap:wrap;margin:10px 0}
.mood .chips button{padding:7px 12px;border-radius:99px;border:1px solid var(--line);background:var(--panel2);font-size:calc(12.5px*var(--fz))}
.mood .chips button.on{background:linear-gradient(135deg,var(--dyn),var(--dyn2));color:#fff;border-color:transparent}
.mood .acts{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.mood .pbar{height:5px;border-radius:5px;background:var(--panel2);overflow:hidden;margin-top:10px;display:none}
.mood .pbar i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--dyn),var(--dyn2));transition:width .3s}
.mood.run .pbar{display:block}

.lite *{backdrop-filter:none!important;-webkit-backdrop-filter:none!important}
.lite .aur{display:none!important}
.lite body::before{display:none}
.lite #fBg{filter:none!important;opacity:.25}
.lite *{text-shadow:none!important}
.lite #main.anim .row,.lite #main.anim .hc,.lite #main.anim .card,.lite #main.anim .hero,.lite #main.anim .sect{animation:none!important}
.lite .disc{animation-duration:60s}
</style>
</head>
<body>
<div id="splash"><div><div class="mark"><i data-ic="wave" data-s="44"></i></div><div class="logo">DARIAN</div></div></div>
<div id="off">سرور DARIAN متوقف شده است. Pydroid را باز کنید و دوباره اجرا کنید. (آهنگ در حال پخش ادامه می‌یابد)</div>
<div id="app">
  <header>
    <div class="brand"><div class="mark"><i data-ic="wave" data-s="20"></i></div><span class="logo">DARIAN</span></div>
    <label class="search"><i data-ic="search" data-s="18"></i><input id="q" type="search" placeholder="جست‌وجو..."></label>
  </header>
  <div id="tabs"></div>
  <div id="main"></div>
  <div id="dock">
    <div id="mini">
      <div class="mrow">
        <div class="art" id="mArt"></div>
        <div class="meta" id="mOpen"><div class="t" id="mT"></div><div class="s" id="mS"></div></div>
        <button class="ib" id="mPrev"><i data-ic="prev" data-s="20"></i></button>
        <button class="ib mplay" id="mPlay"></button>
        <button class="ib" id="mNext"><i data-ic="next" data-s="20"></i></button>
      </div>
      <div class="prog"><i id="mProg"></i></div>
    </div>
    <nav id="bnav"></nav>
  </div>
</div>

<div id="full">
  <canvas id="gl"></canvas><div class="aur a1"></div><div class="aur a2"></div><div id="fBg"></div>
  <div class="fwrap">
    <div class="topbar"><button class="ib" id="fClose"><i data-ic="down" data-s="26"></i></button><span class="fh">در حال پخش</span><button class="ib" id="fMore"><i data-ic="more" data-s="22"></i></button></div>
    <div class="stage" id="stage"><canvas id="viz"></canvas><div class="pulse"><div class="disc"><div class="cover" id="fCover"></div></div></div></div>
    <div class="ft" id="fT"></div><div class="fs" id="fS"></div><div class="fxl" id="fFx"></div>
    <div style="margin-top:12px"><div class="wfwrap"><canvas id="wf"></canvas><input type="range" id="seek" min="0" max="1000" value="0"></div><div class="times"><span id="cur">0:00</span><span id="dur">0:00</span></div></div>
    <div class="ctr">
      <button class="ib" id="bShuf" title="تصادفی"><i data-ic="shuffle" data-s="22"></i></button>
      <button class="ib" id="bPrev"><i data-ic="prev" data-s="28"></i></button>
      <button class="ib play" id="bPlay"></button>
      <button class="ib" id="bNext"><i data-ic="next" data-s="28"></i></button>
      <button class="ib" id="bRep" title="تکرار"></button>
    </div>
    <div class="ctr sub">
      <button class="ib" id="bFav"></button>
      <button class="ib" id="bLyr" title="متن آهنگ"><i data-ic="lyrics" data-s="22"></i></button>
      <button class="ib" id="bFx" title="آزمایشگاه صدا"><i data-ic="sparkle" data-s="22"></i></button>
      <button class="ib" id="bEq" title="اکولایزر"><i data-ic="eq" data-s="22"></i></button>
      <button class="ib" id="bSleep" title="تایمر خواب"><i data-ic="timer" data-s="22"></i></button>
      <button class="ib" id="bQ" title="صف"><i data-ic="queue" data-s="22"></i></button>
    </div>
    <div class="vol"><i data-ic="vol0" data-s="18"></i><input type="range" id="vol" min="0" max="100" value="100"><i data-ic="vol1" data-s="18"></i></div>
    <div id="lyr"></div>
  </div>
</div>

<div id="vid"><div class="topbar"><button class="ib" id="vidClose" style="color:#fff"><i data-ic="down" data-s="26"></i></button><span id="vidT" class="t" style="color:#fff;flex:1;text-align:center"></span><span style="width:40px"></span></div><video id="vp" controls playsinline></video></div>
<div class="back" id="back"></div>
<div class="sheet" id="sheet"></div>
<div id="toast"></div>

<script>
"use strict";
const $=s=>document.querySelector(s);
/* ================= state store (server-side file + local cache) ================= */
const KEYS=['favs','hist','queue','qi','shuf','rep','tab','vol','pos','playlists','over','theme','fz','xf','eq','wake','fx','gq','hap','mood','moodv'];
const store={c:{},dirty:new Set(),t:null,
  get(k,d){if(k in this.c)return this.c[k];try{const v=localStorage.getItem('dm_'+k);return v==null?d:JSON.parse(v)}catch(e){return d}},
  set(k,v){this.c[k]=v;try{localStorage.setItem('dm_'+k,JSON.stringify(v))}catch(e){}this.dirty.add(k);clearTimeout(this.t);this.t=setTimeout(()=>this.flush(),700)},
  async flush(){if(!this.dirty.size)return;const o={};this.dirty.forEach(k=>o[k]=this.c[k]);this.dirty.clear();
    try{await fetch('/api/state',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(o)})}catch(e){Object.keys(o).forEach(k=>this.dirty.add(k))}},
  async init(){try{const d=await (await fetch('/api/state')).json();Object.assign(this.c,d);
    if(!Object.keys(d).length){KEYS.forEach(k=>{try{const v=localStorage.getItem('dm_'+k);if(v!=null){this.c[k]=JSON.parse(v);this.dirty.add(k)}}catch(e){}});this.flush()}}catch(e){}}};
document.addEventListener('visibilitychange',()=>{if(document.hidden)store.flush()});

(async function(){
await store.init();

const IC={
play:'<polygon points="7 4 20 12 7 20 7 4" fill="currentColor"/>',
pause:'<rect x="6" y="4" width="4.5" height="16" rx="1.2" fill="currentColor"/><rect x="13.5" y="4" width="4.5" height="16" rx="1.2" fill="currentColor"/>',
next:'<polygon points="5 4 15 12 5 20 5 4" fill="currentColor"/><line x1="19" y1="5" x2="19" y2="19"/>',
prev:'<polygon points="19 20 9 12 19 4 19 20" fill="currentColor"/><line x1="5" y1="19" x2="5" y2="5"/>',
shuffle:'<polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/>',
repeat:'<polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>',
repeat1:'<polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/><path d="M11 10h1.2v4"/>',
heart:'<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21.2l7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z"/>',
heartfill:'<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21.2l7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z" fill="currentColor"/>',
lyrics:'<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="8" y1="13" x2="16" y2="13"/><line x1="8" y1="17" x2="14" y2="17"/>',
eq:'<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/>',
timer:'<circle cx="12" cy="13" r="8"/><polyline points="12 9 12 13 14.5 15"/><line x1="9" y1="2" x2="15" y2="2"/>',
queue:'<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="3.5" cy="6" r="1"/><circle cx="3.5" cy="12" r="1"/><circle cx="3.5" cy="18" r="1"/>',
more:'<circle cx="12" cy="5" r="1.7" fill="currentColor"/><circle cx="12" cy="12" r="1.7" fill="currentColor"/><circle cx="12" cy="19" r="1.7" fill="currentColor"/>',
down:'<polyline points="6 9 12 15 18 9"/>',
music:'<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
wave:'<line x1="4" y1="10" x2="4" y2="14"/><line x1="8" y1="6" x2="8" y2="18"/><line x1="12" y1="3" x2="12" y2="21"/><line x1="16" y1="7" x2="16" y2="17"/><line x1="20" y1="10" x2="20" y2="14"/>',
disc:'<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="2.5"/>',
mic:'<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><line x1="12" y1="18" x2="12" y2="22"/>',
playlist:'<line x1="3" y1="6" x2="15" y2="6"/><line x1="3" y1="12" x2="15" y2="12"/><line x1="3" y1="18" x2="10" y2="18"/><path d="M19 8v9"/><circle cx="17" cy="17" r="2"/>',
video:'<rect x="2" y="5" width="14" height="14" rx="2.5"/><polygon points="16 10 22 7 22 17 16 14 16 10"/>',
convert:'<path d="M4 7h13"/><polyline points="13 3 17 7 13 11"/><path d="M20 17H7"/><polyline points="11 13 7 17 11 21"/>',
settings:'<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/>',
library:'<rect x="3" y="3" width="7" height="7" rx="1.8"/><rect x="14" y="3" width="7" height="7" rx="1.8"/><rect x="14" y="14" width="7" height="7" rx="1.8"/><rect x="3" y="14" width="7" height="7" rx="1.8"/>',
search:'<circle cx="11" cy="11" r="7"/><line x1="21" y1="21" x2="16.5" y2="16.5"/>',
folder:'<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
check:'<polyline points="20 6 9 17 4 12"/>',
x:'<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
plus:'<line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>',
trash:'<polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/>',
edit:'<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
back:'<line x1="5" y1="12" x2="19" y2="12"/><polyline points="12 5 19 12 12 19"/>',
up:'<line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/>',
save:'<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/>',
image:'<rect x="3" y="3" width="18" height="18" rx="2.5"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/>',
sparkle:'<path d="M12 3l1.9 5.3L19 10l-5.1 1.7L12 17l-1.9-5.3L5 10l5.1-1.7z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/>',
sqon:'<rect x="3" y="3" width="18" height="18" rx="5" fill="currentColor" stroke="none"/><polyline points="8 12.5 11 15.5 16.5 9" stroke="var(--accfg)"/>',
sqoff:'<rect x="3.5" y="3.5" width="17" height="17" rx="5"/>',
vol0:'<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" fill="currentColor"/>',
vol1:'<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" fill="currentColor"/><path d="M15.5 8.5a5 5 0 0 1 0 7"/><path d="M19 5a10 10 0 0 1 0 14"/>'};
const ic=(n,s=20)=>`<svg viewBox="0 0 24 24" width="${s}" height="${s}" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${IC[n]||''}</svg>`;
function artBg(s){let x=0;for(const c of String(s))x=(x*31+c.charCodeAt(0))>>>0;const a=x%360;return `linear-gradient(135deg,hsl(${a} 52% 40%),hsl(${(a+55)%360} 58% 24%))`}
const artHTML=t=>`<div class="art" style="background:${artBg(t.album+t.artist)}"><span class="ph">${ic('music',20)}</span><img loading="lazy" src="${coverUrl(t.id)}" onerror="this.remove()"><i class="eqb"><b></b><b></b><b></b></i></div>`;
function setIcons(root){(root||document).querySelectorAll('[data-ic]').forEach(e=>{if(!e.firstChild)e.innerHTML=ic(e.dataset.ic,+e.dataset.s||22)})}
function fixRanges(root){(root||document).querySelectorAll('input[type=range]').forEach(r=>{const mn=+r.min||0,mx=+r.max||100;r.style.setProperty('--p',((r.value-mn)/(mx-mn)*100)+'%')})}
const fa=s=>String(s).replace(/\d/g,d=>'۰۱۲۳۴۵۶۷۸۹'[d]);
const fmt=s=>{s=Math.max(0,Math.floor(s||0));return Math.floor(s/60)+':'+String(s%60).padStart(2,'0')};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function norm(s){return String(s||'').toLowerCase().replace(/ي/g,'ی').replace(/ك/g,'ک').replace(/[ً-ٰٟ‌‍_]/g,' ')
 .replace(/[٠-٩]/g,d=>d.charCodeAt(0)-1632).replace(/[۰-۹]/g,d=>d.charCodeAt(0)-1776).replace(/\s+/g,' ').trim()}
function toast(m){const t=$('#toast');t.textContent=m;t.classList.add('show');clearTimeout(toast.h);toast.h=setTimeout(()=>t.classList.remove('show'),2400)}
async function api(p,body){const r=await fetch(p,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});return r.json()}


function rgb2hsl(r,g,b){r/=255;g/=255;b/=255;const mx=Math.max(r,g,b),mn=Math.min(r,g,b);let hh=0,s=0,l=(mx+mn)/2;if(mx!==mn){const d=mx-mn;s=l>.5?d/(2-mx-mn):d/(mx+mn);hh=mx===r?(g-b)/d+(g<b?6:0):mx===g?(b-r)/d+2:(r-g)/d+4;hh*=60}return [hh,s*100,l*100]}
function artHue(s){let x=0;for(const c of String(s))x=(x*31+c.charCodeAt(0))>>>0;return x%360}
const colCache={};let curColId='',curCol={h:38,s:92};
function trackColor(t){
  if(colCache[t.id])return Promise.resolve(colCache[t.id]);const fb={h:artHue(t.album+t.artist),s:72};
  return new Promise(res=>{const img=new Image();
    img.onload=()=>{let out=fb;try{const c=document.createElement('canvas');c.width=c.height=24;const g=c.getContext('2d');g.drawImage(img,0,0,24,24);const d=g.getImageData(0,0,24,24).data;
      let X=0,Y=0,S=0,W=0;for(let i=0;i<d.length;i+=4){const [hh,s,l]=rgb2hsl(d[i],d[i+1],d[i+2]);if(l<12||l>92)continue;const wt=(s/100)*(1-Math.abs(l-50)/62)+.01;const a=hh*Math.PI/180;X+=Math.cos(a)*wt;Y+=Math.sin(a)*wt;S+=s*wt;W+=wt}
      if(W>.4)out={h:(Math.atan2(Y,X)*180/Math.PI+360)%360,s:Math.max(50,Math.min(92,S/W))}}catch(e){}
      colCache[t.id]=out;res(out)};
    img.onerror=()=>{colCache[t.id]=fb;res(fb)};img.src=coverUrl(t.id)})}
function setDyn(c){const light=document.documentElement.dataset.theme==='light',s=Math.max(55,Math.min(92,c.s)),l=light?44:58,R=document.documentElement.style;
  R.setProperty('--dyn',`hsl(${c.h} ${s}% ${l}%)`);R.setProperty('--dyn2',`hsl(${(c.h+42)%360} ${s}% ${l-10}%)`);R.setProperty('--dynA',`hsl(${c.h} ${s}% ${l}% / .38)`);
  dynCss=`hsl(${c.h} ${s}% ${l}%)`;muteCss=getComputedStyle(document.documentElement).getPropertyValue('--mute').trim()||muteCss;
  GLC.t=[hsl2rgb(c.h,s,light?60:34),hsl2rgb((c.h+42)%360,s,light?50:24)];if(!GLC.init){GLC.c=GLC.t.map(a=>a.slice());GLC.init=1}wfSchedule()}
function hsl2rgb(hh,s,l){s/=100;l/=100;const k=n=>(n+hh/30)%12,a=s*Math.min(l,1-l),f=n=>l-a*Math.max(-1,Math.min(k(n)-3,Math.min(9-k(n),1)));return [f(0),f(8),f(4)]}
const GLC={c:[[.1,.4,.5],[.1,.2,.4]],t:[[.1,.4,.5],[.1,.2,.4]],init:0};
function greet(){const hr=new Date().getHours();return hr<5?'شب بخیر':hr<12?'صبح بخیر':hr<17?'ظهر بخیر':hr<20?'عصر بخیر':'شب بخیر'}

/* ================= data ================= */
let ALL=[],BY={},FOLDERS=[],TAGS=false,ALLF=true,SCANERR='',DATAP='',scanning=false;
let favs=new Set(store.get('favs',[])),hist=store.get('hist',[]);
let queue=store.get('queue',[]),qi=store.get('qi',-1);
let shuffle=store.get('shuf',false),repeat=store.get('rep',0);
let tab=store.get('tab','songs'),view=null,query='';if(!['songs','albums','artists','favs','recent','queue','playlists','videos','convert','settings'].includes(tab))tab='songs';
let pls=store.get('playlists',[]),over=store.get('over',{});
let theme=store.get('theme','auto'),fz=store.get('fz',1),xfade=store.get('xf',0),wakeOn=store.get('wake',false);
let eq=store.get('eq',{on:false,pre:0,bands:Array(10).fill(0),preset:'flat'});
let vol=store.get('vol',1);
let mood=store.get('mood',{}),moodV=store.get('moodv',50),moodSt={run:false,done:0,total:0,stop:false};
let gq=store.get('gq',window.DarianBridge?'low':((navigator.hardwareConcurrency||8)<=4?'mid':'high')),hap=store.get('hap',true);
let dynCss='#f6bb4b',muteCss='#98a0b3';
let fx=Object.assign({preset:'none',speed:1,keep:true,rev:0,d8:false,d8s:8,kar:false,irt:'hall',viz:true},store.get('fx',{}));
if(vol>1||vol<0)vol=1;
let lyr=null,lyrOn=false,sleepEnd=0;
const LIBT=[['songs','آهنگ‌ها'],['albums','آلبوم‌ها'],['artists','خوانندگان'],['favs','علاقه‌مندی'],['recent','اخیر'],['queue','صف']];
const NAV=[['lib','کتابخانه','library'],['playlists','فهرست‌ها','playlist'],['videos','ویدیوها','video'],['convert','دانلود و تبدیل','convert'],['settings','تنظیمات','settings']];
let lastLib='songs';
const coverUrl=id=>'/api/cover/'+id+'?v='+((over[id]||{}).cv||0);

async function load(){
  const d=await api('/api/tracks');ALL=d.tracks;FOLDERS=d.folders;TAGS=d.tags;ALLF=d.all;SCANERR=d.error||'';DATAP=d.data||'';BY={};scanning=d.scanning;
  ALL.forEach(t=>{t._o={title:t.title,artist:t.artist,album:t.album};const o=over[t.id];if(o){if(o.title)t.title=o.title;if(o.artist)t.artist=o.artist;if(o.album)t.album=o.album}
    t._n=norm(t.title+' '+t.artist+' '+t.album);BY[t.id]=t});
  queue=queue.filter(id=>BY[id]);if(qi>=queue.length)qi=-1;
  render();if(d.scanning)setTimeout(poll,1000)}
async function poll(){const s=await api('/api/status');if(s.scanning){toast('در حال اسکن... '+fa(s.scanned)+' آهنگ');setTimeout(poll,1200)}else{await load();toast(fa(ALL.length)+' آهنگ پیدا شد')}}

/* ================= audio engine (2 elements: gapless + crossfade + EQ) ================= */
const BLOB_MAX=40*1024*1024;
const E=[new Audio(),new Audio()];let ci=0;const au=()=>E[ci];
E.forEach((e,i)=>{e.preload='auto';e._i=i;e._id=null;e._lvl=i===0?1:0;e._ready=false});
const FREQS=[31,62,125,250,500,1000,2000,4000,8000,16000],FL=['۳۱','۶۲','۱۲۵','۲۵۰','۵۰۰','۱k','۲k','۴k','۸k','۱۶k'];
const PRESETS={flat:['تخت',[0,0,0,0,0,0,0,0,0,0]],bass:['باس',[6,5,4,2,0,0,0,0,0,0]],treble:['تریبل',[0,0,0,0,0,1,2,4,5,6]],vocal:['صدا',[-2,-2,-1,1,3,3,2,0,-1,-2]],rock:['راک',[5,4,3,1,-1,-1,1,3,4,5]],pop:['پاپ',[-1,1,3,4,3,0,-1,-1,1,2]],jazz:['جاز',[3,2,1,2,-2,-2,0,1,2,3]],classic:['کلاسیک',[4,3,2,2,-1,-1,0,2,3,4]],dance:['دنس',[6,5,2,0,0,-3,-2,0,3,4]]};
let ac=null,N={};
function ensureGraph(){
  if(ac){if(ac.state==='suspended')ac.resume();return}
  if(!(eq.on||xfade>0||fxNeedsGraph()))return;
  try{
    ac=new (window.AudioContext||window.webkitAudioContext)();
    N.src=E.map(e=>ac.createMediaElementSource(e));N.g=E.map(()=>ac.createGain());
    N.pre=ac.createGain();N.master=ac.createGain();
    N.bands=FREQS.map((f,i)=>{const b=ac.createBiquadFilter();b.type=i===0?'lowshelf':i===9?'highshelf':'peaking';b.frequency.value=f;b.Q.value=1.1;return b});
    N.comp=ac.createDynamicsCompressor();
    N.src.forEach((s,i)=>{s.connect(N.g[i]);N.g[i].connect(N.pre)});
    let node=N.pre;N.bands.forEach(b=>{node.connect(b);node=b});node.connect(N.comp);N.comp.connect(N.fxIn=ac.createGain());buildFX();N.mixC.connect(N.master);N.master.connect(ac.destination);
    ac.resume();applyEQ();applyLevels();applyFX();
  }catch(err){ac=null;toast('موتور صدای پیشرفته فعال نشد')}}
function applyEQ(){if(!ac)return;N.bands.forEach((b,i)=>b.gain.value=eq.on?eq.bands[i]:0);N.pre.gain.value=eq.on?Math.pow(10,eq.pre/20):1;
  N.comp.threshold.value=eq.on?-3:0;N.comp.ratio.value=eq.on?12:1;N.comp.knee.value=0;N.comp.attack.value=0.003;N.comp.release.value=0.15}
function applyLevels(){for(const e of E){if(ac){N.g[e._i].gain.value=e._lvl;e.volume=1}else e.volume=Math.min(1,Math.max(0,e._lvl*vol))}if(ac)N.master.gain.value=vol}
function releaseBlob(el){el._blobObj=null;if(el._blob){URL.revokeObjectURL(el._blob);el._blob=null}}
async function loadInto(el,id){
  const t=BY[id];if(!t)return false;const tok=el._tok=(el._tok||0)+1;
  releaseBlob(el);el._id=id;el._ready=false;let url='/audio/'+id+'.'+t.ext;
  if(t.size<=BLOB_MAX){try{const r=await fetch(url);if(!r.ok)throw 0;const b=await r.blob();if(el._tok!==tok)return false;el._blobObj=b;el._blob=URL.createObjectURL(b);url=el._blob}catch(e){if(el._tok!==tok)return false}}
  el.src=url;el.load();el._ready=true;return true}

let nextIdx=null,fading=null;
function computeNext(){if(!queue.length||repeat===2)return null;
  if(shuffle&&queue.length>1){let n;do{n=Math.floor(Math.random()*queue.length)}while(n===qi);return n}
  if(qi+1<queue.length)return qi+1;if(repeat===1)return 0;return null}
async function preloadNext(){nextIdx=computeNext();if(nextIdx==null)return;const id=queue[nextIdx],idle=E[1-ci];
  if(idle._id===id&&idle._ready)return;idle.pause();await loadInto(idle,id)}
function stopFade(){if(!fading)return;clearInterval(fading.h);const f=fading;fading=null;f.from.pause();f.from._lvl=0;f.to._lvl=1;applyLevels()}
function afterStart(id){
  const t=BY[id];nextIdx=null;
  hist=[id,...hist.filter(x=>x!==id)].slice(0,60);store.set('hist',hist);store.set('qi',qi);store.set('queue',queue);
  lyr=null;lastL=-1;fetchLyr(id);updateUI();media(t);preloadNext();
  wfId=id;wfPeaks=peakCache[id]||null;wfSchedule();if(!wfPeaks&&au()._blobObj)computePeaks(id,au()._blobObj)}
async function playIdx(i){
  if(i<0||i>=queue.length)return;stopVideo();ensureGraph();stopFade();
  qi=i;const id=queue[qi],t=BY[id];if(!t)return;nextIdx=null;
  let k=ci;if(E[1-ci]._id===id&&E[1-ci]._ready)k=1-ci;
  E[ci].pause();if(k!==ci){E[ci]._lvl=0}
  ci=k;const el=E[ci];el._lvl=1;E[1-ci]._lvl=0;applyLevels();
  if(el._id!==id||!el._ready){const ok=await loadInto(el,id);if(!ok||queue[qi]!==id)return}
  try{el.currentTime=0}catch(e){}
  el.play().catch(()=>{});afterStart(id)}
function setQueue(ids,start){queue=ids.slice();playIdx(start)}
function next(auto){
  if(!queue.length)return;
  if(auto&&repeat===2){au().currentTime=0;au().play();return}
  let n=nextIdx!=null?nextIdx:computeNext();
  if(n==null){if(auto){au().pause();try{au().currentTime=0}catch(e){}updateUI();return}n=0}
  playIdx(n)}
function prev(){if(au().currentTime>3){au().currentTime=0;return}playIdx(qi>0?qi-1:queue.length-1)}
function toggle(){if(!queue.length)return;stopVideo();ensureGraph();const a=au();if(a.paused){if(a.src)a.play();else playIdx(Math.max(qi,0))}else a.pause()}
function startCrossfade(){
  if(fading||nextIdx==null||xfade<=0)return;const idle=E[1-ci],id=queue[nextIdx];
  if(!(idle._id===id&&idle._ready))return;ensureGraph();
  const from=au(),to=idle;try{to.currentTime=0}catch(e){}to._lvl=0;applyLevels();to.play().catch(()=>{});
  ci=1-ci;qi=nextIdx;const t0=performance.now(),dur=xfade*1000;
  fading={from,to,h:setInterval(()=>{const p=Math.min(1,(performance.now()-t0)/dur);from._lvl=Math.cos(p*Math.PI/2);to._lvl=Math.sin(p*Math.PI/2);applyLevels();
    if(p>=1){clearInterval(fading.h);fading=null;from.pause();from._lvl=0;to._lvl=1;applyLevels()}},80)};
  afterStart(id)}
let lastSave=0,seeking=false;
E.forEach(e=>{
  e.addEventListener('ended',()=>{if(e===au())next(true)});
  e.addEventListener('play',updateUI);e.addEventListener('pause',updateUI);
  e.addEventListener('error',()=>{if(e!==au()||!e._id)return;toast('این آهنگ پخش نشد؛ رد می‌شود');setTimeout(()=>{if(qi+1<queue.length)next(false)},900)});
  e.addEventListener('timeupdate',()=>{
    if(e!==au())return;const d=e.duration||(BY[queue[qi]]||{}).dur||0,c=e.currentTime;
    $('#mProg').style.width=d?(c/d*100)+'%':'0';$('#cur').textContent=fa(fmt(c));$('#dur').textContent=fa(fmt(d));
    if(!seeking){$('#seek').value=d?c/d*1000:0;$('#seek').style.setProperty('--p',(d?c/d*100:0)+'%')}
    if(Date.now()-lastSave>5000){lastSave=Date.now();store.set('pos',c)}
    lyrSync(c);if($('#full').classList.contains('show'))wfSchedule();
    if(xfade>0&&!fading&&d>xfade*2+2&&d-c<=xfade+0.25)startCrossfade();
    if(sleepEnd&&Date.now()>=sleepEnd){e.pause();sleepEnd=0;toast('تایمر خواب: پخش متوقف شد');updateUI()}})});
const sk=$('#seek');sk.addEventListener('input',()=>{seeking=true;sk.style.setProperty('--p',sk.value/10+'%');wfSchedule()});
sk.addEventListener('change',()=>{const d=au().duration||0;if(d)au().currentTime=sk.value/1000*d;seeking=false});
$('#vol').value=vol*100;$('#vol').style.setProperty('--p',vol*100+'%');
$('#vol').addEventListener('input',e=>{e.target.style.setProperty('--p',e.target.value+'%');vol=e.target.value/100;store.set('vol',vol);applyLevels()});

/* ================= UI helpers ================= */
function updateUI(){
  const t=BY[queue[qi]],a=au(),playing=!a.paused&&!!a.src;
  $('#mini').style.display=t?'block':'none';
  if(t){
    $('#mT').textContent=t.title;$('#mS').textContent=t.artist;$('#fT').textContent=t.title;$('#fS').textContent=t.artist+' · '+t.album;
    const bg=artBg(t.album+t.artist),im=`<span class="ph">${ic('music',22)}</span><img src="${coverUrl(t.id)}" onerror="this.remove()">`;
    $('#mArt').style.background=bg;$('#mArt').innerHTML=im;
    $('#fCover').style.background=bg;$('#fCover').innerHTML=`<span class="ph">${ic('music',72)}</span><img src="${coverUrl(t.id)}" onerror="this.remove()">`;
    $('#fBg').style.backgroundImage=`url("${coverUrl(t.id)}"),${bg}`;
    $('#bFav').innerHTML=ic(favs.has(t.id)?'heartfill':'heart',24);$('#bFav').classList.toggle('on',favs.has(t.id));
    document.title=t.title+' - DARIAN';
    if(curColId!==t.id){curColId=t.id;trackColor(t).then(c=>{if(curColId===t.id){curCol=c;setDyn(c)}})}}
  $('#mPlay').innerHTML=ic(playing?'pause':'play',20);$('#bPlay').innerHTML=ic(playing?'pause':'play',30);document.body.classList.toggle('playing',playing);
  $('#bShuf').classList.toggle('on',shuffle);$('#bRep').classList.toggle('on',repeat>0);$('#bRep').innerHTML=ic(repeat===2?'repeat1':'repeat',22);
  $('#bLyr').classList.toggle('on',lyrOn);$('#bSleep').classList.toggle('on',!!sleepEnd);$('#bEq').classList.toggle('on',eq.on);$('#bFx').classList.toggle('on',fx.preset!=='none'||fx.speed!==1||fx.rev>0||fx.d8||fx.kar||fx.viz);$('#fFx').textContent=fxLabel();
  document.querySelectorAll('.row[data-i]').forEach(r=>{const l=LISTS[r.dataset.c],tr=l&&l[r.dataset.i];r.classList.toggle('cur',!!tr&&tr.id===queue[qi])});
  wakeSync();nativeSync()}
function nativeSync(){const B=window.DarianBridge;if(!B)return;const t=BY[queue[qi]],a=au();if(!t)return;
  try{B.update(t.title||'',t.artist||'',!a.paused&&!!a.src,Math.round((a.currentTime||0)*1000),Math.round((isFinite(a.duration)?a.duration:0)*1000))}catch(e){}}
window.__cmd=c=>{const a=au();if(c==='play'){if(a.paused)toggle()}else if(c==='pause'){if(!a.paused)a.pause()}else if(c==='toggle')toggle();
  else if(c==='next')next(false);else if(c==='prev')prev();else if(c.indexOf('seek:')===0){a.currentTime=(+c.slice(5))/1000}};
E.forEach(e=>{e.addEventListener('seeked',()=>{if(e===au())nativeSync()});e.addEventListener('loadedmetadata',()=>{if(e===au())nativeSync()})});
function media(t){
  if(!('mediaSession' in navigator)||!t)return;
  try{navigator.mediaSession.metadata=new MediaMetadata({title:t.title,artist:t.artist,album:t.album,artwork:[{src:coverUrl(t.id),sizes:'512x512'}]});
  const h=navigator.mediaSession.setActionHandler.bind(navigator.mediaSession);
  h('play',()=>au().play());h('pause',()=>au().pause());h('previoustrack',prev);h('nexttrack',()=>next(false));
  h('seekto',e=>{au().currentTime=e.seekTime})}catch(e){}}
let wl=null;
async function wakeSync(){try{const want=wakeOn&&!au().paused&&navigator.wakeLock;
  if(want&&!wl){wl=await navigator.wakeLock.request('screen');wl.addEventListener('release',()=>{wl=null})}
  else if(!want&&wl){await wl.release();wl=null}}catch(e){}}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)wakeSync()});
function applyTheme(){let t=theme;if(t==='auto')t=matchMedia('(prefers-color-scheme: light)').matches?'light':'dark';
  document.documentElement.dataset.theme=t;setDyn(curCol);applyGQ();document.documentElement.style.setProperty('--fz',fz);
  const m=document.querySelector('meta[name=theme-color]');if(m)m.content=t==='light'?'#f6f4ef':'#0f1115'}
let offCount=0;
setInterval(async()=>{try{await fetch('/api/ping',{cache:'no-store'});offCount=0;$('#off').style.display='none'}catch(e){if(++offCount>=2)$('#off').style.display='block'}},5000);

/* ================= lyrics ================= */
async function fetchLyr(id){
  const d=await api('/api/lyrics/'+id);if(queue[qi]!==id)return;
  if(!d.type){lyr=null}
  else if(d.type==='lrc'){const L=[];d.text.split(/\r?\n/).forEach(line=>{const ts=[...line.matchAll(/\[(\d+):(\d+(?:\.\d+)?)\]/g)];const tx=line.replace(/\[[^\]]*\]/g,'').trim();ts.forEach(m=>L.push({t:+m[1]*60+ +m[2],x:tx}))});
    L.sort((a,b)=>a.t-b.t);lyr=L.length?{sync:true,L}:{sync:false,text:d.text.replace(/\[[^\]]*\]/g,'')}}
  else lyr={sync:false,text:d.text};
  drawLyr()}
let lyrEls=[];
function drawLyr(){const b=$('#lyr');b.style.display=lyrOn?'block':'none';if(!lyrOn)return;
  if(!lyr){b.textContent='متنی برای این آهنگ پیدا نشد.\n(فایل .lrc یا .txt هم‌نام آهنگ را کنارش بگذارید)';lyrEls=[];return}
  b.innerHTML=lyr.sync?lyr.L.map((l,i)=>`<div class="l" id="l${i}">${esc(l.x)||'♪'}</div>`).join(''):esc(lyr.text);
  lyrEls=lyr.sync?[...b.querySelectorAll('.l')]:[];lastL=-2}
let lastL=-1;
function lyrSync(c){if(!lyrOn||!lyr||!lyr.sync)return;let k=-1;for(let i=0;i<lyr.L.length;i++){if(lyr.L[i].t<=c)k=i;else break}
  if(k!==lastL){lastL=k;lyrEls.forEach((e,i)=>{const d=Math.abs(i-k);e.className='l'+(d===0?' on':d===1?' n1':d===2?' n2':'')});
    const e=lyrEls[k];if(e)e.scrollIntoView({block:'center',behavior:'smooth'})}}

/* ================= rendering ================= */
let LISTS={};
function rowHTML(t,i,ctx){
  const cur=queue[qi]===t.id;
  return `<div class="row${cur?' cur':''}" data-i="${i}" data-c="${ctx}" style="--d:${Math.min(i,14)*30}ms">${artHTML(t)}
  <div class="meta"><div class="t">${esc(t.title)}</div><div class="s">${esc(t.artist)} · ${esc(t.album)}${t.dur?' · '+fa(fmt(t.dur)):''}</div></div>
  <button class="ib${favs.has(t.id)?' on':''}" data-fav="${t.id}">${ic(favs.has(t.id)?'heartfill':'heart',19)}</button>
  <button class="ib" data-more="${t.id}" data-pl="${view&&view.pl||''}">${ic('more',19)}</button></div>`}
function trackList(arr,ctx,head){
  LISTS[ctx]=arr;
  if(!arr.length)return (head||'')+'<div class="empty">چیزی پیدا نشد.</div>';
  const shown=arr.slice(0,600);
  return (head||'')+`<div class="bar"><button class="pill pri" data-playall="${ctx}">${ic('play',14)} پخش همه</button><button class="pill" data-shufall="${ctx}">${ic('shuffle',14)} تصادفی</button><span class="pill">${fa(arr.length)} آهنگ</span></div>`+
   shown.map((t,i)=>rowHTML(t,i,ctx)).join('')+(arr.length>shown.length?`<div class="empty">برای دیدن بقیه جست‌وجو کنید (${fa(arr.length-shown.length)} آهنگ دیگر)</div>`:'')}
function group(key){const m=new Map();ALL.forEach(t=>{const k=t[key];if(!m.has(k))m.set(k,[]);m.get(k).push(t)});return [...m.entries()].sort((a,b)=>a[0].localeCompare(b[0],'fa'))}
function groupList(key){return group(key).filter(([k])=>!query||norm(k).includes(norm(query))).map(([k,v])=>
 `<div class="row" data-g="${key}" data-k="${esc(k)}"><div class="art" style="background:${artBg(k)}">${ic(key==='album'?'disc':'mic',22)}</div><div class="meta"><div class="t">${esc(k)}</div><div class="s">${fa(v.length)} آهنگ</div></div></div>`).join('')||'<div class="empty">چیزی پیدا نشد.</div>'}
function filtered(){const q=norm(query);return q?ALL.filter(t=>q.split(' ').every(w=>t._n.includes(w))):ALL}
const plTracks=p=>p.ids.map(i=>BY[i]).filter(Boolean);
function homeHTML(){
  const rec=hist.map(i=>BY[i]).filter(Boolean).slice(0,12);LISTS.home=rec;
  const albs=group('album').filter(([k])=>k&&k!=='نامشخص').slice(0,14);
  const analyzed=ALL.filter(t=>mood[t.id]&&mood[t.id].e!=null).length;
  const mp=[[8,'خواب'],[28,'تمرکز'],[55,'رانندگی'],[92,'ورزش']];
  const moodCard=ALL.length?`<div class="mood${moodSt.run?' run':''}" id="moodCard"><h3>${ic('sparkle',18)} پخش هوشمند</h3><div class="sub">حال‌وهوا را انتخاب کنید؛ برنامه از آهنگ‌های خودتان صفی نرم و مرتب می‌سازد.</div>
  <div class="mrow"><span>پرانرژی</span><span class="big" id="moodL">${moodLabel(moodV)}</span><span>آرام</span></div>
  <input type="range" id="moodR" min="0" max="100" value="${moodV}">
  <div class="chips">${mp.map(([v,l])=>`<button data-mp="${v}" class="${Math.abs(moodV-v)<10?'on':''}">${l}</button>`).join('')}</div>
  <div class="acts"><button class="pill pri" data-moodgo ${analyzed<3?'disabled style="opacity:.5"':''}>${ic('play',14)} بساز و پخش کن</button>
  <button class="pill" data-moodan>${moodSt.run?'توقف تحلیل':'تحلیل کتابخانه'}</button><span class="sub" id="moodS" style="margin:0">${moodStat(analyzed)}</span></div>
  <div class="pbar"><i id="moodP" style="width:${moodSt.total?moodSt.done/moodSt.total*100:0}%"></i></div></div>`:'';
  return `<div class="hero"><h2>${greet()}</h2><p>${fa(ALL.length)} آهنگ در کتابخانه‌ی شما</p><button class="pill" data-shufall="songs">${ic('shuffle',14)} پخش تصادفی همه</button></div>`+moodCard+
  (rec.length?`<div class="sect">ادامه‌ی پخش</div><div class="hs">${rec.map((t,i)=>`<div class="hc" data-hp="${i}" style="--d:${i*40}ms">${artHTML(t)}<div class="t">${esc(t.title)}</div><div class="s">${esc(t.artist)}</div></div>`).join('')}</div>`:'')+
  (albs.length?`<div class="sect">آلبوم‌ها</div><div class="hs">${albs.map(([k,v],i)=>`<div class="hc" data-g="album" data-k="${esc(k)}" style="--d:${i*40}ms">${artHTML(v[0])}<div class="t">${esc(k)}</div><div class="s">${fa(v.length)} آهنگ</div></div>`).join('')}</div>`:'')+
  `<div class="sect">همه‌ی آهنگ‌ها</div>`}
let lastKey='';
function render(){
  const inLib=LIBT.some(x=>x[0]===tab);if(inLib)lastLib=tab;
  $('#tabs').style.display=inLib?'flex':'none';
  $('#tabs').innerHTML=LIBT.map(([k,l])=>`<button data-tab="${k}" class="${tab===k&&!view?'on':''}">${l}</button>`).join('');
  $('#bnav').innerHTML=NAV.map(([k,l,i])=>`<button data-tab="${k==='lib'?lastLib:k}" class="${(k==='lib'?inLib:tab===k)?'on':''}">${ic(i,23)}<span>${l}</span></button>`).join('');
  const m=$('#main');let h='';
  if(!ALL.length&&!['settings','convert','playlists','videos'].includes(tab)){
    m.innerHTML=`<div class="empty">${scanning?'در حال جست‌وجوی آهنگ‌ها...':'هنوز آهنگی پیدا نشد.'}<br>${esc(SCANERR)}${SCANERR?'<br>به Pydroid اجازه‌ی دسترسی به حافظه بدهید.':''}<br><button class="pill pri" id="rescan" style="margin-top:10px">اسکن دوباره</button> <button class="pill" data-tab="settings" style="margin-top:10px">تنظیمات</button></div>`;fixRanges(m);return}
  if(view&&view.pl){
    const p=pls.find(x=>x.id===view.pl);if(!p){view=null;return render()}
    h=`<div class="bar"><button class="pill" id="vBack">${ic('back',14)} بازگشت</button><button class="pill" id="plRen">${ic('edit',14)} تغییر نام</button><button class="pill" id="plDel" style="color:var(--danger)">${ic('trash',14)} حذف فهرست</button></div><h3>${esc(p.name)}</h3>`+trackList(plTracks(p),'plv')
  }else if(view){
    h=`<div class="bar"><button class="pill" id="vBack">${ic('back',14)} بازگشت</button></div><h3>${esc(view.k)}</h3>`+trackList(ALL.filter(t=>t[view.key]===view.k),'view')
  }else if(tab==='songs')h=(query?'':homeHTML())+trackList(filtered(),'songs');
  else if(tab==='albums')h=groupList('album');
  else if(tab==='artists')h=groupList('artist');
  else if(tab==='playlists')h=`<div class="bar"><button class="pill pri" id="plNew">${ic('plus',14)} فهرست جدید</button></div>`+(pls.map(p=>`<div class="row" data-plopen="${p.id}"><div class="art" style="background:${artBg(p.name)}">${ic('playlist',22)}</div><div class="meta"><div class="t">${esc(p.name)}</div><div class="s">${fa(plTracks(p).length)} آهنگ</div></div></div>`).join('')||'<div class="empty">هنوز فهرستی نساخته‌اید.<br>از منوی ⋮ کنار هر آهنگ آن را به فهرست اضافه کنید.</div>');
  else if(tab==='favs')h=trackList(filtered().filter(t=>favs.has(t.id)),'favs');
  else if(tab==='recent')h=trackList(hist.map(i=>BY[i]).filter(Boolean),'recent');
  else if(tab==='queue')h=queue.length?trackList(queue.map(i=>BY[i]).filter(Boolean),'queue',`<div class="bar"><button class="pill" id="qSave">${ic('save',14)} ذخیره به‌عنوان فهرست</button><button class="pill" id="qClear" style="color:var(--danger)">خالی کردن صف</button></div>`):'<div class="empty">صف خالی است.</div>';
  else if(tab==='videos')h=videosHTML();
  else if(tab==='convert')h=convHTML();
  else if(tab==='settings')h=settingsHTML();
  const key=tab+'|'+JSON.stringify(view||null);m.classList.toggle('anim',key!==lastKey);lastKey=key;
  const st=m.scrollTop;m.innerHTML=h;m.scrollTop=st;fixRanges(m)}

/* ---------- settings ---------- */
function settingsHTML(){
  const seg=(items,cur,attr)=>`<div class="seg">${items.map(([k,l])=>`<button class="${String(cur)===String(k)?'on':''}" ${attr}="${k}">${l}</button>`).join('')}</div>`;
  const sw=(on,id,label)=>`<button class="swrow" id="${id}"><span>${label}</span><i class="sw${on?' on':''}"></i></button>`;
  return `<h3>ظاهر</h3>
  ${seg([['auto','خودکار'],['dark','تیره'],['light','روشن']],theme,'data-thm')}
  ${seg([[0.9,'کوچک'],[1,'معمولی'],[1.15,'بزرگ'],[1.3,'خیلی بزرگ']],fz,'data-fz')}
  <h3>کیفیت گرافیک</h3>
  ${seg([['high','بالا (سینمایی)'],['mid','متوسط'],['low','کم (سبک)']],gq,'data-gq')}
  <h3>پخش</h3>
  <div class="card">
    <div class="fld"><label>محو شدن بین آهنگ‌ها</label><select id="xfSel">${[0,2,4,6,8,12].map(v=>`<option value="${v}"${xfade===v?' selected':''}>${v?fa(v)+' ثانیه':'خاموش (بدون وقفه)'}</option>`).join('')}</select></div>
    ${sw(eq.on,'eqOpen','اکولایزر'+(eq.on?' (روشن)':'')+' — باز کردن تنظیمات')}
    <button class="swrow" id="fxOpen"><span>آزمایشگاه صدا: ۸D، اسلود، نایت‌کور، کارائوکه...</span>${ic('back',16)}</button>
    ${sw(wakeOn,'wakeT','روشن ماندن صفحه هنگام پخش')}
    ${sw(hap,'hapT','لرزش لمسی هنگام فشردن دکمه‌ها')}
  </div>
  <h3>پوشه‌های موسیقی</h3>
  <div class="card">
    ${FOLDERS.map((f,i)=>`<div class="dir"><div class="meta"><div class="path">${esc(f)}</div></div><button class="ib" data-rmf="${i}" style="color:var(--danger)">${ic('x',18)}</button></div>`).join('')}
    ${sw(ALLF,'allF','اسکن کل حافظه‌ی گوشی')}
  </div>
  <div class="bar"><button class="pill pri" id="addF">${ic('plus',14)} افزودن پوشه</button><button class="pill" id="rescan">اسکن دوباره</button></div>
  <div class="note">${TAGS?'':'توجه: mutagen نصب نیست؛ نام آهنگ‌ها از نام فایل خوانده می‌شود و جلد آلبوم نمایش داده نمی‌شود.<br>'}${fa(ALL.length)} آهنگ در کتابخانه</div>
  <h3>پخش پایدار در پس‌زمینه</h3>
  <div class="card"><div class="note">۱. تنظیمات اندروید ← برنامه‌ها ← Pydroid 3 ← باتری ← «بدون محدودیت».<br>
  ۲. Pydroid را در لیست برنامه‌های اخیر قفل کنید و آن را نبندید.<br>
  ۳. آهنگ فعلی و بعدی داخل حافظه‌ی کروم نگه داشته می‌شوند؛ اگر سرور لحظه‌ای متوقف شود، پخش قطع نمی‌شود.<br>
  ۴. اگر نوار قرمز «سرور متوقف شده» دیدید، Pydroid را باز کنید و دوباره اجرا کنید. صف و موقعیت پخش حفظ می‌شود.</div></div>
  <h3>داده‌ها</h3>
  <div class="card"><div class="note">علاقه‌مندی‌ها، فهرست‌ها، تاریخچه و تنظیمات روی خود گوشی ذخیره می‌شوند (با پاک شدن داده‌ی کروم از بین نمی‌روند):<div class="path">${esc(DATAP)}/state.json</div>
  ویرایش مشخصات و جلد آهنگ‌ها فقط داخل برنامه ذخیره می‌شود و فایل‌های موسیقی هرگز تغییر نمی‌کنند.</div></div>`}


/* ---------- Sound Lab (8D / slowed / nightcore / karaoke / reverb / visualizer) ---------- */
const FXP={none:['عادی',{speed:1,keep:true,rev:0,d8:false,kar:false,irt:'hall'}],
 d8:['۸D',{speed:1,keep:true,rev:.18,d8:true,kar:false,irt:'hall'}],
 slow:['اسلود + ریورب',{speed:.85,keep:false,rev:.55,d8:false,kar:false,irt:'dream'}],
 night:['نایت‌کور',{speed:1.25,keep:false,rev:0,d8:false,kar:false,irt:'hall'}],
 kar:['کارائوکه',{speed:1,keep:true,rev:.12,d8:false,kar:true,irt:'hall'}],
 hall:['سالن کنسرت',{speed:1,keep:true,rev:.42,d8:false,kar:false,irt:'hall'}]};
const fxNeedsGraph=()=>fx.kar||fx.d8||fx.rev>0||fx.viz;
function makeIR(type){const sec=type==='dream'?4:2.4,dec=type==='dream'?2.6:2.2,sr=ac.sampleRate,len=Math.floor(sr*sec),b=ac.createBuffer(2,len,sr);
  for(let c=0;c<2;c++){const d=b.getChannelData(c);for(let i=0;i<len;i++)d[i]=(Math.random()*2-1)*Math.pow(1-i/len,dec)}return b}
function buildFX(){
  const g=(v=1)=>{const n=ac.createGain();n.gain.value=v;return n};
  N.aG=g();N.kG=g(0);N.mixA=g();N.dryG=g();N.d8G=g(0);N.mixB=g();N.rvWet=g(0);N.rvDry=g();N.mixC=g();
  // normal + karaoke (centre-channel cancel, bass kept)
  N.fxIn.connect(N.aG);N.aG.connect(N.mixA);
  const sp=ac.createChannelSplitter(2),gL=g(.7),gR=g(-.7),kSum=g(),mL=g(.5),mR=g(.5),lp=ac.createBiquadFilter(),mg=ac.createChannelMerger(2);
  lp.type='lowpass';lp.frequency.value=150;
  N.fxIn.connect(sp);sp.connect(gL,0);sp.connect(gR,1);gL.connect(kSum);gR.connect(kSum);sp.connect(mL,0);sp.connect(mR,1);mL.connect(lp);mR.connect(lp);lp.connect(kSum);
  kSum.connect(mg,0,0);kSum.connect(mg,0,1);mg.connect(N.kG);N.kG.connect(N.mixA);
  // 8D rotation
  const mono=ac.createGain();mono.channelCount=1;mono.channelCountMode='explicit';
  N.pan=ac.createStereoPanner();N.lfo=ac.createOscillator();N.lfo.type='sine';const depth=g(.92);
  N.mixA.connect(N.dryG);N.dryG.connect(N.mixB);
  N.mixA.connect(mono);mono.connect(N.pan);N.pan.connect(N.d8G);N.d8G.connect(N.mixB);
  N.lfo.connect(depth);depth.connect(N.pan.pan);N.lfo.start();
  // reverb
  N.conv=ac.createConvolver();N.irType='';
  N.mixB.connect(N.rvDry);N.rvDry.connect(N.mixC);N.mixB.connect(N.conv);N.conv.connect(N.rvWet);N.rvWet.connect(N.mixC);
  N.an=ac.createAnalyser();N.an.fftSize=256;N.an.smoothingTimeConstant=.82;N.mixC.connect(N.an)}
function applyRate(){E.forEach(e=>{e.defaultPlaybackRate=fx.speed;e.playbackRate=fx.speed;e.preservesPitch=fx.keep;e.webkitPreservesPitch=fx.keep;e.mozPreservesPitch=fx.keep})}
function applyFX(){
  applyRate();if(!ac||!N.aG)return;
  N.aG.gain.value=fx.kar?0:1;N.kG.gain.value=fx.kar?1:0;
  N.dryG.gain.value=fx.d8?0:1;N.d8G.gain.value=fx.d8?1:0;N.lfo.frequency.value=1/Math.max(2,fx.d8s);
  N.rvWet.gain.value=fx.rev*1.1;N.rvDry.gain.value=1-.35*fx.rev;
  if(fx.rev>0&&N.irType!==fx.irt){N.conv.buffer=makeIR(fx.irt);N.irType=fx.irt}}
function fxLabel(){const a=[];if(fx.preset&&fx.preset!=='none'&&FXP[fx.preset])return FXP[fx.preset][0]+(fx.speed!==FXP[fx.preset][1].speed?' · '+fa(fx.speed.toFixed(2))+'×':'');
  if(fx.speed!==1)a.push(fa(fx.speed.toFixed(2))+'×');if(fx.rev>0)a.push('ریورب');if(fx.d8)a.push('۸D');if(fx.kar)a.push('کارائوکه');return a.join(' · ')}
function fxSave(){store.set('fx',fx);if(fxNeedsGraph()||fx.speed!==1)ensureGraph();applyFX();updateUI();vizLoop()}
function fxSheet(){
  const sw=(on,id,label)=>`<button class="swrow" id="${id}"><span>${label}</span><i class="sw${on?' on':''}"></i></button>`;
  sheet(`<div class="t" style="margin-bottom:6px;font-weight:700">آزمایشگاه صدا</div>
  <div class="bar">${Object.entries(FXP).map(([k,[l]])=>`<button class="pill${fx.preset===k?' on':''}" data-fxp="${k}">${l}</button>`).join('')}</div>
  <div class="eqr"><span>سرعت</span><input type="range" min="0.5" max="1.5" step="0.01" value="${fx.speed}" data-fxspeed><span id="fxsl">${fa(fx.speed.toFixed(2))}×</span></div>
  <div class="eqr"><span>ریورب</span><input type="range" min="0" max="100" step="1" value="${Math.round(fx.rev*100)}" data-fxrev><span id="fxrl">${fa(Math.round(fx.rev*100))}٪</span></div>
  <div class="eqr"><span>چرخش ۸D</span><input type="range" min="3" max="20" step="1" value="${fx.d8s}" data-fxd8s><span id="fxdl">${fa(fx.d8s)} ث</span></div>
  ${sw(fx.keep,'fxKeep','حفظ زیر و بمی هنگام تغییر سرعت')}
  ${sw(fx.d8,'fxD8','صدای سه‌بعدی ۸D (چرخش دور سر)')}
  ${sw(fx.kar,'fxKar','حذف صدای خواننده (کارائوکه)')}
  ${sw(fx.viz,'fxViz','نمایشگر طیف صدا')}
  <div class="note">نایت‌کور و اسلود با کم و زیاد شدن سرعت، زیر و بمی را هم تغییر می‌دهند. ۸D را با هدفون گوش کنید. کارائوکه روی آهنگ‌هایی که خواننده‌شان وسط میکس است بهتر کار می‌کند.</div>`)}
let vraf=0,vdata=null,vacc='#f6bb4b';
let vfs=0,GL=null,parts=[],beatAvg=0,lastBeat=0,bassS=0,lastT=0;
function initGL(){
  if(GL!==null)return GL;
  try{const c=$('#gl'),gl=c.getContext('webgl',{antialias:false,alpha:false,powerPreference:'low-power'});if(!gl)throw 0;
    const vs='attribute vec2 p;void main(){gl_Position=vec4(p,0.,1.);}';
    const fs=`precision mediump float;uniform vec2 r;uniform float t;uniform float b;uniform vec3 c1;uniform vec3 c2;
float h(vec2 p){return fract(sin(dot(p,vec2(127.1,311.7)))*43758.5453);}
float n(vec2 p){vec2 i=floor(p),f=fract(p);f=f*f*(3.-2.*f);return mix(mix(h(i),h(i+vec2(1.,0.)),f.x),mix(h(i+vec2(0.,1.)),h(i+vec2(1.,1.)),f.x),f.y);}
float fbm(vec2 p){float v=0.,a=.5;for(int i=0;i<4;i++){v+=a*n(p);p*=2.02;a*=.5;}return v;}
void main(){vec2 uv=gl_FragCoord.xy/r;vec2 p=uv*vec2(r.x/r.y,1.)*1.7;float s=t*.11;
 vec2 q=vec2(fbm(p+s),fbm(p+vec2(5.2,1.3)-s));
 vec2 w=vec2(fbm(p+3.*q+vec2(1.7,9.2)+s*.7),fbm(p+3.*q+vec2(8.3,2.8)-s*.6));
 float f=fbm(p+3.*w+b*.9);
 vec3 col=mix(c1,c2,clamp(f*1.5,0.,1.));
 col+=c1*pow(f,3.)*(.4+b*.9);
 float vg=smoothstep(1.15,.15,length(uv-vec2(.5,.45)));
 col*=(.30+.70*f)*(.65+.35*vg);
 gl_FragColor=vec4(col,1.);}`;
    const sh=(type,src)=>{const s=gl.createShader(type);gl.shaderSource(s,src);gl.compileShader(s);if(!gl.getShaderParameter(s,gl.COMPILE_STATUS))throw gl.getShaderInfoLog(s);return s};
    const pr=gl.createProgram();gl.attachShader(pr,sh(gl.VERTEX_SHADER,vs));gl.attachShader(pr,sh(gl.FRAGMENT_SHADER,fs));gl.linkProgram(pr);
    if(!gl.getProgramParameter(pr,gl.LINK_STATUS))throw 'link';
    gl.useProgram(pr);const buf=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,buf);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,3,-1,-1,3]),gl.STATIC_DRAW);
    const loc=gl.getAttribLocation(pr,'p');gl.enableVertexAttribArray(loc);gl.vertexAttribPointer(loc,2,gl.FLOAT,false,0,0);
    const U=n=>gl.getUniformLocation(pr,n);GL={gl,c,u:{r:U('r'),t:U('t'),b:U('b'),c1:U('c1'),c2:U('c2')}}
  }catch(e){GL=false}
  return GL}
function glFrame(t,bass){
  const G=initGL();if(!G)return;const sc=.4,w=Math.max(2,Math.round(G.c.clientWidth*sc)),hh=Math.max(2,Math.round(G.c.clientHeight*sc));
  if(G.c.width!==w||G.c.height!==hh){G.c.width=w;G.c.height=hh;G.gl.viewport(0,0,w,hh)}
  for(let k=0;k<2;k++)for(let i=0;i<3;i++)GLC.c[k][i]+=(GLC.t[k][i]-GLC.c[k][i])*.05;
  const gl=G.gl;gl.uniform2f(G.u.r,w,hh);gl.uniform1f(G.u.t,t);gl.uniform1f(G.u.b,bass);gl.uniform3fv(G.u.c1,GLC.c[0]);gl.uniform3fv(G.u.c2,GLC.c[1]);gl.drawArrays(gl.TRIANGLES,0,3)}
function applyGQ(){const f=$('#full');if(!f)return;document.body.classList.toggle('lite',gq==='low');const light=document.documentElement.dataset.theme==='light';
  f.classList.toggle('gl',gq==='high'&&!light&&initGL()!==false);['high','mid','low'].forEach(x=>f.classList.toggle('gq-'+x,gq===x))}
function vizLoop(){
  cancelAnimationFrame(vraf);const c=$('#viz');if(!c)return;
  if(!$('#full').classList.contains('show')||document.hidden)return;
  const dpr=Math.min(2,window.devicePixelRatio||1),w=c.clientWidth;if(!w)return;if(c.width!==Math.round(w*dpr)){c.width=c.height=Math.round(w*dpr)}
  const g=c.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,w,w);
  if(gq!=='high'&&(vfs^=1)){vraf=requestAnimationFrame(vizLoop);return}
  const playing=!au().paused;let d=null;
  if(fx.viz&&ac&&N.an){vdata=vdata||new Uint8Array(N.an.frequencyBinCount);N.an.getByteFrequencyData(vdata);d=vdata}
  const cx=w/2,r0=w*.34+9,maxL=w*.5-r0-3,n=gq==='low'?56:84,t=performance.now()/1000,dt=Math.min(.05,t-(lastT||t));lastT=t;
  let bass=0;if(d&&playing){for(let i=0;i<5;i++)bass+=d[i];bass=bass/5/255}
  bassS+=(bass-bassS)*.3;$('#stage').style.setProperty('--bass',(bassS*bassS).toFixed(3));
  if(gq==='high'&&$('#full').classList.contains('gl'))glFrame(t,bassS);
  g.lineCap='round';g.lineWidth=Math.max(2.6,w*.008);g.strokeStyle=dynCss;
  for(let i=0;i<n;i++){const half=n/2,k=i<half?i:n-1-i;let v;
    if(d&&playing){const idx=Math.min(d.length-1,Math.floor(Math.pow(k/half,1.55)*d.length*.75)+1);v=Math.max(.05,d[idx]/255)}
    else v=.06+.035*Math.sin(t*1.8+i*.45);
    const L=3+v*maxL,a=(i/n)*Math.PI*2-Math.PI/2,ca=Math.cos(a),sa=Math.sin(a);
    g.globalAlpha=.32+v*.68;g.beginPath();g.moveTo(cx+ca*r0,cx+sa*r0);g.lineTo(cx+ca*(r0+L),cx+sa*(r0+L));g.stroke()}
  if(gq!=='low'){
    beatAvg=beatAvg*.94+bass*.06;
    if(playing&&bass>.3&&bass>beatAvg*1.3&&t-lastBeat>.2){lastBeat=t;const cnt=gq==='high'?9:5;
      for(let i=0;i<cnt&&parts.length<140;i++){const a=Math.random()*Math.PI*2,sp=40+Math.random()*90;parts.push({x:cx+Math.cos(a)*(r0+4),y:cx+Math.sin(a)*(r0+4),vx:Math.cos(a)*sp,vy:Math.sin(a)*sp,l:1,s:1.4+Math.random()*2.6})}}
    g.fillStyle=dynCss;
    for(let i=parts.length-1;i>=0;i--){const p=parts[i];p.x+=p.vx*dt;p.y+=p.vy*dt;p.vx*=.985;p.vy*=.985;p.l-=dt*1.1;if(p.l<=0){parts.splice(i,1);continue}
      g.globalAlpha=Math.max(0,p.l)*.9;g.beginPath();g.arc(p.x,p.y,p.s*(.5+p.l*.5),0,6.283);g.fill()}}
  vraf=requestAnimationFrame(vizLoop)}
/* waveform seek bar */
let wfPeaks=null,wfId='',wfRaf=0;const peakCache={};
function pseudoPeaks(id,n=90){let x=0;for(const c of String(id))x=(x*31+c.charCodeAt(0))>>>0;const a=[];for(let i=0;i<n;i++){x=(x*1664525+1013904223)>>>0;const r=(x>>>8)/16777216;a.push(.16+.46*r*(.65+.35*Math.sin(i/8)))}return a}
function wfSchedule(){if(!wfRaf)wfRaf=requestAnimationFrame(drawWF)}
function drawWF(){
  wfRaf=0;const c=$('#wf');if(!c||!$('#full').classList.contains('show'))return;
  const w=c.clientWidth,hh=c.clientHeight;if(!w)return;const dpr=Math.min(2,window.devicePixelRatio||1);
  if(c.width!==Math.round(w*dpr)){c.width=Math.round(w*dpr);c.height=Math.round(hh*dpr)}
  const g=c.getContext('2d');g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,w,hh);
  const pk0=wfPeaks||pseudoPeaks(queue[qi]||'x'),n=Math.min(62,pk0.length),pk=Array.from({length:n},(_,i)=>pk0[Math.floor(i*pk0.length/n)]),gap=3,bw=(w-gap*(n-1))/n,prog=$('#seek').value/1000;
  for(let i=0;i<n;i++){const x=i*(bw+gap),bh=Math.max(3.5,pk[i]*hh),y=(hh-bh)/2,pl=(i+.5)/n<=prog;
    g.globalAlpha=pl?1:(wfPeaks?.38:.22);g.fillStyle=pl?dynCss:muteCss;g.beginPath();if(g.roundRect)g.roundRect(x,y,bw,bh,bw/2);else g.rect(x,y,bw,bh);g.fill()}
  // playhead
  const px=Math.max(1,Math.min(w-1,prog*w));g.globalAlpha=1;g.fillStyle='#fff';g.fillRect(px-1,2,2,hh-4)}
async function computePeaks(id,blob){
  if(peakCache[id]){wfPeaks=peakCache[id];wfSchedule();return}
  if(gq==='low'||!blob||blob.size>16*1024*1024)return;
  try{const AC=window.OfflineAudioContext||window.webkitOfflineAudioContext;if(!AC)return;const oc=new AC(1,2,22050);
    const buf=await oc.decodeAudioData(await blob.arrayBuffer());const ch=buf.getChannelData(0),n=90,step=Math.max(1,Math.floor(ch.length/n)),stride=Math.max(1,step>>6),pk=[];let mx=0;
    for(let i=0;i<n;i++){let m=0;for(let j=i*step;j<(i+1)*step&&j<ch.length;j+=stride){const v=Math.abs(ch[j]);if(v>m)m=v}pk.push(m);if(m>mx)mx=m}
    const nrm=pk.map(v=>.14+.86*Math.pow(v/(mx||1),.75));peakCache[id]=nrm;if(wfId===id){wfPeaks=nrm;wfSchedule()}}catch(e){}}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)vizLoop()});

/* ---------- equalizer ---------- */
function eqSheet(){
  sheet(`<div class="t" style="margin-bottom:8px;font-weight:700">اکولایزر</div>
  <div class="bar"><button class="pill${eq.on?' on':''}" data-eqon>${eq.on?'روشن':'خاموش'}</button>${Object.entries(PRESETS).map(([k,[l]])=>`<button class="pill${eq.preset===k?' on':''}" data-eqp="${k}">${l}</button>`).join('')}</div>
  <div class="eqr"><span>پیش‌تقویت</span><input type="range" min="-12" max="12" step="0.5" value="${eq.pre}" data-eqpre><span id="eqpl">${eq.pre} dB</span></div>
  ${FREQS.map((f,i)=>`<div class="eqr"><span>${FL[i]}</span><input type="range" min="-12" max="12" step="0.5" value="${eq.bands[i]}" data-eqb="${i}"><span id="eql${i}">${eq.bands[i]} dB</span></div>`).join('')}
  <div class="note">محدودکننده‌ی خودکار از بریده شدن صدا جلوگیری می‌کند.</div>`)}
function eqSave(){store.set('eq',eq);applyEQ();updateUI()}

/* ---------- videos (separate from music) ---------- */
function videosHTML(){
  if(!cv.videos)return '<h3>ویدیوها</h3><div class="empty">در حال جست‌وجوی ویدیوها...</div>';
  const shown=cvShown(),part=shown.slice(0,300);
  let h=`<h3>ویدیوها</h3><div class="bar"><button class="pill" id="cvRescan">اسکن دوباره</button><span class="pill">${fa(shown.length)} ویدیو</span></div>`;
  h+=part.map(v=>`<div class="row" data-vid="${v.id}"><div class="art" style="background:${artBg(v.name)}">${ic('video',22)}</div><div class="meta"><div class="t">${esc(v.name)}</div><div class="s">${esc(v.dir)} · ${fa(sz(v.size))}</div></div><button class="ib" data-cv1="${esc(v.path)}" title="تبدیل به موزیک">${ic('convert',19)}</button></div>`).join('');
  if(shown.length>part.length)h+=`<div class="empty">برای دیدن بقیه جست‌وجو کنید (${fa(shown.length-part.length)} ویدیوی دیگر)</div>`;
  if(!cv.videos.length&&!cv.scanning)h+='<div class="empty">ویدیویی در حافظه‌ی گوشی پیدا نشد.</div>';
  return h}
function playVideo(id){
  const v=(cv.videos||[]).find(x=>x.id===id);if(!v)return;
  au().pause();const vp=$('#vp');vp.src='/video/'+v.id+'.'+v.ext;$('#vidT').textContent=v.name;$('#vid').classList.add('show');
  vp.play().catch(()=>{});vp.onerror=()=>toast('این ویدیو در کروم پخش نمی‌شود (کدک پشتیبانی‌نشده)')}
function stopVideo(){const vp=$('#vp');if(!vp)return;vp.pause();vp.removeAttribute('src');vp.load();$('#vid').classList.remove('show')}

/* ---------- video -> music ---------- */
let cv={videos:null,scanning:false,sel:new Set()},jobs=[],jobsTimer=null,cvOpt={fmt:'auto',kbps:192,start:'',end:''},dl={url:'',pl:false};
const sz=n=>n>1048576?(n/1048576).toFixed(1)+' MB':Math.max(1,Math.round(n/1024))+' KB';
async function convLoad(rescan){
  if(rescan)await api('/api/videos/rescan',{});
  const r=await api('/api/videos');cv.videos=r.videos;cv.scanning=r.scanning;
  if((tab==='convert'||tab==='videos')&&!view)render();
  if(r.scanning)setTimeout(()=>convLoad(false),1200)}
function jobText(j){return j.state==='queued'?'در صف':j.state==='running'?'در حال تبدیل... '+fa(j.pct)+'٪':j.state==='done'?'✓ ذخیره شد: '+j.out:'✗ '+(j.msg||'خطا')}
function cvShown(){const q=norm(query);let v=cv.videos||[];return q?v.filter(x=>q.split(' ').every(w=>norm(x.name+' '+x.dir).includes(w))):v}
function convHTML(){
  let h='<h3>دانلود از لینک</h3>';
  h+=`<div class="card"><div class="fld"><input id="dlUrl" placeholder="لینک ویدیو یا آهنگ را اینجا بچسبانید" dir="ltr" value="${esc(dl.url)}"></div>
  <button class="swrow" id="dlPl"><span>دانلود کل فهرست پخش (حداکثر ۵۰ مورد)</span><i class="sw${dl.pl?' on':''}"></i></button>
  <div class="bar"><button class="pill pri" id="dlAudio">${ic('music',14)} دانلود صدا</button><button class="pill" id="dlVideo">${ic('video',14)} دانلود ویدیو</button><button class="pill" id="dlUpd">به‌روزرسانی yt-dlp</button></div>
  <div class="note">با ابزار متن‌باز yt-dlp انجام می‌شود (بار اول نصب می‌شود و اینترنت لازم است). فقط محتوایی را دانلود کنید که اجازه‌ی دانلودش را دارید؛ مسئولیت آن با شماست. صدا در Music/DARIAN Downloads و ویدیو در Movies/DARIAN Downloads ذخیره می‌شود. اگر یک سایت کار نکرد، ابتدا «به‌روزرسانی yt-dlp» را بزنید.</div></div>
  <h3>تبدیل ویدیو به موزیک</h3>`;
  const recent=jobs.slice().reverse().slice(0,6);
  if(recent.length)h+=recent.map(j=>`<div class="dir"><div class="meta"><div class="t">${esc(j.name)}</div><div class="s" style="${j.state==='error'?'color:var(--danger);white-space:normal;overflow:visible;text-overflow:clip;word-break:break-word;user-select:text':''}">${esc(jobText(j))}</div></div></div>`).join('')+'<div class="note">فایل‌های تبدیل‌شده در پوشه‌ی «DARIAN Converted» داخل Music ذخیره و به کتابخانه اضافه می‌شوند.</div>';
  h+=`<h3>گزینه‌ها</h3><div class="card">
  <div class="fld"><label>قالب خروجی</label><select id="cvFmt">
    <option value="auto"${cvOpt.fmt==='auto'?' selected':''}>خودکار (بدون افت کیفیت)</option>
    <option value="m4a"${cvOpt.fmt==='m4a'?' selected':''}>M4A (AAC)</option>
    <option value="mp3"${cvOpt.fmt==='mp3'?' selected':''}>MP3 (نیاز به ffmpeg)</option></select></div>
  <div class="fld"><label>کیفیت</label><select id="cvKbps">${[128,192,256,320].map(k=>`<option value="${k}"${cvOpt.kbps===k?' selected':''}>${fa(k)} kbps</option>`).join('')}</select></div>
  <div class="fld"><label>برش (اختیاری)</label><input id="cvStart" placeholder="شروع مثلا 1:30" value="${esc(cvOpt.start)}" inputmode="text" dir="ltr"><input id="cvEnd" placeholder="پایان مثلا 3:45" value="${esc(cvOpt.end)}" dir="ltr"></div>
  <div class="note">برش و قالب «خودکار/M4A» برای ویدیوهای MP4 بدون ffmpeg و بدون افت کیفیت انجام می‌شود. MP3 و ویدیوهای MKV/WebM به ffmpeg نیاز دارند. برش روی همه‌ی ویدیوهای انتخاب‌شده اعمال می‌شود.</div></div>`;
  if(!cv.videos)return h+'<div class="empty">در حال جست‌وجوی ویدیوها...</div>';
  const list=cv.videos,shown=cvShown(),part=shown.slice(0,400);
  h+=`<div class="bar"><button class="pill pri" id="cvSel">تبدیل انتخاب‌شده (${fa(cv.sel.size)})</button><button class="pill" id="cvAll">انتخاب همه (${fa(shown.length)})</button><button class="pill" id="cvNone">پاک کردن انتخاب</button><button class="pill" id="cvRescan">اسکن دوباره</button></div>`;
  h+=`<div class="note">${cv.scanning?'در حال جست‌وجو... ':''}${fa(list.length)} ویدیو در گوشی پیدا شد</div>`;
  h+=part.map(v=>`<div class="dir" data-cvv="${esc(v.path)}"><span style="color:var(--acc)">${ic(cv.sel.has(v.path)?'sqon':'sqoff',24)}</span><div class="meta"><div class="t">${esc(v.name)}</div><div class="s">${esc(v.dir)} · ${fa(sz(v.size))}</div></div></div>`).join('');
  if(shown.length>part.length)h+=`<div class="empty">برای دیدن بقیه جست‌وجو کنید (${fa(shown.length-part.length)} ویدیوی دیگر)</div>`;
  if(!list.length&&!cv.scanning)h+='<div class="empty">ویدیویی در حافظه‌ی گوشی پیدا نشد.<br>اگر دسترسی به حافظه داده نشده، به Pydroid اجازه‌ی دسترسی بدهید.</div>';
  return h}
function parseTime(s){s=String(s||'').trim().replace(/[۰-۹]/g,d=>d.charCodeAt(0)-1776).replace(/[٠-٩]/g,d=>d.charCodeAt(0)-1632).replace('٫','.');if(!s)return null;
  const p=s.split(':').map(Number);if(p.length>3||p.some(x=>isNaN(x)||x<0))return NaN;return p.reduce((a,b)=>a*60+b,0)}
async function dlStart(kind){
  const url=(dl.url||'').trim();if(!url)return toast('لینک را وارد کنید');
  const r=await api('/api/download',{url,kind,pl:dl.pl});if(!r.ok)return toast(r.error||'خطا');
  dl.url='';toast('دانلود در صف قرار گرفت');render();jobsPoll()}
async function convStart(paths){
  if(!paths.length)return toast('ویدیویی انتخاب نشده');
  const st=parseTime(cvOpt.start),en=parseTime(cvOpt.end);
  if(Number.isNaN(st)||Number.isNaN(en))return toast('زمان برش را مثل 1:30 بنویسید');
  if(st!=null&&en!=null&&en<=st)return toast('زمان پایان باید بعد از شروع باشد');
  const r=await api('/api/convert',{paths,fmt:cvOpt.fmt,kbps:cvOpt.kbps,start:st,end:en});cv.sel=new Set();
  toast(fa(r.added)+' ویدیو در صف تبدیل رفت');render();jobsPoll()}
let lastJobsSig='';
async function jobsPoll(){
  clearTimeout(jobsTimer);
  const r=await api('/api/jobs');jobs=r.jobs;const sig=JSON.stringify(jobs);
  const typing=document.activeElement&&document.activeElement.closest&&document.activeElement.closest('#main')&&['INPUT','SELECT'].includes(document.activeElement.tagName);
  if(tab==='convert'&&!view&&sig!==lastJobsSig&&!typing)render();lastJobsSig=sig;
  if(r.active)jobsTimer=setTimeout(jobsPoll,1000);else if(jobs.length&&jobsPoll.was){toast('کار تمام شد');setTimeout(poll,1500);cv.videos=null;if(tab==='videos'||tab==='convert')setTimeout(()=>convLoad(false),2500)}
  jobsPoll.was=r.active}

/* ---------- sheets ---------- */
function sheet(html){$('#sheet').innerHTML=html;fixRanges($('#sheet'));$('#sheet').classList.add('show');$('#back').classList.add('show')}
function closeSheet(){$('#sheet').classList.remove('show');$('#back').classList.remove('show')}
$('#back').onclick=closeSheet;
function trackMenu(id,plId){
  const t=BY[id];
  sheet(`<div class="t" style="margin-bottom:6px">${esc(t.title)}</div>
  <button class="opt" data-a="playnext" data-id="${id}">پخش بعدی</button>
  <button class="opt" data-a="enqueue" data-id="${id}">افزودن به انتهای صف</button>
  <button class="opt" data-a="addpl" data-id="${id}">افزودن به فهرست پخش...</button>
  ${plId?`<button class="opt" data-a="rmpl" data-id="${id}" data-pl="${plId}">حذف از این فهرست</button>`:''}
  <button class="opt" data-a="fav" data-id="${id}">${favs.has(id)?'حذف از علاقه‌مندی':'افزودن به علاقه‌مندی'}</button>
  <button class="opt" data-a="edit" data-id="${id}">ویرایش مشخصات و جلد</button>
  ${queue.includes(id)?`<button class="opt" data-a="unq" data-id="${id}">حذف از صف</button>`:''}
  <div class="s" style="margin-top:8px;direction:ltr;text-align:left">${esc(t.ext.toUpperCase())} · ${(t.size/1048576).toFixed(1)} MB</div>`)}
function plPicker(id){
  sheet(`<div class="t" style="margin-bottom:6px">افزودن به فهرست پخش</div>`+pls.map(p=>`<button class="opt" data-addpl="${p.id}" data-id="${id}">${ic('playlist',18)} ${esc(p.name)} (${fa(p.ids.length)})</button>`).join('')+`<button class="opt" data-addpl="new" data-id="${id}" style="color:var(--acc)">${ic('plus',18)} فهرست جدید</button>`)}
function editSheet(id){
  const t=BY[id];
  sheet(`<div class="t" style="margin-bottom:6px">ویرایش مشخصات</div>
  <div class="fld"><label>نام آهنگ</label><input id="edT" value="${esc(t.title)}"></div>
  <div class="fld"><label>خواننده</label><input id="edA" value="${esc(t.artist)}"></div>
  <div class="fld"><label>آلبوم</label><input id="edB" value="${esc(t.album)}"></div>
  <div class="bar"><label class="pill" style="cursor:pointer">${ic('image',14)} انتخاب جلد<input type="file" id="edF" accept="image/*" hidden></label><button class="pill" data-edcv="del" data-id="${id}">حذف جلد</button></div>
  <div class="bar"><button class="pill pri" data-edsave="${id}">ذخیره</button><button class="pill" data-edreset="${id}">بازگشت به اصلی</button></div>
  <div class="note">فایل موسیقی تغییر نمی‌کند؛ ویرایش فقط داخل DARIAN ذخیره می‌شود.</div>`);
  $('#edF').onchange=async e=>{const f=e.target.files[0];if(!f)return;
    const r=await fetch('/api/cover/'+id,{method:'POST',headers:{'Content-Type':f.type||'image/jpeg'},body:f});const j=await r.json();
    if(j.error)return toast(j.error);(over[id]=over[id]||{}).cv=Date.now();store.set('over',over);toast('جلد ذخیره شد');updateUI();render()}}
function sleepMenu(){sheet(`<div class="t" style="margin-bottom:6px">تایمر خواب</div>`+[15,30,45,60,90].map(m=>`<button class="opt" data-sl="${m}">${fa(m)} دقیقه</button>`).join('')+(sleepEnd?`<button class="opt" data-sl="0" style="color:var(--danger)">لغو تایمر</button>`:''))}
function setSleep(m){sleepEnd=m?Date.now()+m*60000:0;closeSheet();updateUI();toast(m?'تایمر خواب: '+fa(m)+' دقیقه':'تایمر لغو شد')}
async function folderPicker(path){
  const d=await api('/api/ls?path='+encodeURIComponent(path||''));
  sheet(`<div class="t">انتخاب پوشه</div><div class="path">${esc(d.path)}</div>
  <div class="bar"><button class="pill pri" data-pick="${esc(d.path)}">${ic('check',14)} انتخاب این پوشه (${fa(d.audio)} آهنگ)</button></div>
  ${d.parent?`<div class="dir" data-go="${esc(d.parent)}">${ic('up',16)} بالا</div>`:''}
  ${(d.dirs||[]).map(n=>`<div class="dir" data-go="${esc(d.path.replace(/\/$/,'')+'/'+n)}">${ic('folder',16)} ${esc(n)}</div>`).join('')}${d.error?`<div class="empty">${esc(d.error)}</div>`:''}`)}
const newPlId=()=>'p'+Date.now().toString(36)+Math.random().toString(36).slice(2,5);
function savePl(){store.set('playlists',pls)}
function createPl(ids){const n=prompt('نام فهرست پخش:');if(!n||!n.trim())return null;const p={id:newPlId(),name:n.trim().slice(0,60),ids:ids||[]};pls.push(p);savePl();return p}

/* ================= events ================= */
document.addEventListener('click',async e=>{
  const g=s=>e.target.closest(s);let el;
  if(el=g('[data-fav]')){e.stopPropagation();const id=el.dataset.fav;favs.has(id)?favs.delete(id):favs.add(id);store.set('favs',[...favs]);render();updateUI();return}
  if(el=g('[data-more]')){e.stopPropagation();return trackMenu(el.dataset.more,el.dataset.pl)}
  if(el=g('[data-mp]')){moodV=+el.dataset.mp;store.set('moodv',moodV);return render()}
  if(g('[data-moodgo]'))return moodBuild();
  if(g('[data-moodan]'))return moodRun();
  if(el=g('[data-playall]')){const a=LISTS[el.dataset.playall];shuffle=false;store.set('shuf',false);return setQueue(a.map(t=>t.id),0)}
  if(el=g('[data-shufall]')){const a=LISTS[el.dataset.shufall].map(t=>t.id);shuffle=true;store.set('shuf',true);return setQueue(a,Math.floor(Math.random()*a.length))}
  if(el=g('.row[data-i]')){const a=LISTS[el.dataset.c],i=+el.dataset.i;if(el.dataset.c==='queue')return playIdx(i);return setQueue(a.map(t=>t.id),i)}
  if(el=g('[data-hp]')){return setQueue(LISTS.home.map(t=>t.id),+el.dataset.hp)}
  if(el=g('[data-g]')){view={key:el.dataset.g,k:el.dataset.k};return render()}
  if(el=g('[data-plopen]')){view={pl:el.dataset.plopen};return render()}
  if(el=g('[data-tab]')){tab=el.dataset.tab;view=null;store.set('tab',tab);if(tab==='convert'){if(!cv.videos)convLoad(false);jobsPoll()}if(tab==='videos'&&!cv.videos)convLoad(false);if(tab==='settings')load();return render()}
  if(g('#vBack')){view=null;return render()}
  if(g('#plNew')){const p=createPl();if(p){view={pl:p.id}}return render()}
  if(g('#plRen')){const p=pls.find(x=>x.id===view.pl);const n=prompt('نام جدید:',p.name);if(n&&n.trim()){p.name=n.trim().slice(0,60);savePl()}return render()}
  if(g('#plDel')){const p=pls.find(x=>x.id===view.pl);if(confirm('فهرست «'+p.name+'» حذف شود؟ (آهنگ‌ها پاک نمی‌شوند)')){pls=pls.filter(x=>x.id!==p.id);savePl();view=null}return render()}
  if(g('#qSave')){const p=createPl(queue.slice());if(p){toast('فهرست ساخته شد')}return render()}
  if(g('#qClear')){queue=[];qi=-1;au().pause();store.set('queue',queue);store.set('qi',qi);updateUI();return render()}
  if(el=g('[data-a]')){const id=el.dataset.id,a=el.dataset.a;
    if(a==='addpl')return plPicker(id);
    if(a==='edit')return editSheet(id);
    if(a==='rmpl'){const p=pls.find(x=>x.id===el.dataset.pl);if(p){p.ids=p.ids.filter(x=>x!==id);savePl()}}
    if(a==='playnext'){const cur=queue[qi];queue=queue.filter(x=>x!==id);qi=cur?queue.indexOf(cur):-1;queue.splice(qi+1,0,id);toast('بعد از این آهنگ پخش می‌شود');preloadNext()}
    if(a==='enqueue'){const cur=queue[qi];queue=queue.filter(x=>x!==id);queue.push(id);qi=cur?queue.indexOf(cur):qi;toast('به صف اضافه شد');preloadNext()}
    if(a==='fav'){favs.has(id)?favs.delete(id):favs.add(id);store.set('favs',[...favs])}
    if(a==='unq'){const cur=queue[qi];queue=queue.filter(x=>x!==id);qi=cur?queue.indexOf(cur):-1;if(cur===id){au().pause()}}
    if(!queue.length)qi=-1;store.set('queue',queue);store.set('qi',qi);closeSheet();render();updateUI();return}
  if(el=g('[data-addpl]')){const id=el.dataset.id;let p;
    if(el.dataset.addpl==='new'){p=createPl([id]);closeSheet();if(p)toast('فهرست ساخته شد');return render()}
    p=pls.find(x=>x.id===el.dataset.addpl);if(p&&!p.ids.includes(id)){p.ids.push(id);savePl()}closeSheet();toast('به فهرست اضافه شد');return render()}
  if(el=g('[data-edsave]')){const id=el.dataset.edsave,o=over[id]=over[id]||{};o.title=$('#edT').value.trim();o.artist=$('#edA').value.trim();o.album=$('#edB').value.trim();
    store.set('over',over);closeSheet();toast('ذخیره شد');return load().then(()=>updateUI())}
  if(el=g('[data-edreset]')){const id=el.dataset.edreset,cvv=(over[id]||{}).cv;delete over[id];if(cvv)await fetch('/api/cover/'+id+'?del=1',{method:'POST',body:'{}'});store.set('over',over);closeSheet();toast('به حالت اصلی برگشت');return load().then(()=>updateUI())}
  if(el=g('[data-edcv]')){const id=el.dataset.id;await fetch('/api/cover/'+id+'?del=1',{method:'POST',body:'{}'});(over[id]=over[id]||{}).cv=Date.now();store.set('over',over);toast('جلد حذف شد');updateUI();return render()}
  if(el=g('[data-sl]'))return setSleep(+el.dataset.sl);
  if(el=g('[data-thm]')){theme=el.dataset.thm;store.set('theme',theme);applyTheme();return render()}
  if(el=g('[data-gq]')){gq=el.dataset.gq;store.set('gq',gq);applyGQ();vizLoop();return render()}
  if(g('#hapT')){hap=!hap;store.set('hap',hap);return render()}
  if(el=g('[data-fz]')){fz=+el.dataset.fz;store.set('fz',fz);applyTheme();return render()}
  if(g('#eqOpen')||g('#bEq'))return eqSheet();
  if(g('#bFx')||g('#fxOpen'))return fxSheet();
  if(el=g('[data-fxp]')){const k=el.dataset.fxp;Object.assign(fx,FXP[k][1],{preset:k});fxSave();return fxSheet()}
  if(g('#fxKeep')){fx.keep=!fx.keep;fx.preset='custom';fxSave();return fxSheet()}
  if(g('#fxD8')){fx.d8=!fx.d8;fx.preset='custom';fxSave();return fxSheet()}
  if(g('#fxKar')){fx.kar=!fx.kar;fx.preset='custom';fxSave();return fxSheet()}
  if(g('#fxViz')){fx.viz=!fx.viz;fxSave();return fxSheet()}
  if(g('[data-eqon]')){eq.on=!eq.on;if(eq.on)ensureGraph();eqSave();return eqSheet()}
  if(el=g('[data-eqp]')){eq.preset=el.dataset.eqp;eq.bands=PRESETS[eq.preset][1].slice();if(!eq.on){eq.on=true;ensureGraph()}eqSave();return eqSheet()}
  if(g('#wakeT')){wakeOn=!wakeOn;store.set('wake',wakeOn);wakeSync();return render()}
  if(g('#allF')){ALLF=!ALLF;await api('/api/folders',{folders:FOLDERS,all:ALLF});toast('در حال اسکن...');setTimeout(poll,600);return}
  if(g('#addF'))return folderPicker('');
  if(el=g('[data-go]'))return folderPicker(el.dataset.go);
  if(el=g('[data-pick]')){const f=el.dataset.pick;if(!FOLDERS.includes(f))FOLDERS.push(f);await api('/api/folders',{folders:FOLDERS});closeSheet();toast('در حال اسکن...');setTimeout(poll,600);return}
  if(el=g('[data-rmf]')){FOLDERS.splice(+el.dataset.rmf,1);await api('/api/folders',{folders:FOLDERS});toast('در حال اسکن...');setTimeout(poll,600);return}
  if(g('#rescan')){await api('/api/rescan',{});toast('در حال اسکن...');setTimeout(poll,600);return}
  if(el=g('[data-cv1]')){e.stopPropagation();return convStart([el.dataset.cv1])}
  if(el=g('[data-vid]'))return playVideo(el.dataset.vid);
  if(g('#vidClose')){stopVideo();return}
  if(el=g('[data-cvv]')){const n=el.dataset.cvv;cv.sel.has(n)?cv.sel.delete(n):cv.sel.add(n);return render()}
  if(g('#dlAudio'))return dlStart('audio');
  if(g('#dlVideo'))return dlStart('video');
  if(g('#dlPl')){dl.pl=!dl.pl;return render()}
  if(g('#dlUpd')){await api('/api/ytdlp-update',{});return toast('به‌روزرسانی yt-dlp در پس‌زمینه شروع شد')}
  if(g('#cvSel'))return convStart([...cv.sel]);
  if(g('#cvAll')){cvShown().forEach(v=>cv.sel.add(v.path));return render()}
  if(g('#cvNone')){cv.sel=new Set();return render()}
  if(g('#cvRescan')){cv.videos=null;render();return convLoad(true)}
});
document.addEventListener('change',e=>{
  if(e.target.id==='xfSel'){xfade=+e.target.value;store.set('xf',xfade);if(xfade>0)ensureGraph();preloadNext();toast(xfade?'محو شدن '+fa(xfade)+' ثانیه':'محو شدن خاموش')}
  if(e.target.id==='cvFmt')cvOpt.fmt=e.target.value;
  if(e.target.id==='cvKbps')cvOpt.kbps=+e.target.value});
document.addEventListener('change',e=>{if(e.target.id==='moodR')store.set('moodv',moodV)});
document.addEventListener('input',e=>{
  const t=e.target;if(t.type==='range'&&t.id!=='seek'&&t.id!=='vol'){const mn=+t.min||0,mx=+t.max||100;t.style.setProperty('--p',((t.value-mn)/(mx-mn)*100)+'%')}
  if(t.id==='dlUrl')dl.url=t.value;
  if(t.id==='cvStart')cvOpt.start=t.value;if(t.id==='cvEnd')cvOpt.end=t.value;
  if(t.id==='moodR'){moodV=+t.value;$('#moodL').textContent=moodLabel(moodV);document.querySelectorAll('.mood .chips button').forEach(b=>b.classList.toggle('on',Math.abs(moodV-+b.dataset.mp)<10))}
  if(t.dataset&&t.dataset.eqb!==undefined){const i=+t.dataset.eqb;eq.bands[i]=+t.value;eq.preset='';$('#eql'+i).textContent=t.value+' dB';eqSave()}
  if(t.dataset&&t.dataset.fxspeed!==undefined){fx.speed=+t.value;fx.preset='custom';$('#fxsl').textContent=fa(fx.speed.toFixed(2))+'×';fxSave()}
  if(t.dataset&&t.dataset.fxrev!==undefined){fx.rev=+t.value/100;fx.preset='custom';$('#fxrl').textContent=fa(t.value)+'٪';fxSave()}
  if(t.dataset&&t.dataset.fxd8s!==undefined){fx.d8s=+t.value;$('#fxdl').textContent=fa(t.value)+' ث';fxSave()}
  if(t.dataset&&t.dataset.eqpre!==undefined){eq.pre=+t.value;$('#eqpl').textContent=t.value+' dB';eqSave()}});
$('#q').addEventListener('input',e=>{query=e.target.value;view=null;render()});
$('#mPlay').onclick=toggle;$('#bPlay').onclick=toggle;$('#mNext').onclick=$('#bNext').onclick=()=>next(false);$('#mPrev').onclick=$('#bPrev').onclick=prev;
$('#mOpen').onclick=$('#mArt').onclick=()=>{$('#full').classList.add('show');vizLoop()};
$('#fClose').onclick=()=>{$('#full').classList.remove('show');vizLoop()};
$('#bShuf').onclick=()=>{shuffle=!shuffle;store.set('shuf',shuffle);updateUI();preloadNext();toast(shuffle?'تصادفی روشن':'تصادفی خاموش')};
$('#bRep').onclick=()=>{repeat=(repeat+1)%3;store.set('rep',repeat);updateUI();preloadNext();toast(['تکرار خاموش','تکرار همه','تکرار یک آهنگ'][repeat])};
$('#bFav').onclick=()=>{const id=queue[qi];if(!id)return;favs.has(id)?favs.delete(id):favs.add(id);store.set('favs',[...favs]);updateUI();render()};
$('#bLyr').onclick=()=>{lyrOn=!lyrOn;lastL=-1;drawLyr();updateUI()};
$('#bSleep').onclick=sleepMenu;
$('#bQ').onclick=()=>{$('#full').classList.remove('show');vizLoop();tab='queue';view=null;render()};
$('#fMore').onclick=()=>{const id=queue[qi];if(id)trackMenu(id)};
document.addEventListener('keydown',e=>{if(['INPUT','SELECT'].includes(e.target.tagName)&&e.target.type!=='range')return;
  if(e.code==='Space'){e.preventDefault();toggle()}
  else if(e.code==='ArrowRight')au().currentTime+=5;else if(e.code==='ArrowLeft')au().currentTime-=5;
  else if(e.key==='n')next(false);else if(e.key==='p')prev()});

/* ================= boot ================= */
/* ===== smart mood engine ===== */
function moodLabel(v){return v<15?'خیلی آرام':v<38?'آرام و ملایم':v<62?'متعادل':v<84?'پرانرژی':'خیلی پرانرژی'}
function moodStat(a){return moodSt.run?`در حال تحلیل ${fa(moodSt.done)} از ${fa(moodSt.total)}…`:(a?`${fa(a)} از ${fa(ALL.length)} آهنگ تحلیل شده`:'هنوز تحلیل نشده')}
function moodUI(){const a=ALL.filter(t=>mood[t.id]&&mood[t.id].e!=null).length,c=$('#moodCard');if(!c)return;c.classList.toggle('run',moodSt.run);
  const s=$('#moodS');if(s)s.textContent=moodStat(a);const p=$('#moodP');if(p)p.style.width=(moodSt.total?moodSt.done/moodSt.total*100:0)+'%'}
async function analyzeTrack(id){
  const r=await fetch('/audio/'+id+'.'+(BY[id].ext||'mp3'));if(!r.ok)throw 0;
  const len=+r.headers.get('content-length')||0;if(len>14*1048576){r.body&&r.body.cancel&&r.body.cancel();return {e:null,skip:1}}
  const buf=await r.arrayBuffer(),AC=window.OfflineAudioContext||window.webkitOfflineAudioContext,oc=new AC(1,2,22050);
  const ab=await oc.decodeAudioData(buf),ch=ab.getChannelData(0),sr=ab.sampleRate;
  const win=Math.min(ch.length,Math.floor(sr*70)),st=Math.max(0,Math.floor((ch.length-win)*.35)),hop=Math.floor(sr/43);
  const nb=Math.floor(win/hop);if(nb<40)return {e:null,skip:1};
  const env=new Float32Array(nb);let sum2=0,zc=0,cnt=0;
  for(let b=0;b<nb;b++){let s=0,pz=0,prev=0;const o=st+b*hop;
    for(let j=0;j<hop;j+=2){const v=ch[o+j]||0;s+=v*v;if((v>0)!==(prev>0))pz++;prev=v}
    env[b]=Math.sqrt(s/(hop/2));sum2+=s/(hop/2);zc+=pz/(hop/2);cnt++}
  const rms=Math.sqrt(sum2/cnt),db=20*Math.log10(rms+1e-6),zcr=zc/cnt;
  // onset strength → tempo by autocorrelation (43 frames/s)
  const on=new Float32Array(nb);let m=0;for(let i=1;i<nb;i++){on[i]=Math.max(0,env[i]-env[i-1]);m+=on[i]}m/=nb;
  for(let i=0;i<nb;i++)on[i]-=m;
  let best=0,bl=0;const lo=Math.round(43*60/180),hi=Math.round(43*60/60);
  for(let l=lo;l<=hi;l++){let a=0;for(let i=l;i<nb;i++)a+=on[i]*on[i-l];a/=(nb-l);if(a>best){best=a;bl=l}}
  let bpm=bl?43*60/bl:0;if(bpm&&bpm<80)bpm*=2;if(bpm>170)bpm/=2;
  const cl=(x)=>Math.max(0,Math.min(1,x));
  const eL=cl((db+32)/24),eT=bpm?cl((bpm-62)/100):.4,eB=cl((zcr-.02)/.14);
  return {e:Math.round((eL*.42+eT*.36+eB*.22)*100),b:Math.round(bpm||0)}}
async function moodRun(){
  if(moodSt.run){moodSt.stop=true;return}
  const todo=ALL.filter(t=>!mood[t.id]);if(!todo.length){toast('همه‌ی آهنگ‌ها قبلاً تحلیل شده‌اند');return}
  moodSt={run:true,done:0,total:todo.length,stop:false};render();
  for(const t of todo){if(moodSt.stop)break;
    try{mood[t.id]=await analyzeTrack(t.id)}catch(e){mood[t.id]={e:null,skip:1}}
    moodSt.done++;if(moodSt.done%4===0){store.set('mood',mood)}moodUI();await new Promise(r=>setTimeout(r,40))}
  moodSt.run=false;moodSt.stop=false;store.set('mood',mood);if(tab==='songs'&&!view)render();else moodUI();toast('تحلیل کتابخانه تمام شد')}
function moodBuild(){
  const pool=ALL.filter(t=>mood[t.id]&&mood[t.id].e!=null);if(pool.length<3){toast('اول کتابخانه را تحلیل کنید');return}
  const target=moodV;
  let sel=pool.map(t=>({t,e:mood[t.id].e,d:Math.abs(mood[t.id].e-target)+Math.random()*6})).sort((a,b)=>a.d-b.d).slice(0,Math.min(40,pool.length));
  // smooth chain: start closest to target, then nearest-energy neighbour
  let cur=sel.shift(),out=[cur];while(sel.length){let k=0,bd=1e9;sel.forEach((x,i)=>{const d=Math.abs(x.e-cur.e)+Math.random()*3;if(d<bd){bd=d;k=i}});cur=sel.splice(k,1)[0];out.push(cur)}
  shuffle=false;store.set('shuf',false);setQueue(out.map(x=>x.t.id),0);toast(`صف «${moodLabel(moodV)}» با ${fa(out.length)} آهنگ ساخته شد`)}

document.addEventListener('click',e=>{if(hap&&navigator.vibrate&&e.target.closest('.ib,.pill,#bnav button,.row,.hc,#tabs button'))try{navigator.vibrate(7)}catch(_){}},true);
function slideAnim(dir){const p=document.querySelector('.pulse');if(p&&p.animate)p.animate([{transform:'translateX(0)',opacity:1},{transform:`translateX(${dir*80}px)`,opacity:0,offset:.45},{transform:`translateX(${-dir*80}px)`,opacity:0,offset:.46},{transform:'translateX(0)',opacity:1}],{duration:460,easing:'cubic-bezier(.2,.8,.2,1)'})}
(function(){const st=$('#stage');let x0=0,y0=0,t0=0;
  st.addEventListener('touchstart',e=>{const p=e.touches[0];x0=p.clientX;y0=p.clientY;t0=Date.now()},{passive:true});
  st.addEventListener('touchend',e=>{const p=e.changedTouches[0],dx=p.clientX-x0,dy=p.clientY-y0;
    if(Math.abs(dx)>55&&Math.abs(dx)>Math.abs(dy)*1.4&&Date.now()-t0<700){if(dx<0){slideAnim(-1);next(false)}else{slideAnim(1);prev()}}},{passive:true});
  const fw=document.querySelector('.fwrap');let ty=0;
  fw.addEventListener('touchstart',e=>{ty=e.touches[0].clientY},{passive:true});
  fw.addEventListener('touchend',e=>{const dy=e.changedTouches[0].clientY-ty;if(dy>150&&fw.scrollTop===0&&!e.target.closest('#lyr,input,#stage'))$('#fClose').click()},{passive:true})})();

setIcons();applyTheme();applyLevels();applyRate();
await load();updateUI();
setTimeout(()=>{const sp=document.getElementById('splash');if(sp){sp.classList.add('gone');setTimeout(()=>sp.remove(),700)}},350);
if(tab==='convert'){convLoad(false);jobsPoll()}
if(tab==='videos')convLoad(false);
const t0=BY[queue[qi]];
if(t0){const el=au();await loadInto(el,t0.id);const p=store.get('pos',0);if(p)el.addEventListener('loadedmetadata',()=>{try{el.currentTime=p}catch(e){}},{once:true});fetchLyr(t0.id);updateUI();media(t0);preloadNext()}
})();
</script>
</body>
</html>
'''

if __name__ == "__main__":
    main()
