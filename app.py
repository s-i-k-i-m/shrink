"""Local web app: pack files and folders into .shrink, then open them again."""

from __future__ import annotations

import json
import mimetypes
import os
import shutil
import tempfile
import time
import urllib.parse
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import shrink_format as sf

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, "static")
JOBS = os.path.join(tempfile.gettempdir(), "shrink-jobs")
MAX_UPLOAD = sf.MAX_INPUT
HOST = "127.0.0.1"
PORT = int(os.environ.get("SHRINKER_PORT", "8765"))
CHUNK = 1 << 20

os.makedirs(JOBS, exist_ok=True)


def clean_old_jobs(max_age_hours: int = 6) -> None:
    limit = time.time() - max_age_hours * 3600
    for entry in os.listdir(JOBS):
        path = os.path.join(JOBS, entry)
        try:
            if os.path.getmtime(path) < limit:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


class Handler(BaseHTTPRequestHandler):
    server_version = "Shrink/1.0"

    def log_message(self, fmt, *args):
        pass

    # ---------------- small helpers ----------------
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: int, payload: dict) -> None:
        self._send(
            200 if status == 200 else status,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _send_file(self, path: str, download_name: str | None = None) -> None:
        if not os.path.isfile(path):
            return self._json(404, {"ok": False, "error": "فایل پیدا نشد."})
        size = os.path.getsize(path)
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        if download_name:
            quoted = urllib.parse.quote(download_name)
            self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted}")
        self.end_headers()
        with open(path, "rb") as fh:
            while True:
                block = fh.read(CHUNK)
                if not block:
                    break
                try:
                    self.wfile.write(block)
                except (BrokenPipeError, ConnectionResetError):
                    return

    def _read_body(self, target: str, limit: int = MAX_UPLOAD) -> int:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            raise ValueError("فایلی فرستاده نشد.")
        if length > limit:
            raise ValueError(f"فایل بزرگ‌تر از حد {sf.human(limit)} است.")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        left = length
        with open(target, "wb") as fh:
            while left:
                block = self.rfile.read(min(CHUNK, left))
                if not block:
                    break
                fh.write(block)
                left -= len(block)
        if left:
            raise ValueError("دریافت فایل ناقص بود.")
        return length

    def _query(self) -> dict:
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

    # ---------------- GET ----------------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            return self._send_file(os.path.join(STATIC, "index.html"))
        if path.startswith("/static/"):
            target = os.path.join(STATIC, path[len("/static/"):])
            if os.path.isfile(target):
                return self._send_file(target)
            return self._json(404, {"ok": False, "error": "not found"})
        if path.startswith("/api/file/"):
            job = path[len("/api/file/"):].strip("/")
            meta_path = os.path.join(JOBS, job, "meta.json")
            if not os.path.isfile(meta_path):
                return self._json(404, {"ok": False, "error": "فایل پیدا نشد."})
            with open(meta_path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            out = os.path.join(JOBS, job, meta["outName"])
            return self._send_file(out, meta["outName"])
        return self._json(404, {"ok": False, "error": "not found"})

    # ---------------- POST ----------------
    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        try:
            if path == "/api/pack/init":
                return self._pack_init()
            if path == "/api/pack/add":
                return self._pack_add()
            if path == "/api/pack/finish":
                return self._pack_finish()
            if path == "/api/unpack":
                return self._unpack()
        except ValueError as exc:
            return self._json(400, {"ok": False, "error": str(exc)})
        except sf.ShrinkError as exc:
            return self._json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            return self._json(500, {"ok": False, "error": f"خطای داخلی: {exc}"})
        return self._json(404, {"ok": False, "error": "not found"})

    def _pack_init(self) -> None:
        q = self._query()
        name = sf._clean_rel(q.get("name", ["بسته"])[0]).split("/")[-1] or "بسته"
        sid = uuid.uuid4().hex
        folder = os.path.join(JOBS, sid)
        os.makedirs(os.path.join(folder, "in"), exist_ok=True)
        with open(os.path.join(folder, "job.json"), "w", encoding="utf-8") as fh:
            json.dump({"name": name}, fh, ensure_ascii=False)
        self._json(200, {"ok": True, "sid": sid, "name": name})

    def _pack_add(self) -> None:
        q = self._query()
        sid = q.get("sid", [""])[0]
        rel = q.get("path", [""])[0]
        folder = os.path.join(JOBS, sid)
        if not sid or not os.path.isdir(folder):
            return self._json(400, {"ok": False, "error": "نشست منقضی شد. دوباره امتحان کن."})
        target = sf._safe_join(os.path.join(folder, "in"), rel)
        self._read_body(str(target))
        self._json(200, {"ok": True, "size": os.path.getsize(str(target))})

    def _pack_finish(self) -> None:
        q = self._query()
        sid = q.get("sid", [""])[0]
        images = q.get("images", ["0"])[0] in ("1", "true", "yes")
        folder = os.path.join(JOBS, sid)
        job_path = os.path.join(folder, "job.json")
        if not sid or not os.path.isfile(job_path):
            return self._json(400, {"ok": False, "error": "نشست منقضی شد. دوباره امتحان کن."})
        with open(job_path, "r", encoding="utf-8") as fh:
            name = json.load(fh)["name"]

        src = os.path.join(folder, "in")
        out_name = f"{name}{sf.EXT}"
        out_path = os.path.join(folder, out_name)
        result = sf.pack(src, out_path, optimize_images=images, root_name=name)

        with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"outName": out_name}, fh, ensure_ascii=False)
        shutil.rmtree(src, ignore_errors=True)

        self._json(
            200,
            {
                "ok": True,
                "id": sid,
                "outName": out_name,
                "files": result["files"],
                "dirs": result["dirs"],
                "origSize": result["raw"],
                "newSize": result["size"],
                "ratio": round(result["ratio"], 2),
                "lossy": result["lossy"],
                "verified": result["verified"],
                "bad": result["bad"],
            },
        )

    def _unpack(self) -> None:
        q = self._query()
        name = os.path.basename(q.get("name", ["file.shrink"])[0]) or "file.shrink"
        jid = uuid.uuid4().hex
        folder = os.path.join(JOBS, jid)
        os.makedirs(folder, exist_ok=True)
        archive = os.path.join(folder, "in.shrink")
        try:
            self._read_body(archive)
            report = sf.unpack(archive, os.path.join(folder, "out"))
        except sf.ShrinkError as exc:
            shutil.rmtree(folder, ignore_errors=True)
            return self._json(400, {"ok": False, "error": str(exc)})

        # Hand the files back as one zip, so folders keep their shape.
        out_dir = os.path.join(folder, "out")
        root = report.get("root") or os.path.splitext(name)[0]
        zip_name = f"{root}-restored.zip"
        zip_path = os.path.join(folder, zip_name)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for base, _dirs, filenames in os.walk(out_dir):
                for fname in filenames:
                    full = os.path.join(base, fname)
                    rel = os.path.relpath(full, out_dir).replace("\\", "/")
                    zf.write(full, f"{root}/{rel}" if report.get("kind") == "dir" else rel)
        shutil.rmtree(out_dir, ignore_errors=True)
        os.remove(archive)

        with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"outName": zip_name}, fh, ensure_ascii=False)
        self._json(
            200,
            {
                "ok": True,
                "id": jid,
                "outName": zip_name,
                "files": report["count"],
                "origSize": report["raw"],
                "newSize": os.path.getsize(zip_path),
                "root": root,
                "kind": report["kind"],
                "verified": report["verified"],
                "bad": report["bad"],
                "zipSize": os.path.getsize(zip_path),
            },
        )


def main() -> None:
    clean_old_jobs()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Shrink running: http://{HOST}:{PORT}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
