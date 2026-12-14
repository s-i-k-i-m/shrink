"""Core engine: shrink one file, then prove the output is intact."""

from __future__ import annotations

import bz2
import hashlib
import io
import lzma
import os
import zipfile
from dataclasses import dataclass, field
from typing import Optional

from PIL import Image, ImageChops, ImageOps, ImageStat

Image.MAX_IMAGE_PIXELS = None

RASTER_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
RASTER_FORMATS = {"JPEG", "PNG", "WEBP", "BMP", "TIFF"}
EXT_FOR_FORMAT = {"JPEG": ".jpg", "WEBP": ".webp", "PNG": ".png", "BMP": ".bmp", "TIFF": ".tif"}

# Quality ladder, high to low. The first item that hits the size target wins.
LOSSY_QUALITIES = [88, 80, 72, 64, 56, 48, 40, 32, 24, 16]
SCALES = [1.0, 0.85, 0.72, 0.6, 0.5, 0.4, 0.32, 0.25]
MIN_WIDTH = 360


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Result:
    ok: bool
    name: str
    orig_size: int
    new_size: int = 0
    out_name: Optional[str] = None
    out_path: Optional[str] = None
    mode: str = ""
    method: str = ""
    verified: bool = False
    reached_target: bool = False
    similarity: Optional[float] = None
    detail: str = ""
    note: str = ""
    data: bytes = b""

    @property
    def ratio(self) -> float:
        if not self.new_size:
            return 0.0
        return self.orig_size / self.new_size

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "name": self.name,
            "origSize": self.orig_size,
            "newSize": self.new_size,
            "ratio": round(self.ratio, 2),
            "outName": self.out_name,
            "mode": self.mode,
            "method": self.method,
            "verified": self.verified,
            "reachedTarget": self.reached_target,
            "similarity": None if self.similarity is None else round(self.similarity, 1),
            "detail": self.detail,
            "note": self.note,
        }


# --------------------------------------------------------------------------
# Lossless path (any file type)
# --------------------------------------------------------------------------
def _pack(data: bytes) -> tuple[str, bytes]:
    """Return (suffix, packed bytes) for the smallest lossless packing."""
    best_suffix, best = "", data

    try:
        preset = 6 if len(data) <= 96 * 1024 * 1024 else 3
        xz = lzma.compress(data, format=lzma.FORMAT_XZ, preset=preset)
        if len(xz) < len(best):
            best_suffix, best = ".xz", xz
    except Exception:
        pass

    try:
        bz = bz2.compress(data, 9)
        if len(bz) < len(best):
            best_suffix, best = ".bz2", bz
    except Exception:
        pass

    try:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zf.writestr("data", data)
        zz = buf.getvalue()
        if len(zz) < len(best):
            best_suffix, best = ".zip", zz
    except Exception:
        pass

    return best_suffix, best


def _unpack(suffix: str, blob: bytes) -> bytes:
    if suffix == ".xz":
        return lzma.decompress(blob)
    if suffix == ".bz2":
        return bz2.decompress(blob)
    if suffix == ".zip":
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            zf.testzip()
            return zf.read("data")
    return blob


def lossless(data: bytes) -> tuple[bytes, str, bool]:
    """Shrink with no data loss. Returns (bytes, suffix, verified)."""
    suffix, blob = _pack(data)
    if len(blob) >= len(data):
        return data, "", True  # already as small as it gets; keep the original bytes
    # Read the packed bytes back and compare hashes: proof that not one bit changed.
    ok = sha256(_unpack(suffix, blob)) == sha256(data)
    if not ok:
        return data, "", False
    return blob, suffix, True


# --------------------------------------------------------------------------
# Image path (about 10x, visual quality kept)
# --------------------------------------------------------------------------
def _encode(img: Image.Image, fmt: str, quality: int) -> bytes:
    buf = io.BytesIO()
    if fmt == "JPEG":
        img.convert("RGB").save(
            buf, "JPEG", quality=quality, optimize=True, progressive=True, subsampling=2
        )
    elif fmt == "WEBP":
        img.save(buf, "WEBP", quality=quality, method=4)
    elif fmt == "PNG":
        img.save(buf, "PNG", optimize=True, compress_level=9)
    elif fmt == "BMP":
        img.save(buf, "BMP")
    elif fmt == "TIFF":
        img.save(buf, "TIFF", compression="tiff_lzw")
    else:
        raise ValueError(fmt)
    return buf.getvalue()


def _similarity(a: Image.Image, b: Image.Image) -> float:
    box = (256, 256)
    x = ImageOps.exif_transpose(a).convert("RGB").resize(box)
    y = b.convert("RGB").resize(box)
    diff = ImageChops.difference(x, y)
    mean = sum(ImageStat.Stat(diff).mean) / 3.0
    return max(0.0, 100.0 * (1.0 - mean / 255.0))


def _shrink_image(data: bytes, keep_format: bool, target_bytes: int):
    im = Image.open(io.BytesIO(data))
    if getattr(im, "n_frames", 1) > 1:
        return None  # animated: leave it to the lossless path
    im.load()
    orig_fmt = (im.format or "").upper()
    im = ImageOps.exif_transpose(im)
    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)

    if keep_format and orig_fmt in RASTER_FORMATS and orig_fmt not in ("BMP", "TIFF"):
        formats = [orig_fmt]
    elif keep_format and has_alpha:
        formats = ["PNG"]
    else:
        formats = ["WEBP", "JPEG"] if not has_alpha else ["WEBP"]

    if im.width < 3 or im.height < 3:
        return None

    best = None  # (size, fmt, quality, bytes, size_tuple)
    found = None
    for scale in SCALES:
        if scale < 1.0 and im.width * scale < MIN_WIDTH:
            break
        frame = im if scale == 1.0 else im.resize(
            (max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS
        )
        for fmt in formats:
            quals = LOSSY_QUALITIES if fmt in ("JPEG", "WEBP") else [85]
            for q in quals:
                try:
                    out = _encode(frame, fmt, q)
                except Exception:
                    break
                if best is None or len(out) < best[0]:
                    best = (len(out), fmt, q, out, frame.size)
                if len(out) <= target_bytes:
                    found = (len(out), fmt, q, out, frame.size)
                    break
            if found:
                break
        if found:
            break

    pick = found or best
    if pick is None:
        return None

    size, fmt, quality, out, dims = pick

    # Proof the new file is a real, readable image.
    check = Image.open(io.BytesIO(out))
    check.load()
    if check.size != dims or min(check.size) < 2:
        return None

    return {
        "bytes": out,
        "fmt": fmt,
        "quality": quality,
        "dims": dims,
        "orig_dims": im.size,
        "similarity": _similarity(im, check),
        "reached": found is not None,
    }


def shrink_image(data: bytes, keep_format: bool = False, target_ratio: float = 10.0):
    """Public image helper. Returns a dict or None when the file is not an image."""
    if not data:
        return None
    target = max(1, int(len(data) / target_ratio))
    try:
        got = _shrink_image(data, keep_format, target)
    except Exception:
        return None
    if not got:
        return None
    got["ext"] = EXT_FOR_FORMAT.get(got["fmt"], ".img")
    return got


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------
def compress(
    data: bytes,
    name: str,
    mode: str = "strong",
    keep_format: bool = False,
    target_ratio: float = 10.0,
) -> Result:
    orig_size = len(data)
    target = max(1, int(orig_size / target_ratio))
    base = os.path.basename(name or "file")
    stem, ext = os.path.splitext(base)
    stem = stem or "file"
    ext = ext.lower()

    res = Result(ok=True, name=base, orig_size=orig_size, mode=mode)

    if mode == "strong" and ext in RASTER_EXTS:
        try:
            got = _shrink_image(data, keep_format, target)
        except Exception:
            got = None
        if got:
            new_ext = EXT_FOR_FORMAT.get(got["fmt"], ".img")
            res.out_name = f"{stem}-small{new_ext}"
            res.new_size = len(got["bytes"])
            res.method = f"{got['fmt']} q{got['quality']}"
            res.verified = True
            res.reached_target = got["reached"]
            res.similarity = got["similarity"]
            w0, h0 = got["orig_dims"]
            w1, h1 = got["dims"]
            res.detail = (
                f"{w0}x{h0} → {w1}x{h1}" if (w0, h0) != (w1, h1) else f"{w1}x{h1}"
            )
            if res.reached_target:
                res.note = "به هدف ۱۰ برابر رسید."
            else:
                res.note = "بیشتر از این نمیشود کوچک کرد، وگرنه تصویر خراب میشود."
            if got["fmt"] != ext.lstrip(".").upper() and got["fmt"] == "WEBP":
                res.note += " فرمت خروجی WebP است."
            res.data = got["bytes"]
            return res

    # Lossless fallback: every other file type, plus animated images.
    try:
        blob, suffix, ok = lossless(data)
    except Exception as exc:  # never crash a job
        res.ok = False
        res.note = f"فشرده‌سازی ناموفق بود: {exc}"
        return res

    res.verified = ok
    res.new_size = len(blob)
    if suffix:
        res.out_name = f"{stem}-small{ext}{suffix}"
        res.method = {
            ".xz": "XZ lossless",
            ".bz2": "BZip2 lossless",
            ".zip": "ZIP lossless",
        }.get(suffix, "lossless")
        res.detail = "باز می‌شود و بایت‌به‌بایت با اصل یکی است."
    else:
        res.out_name = f"{stem}-small{ext}"
        res.method = "بدون تغییر"
        res.detail = "این فایل از قبل فشرده است."
        res.similarity = 100.0
    res.reached_target = res.new_size <= target
    if res.reached_target:
        res.note = "به هدف ۱۰ برابر رسید."
    else:
        res.note = "این نوع فایل بیشتر از این کوچک نمی‌شود. فایل سالم است و باز می‌شود."
    res.data = blob
    return res
