"""音乐播放器的本地媒体服务：把音频 / 封面图安全地交给插件页面。

页面在 sandbox iframe 里读不了本地文件，这里起一个只监听 127.0.0.1 的小服务，
用 HMAC 签名的临时链接（默认 12 小时）流式输出：

- 音频：支持 Range，可以拖动进度条；
- 图片（封面）：直接整块输出。

只放行签过名的路径 + 白名单扩展名，不会变成任意文件服务器。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

AUDIO_SUFFIXES = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
ALLOWED_SUFFIXES = AUDIO_SUFFIXES | IMAGE_SUFFIXES
MAX_BYTES = 2 * 1024 * 1024 * 1024
CHUNK = 128 * 1024
_SECRET = b""


def _token_for(path: Path, expires: int) -> str:
    raw = f"{path}|{expires}".encode("utf-8")
    digest = hmac.new(_SECRET, raw, hashlib.sha256).hexdigest()[:32]
    packed = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{packed}.{digest}"


def _verify(token: str) -> Path | None:
    try:
        packed, digest = token.rsplit(".", 1)
        padded = packed + "=" * (-len(packed) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        path_text, expires_text = raw.rsplit("|", 1)
        expires = int(expires_text)
    except (ValueError, UnicodeDecodeError):
        return None
    if expires < time.time():
        return None
    expected = hmac.new(_SECRET, raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, digest):
        return None
    path = Path(path_text)
    if not path.is_file() or path.suffix.lower() not in ALLOWED_SUFFIXES:
        return None
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
    except OSError:
        return None
    return path


class Handler(BaseHTTPRequestHandler):
    server_version = "MusicPlayer/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Range")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _serve(self, head_only: bool) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            body = json.dumps({"ok": True, "pid": os.getpid()}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
            return
        if parsed.path != "/media":
            self.send_error(404, "not found")
            return
        token = (urllib.parse.parse_qs(parsed.query).get("t") or [""])[0]
        target = _verify(token)
        if target is None:
            self.send_error(403, "invalid or expired token")
            return
        try:
            size = target.stat().st_size
        except OSError:
            self.send_error(404, "missing file")
            return

        suffix = target.suffix.lower()
        ctype = mimetypes.guess_type(target.name)[0] or ("audio/mpeg" if suffix in AUDIO_SUFFIXES else "application/octet-stream")
        is_audio = suffix in AUDIO_SUFFIXES

        start = 0
        end = size - 1
        status = 200
        range_header = self.headers.get("Range")
        if is_audio and range_header and range_header.startswith("bytes="):
            spec = range_header.split("=", 1)[1].split(",")[0].strip()
            if "-" in spec:
                first, last = spec.split("-", 1)
                if first.strip():
                    start = int(first)
                if last.strip():
                    end = min(int(last), size - 1)
                if not first.strip() and last.strip():
                    start = max(0, size - int(last))
                    end = size - 1
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self._cors()
                    self.end_headers()
                    return
                status = 206
        length = end - start + 1

        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes" if is_audio else "none")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            return
        try:
            with target.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def do_GET(self) -> None:  # noqa: N802
        self._serve(False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._serve(True)


def main() -> int:
    global _SECRET
    parser = argparse.ArgumentParser(description="音乐播放器本地媒体服务")
    parser.add_argument("--port-file", required=True)
    parser.add_argument("--secret-file", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args()

    secret_path = Path(args.secret_file)
    try:
        _SECRET = secret_path.read_bytes().strip()
    except OSError:
        _SECRET = b""
    if not _SECRET:
        _SECRET = os.urandom(32)
        secret_path.parent.mkdir(parents=True, exist_ok=True)
        secret_path.write_bytes(_SECRET)

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    port = server.server_address[1]
    port_file = Path(args.port_file)
    port_file.parent.mkdir(parents=True, exist_ok=True)
    port_file.write_text(json.dumps({"port": port, "pid": os.getpid()}), encoding="utf-8")
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            port_file.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
