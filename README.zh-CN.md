# td_applemdl (Hiro)

[![CI](https://github.com/T-Dynamos/td_applemdl/actions/workflows/ci.yml/badge.svg)](https://github.com/T-Dynamos/td_applemdl/actions/workflows/ci.yml)

[English](README.md) | 简体中文

Hiro 是一款纯 Python 实现的命令行工具，用于通过 Apple Music 订阅账号，将单曲、专辑、歌单、音乐视频及直播电台保存为本地可播放的音频或视频文件。

项目名来自 [Hiro Shinosawa (篠澤広)](https://bangumi.tv/character/153582)

> **使用声明：** 本工具仅用于用户在个人合法订阅账号权限范围内对授权媒体内容进行本地保存。使用本工具时，应自行遵守 Apple 服务条款及相关适用法律法规。

## 功能特性

- **多类型媒体下载**：支持单曲、专辑、歌单与音乐视频链接，支持同时传入多个链接以及通过清单文件批量处理。
- **多档位音频质量**：支持 ALAC 无损（默认）、Hi-Res 无损、Dolby Atmos、AC3 与 AAC。
- **音乐视频下载**：支持多档清晰度选择，保留音频、视频及字幕多轨道。
- **直播电台录制**：支持按电台标识符或链接指定录制时长，输出为本地音频文件。
- **完整元数据与歌词**：自动写入标题、艺人、专辑、曲目编号等标准标签，嵌入封面图像及同步歌词（适用于提供歌词的曲目）。
- **标准流式封装**：默认对 M4A 输出执行流式优化（faststart），兼容主流本地媒体播放器。
- **便捷默认设置与重试**：单曲和专辑默认平铺保存到当前目录；已存在的文件会跳过，下载失败的曲目最多尝试三次。
- **Spotify 歌单导入**：Spotify 歌单链接会自动匹配 Apple Music 曲目，并通过常规批量流程下载。

## 安装

运行环境要求 Python 3.11 及以上版本。

```bash
pip install git+https://github.com/T-Dynamos/td_applemdl.git
```

执行上述命令后，`pip` 将自动解析并安装所需依赖。安装完成后，可通过以下命令验证程序版本与本地运行环境：

```bash
hiro --version
hiro doctor
```

`hiro doctor` 用于检查本地运行环境状态；附加 `--net` 参数可同时探测远端服务端点的网络连通性。

## 快速上手

首次使用需依次完成设备身份初始化、账号登录与媒体下载三个步骤。状态默认保存在 `${XDG_DATA_HOME:-~/.local/share}/hiro/state`（可用 `--state` 更改）。

1. **初始化设备身份**

   ```bash
   hiro device new --username <email>
   ```

   该命令在默认状态目录中生成本地设备身份文件。同一账号可长期复用同一状态目录，无需重复创建。

   > **注意：** 单个账号可关联的设备数量存在上限。若后续出现设备槽位已满的提示，请参阅 [设备槽位管理](#设备槽位管理)。

2. **账号登录**

   ```bash
   hiro login --email <email>
   ```

   - 默认通过终端交互方式输入密码；亦可使用 `--password-file <password-file>` 从文本文件读取密码（文件内仅包含单行密码）。
   - 新设备首次登录通常需要完成双重认证。请按提示输入受信设备接收的 6 位验证码；在自动化场景下，可通过 `--two-factor file:<code-file>` 或 `--two-factor cmd:<command>` 指定验证码来源。
   - 登录成功后，会话信息默认保存至 `<state>/session.json`（可通过 `--session-out <path>` 自定义输出路径）。后续执行下载命令时将自动读取并复用该会话，无需重复登录。

3. **下载媒体**

   ```bash
   hiro run "https://music.apple.com/cn/song/example-song/1440000000" -o song.m4a
   ```

   下载完成后，终端将输出产物路径、文件大小与时长等摘要信息。生成的媒体文件可直接通过本地播放器打开。

## 下载

### 专辑与歌单

单曲和专辑省略 `-o` 时会平铺保存到当前目录。下载整张歌单时可指定输出目录。专辑默认文件命名为 `{disc}-{track:02d} {title}`。艺人合集默认输出至 `downloads/<album_artist>/<album>/`。歌单默认输出至 `downloads/playlists/<歌单名>/`，命名格式为 `{playlist_index:02d}. {artist} - {title}`（`playlist_index` 为歌单内从 1 开始的位置）：

```bash
# 下载整张专辑至指定目录
hiro run "https://music.apple.com/cn/album/example-album/1440000000" -o <out-dir>/

# 仅下载歌单中第 1、3 及第 5 至 7 首曲目
hiro run "<URL>" -o <out-dir>/ --tracks 1,3,5-7
```

批量下载期间，已存在的目标文件会自动跳过；每首曲目最多尝试下载三次。若最终仍失败，其余曲目会继续执行，任务结束时统一汇总成功、跳过与失败条目。重新运行同一命令会跳过已完成文件并重试失败曲目。使用 `--overwrite` 可替换已有文件。

### 多链接与清单文件

支持在命令行一次传入多个链接，或通过 `--batch-file` 读取批量清单文件（每行一个 URL，自动忽略空行及 `#` 开头的注释行）：

```bash
hiro run "<URL1>" "<URL2>" "<URL3>" -o <out-dir>/

# 从清单文件批量读取链接
hiro run --batch-file <batch-file> -o <out-dir>/
```

### Spotify 公开歌单

Hiro 会自动识别 Spotify 歌单链接并匹配 Apple Music（优先 ISRC，其次谨慎匹配标题和艺人）。导入的 Spotify 曲目默认平铺保存到当前目录，可用 `-o <目录>/` 指定其他位置。Hiro 会在 `<state>/spotify-downloads.json` 中缓存已完成的 Spotify 曲目 ID 和输出路径；仅当缓存对应的文件仍存在时才跳过。每次运行都会重新读取歌单，因此新添加的曲目仍会匹配并下载；若已下载文件被删除，则会重新下载。

Spotify 歌单导入使用本项目配套的 [`td_spotdl`](https://github.com/T-Dynamos/td_spotdl) 辅助工具。使用 Spotify 链接前，请先安装并登录一次：
```bash
# 安装 td_spotdl（需要 Go 1.27+、CGo 和 ffmpeg）。
git clone https://github.com/T-Dynamos/td_spotdl.git
cd td_spotdl
./scripts/install.sh
td_spotdl --init-config

# 首次导出时，如尚无凭据，会启动 Spotify 设备登录流程。
td_spotdl --export-playlist "https://open.spotify.com/playlist/<playlist-id>" > /dev/null

# 通过 Hiro 导入并下载歌单；默认保存到当前目录。
hiro run "https://open.spotify.com/playlist/<playlist-id>" --spotify-market US --save-playlist
```

`td_spotdl` 将 Spotify 会话保存至 `$XDG_DATA_HOME/spotirip-lossless/credentials.json`（或 `~/.local/share/spotirip-lossless/credentials.json`），Hiro 通过该工具读取；Hiro 本身不会读取或保存 Spotify 凭据。可通过 `SPOTIRIP_LOSSLESS_BIN` 或 `SPOTIRIP_LOSSLESS_CREDENTIALS` 覆盖工具路径或凭据路径。若不使用 `td_spotdl`，也可通过 Spotify 开发者应用的 `SPOTIFY_CLIENT_ID` 和 `SPOTIFY_CLIENT_SECRET` 环境变量使用 Hiro。

`--spotify-market`（或 `SPOTIFY_MARKET`）默认值为 `US`，同时指定 Spotify 市场和 Apple Music storefront。若有多个 Apple Music 候选，Hiro 会优先选择排名最高的结果（先匹配标题和艺人，再比较时长）；未匹配及不可用的曲目仍会列为失败。匹配成功的曲目通过常规批量流程下载，因此重新运行会跳过已完成文件并最多重试失败下载三次。helper 在直接下载 Spotify 曲目时会重试请求并在曲目间暂停；Hiro 导入歌单后的 Apple Music 下载使用 Hiro 的曲目级重试。

### 音质选项

通过 `--quality` 指定首选音频档位（`hiro run` 默认为 `alac`）：

```bash
hiro run "<URL>" --quality alac
hiro run "<URL>" --quality hi-res
hiro run "<URL>" --quality atmos
hiro run "<URL>" --quality aac
hiro run "<URL>" --quality audio-alac-stereo-192000-24   # 直接指定 HLS GROUP-ID
hiro run "<URL>" --quality audio-HE-stereo-64
```

`--quality` 也可直接传入 HLS 音频 GROUP-ID（例如 `audio-alac-stereo-192000-24`、`audio-HE-stereo-64`、`audio-stereo-256`）；组名不存在时会报错并列出可用组名。

| 取值 | 说明 |
|---|---|
| `alac` | ALAC 无损音频（`hiro run` 默认值） |
| `hi-res` | 高解析度 ALAC 无损音频 |
| `atmos` | Dolby Atmos 空间音频 |
| `ac3` | Dolby Digital (AC-3) 音频 |
| `aac` | AAC 有损音频，文件体积较小 |
| `auto` | 自动选择可用最佳档位（`hiro radio` 默认值） |

当目标曲目不提供所选档位时，程序将自动回退至该曲目可用的最佳替代档位。

### 音乐视频

通过 `--video-quality` 指定首选视频清晰度（默认值为 `best`）：

```bash
hiro run "https://music.apple.com/cn/music-video/example-video/1270000000" --video-quality 1080p -o mv.m4v
```

可选清晰度包括：`best`（默认）、`1080p`、`720p`、`480p`、`sd`、`hdmv`、`sdmv`。省略 `-o` 时视频默认输出至 `downloads/music-videos/`。

### 电台与广播节目

可通过 `hiro radio`（传入电台 ID 或电台链接）或直接向 `hiro run` 传入 `ra.` 链接，程序会自动按电台类型分发处理：

- **广播单集（点播 VOD，音频或视频）**：未指定 `--duration` 时默认并发下载**整期完整节目**（音频保存为 `.m4a`，视频保存为 `.mp4` 并自动合流，写入所属节目与播出日期标签）；如需截取前 N 秒可显式传入 `--duration <sec>`。
- **直播电台（Live）**：从直播前沿按 `--duration` 录制指定时长（未指定时默认 `30` 秒）；不要求付费订阅的官方直播台会自动跳过订阅预检。
- **个人 / 风格 / 艺人电台（`tracks` 队列）**：通过 `next-tracks` 批量拉取曲目并走常规单曲下载流程，可用 `--limit <N>` 指定拉取首数（默认 `10`）。

```bash
# 下载整期点播广播单集（默认下载完整时长）
hiro radio "https://music.apple.com/cn/station/matchbox/ra.6822043553"

# 使用电台 ID 录制 Apple Music 1 直播，时长 60 秒
hiro radio ra.978194965 --duration 60 -o am1.m4a

# 从风格/个人电台拉取 5 首歌曲下载到指定目录
hiro radio ra.985484943 --limit 5 -o <out-dir>/
```

`hiro radio` 的 `--quality` 默认值为 `auto`（视频单集可用 `--video-quality` 选择清晰度，默认 `best`），并支持 `--concurrency`（默认 `4`）与 `--storefront <code2>`（默认沿用当前会话所属地区）。

当视频电台单集/直播发布 HLS `SUBTITLES` 字幕轨时，会同时在媒体文件旁保存 `.vtt` 字幕 sidecar（与媒体同名同基名；存在多条字幕轨时追加 `.<语言>` 后缀）。可用 `--subtitles off|embed|sidecar` 控制（默认 `sidecar`；`embed` 目前回退为 sidecar，因为内置纯 Python muxer 暂不支持 `mov_text`）。

### 输出命名与元数据

批量或目录输出时，可通过 `--name-template` 自定义文件命名格式（默认：`{disc}-{track:02d} {title}`）。可用占位字段包括：`artist`、`title`、`album`、`album_artist`、`track`、`disc`、`year`、`adam_id`、基于实际选中流解析的 `codec`（如 `ALAC`、`Atmos`、`AAC`）与 `quality`（如 `24-bit 96kHz`、`16-bit 44.1kHz`、`256kbps`），以及内容标记 `tag`（自动组合 Apple Digital Master / Explicit / Clean 徽标如 `[M] [E]`、`[E]`、`[C]`，可通过 `--explicit-tag`、`--clean-tag`、`--apple-master-tag` 自定义或置空关闭）。歌单下载则使用 `--playlist-name-template`（默认：`{playlist_index:02d}. {artist} - {title}`，其中 `playlist_index` 为歌单内从 1 开始的位置，另可使用 `playlist`/`playlist_artist`），除非显式指定 `--name-template`。可通过 `--dir-template` 自定义专辑/艺人目录布局（默认：`{album_artist}/{album}`，支持按专辑汇总的 `{codec}`、`{quality}` 与 `{tag}`，同一专辑内音轨位深/采样率或分级不同时仍统一归入单个目录）；歌单存放于 `downloads/playlists/<歌单名>/`，单曲和专辑默认平铺保存到当前目录。

```bash
hiro run "<URL>" -o <out-dir>/ --name-template "{track:02d} - {title}"
hiro run "<ALBUM_URL>" --dir-template "{album_artist}/{album} [{codec} {quality}]"
hiro run "<PLAYLIST_URL>" --playlist-name-template "{playlist_index:02d} - {title}"
```

| 选项 | 说明 |
|---|---|
| `--artwork-size <px>` | 方形封面边长像素值（默认：`5000`） |
| `--artwork-format <fmt>` | 封面图像格式：`jpg`（默认，兼容别名 `jpeg`）或 `png`（同时作用于内嵌 `covr` 与外挂 `cover.<ext>`） |
| `--artwork` / `--no-artwork` | 开启封面获取（默认），或关闭封面获取、内嵌和外置文件 |
| `--no-lyrics` | 不获取歌词，同时关闭内嵌歌词和外置歌词 |
| `--no-sidecars` | 同时关闭外置歌词和外置封面，保留内嵌设置 |
| `--no-metadata` | 跳过写入常规 MP4 元数据标签 |
| `--no-faststart` | 禁用 M4A `faststart` 流式优化重封装 |

#### 单独控制歌词和封面

`hiro run` 下载歌曲时，以下四项默认开启。关闭其中一项不影响其他三项。上表的总开关优先。如果在 `hiro.toml` 中关闭了封面或歌词获取，可以用 `--artwork` 或 `--lyrics` 重新开启。

HLS 和 Classic 音频共用这四项设置。Classic 音乐视频不生成外置歌词或封面。歌单只保存歌单自身的封面，JSON 结果在 `collection.artwork_sidecar` 中记录路径，多链接任务则在 `collections` 对应条目中记录。每首歌生成的外置文件路径记录在 `lyrics_sidecar` 和 `artwork_sidecar` 中。只保存外置歌词时，若已获取歌词却无法写入文件，`lyrics_status` 会显示 `sidecar_failed`。

| 输出 | 开启 | 关闭 |
|---|---|---|
| 音频中的歌词 | `--embed-lyrics` | `--no-embed-lyrics` |
| 独立歌词文件 | `--lyrics-sidecar` | `--no-lyrics-sidecar` |
| 音频中的封面 | `--embed-artwork` | `--no-embed-artwork` |
| 独立封面文件（含歌单封面） | `--artwork-sidecar` | `--no-artwork-sidecar` |

```bash
# 歌词只内嵌，同时保留内嵌封面和 cover.jpg
hiro run "<URL>" --no-lyrics-sidecar

# 歌词只保存为 .lrc，封面只内嵌
hiro run "<URL>" --no-embed-lyrics --no-artwork-sidecar
```

### 预演与档位查询

下载前可查询可用流媒体档位或执行空运行预演：

```bash
# 列出目标曲目可用的音频/视频档位信息后退出
hiro run "<URL>" --list-variants

# 仅解析链接与匹配结果，不下载媒体或写入文件
hiro run "<URL>" -o <out-dir>/ --dry-run
```

### 常用运行选项

| 选项 | 说明 |
|---|---|
| `-o, --out <path>` | 单曲输出文件路径，或专辑/歌单/批量输出目录（默认目录：`downloads`） |
| `--dir-template <tmpl>` | 专辑/艺人输出的可选子目录模板（专辑默认平铺；艺人默认：`{album_artist}/{album}`） |
| `--playlist-dir-template <tmpl>` | 歌单独立的子目录模板（默认：`playlists/{playlist}`） |
| `--disc-dir-template <tmpl>` | 多碟专辑（`disc_total > 1`）可选子目录模板（如 `CD{disc}`、`Disc {disc}`） |
| `--name-template <tmpl>` | 专辑/艺人/单曲文件名模板（默认：`{disc}-{track:02d} {title}`） |
| `--playlist-name-template <tmpl>` | 歌单曲目文件名模板（默认：`{playlist_index:02d}. {artist} - {title}`） |
| `--explicit-tag <text>` / `--clean-tag <text>` / `--apple-master-tag <text>` | 自定义 `{tag}` 中的 Explicit（`[E]`）、Clean（`[C]`）与 Apple Digital Master（`[M]`）标记文本；传入 `""` 可单独禁用 |
| `--overwrite` | 替换已存在的输出文件（默认跳过已有文件） |
| `--concurrency <N>` | 单曲分段下载并发数，取值范围 `1`–`8`（默认：`4`） |
| `--song-concurrency <N>` | 单个专辑、歌单或艺人链接及多链接批量下载时的并发曲目数，取值范围 `1`–`8`（默认 `4`）。设为 `1` 时逐首下载，开启 `--lease` 时始终逐首下载。按 Ctrl+C 后不再启动新曲目，等待正在下载的曲目结束。 |
| `--no-alac-repair` | 跳过无损曲目下载后的 ALAC 受损帧自动扫描、修复及受损轨道 `----:com.apple.iTunes:AlacBroken` 标签写入 |
| `--ffmpeg-verify` | 若本机安装 `ffmpeg`，对成品文件执行一次解码校验 |
| `--lyrics-format <fmt>` | 内嵌歌词标签与外挂歌词格式：`lrc`（默认）、`plain`、`karaoke` 或 `ttml` |
| `--save-sidecars` / `--no-sidecars` | 在音轨旁写出歌词与封面文件（默认开启） |
| `--relogin` | 会话过期时自动重新登录一次（需配合 `--email` 与 `--password-file`，不缓存密码） |
| `--json` | 在标准输出打印完整 JSON 结果（默认输出人类可读摘要） |
| `-v` / `-q` | 输出详细调试日志 / 静默模式（仅输出错误） |

## 配置文件

可将 [`hiro.toml.example`](hiro.toml.example) 复制为当前工作目录下的 `hiro.toml`，或通过 `--config <config-file>` 指定路径，以统一管理目录命名、文件名模板与常用参数：

```toml
[defaults]
state = "state"
out = "downloads"

[run]
quality = "alac"
quality_priority = ["alac", "aac"]
dir_template = "{album_artist}/{year} - {album}"
playlist_dir_template = "playlists/{playlist}"
disc_dir_template = "CD{disc}"            # 仅在 disc_total > 1 时自动插入
name_template = "{disc}-{track:02d} {title}"
playlist_name_template = "{playlist_index:02d}. {artist} - {title}"
lyrics_format = "lrc"                     # plain | lrc | karaoke | ttml
save_sidecars = true
embed_lyrics = true
lyrics_sidecar = true
embed_artwork = true
artwork_sidecar = true
concurrency = 4
song_concurrency = 4

[network]
# proxy = "http://127.0.0.1:7890"
```

支持的模板占位符：`{title}`、`{artist}`、`{album}`、`{album_artist}`、`{track}`、`{track_total}`、`{disc}`、`{disc_total}`、`{year}`、`{release_date}`、`{genre}`、`{label}`（别名 `{record_label}`、`{publisher}`）、`{copyright}`、`{upc}`、`{isrc}`、`{id}` / `{adam_id}`、`{album_id}`、`{artist_id}`、`{playlist}`、`{playlist_artist}` 以及 `{playlist_index}`（仅文件名模板）。数字字段支持 Python 格式说明符（如 `{track:02d}`、`{disc:02d}`）。完整带注释配置项详见 [`hiro.toml.example`](hiro.toml.example)。

优先级规则：命令行显式传入的参数优先于配置文件中的对应配置项。

## 会话管理与设备管理

### 会话管理

```bash
# 查看本地会话元数据摘要（不显示任何凭据内容）
hiro session show

# 在线检查当前会话是否仍然有效
hiro session check
```

如需指定非默认路径的会话文件，可传入 `--session <path>`。

### 本地设备目录管理

```bash
hiro device list      # 列出状态目录下的设备
hiro device show      # 查看设备目录摘要
hiro device verify    # 校验设备文件完整性
```

此外，可通过 `hiro device import`、`hiro device export`（支持 `--include-sessions`）与 `hiro device remove --yes` 执行设备目录的导入、导出及备份后移除操作。

### 迁移 Wrapper 数据目录

```bash
hiro device migrate-wrapper <wrapper-data-dir> --state state-migrated
hiro device verify --state state-migrated
hiro run <song-url> --state state-migrated --dry-run
```

仅支持完整源目录：必须包含 `ANDROID_ID`、`STOREFRONT_ID`、`DEV_TOKEN`、另一个媒体 `*_TOKEN`、`adi.pb`、`IC-Info.sids` 与 `mpl_db/{accounts,cookies,kvs}.sqlitedb`；`token_cache.json` 可选。迁移生成 `device.json`、`identity.json`、`session.json`、`store.json` 和 `IC-Info.sids`，不复制 `adi.pb`。GUID 使用 Kotone 默认全零 F2。目标目录已存在时必须传 `--overwrite`，校验通过后替换整个目标目录；`--json` 输出脱敏摘要。源目录只读，POSIX 上含 token 的 JSON 文件权限为 `0600`。

开发者 token 过期会警告并继续，token 与账号 DSID 不一致则报错。迁移将缓存订阅状态推断为 Enabled，并在会话及摘要中明确标注；这并非服务器实时订阅校验。默认运行预检查会自动读取迁移会话，无需传 `--session` 或 `--skip-precheck`。

### 设备槽位管理

单个账号可关联的远端设备数量有限。槽位已满时，新设备无法正常下载媒体内容，可通过以下步骤查询并解绑闲置设备：

```bash
# 1. 查看当前账号已关联的远端设备槽位列表
hiro device slots

# 2. 预览待解绑的远端设备（支持 --guid <guid> 或 --index <N>）
hiro device unbind --remote --guid <guid> --dry-run

# 3. 确认解绑（不可逆操作，需同时指定 --remote 与 --yes）
hiro device unbind --remote --guid <guid> --yes
```

> **注意：** 部分设备槽位可能存在冷却期限制，列表输出中会对此予以标注；处于冷却期内的设备暂无法解绑。

## 网络配置

支持通过 `--proxy` 指定 HTTP/HTTPS 代理，并使用 `hiro doctor --net` 探测远端关键端点的连通性：

```bash
hiro run "<URL>" --proxy http://127.0.0.1:7890
hiro doctor --net --proxy http://127.0.0.1:7890
```

- **TLS 证书信任**：在使用自签名证书代理的环境中，Hiro 默认信任操作系统受信任的根证书库；亦可通过 `--cacert <ca-bundle>` 指定自定义 CA 证书文件，或使用 `--insecure` 禁用 TLS 证书校验。
- **超时与重试**：可通过 `--timeout <sec>` 与 `--retries <N>` 调整 HTTP 超时时间与幂等请求自动重试次数（`run`/`login`/`radio` 默认超时 `30.0` 秒、重试 `2` 次；`doctor`/`session check` 默认超时 `15.0` 秒；`device slots`/`unbind` 默认超时 `25` 秒、重试 `1` 次）。

## 故障排查

- **登录时提示输入 6 位验证码**：新设备首次登录需完成账号双重认证，按提示输入受信设备收到的 6 位验证码完成验证；自动化场景可通过 `--two-factor file:<code-file>` 传入。
- **提示设备槽位已满**：账号关联设备数量达到上限。执行 `hiro device slots` 查看已绑定设备，并使用 `hiro device unbind --remote --guid <guid> --yes` 释放闲置槽位。
- **请求或下载出现 TLS 证书错误**：参阅 [网络配置](#网络配置)，先执行 `hiro doctor --net` 定位连通性及证书问题，并按需通过 `--cacert <ca-bundle>` 指定根证书。
- **会话过期**：重新执行 `hiro login` 刷新本地会话，或在执行 `hiro run` / `hiro radio` 时附加 `--relogin --email <email> --password-file <password-file>` 自动重新登录。
- **批量任务中部分曲目失败**：批量下载不会因单曲异常而中断整批任务，结束时将汇总各曲目的执行状态；排查具体曲目时可附加 `-v` 查看详细日志。
- **提示输出文件已存在**：`hiro run` 默认跳过已有媒体文件；需要替换时请附加 `--overwrite`。

## 命令参考

| 命令 | 用途 |
|---|---|
| `hiro device new \| import \| list \| show \| verify \| export \| remove` | 本地设备身份管理 |
| `hiro device slots \| unbind` | 账号远端设备槽位查询与解绑 |
| `hiro login` | 账号登录并保存会话文件 |
| `hiro run <URL>...` | 下载单曲、专辑、歌单、音乐视频或电台链接 |
| `hiro radio <station>` | 按电台 ID 或链接录制直播电台 |
| `hiro session show \| check` | 本地会话摘要查看与在线有效性校验 |
| `hiro doctor [--net] [--selftest]` | 运行环境检查、网络连通性探测与离线自检 |
| `hiro classic derive \| decrypt` | 本地 Classic 文件密钥推导与离线解密（进阶） |

全局选项：`--config <config-file>`（默认加载当前目录 `hiro.toml`）、`-v` / `--verbose`、`-q` / `--quiet`、`--json`、`--version`、`-h` / `--help`。任意子命令均可附加 `--help` 查看完整参数与默认值。

## 致谢

本项目的实现得益于以下开源项目提供的参考：

- [apple-auth/apple-auth](https://github.com/apple-auth/apple-auth) — 账号认证流程的参考。
- [jannuary/orchestrator](https://github.com/jannuary/orchestrator) — 直播电台密钥交付的参考。

本项目的开发由 Deepseek V4.1 Flash、Qwen4-Max 与 Gemini-4-Neon 模型在 Deepseek Harness 环境驱动完成。

## 许可证

[AGPL-3.0](LICENSE)