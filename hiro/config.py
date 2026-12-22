"""Global TOML configuration loader and CLI default integration."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from pathlib import Path
import sys
import tomllib
from typing import Any, Sequence

from .errors import ConfigError
from .live import validate_artwork_format
from .media_pipeline import validate_concurrency
from .radio import validate_radio_duration, validate_radio_track_limit, validate_subtitles_mode
from .urls import (
    parse_track_selection,
    validate_dir_template,
    validate_disc_dir_template,
    validate_name_template,
    validate_quality,
    validate_quality_priority,
    validate_template_tag,
    validate_video_quality,
)

DEFAULT_CONFIG_FILENAME = "hiro.toml"

_GLOBAL_SECTIONS = frozenset({"defaults", "global", "network"})
_FLAT_COMMANDS = frozenset({"run", "radio", "login", "doctor"})
_NESTED_COMMANDS: dict[str, frozenset[str]] = {
    "session": frozenset({"show", "check"}),
    "device": frozenset({"new", "import", "list", "show", "verify", "export", "remove", "slots", "unbind"}),
}

_STRING_KEYS = frozenset({
    "state",
    "store_state",
    "session",
    "cert",
    "out",
    "batch_file",
    "proxy",
    "cacert",
    "email",
    "password_file",
    "two_factor",
    "session_out",
    "pod",
    "bag_url",
    "start_url",
    "storefront",
    "spotify_market",
})

_NON_EMPTY_STRING_KEYS = frozenset({"state"})

_BOOL_KEYS = frozenset({
    "overwrite",
    "skip_precheck",
    "relogin",
    "dry_run",
    "list_variants",
    "insecure",
    "verbose",
    "quiet",
    "net",
    "selftest",
    "no_sap",
    "ffmpeg_verify",
    "save_playlist",
    "lease",
})

_INVERTED_BOOL_PAIRS: dict[str, tuple[str, bool]] = {
    "metadata": ("no_metadata", True),
    "no_metadata": ("no_metadata", False),
    "artwork": ("no_artwork", True),
    "no_artwork": ("no_artwork", False),
    "faststart": ("no_faststart", True),
    "no_faststart": ("no_faststart", False),
    "lyrics": ("fetch_lyrics", False),
    "fetch_lyrics": ("fetch_lyrics", False),
    "no_lyrics": ("fetch_lyrics", True),
    "alac_repair": ("no_alac_repair", True),
    "no_alac_repair": ("no_alac_repair", False),
    "embed_lyrics": ("embed_lyrics", False),
    "no_embed_lyrics": ("embed_lyrics", True),
    "lyrics_sidecar": ("lyrics_sidecar", False),
    "no_lyrics_sidecar": ("lyrics_sidecar", True),
    "embed_artwork": ("embed_artwork", False),
    "no_embed_artwork": ("embed_artwork", True),
    "artwork_sidecar": ("artwork_sidecar", False),
    "no_artwork_sidecar": ("artwork_sidecar", True),
    "save_sidecars": ("save_sidecars", False),
    "no_sidecars": ("save_sidecars", True),
    "progressive": ("progressive", False),
    "no_progressive": ("progressive", True),
    "resume": ("resume", False),
    "no_resume": ("resume", True),
    "fsync": ("fsync", False),
    "no_fsync": ("fsync", True),
}


@dataclass(frozen=True)
class HiroConfig:
    """Parsed and validated Hiro TOML configuration."""

    path: Path | None = None
    global_values: dict[str, Any] = field(default_factory=dict)
    command_values: dict[tuple[str, ...], dict[str, Any]] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        """Return ``True`` when neither global nor per-command settings are present."""
        return not self.global_values and not self.command_values

    def values_for(self, command_path: tuple[str, ...] = ()) -> dict[str, Any]:
        """Return merged config values for a command or subcommand path."""
        merged = dict(self.global_values)
        for length in range(1, len(command_path) + 1):
            prefix = command_path[:length]
            section = self.command_values.get(prefix)
            if section:
                merged.update(section)
        return merged


def extract_config_flag(argv: Sequence[str] | None = None) -> str | None:
    """Extract --config <path> or --config=<path> from CLI arguments."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    selected: str | None = None
    idx = 0
    while idx < len(raw_args):
        token = raw_args[idx]
        if token == "--":
            break
        if token == "--config":
            if idx + 1 >= len(raw_args):
                raise ConfigError("--config requires a file path")
            value = raw_args[idx + 1]
            if not str(value).strip():
                raise ConfigError("--config requires a non-empty file path")
            selected = str(value)
            idx += 2
            continue
        if token.startswith("--config="):
            value = token.split("=", 1)[1]
            if not value.strip():
                raise ConfigError("--config requires a non-empty file path")
            selected = value
        idx += 1
    return selected


def resolve_config_path(
    explicit_path: str | Path | None = None,
    *,
    cwd: Path | None = None,
) -> Path | None:
    """Resolve explicit --config path or default ./hiro.toml in cwd."""
    if explicit_path is not None:
        target = Path(explicit_path).expanduser()
        if not target.exists():
            raise ConfigError("config file not found", path=str(target))
        if not target.is_file():
            raise ConfigError("config path is not a file", path=str(target))
        return target

    base_dir = Path.cwd() if cwd is None else Path(cwd)
    candidate = base_dir / DEFAULT_CONFIG_FILENAME
    if candidate.exists():
        if not candidate.is_file():
            raise ConfigError("default config path is not a file", path=str(candidate))
        return candidate
    return None


def _normalize_key(raw_key: str) -> str:
    return raw_key.strip().lower().replace("-", "_")


def _require_bool(value: Any, *, key: str, path: Path) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(
            f"config key {key!r} must be a boolean",
            key=key,
            value=value,
            path=str(path),
        )
    return value


def _require_str(value: Any, *, key: str, path: Path, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise ConfigError(
            f"config key {key!r} must be a string",
            key=key,
            value=value,
            path=str(path),
        )
    if not allow_empty and not value.strip():
        raise ConfigError(
            f"config key {key!r} must not be empty",
            key=key,
            path=str(path),
        )
    return value


def _validate_section_entries(raw: dict[str, Any], *, path: Path, section: str) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    seen_dest_sources: dict[str, str] = {}

    for raw_key, value in raw.items():
        if isinstance(value, dict):
            raise ConfigError(
                f"unexpected nested table {raw_key!r} in [{section}]",
                section=section,
                key=raw_key,
                path=str(path),
            )
        key = _normalize_key(raw_key)

        if key in _STRING_KEYS:
            allow_empty = key not in _NON_EMPTY_STRING_KEYS
            parsed[key] = _require_str(value, key=raw_key, path=path, allow_empty=allow_empty)
            continue

        if key in _BOOL_KEYS:
            parsed[key] = _require_bool(value, key=raw_key, path=path)
            continue

        if key in _INVERTED_BOOL_PAIRS:
            dest, invert = _INVERTED_BOOL_PAIRS[key]
            if dest in seen_dest_sources:
                raise ConfigError(
                    f"conflicting config keys {seen_dest_sources[dest]!r} and {raw_key!r}",
                    section=section,
                    path=str(path),
                )
            seen_dest_sources[dest] = raw_key
            flag = _require_bool(value, key=raw_key, path=path)
            parsed[dest] = (not flag) if invert else flag
            continue

        if key == "quality":
            raw_quality = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["quality"] = validate_quality(raw_quality)
            continue

        if key == "quality_priority":
            if isinstance(value, list):
                items: list[str] = []
                for idx, entry in enumerate(value):
                    if not isinstance(entry, str) or not entry.strip():
                        raise ConfigError(
                            f"config key {raw_key!r} array item {idx} must be a non-empty string",
                            key=raw_key,
                            value=value,
                            path=str(path),
                        )
                    items.append(entry)
                parsed["quality_priority"] = validate_quality_priority(items)
            else:
                raw_qp = _require_str(value, key=raw_key, path=path, allow_empty=True)
                parsed["quality_priority"] = validate_quality_priority(raw_qp)
            continue

        if key == "muxer":
            raw_mux = _require_str(value, key=raw_key, path=path, allow_empty=False).strip().lower()
            if raw_mux not in ("auto", "none"):
                raise ConfigError(
                    "config key 'muxer' must be 'auto' or 'none'",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["muxer"] = raw_mux
            continue

        if key == "subtitles":
            raw_subtitles = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["subtitles"] = validate_subtitles_mode(raw_subtitles)
            continue

        if key == "video_quality":
            raw_vq = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["video_quality"] = validate_video_quality(raw_vq)
            continue

        if key == "duration":
            parsed["duration"] = validate_radio_duration(value)
            continue

        if key == "limit":
            parsed["limit"] = validate_radio_track_limit(value)
            continue

        if key == "concurrency":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(
                    "config key 'concurrency' must be an integer",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["concurrency"] = validate_concurrency(value)
            continue

        if key == "song_concurrency":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(
                    "config key 'song_concurrency' must be an integer",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["song_concurrency"] = validate_concurrency(value)
            continue

        if key == "source":
            raw_source = _require_str(value, key=raw_key, path=path, allow_empty=False).strip().lower()
            if raw_source not in ("subplayback", "enhanced-hls"):
                raise ConfigError(
                    "config key 'source' must be 'subplayback' or 'enhanced-hls'",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["source"] = raw_source
            continue

        if key == "tracks":
            raw_tracks = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parse_track_selection(raw_tracks)
            parsed["tracks"] = raw_tracks.strip()
            continue

        if key == "name_template":
            raw_tmpl = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["name_template"] = validate_name_template(raw_tmpl)
            continue

        if key == "playlist_name_template":
            raw_pl_tmpl = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["playlist_name_template"] = validate_name_template(raw_pl_tmpl)
            continue

        if key == "dir_template":
            raw_dir_tmpl = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["dir_template"] = validate_dir_template(raw_dir_tmpl)
            continue

        if key == "playlist_dir_template":
            raw_pl_dir_tmpl = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["playlist_dir_template"] = validate_dir_template(raw_pl_dir_tmpl)
            continue

        if key == "disc_dir_template":
            raw_disc_tmpl = _require_str(value, key=raw_key, path=path, allow_empty=True)
            parsed["disc_dir_template"] = validate_disc_dir_template(raw_disc_tmpl)
            continue

        if key in ("explicit_tag", "clean_tag", "apple_master_tag"):
            raw_tag = _require_str(value, key=raw_key, path=path, allow_empty=True)
            parsed[key] = validate_template_tag(raw_tag, option=raw_key)
            continue

        if key == "lyrics_format":
            raw_fmt = _require_str(value, key=raw_key, path=path, allow_empty=False).strip().lower()
            if raw_fmt not in ("plain", "lrc", "karaoke", "ttml"):
                raise ConfigError(
                    "config key 'lyrics_format' must be one of plain, lrc, karaoke, ttml",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["lyrics_format"] = raw_fmt
            continue

        if key == "artwork_size":
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ConfigError(
                    "config key 'artwork_size' must be a positive integer",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["artwork_size"] = value
            continue

        if key == "artwork_format":
            raw_art_fmt = _require_str(value, key=raw_key, path=path, allow_empty=False)
            parsed["artwork_format"] = validate_artwork_format(raw_art_fmt)
            continue

        if key == "timeout":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
                raise ConfigError(
                    "config key 'timeout' must be a positive number",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["timeout"] = float(value)
            continue

        if key == "retries":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigError(
                    "config key 'retries' must be a non-negative integer",
                    key=raw_key,
                    value=value,
                    path=str(path),
                )
            parsed["retries"] = value
            continue

        raise ConfigError(
            f"unknown config key {raw_key!r} in [{section}]",
            section=section,
            key=raw_key,
            path=str(path),
        )

    return parsed


def load_config(
    explicit_path: str | Path | None = None,
    *,
    cwd: Path | None = None,
) -> HiroConfig:
    """Load and validate configuration from --config or ./hiro.toml."""
    target = resolve_config_path(explicit_path, cwd=cwd)
    if target is None:
        return HiroConfig(path=None)

    try:
        text = target.read_text(encoding="utf-8")
        document = tomllib.loads(text)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"failed to parse config file {target}: {exc}", path=str(target)) from exc

    if not isinstance(document, dict):
        raise ConfigError("config root must be a TOML table", path=str(target))

    top_scalars: dict[str, Any] = {}
    section_globals: dict[str, dict[str, Any]] = {}
    command_values: dict[tuple[str, ...], dict[str, Any]] = {}

    for raw_key, value in document.items():
        if not isinstance(value, dict):
            top_scalars[raw_key] = value
            continue

        sec = raw_key.strip().lower()
        if sec in _GLOBAL_SECTIONS:
            section_globals[sec] = _validate_section_entries(value, path=target, section=sec)
            continue

        if sec in _FLAT_COMMANDS:
            command_values[(sec,)] = _validate_section_entries(value, path=target, section=sec)
            continue

        if sec in _NESTED_COMMANDS:
            allowed_subs = _NESTED_COMMANDS[sec]
            cmd_scalars: dict[str, Any] = {}
            for sub_key, sub_val in value.items():
                if isinstance(sub_val, dict):
                    sub_name = sub_key.strip().lower()
                    if sub_name not in allowed_subs:
                        raise ConfigError(
                            f"unknown config section [{sec}.{sub_key}]",
                            section=f"{sec}.{sub_key}",
                            path=str(target),
                        )
                    command_values[(sec, sub_name)] = _validate_section_entries(
                        sub_val,
                        path=target,
                        section=f"{sec}.{sub_name}",
                    )
                else:
                    cmd_scalars[sub_key] = sub_val
            if cmd_scalars:
                command_values[(sec,)] = _validate_section_entries(cmd_scalars, path=target, section=sec)
            continue

        raise ConfigError(f"unknown config section [{raw_key}]", section=raw_key, path=str(target))

    global_values: dict[str, Any] = {}
    for sec_name in ("defaults", "global", "network"):
        if sec_name in section_globals:
            global_values.update(section_globals[sec_name])
    if top_scalars:
        global_values.update(_validate_section_entries(top_scalars, path=target, section="root"))

    return HiroConfig(path=target, global_values=global_values, command_values=command_values)


def apply_config_to_parser(
    parser: argparse.ArgumentParser,
    config: HiroConfig,
    command_path: tuple[str, ...] = (),
) -> None:
    """Apply loaded configuration defaults to a parser and its subparsers recursively.

    CLI arguments supplied explicitly on the command line always override these defaults.
    """
    if config.is_empty:
        return

    values = config.values_for(command_path)
    is_root = len(command_path) == 0

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub_name, subparser in action.choices.items():
                apply_config_to_parser(subparser, config, command_path + (sub_name,))
            continue

        dest = getattr(action, "dest", None)
        if not dest or dest not in values:
            continue
        if not is_root and dest in ("verbose", "quiet"):
            # Subparsers keep SUPPRESS for -v/-q so root-level flags are not overwritten.
            continue
        val = values[dest]
        action.default = val
        if getattr(action, "required", False) and val is not None:
            action.required = False

    known_dests = {
        getattr(action, "dest", None)
        for action in parser._actions
        if not isinstance(action, argparse._SubParsersAction)
    }
    known_dests.update(parser._defaults.keys())
    updates = {}
    for key, val in values.items():
        if key not in known_dests:
            continue
        if not is_root and key in ("verbose", "quiet"):
            continue
        updates[key] = val
    if updates:
        parser.set_defaults(**updates)
