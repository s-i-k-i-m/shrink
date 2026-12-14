"""The .shrink container format. Made for this app.

Layout (little-endian):

    0           8 bytes   magic = b"SHRINK\\x01\\x00"
    8           4 bytes   uint32  N = manifest length
    12          N bytes   manifest = UTF-8 JSON (the file list)
    12 + N      rest      body = one XZ stream of every file, in manifest order

Manifest keys:
    format    "shrink/1"
    root      name of the packed file or folder
    kind      "dir" | "file"
    created   ISO-like time string
    count     number of files
    raw       total bytes of all files
    lossy     number of images that were converted to a smaller form
    dirs      list of relative folder paths (so empty folders come back)
    entries   [{p: relative path, s: bytes, h: sha256 hex, m: mtime, x: 1 if changed}]

The files stay in one stream, so unpacking needs no seek and the
compression gets the full benefit of one dictionary.
"""

from __future__ import annotations

import hashlib
import json
import lzma
import os
import shutil
import struct
import tempfile
import time
from pathlib import Path

MAGIC = b"SHRINK\x01\x00"
EXT = ".shrink"
CHUNK = 1 << 20
RASTER_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
MAX_INPUT = 1500 * 1024 * 1024


class ShrinkError(Exception):
    pass


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def human(n: float) -> str:
    units = ["B", "KB", "MB", "GB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.0f} {units[i]}" if (n >= 100 or i == 0) else f"{n:.1f} {units[i]}"


def _preset(raw: int) -> int:
    if raw <= 32 * 1024 * 1024:
        return 9 | lzma.PRESET_EXTREME
    if raw <= 256 * 1024 * 1024:
        return 9
    return 6


def _clean_rel(rel: str) -> str:
    """Turn any relative path into a safe one inside the container."""
    rel = str(rel).replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    parts = [p for p in rel.split("/") if p not in ("", ".", "..")]
    if not parts:
        raise ShrinkError("مسیر فایل خالی است.")
    # no drive letters, no leading slash
    parts[0] = parts[0].split(":")[-1].strip() or "file"
    return "/".join(parts)


def _safe_join(root: Path, rel: str) -> Path:
    target = Path(root).joinpath(*_clean_rel(rel).split("/"))
    root_abs = Path(root).resolve()
    if root_abs not in target.resolve().parents and target.resolve() != root_abs:
        raise ShrinkError("مسیر خطرناک در فایل پیدا شد.")
    return target


def _walk(source: Path, skip: Path | None = None) -> tuple[list[tuple[str, Path]], list[str]]:
    """Return (files as (rel, abs), empty folders as rel)."""
    files: list[tuple[str, Path]] = []
    dirs: list[str] = []
    skip_abs = skip.resolve() if skip else None

    if source.is_file():
        return [(_clean_rel(source.name), source)], []

    for base, names, filenames in os.walk(source):
        base_path = Path(base)
        names[:] = sorted(n for n in names if not _is_link(base_path / n))
        if not names and not filenames:
            rel = base_path.relative_to(source).as_posix()
            if rel != ".":
                dirs.append(rel)
        for name in sorted(filenames):
            full = base_path / name
            if _is_link(full) or not full.is_file():
                continue
            if skip_abs and full.resolve() == skip_abs:
                continue
            files.append((full.relative_to(source).as_posix(), full))
    return files, dirs


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


class _Reader:
    """Read exactly n bytes from a generator of blocks."""

    def __init__(self, blocks):
        self.blocks = iter(blocks)
        self.buf = b""

    def read(self, n: int) -> bytes:
        while len(self.buf) < n:
            try:
                self.buf += next(self.blocks)
            except StopIteration:
                break
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def _body_blocks(fp) -> "iter[bytes]":
    dec = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
    while True:
        chunk = fp.read(CHUNK)
        if not chunk:
            break
        out = dec.decompress(chunk)
        if out:
            yield out
        if dec.eof:
            break


def read_manifest(fp) -> dict:
    head = fp.read(len(MAGIC))
    if head != MAGIC:
        raise ShrinkError("این فایل shrink نیست.")
    raw = fp.read(4)
    if len(raw) != 4:
        raise ShrinkError("فایل ناقص است.")
    (n,) = struct.unpack("<I", raw)
    if n <= 0 or n > 512 * 1024 * 1024:
        raise ShrinkError("فهرست فایل خراب است.")
    blob = fp.read(n)
    if len(blob) != n:
        raise ShrinkError("فایل ناقص است.")
    try:
        manifest = json.loads(blob.decode("utf-8"))
    except Exception as exc:
        raise ShrinkError(f"فهرست فایل خوانده نشد: {exc}") from exc
    if manifest.get("format") != "shrink/1":
        raise ShrinkError("نسخه این فایل پشتیبانی نمی‌شود.")
    return manifest


# --------------------------------------------------------------------------
# pack
# --------------------------------------------------------------------------
def pack(
    source: str | Path,
    out_path: str | Path,
    optimize_images: bool = False,
    root_name: str | None = None,
    verify: bool = True,
) -> dict:
    """Compress one file or one folder into a single .shrink file."""
    source = Path(source)
    out_path = Path(out_path)
    if not source.exists():
        raise ShrinkError("مسیر ورودی پیدا نشد.")

    files, dirs = _walk(source, skip=out_path)
    if not files:
        raise ShrinkError("فایلی برای فشرده کردن نیست.")

    total_in = sum(f.stat().st_size for _, f in files)
    if total_in > MAX_INPUT:
        raise ShrinkError(f"حجم ورودی بیش از {human(MAX_INPUT)} است.")

    spool_dir = tempfile.mkdtemp(prefix="shrink-spool-")
    spool = os.path.join(spool_dir, "body.bin")
    entries: list[dict] = []
    raw_total = 0
    lossy = 0

    try:
        with open(spool, "wb") as body:
            for rel, full in files:
                data = full.read_bytes()
                suffix = full.suffix.lower()
                changed = False
                if (
                    optimize_images
                    and suffix in RASTER_EXTS
                    and len(data) > 20000
                ):
                    try:
                        from compressor import shrink_image

                        got = shrink_image(data, keep_format=False, target_ratio=10.0)
                    except Exception:
                        got = None
                    if got and len(got["bytes"]) < len(data) * 0.85:
                        data = got["bytes"]
                        lossy += 1
                        changed = True
                        stem = rel.rsplit(".", 1)[0]
                        rel = f"{stem}-small{got['ext']}"
                body.write(data)
                raw_total += len(data)
                entries.append(
                    {
                        "p": rel,
                        "s": len(data),
                        "h": hashlib.sha256(data).hexdigest(),
                        "m": int(full.stat().st_mtime),
                        "x": 1 if changed else 0,
                    }
                )

        manifest = {
            "format": "shrink/1",
            "root": root_name or source.name or "files",
            "kind": "dir" if source.is_dir() else "file",
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "count": len(entries),
            "raw": raw_total,
            "lossy": lossy,
            "dirs": dirs,
            "entries": entries,
        }
        mblob = json.dumps(manifest, ensure_ascii=False).encode("utf-8")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        comp = lzma.LZMACompressor(format=lzma.FORMAT_XZ, preset=_preset(raw_total))
        with open(out_path, "wb") as out, open(spool, "rb") as body:
            out.write(MAGIC)
            out.write(struct.pack("<I", len(mblob)))
            out.write(mblob)
            while True:
                chunk = body.read(CHUNK)
                if not chunk:
                    break
                block = comp.compress(chunk)
                if block:
                    out.write(block)
            out.write(comp.flush())
    finally:
        shutil.rmtree(spool_dir, ignore_errors=True)

    out_size = out_path.stat().st_size
    result = {
        "ok": True,
        "files": len(entries),
        "dirs": len(dirs),
        "raw": raw_total,
        "size": out_size,
        "lossy": lossy,
        "ratio": (raw_total / out_size) if out_size else 0,
        "verified": False,
        "bad": [],
    }
    if verify:
        check = verify_file(out_path)
        result["verified"] = check["ok"]
        result["bad"] = check["bad"]
    return result


# --------------------------------------------------------------------------
# read back
# --------------------------------------------------------------------------
def verify_file(path: str | Path) -> dict:
    """Decompress the whole body and compare every hash. Writes nothing."""
    bad: list[str] = []
    count = 0
    try:
        with open(path, "rb") as fp:
            manifest = read_manifest(fp)
            reader = _Reader(_body_blocks(fp))
            for entry in manifest["entries"]:
                h = hashlib.sha256()
                left = int(entry["s"])
                got = 0
                while left:
                    piece = reader.read(min(CHUNK, left))
                    if not piece:
                        raise ShrinkError("داده کنار فایل ناقص است.")
                    h.update(piece)
                    left -= len(piece)
                    got += len(piece)
                if got != entry["s"] or h.hexdigest() != entry["h"]:
                    bad.append(entry["p"])
                count += 1
    except ShrinkError as exc:
        return {"ok": False, "bad": bad, "count": count, "error": str(exc)}
    except Exception as exc:
        return {"ok": False, "bad": bad, "count": count, "error": f"خطا: {exc}"}
    return {"ok": not bad, "bad": bad, "count": count}


def info(path: str | Path) -> dict:
    with open(path, "rb") as fp:
        manifest = read_manifest(fp)
    size = os.path.getsize(path)
    raw = manifest.get("raw", 0)
    return {
        "root": manifest.get("root"),
        "kind": manifest.get("kind"),
        "count": manifest.get("count"),
        "raw": raw,
        "size": size,
        "ratio": (raw / size) if size else 0,
        "lossy": manifest.get("lossy", 0),
        "created": manifest.get("created"),
        "files": [e["p"] for e in manifest.get("entries", [])][:200],
    }


def unpack(path: str | Path, dest: str | Path, verify: bool = True) -> dict:
    """Write every file back to dest and check every hash."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    bad: list[str] = []
    written: list[str] = []
    raw = 0

    with open(path, "rb") as fp:
        manifest = read_manifest(fp)
        reader = _Reader(_body_blocks(fp))
        for entry in manifest["entries"]:
            target = _safe_join(dest, entry["p"])
            target.parent.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256()
            left = int(entry["s"])
            with open(target, "wb") as fh:
                while left:
                    piece = reader.read(min(CHUNK, left))
                    if not piece:
                        raise ShrinkError("داده فایل ناقص است.")
                    fh.write(piece)
                    h.update(piece)
                    left -= len(piece)
            try:
                os.utime(target, (time.time(), int(entry.get("m") or time.time())))
            except OSError:
                pass
            raw += int(entry["s"])
            written.append(entry["p"])
            if verify and h.hexdigest() != entry["h"]:
                bad.append(entry["p"])
        for rel in manifest.get("dirs", []):
            _safe_join(dest, rel).mkdir(parents=True, exist_ok=True)

    return {
        "ok": not bad,
        "root": manifest.get("root"),
        "kind": manifest.get("kind"),
        "count": len(written),
        "raw": raw,
        "verified": verify and not bad,
        "bad": bad,
        "files": written[:200],
    }
