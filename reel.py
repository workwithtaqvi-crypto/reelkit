#!/usr/bin/env python3
"""
reelkit - lightweight "website showcase" reel maker (9:16, 1080x1920, 30fps).

Fixed timeline (all durations editable in project.json):
  1. HOOK      0.0-2.0s   vertical desk clip + 3-line bold title (hook + PART n)
  2. HOMEPAGE  2.0-4.0s   browser bar (name + URL) + hero, slow controlled zoom-in
  3. CONTENT   4.0-6.5s   smooth vertical scroll through the site's main content
  4. CLIP      6.5-7.8s   short transition clip (16:9 band, centred)
  5. OUTRO     7.8-9.8s   background blurs, "FOLLOW / FOR MORE" fades in

Design for low-end PCs: no per-frame filter graphs, no zoompan.  Every frame is
drawn once by Pillow (sub-pixel accurate => no jitter) and streamed straight to
an ffmpeg x264 encoder.  Memory use stays around 150-250 MB.

Commands:  new | capture | preview | build | serve | doctor     (see README.md)
"""
import argparse
import copy
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFilter, ImageFont

FROZEN = bool(getattr(sys, "frozen", False))                 # True inside the packaged Windows app
KIT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))   # bundled resources (fonts, ui.html, ffmpeg)
APP = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent   # where YOUR projects live
PROJECTS = APP / "projects"


def _bin(name):
    for base in (APP, KIT):
        for ext in (".exe", ""):
            c = base / (name + ext)
            if c.is_file():
                return str(c)
    return shutil.which(name) or name


FFMPEG = _bin("ffmpeg")
FFPROBE = _bin("ffprobe")

DEFAULTS = {
    "site": {"name": "", "url": ""},
    "hook": {"lines": [], "part": None},           # up to 2 text lines + "PART n"
    "outro": {"lines": ["FOLLOW", "FOR MORE"]},
    "assets": {                                    # paths relative to the project folder
        "hook_clip": None,                         # vertical desk/PC clip (any length)
        "transition_clip": None,                   # short clip before the blur
        "homepage": None,                          # screenshot of the landing page
        "content": None,                           # (tall) screenshot of the content/features
        "music": None,                             # optional audio
    },
    "timing": {"hook": 2.0, "home": 2.0, "content": 2.5, "clip": 1.3, "outro": 2.0, "blur_ramp": 0.5},
    "framing": {
        "margin_x": 0.04,      # card side margin (fraction of width)  -> safe margin
        "margin_y": 0.035,     # card top/bottom margin (fraction of height)
        "corner": 28,          # card corner radius (px @1080)
        "zoom_end": 1.045,     # homepage slow zoom-in target (auto-clamped to stay inside frame)
        "bar": True,           # draw browser bar with site name + URL
        "bar_h": 150,          # px @1080
        "content_scroll": 0.65, # how far the content pans, in window-heights
        "clip_layout": "band", # "band" (16:9 band like the references) or "fill"
        "band_ratio": 1.4,     # band width / height
    },
    "content_scroll": {"start_y": None, "end_y": None},  # source-image px; None = auto
    "captions": {"home": "", "content": ""},              # optional small caption pills
    "capture": {"width": 540, "max_screens": 4, "selector": None},
    "style": {"font": None, "scrim": 0.35},
    "audio": {"volume": 0.9, "fade": 0.8, "start": 0.0},
    "fps": 30,
}


# --------------------------------------------------------------------------- utils
def deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def smooth(p):
    p = clamp(p)
    return p * p * (3 - 2 * p)


def ease_mix(p, k=0.4):
    """mostly-linear motion with soft start/stop - reads well, never jerky"""
    p = clamp(p)
    return (1 - k) * p + k * smooth(p)


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "project"


def hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


class Project:
    def __init__(self, name_or_path):
        p = Path(name_or_path)
        self.dir = p if p.is_dir() else PROJECTS / name_or_path
        self.file = self.dir / "project.json"
        if not self.file.exists():
            sys.exit(f"Project not found: {self.dir}  (create it with: reel.py new NAME --url URL)")
        self.cfg = deep_merge(DEFAULTS, json.loads(self.file.read_text("utf-8")))

    def save(self):
        self.file.write_text(json.dumps(self.cfg, indent=2, ensure_ascii=False), "utf-8")

    def path(self, key):
        v = self.cfg["assets"].get(key)
        if not v:
            return None
        p = Path(v)
        p = p if p.is_absolute() else self.dir / p
        return p if p.exists() else None


def find_font(pref=None):
    cands = [pref] if pref else []
    cands += [KIT / "fonts" / "Poppins-Bold.ttf", KIT / "fonts" / "Poppins-SemiBold.ttf"]
    cands += [
        "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for c in cands:
        if c and Path(c).exists():
            return str(c)
    sys.exit("No usable bold font found. Drop Poppins-Bold.ttf into reelkit/fonts/")


def probe_duration(path):
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
        return float(r.stdout.strip())
    except Exception:
        return 0.0


# --------------------------------------------------------------------------- video input
class VideoSource:
    """Streams a video as RGB frames, already cover-cropped to (w,h). Loops if short."""

    def __init__(self, path, w, h, fps, start=0.0):
        self.path, self.w, self.h, self.fps, self.start = str(path), w, h, fps, start
        self.dur = probe_duration(path)
        self.proc, self.next, self.last = None, None, None

    def _open(self, i):
        self.close()
        t = self.start + i / self.fps
        if self.dur > 0.2:
            t = t % (self.dur - 0.1)
        vf = (f"fps={self.fps},scale={self.w}:{self.h}:force_original_aspect_ratio=increase:flags=bilinear,"
              f"crop={self.w}:{self.h}")
        cmd = [FFMPEG, "-v", "error", "-stream_loop", "-1", "-ss", f"{t:.3f}", "-i", self.path,
               "-an", "-threads", "2", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=self.w * self.h * 3 * 2)
        self.next = i

    def frame(self, i):
        if self.proc is None or i != self.next:
            self._open(i)
        n = self.w * self.h * 3
        buf = self.proc.stdout.read(n)
        if len(buf) < n:
            return self.last or Image.new("RGB", (self.w, self.h))
        self.next = i + 1
        self.last = Image.frombytes("RGB", (self.w, self.h), buf)
        return self.last

    def close(self):
        if self.proc:
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None


# --------------------------------------------------------------------------- drawing helpers
def rounded_mask(w, h, r):
    m = Image.new("L", (w * 2, h * 2), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, w * 2 - 1, h * 2 - 1), radius=r * 2, fill=255)
    return m.resize((w, h), Image.LANCZOS)


def cover(img, w, h, resample=Image.BILINEAR):
    s = max(w / img.width, h / img.height)
    im = img.resize((max(w, round(img.width * s)), max(h, round(img.height * s))), resample)
    x, y = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((x, y, x + w, y + h))


def soft_backdrop(img, w, h, darken=0.55):
    small = cover(img, max(8, w // 8), max(8, h // 8)).filter(ImageFilter.GaussianBlur(3))
    big = small.resize((w, h), Image.BICUBIC)
    return Image.blend(big, Image.new("RGB", (w, h), (0, 0, 0)), darken)


def gradient_bg(w, h, top=(11, 15, 26), bottom=(34, 52, 88)):
    g = Image.linear_gradient("L").resize((w, h))
    return Image.composite(Image.new("RGB", (w, h), bottom), Image.new("RGB", (w, h), top), g)


def text_block(lines, font, pitch, blur, shadow_dy, shadow_alpha=165):
    """Centered multi-line white text with soft drop shadow -> (RGBA layer, text-only bbox size)."""
    widths = [font.getlength(l) for l in lines]
    pad = int(font.size * 0.6)
    bw = int(max(widths)) + 2 * pad
    bh = int(pitch * (len(lines) - 1) + font.size * 1.3) + 2 * pad
    txt = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    sh = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
    dt, ds = ImageDraw.Draw(txt), ImageDraw.Draw(sh)
    for k, l in enumerate(lines):
        x = pad + (max(widths) - widths[k]) / 2
        y = pad + k * pitch
        dt.text((x, y), l, font=font, fill=(255, 255, 255, 255))
        ds.text((x, y + shadow_dy), l, font=font, fill=(0, 0, 0, shadow_alpha))
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    box = txt.getbbox()
    layer = Image.alpha_composite(sh, txt)
    # crop symmetrically around the text so centering is exact
    l, t, r, b = box
    cx, cy = (l + r) / 2, (t + b) / 2
    hw, hh = (r - l) / 2 + pad * 0.7, (b - t) / 2 + pad * 0.7
    layer = layer.crop((int(cx - hw), int(cy - hh), int(cx + hw), int(cy + hh)))
    return layer, (r - l, b - t)


def fade(layer, k):
    if k >= 0.999:
        return layer
    out = layer.copy()
    out.putalpha(layer.getchannel("A").point(lambda v: int(v * k)))
    return out


def balanced_split(text, n=2):
    words = text.split()
    if len(words) <= 1 or n <= 1:
        return [text]
    best, bestv = None, 1e9
    for cut in range(1, len(words)):
        a, b = " ".join(words[:cut]), " ".join(words[cut:])
        v = abs(len(a) - len(b))
        if v < bestv:
            best, bestv = [a, b], v
    return best


def make_browser_bar(w, h, name, url, S):
    """Minimal dark browser chrome: tab with site name + address bar with URL."""
    bar = Image.new("RGB", (w, h), (30, 32, 36))
    d = ImageDraw.Draw(bar)
    tab_h = round(h * 0.44)
    font_tab = ImageFont.truetype(find_font(), max(10, round(27 * S)))
    font_url = ImageFont.truetype(find_font(), max(10, round(31 * S)))
    # tab
    tx0, tx1 = round(18 * S), round(w * 0.56)
    d.rounded_rectangle((tx0, round(10 * S), tx1, tab_h + round(14 * S)), radius=round(16 * S), fill=(52, 55, 60))
    r = round(15 * S)
    cy = round(10 * S) + (tab_h + round(14 * S) - round(10 * S)) // 2
    d.ellipse((tx0 + round(18 * S), cy - r, tx0 + round(18 * S) + 2 * r, cy + r), fill=(110, 140, 255))
    ini = (name or "?")[:1].upper()
    d.text((tx0 + round(18 * S) + r, cy), ini, font=ImageFont.truetype(find_font(), max(8, round(20 * S))), fill=(255, 255, 255), anchor="mm")
    title = name or ""
    while title and font_tab.getlength(title) > (tx1 - tx0) - round(110 * S):
        title = title[:-2] + "…" if len(title) > 3 else title[:-1]
    d.text((tx0 + round(18 * S) + 2 * r + round(14 * S), cy), title, font=font_tab, fill=(235, 235, 235), anchor="lm")
    xr = tx1 - round(26 * S)
    q = round(8 * S)
    d.line((xr - q, cy - q, xr + q, cy + q), fill=(200, 200, 200), width=max(2, round(3 * S)))
    d.line((xr - q, cy + q, xr + q, cy - q), fill=(200, 200, 200), width=max(2, round(3 * S)))
    # address row
    ay = tab_h + round(16 * S)
    row_h = h - ay - round(10 * S)
    mid = ay + row_h // 2
    lw = max(2, round(3.5 * S))
    q = round(11 * S)
    x = round(34 * S)
    d.line((x + q, mid - q, x, mid, x + q, mid + q), fill=(215, 215, 215), width=lw, joint="curve")          # back
    x2 = x + round(62 * S)
    d.line((x2, mid - q, x2 + q, mid, x2, mid + q), fill=(120, 120, 120), width=lw, joint="curve")            # forward
    x3 = x2 + round(70 * S)
    d.arc((x3 - q, mid - q, x3 + q, mid + q), 40, 340, fill=(215, 215, 215), width=lw)                        # reload
    px0, px1 = x3 + round(52 * S), w - round(26 * S)
    d.rounded_rectangle((px0, mid - row_h // 2, px1, mid + row_h // 2), radius=row_h // 2, fill=(20, 21, 24))
    host = urlparse(url if "//" in url else "https://" + url) if url else None
    shown = ((host.netloc or "") + (host.path.rstrip("/") if host and host.path != "/" else "")) if host else ""
    shown = shown.replace("www.", "", 1) if shown.startswith("www.") else shown
    ly = mid
    d.ellipse((px0 + round(22 * S), ly - round(9 * S), px0 + round(40 * S), ly + round(9 * S)), outline=(170, 170, 170), width=max(2, round(3 * S)))
    maxw = px1 - px0 - round(80 * S)
    while len(shown) > 4 and font_url.getlength(shown) > maxw:
        shown = shown.rstrip("\u2026")[:-1] + "\u2026"
    d.text((px0 + round(56 * S), ly), shown, font=font_url, fill=(240, 240, 240), anchor="lm")
    return bar


# --------------------------------------------------------------------------- renderer
class Renderer:
    SEG = ("hook", "home", "content", "clip", "outro")

    def __init__(self, proj, width=1080, guides=False):
        self.proj, self.cfg = proj, proj.cfg
        self.fps = int(self.cfg["fps"])
        self.W = width - width % 2
        self.H = round(self.W * 16 / 9 / 2) * 2
        self.S = self.W / 1080
        self.guides = guides
        self.warnings = []
        tm = self.cfg["timing"]
        self.T = {}
        t = 0.0
        for k in self.SEG:
            self.T[k] = (t, t + tm[k])
            t += tm[k]
        self.total = t
        self.nframes = round(self.total * self.fps)
        self.font_path = find_font(self.cfg["style"].get("font"))
        self._static()

    # ---- static assets, built once
    def _static(self):
        W, H, S, cfg = self.W, self.H, self.S, self.cfg
        fr = cfg["framing"]
        site = cfg["site"]
        self.mx = round(W * fr["margin_x"])
        self.my = round(H * fr["margin_y"])
        self.cw, self.ch = W - 2 * self.mx, H - 2 * self.my
        corner = round(fr["corner"] * S)
        self.mask = rounded_mask(self.cw, self.ch, corner)

        hp, cp = self.proj.path("homepage"), self.proj.path("content")
        if not hp and not cp:
            sys.exit("No website screenshots yet. Run:  reel.py capture NAME   (or set assets.homepage / assets.content)")
        home_img = Image.open(hp).convert("RGB") if hp else Image.open(cp).convert("RGB")
        cont_img = Image.open(cp).convert("RGB") if cp else home_img
        self.backdrop = soft_backdrop(home_img, W, H)

        # homepage card = browser bar + hero screenshot (fit to card WIDTH so no text is cut at the sides)
        bar_h = round(fr["bar_h"] * S) if fr["bar"] else 0
        area_h = self.ch - bar_h
        sc = self.cw / home_img.width
        im = home_img.resize((self.cw, max(1, round(home_img.height * sc))), Image.LANCZOS)
        if im.height > area_h:
            cut = (im.height - area_h) / im.height
            if cut > 0.02:
                self.warnings.append(f"homepage screenshot is taller than the frame: bottom {cut*100:.0f}% is cropped (top/hero stays intact)")
            im = im.crop((0, 0, self.cw, area_h))
        elif im.height < area_h * 0.97:
            self.warnings.append("homepage screenshot is wider than 9:16: centred over a blurred copy of itself "
                                 "(capture with `reel.py capture` for a true portrait view)")
            pad = soft_backdrop(home_img, self.cw, area_h, 0.35)
            pad.paste(im, (0, (area_h - im.height) // 2))
            im = pad
        card = Image.new("RGB", (self.cw, self.ch), (0, 0, 0))
        if bar_h:
            card.paste(make_browser_bar(self.cw, bar_h, site["name"], site["url"], S), (0, 0))
        card.paste(im, (0, bar_h))
        self.home_card = card.convert("RGBA")
        self.home_card.putalpha(self.mask)

        zmax = min(W / self.cw, H / self.ch) * 0.995
        self.zoom_end = min(fr["zoom_end"], zmax)
        if fr["zoom_end"] > zmax + 1e-6:
            self.warnings.append(f"zoom_end {fr['zoom_end']} limited to {zmax:.3f} so the card never leaves the frame (increase margin_x/margin_y for more zoom)")

        # content strip: fit to card width, tall; window pans over it
        self.cscale = self.cw / cont_img.width
        strip = cont_img.resize((self.cw, max(1, round(cont_img.height * self.cscale))), Image.LANCZOS)
        if strip.height < self.ch:
            pad = soft_backdrop(cont_img, self.cw, self.ch, 0.35)
            pad.paste(strip, (0, 0))
            strip = pad
        self.strip = strip
        win_src = self.ch / self.cscale
        cs = cfg["content_scroll"]
        start = cs.get("start_y")
        if start is None:
            start = 0.0
        max_start = max(0.0, cont_img.height - win_src)
        start = clamp(start, 0, max_start)
        end = cs.get("end_y")
        if end is None:
            end = start + fr["content_scroll"] * win_src
        end = clamp(end, start, max_start)
        self.c_start, self.c_end = start * self.cscale, end * self.cscale
        if self.c_end - self.c_start < 4:
            self.warnings.append("content screenshot is not taller than the frame - nothing to scroll (it will be shown static)")

        # text layers
        font_h = ImageFont.truetype(self.font_path, round(W * 0.082))
        self.hook_lines = self._hook_lines()
        self.hook_layer, hsz = text_block(self.hook_lines, font_h, round(font_h.size * 1.47), blur=W * 0.006, shadow_dy=round(W * 0.004))
        self.hook_pos = (W // 2 - self.hook_layer.width // 2, round(H * 0.73) - self.hook_layer.height // 2)
        font_o = ImageFont.truetype(self.font_path, round(W * 0.111))
        self.outro_lines = [l.upper() for l in cfg["outro"]["lines"][:2]]
        self.outro_layer, osz = text_block(self.outro_lines, font_o, round(font_o.size * 1.38), blur=W * 0.007, shadow_dy=round(W * 0.005))
        self.outro_pos = (W // 2 - self.outro_layer.width // 2, round(H * 0.50) - self.outro_layer.height // 2)
        self.text_extent = {"hook": hsz[0] / W, "outro": osz[0] / W}
        for nm, ext in self.text_extent.items():
            if ext > 0.90:
                self.warnings.append(f"{nm} text spans {ext*100:.0f}% of the width - shorten the lines (safe max 90%)")
        self.hook_layer_h = hsz[1]
        scr = Image.linear_gradient("L").resize((W, round(H * 0.5)))   # black->white top->bottom
        k = cfg["style"].get("scrim", 0.35)
        self.scrim = scr.point(lambda v: int(v * k)) if k else None
        self.hook_bg = gradient_bg(W, H)

        # captions (optional)
        self.cap = {}
        for seg in ("home", "content"):
            txt = cfg["captions"].get(seg, "").strip()
            if txt:
                f = ImageFont.truetype(self.font_path, round(W * 0.042))
                lay, _ = text_block(balanced_split(txt.upper()) if f.getlength(txt) > W * 0.8 else [txt.upper()], f, round(f.size * 1.4), W * 0.004, round(W * 0.003))
                pill = Image.new("RGBA", (lay.width + round(W * 0.05), lay.height + round(W * 0.02)), (0, 0, 0, 0))
                ImageDraw.Draw(pill).rounded_rectangle((0, 0, pill.width - 1, pill.height - 1), radius=pill.height // 2, fill=(0, 0, 0, 150))
                pill.alpha_composite(lay, ((pill.width - lay.width) // 2, (pill.height - lay.height) // 2))
                self.cap[seg] = pill

        # video sources
        hv, tv = self.proj.path("hook_clip"), self.proj.path("transition_clip")
        self.hook_src = VideoSource(hv, W, H, self.fps) if hv else None
        if not hv:
            self.warnings.append("no hook_clip set - using a plain gradient background for the hook")
        self.band_h = round(W / fr["band_ratio"] / 2) * 2
        self.clip_layout = fr["clip_layout"]
        if tv:
            cw_, ch_ = (W, self.band_h) if self.clip_layout == "band" else (W, H)
            self.clip_src = VideoSource(tv, cw_, ch_, self.fps)
        else:
            self.clip_src = None
            self.warnings.append("no transition_clip set - using the site hero as the transition background")
            self.clip_fallback = cover(home_img, W, self.band_h if self.clip_layout == "band" else H)

    def _hook_lines(self):
        hk = self.cfg["hook"]
        lines = [l.strip().upper() for l in hk.get("lines", []) if l.strip()]
        if len(lines) == 1:
            lines = balanced_split(lines[0], 2)
        lines = lines[:2] if hk.get("part") not in (None, "", 0) else lines[:3]
        if hk.get("part") not in (None, "", 0):
            lines.append(f"PART {hk['part']}")
        return lines or ["YOUR HOOK HERE", "GOES HERE"]

    # ---- timeline helpers
    def seg_at(self, t):
        for k in self.SEG[:-1]:
            if t < self.T[k][1] - 1e-9:
                return k
        return "outro"

    def _blur(self, im, r, rmax):
        if r < 0.5:
            return im
        f = 4
        small = im.resize((max(1, self.W // f), max(1, self.H // f)), Image.BILINEAR).filter(ImageFilter.GaussianBlur(r / f))
        big = small.resize((self.W, self.H), Image.BICUBIC)
        a = min(1.0, r / (rmax * 0.25))
        return big if a >= 1 else Image.blend(im, big, a)

    # ---- frame
    def frame(self, i):
        W, H = self.W, self.H
        t = i / self.fps
        seg = self.seg_at(t)
        a, b = self.T[seg if seg != "clip" else "clip"]
        if seg == "hook":
            im = (self.hook_src.frame(i) if self.hook_src else self.hook_bg).copy()
            if self.scrim:
                im.paste((0, 0, 0), (0, H - self.scrim.height), self.scrim)
            im.paste(self.hook_layer, self.hook_pos, self.hook_layer)

        elif seg == "home":
            p = (t - a) / (b - a)
            z = 1 + (self.zoom_end - 1) * ease_mix(p)
            cx, cy = W / 2, H / 2
            coeffs = (1 / z, 0, -cx / z + self.cw / 2, 0, 1 / z, -cy / z + self.ch / 2)
            layer = self.home_card.transform((W, H), Image.AFFINE, coeffs, Image.BICUBIC)
            im = self.backdrop.copy()
            im.paste(layer, (0, 0), layer)
            self._caption(im, "home")

        elif seg == "content":
            p = (t - a) / (b - a)
            y = self.c_start + (self.c_end - self.c_start) * ease_mix(p, 0.5)
            card = self.strip.transform((self.cw, self.ch), Image.AFFINE, (1, 0, 0, 0, 1, y), Image.BICUBIC)
            im = self.backdrop.copy()
            im.paste(card, (self.mx, self.my), self.mask)
            self._caption(im, "content")

        else:
            ca, cb = self.T["clip"]
            oa, ob = self.T["outro"]
            il = i - round(ca * self.fps)
            if self.clip_layout == "band":
                im = Image.new("RGB", (W, H), (0, 0, 0))
                band = self.clip_src.frame(il) if self.clip_src else self.clip_fallback
                im.paste(band, (0, (H - self.band_h) // 2))
            else:
                im = (self.clip_src.frame(il) if self.clip_src else self.clip_fallback).copy()
            ramp = self.cfg["timing"]["blur_ramp"]
            ro = t - oa
            if ro >= 0:
                p = smooth(ro / ramp)
                rmax = W * 0.03
                im = self._blur(im, rmax * p, rmax)
                if p > 0:
                    im = Image.blend(im, Image.new("RGB", (W, H)), 0.18 * p)
                k = smooth((ro - 0.08) / 0.35)
                if k > 0:
                    lay = fade(self.outro_layer, k)
                    im.paste(lay, self.outro_pos, lay)

        if self.guides:
            self._guides(im)
        return im

    def _caption(self, im, seg):
        if seg in self.cap:
            c = self.cap[seg]
            im.paste(c, ((self.W - c.width) // 2, round(self.H * 0.865) - c.height // 2), c)

    def _guides(self, im):
        W, H = self.W, self.H
        ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        shade = (255, 40, 40, 70)
        d.rectangle((0, 0, W, round(H * 0.07)), fill=shade)
        d.rectangle((0, round(H * 0.82), W, H), fill=shade)
        d.rectangle((round(W * 0.89), 0, W, H), fill=shade)
        d.rectangle((round(W * 0.05), round(H * 0.07), round(W * 0.89), round(H * 0.82)), outline=(80, 255, 120, 220), width=2)
        im.paste(ov, (0, 0), ov)

    def close(self):
        for s in (self.hook_src, self.clip_src):
            if s:
                s.close()


# --------------------------------------------------------------------------- commands
def cmd_new(a):
    name = slugify(a.name)
    d = PROJECTS / name
    if d.exists() and not a.force:
        sys.exit(f"{d} already exists (use --force to overwrite project.json)")
    (d / "assets").mkdir(parents=True, exist_ok=True)
    cfg = {"site": {"name": a.title or a.name, "url": a.url or ""},
           "hook": {"lines": a.hook or [], "part": a.part}}
    (d / "project.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False), "utf-8")
    print(f"Created {d}\n  next: put your clips in {d/'assets'} (hook.mp4, transition.mp4), then:\n"
          f"    python reel.py capture {name}\n    python reel.py preview {name}\n    python reel.py build {name}")


def autodetect_assets(proj):
    """Pick up well-known filenames dropped into assets/."""
    names = {"hook_clip": "hook", "transition_clip": "transition", "homepage": "homepage", "content": "content", "music": "music"}
    exts = {"hook_clip": (".mp4", ".mov", ".mkv", ".webm"), "transition_clip": (".mp4", ".mov", ".mkv", ".webm"),
            "homepage": (".png", ".jpg", ".jpeg", ".webp"), "content": (".png", ".jpg", ".jpeg", ".webp"),
            "music": (".mp3", ".m4a", ".wav", ".aac")}
    changed = False
    for slot, stem in names.items():
        if proj.cfg["assets"].get(slot):
            continue
        for f in (proj.dir / "assets").glob(stem + ".*"):
            if f.suffix.lower() in exts[slot]:
                proj.cfg["assets"][slot] = f"assets/{f.name}"
                changed = True
                break
    if changed:
        proj.save()


def find_browser():
    """Edge/Chrome/Chromium already installed on the PC (Windows always has Edge)."""
    pf = [os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    cands = []
    for base in pf:
        if base:
            cands += [Path(base) / "Microsoft/Edge/Application/msedge.exe", Path(base) / "Google/Chrome/Application/chrome.exe"]
    cands += [Path(p) for p in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")]
    for c in cands:
        if c.is_file():
            return str(c)
    for n in ("msedge", "google-chrome", "chromium", "chromium-browser", "chrome"):
        if shutil.which(n):
            return shutil.which(n)
    return None


def capture_headless(url, out, vw, vh, max_screens, mobile=False):
    """No-dependency capture: drives the installed Edge/Chrome in headless mode."""
    exe = find_browser()
    if not exe:
        sys.exit("No Edge/Chrome found for auto-capture. Save your own screenshots as assets/homepage.png and "
                 "assets/content.png instead (the UI has upload buttons).")
    tmp = out / "_tmp_profile"

    def shot(path, height):
        cmd = [exe, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run", "--no-default-browser-check",
               "--force-device-scale-factor=2", f"--window-size={vw},{height}", "--virtual-time-budget=8000",
               f"--user-data-dir={tmp}", f"--screenshot={path}"]
        if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() == 0:
            cmd.append("--no-sandbox")
        if mobile:
            cmd.append("--user-agent=Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148")
        subprocess.run(cmd + [url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        if not Path(path).exists():
            sys.exit("The browser did not produce a screenshot (is the URL reachable?).")

    shot(str(out / "homepage.png"), vh)
    shot(str(out / "content.png"), vh * max_screens)
    shutil.rmtree(tmp, ignore_errors=True)
    # trim the empty area below short pages, and force the homepage to the exact viewport size
    from PIL import ImageChops
    im = Image.open(out / "content.png").convert("RGB")
    bg = im.getpixel((im.width // 2, im.height - 1))
    bbox = ImageChops.difference(im, Image.new("RGB", im.size, bg)).getbbox()
    keep = min(im.height, max((bbox[3] + 24) if bbox else im.height, vh * 2 * 1.2))
    im.crop((0, 0, im.width, int(keep))).save(out / "content.png")
    hp = Image.open(out / "homepage.png").convert("RGB")
    if hp.height > vh * 2:
        hp.crop((0, 0, hp.width, vh * 2)).save(out / "homepage.png")
    return None, ""      # no DOM access -> content start decided by default


def capture_playwright(a, url, out, vw, vh, cap):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context(viewport={"width": vw, "height": vh}, device_scale_factor=2,
                             is_mobile=a.mobile, has_touch=a.mobile, locale="en-US")
        pg = ctx.new_page()
        try:
            pg.goto(url, wait_until="networkidle", timeout=30000)
        except Exception:
            try:
                pg.goto(url, wait_until="load", timeout=30000)
            except Exception as e:
                sys.exit(f"Could not open {url}: {e}")
        pg.add_style_tag(content="::-webkit-scrollbar{display:none!important}html{scrollbar-width:none!important}"
                                 "*{animation-duration:0s!important;transition:none!important;caret-color:transparent!important}")
        for txt in ("Accept all", "Accept All", "Accept", "I agree", "Agree", "Got it", "OK", "Allow all"):
            try:
                pg.get_by_role("button", name=re.compile(rf"^\s*{re.escape(txt)}\s*$", re.I)).first.click(timeout=600)
                break
            except Exception:
                pass
        total = pg.evaluate("document.documentElement.scrollHeight")
        y = 0
        limit = min(total, vh * cap["max_screens"])
        while y < limit:                       # trigger lazy-loaded images, then return to top
            pg.evaluate(f"window.scrollTo(0,{y})")
            pg.wait_for_timeout(250)
            y += int(vh * 0.8)
        pg.evaluate("window.scrollTo(0,0)")
        pg.wait_for_timeout(900)
        pg.screenshot(path=str(out / "homepage.png"), full_page=False)
        total = pg.evaluate("document.documentElement.scrollHeight")
        capH = min(total, vh * cap["max_screens"])
        pg.screenshot(path=str(out / "content.png"), full_page=True, clip={"x": 0, "y": 0, "width": vw, "height": capH})
        sel = a.selector or cap.get("selector")
        if sel:
            cy = pg.evaluate("(s)=>{const e=document.querySelector(s);return e?e.getBoundingClientRect().top+scrollY:null}", sel)
        else:
            cy = pg.evaluate("""(vh)=>{let best=null;
                for(const e of document.querySelectorAll('section,main>*,[class*=grid],[class*=feature],[class*=card],[class*=list]')){
                  const r=e.getBoundingClientRect(); const top=r.top+scrollY;
                  if(top>vh*0.35 && top<vh*1.6 && r.height>vh*0.25 && (best===null||top<best)) best=top;}
                return best}""", vh)
        title = pg.title()
        br.close()
    return cy, title


def cmd_capture(a):
    proj = Project(a.name)
    cfg = proj.cfg
    url = a.url or cfg["site"]["url"]
    if not url:
        sys.exit("No URL. Set it with --url or in project.json (site.url).")
    if "//" not in url:
        url = "https://" + url
    cap = cfg["capture"]
    vw = a.width or cap["width"]
    fr = cfg["framing"]
    # geometry must match the compositor: card inner area = card width x (card height - bar)
    W, H = 1080, 1920
    cw = W - 2 * round(W * fr["margin_x"])
    ch = H - 2 * round(H * fr["margin_y"])
    inner_h = ch - (fr["bar_h"] if fr["bar"] else 0)
    vh = round(vw * inner_h / cw)
    out = proj.dir / "assets"
    out.mkdir(exist_ok=True)
    print(f"Capturing {url}  viewport {vw}x{vh} css px @2x -> {vw*2}x{vh*2}")
    try:
        if FROZEN or a.headless:
            raise ImportError
        import playwright  # noqa: F401
        cy, title = capture_playwright(a, url, out, vw, vh, cap)
    except ImportError:
        cy, title = capture_headless(url, out, vw, vh, cap["max_screens"], a.mobile)
    if cy is None:
        cy = vh * 0.92       # continue right where the homepage view ends (or set content_scroll.start_y)
    if not cfg["site"]["name"]:
        host = urlparse(url).netloc.replace("www.", "")
        cfg["site"]["name"] = (title or (host.split(".")[0].title() if host else "Website"))[:40]
    cfg["site"]["url"] = cfg["site"]["url"] or url
    cfg["assets"]["homepage"] = "assets/homepage.png"
    cfg["assets"]["content"] = "assets/content.png"
    cfg["content_scroll"]["start_y"] = max(0, (cy - 16) * 2)   # css px -> image px (2x)
    cfg["content_scroll"]["end_y"] = None
    proj.cfg = cfg
    proj.save()
    print(f"Saved assets/homepage.png and assets/content.png (content starts at y={cy:.0f}px).  Next: reel.py preview {a.name}")


def cmd_preview(a):
    proj = Project(a.name)
    autodetect_assets(proj)
    proj = Project(a.name)
    R = Renderer(proj, width=360, guides=not a.no_guides)
    T = R.T
    mid = lambda k, f=0.5: T[k][0] + (T[k][1] - T[k][0]) * f
    marks = [("hook", mid("hook", .6)), ("homepage start", T["home"][0] + .03), ("homepage end", T["home"][1] - .05),
             ("content start", T["content"][0] + .03), ("content end", T["content"][1] - .05),
             ("clip", mid("clip", .6)), ("blur ramp", T["outro"][0] + proj.cfg["timing"]["blur_ramp"] * .45),
             ("outro", R.total - .1)]
    cols, rows, lab = 4, 2, 34
    sheet = Image.new("RGB", (cols * R.W, rows * (R.H + lab)), (18, 18, 20))
    d = ImageDraw.Draw(sheet)
    f = ImageFont.truetype(R.font_path, 18)
    for n, (name, t) in enumerate(marks):
        im = R.frame(min(R.nframes - 1, round(t * R.fps)))
        x, y = (n % cols) * R.W, (n // cols) * (R.H + lab)
        sheet.paste(im, (x, y + lab))
        d.text((x + 8, y + 8), f"{name}  {t:.1f}s", font=f, fill=(235, 235, 235))
    out = proj.dir / "preview.png"
    sheet.save(out)
    R.close()
    print(f"Preview sheet: {out}   (red zones = where TikTok/Reels UI covers the frame; green box = safe area)")
    print(f"Timeline: total {R.total:.1f}s -> " + ", ".join(f"{k} {v[0]:.1f}-{v[1]:.1f}s" for k, v in T.items()))
    print(f"Text width: hook {R.text_extent['hook']*100:.0f}% | outro {R.text_extent['outro']*100:.0f}%  (limit 90%)")
    for w in R.warnings:
        print("  ! " + w)


def cmd_build(a):
    proj = Project(a.name)
    autodetect_assets(proj)
    proj = Project(a.name)
    width = 540 if a.draft else 1080
    R = Renderer(proj, width=width)
    out = Path(a.out) if a.out else proj.dir / ("draft.mp4" if a.draft else "reel.mp4")
    fps = R.fps
    preset, crf = ("ultrafast", "27") if a.draft else (a.preset, str(a.crf))
    cmd = [FFMPEG, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{R.W}x{R.H}", "-r", str(fps), "-i", "-"]
    music = proj.path("music")
    au = proj.cfg["audio"]
    if music:
        cmd += ["-ss", str(au["start"]), "-i", str(music)]
    cmd += ["-vf", "scale=in_range=full:out_range=limited:out_color_matrix=bt709,format=yuv420p",
            "-c:v", "libx264", "-preset", preset, "-crf", crf, "-threads", str(a.threads),
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-movflags", "+faststart"]
    if music:
        cmd += ["-af", f"volume={au['volume']},afade=t=out:st={max(0, R.total - au['fade']):.2f}:d={au['fade']}",
                "-c:a", "aac", "-b:a", "160k", "-map", "0:v", "-map", "1:a"]
    cmd += ["-t", f"{R.total:.3f}", str(out)]
    for w in R.warnings:
        print("  ! " + w)
    print(f"Rendering {R.nframes} frames ({R.total:.1f}s) at {R.W}x{R.H} -> {out}")
    enc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    t0 = time.time()
    try:
        for i in range(R.nframes):
            enc.stdin.write(R.frame(i).tobytes())
            if i % 15 == 0:
                print(f"\r  frame {i}/{R.nframes}  ({(i+1)/(time.time()-t0):.1f} fps)", end="", flush=True)
        enc.stdin.close()
        enc.wait()
    except BrokenPipeError:
        sys.exit("\nffmpeg stopped unexpectedly (see message above).")
    finally:
        R.close()
    print(f"\nDone in {time.time()-t0:.0f}s: {out}  ({out.stat().st_size/1e6:.1f} MB)")


def cmd_doctor(a):
    ok = True
    print("ffmpeg  :", FFMPEG if (FFMPEG != "ffmpeg" or shutil.which("ffmpeg")) else "MISSING  (install from ffmpeg.org / winget install ffmpeg)")
    ok &= FFMPEG != "ffmpeg" or bool(shutil.which("ffmpeg"))
    print("Pillow  :", __import__("PIL").__version__)
    try:
        import playwright  # noqa
        print("Playwright: installed (auto-capture available)")
    except ImportError:
        print("Playwright: not installed (optional) - use your own screenshots, or: pip install playwright && playwright install chromium")
    print("font    :", find_font())
    sys.exit(0 if ok else 1)


def cmd_serve(a):
    import serve_ui
    serve_ui.run(a.port, KIT, PROJECTS, Path(__file__).resolve(), DEFAULTS, FROZEN)


def main():
    ap = argparse.ArgumentParser(description="Website showcase reel maker")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("new", help="create a project")
    s.add_argument("name"); s.add_argument("--url"); s.add_argument("--title", help="site name shown on the browser tab")
    s.add_argument("--hook", nargs="+", metavar="LINE", help="1-2 hook lines, e.g. --hook 'SECRET WEBSITES' 'YOU NEED TO SAVE'")
    s.add_argument("--part", type=int, help="part number -> adds 'PART n' as line 3")
    s.add_argument("--force", action="store_true"); s.set_defaults(fn=cmd_new)
    s = sub.add_parser("capture", help="screenshot the site (Playwright)")
    s.add_argument("name"); s.add_argument("--url"); s.add_argument("--width", type=int)
    s.add_argument("--selector", help="CSS selector where the content scroll should start")
    s.add_argument("--mobile", action="store_true", help="emulate a touch/mobile browser")
    s.add_argument("--headless", action="store_true", help="use the installed Edge/Chrome instead of Playwright")
    s.set_defaults(fn=cmd_capture)
    s = sub.add_parser("preview", help="instant contact sheet (seconds, no video)")
    s.add_argument("name"); s.add_argument("--no-guides", action="store_true"); s.set_defaults(fn=cmd_preview)
    s = sub.add_parser("build", help="render reel.mp4")
    s.add_argument("name"); s.add_argument("--draft", action="store_true", help="540x960 fast render")
    s.add_argument("--out"); s.add_argument("--crf", type=int, default=20)
    s.add_argument("--preset", default="veryfast", help="x264 preset (ultrafast = fastest, slow = smallest)")
    s.add_argument("--threads", type=int, default=2); s.set_defaults(fn=cmd_build)
    s = sub.add_parser("serve", help="tiny local web UI"); s.add_argument("--port", type=int, default=8765); s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("doctor", help="check requirements"); s.set_defaults(fn=cmd_doctor)
    if FROZEN and len(sys.argv) == 1:      # double-click on ReelKit.exe -> open the UI
        sys.argv.append("serve")
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
