# td_applemdl (Hiro)

[![CI](https://github.com/T-Dynamos/td_applemdl/actions/workflows/ci.yml/badge.svg)](https://github.com/T-Dynamos/td_applemdl/actions/workflows/ci.yml)

English | [简体中文](README.zh-CN.md)

Hiro is a pure-Python command-line tool that saves songs, albums, playlists, music videos, and live radio stations as locally playable audio or video files using an Apple Music subscription account.

The project is named after [Hiro Shinosawa (篠澤広)](https://bangumi.tv/character/153582).

> **Usage notice:** This tool is intended solely for saving authorized media locally within the scope of a personal, valid subscription account. Users are responsible for complying with the Apple Terms of Service and all applicable laws.

## Features

- **Multiple media types**: songs, albums, playlists, artist pages, and music videos; multiple links per invocation, batch lists via a manifest file, and `isrc:<CODE>` lookups.
- **Selectable audio quality**: ALAC lossless (default), Hi-Res lossless, Dolby Atmos, AC3, and AAC.
- **Music videos**: multiple resolution options, preserving audio, video, and subtitle tracks.
- **Live radio recording**: record a station by ID or link for a specified duration to a local audio file.
- **Complete metadata and lyrics**: standard tags (title, artist, album, track number, and more), embedded cover artwork, synchronized lyrics, and optional cover/lyrics sidecar files (`--save-sidecars`).
- **Streaming-friendly output**: M4A files are faststart-optimized by default and play in mainstream local media players.
- **Batch ergonomics**: configurable codec fallback chains (`--quality-priority`), catalog metadata pre-warming with in-flight de-duplication, and `.m3u8` playlist export (`--save-playlist`).
- **Convenient defaults and retries**: single tracks and albums save flat in the current directory by default; existing files are skipped, and failed track downloads are attempted up to three times.
- **Spotify playlist import**: Spotify playlist links are matched to Apple Music tracks and downloaded through the normal batch flow.

## Installation

Python 3.11 or later is required.

```bash
pip install git+https://github.com/T-Dynamos/td_applemdl.git
```

`pip` resolves and installs all required dependencies automatically. Verify the installation and local environment with:

```bash
hiro --version
hiro doctor
```

`hiro doctor` inspects the local environment; add `--net` to also probe connectivity to remote service endpoints.

## Quick Start

First-time use consists of three steps: initialize a device identity, sign in, and download media. State defaults to `${XDG_DATA_HOME:-~/.local/share}/hiro/state` (override with `--state`).

1. **Initialize a device identity**

   ```bash
   hiro device new --username <email>
   ```

   This creates local device identity files in the default state directory. The same state directory can be reused for the account indefinitely; there is no need to recreate it.

   > **Note:** Each account can associate only a limited number of devices. If you later encounter a device-slot-limit error, see [Device Slot Management](#device-slot-management).

2. **Sign in**

   ```bash
   hiro login --email <email>
   ```

   - The password is entered interactively by default; alternatively, use `--password-file <password-file>` to read it from a text file containing a single line.
   - The first sign-in on a new device usually requires two-factor authentication. Enter the 6-digit code received on a trusted device when prompted; for automation, supply the code via `--two-factor file:<code-file>` or `--two-factor cmd:<command>`.
   - On success, the session is saved to `<state>/session.json` (customize with `--session-out <path>`). Subsequent downloads reuse this session automatically without signing in again.

3. **Download media**

   ```bash
   hiro run "https://music.apple.com/us/song/example-song/1440000000" -o song.m4a
   ```

   On completion, a summary with the output path, file size, and duration is printed. The resulting file opens directly in any local media player.

## Downloading

### Albums and Playlists

Single tracks and albums without `-o` are saved flat in the current directory. To download an entire playlist, specify an output directory. Default album file naming is `{disc}-{track:02d} {title}`. Artist collections default to `downloads/<album_artist>/<album>/`. Playlists default to `downloads/playlists/<playlist name>/` with naming `{playlist_index:02d}. {artist} - {title}` (the 1-based position within the playlist):

```bash
# Download a full album into a directory
hiro run "https://music.apple.com/us/album/example-album/1440000000" -o <out-dir>/

# Download only tracks 1, 3, and 5 through 7 of a playlist
hiro run "<URL>" -o <out-dir>/ --tracks 1,3,5-7
```

Existing output files are skipped automatically; pass `--overwrite` to replace them. Each track download is attempted up to three times; if it still fails during a batch, the remaining tracks continue and the final summary reports successes, skips, and failures. R-running the same command skips completed files and retries failed tracks.

### Multiple Links and Manifest Files

Pass multiple links in one invocation, or read a batch manifest with `--batch-file` (one URL per line; blank lines and `#` comments are ignored):

```bash
hiro run "<URL1>" "<URL2>" "<URL3>" -o <out-dir>/

# Read links from a manifest file
hiro run --batch-file <batch-file> -o <out-dir>/
```

### Spotify Public Playlists

Hiro detects Spotify playlist URLs and imports their songs, then matches them against Apple Music (ISRC first, title and artist as a conservative fallback). Imported Spotify tracks save flat in the current directory by default; pass `-o <dir>/` to choose another destination. Hiro caches completed Spotify track IDs and output paths in `<state>/spotify-downloads.json`, skipping cached tracks only while their output files still exist. The playlist is checked again on every run, so newly added tracks are matched and downloaded; removed output files are retried.

Spotify playlist import uses [`td_spotdl`](https://github.com/T-Dynamos/td_spotdl), the companion helper maintained with this project. Install and sign in to it once before using Spotify links with Hiro:
```bash
# Install td_spotdl (requires Go 1.27+, CGo, and ffmpeg).
git clone https://github.com/T-Dynamos/td_spotdl.git
cd td_spotdl
./scripts/install.sh
td_spotdl --init-config

# First export opens Spotify's device sign-in flow if credentials aren't saved yet.
td_spotdl --export-playlist "https://open.spotify.com/playlist/<playlist-id>" > /dev/null

# Run the playlist through Hiro; downloads go to the current directory by default.
hiro run "https://open.spotify.com/playlist/<playlist-id>" --spotify-market US --save-playlist
```

`td_spotdl` saves the Spotify session at `$XDG_DATA_HOME/spotirip-lossless/credentials.json` (or `~/.local/share/spotirip-lossless/credentials.json`) and Hiro reads it through the helper; Hiro does not read or save Spotify credentials itself. Set `SPOTIRIP_LOSSLESS_BIN` or `SPOTIRIP_LOSSLESS_CREDENTIALS` to override the helper or credentials path. If you prefer not to use `td_spotdl`, Hiro can use `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` from a Spotify developer app instead.

`--spotify-market` (or `SPOTIFY_MARKET`) defaults to `US` and selects the Spotify market and Apple Music storefront. When multiple Apple Music candidates match, Hiro selects the top-ranked candidate (exact title/artist match, then closest duration); tracks without a confident match and unavailable playlist items are reported as failures. Matched songs download through the normal batch flow, so reruns skip completed files and retry failed downloads up to three times. The helper includes request retry handling and pauses between tracks when it performs Spotify downloads directly; Hiro's Apple Music downloads use Hiro's per-track retries.

### Audio Quality

Select the preferred audio tier with `--quality` (`hiro run` defaults to `alac`):

```bash
hiro run "<URL>" --quality alac
hiro run "<URL>" --quality hi-res
hiro run "<URL>" --quality atmos
hiro run "<URL>" --quality aac
hiro run "<URL>" --quality audio-alac-stereo-192000-24   # exact HLS GROUP-ID
hiro run "<URL>" --quality audio-HE-stereo-64
```

Any HLS audio GROUP-ID (e.g. `audio-alac-stereo-192000-24`, `audio-HE-stereo-64`, `audio-stereo-256`) may also be passed to `--quality`; an unknown group fails with the list of available group ids.

| Value | Description |
|---|---|
| `alac` | ALAC lossless audio (default for `hiro run`) |
| `hi-res` | Hi-Res ALAC lossless audio |
| `atmos` | Dolby Atmos spatial audio |
| `ac3` | Dolby Digital (AC-3) audio |
| `aac` | AAC lossy audio, smaller files |
| `auto` | Best available tier selected automatically (default for `hiro radio`) |

When the requested tier is unavailable for a track, the best available alternative is selected automatically.

### Music Videos

Select the preferred video resolution with `--video-quality` (default: `best`):

```bash
hiro run "https://music.apple.com/us/music-video/example-video/1270000000" --video-quality 1080p -o mv.m4v
```

Available resolutions: `best` (default), `1080p`, `720p`, `480p`, `sd`, `hdmv`, `sdmv`. Without `-o`, video downloads default to `downloads/music-videos/`.

### Radio & Broadcast Shows

Use `hiro radio` (station ID or link) or pass any `ra.` station link directly to `hiro run`. Hiro automatically dispatches by station kind:

- **Radio Episodes (VOD, audio or video)**: Downloads the **full episode** concurrently when `--duration` is omitted (`.m4a` for audio, muxed `.mp4` for video, tagged with show name and air date). Pass `--duration <sec>` explicitly to cap the download.
- **Live Radio Streams**: Records from the live edge for `--duration` seconds (defaults to `30` when omitted). Free stations declaring `requiresSubscription: false` bypass the subscription precheck automatically.
- **Personal / Editorial / Seeded Stations (`tracks` queues)**: Fetches upcoming tracks via `next-tracks` and downloads them through the standard song pipeline; control the count with `--limit <N>` (default: `10`).

```bash
# Download a full on-demand radio episode
hiro radio "https://music.apple.com/cn/station/matchbox/ra.6822043553"

# Record Apple Music 1 live for 60 seconds by station ID
hiro radio ra.978194965 --duration 60 -o am1.m4a

# Fetch and download 5 tracks from an editorial or personal station
hiro radio ra.985484943 --limit 5 -o <out-dir>/
```

`hiro radio` defaults to `--quality auto` (and `--video-quality best` for video broadcasts/episodes), supports `--concurrency` (default: `4`), and accepts a two-letter region code via `--storefront <code2>` (defaults to the session region).

Video radio episodes/streams that publish an HLS `SUBTITLES` rendition also save a `.vtt` sidecar next to the media file, using the same base name (a `.<language>` suffix is appended when several subtitle tracks exist). Control this with `--subtitles off|embed|sidecar` (default: `sidecar`; `embed` currently falls back to a sidecar because the built-in pure-Python muxer has no `mov_text` support).

### Output Naming and Metadata

For batch or directory output, customize file naming with `--name-template` (default: `{disc}-{track:02d} {title}`). Available fields include `artist`, `title`, `album`, `album_artist`, `track`, `disc`, `year`, `adam_id`, `codec` (e.g. `ALAC`, `Atmos`, `AAC`), `quality` (e.g. `24-bit 96kHz`, `16-bit 44.1kHz`, `256kbps`), and `tag` (combined Apple Digital Master / Explicit / Clean badges such as `[M] [E]`, `[E]`, `[C]`, customizable via `--explicit-tag`, `--clean-tag`, `--apple-master-tag`). Playlist downloads instead use `--playlist-name-template` (default: `{playlist_index:02d}. {artist} - {title}`, where `playlist_index` is the 1-based track position and `playlist`/`playlist_artist` are also available) unless `--name-template` is given explicitly. Albums download flat by default; `--dir-template` can optionally add album folders and customize artist layouts (artists default to `{album_artist}/{album}`). Templates also support album-level `{codec}`, `{quality}`, and `{tag}` so tracks with mixed bit depths, sample rates, or ratings stay grouped together. Playlists are stored under `downloads/playlists/<playlist name>/`; single tracks and albums are saved flat in the current directory unless a configured or command-line output path is supplied.

```bash
hiro run "<URL>" -o <out-dir>/ --name-template "{track:02d} - {title}"
hiro run "<ALBUM_URL>" --dir-template "{album_artist}/{album} [{codec} {quality}]"
hiro run "<PLAYLIST_URL>" --playlist-name-template "{playlist_index:02d} - {title}"
```

| Option | Description |
|---|---|
| `--artwork-size <px>` | Square cover artwork edge length in pixels (default: `5000`) |
| `--artwork-format <fmt>` | Cover artwork image format: `jpg` (default, alias `jpeg`) or `png` (affects embedded `covr` and `cover.<ext>` sidecar) |
| `--artwork` / `--no-artwork` | Enable artwork (default) or skip artwork retrieval, embedding and cover files |
| `--no-lyrics` | Skip lyrics retrieval, embedding and lyrics files |
| `--no-sidecars` | Disable both lyrics and cover files while keeping the embedding settings |
| `--no-metadata` | Skip standard MP4 metadata tags |
| `--no-faststart` | Disable M4A faststart remuxing |

#### Choosing lyrics and artwork outputs

For song downloads, `hiro run` enables all four outputs by default. Turn off any one independently. The master switches above take precedence. Use `--artwork` or `--lyrics` to re-enable retrieval if it was disabled in `hiro.toml`.

HLS and Classic audio use the same settings. Classic music videos do not write separate lyrics or cover files. A playlist uses its own cover instead of individual track covers. The JSON summary reports the playlist cover under `collection.artwork_sidecar` (or each entry in `collections` for multiple URLs). Track results include `lyrics_sidecar` and `artwork_sidecar` paths when written. For file-only lyrics, `lyrics_status` is `sidecar_failed` if Hiro retrieved lyrics but could not save them.

| Output | Enable | Disable |
|---|---|---|
| Embedded lyrics | `--embed-lyrics` | `--no-embed-lyrics` |
| Separate lyrics file | `--lyrics-sidecar` | `--no-lyrics-sidecar` |
| Embedded cover | `--embed-artwork` | `--no-embed-artwork` |
| Separate cover file (including playlist covers) | `--artwork-sidecar` | `--no-artwork-sidecar` |

```bash
# Embed lyrics without a separate lyrics file. Keep both the embedded cover and cover.jpg.
hiro run "<URL>" --no-lyrics-sidecar

# Save lyrics only as .lrc and keep artwork only in the audio file.
hiro run "<URL>" --no-embed-lyrics --no-artwork-sidecar
```

### Preview and Variant Listing

Inspect available tiers or preview a download before running it:

```bash
# List available audio/video tiers for the target and exit
hiro run "<URL>" --list-variants

# Resolve links and matches only; no media download or file writes
hiro run "<URL>" -o <out-dir>/ --dry-run
```

### Common Run Options

| Option | Description |
|---|---|
| `-o, --out <path>` | Output file for a single track, or output directory for albums/playlists/batches (single tracks and albums default to the current directory; playlists and batches to `downloads`) |
| `--dir-template <tmpl>` | Optional subdirectory template for album output; artists default to `{album_artist}/{album}` |
| `--playlist-dir-template <tmpl>` | Independent subdirectory template for playlists (default: `playlists/{playlist}`) |
| `--disc-dir-template <tmpl>` | Optional multi-disc subfolder template when `disc_total > 1` (e.g. `CD{disc}`, `Disc {disc}`) |
| `--name-template <tmpl>` | Filename template for album/artist/single-track output (default: `{disc}-{track:02d} {title}`) |
| `--playlist-name-template <tmpl>` | Filename template for playlist tracks (default: `{playlist_index:02d}. {artist} - {title}`) |
| `--explicit-tag <text>` / `--clean-tag <text>` / `--apple-master-tag <text>` | Customize `{tag}` badges for Explicit (`[E]`), Clean (`[C]`), and Apple Digital Master (`[M]`); pass `""` to disable any badge |
| `--overwrite` | Replace existing output files (existing files are skipped by default) |
| `--concurrency <N>` | Segment download concurrency, `1`–`8` (default: `4`) |
| `--song-concurrency <N>` | Concurrent tracks for a single collection URL or a multi-URL batch, `1`–`8` (default: `4`). Use `1` for serial downloads. `--lease` always runs tracks serially. Ctrl+C stops scheduling new tracks and waits for active tracks to finish. |
| `--no-alac-repair` | Skip the automatic ALAC damaged-frame scan, repair, and `----:com.apple.iTunes:AlacBroken` diagnostic tag applied to damaged lossless tracks |
| `--ffmpeg-verify` | Decode the finished file once with `ffmpeg` (when installed) to prove it plays |
| `--lyrics-format <fmt>` | Lyrics tag and sidecar format: `lrc` (default), `plain`, `karaoke`, or `ttml` |
| `--save-sidecars` / `--no-sidecars` | Write lyrics and cover sidecar files next to each downloaded track (default: enabled) |
| `--relogin` | Re-authenticate once automatically when the session expires (requires `--email` and `--password-file`; the password is not cached) |
| `--json` | Print the full JSON result to stdout (a human-readable summary is printed by default) |
| `-v` / `-q` | Verbose debug logging / quiet mode (errors only) |

## Configuration File

Copy [`hiro.toml.example`](hiro.toml.example) to `hiro.toml` in the working directory, or pass `--config <config-file>`, to manage output layout, naming templates, and common options:

```toml
[defaults]
# Omit state to use ${XDG_DATA_HOME:-~/.local/share}/hiro/state, or set a custom path.
out = "downloads"

[run]
quality = "alac"
quality_priority = ["alac", "aac"]
dir_template = "{album_artist}/{year} - {album}"
playlist_dir_template = "playlists/{playlist}"
disc_dir_template = "CD{disc}"            # inserted only when disc_total > 1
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

Supported template placeholders: `{title}`, `{artist}`, `{album}`, `{album_artist}`, `{track}`, `{track_total}`, `{disc}`, `{disc_total}`, `{year}`, `{release_date}`, `{genre}`, `{label}` (aliases `{record_label}`, `{publisher}`), `{copyright}`, `{upc}`, `{isrc}`, `{id}` / `{adam_id}`, `{album_id}`, `{artist_id}`, `{playlist}`, `{playlist_artist}`, and `{playlist_index}` (filename templates only). Numeric placeholders accept Python format specs such as `{track:02d}` or `{disc:02d}`. See [`hiro.toml.example`](hiro.toml.example) for the complete annotated reference.

Precedence: explicitly provided command-line arguments override the corresponding configuration values.

## Session and Device Management

### Sessions

```bash
# Show a local session metadata summary (no credential values are printed)
hiro session show

# Check online whether the current session is still valid
hiro session check
```

To use a session file at a non-default path, pass `--session <path>`.

### Local Device Directories

```bash
hiro device list      # List devices under the state directory
hiro device show      # Show a device directory summary
hiro device verify    # Verify device file integrity
```

Device directories can also be imported (`hiro device import`), exported (`hiro device export`, with `--include-sessions`), and removed after backup (`hiro device remove --yes`).

### Migrate a Wrapper Data Directory

```bash
hiro device migrate-wrapper <wrapper-data-dir> --state state-migrated
hiro device verify --state state-migrated
hiro run <song-url> --state state-migrated --dry-run
```

The source must contain `ANDROID_ID`, `STOREFRONT_ID`, `DEV_TOKEN`, one other media `*_TOKEN`, `adi.pb`, `IC-Info.sids`, and `mpl_db/{accounts,cookies,kvs}.sqlitedb`. `token_cache.json` is optional. Migration writes `device.json`, `identity.json`, `session.json`, `store.json`, and `IC-Info.sids`; it does not copy `adi.pb`. The GUID uses Kotone's default zero F2. Existing targets require `--overwrite`, which replaces the target directory after validation; `--json` returns a sanitized summary. Source files are read only. Token-bearing JSON files use mode `0600` on POSIX.

An expired developer token produces a warning; a token/account DSID mismatch is an error. Cached subscription status is inferred as Enabled during migration and is explicitly marked in the session and summary; it is not a fresh server entitlement check. The default run precheck reads this session automatically, without `--session` or `--skip-precheck`.

### Device Slot Management

Each account can associate only a limited number of remote devices. When all slots are occupied, new devices cannot download media. Query and unbind idle devices as follows:

```bash
# 1. List the remote device slots associated with the account
hiro device slots

# 2. Preview the device to unbind (supports --guid <guid> or --index <N>)
hiro device unbind --remote --guid <guid> --dry-run

# 3. Confirm the unbind (irreversible; requires both --remote and --yes)
hiro device unbind --remote --guid <guid> --yes
```

> **Note:** Some device slots are subject to a cooldown period, which is indicated in the listing; devices within the cooldown cannot be unbound yet.

## Network Configuration

Use `--proxy` to specify an HTTP/HTTPS proxy, and `hiro doctor --net` to probe connectivity to key remote endpoints:

```bash
hiro run "<URL>" --proxy http://127.0.0.1:7890
hiro doctor --net --proxy http://127.0.0.1:7890
```

- **TLS certificate trust**: in environments with self-signed certificate proxies, Hiro trusts the operating system's trusted root store by default; alternatively, specify a custom CA bundle with `--cacert <ca-bundle>`, or disable TLS verification with `--insecure`.
- **Timeouts and retries**: adjust the HTTP timeout and automatic retry count for idempotent requests with `--timeout <sec>` and `--retries <N>` (defaults: `run`/`login`/`radio` 30.0 s and 2 retries; `doctor`/`session check` 15.0 s; `device slots`/`unbind` 25 s and 1 retry).

## Troubleshooting

- **A 6-digit verification code is requested at sign-in**: the first sign-in on a new device requires two-factor authentication; enter the code received on a trusted device. For automation, supply it via `--two-factor file:<code-file>`.
- **Device slot limit reached**: the account has reached its device association limit. Run `hiro device slots` to review associated devices and `hiro device unbind --remote --guid <guid> --yes` to release an idle slot.
- **TLS certificate errors during requests or downloads**: see [Network Configuration](#network-configuration); run `hiro doctor --net` to isolate connectivity or certificate issues, and specify a root certificate with `--cacert <ca-bundle>` as needed.
- **Session expired**: run `hiro login` again to refresh the local session, or add `--relogin --email <email> --password-file <password-file>` to `hiro run` / `hiro radio` for automatic re-authentication.
- **Some tracks fail in a batch**: a batch is not interrupted by individual track failures; per-track status is summarized at the end. Add `-v` to inspect detailed logs for a specific track.
- **Output file already exists**: `hiro run` skips existing media outputs by default; add `--overwrite` to replace them.

## Command Reference

| Command | Purpose |
|---|---|
| `hiro device new \| import \| list \| show \| verify \| export \| remove` | Local device identity management |
| `hiro device slots \| unbind` | Remote device slot listing and unbinding |
| `hiro login` | Sign in and save the session file |
| `hiro run <URL>...` | Download songs, albums, playlists, music videos, or station links |
| `hiro radio <station>` | Record a live radio station by ID or link |
| `hiro session show \| check` | Local session summary and online validity check |
| `hiro doctor [--net] [--selftest]` | Environment inspection, connectivity probing, and offline self-test |
| `hiro classic derive \| decrypt` | Key derivation and offline decryption for local Classic files (advanced) |

Global options: `--config <config-file>` (loads `hiro.toml` from the current directory by default), `-v` / `--verbose`, `-q` / `--quiet`, `--json`, `--version`, `-h` / `--help`. Append `--help` to any subcommand for the full parameter list and defaults.

## Acknowledgments

This project benefited from the following open-source references:

- [apple-auth/apple-auth](https://github.com/apple-auth/apple-auth) — reference for the account authentication flow.
- [jannuary/orchestrator](https://github.com/jannuary/orchestrator) — reference for live radio key delivery.

Development was carried out by the Deepseek V4.1 Flash, Qwen4-Max, and Gemini-4-Neon models within the Deepseek Harness environment.

## License

[AGPL-3.0](LICENSE)