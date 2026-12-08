"""音乐播放器 · XB-SVCB 插件后端。

功能：
- 扫描文件夹里的音频，生成播放列表；
- 通过本地签名链接把音频交给页面里的 <audio> 播放（页面在沙箱 iframe 里读不了本地文件）；
- 记住每首歌的播放位置（断点续播），下次打开自动接着放；
- 用 ffmpeg 读取 / 写入歌曲封面（mp3 / flac / m4a 等）。

只依赖标准库 + 宿主自带的 ffmpeg。

本地媒体服务的生命周期（2.0.1 起）：服务只活到宿主 XB-SVCB 退出为止，并且永远
不会弹出 python 控制台黑框，详见下方「本地媒体服务」一节。
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from xb_svcb_plugin import Plugin, PluginContext

PLUGIN_ID = "com.xbsvcb.music-player"
plugin = Plugin(PLUGIN_ID)


def _hide_console() -> None:
    """宿主没给 Worker 传 CREATE_NO_WINDOW 时，把属于它的控制台黑框藏起来。

    只有控制台里只剩本进程时才动手，避免把用户在终端里跑的宿主控制台一起藏掉。
    """
    if os.name != "nt":
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32.GetConsoleWindow.restype = ctypes.c_void_p
        hwnd = kernel32.GetConsoleWindow()
        if not hwnd or not user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            return
        buffer = (ctypes.c_uint32 * 4)()
        kernel32.GetConsoleProcessList.argtypes = [ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32]
        kernel32.GetConsoleProcessList.restype = ctypes.c_uint32
        if int(kernel32.GetConsoleProcessList(buffer, 4)) > 1:
            return
        user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.ShowWindow(ctypes.c_void_p(hwnd), 0)
    except Exception:  # noqa: BLE001 - 隐藏失败不影响插件本身
        return


_hide_console()

# 扫描时接受的音频格式（覆盖常见无损 / 有损 / 容器）
AUDIO_EXTS = (
    ".mp3", ".wav", ".flac", ".m4a", ".m4b", ".aac", ".ogg", ".opus", ".wma",
    ".aif", ".aiff", ".ape", ".dsf", ".dff", ".mka", ".mp4", ".webm", ".amr",
    ".ac3", ".tta", ".wv", ".mpc", ".mp2",
)
# 浏览器（Chromium）能直接解码、不需要转码的格式
BROWSER_SAFE = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".webm", ".mp4"}
# 无损类：转码播放时用 FLAC，其余用高码率 MP3
LOSSLESS = {".wav", ".flac", ".ape", ".aif", ".aiff", ".dsf", ".dff", ".wv", ".tta"}
EXPORT_FORMATS = {
    "copy": ("原样复制", None),
    "mp3": ("MP3 320k", ["-c:a", "libmp3lame", "-b:a", "320k"]),
    "flac": ("FLAC 无损", ["-c:a", "flac"]),
    "wav": ("WAV 16bit", ["-c:a", "pcm_s16le"]),
    "m4a": ("M4A AAC", ["-c:a", "aac", "-b:a", "256k"]),
    "ogg": ("OGG Vorbis", ["-c:a", "libvorbis", "-q:a", "6"]),
}
TAG_FIELDS = {
    "title": "title",
    "artist": "artist",
    "album": "album",
    "album_artist": "album_artist",
    "date": "date",
    "genre": "genre",
    "track": "track",
    "disc": "disc",
    "comment": "comment",
    "lyrics": "lyrics",
}
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
LANGS = ("zh", "en", "ja")
MEDIA_TTL = 12 * 3600
MAX_SCAN = 500

_MSG: dict[str, dict[str, str]] = {
    "zh": {
        "plugin.name": "音乐播放器",
        "plugin.description": "播放本机音乐：播放列表、断点续播、倍速与循环，还能读取和替换歌曲封面。",
        "page.title": "音乐播放器",
        "page.description": "选一个文件夹或几首歌，断点续播，随时换封面。",
        "ui.credits": "创作者：3X科技 · DeepSeek（AI 协作）",
        "ui.strings.credits": "创作者：3X科技 · DeepSeek（AI 协作）",
        "ui.strings.loading": "正在加载…",
        "ui.strings.empty": "还没有歌曲，先选一个文件夹或添加文件。",
        "ui.strings.browse": "选择文件夹",
        "ui.strings.addFiles": "添加文件",
        "ui.strings.play": "播放",
        "ui.strings.pause": "暂停",
        "ui.strings.prev": "上一首",
        "ui.strings.next": "下一首",
        "ui.strings.resume": "继续上次",
        "ui.strings.cover": "封面",
        "ui.strings.changeCover": "换封面",
        "ui.strings.saveCover": "写入歌曲",
        "ui.strings.coverHint": "选一张图片，写入后这首歌在任何播放器里都显示新封面；原文件会备份。",
        "ui.strings.playlist": "播放列表",
        "ui.strings.shuffle": "随机",
        "ui.strings.repeat": "循环",
        "ui.strings.speed": "倍速",
        "ui.strings.played": "已播",
        "ui.strings.total": "共",
        "ui.strings.resumed": "已从上次位置继续",
        "ui.strings.noCover": "暂无封面",
        "ui.strings.coverSaved": "封面已写入",
        "ui.strings.coverFailed": "写封面失败",
        "ui.strings.pickImage": "请先选一张封面图片",
        "ui.strings.pickFolder": "先选一个音乐文件夹",
        "ui.strings.scanning": "正在扫描文件夹…",
        "ui.strings.songs": "首",
        "ui.strings.remove": "移除",
    },
    "en": {
        "plugin.name": "Music Player",
        "plugin.description": "Play local music: playlist, resume where you left off, speed and loop, plus read and replace cover art.",
        "page.title": "Music Player",
        "page.description": "Pick a folder or a few songs, resume playback, change cover art anytime.",
        "ui.credits": "Created by 3X Tech · DeepSeek (AI collaboration)",
        "ui.strings.credits": "Created by 3X Tech · DeepSeek (AI collaboration)",
        "ui.strings.loading": "Loading…",
        "ui.strings.empty": "No songs yet — pick a folder or add files first.",
        "ui.strings.browse": "Choose folder",
        "ui.strings.addFiles": "Add files",
        "ui.strings.play": "Play",
        "ui.strings.pause": "Pause",
        "ui.strings.prev": "Previous",
        "ui.strings.next": "Next",
        "ui.strings.resume": "Resume",
        "ui.strings.cover": "Cover",
        "ui.strings.changeCover": "Change cover",
        "ui.strings.saveCover": "Write to song",
        "ui.strings.coverHint": "Pick an image and write it into the song; the original file is backed up.",
        "ui.strings.playlist": "Playlist",
        "ui.strings.shuffle": "Shuffle",
        "ui.strings.repeat": "Repeat",
        "ui.strings.speed": "Speed",
        "ui.strings.played": "Played",
        "ui.strings.total": "Total",
        "ui.strings.resumed": "Resumed from last position",
        "ui.strings.noCover": "No cover",
        "ui.strings.coverSaved": "Cover written",
        "ui.strings.coverFailed": "Failed to write cover",
        "ui.strings.pickImage": "Pick a cover image first",
        "ui.strings.pickFolder": "Pick a music folder first",
        "ui.strings.scanning": "Scanning folder…",
        "ui.strings.songs": "songs",
        "ui.strings.remove": "Remove",
    },
    "ja": {
        "plugin.name": "ミュージックプレーヤー",
        "plugin.description": "ローカルの音楽を再生：プレイリスト、途中再開、倍速・ループ、カバー画像の読み書き。",
        "page.title": "ミュージックプレーヤー",
        "page.description": "フォルダーか曲を選んで、途中から再開。カバーも変更できます。",
        "ui.credits": "制作：3X科技 · DeepSeek（AI 協力）",
        "ui.strings.credits": "制作：3X科技 · DeepSeek（AI 協力）",
        "ui.strings.loading": "読み込み中…",
        "ui.strings.empty": "曲がありません。フォルダーかファイルを追加してください。",
        "ui.strings.browse": "フォルダーを選択",
        "ui.strings.addFiles": "ファイルを追加",
        "ui.strings.play": "再生",
        "ui.strings.pause": "一時停止",
        "ui.strings.prev": "前へ",
        "ui.strings.next": "次へ",
        "ui.strings.resume": "前回の続き",
        "ui.strings.cover": "カバー",
        "ui.strings.changeCover": "カバー変更",
        "ui.strings.saveCover": "曲に書き込む",
        "ui.strings.coverHint": "画像を選んで曲に書き込みます。元ファイルはバックアップされます。",
        "ui.strings.playlist": "プレイリスト",
        "ui.strings.shuffle": "シャッフル",
        "ui.strings.repeat": "リピート",
        "ui.strings.speed": "速度",
        "ui.strings.played": "再生済み",
        "ui.strings.total": "合計",
        "ui.strings.resumed": "前回の位置から再開しました",
        "ui.strings.noCover": "カバーなし",
        "ui.strings.coverSaved": "カバーを書き込みました",
        "ui.strings.coverFailed": "カバーの書き込みに失敗",
        "ui.strings.pickImage": "先にカバー画像を選んでください",
        "ui.strings.pickFolder": "先に音楽フォルダーを選んでください",
        "ui.strings.scanning": "フォルダーをスキャン中…",
        "ui.strings.songs": "曲",
        "ui.strings.remove": "削除",
    },
}

_UI_STRINGS = tuple(
    key.split(".", 2)[2]
    for key in _MSG["zh"]
    if key.startswith("ui.strings.")
)


# ---------------------------------------------------- 2.0 文案（格式/标签/导出）

_MSG_V2: dict[str, dict[str, str]] = {
    "zh": {
        "ui.strings.compatMode": "全格式兼容（自动转码）",
        "ui.strings.transcoding": "正在转码为可播放格式…",
        "ui.strings.format": "格式",
        "ui.strings.transcoded": "已转码播放",
        "ui.strings.info": "歌曲信息",
        "ui.strings.tagTitle": "标题",
        "ui.strings.tagArtist": "歌手",
        "ui.strings.tagAlbum": "专辑",
        "ui.strings.tagYear": "年份",
        "ui.strings.tagGenre": "流派",
        "ui.strings.tagTrack": "音轨号",
        "ui.strings.tagComment": "备注",
        "ui.strings.tagSave": "保存信息",
        "ui.strings.tagSaved": "歌曲信息已写入（原文件已备份）",
        "ui.strings.tagFailed": "写入失败",
        "ui.strings.tagRead": "已读取当前信息",
        "ui.strings.export": "导出歌曲",
        "ui.strings.exportFormat": "导出格式",
        "ui.strings.exportDir": "导出到",
        "ui.strings.exportAll": "导出全部",
        "ui.strings.exportCurrent": "导出当前",
        "ui.strings.exportStart": "开始导出",
        "ui.strings.exporting": "正在导出…",
        "ui.strings.exportDone": "导出完成",
        "ui.strings.exportFailed": "导出失败",
        "ui.strings.exportResult": "导出结果",
        "ui.strings.exportEmpty": "请先添加歌曲",
        "ui.strings.exportPickDir": "请先选择导出目录",
        "ui.strings.browseDir": "选择导出目录",
        "ui.strings.unsupported": "这个格式读不了：{ext}",
    },
    "en": {
        "ui.strings.compatMode": "Universal (auto-transcode)",
        "ui.strings.transcoding": "Transcoding to a playable format…",
        "ui.strings.format": "Format",
        "ui.strings.transcoded": "Transcoded for playback",
        "ui.strings.info": "Song info",
        "ui.strings.tagTitle": "Title",
        "ui.strings.tagArtist": "Artist",
        "ui.strings.tagAlbum": "Album",
        "ui.strings.tagYear": "Year",
        "ui.strings.tagGenre": "Genre",
        "ui.strings.tagTrack": "Track",
        "ui.strings.tagComment": "Comment",
        "ui.strings.tagSave": "Save info",
        "ui.strings.tagSaved": "Song info written (original backed up)",
        "ui.strings.tagFailed": "Failed to write",
        "ui.strings.tagRead": "Loaded current info",
        "ui.strings.export": "Export songs",
        "ui.strings.exportFormat": "Export format",
        "ui.strings.exportDir": "Export to",
        "ui.strings.exportAll": "Export all",
        "ui.strings.exportCurrent": "Export current",
        "ui.strings.exportStart": "Start export",
        "ui.strings.exporting": "Exporting…",
        "ui.strings.exportDone": "Export finished",
        "ui.strings.exportFailed": "Export failed",
        "ui.strings.exportResult": "Export result",
        "ui.strings.exportEmpty": "Add songs first",
        "ui.strings.exportPickDir": "Pick an export folder first",
        "ui.strings.browseDir": "Choose export folder",
        "ui.strings.unsupported": "Unsupported format: {ext}",
    },
    "ja": {
        "ui.strings.compatMode": "全形式対応（自動変換）",
        "ui.strings.transcoding": "再生可能な形式に変換中…",
        "ui.strings.format": "形式",
        "ui.strings.transcoded": "変換して再生",
        "ui.strings.info": "曲情報",
        "ui.strings.tagTitle": "タイトル",
        "ui.strings.tagArtist": "アーティスト",
        "ui.strings.tagAlbum": "アルバム",
        "ui.strings.tagYear": "年",
        "ui.strings.tagGenre": "ジャンル",
        "ui.strings.tagTrack": "トラック",
        "ui.strings.tagComment": "コメント",
        "ui.strings.tagSave": "情報を保存",
        "ui.strings.tagSaved": "曲情報を書き込みました（元ファイルはバックアップ済み）",
        "ui.strings.tagFailed": "書き込みに失敗",
        "ui.strings.tagRead": "現在の情報を読み込みました",
        "ui.strings.export": "曲を書き出す",
        "ui.strings.exportFormat": "書き出し形式",
        "ui.strings.exportDir": "書き出し先",
        "ui.strings.exportAll": "すべて書き出す",
        "ui.strings.exportCurrent": "現在の曲を書き出す",
        "ui.strings.exportStart": "書き出し開始",
        "ui.strings.exporting": "書き出し中…",
        "ui.strings.exportDone": "書き出し完了",
        "ui.strings.exportFailed": "書き出し失敗",
        "ui.strings.exportResult": "書き出し結果",
        "ui.strings.exportEmpty": "先に曲を追加してください",
        "ui.strings.exportPickDir": "先に書き出し先を選んでください",
        "ui.strings.browseDir": "書き出し先を選択",
        "ui.strings.unsupported": "この形式は読めません：{ext}",
    },
}

for _v2_lang, _v2_table in _MSG_V2.items():
    _MSG.setdefault(_v2_lang, {}).update(_v2_table)

# 文案增补后重新计算页面可用字符串（labels 动作按这个列表返回）
_UI_STRINGS = tuple(
    key.split(".", 2)[2] for key in _MSG["zh"] if key.startswith("ui.strings.")
)

def _t(lang: str, key: str, **kw: Any) -> str:
    table = _MSG.get(lang) or _MSG["zh"]
    text = table.get(key) or _MSG["zh"].get(key) or key
    return text.format(**kw) if kw else text


def _lang(values: dict[str, Any] | None, ctx: PluginContext) -> str:
    lang = str((values or {}).get("lang") or "").strip().lower()
    if lang not in LANGS:
        lang = str(ctx.config.get("lang") or "zh").strip().lower()
    if lang not in LANGS:
        lang = "zh"
    ctx.config["lang"] = lang
    return lang


# ------------------------------------------------------------------ 工具


def _as_path(raw: Any) -> Path | None:
    text = str(raw or "").strip().strip('"').strip("'")
    if not text:
        return None
    return Path(text).expanduser()


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _find_tool(name: str) -> str:
    env = os.environ.get(f"XB_SVCB_{name.upper()}", "").strip()
    if env and Path(env).is_file():
        return env
    exe = f"{name}.exe" if os.name == "nt" else name
    starts = [Path(sys.executable).resolve(), Path(__file__).resolve()]
    for start in starts:
        for parent in list(start.parents)[:5]:
            for candidate in (
                parent / "tools" / "ffmpeg" / "bin" / exe,
                parent / "ffmpeg" / "bin" / exe,
                parent / "bin" / exe,
            ):
                if candidate.is_file():
                    return str(candidate)
    return shutil.which(name) or ""


def _no_window_kwargs() -> dict[str, Any]:
    """隐藏控制台子进程窗口的 subprocess 参数（仅 Windows 生效）。"""
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": startupinfo,
    }


def _ffmpeg(args: list[str], timeout: float = 60.0) -> tuple[int, str]:
    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("没有找到 ffmpeg")
    completed = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"] + args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **_no_window_kwargs(),
    )
    return completed.returncode, (completed.stderr or completed.stdout or "").strip()


def _ffprobe_json(path: Path, entries: str) -> dict[str, Any]:
    ffprobe = _find_tool("ffprobe")
    if not ffprobe:
        return {}
    try:
        completed = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", entries, "-of", "json", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            **_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if completed.returncode != 0:
        return {}
    try:
        return json.loads(completed.stdout or "{}")
    except ValueError:
        return {}


# ------------------------------------------------------- 本地媒体服务
#
# 宿主每个动作都会新起一个一次性 Worker，所以媒体服务必须自己管好生命周期：
#
# 1. 用 pythonw + CREATE_NO_WINDOW 启动，绝不能带 DETACHED_PROCESS —— venv 的
#    python.exe 只是个启动器，它会用默认标志再去启动真正的解释器；一旦父进程
#    「没有控制台」，Windows 就会给解释器新开一个可见的控制台窗口，也就是用户
#    看到的 python 黑框。
# 2. media_server.py 启动后会盯着宿主 XB-SVCB 主进程，宿主一退出就自己结束，
#    不会再留下需要手动关闭的 python 进程。

MEDIA_VERSION = 3
# 只有识别不到宿主进程时才用空闲超时兜底（秒）；能盯住宿主就不需要它。
MEDIA_IDLE_SECONDS = 600.0
_PORT_CACHE: dict[str, int] = {}
_SECRET_CACHE: dict[str, bytes] = {}


def _state_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "media.json"


def _secret_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "media.secret"


def _media_secret(ctx: PluginContext) -> bytes:
    key = str(ctx.data_dir)
    secret = _SECRET_CACHE.get(key)
    if secret:
        return secret
    try:
        secret = _secret_path(ctx).read_bytes().strip()
    except OSError:
        secret = b""
    if secret:
        _SECRET_CACHE[key] = secret
    return secret


def _sign(secret: bytes, raw: str) -> str:
    digest = hmac.new(secret, raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    packed = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")
    return f"{packed}.{digest}"


def _http_get(url: str, timeout: float = 2.0) -> tuple[bool, dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            raw = response.read(4096)
            status = int(getattr(response, "status", 0) or 0)
    except Exception:  # noqa: BLE001
        return False, {}
    if status != 200:
        return False, {}
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        payload = {}
    return True, payload if isinstance(payload, dict) else {}


def _media_health(port: int) -> dict[str, Any]:
    if not port:
        return {}
    ok, payload = _http_get(f"http://127.0.0.1:{port}/health", timeout=2.0)
    return payload if ok else {}


def _media_alive(port: int) -> bool:
    return bool(_media_health(port))


def _media_python(python: str) -> str:
    """优先用 pythonw.exe：GUI 子系统进程不会有控制台，黑框无从谈起。"""
    if os.name != "nt":
        return python
    try:
        candidate = Path(python).with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    except OSError:
        pass
    return python


def _media_log_tail(ctx: PluginContext, limit: int = 300) -> str:
    try:
        text = (ctx.data_dir / "media.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text.strip()[-limit:]


def _spawn_media(ctx: PluginContext, script: Path, port_file: Path) -> subprocess.Popen:
    python = _media_python(str(getattr(ctx, "python_executable", "") or sys.executable))
    kwargs = _no_window_kwargs()
    if kwargs:
        kwargs["creationflags"] |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    log_path = ctx.data_dir / "media.log"
    try:
        ctx.data_dir.mkdir(parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size > 128 * 1024:
            log_path.unlink()
    except OSError:
        pass
    try:
        with log_path.open("ab", buffering=0) as errlog:
            return subprocess.Popen(
                [
                    python,
                    "-B",
                    str(script),
                    "--port-file",
                    str(port_file),
                    "--secret-file",
                    str(_secret_path(ctx)),
                    "--idle-timeout",
                    str(MEDIA_IDLE_SECONDS),
                ],
                cwd=str(ctx.data_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errlog,
                close_fds=True,
                **kwargs,
            )
    except OSError as exc:
        raise RuntimeError(f"启动本地播放服务失败：{exc}") from exc


def _terminate_process(pid: int) -> bool:
    """结束指定进程。

    只申请 PROCESS_TERMINATE | SYNCHRONIZE，比 os.kill 的 PROCESS_ALL_ACCESS
    更容易通过权限检查（受限令牌 / 沙箱下也能用）。
    """
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name != "nt":
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except OSError:
            return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.TerminateProcess.restype = ctypes.c_int
        kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x0001 | 0x00100000, False, int(pid))
        if not handle:
            return False
        try:
            if not kernel32.TerminateProcess(handle, 1):
                return False
            kernel32.WaitForSingleObject(handle, 3000)
            return True
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError):
        return False


def _retire_media(ctx: PluginContext, port: int, pid: int) -> None:
    """让旧版本残留的媒体服务退出，避免 python 进程越攒越多。

    先用签名令牌请求正常关闭；旧版本没有 /shutdown 路由时，只在健康检查确认
    「这个端口确实还是这个 pid」之后才结束进程，不会误杀别的程序。
    """
    secret = _media_secret(ctx)
    asked = False
    if secret:
        token = _sign(secret, f"shutdown|{int(time.time()) + 60}")
        asked, _ = _http_get(f"http://127.0.0.1:{port}/shutdown?t={urllib.parse.quote(token)}", timeout=1.5)
    if asked:
        for _ in range(30):
            if not _media_alive(port):
                return
            time.sleep(0.1)
    info = _media_health(port)
    if not info or int(info.get("pid") or 0) != pid:
        return
    if not _terminate_process(pid):
        return
    for _ in range(20):
        if not _media_alive(port):
            return
        time.sleep(0.1)


def _stop_media(ctx: PluginContext) -> None:
    """插件被禁用 / 卸载前主动关掉媒体服务。"""
    state = _read_json(_state_path(ctx), {})
    if isinstance(state, dict):
        port = int(state.get("port") or 0)
        pid = int(state.get("pid") or 0)
        if port and _media_alive(port):
            _retire_media(ctx, port, pid)
    try:
        _state_path(ctx).unlink()
    except OSError:
        pass
    _PORT_CACHE.pop(str(ctx.data_dir), None)


def _ensure_media(ctx: PluginContext) -> int:
    key = str(ctx.data_dir)
    cached = _PORT_CACHE.get(key)
    if cached and _media_alive(cached):
        return cached
    state = _read_json(_state_path(ctx), {})
    port = int((state or {}).get("port") or 0) if isinstance(state, dict) else 0
    pid = int((state or {}).get("pid") or 0) if isinstance(state, dict) else 0
    if port and pid:
        info = _media_health(port)
        if info and int(info.get("pid") or 0) == pid:
            # 2.0.1 之前的服务没有生命周期守卫（没有 version 字段），关掉软件后
            # 会一直挂着，所以顺手换成带守卫的新服务。
            if int(info.get("version") or 0) >= MEDIA_VERSION:
                _PORT_CACHE[key] = port
                return port
            _retire_media(ctx, port, pid)
    script = ctx.plugin_dir / "media_server.py"
    if not script.is_file():
        raise RuntimeError("插件缺少 media_server.py，请重新安装")
    port_file = _state_path(ctx)
    try:
        port_file.unlink()
    except OSError:
        pass
    _spawn_media(ctx, script, port_file)
    for _ in range(60):
        time.sleep(0.2)
        state = _read_json(port_file, {})
        port = int((state or {}).get("port") or 0) if isinstance(state, dict) else 0
        if port and _media_alive(port):
            _PORT_CACHE[key] = port
            return port
    detail = _media_log_tail(ctx)
    raise RuntimeError("本地播放服务启动超时" + (f"：{detail}" if detail else ""))


def _media_url(ctx: PluginContext, path: Path) -> str:
    port = _ensure_media(ctx)
    secret = _media_secret(ctx)
    expires = int(time.time()) + MEDIA_TTL
    return f"http://127.0.0.1:{port}/media?t={_sign(secret, f'{path}|{expires}')}"


# ------------------------------------------------------------------ 数据


def _progress_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "progress.json"


def _playlist_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "playlist.json"


def _cover_cache_dir(ctx: PluginContext) -> Path:
    folder = ctx.data_dir / "covers"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _song_payload(ctx: PluginContext, path: Path) -> dict[str, Any]:
    stat = path.stat() if path.exists() else None
    info = _ffprobe_json(path, "format=duration:stream=codec_type") if stat else {}
    try:
        duration = float(((info.get("format") or {}).get("duration")) or 0)
    except (TypeError, ValueError):
        duration = 0.0
    has_video = any(
        str(item.get("codec_type")) == "video" for item in (info.get("streams") or []) if isinstance(item, dict)
    )
    return {
        "id": hashlib.md5(str(path).encode("utf-8")).hexdigest()[:12],
        "path": str(path),
        "name": path.name,
        "title": path.stem,
        "size": int(stat.st_size) if stat else 0,
        "duration": round(duration, 2),
        "has_cover": has_video,
        "format": path.suffix.lower().lstrip("."),
        "media": _media_url(ctx, path) if stat else "",
    }


def _scan_folder(folder: Path) -> list[Path]:
    items: list[Path] = []
    try:
        for entry in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
            try:
                if entry.is_file() and entry.suffix.lower() in AUDIO_EXTS:
                    items.append(entry)
            except OSError:
                continue
            if len(items) >= MAX_SCAN:
                break
    except OSError:
        return []
    return items


# ------------------------------------------------------------------ 动作


@plugin.action("labels")
def labels(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values or {}, ctx)
    ctx.save_config()
    return {
        "lang": lang,
        "plugin": {"name": _t(lang, "plugin.name"), "description": _t(lang, "plugin.description")},
        "page": {"title": _t(lang, "page.title"), "description": _t(lang, "page.description")},
        "fields": [],
        "actions": [],
        "strings": {name: _t(lang, f"ui.strings.{name}") for name in _UI_STRINGS},
        "playback": "local-media",
        "state": _restore_state(ctx),
    }


def _restore_state(ctx: PluginContext) -> dict[str, Any]:
    playlist = _read_json(_playlist_path(ctx), {}) or {}
    progress = _read_json(_progress_path(ctx), {}) or {}
    last = str(playlist.get("last") or "")
    songs = [item for item in (playlist.get("songs") or []) if isinstance(item, dict)]
    resume = None
    if last:
        position = float((progress or {}).get(last) or 0)
        if position > 3:
            resume = {"path": last, "seconds": position}
    if resume is None and isinstance(progress, dict) and progress:
        # 没记 last 时，从进度表里挑播放位置最靠后的一首
        known = {str(item.get("path")) for item in songs} if songs else set()
        candidates = [
            (path, float(value or 0))
            for path, value in progress.items()
            if float(value or 0) > 3 and (not known or path in known)
        ]
        if candidates:
            path, seconds = max(candidates, key=lambda item: item[1])
            resume = {"path": path, "seconds": seconds}
    return {
        "songs": songs,
        "last": last,
        "resume": resume,
        "folder": str(playlist.get("folder") or ""),
    }


@plugin.action("browse")
def browse(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """目录浏览（选音乐文件夹 / 封面图片）。"""
    lang = _lang(values or {}, ctx)
    mode = str(values.get("mode") or "dir").strip().lower()
    target = _as_path(values.get("path")) or Path.home()
    try:
        target = target.resolve()
    except OSError:
        pass
    if not target.exists():
        fallback = target.parent if target.parent.exists() else Path.home()
        return {"path": str(fallback), "entries": [], "drives": _drives(), "error": "路径不存在"}
    if target.is_file():
        target = target.parent
    entries: list[dict[str, Any]] = []
    try:
        children = sorted(target.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
    except OSError as exc:
        return {"path": str(target), "entries": [], "drives": _drives(), "error": str(exc)}
    for child in children:
        try:
            is_dir = child.is_dir()
            if not is_dir and mode == "dir":
                continue
            if not is_dir and mode == "image" and child.suffix.lower() not in IMAGE_EXTS:
                continue
            stat = child.stat()
            entries.append(
                {
                    "name": child.name,
                    "path": str(child),
                    "dir": is_dir,
                    "size": 0 if is_dir else int(stat.st_size),
                }
            )
        except OSError:
            continue
        if len(entries) >= 500:
            break
    return {"path": str(target), "entries": entries, "drives": _drives(), "error": ""}


def _drives() -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if os.name == "nt":
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZAB":
            root = Path(f"{letter}:\\")
            try:
                if root.exists():
                    items.append({"label": f"{letter}:", "path": str(root)})
            except OSError:
                continue
    else:
        items.append({"label": "/", "path": "/"})
    return items


@plugin.action("scan")
def scan(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """扫描文件夹生成播放列表。"""
    lang = _lang(values or {}, ctx)
    folder = _as_path(values.get("folder"))
    files = values.get("files")
    songs: list[dict[str, Any]] = []
    if folder is not None:
        if not folder.is_dir():
            raise ValueError(f"文件夹不存在：{folder}")
        songs = [_song_payload(ctx, item) for item in _scan_folder(folder)]
        saved_folder = str(folder)
    elif isinstance(files, list) and files:
        for raw in files:
            path = _as_path(raw)
            if path and path.is_file() and path.suffix.lower() in AUDIO_EXTS:
                songs.append(_song_payload(ctx, path))
        saved_folder = ""
    else:
        raise ValueError("请先选一个文件夹")
    playlist = {"folder": saved_folder, "songs": songs, "last": str((ctx.config.get("last_path") or ""))}
    _write_json(_playlist_path(ctx), playlist)
    ctx.save_config()
    return {"songs": songs, "count": len(songs), "folder": saved_folder, "state": _restore_state(ctx)}


@plugin.action("progress")
def progress(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """断点续播：读 / 写某首歌的播放位置。"""
    path = _progress_path(ctx)
    data = _read_json(path, {}) or {}
    if not isinstance(data, dict):
        data = {}
    target = str(values.get("path") or "").strip()
    if not target:
        return {"items": data}
    seconds = values.get("seconds")
    if seconds is None:
        return {"path": target, "seconds": float(data.get(target) or 0)}
    try:
        value = max(0.0, float(seconds))
    except (TypeError, ValueError):
        value = 0.0
    if value < 3:
        data.pop(target, None)
    else:
        data[target] = round(value, 1)
    _write_json(path, data)
    ctx.config["last_path"] = target
    ctx.save_config()
    playlist = _read_json(_playlist_path(ctx), {}) or {}
    if isinstance(playlist, dict):
        playlist["last"] = target
        _write_json(_playlist_path(ctx), playlist)
    return {"path": target, "seconds": value}


@plugin.action("cover_get")
def cover_get(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """读出歌曲内嵌封面，缓存成图片后给页面显示。"""
    lang = _lang(values or {}, ctx)
    path = _as_path(values.get("path"))
    if path is None or not path.is_file():
        raise ValueError("歌曲文件不存在")
    if path.suffix.lower() not in AUDIO_EXTS:
        raise ValueError("不支持的音频格式")
    cache = _cover_cache_dir(ctx) / f"{hashlib.md5(str(path).encode('utf-8')).hexdigest()[:12]}.jpg"
    try:
        stale = not cache.is_file() or cache.stat().st_mtime < path.stat().st_mtime
    except OSError:
        stale = True
    if stale:
        code, detail = _ffmpeg(["-i", str(path), "-an", "-c:v", "copy", "-f", "image2", str(cache)])
        if code != 0 or not cache.is_file():
            try:
                cache.unlink()
            except OSError:
                pass
            return {"has_cover": False, "url": "", "detail": detail[:200]}
    return {"has_cover": True, "url": _media_url(ctx, cache), "name": cache.name}


@plugin.action("cover_set")
def cover_set(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """把图片写入歌曲封面（默认备份原文件，可改为另存新文件）。"""
    lang = _lang(values or {}, ctx)
    song = _as_path(values.get("path"))
    image = _as_path(values.get("image"))
    if song is None or not song.is_file():
        raise ValueError("歌曲文件不存在")
    if image is None or not image.is_file():
        raise ValueError("封面图片不存在")
    if image.suffix.lower() not in IMAGE_EXTS:
        raise ValueError("封面只支持 jpg / png / webp / bmp")
    mode = str(values.get("mode") or "replace").strip().lower()
    target = song
    if mode != "replace":
        target = song.with_name(f"{song.stem}_新封面{song.suffix}")
    work = ctx.data_dir / "tmp"
    work.mkdir(parents=True, exist_ok=True)
    temporary = work / f"cover-{int(time.time() * 1000)}{song.suffix}"
    args = [
        "-i", str(song),
        "-i", str(image),
        "-map", "0:a",
        "-map", "1:v",
        "-c", "copy",
        "-id3v2_version", "3",
        "-metadata:s:v", "title=Album cover",
        "-metadata:s:v", "comment=Cover (front)",
        str(temporary),
    ]
    code, detail = _ffmpeg(args, timeout=120)
    if code != 0 or not temporary.is_file():
        try:
            temporary.unlink()
        except OSError:
            pass
        raise RuntimeError(f"写封面失败：{detail[:300] or 'ffmpeg 退出码 ' + str(code)}")
    backup = ""
    try:
        if mode == "replace":
            backup_path = song.with_name(f"{song.name}.bak")
            index = 1
            while backup_path.exists():
                backup_path = song.with_name(f"{song.name}.bak{index}")
                index += 1
            shutil.copy2(song, backup_path)
            backup = str(backup_path)
        shutil.move(str(temporary), str(target))
    except OSError as exc:
        raise RuntimeError(f"替换文件失败：{exc}") from exc
    # 清掉旧的封面缓存
    cache = _cover_cache_dir(ctx) / f"{hashlib.md5(str(song).encode('utf-8')).hexdigest()[:12]}.jpg"
    try:
        cache.unlink()
    except OSError:
        pass
    payload = _song_payload(ctx, target)
    return {
        "ok": True,
        "path": str(target),
        "backup": backup,
        "song": payload,
        "cover": cover_get(ctx, {"path": str(target)}),
        "message": _t(lang, "ui.strings.coverSaved"),
    }


@plugin.action("playlist")
def playlist(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """读 / 写播放列表（页面刷新后恢复）。"""
    op = str(values.get("op") or "get").strip().lower()
    if op == "save":
        songs = [item for item in (values.get("songs") or []) if isinstance(item, dict)]
        data = {
            "folder": str(values.get("folder") or ""),
            "songs": songs,
            "last": str(values.get("last") or ""),
        }
        _write_json(_playlist_path(ctx), data)
        ctx.config["last_path"] = data["last"]
        ctx.save_config()
        return {"ok": True, "count": len(songs)}
    if op == "clear":
        _write_json(_playlist_path(ctx), {"folder": "", "songs": [], "last": ""})
        return {"ok": True}
    return _restore_state(ctx)


def _media_for(ctx: PluginContext, raw: Any) -> dict[str, Any]:
    path = _as_path(raw)
    if path is None or not path.is_file():
        raise ValueError("歌曲文件不存在")
    if path.suffix.lower() not in AUDIO_EXTS:
        raise ValueError("不支持的音频格式")
    return _song_payload(ctx, path)


@plugin.action("song")
def song(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """取单首歌的信息（含播放地址）；浏览器解不了的格式会自动转码。"""
    lang = _lang(values or {}, ctx)
    path = _as_path(values.get("path"))
    if path is None or not path.is_file():
        raise ValueError("歌曲文件不存在")
    if path.suffix.lower() not in AUDIO_EXTS:
        raise ValueError(_t(lang, "ui.strings.unsupported", ext=path.suffix))
    playable, transcoded = _ensure_playable(ctx, path, lang)
    payload = _song_payload(ctx, path)
    payload["media"] = _media_url(ctx, playable)
    payload["transcoded"] = transcoded
    payload["playable_path"] = str(playable)
    payload["format"] = path.suffix.lower().lstrip(".")
    payload["tags"] = _tags_of(path)
    return payload


@plugin.on_enable
def on_enable(ctx: PluginContext) -> None:
    ctx.config.setdefault("lang", "zh")
    ctx.config.setdefault("last_path", "")
    ctx.save_config()


@plugin.on_disable
def on_disable(ctx: PluginContext) -> None:
    """禁用插件时立刻关掉媒体服务，不把 python 进程留在后台。"""
    try:
        _stop_media(ctx)
    except Exception:  # noqa: BLE001 - 关闭失败不应阻断插件禁用
        pass


# ===================================================== 2.0：转码播放 / 标签 / 导出


def _transcode_dir(ctx: PluginContext) -> Path:
    folder = ctx.data_dir / "transcoded"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _cache_key(path: Path) -> str:
    try:
        stat = path.stat()
        stamp = f"{path}|{stat.st_size}|{int(stat.st_mtime)}"
    except OSError:
        stamp = str(path)
    return hashlib.md5(stamp.encode("utf-8")).hexdigest()[:16]


def _ensure_playable(ctx: PluginContext, path: Path, lang: str) -> tuple[Path, bool]:
    """返回 (给页面播放的文件, 是否转码过)。浏览器解不了的格式用 ffmpeg 转一份缓存。"""
    suffix = path.suffix.lower()
    if suffix in BROWSER_SAFE:
        return path, False
    target_suffix = ".flac" if suffix in LOSSLESS else ".mp3"
    cache = _transcode_dir(ctx) / f"{_cache_key(path)}{target_suffix}"
    if cache.is_file() and cache.stat().st_size > 1024:
        return cache, True
    args = ["-i", str(path), "-vn", "-map", "0:a:0"]
    if target_suffix == ".flac":
        args += ["-c:a", "flac"]
    else:
        args += ["-c:a", "libmp3lame", "-b:a", "256k"]
    args.append(str(cache))
    code_, detail = _ffmpeg(args, timeout=120)
    if code_ != 0 or not cache.is_file():
        try:
            cache.unlink()
        except OSError:
            pass
        raise RuntimeError(f"转码失败：{detail[:200] or 'ffmpeg 退出码 ' + str(code_)}")
    return cache, True


def _tags_of(path: Path) -> dict[str, Any]:
    info = _ffprobe_json(path, "format=duration:format_tags:stream=codec_type,codec_name:stream_tags")
    fmt = info.get("format") or {}
    tags = {str(k).lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
    streams = [item for item in (info.get("streams") or []) if isinstance(item, dict)]
    audio_streams = [s for s in streams if str(s.get("codec_type")) == "audio"]
    video_streams = [s for s in streams if str(s.get("codec_type")) == "video"]
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    stream_tags = {}
    for stream in audio_streams[:1] + video_streams[:1]:
        for key, value in (stream.get("tags") or {}).items():
            stream_tags[str(key).lower()] = str(value)
    return {
        "title": tags.get("title", ""),
        "artist": tags.get("artist", ""),
        "album": tags.get("album", ""),
        "album_artist": tags.get("album_artist", ""),
        "date": tags.get("date", "") or tags.get("year", ""),
        "genre": tags.get("genre", ""),
        "track": tags.get("track", ""),
        "disc": tags.get("disc", ""),
        "comment": tags.get("comment", ""),
        "lyrics": tags.get("lyrics", "") or tags.get("unsyncedlyrics", ""),
        "duration": round(duration, 2),
        "codec": str((audio_streams[0] or {}).get("codec_name") or "") if audio_streams else "",
        "has_cover": bool(video_streams),
        "cover_hint": stream_tags.get("title", ""),
    }


@plugin.action("tags_get")
def tags_get(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    lang = _lang(values or {}, ctx)
    path = _as_path(values.get("path"))
    if path is None or not path.is_file():
        raise ValueError("歌曲文件不存在")
    if path.suffix.lower() not in AUDIO_EXTS:
        raise ValueError(_t(lang, "ui.strings.unsupported", ext=path.suffix))
    data = _tags_of(path)
    data["path"] = str(path)
    data["name"] = path.name
    return data


@plugin.action("tags_set")
def tags_set(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """写入歌曲信息（标题/歌手/专辑/年份/流派/音轨/备注/歌词）。原文件备份为 .bak。"""
    lang = _lang(values or {}, ctx)
    path = _as_path(values.get("path"))
    if path is None or not path.is_file():
        raise ValueError("歌曲文件不存在")
    if path.suffix.lower() not in AUDIO_EXTS:
        raise ValueError(_t(lang, "ui.strings.unsupported", ext=path.suffix))
    tags = values.get("tags") or {}
    if not isinstance(tags, dict):
        raise ValueError("歌曲信息格式不对")
    args = ["-i", str(path), "-map", "0", "-c", "copy"]
    changed: list[str] = []
    for key, ffmpeg_key in TAG_FIELDS.items():
        if key not in tags:
            continue
        text = str(tags.get(key) or "").strip()
        args += ["-metadata", f"{ffmpeg_key}={text}"]
        changed.append(key)
    if not changed:
        return {"ok": True, "changed": [], "path": str(path), "tags": _tags_of(path)}

    work = ctx.data_dir / "tmp"
    work.mkdir(parents=True, exist_ok=True)
    temporary = work / f"tags-{int(time.time() * 1000)}{path.suffix}"
    args.append(str(temporary))
    code_, detail = _ffmpeg(args, timeout=120)
    if code_ != 0 or not temporary.is_file():
        try:
            temporary.unlink()
        except OSError:
            pass
        raise RuntimeError(_t(lang, "ui.strings.tagFailed") + "：" + (detail[:300] or str(code_)))
    backup_path = path.with_name(f"{path.name}.bak")
    index = 1
    while backup_path.exists():
        backup_path = path.with_name(f"{path.name}.bak{index}")
        index += 1
    try:
        shutil.copy2(path, backup_path)
        shutil.move(str(temporary), str(path))
    except OSError as exc:
        raise RuntimeError(f"替换文件失败：{exc}") from exc
    # 封面缓存与转码缓存失效
    cache = _cover_cache_dir(ctx) / f"{hashlib.md5(str(path).encode('utf-8')).hexdigest()[:12]}.jpg"
    try:
        cache.unlink()
    except OSError:
        pass
    for cached in _transcode_dir(ctx).glob(f"{_cache_key(path)}*"):
        try:
            cached.unlink()
        except OSError:
            pass
    return {
        "ok": True,
        "changed": changed,
        "path": str(path),
        "backup": str(backup_path),
        "tags": _tags_of(path),
        "song": _song_payload(ctx, path),
    }


@plugin.action("export")
def export(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """导出歌曲：原样复制，或转成 mp3 / flac / wav / m4a / ogg。"""
    lang = _lang(values or {}, ctx)
    songs = values.get("songs")
    if not isinstance(songs, list) or not songs:
        raise ValueError(_t(lang, "ui.strings.exportEmpty"))
    out_raw = _as_path(values.get("out_dir"))
    if out_raw is None:
        raise ValueError(_t(lang, "ui.strings.exportPickDir"))
    out_dir = out_raw
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"无法创建导出目录：{exc}") from exc
    fmt = str(values.get("format") or "copy").strip().lower()
    if fmt not in EXPORT_FORMATS:
        fmt = "copy"
    label, audio_args = EXPORT_FORMATS[fmt]
    results: list[dict[str, Any]] = []
    for raw in songs:
        source = _as_path(raw)
        if source is None or not source.is_file():
            results.append({"source": str(raw), "ok": False, "error": "文件不存在"})
            continue
        suffix = source.suffix.lower()
        if suffix not in AUDIO_EXTS:
            results.append({"source": str(source), "ok": False, "error": "不支持的格式"})
            continue
        if fmt == "copy":
            target = out_dir / source.name
            index = 1
            while target.exists():
                target = out_dir / f"{source.stem}-{index}{source.suffix}"
                index += 1
            try:
                shutil.copy2(source, target)
                results.append({"source": str(source), "target": str(target), "ok": True, "format": "copy"})
            except OSError as exc:
                results.append({"source": str(source), "ok": False, "error": str(exc)})
            continue
        target_suffix = f".{fmt}"
        target = out_dir / f"{source.stem}{target_suffix}"
        index = 1
        while target.exists():
            target = out_dir / f"{source.stem}-{index}{target_suffix}"
            index += 1
        args = ["-i", str(source), "-vn", "-map", "0:a:0"] + list(audio_args) + [str(target)]
        code_, detail = _ffmpeg(args, timeout=180)
        if code_ == 0 and target.is_file():
            results.append({"source": str(source), "target": str(target), "ok": True, "format": fmt})
        else:
            try:
                if target.is_file():
                    target.unlink()
            except OSError:
                pass
            results.append({"source": str(source), "ok": False, "error": detail[:200] or f"ffmpeg {code_}"})
    ok_count = sum(1 for item in results if item.get("ok"))
    return {
        "ok": ok_count > 0,
        "format": fmt,
        "format_label": label,
        "out_dir": str(out_dir),
        "count": len(results),
        "succeeded": ok_count,
        "failed": len(results) - ok_count,
        "results": results,
    }


@plugin.action("shutdown")
def shutdown(ctx: PluginContext, values: dict[str, Any]) -> dict[str, Any]:
    """页面关闭 / 用户主动结束时，停掉本地媒体服务。"""
    state = _read_json(_state_path(ctx), {})
    pid = int((state or {}).get("pid") or 0) if isinstance(state, dict) else 0
    try:
        _stop_media(ctx)
        stopped = True
    except Exception:  # noqa: BLE001
        stopped = False
    return {"ok": True, "stopped": stopped, "pid": pid}
