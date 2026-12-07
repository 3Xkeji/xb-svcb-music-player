"""音乐播放器 · XB-SVCB 插件后端。

功能：
- 扫描文件夹里的音频，生成播放列表；
- 通过本地签名链接把音频交给页面里的 <audio> 播放（页面在沙箱 iframe 里读不了本地文件）；
- 记住每首歌的播放位置（断点续播），下次打开自动接着放；
- 用 ffmpeg 读取 / 写入歌曲封面（mp3 / flac / m4a 等）。

只依赖标准库 + 宿主自带的 ffmpeg。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import shutil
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

AUDIO_EXTS = (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aif", ".aiff")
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
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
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


def _state_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "media.json"


def _secret_path(ctx: PluginContext) -> Path:
    return ctx.data_dir / "media.secret"


def _media_alive(port: int) -> bool:
    if not port:
        return False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2.0) as response:
            return response.status == 200
    except Exception:  # noqa: BLE001
        return False


def _ensure_media(ctx: PluginContext) -> int:
    state = _read_json(_state_path(ctx), {})
    port = int((state or {}).get("port") or 0)
    if port and _media_alive(port):
        return port
    script = ctx.plugin_dir / "media_server.py"
    if not script.is_file():
        raise RuntimeError("插件缺少 media_server.py，请重新安装")
    port_file = _state_path(ctx)
    try:
        port_file.unlink()
    except OSError:
        pass
    python = getattr(ctx, "python_executable", None) or sys.executable
    try:
        subprocess.Popen(
            [
                str(python),
                "-B",
                str(script),
                "--port-file",
                str(port_file),
                "--secret-file",
                str(_secret_path(ctx)),
            ],
            cwd=str(ctx.data_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            close_fds=True,
        )
    except OSError as exc:
        raise RuntimeError(f"启动本地播放服务失败：{exc}") from exc
    for _ in range(50):
        time.sleep(0.2)
        state = _read_json(port_file, {})
        port = int((state or {}).get("port") or 0)
        if port and _media_alive(port):
            return port
    raise RuntimeError("本地播放服务启动超时")


def _media_url(ctx: PluginContext, path: Path) -> str:
    port = _ensure_media(ctx)
    try:
        secret = _secret_path(ctx).read_bytes().strip()
    except OSError:
        secret = b""
    if not secret:
        secret = b""
    expires = int(time.time()) + MEDIA_TTL
    raw = f"{path}|{expires}".encode("utf-8")
    digest = hmac.new(secret, raw, hashlib.sha256).hexdigest()[:32]
    packed = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"http://127.0.0.1:{port}/media?t={packed}.{digest}"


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
    """取单首歌的信息（含播放地址）。"""
    _lang(values or {}, ctx)
    return _media_for(ctx, values.get("path"))


@plugin.on_enable
def on_enable(ctx: PluginContext) -> None:
    ctx.config.setdefault("lang", "zh")
    ctx.config.setdefault("last_path", "")
    ctx.save_config()
