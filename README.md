# 音乐播放器（XB-SVCB 插件）

在本机播放音乐：播放列表、**断点续播**、倍速 / 循环 / 随机，还能**读取和替换歌曲封面**。

创作者：**3X科技 · DeepSeek（AI 协作）**

---

## 功能

| 功能 | 说明 |
| --- | --- |
| 播放列表 | 选一个音乐文件夹（自动扫描）或用「添加文件」 |
| **多格式** | mp3 / wav / flac / m4a / m4b / aac / ogg / opus / wma / aiff / ape / dsf / dff / mka / mp4 / webm / amr / ac3 / tta / wv / mpc / mp2；浏览器解不了的格式**自动用 ffmpeg 转码**后播放（有缓存） |
| 断点续播 | 每首歌自动记住播放位置（每 5 秒记一次），下次点「继续上次」或直接播就从原位置接着放 |
| 播放控制 | 上一首 / 下一首 / 暂停、拖动进度条、0.75×–2× 倍速、单曲循环、随机 |
| 封面显示 | 自动读取歌曲内嵌封面；没有封面显示占位 |
| 换封面 | 选一张图片写入歌曲（ffmpeg 重封装），**原文件备份成 <原文件名>.bak**；也可另存为 _新封面 副本 |
| **读取歌曲信息** | 读取标题 / 歌手 / 专辑 / 年份 / 流派 / 音轨号 / 备注 / 时长 / 编码格式 |
| **修改歌曲信息** | 编辑上面这些字段并写回歌曲文件，同样先备份 .bak |
| **导出歌曲** | 导出全部或当前歌曲，可**原样复制**，也可转成 **MP3 320k / FLAC 无损 / WAV 16bit / M4A AAC / OGG Vorbis**；自动避免重名 |
| 列表持久化 | 播放列表存在插件数据目录，重开插件页自动恢复 |
| 三语界面 | 中文 / English / 日本語 |

## 为什么需要本地媒体服务

插件页面运行在宿主的 `sandbox="allow-scripts"` iframe 里，**没有 same-origin，也不能读本地文件**，
所以插件自带 `media_server.py`：

- 只监听 `127.0.0.1` 的随机端口；
- 用 **HMAC 签名的临时链接**（12 小时有效）把指定文件流给 `<audio>` / `<img>`；
- 音频支持 `Range`，所以能拖动进度条；图片整块输出；
- 只放行签过名 + 白名单扩展名的文件，不会变成任意文件服务器。

### 进程生命周期

宿主每个动作都会新起一个一次性的 Python Worker，所以媒体服务必须自己管好生命周期：

| 场景 | 行为 |
| --- | --- |
| 宿主 XB-SVCB 退出（含强制结束） | 媒体服务在 1 秒内自动退出，并删除 `media.json` |
| 识别不到宿主进程 | 退化为空闲超时（10 分钟无请求且无进行中的播放连接）后退出 |
| 在插件中心禁用插件 | 收到带签名令牌的 `/shutdown` 后立即退出 |
| 升级前残留的旧版服务 | 下一次动作时自动替换成带守卫的新服务，不留在后台 |

媒体服务用 **pythonw + `CREATE_NO_WINDOW`** 启动。注意不能用 `DETACHED_PROCESS`：
venv 的 `python.exe` 只是个启动器，它启动真正的解释器时用默认标志，父进程「没有控制台」
会让 Windows 给解释器新开一个可见的控制台窗口 —— 也就是用户看到的 python 黑框。
Worker 自身和 `ffmpeg` / `ffprobe` 子进程同样会隐藏控制台窗口。

## 文件

```text
xb-svcb-music-player/
├─ xb-svcb-plugin.json        清单（runtime = hybrid）
├─ plugin.py                  后端动作：labels / browse / scan / song / progress / cover_get / cover_set / playlist
├─ media_server.py            本地媒体服务（签名链接 + Range + 生命周期守卫）
├─ dist/frontend/index.html   播放器页面（原生 HTML/CSS/JS，无构建）
└─ README.md
```

## 依赖

- 只用 Python 标准库；
- 读写封面用宿主自带的 **ffmpeg / ffprobe**（`G:\XB-SVCB\tools\ffmpeg\bin\`）；
- 不确定 ffmpeg 位置时，可以设置环境变量 `XB_SVCB_FFMPEG` 指向 `ffmpeg.exe`。

## 权限

| 权限 | 用途 |
| --- | --- |
| `python.execute` | 运行扫描、读进度、读写封面等动作 |
| `filesystem.data` | 保存播放列表、播放进度、封面缓存与临时文件 |
| `filesystem.plugin` | 读取插件自身文件（`media_server.py`） |
| `process` | 启动本地媒体服务、调用 ffmpeg 处理封面 |

## 数据与卸载

- 数据目录：`plugin-data/com.xbsvcb.music-player/`
  - `playlist.json` 播放列表、`progress.json` 播放进度、`covers/` 封面缓存、`tmp/` 临时文件
  - `media.json` 媒体服务的端口/进程信息（服务退出时会自动删除）、`media.log` 启动日志（超过 128 KB 自动重建）
- 独立环境（1.0 起）：`plugin-environments/com.xbsvcb.music-player/`
- 卸载会删除插件代码、`plugin-data/...` 与 `plugin-environments/...`，不自动备份；
- **换封面会改动歌曲文件本身**（默认模式），原文件备份在同一目录的 `.bak` 里，请自行确认。

## 已知限制

- 只扫描一级目录，不递归子文件夹；
- 大文件（> 1 GB）也能播，但首帧加载会慢一些；
- 音频格式解码依赖浏览器内置解码器（mp3 / wav / flac / m4a 一般没问题，wma 可能不支持）；
- 封面写入对 mp3 / flac / m4a 效果最好；个别文件可能因为容器特性被 ffmpeg 拒绝，会给出提示并保留原文件；
- 换封面时如果歌曲正在播放，需要重新点播放才会用新文件。

## 兼容性

XB-SVCB 0.1.x 与 1.0：清单在两代解析器上都校验通过（hybrid + `frontend.entry` + `python.entry`）。

## 更新记录

**2.0.2

- 新增 shutdown 动作：关闭插件页或禁用插件时结束本地媒体服务；
- 媒体服务空闲 10 分钟自动退出，不会再留下 python 进程。

**2.0.1（残留进程 + python 黑框修复）**

- **修复关掉软件后残留 python.exe**：媒体服务现在盯着宿主主进程，宿主退出后 1 秒内自动结束并删除 `media.json`；识别不到宿主时按空闲超时兜底；禁用插件时也会立即关闭服务；
- **修复运行时 python 黑框**：旧的 `DETACHED_PROCESS` 启动方式会让 venv 启动器给真正的解释器新开一个可见控制台，改为 `pythonw + CREATE_NO_WINDOW`，Worker 与 `ffmpeg` / `ffprobe` 也统一隐藏控制台窗口；
- 升级后第一次使用会自动替换 2.0.0 残留的旧媒体服务（旧进程没有生命周期守卫）；
- 媒体服务的启动失败原因写入 `media.log`，启动超时提示会带上日志尾部。

**2.0.0（多格式 + 歌曲信息 + 导出）**

- **多格式播放**：扫描支持 20+ 种音频格式；浏览器不能直接解码的（wma / ape / dsf / dff / tta / wv / amr / ac3 / mpc / mp2 等）自动用 ffmpeg 转码成 FLAC 或 256k MP3 再播，转码结果会缓存；
- **歌曲信息**：新增读取与修改标题 / 歌手 / 专辑 / 年份 / 流派 / 音轨号 / 备注，写回前自动备份 .bak；
- **导出歌曲**：支持导出全部或当前歌曲，原样复制或转成 mp3 / flac / wav / m4a / ogg，自动处理重名；
- 播放时显示格式与标题、歌手；转码播放会给出提示；
- 界面补充对应文案（中英日）。

**1.0.0**

- 首个版本：播放列表、断点续播、倍速 / 循环 / 随机、封面读取与替换；
- 自带本地媒体服务（HMAC 签名链接 + Range），页面内直接播放；
- 中英日三语界面。
