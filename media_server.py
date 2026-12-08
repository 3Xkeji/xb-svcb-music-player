"""音乐播放器的本地媒体服务：把音频 / 封面图安全地交给插件页面。

页面在 sandbox iframe 里读不了本地文件，这里起一个只监听 127.0.0.1 的小服务，
用 HMAC 签名的临时链接（默认 12 小时）流式输出：

- 音频：支持 Range，可以拖动进度条；
- 图片（封面）：直接整块输出。

只放行签过名的路径 + 白名单扩展名，不会变成任意文件服务器。

进程生命周期（2.0.1 起）：

- 启动时沿父进程链向上找宿主的 XB-SVCB 主进程（跳过 venv 的 python.exe 启动器
  和插件 Worker），用 ``WaitForSingleObject`` 盯着这个进程：宿主一退出，本服务
  马上关闭端口文件并退出，不会再留下需要手动结束的 python.exe；
- 万一找不到宿主进程（例如开发模式下直接调用），退化为「空闲超时」自动退出；
- 宿主禁用插件时会带签名令牌请求 ``/shutdown``，立即退出；
- 本进程不创建任何控制台窗口：调用方用 pythonw + CREATE_NO_WINDOW 启动，自身
  启动时也会把可能出现的控制台窗口再隐藏一次。
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import hmac
import json
import mimetypes
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MEDIA_VERSION = 3
AUDIO_SUFFIXES = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
ALLOWED_SUFFIXES = AUDIO_SUFFIXES | IMAGE_SUFFIXES
MAX_BYTES = 2 * 1024 * 1024 * 1024
CHUNK = 128 * 1024
_SECRET = b""

# 运行状态：请求计数用于空闲超时，_STOP 由任意线程置位后主线程收尾退出。
_ACTIVITY_LOCK = threading.Lock()
_ACTIVE_REQUESTS = 0
_LAST_REQUEST = time.time()
_STOP = threading.Event()
_OWNER_PID = 0
_WATCHDOG = "pending"

_IS_WINDOWS = os.name == "nt"
_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WAIT_OBJECT_0 = 0x00000000
_TH32CS_SNAPPROCESS = 0x00000002
_SW_HIDE = 0

# 这些进程是「包着我们的启动器 / 终端」，真正的宿主在它们上面。
_SHELL_EXES = {
    "pwsh.exe",
    "powershell.exe",
    "cmd.exe",
    "conhost.exe",
    "wt.exe",
    "windowsterminal.exe",
    "explorer.exe",
    "bash.exe",
    "sh.exe",
    "code.exe",
    "devenv.exe",
    "pycharm64.exe",
    "idea64.exe",
}

if _IS_WINDOWS:
    from ctypes import wintypes

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _KERNEL32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _KERNEL32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _KERNEL32.Process32FirstW.restype = wintypes.BOOL
    _KERNEL32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _KERNEL32.Process32NextW.restype = wintypes.BOOL
    _KERNEL32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _KERNEL32.OpenProcess.restype = wintypes.HANDLE
    _KERNEL32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _KERNEL32.WaitForSingleObject.restype = wintypes.DWORD
    _KERNEL32.CloseHandle.argtypes = [wintypes.HANDLE]
    _KERNEL32.CloseHandle.restype = wintypes.BOOL
    _KERNEL32.GetConsoleWindow.restype = wintypes.HWND
    _KERNEL32.GetConsoleProcessList.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    _KERNEL32.GetConsoleProcessList.restype = wintypes.DWORD
    _KERNEL32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _KERNEL32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _USER32 = ctypes.WinDLL("user32", use_last_error=True)
    _USER32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _USER32.ShowWindow.restype = wintypes.BOOL
    _USER32.IsWindowVisible.argtypes = [wintypes.HWND]
    _USER32.IsWindowVisible.restype = wintypes.BOOL


# --------------------------------------------------------------- 进程生命周期


def _hide_console() -> None:
    """隐藏属于本进程的控制台窗口（只有在独占控制台时才动手）。"""
    if not _IS_WINDOWS:
        return
    try:
        hwnd = _KERNEL32.GetConsoleWindow()
        if not hwnd or not _USER32.IsWindowVisible(hwnd):
            return
        buffer = (ctypes.c_uint32 * 4)()
        if int(_KERNEL32.GetConsoleProcessList(buffer, 4)) > 1:
            return
        _USER32.ShowWindow(hwnd, _SW_HIDE)
    except Exception:  # noqa: BLE001 - 隐藏窗口失败不影响服务本身
        return


def _process_table() -> dict[int, tuple[int, str]]:
    """pid -> (父 pid, 进程 exe 文件名)。取不到时返回空表。"""
    if not _IS_WINDOWS:
        return {}
    try:
        snapshot = _KERNEL32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    except OSError:
        return {}
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return {}
    entry = _PROCESSENTRY32W()
    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
    table: dict[int, tuple[int, str]] = {}
    try:
        more = _KERNEL32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            table[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), str(entry.szExeFile))
            more = _KERNEL32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _KERNEL32.CloseHandle(snapshot)
    return table


def _find_owner() -> tuple[int, str]:
    """向上找宿主主进程：跳过 python 解释器 / venv 启动器，返回 (pid, exe)。"""
    table = _process_table()
    if not table:
        return 0, ""
    pid = os.getpid()
    last_python = 0
    last_python_exe = ""
    for _ in range(10):
        parent = table.get(pid, (0, ""))[0]
        if not parent:
            return last_python, last_python_exe
        parent_exe = os.path.basename(table.get(parent, (0, ""))[1]).lower()
        if not parent_exe:
            return last_python, last_python_exe
        if parent_exe.startswith("python") or parent_exe in {"py.exe", "pyw.exe", "py3.exe"}:
            last_python = parent
            last_python_exe = parent_exe
            pid = parent
            continue
        if parent_exe in _SHELL_EXES:
            # 开发模式下宿主本身就是 python.exe，再往上就是终端；这时选最后一个
            # python 祖先（也就是宿主的 python 进程）。
            return last_python, last_python_exe
        return parent, parent_exe
    return last_python, last_python_exe


def _image_name(handle) -> str:
    try:
        size = ctypes.wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not _KERNEL32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return os.path.basename(str(buffer.value)).lower()
    except Exception:  # noqa: BLE001
        return ""


def _open_owner(pid: int, expected_exe: str) -> int | None:
    """取得宿主进程句柄；进程已退出或 pid 已被复用（exe 对不上）时返回 None。"""
    if not _IS_WINDOWS or pid <= 0:
        return None
    try:
        handle = _KERNEL32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    except OSError:
        return None
    if not handle:
        return None
    actual = _image_name(handle)
    if expected_exe and actual and actual != expected_exe:
        _KERNEL32.CloseHandle(handle)
        return None
    return handle


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if _IS_WINDOWS:
        handle = _open_owner(pid, "")
        if not handle:
            return False
        try:
            return _KERNEL32.WaitForSingleObject(handle, 0) != _WAIT_OBJECT_0
        finally:
            _KERNEL32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _idle_seconds() -> float:
    with _ACTIVITY_LOCK:
        if _ACTIVE_REQUESTS > 0:
            return 0.0
        return max(0.0, time.time() - _LAST_REQUEST)


def _supervise(owner_pid: int, owner_exe: str, idle_timeout: float) -> None:
    """守卫线程：宿主退出或长时间空闲时，让服务自己收摊。"""
    global _OWNER_PID, _WATCHDOG
    _OWNER_PID = int(owner_pid or 0)
    handle = None
    try:
        handle = _open_owner(_OWNER_PID, owner_exe) if _OWNER_PID else None
        if handle:
            _WATCHDOG = "process"
            while not _STOP.wait(0.5):
                if _KERNEL32.WaitForSingleObject(handle, 0) == _WAIT_OBJECT_0:
                    return
        elif _OWNER_PID and not _IS_WINDOWS:
            _WATCHDOG = "process"
            while not _STOP.wait(1.0):
                if not _pid_alive(_OWNER_PID):
                    return
        elif idle_timeout > 0:
            _WATCHDOG = "idle"
            while not _STOP.wait(1.0):
                if _idle_seconds() >= idle_timeout:
                    return
        else:
            _WATCHDOG = "none"
    except Exception:  # noqa: BLE001 - 守卫线程出错时退化为空闲守候，绝不能让服务永远留着
        try:
            if idle_timeout > 0:
                _WATCHDOG = "idle"
                while not _STOP.wait(1.0):
                    if _idle_seconds() >= idle_timeout:
                        return
        except Exception:  # noqa: BLE001
            pass
    finally:
        if handle:
            try:
                _KERNEL32.CloseHandle(handle)
            except OSError:
                pass
        _STOP.set()


def _begin_request() -> None:
    global _ACTIVE_REQUESTS, _LAST_REQUEST
    with _ACTIVITY_LOCK:
        _ACTIVE_REQUESTS += 1
        _LAST_REQUEST = time.time()


def _end_request() -> None:
    global _ACTIVE_REQUESTS, _LAST_REQUEST
    with _ACTIVITY_LOCK:
        if _ACTIVE_REQUESTS > 0:
            _ACTIVE_REQUESTS -= 1
        _LAST_REQUEST = time.time()


# ------------------------------------------------------------------ 签名链接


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


def _verify_shutdown(token: str) -> bool:
    """校验带 HMAC 的关闭令牌（只有拿到插件密钥的调用方才能让服务退出）。"""
    try:
        packed, digest = token.rsplit(".", 1)
        padded = packed + "=" * (-len(packed) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        kind, expires_text = raw.split("|", 1)
        expires = int(expires_text)
    except (ValueError, UnicodeDecodeError):
        return False
    if kind != "shutdown" or expires < time.time():
        return False
    expected = hmac.new(_SECRET, raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(expected, digest)


# ---------------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = f"MusicPlayer/{MEDIA_VERSION}"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        return

    def _cors(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Range")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.end_headers()

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve(self, head_only: bool) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._json(
                200,
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "version": MEDIA_VERSION,
                    "watchdog": _WATCHDOG,
                    "owner": _OWNER_PID,
                },
            )
            return
        if parsed.path == "/shutdown":
            token = (urllib.parse.parse_qs(parsed.query).get("t") or [""])[0]
            if not _verify_shutdown(token):
                self.send_error(403, "invalid token")
                return
            self._json(200, {"ok": True, "pid": os.getpid()})
            _STOP.set()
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
        _begin_request()
        try:
            self._serve(False)
        finally:
            _end_request()

    def do_HEAD(self) -> None:  # noqa: N802
        _begin_request()
        try:
            self._serve(True)
        finally:
            _end_request()


# ---------------------------------------------------------------------- 入口


def _remove_port_file(port_file: Path, port: int) -> None:
    """只删除属于自己的端口文件，避免把后来者的文件删掉。"""
    try:
        data = json.loads(port_file.read_text(encoding="utf-8"))
        if int((data or {}).get("port") or 0) == port:
            port_file.unlink()
    except (OSError, ValueError, TypeError):
        return


def main() -> int:
    global _SECRET
    _hide_console()
    parser = argparse.ArgumentParser(description="音乐播放器本地媒体服务")
    parser.add_argument("--port-file", required=True)
    parser.add_argument("--secret-file", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--owner-pid", type=int, default=-1, help="-1 自动识别宿主进程，0 关闭进程守卫")
    parser.add_argument("--owner-exe", default="")
    parser.add_argument("--idle-timeout", type=float, default=600.0)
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

    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"媒体服务启动失败：{exc}", file=sys.stderr)
        return 2
    server.daemon_threads = True
    port = server.server_address[1]

    if args.owner_pid is None or args.owner_pid < 0:
        try:
            owner_pid, owner_exe = _find_owner()
        except Exception:  # noqa: BLE001 - 找不到宿主时退化为空闲守候
            owner_pid, owner_exe = 0, ""
    else:
        owner_pid, owner_exe = int(args.owner_pid), str(args.owner_exe or "").lower()

    port_file = Path(args.port_file)
    port_file.parent.mkdir(parents=True, exist_ok=True)
    port_file.write_text(
        json.dumps(
            {
                "port": port,
                "pid": os.getpid(),
                "version": MEDIA_VERSION,
                "owner": owner_pid,
            }
        ),
        encoding="utf-8",
    )
    threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="media-http",
        daemon=True,
    ).start()
    threading.Thread(
        target=_supervise,
        args=(owner_pid, owner_exe, float(args.idle_timeout)),
        name="media-supervisor",
        daemon=True,
    ).start()
    try:
        while not _STOP.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        server.server_close()
        _remove_port_file(port_file, port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
