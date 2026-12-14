"""Lossless packing engine: pick the smallest codec for whatever is inside.

Three compressors are tried on a sample of the data, plus type-aware filters
that help binaries far more than a generic compressor can:

    exec_x86   PE/ELF x86       -> XZ with the BCJ x86 filter
    exec_arm   ELF ARM/AArch64  -> XZ with the BCJ ARM filter
    wav        RIFF/WAVE        -> XZ with a 16-bit delta filter
    general    everything else  -> XZ, Zstandard, or Brotli, whichever wins

Everything is streamed in 1 MB blocks, so a 1.5 GB file never sits in RAM.
"""

from __future__ import annotations

import lzma
import os

try:
    import zstandard as zstd
except Exception:  # pragma: no cover - optional
    zstd = None

try:
    import brotli
except Exception:  # pragma: no cover - optional
    brotli = None

CHUNK = 1 << 20
SAMPLE_PER_PIECE = 4 << 20
BROTLI_MAX_BODY = 64 << 20
BROTLI_ONE_SHOT_MAX = 48 << 20
TEXT_SNIFF = 1 << 16

BUCKETS = ("general", "exec_x86", "exec_arm", "wav")


def capabilities() -> dict:
    return {
        "xz": True,
        "zstd": zstd is not None,
        "brotli": brotli is not None,
        "zstdVersion": getattr(zstd, "__version__", None) if zstd else None,
    }


def human(n: float) -> str:
    units = ["B", "KB", "MB", "GB"]
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.0f} {units[i]}" if (n >= 100 or i == 0) else f"{n:.1f} {units[i]}"


# --------------------------------------------------------------------------
# classify + filter chain
# --------------------------------------------------------------------------
def bucket_for(head: bytes) -> str:
    """Pick the stream a file belongs to from its first bytes."""
    if head[:2] == b"MZ":
        return "exec_x86"
    if head[:4] == b"\x7fELF" and len(head) >= 20:
        machine = int.from_bytes(head[18:20], "little")
        return "exec_arm" if machine in (0x28, 0xB7) else "exec_x86"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    return "general"


def preset_for(raw: int) -> int:
    if raw <= 32 * 1024 * 1024:
        return 9 | lzma.PRESET_EXTREME
    if raw <= 256 * 1024 * 1024:
        return 9
    return 6


def _xz_filters(bucket: str, preset: int) -> list[dict]:
    chain: list[dict] = []
    if bucket == "exec_x86":
        chain.append({"id": lzma.FILTER_X86})
    elif bucket == "exec_arm":
        chain.append({"id": lzma.FILTER_ARM})
    elif bucket == "wav":
        chain.append({"id": lzma.FILTER_DELTA, "dist": 2})
    chain.append({"id": lzma.FILTER_LZMA2, "preset": preset})
    return chain


def looks_text(sample: bytes) -> bool:
    if not sample:
        return False
    piece = sample[:TEXT_SNIFF]
    if piece.count(b"\x00") > len(piece) // 100:
        return False
    ok = sum(1 for b in piece if b in (9, 10, 13) or 32 <= b < 127 or b >= 0x80)
    return ok / len(piece) > 0.85


# --------------------------------------------------------------------------
# one-shot compressors (for samples and small files)
# --------------------------------------------------------------------------
def _xz_bytes(data: bytes, bucket: str, preset: int) -> bytes:
    return lzma.compress(data, format=lzma.FORMAT_XZ, filters=_xz_filters(bucket, preset))


def _zstd_ctx(level: int, threads: int = 0):
    if zstd is None:
        return None
    attempts = [
        dict(level=level, threads=threads, write_checksum=True,
             write_content_size=True, enable_ldm=True),
        dict(level=level, threads=threads, write_checksum=True,
             write_content_size=True),
        dict(level=level),
    ]
    for kwargs in attempts:
        try:
            return zstd.ZstdCompressor(**kwargs)
        except (TypeError, ValueError):
            continue
    return None


def _zstd_bytes(data: bytes, level: int = 22) -> bytes | None:
    ctx = _zstd_ctx(level, 0)
    if ctx is None:
        return None
    try:
        return ctx.compress(data)
    except Exception:
        return None


def _brotli_bytes(data: bytes, text: bool) -> bytes | None:
    if brotli is None:
        return None
    mode = getattr(brotli, "MODE_TEXT", 1) if text else getattr(brotli, "MODE_GENERIC", 0)
    try:
        return brotli.compress(data, quality=11, lgwin=24, mode=mode)
    except TypeError:
        try:
            return brotli.compress(data, quality=11)
        except Exception:
            return None
    except Exception:
        return None


def sample_file(path: str | os.PathLike, size: int | None = None) -> bytes:
    """Read up to 4 MB from the start, middle and end of a file."""
    if size is None:
        size = os.path.getsize(path)
    if size <= SAMPLE_PER_PIECE * 3:
        with open(path, "rb") as fh:
            return fh.read()
    pieces = []
    with open(path, "rb") as fh:
        fh.seek(0)
        pieces.append(fh.read(SAMPLE_PER_PIECE))
        fh.seek(max(0, size // 2 - SAMPLE_PER_PIECE // 2))
        pieces.append(fh.read(SAMPLE_PER_PIECE))
        fh.seek(max(0, size - SAMPLE_PER_PIECE))
        pieces.append(fh.read(SAMPLE_PER_PIECE))
    return b"".join(pieces)


# --------------------------------------------------------------------------
# codec choice
# --------------------------------------------------------------------------
def choose_codec(sample: bytes, bucket: str, total: int, fast: bool = False) -> str:
    """Return the codec id that packed the sample smallest."""
    if fast and zstd is not None:
        return "zstd"
    if not sample or len(sample) < 4096:
        return "xz"
    if not sample:
        return "raw"

    preset = preset_for(max(total, len(sample)))
    scores: dict[str, int] = {}

    try:
        scores["xz"] = len(_xz_bytes(sample, bucket, preset))
    except Exception:
        pass

    zsize = _zstd_bytes(sample, 19)
    if zsize is not None:
        scores["zstd"] = len(zsize)

    if brotli is not None and total <= BROTLI_MAX_BODY:
        bsize = _brotli_bytes(sample, looks_text(sample))
        if bsize is not None:
            scores["br"] = len(bsize)

    if bucket in ("exec_x86", "exec_arm", "wav"):
        # Score the block-filtered XZ separately; it only wins when the filter
        # actually pays for itself on this data.
        codec_id = {"exec_x86": "xz:bcj", "exec_arm": "xz:bcjarm", "wav": "xz:delta"}[bucket]
        try:
            scores[codec_id] = len(_xz_bytes(sample, bucket, preset))
        except Exception:
            pass
        try:
            plain = lzma.compress(sample, format=lzma.FORMAT_XZ,
                                  filters=[{"id": lzma.FILTER_LZMA2, "preset": preset}])
            scores["xz"] = len(plain)
        except Exception:
            pass

    if not scores:
        return "raw"
    best = min(scores, key=scores.get)
    return best


# --------------------------------------------------------------------------
# streaming writers
# --------------------------------------------------------------------------
def _copy_stream(src, dst, progress=None, total: int | None = None) -> None:
    done = 0
    while True:
        chunk = src.read(CHUNK)
        if not chunk:
            break
        dst.write(chunk)
        done += len(chunk)
        if progress:
            progress(done, total or done)


def _stream_xz(src, dst, bucket: str, preset: int, progress=None, total=None) -> None:
    comp = lzma.LZMACompressor(format=lzma.FORMAT_XZ, filters=_xz_filters(bucket, preset))
    done = 0
    while True:
        chunk = src.read(CHUNK)
        if not chunk:
            break
        dst.write(comp.compress(chunk))
        done += len(chunk)
        if progress:
            progress(done, total or done)
    dst.write(comp.flush())


def _stream_zstd(src, dst, progress=None, total=None) -> bool:
    level = 22 if (total or 0) <= 512 * 1024 * 1024 else 19
    threads = min(os.cpu_count() or 1, 8)
    for use_threads in (threads, 0):
        ctx = _zstd_ctx(level, use_threads)
        if ctx is None:
            return False
        try:
            obj = ctx.compressobj()
            done = 0
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                dst.write(obj.compress(chunk))
                done += len(chunk)
                if progress:
                    progress(done, total or done)
            dst.write(obj.flush())
            return True
        except Exception:
            # Roll back and retry single-threaded, then eventually give up.
            try:
                dst.seek(0)
                dst.truncate(0)
                src.seek(0)
            except Exception:
                return False
    return False


def _stream_brotli(src, dst, progress=None, total=None) -> bool:
    if brotli is None or not hasattr(brotli, "Compressor"):
        return False
    try:
        comp = brotli.Compressor(quality=11, lgwin=24)
    except TypeError:
        try:
            comp = brotli.Compressor()
        except Exception:
            return False
    done = 0
    try:
        while True:
            chunk = src.read(CHUNK)
            if not chunk:
                break
            dst.write(comp.process(chunk))
            done += len(chunk)
            if progress:
                progress(done, total or done)
        dst.write(comp.finish())
        return True
    except Exception:
        return False


def write_stream(src_path: str | os.PathLike, dst_path: str | os.PathLike,
                 codec: str, preset: int | None = None, progress=None) -> int:
    """Compress src_path into dst_path with the given codec. Returns size."""
    total = os.path.getsize(src_path)
    if preset is None:
        preset = preset_for(total)
    bucket = {"xz:bcj": "exec_x86", "xz:bcjarm": "exec_arm",
              "xz:delta": "wav"}.get(codec, "general")

    with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
        if codec == "raw":
            _copy_stream(src, dst, progress, total)
        elif codec == "zstd":
            if not _stream_zstd(src, dst, progress, total):
                src.seek(0)
                dst.seek(0)
                dst.truncate(0)
                _stream_xz(src, dst, bucket, preset, progress, total)
        elif codec == "br":
            if not _stream_brotli(src, dst, progress, total):
                src.seek(0)
                dst.seek(0)
                dst.truncate(0)
                _stream_xz(src, dst, bucket, preset, progress, total)
        else:
            _stream_xz(src, dst, bucket, preset, progress, total)
    return os.path.getsize(dst_path)


# --------------------------------------------------------------------------
# decompression
# --------------------------------------------------------------------------
def decompress(codec: str, blob: bytes) -> bytes:
    if codec in ("xz", "xz:bcj", "xz:bcjarm", "xz:delta"):
        return lzma.decompress(blob)
    if codec == "zstd":
        if zstd is None:
            raise ValueError("zstd is not installed")
        return zstd.ZstdDecompressor().decompress(blob)
    if codec == "br":
        if brotli is None:
            raise ValueError("brotli is not installed")
        return brotli.decompress(blob)
    if codec in ("raw", "store"):
        return blob
    raise ValueError(f"unknown codec: {codec}")


class _FeedReader:
    """Pull decompressed bytes out of a compressed block limited to `limit`."""

    def __init__(self, feed, fp, limit: int):
        self._feed = feed
        self._fp = fp
        self._left = limit
        self._buf = bytearray()
        self._eof = False

    def read(self, n: int) -> bytes:
        while len(self._buf) < n and not self._eof:
            if self._left <= 0:
                self._eof = True
                break
            chunk = self._fp.read(min(CHUNK, self._left))
            if not chunk:
                self._eof = True
                break
            self._left -= len(chunk)
            try:
                out = self._feed(chunk)
            except Exception:
                self._eof = True
                break
            if out:
                self._buf.extend(out)
            elif self._left <= 0:
                self._eof = True
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out


def stream_reader(codec: str, fp, limit: int):
    """Return a reader that decompresses exactly `limit` bytes of input."""
    if codec in ("xz", "xz:bcj", "xz:bcjarm", "xz:delta"):
        dec = lzma.LZMADecompressor(format=lzma.FORMAT_XZ)
        return _FeedReader(dec.decompress, fp, limit)
    if codec == "zstd":
        if zstd is None:
            raise ValueError("zstd is not installed")
        obj = zstd.ZstdDecompressor().decompressobj()
        return _FeedReader(obj.decompress, fp, limit)
    if codec == "br":
        if brotli is None:
            raise ValueError("brotli is not installed")
        dec = brotli.Decompressor()
        feed = getattr(dec, "process", None) or getattr(dec, "decompress", None)
        if feed is None:
            raise ValueError("brotli decompressor is unsupported")
        return _FeedReader(feed, fp, limit)
    if codec == "raw":
        return _FeedReader(lambda chunk: chunk, fp, limit)
    raise ValueError(f"unknown codec: {codec}")


def sha256_file(path: str | os.PathLike, buf_size: int = CHUNK) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(buf_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()
