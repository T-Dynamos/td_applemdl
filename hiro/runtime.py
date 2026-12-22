"""High-level session runtime orchestrating auth, catalog lookup, and media decryption."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, cast
from urllib.parse import urljoin, urlparse

from .backends import get_backend
from .backends.port import (
    DeviceProfile,
    import_state_directory,
    load_profile,
    load_store_session,
    make_store_client,
    open_sap as open_sap_via_port,
    require_store_profile,
)
from .auth_types import SessionProfile
from .errors import CkcError, ConfigError, FpsError, LinkError, MediaError, PlaylistError, service_error_hint
from .identity import normalize_android_user_agent
from .log import format_bytes, get_logger, mask_dsid, sanitize_url
from .media import TrackMetadata
from .alac_repair import (
    format_alac_broken_tag,
    repair_alac_file,
    scan_alac_file,
    write_alac_broken_tag,
)
from .media_pipeline import (
    DEFAULT_CONCURRENCY,
    download_and_decrypt_classic,
    download_and_decrypt_dual_hls,
    download_and_decrypt_segments,
    finalize_m4a_file,
    resolve_muxer,
    segment_progress_context,
    validate_concurrency,
)
from . import m3u8 as playlist_mod
from .live import (
    BUNDLE_VERSION,
    CatalogCollection,
    CatalogTrack,
    acquire_amp_tokens,
    is_api_token_fresh,
    DEFAULT_ARTWORK_FORMAT,
    DEFAULT_ARTWORK_SIZE,
    validate_artwork_format,
    FPS_CERT_URL,
    dispatch_classic_assets,
    dispatch_hls_playlist_url,
    download_and_decrypt,
    extract_dispatch_metadata,
    extract_dispatch_verification_meta,
    fetch_amp_lyrics,
    fetch_artwork,
    fetch_artwork_cached,
    COVER_CACHE,
    fetch_fps_certificate,
    fetch_media_playlist,
    fetch_media_playlist_with_info,
    inspect_mp4_artifact,
    verify_downloaded_artifact,
    lyrics_sidecar_name,
    render_lyrics,
    request_ckc,
    request_developer_token,
    request_master_playlist,
    request_media_user_token,
    request_webplayback_manifest,
    WEBPLAYBACK_LICENSE_URL,
    resolve_catalog_tracks,
    resolve_song_metadata,
    select_variant,
    storefront_country_code,
    resolve_storefront_language,
)
from .radio import (
    DEFAULT_RADIO_DURATION,
    DEFAULT_RADIO_TRACK_LIMIT,
    RADIO_DEFAULT_EVENT,
    fetch_radio_certificate,
    fetch_radio_play_asset,
    fetch_station_info,
    fetch_station_next_tracks,
    is_geoblocked_radio_url,
    normalize_station_id,
    parse_radio_media_playlist,
    record_radio_dual_stream,
    record_radio_stream,
    request_radio_ckc,
    resolve_radio_playlist,
    validate_radio_duration,
    validate_radio_track_limit,
    download_radio_subtitles,
    validate_subtitles_mode,
)
from .net import DEFAULT_RETRIES, Clock, HttpClient, Response
from .video_kd import derive_video_key
from .session import (
    classify_session_failure,
    format_session_expired_guidance,
    format_subscription_error,
    inspect_relogin_readiness,
    precheck_subscription,
    read_session_amp_tokens,
    session_path_for,
    update_session_amp_tokens,
    write_run_session,
)
from .subplayback import (
    DEFAULT_LEASE_RENEW_BUFFER_SECONDS,
    LeaseState,
    content_key as dispatch_content_key,
    dispatch_document,
    format_dispatch_failure,
    is_amd_clock_retryable,
    lease_renew,
    lease_start,
    lease_stop,
    playlist_url as dispatch_playlist_url,
)
from . import subplayback as subplayback_mod
from .tokens import scrape_developer_token
from .urls import (
    DEFAULT_APPLE_MASTER_TAG,
    DEFAULT_CLEAN_TAG,
    DEFAULT_DIR_TEMPLATE,
    DEFAULT_EXPLICIT_TAG,
    DEFAULT_NAME_TEMPLATE,
    DEFAULT_PLAYLIST_DIR_TEMPLATE,
    DEFAULT_PLAYLIST_NAME_TEMPLATE,
    StoreLink,
    format_dir_name,
    format_disc_dir_name,
    format_track_filename,
    parse_link,
    parse_track_selection,
    sanitize_filename,
    select_collection_stream_tags,
    select_tracks,
    stream_template_rank,
    stream_template_tags,
    template_uses_deferred_fields,
    template_uses_stream_fields,
    validate_dir_template,
    validate_disc_dir_template,
    validate_name_template,
    validate_quality,
    validate_quality_priority,
    validate_template_tag,
    validate_video_quality,
)


_TRACK_DOWNLOAD_ATTEMPTS = 3
_DEFAULT_FETCH_MEDIA_PLAYLIST = fetch_media_playlist

_CLOCK_AUTH_HOSTS = frozenset({
    'play.itunes.apple.com',
    'buy.itunes.apple.com',
    'init.itunes.apple.com',
    'auth.itunes.apple.com',
    'gsa.apple.com',
    'idmsa.apple.com',
    'setup.icloud.com',
})
_CLOCK_AUTH_HOST_RE = re.compile(
    r'^p\d+-(?:buy|play|auth)\.itunes\.apple\.com$',
    re.IGNORECASE,
)


def _iter_response_headers(response: object):
    raw = getattr(response, 'raw_headers', None)
    if raw:
        return raw
    headers = getattr(response, 'headers', None)
    if isinstance(headers, dict):
        return headers.items()
    return ()


def _is_clock_authoritative_response(req_url: str, response: object) -> bool:
    """Return True only when ``req_url``/``response`` is a non-cached store/auth endpoint safe for OTP clock sync."""
    host = (urlparse(str(req_url)).hostname or '').lower()
    if not host:
        return False
    if host not in _CLOCK_AUTH_HOSTS and not _CLOCK_AUTH_HOST_RE.match(host):
        return False
    for raw_key, raw_val in _iter_response_headers(response):
        key = str(raw_key).lower()
        if key == 'age':
            try:
                if float(str(raw_val).strip()) > 0:
                    return False
            except (TypeError, ValueError):
                pass
        elif key in ('x-cache', 'x-cache-lookup'):
            if 'hit' in str(raw_val).lower():
                return False
    return True


def _fetch_media_with_info(http, variant_url: str, headers: dict | None = None):
    if fetch_media_playlist is _DEFAULT_FETCH_MEDIA_PLAYLIST:
        return fetch_media_playlist_with_info(http, variant_url, headers=headers)
    if headers is not None:
        media = fetch_media_playlist(http, variant_url, headers=headers)
    else:
        media = fetch_media_playlist(http, variant_url)
    return media, {}


class _CallableClock:
    # Adapts a plain callable to the Clock surface used by the runtime.

    def __init__(self, fn) -> None:
        self._fn = fn

    def now(self) -> float:
        return float(self._fn())

    def update_from_headers(self, headers) -> float:
        return 0.0


_log = get_logger('runtime')
_http_log = get_logger('http')


def _log_fps_cert(cert_info: dict | None) -> None:
    if not isinstance(cert_info, dict):
        return
    cert_source = cert_info.get('source')
    cert_loc = cert_info.get('path', '')
    if cert_source == 'fetched':
        _log.info('FPS certificate fetched and cached at {}', cert_loc)
    elif cert_source == 'cache':
        _log.info('FPS certificate loaded from cache: {}', cert_loc)
    elif cert_source == 'explicit':
        _log.info('FPS certificate loaded from --cert: {}', cert_loc)


def _extract_track_title(doc: dict | None) -> str:
    if not isinstance(doc, dict):
        return ''
    items = doc.get('songList')
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else doc
    raw_meta = item.get('metadata')
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    for container in (meta, item, doc):
        for key in ('itemName', 'songName', 'name', 'title'):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ''


class _LoggingHttpProxy:
    """Thin wrapper around Runtime.http for request-level DEBUG logging without modifying net.py."""

    def __init__(self, inner) -> None:
        self._inner = inner

    def request(self, method: str, url: str, *, headers: dict | None = None,
                body: bytes | None = None, **kwargs):
        method_upper = str(method).upper()
        t0 = time.monotonic()
        try:
            response = self._inner.request(method, url, headers=headers, body=body, **kwargs)
        except Exception as exc:
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            _http_log.debug(
                'HTTP {} {} -> error ({}) in {:.0f}ms',
                method_upper,
                sanitize_url(str(url)),
                type(exc).__name__,
                elapsed_ms,
            )
            raise
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        status = getattr(response, 'status', None)
        resp_body = getattr(response, 'body', b'') or b''
        _http_log.debug(
            'HTTP {} {} -> {} ({} B, {:.0f}ms)',
            method_upper,
            sanitize_url(str(url)),
            status,
            len(resp_body),
            elapsed_ms,
        )
        return response

    def get(self, url: str, **kwargs):
        return self.request('GET', url, **kwargs)

    def post(self, url: str, body: bytes, **kwargs):
        return self.request('POST', url, body=body, **kwargs)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

class _ClockLike(Protocol):
    def now(self) -> float: ...


@dataclass(frozen=True)
class MediaOutputs:
    """Independent destinations for song lyrics and artwork."""

    embed_lyrics: bool = True
    lyrics_sidecar: bool = True
    embed_artwork: bool = True
    artwork_sidecar: bool = True

    def enabled(self, *, lyrics: bool, artwork: bool, sidecars: bool) -> MediaOutputs:
        """Apply the existing run-wide switches before fetching any media."""
        return MediaOutputs(
            embed_lyrics=lyrics and self.embed_lyrics,
            lyrics_sidecar=lyrics and sidecars and self.lyrics_sidecar,
            embed_artwork=artwork and self.embed_artwork,
            artwork_sidecar=artwork and sidecars and self.artwork_sidecar,
        )

    @property
    def needs_artwork(self) -> bool:
        """Return whether either destination requires cover data."""
        return self.embed_artwork or self.artwork_sidecar

    @property
    def needs_lyrics(self) -> bool:
        """Return whether either destination requires lyrics data."""
        return self.embed_lyrics or self.lyrics_sidecar


def _media_outputs(ctx: dict) -> MediaOutputs:
    """Older callers only supplied save_sidecars. Apply it to both files."""
    if 'media_outputs' in ctx:
        return ctx['media_outputs']
    sidecars = bool(ctx.get('save_sidecars', False))
    return MediaOutputs(lyrics_sidecar=sidecars, artwork_sidecar=sidecars)


def _run_lock(ctx: dict, name: str):
    """Support direct helper calls with a minimal context as well as full runs."""
    if name not in ctx:
        return ctx.setdefault(name, threading.Lock())
    return ctx[name]


@dataclass
class _PrefetchedTrackStream:
    """Cached dispatch/variant selection from resolving shared directory stream tags."""

    quality: str
    candidate_index: int
    codec_tag: str
    quality_tag: str
    rank: tuple[int, ...]
    source: str
    doc: dict | None = None
    cdn_headers: dict[str, str] = field(default_factory=dict)
    classic_assets: tuple[Any, ...] = ()
    master_url: str = ''
    variant: Any = None
    variant_url: str = ''
    sbsync_packet: bytes | None = None


class _SkipExistingOutput(Exception):
    def __init__(self, path: Path):
        self.path = path


def _output_already_exists(path: Path) -> bool:
    return path.is_symlink() or (path.exists() and not path.is_dir())


@dataclass
class Runtime:
    """Stateful facade for provisioning devices, signing in, and downloading media."""

    state_dir: Path
    http: object
    clock: _ClockLike
    user_agent: str
    store_state_dir: Path | None = None
    backend_name: str = 'port'
    _backend: object = field(default=None, repr=False, compare=False)
    classic_seed_ctx: Any = field(default=None, repr=False, compare=False)

    @classmethod
    def create(cls, state_dir, http=None, clock=None, user_agent=None, proxy=None,
               cafile=None, insecure=False, store_state=None,
               backend: str = 'port', timeout: float = 30.0,
               retries: int = DEFAULT_RETRIES) -> 'Runtime':
        """Construct a ``Runtime`` bound to ``state_dir`` with default HTTP and clock helpers."""
        path = Path(state_dir).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        if clock is None:
            clock = Clock()
        elif not hasattr(clock, 'now'):
            clock = _CallableClock(clock)
        http = http or HttpClient(
            clock, timeout=timeout, proxy=proxy, cafile=cafile,
            insecure=insecure, retries=retries,
        )
        store_path = Path(store_state).expanduser() if store_state is not None else None
        from . import classic, classic_seed

        # Build an instance-scoped Classic seed context without mutating global
        # state so multiple Runtime instances remain isolated under concurrency.
        material_dirs: list[Path] = []
        if store_path is not None:
            material_dirs.append(store_path)
        if path not in material_dirs:
            material_dirs.append(path)

        def _first_file(name: str) -> Path | None:
            for directory in material_dirs:
                candidate = directory / name
                if candidate.is_file():
                    return candidate
            return None

        fallback_seed: bytes | None = None
        seed_path = _first_file('media_d80.bin')
        if seed_path is not None:
            try:
                fallback_seed = classic.read_media_d80_file(seed_path)
            except (OSError, ValueError) as exc:
                _log.warning('classic: ignoring invalid media_d80.bin: {}', exc)
        if fallback_seed is None:
            try:
                fallback_seed, _ = classic.read_media_d80_env()
            except (OSError, ValueError) as exc:
                _log.warning('classic: ignoring invalid HIRO_MEDIA_D80 env override: {}', exc)
        account_material: tuple[bytes, str, bytes] | None = None
        for material_dir in material_dirs:
            sids_path = material_dir / 'IC-Info.sids'
            device_path = material_dir / 'device.json'
            if not (sids_path.is_file() and device_path.is_file()):
                continue
            try:
                profile = load_profile(device_path)
                account_material = classic_seed.validate_account_material(
                    sids_path.read_bytes(), profile.android_id, profile.state.profile_data,
                )
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
                _log.warning('classic: ignoring account seed inputs: {}', exc)
            break
        classic_seed_ctx = classic_seed.ClassicSeedContext(
            account_material=account_material,
            fallback_seed=fallback_seed,
        )
        from .backends.port import DEFAULT_AGENT
        return cls(state_dir=path, http=http, clock=clock,
                   user_agent=user_agent or DEFAULT_AGENT, store_state_dir=store_path,
                   backend_name=backend, classic_seed_ctx=classic_seed_ctx)

    # ---- backend ----
    def backend(self):
        """Return the cached auth backend for ``self.store_state_dir``."""
        if self._backend is None:
            options = self._backend_hooks()
            storefront = self._account_storefront_hint()
            if storefront:
                options['storefront'] = storefront
            self._backend = get_backend(
                self.backend_name,
                http=self._http_callable(),
                clock=self.clock.now,
                user_agent=self.user_agent,
                store_state=self.store_state_dir,
                **options,
            )
        return self._backend

    def backend_for(self, store_state):
        """Return the auth backend configured for ``store_state``, reusing ``backend()`` when unchanged."""
        # A different store state directory needs its own backend instance.
        path = Path(store_state).expanduser() if store_state is not None else self.store_state_dir
        if path is None or path == self.store_state_dir:
            return self.backend()
        options = self._backend_hooks()
        storefront = self._account_storefront_hint()
        if storefront:
            options['storefront'] = storefront
        return get_backend(
            self.backend_name,
            http=self._http_callable(),
            clock=self.clock.now,
            user_agent=self.user_agent,
            store_state=path,
            **options,
        )

    def _backend_hooks(self) -> dict:
        # Lets tests and integrations substitute the SAP opener and the store
        # client without reaching into the backend.
        return {
            'sap_opener': lambda client, platform='android': self.open_sap(client, platform),
            'client_factory': lambda profile, sap=None: self.store_client(profile, sap),
        }

    def _account_storefront_hint(self) -> str | None:
        """Return the account persisted storefront, or None when no session exists."""
        try:
            session = self.store_session()
        except Exception:  # noqa: BLE001 - a missing/unreadable session only drops the hint
            return None
        storefront = getattr(session, 'storefront', '') or ''
        return str(storefront) if storefront else None

    def _reconcile_device_storefront(self, store_dir: Path, storefront: str | None) -> bool:
        """Rewrite device.json storefront (and legacy dt!=66 Android UA) when they disagree."""
        target = Path(store_dir).expanduser() / 'device.json'
        try:
            data = json.loads(target.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        changed = False
        if storefront and data.get('storefront') != storefront:
            data['storefront'] = storefront
            changed = True
            _log.info('login: aligned device.json storefront with account (storefront={})', storefront)
        raw_ua = data.get('user_agent')
        platform_name = data.get('platform_name', 'store')
        if isinstance(raw_ua, str) and raw_ua and platform_name in ('', 'store', 'android'):
            fixed_ua = normalize_android_user_agent(raw_ua)
            if fixed_ua != raw_ua:
                data['user_agent'] = fixed_ua
                changed = True
                _log.info('login: normalized legacy device.json Android User-Agent to dt:66')
        if not changed:
            return False
        target.write_text(json.dumps(data, indent=2), encoding='utf-8')
        return True

    # ---- persistence ----
    def _path(self, name: str) -> Path:
        return self.state_dir / name

    def save_json(self, name: str, data: dict) -> Path:
        """Serialize ``data`` as indented JSON into ``state_dir / name`` and return the path."""
        target = self._path(name)
        target.write_text(json.dumps(data, indent=2), encoding='utf-8')
        return target

    def device(self) -> DeviceProfile | None:
        """Load ``device.json`` as a ``DeviceProfile``, or return ``None`` if not provisioned."""
        target = self._path('device.json')
        if not target.exists():
            return None
        return load_profile(target)

    def provision_device(self, username: str, start_url: str | None = None,
                         start_headers: dict | None = None,
                         storefront: str | None = None) -> DeviceProfile:
        """Provision a new device profile in state_dir and return the loaded DeviceProfile."""
        _log.info('device: provisioning new profile (state={}, backend={})', self.state_dir, self.backend_name)
        self.backend().provision(self.state_dir, device='mac', username=username,
                                 start_url=start_url, start_headers=start_headers,
                                 storefront=storefront)
        profile = self.device()
        if profile is None:
            raise ConfigError('provisioning produced no device.json')
        _log.info('device: profile ready (storefront={}, state={})', profile.storefront, self.state_dir)
        return profile

    def import_device(self, directory, name: str = 'adi.pb', *,
                      storefront: str = '143441-1,29') -> DeviceProfile:
        """Import an existing device state directory into ``state_dir`` and return its profile."""
        from .device_admin import DEVICE_FILE, detect_directory_layout, import_device_dir

        src = Path(directory).expanduser()
        if src.is_dir() and (src / DEVICE_FILE).is_file() and detect_directory_layout(src) != 'reference':
            import_device_dir(src, self.state_dir, adi_name=name, storefront=storefront, overwrite=True)
            profile = self.device()
            if profile is None:
                raise ConfigError('import produced no device.json')
            return profile
        # A directory written by the reference client: identity.json holds the
        # GUID and the random hardware hash, adi.pb is the bound state file.
        try:
            profile, identity = import_state_directory(directory, name, storefront)
        except OSError as error:
            raise ConfigError('cannot read state directory: ' + str(error)) from error
        except ValueError as error:
            raise ConfigError('state directory rejected: ' + str(error)) from error
        self.save_json('device.json', profile.to_dict())
        self.save_json('store-identity.json', {
            'guid': identity.guid,
            'device_id': identity.device_id,
            'hardware_hash': identity.hardware_hash.hex(),
        })
        return profile

    def store_profile(self, store_state=None) -> DeviceProfile | None:
        """Load the optional store-leg ``DeviceProfile`` from ``store_state`` or ``store_state_dir``."""
        # Second state directory, used by the store leg only.
        store_dir = Path(store_state).expanduser() if store_state is not None else self.store_state_dir
        if store_dir is None:
            return None
        target = store_dir / 'device.json'
        if not target.exists():
            raise ConfigError(
                'Store state directory is missing device.json: '
                + str(target)
                + '. Next: provision a store profile with `hiro device new` or pass --store-state <dir>.'
            )
        return require_store_profile(target)

    def _require_store_profile(self, store_state=None):
        # The native backend owns the device proofs: its store session carries
        # the machine id, so no separate store profile is needed.
        if not self._backend_requires_store_profile(store_state):
            return self._session_profile()
        profile = self.store_profile(store_state=store_state)
        if profile is None:
            raise ConfigError(
                'Missing dedicated store profile: reusing the primary device profile is not allowed. Next: provision a store profile with `hiro device new` or pass --store-state <dir>.'
            )
        return profile

    def _backend_requires_store_profile(self, store_state=None) -> bool:
        try:
            backend = self.backend_for(store_state)
        except Exception:  # noqa: BLE001 - an unavailable backend states no rule
            return True
        return bool(getattr(backend, 'store_profile_required', True))

    def _firstboot_login_allowed(self, store_state=None) -> bool:
        """Return True when login may bootstrap a store ADI in an empty store dir."""
        if self.backend_name != 'port':
            return False
        directory = Path(store_state).expanduser() if store_state is not None else self.store_state_dir
        if directory is None:
            return False
        return not (Path(directory) / 'device.json').exists()

    def _session_profile(self) -> SessionProfile:
        session = self.store_session()
        if not session.guid and not session.machine_id:
            raise ConfigError('Store session is missing. Next: run `hiro login` to sign in first.')
        return SessionProfile(guid=session.guid,
                              machine_id=str(session.machine_id or ''),
                              storefront=session.storefront,
                              user_agent=session.user_agent or self.user_agent)

    # ---- sap + store ----
    def _http_callable(self):
        proxy = _LoggingHttpProxy(self.http)
        def call(url, body, headers, method='POST', **kwargs):
            return proxy.request(method, url, headers=headers, body=body or None, **kwargs)
        return call

    def store_client(self, profile: DeviceProfile, sap):
        """Build a ``StoreClient`` for ``profile`` and ``sap``."""
        return make_store_client(self._http_callable(), profile, sap=sap,
                                 clock=self.clock.now, user_agent=self.user_agent)

    def open_sap(self, client, platform: str = 'android'):
        """Open a SAP session for ``client`` on ``platform``."""
        return open_sap_via_port(self._http_callable(), client, platform)

    def login(self, email: str, password: str, two_factor=None, *,
              store_state=None,
              session_out: Path | str | None = None) -> dict:
        """Sign in directly to the store, persist the run session, and return a summary dict."""
        # Fail fast on a wrong store profile, but let a genuinely fresh store
        # directory (no device.json yet) bootstrap its ADI during this login.
        if self._backend_requires_store_profile(store_state):
            if not self._firstboot_login_allowed(store_state):
                self._require_store_profile(store_state=store_state)
        backend = self.backend_for(store_state)
        _log.info(
            'login: starting direct sign-in (backend={})',
            self.backend_name,
        )
        store_out = self._path('store.json')
        _log.info('login: signing in to store (mode=direct)')
        session = backend.store_login(
            state_dir=self.state_dir,
            out=store_out,
            email=email,
            password=password,
            two_factor=two_factor,
        )
        session_file = (
            Path(session_out).expanduser()
            if session_out is not None
            else session_path_for(store_out)
        )
        raw_session = getattr(session, 'raw', None)
        session_source = raw_session if isinstance(raw_session, dict) and raw_session else session
        if session_out is not None:
            write_run_session(
                session_file,
                session_source,
                storefront=session.storefront,
                user_agent=session.user_agent,
            )
        elif not session_file.exists() and session.dsid and session.password_token:
            write_run_session(
                session_file,
                session_source,
                storefront=session.storefront,
                user_agent=session.user_agent,
            )
        store_dir = (
            Path(store_state).expanduser()
            if store_state is not None
            else (self.store_state_dir or self.state_dir)
        )
        self._reconcile_device_storefront(store_dir, session.storefront)
        _log.info(
            'login: session saved to {} (storefront={}, dsid={})',
            session_file,
            session.storefront,
            mask_dsid(session.dsid) or 'n/a',
        )
        return {'adsid': '',
                'dsid': session.dsid,
                'storefront': session.storefront,
                'session': str(session_file)}

    def store_session(self):
        """Load the persisted store session from ``state_dir / store.json``."""
        return load_store_session(self._path('store.json'))

    # ---- chain ----
    def _prepare_run_context(self, *, store_state=None, source: str = 'subplayback',
                             session_path=None, cert_path=None,
                             relogin: bool = False, email: str | None = None,
                             password_file=None, password_provider=None,
                             two_factor=None,
                             skip_precheck: bool = False,
                             lease: bool = False) -> dict:
        normalized_source = _normalize_run_source(source)
        store_profile = self._require_store_profile(store_state=store_state)
        control_requests: list[dict] = []
        stats = {'media_request_count': 0}
        trace_lock = threading.Lock()
        base_http = self._http_callable()
        clock = getattr(self, 'clock', None)
        track_clock = clock is not None and hasattr(clock, 'offset')
        auth_clock_offset = [float(getattr(clock, 'offset', 0.0))] if track_clock else []

        def traced_http(req_url, body, headers, method='POST'):
            try:
                response = base_http(req_url, body, headers, method)
            except Exception:
                if track_clock:
                    with trace_lock:
                        clock.offset = auth_clock_offset[0]
                raise
            parsed = urlparse(str(req_url))
            req_headers = headers or {}
            has_range = any(k.lower() == 'range' for k in req_headers)
            is_media = has_range or parsed.path.lower().endswith(('.m4s', '.mp4', '.m4a', '.ts'))
            with trace_lock:
                if track_clock:
                    if _is_clock_authoritative_response(req_url, response):
                        resp_headers = getattr(response, 'headers', None)
                        if isinstance(resp_headers, dict) and hasattr(clock, 'update_from_headers'):
                            clock.update_from_headers(resp_headers)
                        auth_clock_offset[0] = float(clock.offset)
                    else:
                        clock.offset = auth_clock_offset[0]
                if is_media:
                    stats['media_request_count'] += 1
                else:
                    control_requests.append({
                        'method': str(method).upper(),
                        'host': parsed.hostname or '',
                        'path': parsed.path or '/',
                        'status': getattr(response, 'status', None),
                    })
            return response

        client = self.store_client(store_profile, sap=None)
        if hasattr(client, 'http') and callable(getattr(client, 'http', None)):
            client.http = traced_http

        if normalized_source == 'enhanced-hls':
            sap = self.open_sap(client)
            client.sap = sap

        ctx = {
            'normalized_source': normalized_source,
            'store_profile': store_profile,
            'store_state': store_state,
            'session_path': session_path,
            'control_requests': control_requests,
            'stats': stats,
            'traced_http': traced_http,
            'client': client,
            'session': None,
            'cert_path': cert_path,
            'certificate': None,
            'cert_info': None,
            'developer_token': None,
            'api_token': None,
            'artwork_cache': {},
            'meta_cache': {},
            'meta_inflight': {},
            'meta_lock': threading.Lock(),
            'lyrics_init_lock': threading.Lock(),
            'cover_write_lock': threading.Lock(),
            'relogin_lock': threading.Lock(),
            'quality_priority': (),
            'save_playlist': False,
            'muxer': 'none',
            'progressive': True,
            'resume': True,
            'fsync': True,
            'media_user_token': None,
            'media_user_token_source': None,
            'amp_token_attempted': False,
            'amp_token_error': None,
            'session_file_path': None,
            'relogin_options': {
                'enabled': bool(relogin),
                'email': email,
                'password_file': password_file,
                'password_provider': password_provider,
                'two_factor': two_factor,
            },
            'relogin_attempted': False,
            'relogged_in': False,
            'skip_precheck': bool(skip_precheck),
            'precheck': None,
            'lease_enabled': bool(lease),
            'lease_state': None,
            'lease_summary': None,
            'lease_renew_buffer': DEFAULT_LEASE_RENEW_BUFFER_SECONDS,
        }

        try:
            session = (
                load_store_session(Path(session_path).expanduser())
                if session_path is not None
                else self.store_session()
            )
        except ConfigError as exc:
            if not relogin:
                raise
            self._handle_session_expired(
                ctx,
                {'expired': True, 'reason': 'missing or incomplete session'},
                source_error=exc,
            )
            session = ctx['session']

        if not session.guid and getattr(store_profile, 'guid', None):
            session.guid = store_profile.guid
        ctx['session'] = session
        candidate_session_file = (
            Path(session_path).expanduser()
            if session_path is not None
            else session_path_for(self._path('store.json'))
        )
        if candidate_session_file.is_file():
            ctx['session_file_path'] = candidate_session_file
            cached_amp = read_session_amp_tokens(candidate_session_file)
            if cached_amp.get('media_user_token'):
                ctx['media_user_token'] = cached_amp['media_user_token']
                ctx['media_user_token_source'] = 'cache'
                if is_api_token_fresh(
                    cached_amp.get('api_token'),
                    cached_amp.get('api_token_expires_at'),
                    now=self.clock.now(),
                ):
                    ctx['api_token'] = cached_amp['api_token']
                    ctx['developer_token'] = cached_amp['api_token']

        self._fps_cert_logged = False
        return ctx

    def _run_subscription_precheck(self, ctx: dict) -> dict:
        cached = ctx.get('precheck')
        if isinstance(cached, dict):
            return cached
        if ctx.get('skip_precheck'):
            summary = {'skipped': True, 'ok': True, 'state': 'skipped', 'source': 'none', 'requests': 0}
            ctx['precheck'] = summary
            _log.info('precheck: skipped (--skip-precheck)')
            return summary
        while True:
            result = precheck_subscription(ctx['client'], ctx['session'], now=self.clock.now())
            if result.get('session_expired'):
                failure_info = result.get('failure_info') or {'expired': True, 'reason': result.get('reason') or 'session expired'}
                if self._handle_session_expired(ctx, failure_info):
                    continue
            if not result.get('ok', True):
                state = result.get('state')
                if state in ('authorization_refused', 'service_error'):
                    # Playback/region authorization is content-specific: keep the batch
                    # alive so each track surfaces a clear per-track error, never cache
                    # the failure on the context, and never trigger a relogin.
                    _log.warning(
                        'precheck: {} (source={}, status={}); continuing per-track',
                        state,
                        result.get('source'),
                        result.get('raw_status'),
                    )
                    return {
                        'skipped': False,
                        'ok': False,
                        'state': state,
                        'source': result.get('source'),
                        'raw_status': result.get('raw_status'),
                        'expires_at': result.get('expires_at'),
                        'requests': int(result.get('requests') or 0),
                    }
                message = format_subscription_error(result)
                _log.error('{}', message)
                raise ConfigError(
                    message,
                    code=f"subscription_{state or 'invalid'}",
                    subscription_state=state,
                    source=result.get('source'),
                )
            summary = {
                'skipped': False,
                'ok': True,
                'state': result.get('state'),
                'source': result.get('source'),
                'raw_status': result.get('raw_status'),
                'expires_at': result.get('expires_at'),
                'requests': int(result.get('requests') or 0),
            }
            ctx['precheck'] = summary
            if summary['state'] in ('active', 'account_ok'):
                _log.info('precheck: ok (state={}, source={})', summary['state'], summary['source'])
            else:
                _log.debug('precheck: {} (source={})', summary['state'], summary['source'])
            return summary

    def _start_lease(self, ctx: dict) -> LeaseState | None:
        """Start a subscription playback lease when enabled for a subplayback run."""
        if not ctx.get('lease_enabled'):
            return None
        if ctx.get('normalized_source') != 'subplayback':
            _log.warning('lease: skipped (requires source=subplayback, got {})', ctx.get('normalized_source'))
            ctx['lease_summary'] = {
                'enabled': True,
                'skipped': True,
                'active': False,
                'reason': 'lease requires subplayback source',
            }
            return None
        while True:
            try:
                state = lease_start(
                    ctx['client'],
                    ctx['session'],
                    ctx['store_profile'],
                    now=self.clock.now(),
                )
            except (PlaylistError, FpsError) as exc:
                failure_info = classify_session_failure(error=exc)
                if failure_info is not None:
                    if self._handle_session_expired(ctx, failure_info, source_error=exc):
                        continue
                raise
            ctx['lease_state'] = state
            ctx['lease_summary'] = state.to_summary()
            _log.info(
                'lease: started (duration={}s, offline_slot={})',
                state.duration_seconds,
                state.offline_slot_available,
            )
            return state

    def _renew_lease_if_needed(self, ctx: dict, *, adam_id: str | int | None = None) -> LeaseState | None:
        """Renew an active subscription lease when approaching expiration."""
        state = ctx.get('lease_state')
        if not isinstance(state, LeaseState) or not state.active:
            return state
        buf = ctx.get('lease_renew_buffer', DEFAULT_LEASE_RENEW_BUFFER_SECONDS)
        if not state.needs_renew(self.clock.now(), buffer_seconds=buf):
            return state
        while True:
            try:
                state = lease_renew(
                    ctx['client'],
                    ctx['session'],
                    ctx['store_profile'],
                    state,
                    adam_id=adam_id,
                    now=self.clock.now(),
                )
            except (PlaylistError, FpsError) as exc:
                failure_info = classify_session_failure(error=exc)
                if failure_info is not None:
                    if self._handle_session_expired(ctx, failure_info, source_error=exc):
                        continue
                raise
            ctx['lease_state'] = state
            ctx['lease_summary'] = state.to_summary()
            _log.info(
                'lease: renewed (#{}, duration={}s)',
                state.renew_count,
                state.duration_seconds,
            )
            return state

    def _stop_lease(self, ctx: dict) -> dict | None:
        """Stop and clear any tracked subscription lease state on exit."""
        state = ctx.get('lease_state')
        if isinstance(state, LeaseState):
            lease_stop(state, now=self.clock.now())
            summary = state.to_summary()
            ctx['lease_summary'] = summary
            _log.info(
                'lease: stopped (mode={}, renews={})',
                state.stop_mode,
                state.renew_count,
            )
            return summary
        return ctx.get('lease_summary')

    def _handle_session_expired(
        self,
        ctx: dict,
        failure_info: dict,
        *,
        source_error: Exception | None = None,
        failed_session: Any = None,
    ) -> bool:
        with _run_lock(ctx, 'relogin_lock'):
            if failed_session is not None and ctx.get('session') is not failed_session:
                _log.info('relogin: reusing refreshed session; retrying playback request')
                return True
            opts = ctx.get('relogin_options') or {}
            relogin_enabled = bool(opts.get('enabled'))
            readiness = inspect_relogin_readiness(
                state=self.state_dir,
                store_state=ctx.get('store_state'),
                session_path=ctx.get('session_path'),
                email=opts.get('email'),
                password_file=opts.get('password_file'),
                has_password_provider=callable(opts.get('password_provider')),
            )
            err_cls = type(source_error) if isinstance(source_error, (PlaylistError, FpsError)) else PlaylistError
            if not relogin_enabled:
                guidance = format_session_expired_guidance(
                    failure_info, readiness, relogin_requested=False,
                )
                _log.error('{}', guidance)
                detail = dict(getattr(source_error, 'detail', None) or {})
                detail['session_expired'] = True
                raise err_cls(guidance, **detail) from source_error

            if ctx.get('relogin_attempted'):
                reason = str(failure_info.get('reason') or 'session expired')
                msg = (
                    f'Session was still rejected by the server after automatic relogin ({reason}). '
                    f'Next: verify your account/device state and run `{readiness["command"]}` manually.'
                )
                _log.error('{}', msg)
                raise err_cls(msg, session_expired=True, relogin_exhausted=True) from source_error

            if not readiness.get('can_auto_relogin'):
                guidance = format_session_expired_guidance(
                    failure_info, readiness, relogin_requested=True,
                )
                _log.error('{}', guidance)
                raise ConfigError(
                    guidance,
                    session_expired=True,
                    missing=readiness.get('missing', []),
                ) from source_error

            _log.warning(
                'session expired ({}); attempting automatic relogin',
                failure_info.get('reason') or 'expired',
            )
            provider = opts.get('password_provider')
            pw_file = opts.get('password_file')
            password = ''
            try:
                if callable(provider):
                    password = str(provider()).strip()
                elif pw_file is not None:
                    password = Path(pw_file).expanduser().read_text(encoding='utf-8').strip()
                if not password:
                    raise ConfigError(
                        'Password for automatic relogin is empty. Next: check --password-file or enter the password interactively.',
                        session_expired=True,
                    )
                target_session = (
                    Path(ctx['session_path']).expanduser()
                    if ctx.get('session_path') is not None
                    else session_path_for(self._path('store.json'))
                )
                ctx['relogin_attempted'] = True
                self.login(
                    str(opts['email']).strip(),
                    password,
                    two_factor=opts.get('two_factor'),
                    store_state=ctx.get('store_state'),
                    session_out=target_session,
                )
            finally:
                password = ''

            new_session = (
                load_store_session(Path(ctx['session_path']).expanduser())
                if ctx.get('session_path') is not None
                else self.store_session()
            )
            store_profile = ctx['store_profile']
            if not new_session.guid and getattr(store_profile, 'guid', None):
                new_session.guid = store_profile.guid
            ctx['session'] = new_session
            with _run_lock(ctx, 'lyrics_init_lock'):
                ctx['developer_token'] = None
                ctx['api_token'] = None
                ctx['media_user_token'] = None
                ctx['media_user_token_source'] = None
                ctx['amp_token_attempted'] = False
                ctx['amp_token_error'] = None
            if target_session.is_file():
                ctx['session_file_path'] = target_session
            ctx['relogged_in'] = True
            _log.info('relogin: session refreshed; retrying playback request')
            return True

    def _ensure_run_certificate(self, ctx: dict) -> tuple[bytes, dict]:
        if ctx['certificate'] is None:
            certificate, cert_info = _resolve_fps_certificate(
                self, cert_path=ctx['cert_path'], http=ctx['traced_http'],
            )
            _log_fps_cert(cert_info)
            self._fps_cert_logged = True
            ctx['certificate'] = certificate
            ctx['cert_info'] = cert_info
        return ctx['certificate'], ctx['cert_info']

    def prefetch_song_metadata(self, ctx: dict, entries) -> int:
        """Pre-resolve metadata for queued ``(link, adam_id)`` pairs with in-flight de-duplication."""
        warmed = 0
        for link, adam_id in entries:
            if not adam_id:
                continue
            try:
                self._resolve_song_meta(ctx, link, adam_id)
                warmed += 1
            except Exception as exc:  # noqa: BLE001 - prefetch is best-effort
                _log.debug('metadata prefetch skipped (id={}): {}', adam_id, exc)
        return warmed

    def _resolve_catalog(self, ctx: dict, link: StoreLink):
        session = ctx['session']
        storefront = link.storefront or storefront_country_code(getattr(session, 'storefront', None))
        if link.storefront:
            _language, _language_warning = resolve_storefront_language(link.storefront)
            if _language_warning:
                _log.warning('storefront: {}', _language_warning)
        clock = getattr(self, 'clock', None)
        saved_offset = getattr(clock, 'offset', None)

        def _get_dev_token() -> str:
            return scrape_developer_token(cast(HttpClient, _LoggingHttpProxy(self.http)))

        try:
            collection, token = resolve_catalog_tracks(
                ctx['traced_http'],
                link.kind,
                link.resource_id,
                storefront,
                developer_token=ctx.get('developer_token'),
                get_developer_token=_get_dev_token,
            )
            if token:
                ctx['developer_token'] = token
            return collection
        finally:
            if clock is not None and saved_offset is not None and hasattr(clock, 'offset'):
                clock.offset = saved_offset

    def _prefetch_track_stream(
        self,
        ctx: dict,
        *,
        link: StoreLink,
        adam_id: str,
        quality: str,
        quality_priority,
        video_quality: str = 'best',
    ) -> _PrefetchedTrackStream:
        """Resolve a track's stream variant without downloading segments, for reuse later."""
        candidates = _quality_candidates(quality, quality_priority)
        normalized_source = ctx['normalized_source']
        store_profile = ctx['store_profile']
        traced_http = ctx['traced_http']
        client = ctx['client']

        def _select_from_master(master_url: str, headers: dict[str, str]):
            response = traced_http(master_url, b'', dict(headers), 'GET')
            if response.status != 200:
                raise PlaylistError('master playlist HTTP %d' % response.status)
            master = playlist_mod.parse_master(response.text())
            chosen_variant = None
            chosen_quality = candidates[0]
            chosen_index = 0
            last_err: PlaylistError | None = None
            for cand_idx, cand_q in enumerate(candidates):
                try:
                    cand_variant = master.by_quality(cand_q)
                except PlaylistError as exc:
                    last_err = exc
                    continue
                if cand_variant is not None:
                    chosen_variant = cand_variant
                    chosen_quality = cand_q
                    chosen_index = cand_idx
                    break
            if chosen_variant is None:
                if last_err is not None:
                    raise last_err
                raise PlaylistError('no variant matches the requested quality', quality=candidates[-1])
            return chosen_quality, chosen_index, chosen_variant, urljoin(master_url, chosen_variant.uri)

        amd_retried = False
        is_music_video = link.kind in ('music-video', 'music-videos')
        effective_source = 'enhanced-hls' if is_music_video else normalized_source
        while True:
            session = ctx['session']
            if effective_source == 'subplayback':
                cdn_headers = {'User-Agent': session.user_agent or self.user_agent}
                cookies_list = getattr(getattr(session, 'cookies', None), 'cookies', ()) or ()
                cookie_hdr = '; '.join(f'{c.name}={c.value}' for c in cookies_list)
                if cookie_hdr:
                    cdn_headers['Cookie'] = cookie_hdr
                seed_ctx = self.classic_seed_ctx
                need_subkeybag = (
                    seed_ctx is not None
                    and not seed_ctx.has_account_material
                    and seed_ctx.fallback_seed is None
                )
                bootstrap_keybag = need_subkeybag and is_music_video
                try:
                    doc, sbsync_packet = self._call_dispatch(
                        client, session, store_profile, adam_id,
                        bootstrap=bootstrap_keybag,
                    )
                    if not amd_retried and is_amd_clock_retryable(doc):
                        amd_retried = True
                        _log.warning(
                            'dispatch: AMD-Action refusal ({}) for id={}; retrying once with synced clock',
                            doc.get('customerMessage') or 'AMD-Action',
                            adam_id,
                        )
                        doc, sbsync_packet = self._call_dispatch(
                            client, session, store_profile, adam_id,
                            bootstrap=bootstrap_keybag,
                        )
                except (PlaylistError, FpsError) as exc:
                    failure_info = classify_session_failure(error=exc)
                    if failure_info is not None:
                        if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                            continue
                    raise
                hls_url = dispatch_hls_playlist_url(doc)
                classic_assets = dispatch_classic_assets(doc)
                if classic_assets and (is_music_video or not hls_url):
                    from .classic import select_classic_asset
                    prefer_video = is_music_video or any(a.is_video for a in classic_assets)
                    asset = select_classic_asset(classic_assets, video_quality=video_quality, prefer_video=prefer_video)
                    codec_tag, quality_tag = stream_template_tags(classic_asset=asset)
                    rank = stream_template_rank(classic_asset=asset, candidate_index=0)
                    return _PrefetchedTrackStream(
                        quality=candidates[0],
                        candidate_index=0,
                        codec_tag=codec_tag,
                        quality_tag=quality_tag,
                        rank=rank,
                        source=normalized_source,
                        doc=doc,
                        cdn_headers=cdn_headers,
                        classic_assets=tuple(classic_assets),
                        sbsync_packet=sbsync_packet,
                    )
                try:
                    master_url = dispatch_playlist_url(doc)
                except PlaylistError as error:
                    failure_info = classify_session_failure(doc=doc)
                    if failure_info is not None:
                        if self._handle_session_expired(ctx, failure_info, source_error=error, failed_session=session):
                            continue
                    default_msg = str(error.args[0]) if error.args else 'subPlaybackDispatch returned no playlist URL'
                    msg, detail = format_dispatch_failure(doc, default_message=default_msg)
                    if msg != default_msg or detail:
                        merged_detail = {**error.detail, **detail}
                        raise PlaylistError(msg, **merged_detail) from error
                    raise
                chosen_quality, chosen_index, variant, variant_url = _select_from_master(master_url, cdn_headers)
                codec_tag, quality_tag = stream_template_tags(variant)
                rank = stream_template_rank(variant, candidate_index=chosen_index)
                return _PrefetchedTrackStream(
                    quality=chosen_quality,
                    candidate_index=chosen_index,
                    codec_tag=codec_tag,
                    quality_tag=quality_tag,
                    rank=rank,
                    source=normalized_source,
                    doc=doc,
                    cdn_headers=cdn_headers,
                    master_url=master_url,
                    variant=variant,
                    variant_url=variant_url,
                )

            try:
                clock = getattr(self, 'clock', None)
                saved_offset = getattr(clock, 'offset', None)
                try:
                    developer_token = ctx.get('developer_token') or request_developer_token(
                        client, session, _LoggingHttpProxy(self.http),
                    )
                finally:
                    if clock is not None and saved_offset is not None and hasattr(clock, 'offset'):
                        clock.offset = saved_offset
                ctx['developer_token'] = developer_token
                media_token = request_media_user_token(client, session, developer_token, self.clock.now())
                ctx['media_user_token'] = media_token
                master_url = request_master_playlist(
                    traced_http, developer_token, media_token, adam_id, self.user_agent,
                )
            except PlaylistError as exc:
                failure_info = classify_session_failure(error=exc)
                if failure_info is not None:
                    if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                        continue
                if is_music_video and normalized_source == 'subplayback':
                    _log.warning(
                        'video: enhanced-hls prefetch unavailable for id={} ({}); falling back to subplayback/classic',
                        adam_id, exc,
                    )
                    effective_source = 'subplayback'
                    continue
                raise
            except FpsError as exc:
                failure_info = classify_session_failure(error=exc)
                if failure_info is not None:
                    if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                        continue
                raise
            hls_headers = {'User-Agent': session.user_agent or self.user_agent, 'Accept': '*/*'}
            cookies = getattr(session, 'cookies', None)
            header_for = getattr(cookies, 'header_for', None)
            if callable(header_for):
                cookie_hdr = header_for(master_url)
                if cookie_hdr:
                    hls_headers['Cookie'] = cookie_hdr
            if is_music_video:
                response = traced_http(master_url, b'', hls_headers, 'GET')
                if response.status != 200:
                    raise PlaylistError('master playlist HTTP %d' % response.status)
                master = playlist_mod.parse_master(response.text())
                video_variant = master.select_video(video_quality)
                if video_variant is None:
                    if normalized_source == 'subplayback':
                        _log.warning(
                            'video: no HLS variant matches quality={} for id={}; falling back to subplayback/classic',
                            video_quality, adam_id,
                        )
                        effective_source = 'subplayback'
                        continue
                    raise PlaylistError('no video variant matches the requested quality', quality=video_quality)
                codec_tag, quality_tag = stream_template_tags(video_variant)
                rank = stream_template_rank(video_variant, candidate_index=0)
                return _PrefetchedTrackStream(
                    quality=candidates[0],
                    candidate_index=0,
                    codec_tag=codec_tag,
                    quality_tag=quality_tag,
                    rank=rank,
                    source=normalized_source,
                    cdn_headers=hls_headers,
                    master_url=master_url,
                    variant=video_variant,
                    variant_url=urljoin(master_url, video_variant.uri),
                )
            chosen_quality, chosen_index, variant, variant_url = _select_from_master(master_url, hls_headers)
            codec_tag, quality_tag = stream_template_tags(variant)
            rank = stream_template_rank(variant, candidate_index=chosen_index)
            return _PrefetchedTrackStream(
                quality=chosen_quality,
                candidate_index=chosen_index,
                codec_tag=codec_tag,
                quality_tag=quality_tag,
                rank=rank,
                source=normalized_source,
                master_url=master_url,
                variant=variant,
                variant_url=variant_url,
            )

    def _prefetch_dir_group_tags(
        self,
        ctx: dict,
        items: list[tuple[int, StoreLink, str, tuple[Any, ...] | None, bool]],
        *,
        quality: str,
        quality_priority,
        video_quality: str = 'best',
        song_concurrency: int = 4,
        lease: bool = False,
    ) -> tuple[dict[tuple[Any, ...], tuple[str, str]], dict[int, _PrefetchedTrackStream]]:
        """Resolve one shared ``(codec, quality)`` per multi-track folder group."""
        group_counts: dict[tuple[Any, ...], int] = {}
        for _pos, _link, _adam_id, group_key, needs_dir_stream in items:
            if needs_dir_stream and group_key is not None:
                group_counts[group_key] = group_counts.get(group_key, 0) + 1
        work = [
            (pos, track_link, adam_id, group_key)
            for pos, track_link, adam_id, group_key, needs_dir_stream in items
            if needs_dir_stream and group_key is not None and group_counts.get(group_key, 0) > 1
        ]
        if not work:
            return {}, {}

        def _probe(pos: int, track_link: StoreLink, adam_id: str, group_key: tuple[Any, ...]):
            if lease:
                self._renew_lease_if_needed(ctx)
            try:
                stream = self._prefetch_track_stream(
                    ctx,
                    link=track_link,
                    adam_id=adam_id,
                    quality=quality,
                    quality_priority=quality_priority,
                    video_quality=video_quality,
                )
            except Exception as exc:  # noqa: BLE001 - individual track errors surface in the main run
                _log.debug('prefetch: id={} skipped ({})', adam_id, exc)
                return pos, group_key, None
            return pos, group_key, stream

        probed: list[tuple[int, tuple[Any, ...], _PrefetchedTrackStream | None]] = []
        if lease or song_concurrency <= 1 or len(work) <= 1:
            for entry in work:
                probed.append(_probe(*entry))
        else:
            from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

            jobs = iter(work)
            ordered_results: list[tuple[int, tuple[Any, ...], _PrefetchedTrackStream | None] | None] = [None] * len(work)
            pending: dict[Future, int] = {}
            pool = ThreadPoolExecutor(max_workers=song_concurrency, thread_name_prefix='hiro-probe')
            try:
                idx_counter = 0
                while True:
                    while len(pending) < song_concurrency:
                        job = next(jobs, None)
                        if job is None:
                            break
                        pending[pool.submit(_probe, *job)] = idx_counter
                        idx_counter += 1
                    if not pending:
                        break
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        ordered_results[pending.pop(future)] = future.result()
            finally:
                pool.shutdown(wait=True, cancel_futures=True)
            probed = [item for item in ordered_results if item is not None]

        prefetched_by_pos: dict[int, _PrefetchedTrackStream] = {}
        candidates_by_group: dict[tuple[Any, ...], list[tuple[tuple[int, ...], str, str]]] = {}
        for pos, group_key, stream in probed:
            if stream is None:
                continue
            prefetched_by_pos[pos] = stream
            candidates_by_group.setdefault(group_key, []).append(
                (stream.rank, stream.codec_tag, stream.quality_tag)
            )
        dir_group_tags: dict[tuple[Any, ...], tuple[str, str]] = {}
        for group_key, group_candidates in candidates_by_group.items():
            chosen = select_collection_stream_tags(group_candidates)
            if chosen[0] or chosen[1]:
                dir_group_tags[group_key] = chosen
        return dir_group_tags, prefetched_by_pos

    def _execute_track_with_fallback(
        self,
        ctx: dict,
        *,
        quality: str,
        quality_priority,
        prefetched: _PrefetchedTrackStream | None = None,
        skip_existing: bool = False,
        **kwargs,
    ):
        """Execute a single track, falling back through the validated quality-priority chain."""
        overwrite = bool(kwargs.get('overwrite', False))
        if skip_existing and not overwrite:
            target = kwargs.get('target')
            if isinstance(target, (Path, str)) and _output_already_exists(Path(target)):
                _log.info('skip: output already exists ({})', target)
                return {'skipped': True, 'output': str(target), 'skip_reason': 'already_exists'}
            target_resolver = kwargs.get('target_resolver')
            if target_resolver is not None:
                def _resolve_and_skip_existing(
                    codec_tag, quality_tag, track=None, resolver=target_resolver,
                ):
                    resolved = Path(resolver(codec_tag, quality_tag, track))
                    if _output_already_exists(resolved):
                        raise _SkipExistingOutput(resolved)
                    return resolved

                kwargs['target_resolver'] = _resolve_and_skip_existing
        candidates = _quality_candidates(quality, quality_priority)
        start_index = 0
        if (
            prefetched is not None
            and prefetched.source == ctx.get('normalized_source')
            and 0 <= prefetched.candidate_index < len(candidates)
            and candidates[prefetched.candidate_index] == prefetched.quality
        ):
            start_index = prefetched.candidate_index
            if start_index > 0:
                _log.warning(
                    'quality {} unavailable; falling back to {}',
                    candidates[0],
                    candidates[start_index],
                )
        else:
            prefetched = None
        last_error: PlaylistError | None = None
        target_resolver = kwargs.get('target_resolver')
        if target_resolver is not None:
            resolved_targets: dict[tuple[str, str, str | None], Path] = {}

            def _resolve_target_once(codec_tag, quality_tag, track=None):
                key = (codec_tag, quality_tag, getattr(track, 'adam_id', None))
                if key not in resolved_targets:
                    resolved_targets[key] = Path(target_resolver(codec_tag, quality_tag, track))
                return resolved_targets[key]

            kwargs['target_resolver'] = _resolve_target_once
        for index in range(start_index, len(candidates)):
            candidate = candidates[index]
            result = None
            quality_unavailable = False
            for attempt in range(1, _TRACK_DOWNLOAD_ATTEMPTS + 1):
                attempt_kwargs = kwargs if attempt == 1 else {**kwargs, 'overwrite': True}
                try:
                    result = self._execute_single_track(
                        ctx,
                        quality=candidate,
                        prefetched=prefetched if index == start_index else None,
                        **attempt_kwargs,
                    )
                except _SkipExistingOutput as exc:
                    _log.info('skip: output already exists ({})', exc.path)
                    return {
                        'skipped': True,
                        'output': str(exc.path),
                        'skip_reason': 'already_exists',
                    }
                except PlaylistError as exc:
                    last_error = exc
                    if index + 1 < len(candidates) and 'quality' in getattr(exc, 'detail', {}):
                        _log.warning(
                            'quality {} unavailable ({}); falling back to {}',
                            candidate, exc, candidates[index + 1],
                        )
                        quality_unavailable = True
                        break
                    if attempt == _TRACK_DOWNLOAD_ATTEMPTS or isinstance(exc, (ConfigError, LinkError)):
                        raise
                    _log.warning(
                        'track download attempt {}/{} failed (id={}): {}; retrying',
                        attempt, _TRACK_DOWNLOAD_ATTEMPTS, kwargs.get('adam_id'), exc,
                    )
                    time.sleep(attempt)
                    continue
                except Exception as exc:
                    if attempt == _TRACK_DOWNLOAD_ATTEMPTS or isinstance(exc, (ConfigError, LinkError)):
                        raise
                    _log.warning(
                        'track download attempt {}/{} failed (id={}): {}; retrying',
                        attempt, _TRACK_DOWNLOAD_ATTEMPTS, kwargs.get('adam_id'), exc,
                    )
                    time.sleep(attempt)
                    continue
                break
            if quality_unavailable:
                continue
            if result is None:
                continue
            warning = lossless_mismatch_warning(
                candidate,
                ((result.get('verification') or {}).get('actual') or {}).get('codec'),
            )
            if warning:
                _log.warning('lossless: {}', warning)
            return result
        if last_error is not None:
            raise last_error
        raise ConfigError('no quality candidate available')

    def _resolve_song_meta(self, ctx: dict, link: StoreLink, adam_id: str) -> CatalogTrack | None:
        """Resolve song metadata once per (storefront, adam_id) with in-flight coalescing."""
        session = ctx['session']
        storefront = link.storefront or storefront_country_code(getattr(session, 'storefront', None))
        key = (storefront, str(adam_id))
        cache = ctx.setdefault('meta_cache', {})
        inflight = ctx.setdefault('meta_inflight', {})
        lock = ctx.setdefault('meta_lock', threading.Lock())
        owned = False
        with lock:
            if key in cache:
                return cache[key]
            event = inflight.get(key)
            if event is None:
                event = threading.Event()
                inflight[key] = event
                owned = True
        if not owned:
            event.wait()
            with lock:
                return cache.get(key)
        result: CatalogTrack | None = None
        try:
            result = self._resolve_song_meta_uncached(ctx, link, adam_id)
            return result
        finally:
            with lock:
                cache[key] = result
                inflight.pop(key, None)
            event.set()

    def _resolve_song_meta_uncached(self, ctx: dict, link: StoreLink, adam_id: str) -> CatalogTrack | None:
        session = ctx['session']
        storefront = link.storefront or storefront_country_code(getattr(session, 'storefront', None))
        clock = getattr(self, 'clock', None)
        saved_offset = getattr(clock, 'offset', None)

        def _get_dev_token() -> str:
            return scrape_developer_token(cast(HttpClient, _LoggingHttpProxy(self.http)))

        try:
            track, token = resolve_song_metadata(
                ctx['traced_http'],
                adam_id,
                storefront,
                developer_token=ctx.get('developer_token'),
                get_developer_token=_get_dev_token,
            )
            if token:
                ctx['developer_token'] = token
            return track
        except Exception as exc:  # noqa: BLE001
            _log.debug('song metadata lookup skipped (id={}): {}', adam_id, exc)
            return None
        finally:
            if clock is not None and saved_offset is not None and hasattr(clock, 'offset'):
                clock.offset = saved_offset

    def _prepare_media_metadata(
        self,
        ctx: dict,
        track: CatalogTrack | None,
        *,
        link: StoreLink,
        adam_id: str,
        embed_metadata: bool = True,
        outputs: MediaOutputs | None = None,
        artwork_size: int = DEFAULT_ARTWORK_SIZE,
        artwork_format: str = DEFAULT_ARTWORK_FORMAT,
        lyrics_format: str | None = None,
    ) -> tuple[TrackMetadata | None, dict]:
        outputs = outputs or _media_outputs(ctx)
        fetch_lyrics = outputs.needs_lyrics
        if not embed_metadata and not outputs.needs_artwork and not fetch_lyrics:
            return None, {
                'metadata_applied': False,
                'artwork_embedded': False,
                'lyrics_status': 'disabled',
            }
        artwork_bytes: bytes | None = None
        artwork_mime = ''
        if outputs.needs_artwork and track is not None and track.artwork_url:
            try:
                cached = fetch_artwork_cached(
                    COVER_CACHE,
                    ctx['traced_http'],
                    track.artwork_url,
                    size=artwork_size,
                    max_width=track.artwork_width,
                    max_height=track.artwork_height,
                    artwork_format=artwork_format,
                )
            except Exception as exc:  # noqa: BLE001
                _log.warning('artwork fetch failed (id={}): {}', adam_id, exc)
                cached = None
            if cached is not None:
                artwork_bytes, artwork_mime = cached

        lyrics_text = ''
        lyrics_ttml = ''
        if lyrics_format is None:
            lyrics_format = str(ctx.get('lyrics_format') or 'plain')
        lyrics_status = 'disabled'
        if fetch_lyrics:
            lyrics_lock = _run_lock(ctx, 'lyrics_init_lock')
            with lyrics_lock:
                dev_tok, mut, skip_reason = self._ensure_amp_lyrics_tokens(ctx)
                used_cached_token = ctx.get('media_user_token_source') == 'cache'
            if not mut:
                lyrics_status = skip_reason or 'skipped: requires Media-User-Token'
                _log.debug('lyrics skipped (id={}): {}', adam_id, lyrics_status)
            elif not dev_tok:
                lyrics_status = 'skipped: missing developer token'
            else:
                session = ctx['session']
                storefront = link.storefront or storefront_country_code(getattr(session, 'storefront', None))
                try:
                    lyric_doc = fetch_amp_lyrics(ctx['traced_http'], adam_id, storefront, dev_tok, mut)
                except FpsError as exc:
                    if used_cached_token:
                        with lyrics_lock:
                            # Another track may have refreshed while this request was in flight.
                            stale = (ctx.get('media_user_token_source') == 'cache'
                                     and ctx.get('media_user_token') == mut)
                            dev_tok2, mut2, skip_reason2 = self._ensure_amp_lyrics_tokens(
                                ctx, force_refresh=stale,
                            )
                        if mut2 and dev_tok2:
                            try:
                                lyric_doc = fetch_amp_lyrics(ctx['traced_http'], adam_id, storefront, dev_tok2, mut2)
                            except Exception as retry_exc:  # noqa: BLE001
                                lyric_doc = None
                                lyrics_status = f'skipped: {retry_exc}'
                                _log.warning('lyrics fetch skipped after refresh (id={}): {}', adam_id, retry_exc)
                        else:
                            lyric_doc = None
                            lyrics_status = skip_reason2 or f'skipped: {exc}'
                            _log.warning('lyrics token refresh failed (id={}): {}', adam_id, lyrics_status)
                    else:
                        lyric_doc = None
                        lyrics_status = f'skipped: {exc}'
                        _log.warning('lyrics fetch skipped (id={}): {}', adam_id, exc)
                except Exception as exc:  # noqa: BLE001
                    lyric_doc = None
                    lyrics_status = f'skipped: {exc}'
                    _log.warning('lyrics fetch skipped (id={}): {}', adam_id, exc)
                if lyrics_status == 'disabled':
                    raw_ttml = str(lyric_doc.get('ttml') or '') if lyric_doc else ''
                    if raw_ttml:
                        lyrics_ttml = raw_ttml
                        if outputs.embed_lyrics:
                            try:
                                lyrics_text = render_lyrics(raw_ttml, lyrics_format, translation=True, transliteration=True)
                            except ValueError:
                                lyrics_text = str(lyric_doc.get('plain') or '') if lyric_doc else ''
                            lyrics_status = 'embedded' if lyrics_text else 'unavailable'
                        else:
                            lyrics_status = 'fetched'
                    else:
                        lyrics_status = 'unavailable'

        embedded_artwork = artwork_bytes if outputs.embed_artwork else None
        media_meta: TrackMetadata | None = None
        if embed_metadata and track is not None:
            media_meta = track.to_track_metadata(
                artwork=embedded_artwork,
                artwork_mime=artwork_mime if embedded_artwork else '',
                lyrics=lyrics_text,
            )
        elif embedded_artwork or lyrics_text:
            media_meta = TrackMetadata(
                artwork=embedded_artwork,
                artwork_mime=artwork_mime if embedded_artwork else '',
                lyrics=lyrics_text,
            )
        if media_meta is not None and media_meta.is_empty():
            media_meta = None
        return media_meta, {
            'metadata_applied': bool(media_meta is not None and embed_metadata and track is not None),
            'artwork_embedded': bool(embedded_artwork),
            'artwork_bytes': artwork_bytes,
            'artwork_mime': artwork_mime,
            'artwork_url': (track.artwork_url if track is not None else ''),
            'lyrics_status': lyrics_status,
            'lyrics_ttml': lyrics_ttml,
            'lyrics_format': lyrics_format,
        }

    def _ensure_amp_lyrics_tokens(
        self,
        ctx: dict,
        *,
        force_refresh: bool = False,
    ) -> tuple[str | None, str | None, str | None]:
        if not force_refresh:
            existing_mut = ctx.get('media_user_token')
            if existing_mut:
                dev_tok = ctx.get('api_token') or ctx.get('developer_token')
                if not dev_tok:
                    clock = getattr(self, 'clock', None)
                    saved_offset = getattr(clock, 'offset', None)
                    try:
                        dev_tok = scrape_developer_token(cast(HttpClient, _LoggingHttpProxy(self.http)))
                        if dev_tok:
                            ctx['developer_token'] = dev_tok
                    except Exception:  # noqa: BLE001
                        dev_tok = None
                    finally:
                        if clock is not None and saved_offset is not None and hasattr(clock, 'offset'):
                            clock.offset = saved_offset
                return dev_tok, existing_mut, None
            if ctx.get('amp_token_attempted'):
                reason = ctx.get('amp_token_error') or 'unavailable'
                return ctx.get('developer_token'), None, f'skipped: requires Media-User-Token ({reason})'

        ctx['amp_token_attempted'] = True
        client = ctx['client']
        session = ctx['session']
        try:
            tokens = acquire_amp_tokens(
                client,
                session,
                seconds=self.clock.now(),
                open_sap=lambda c: self.open_sap(c, platform='android'),
            )
        except Exception as exc:  # noqa: BLE001
            reason = str(exc) or type(exc).__name__
            ctx['amp_token_error'] = reason
            if force_refresh:
                ctx['media_user_token'] = None
                ctx['media_user_token_source'] = None
            _log.debug('lyrics token chain unavailable: {}', reason)
            return ctx.get('developer_token'), None, f'skipped: requires Media-User-Token ({reason})'

        ctx['api_token'] = tokens.api_token
        ctx['developer_token'] = tokens.api_token
        ctx['media_user_token'] = tokens.media_user_token
        ctx['media_user_token_source'] = 'live'
        ctx['amp_token_error'] = None
        session_file = ctx.get('session_file_path')
        if isinstance(session_file, Path) and session_file.is_file():
            try:
                update_session_amp_tokens(
                    session_file,
                    media_user_token=tokens.media_user_token,
                    api_token=tokens.api_token,
                    api_token_expires_at=tokens.api_token_expires_at,
                    acquired_at=tokens.acquired_at,
                )
            except Exception as exc:  # noqa: BLE001
                _log.debug('failed to cache AMP tokens to session file: {}', exc)
        _log.info('lyrics: acquired Media-User-Token via apiToken -> createAmpToken')
        return tokens.api_token, tokens.media_user_token, None

    def _try_execute_classic_assets(
        self,
        ctx: dict,
        *,
        link: StoreLink,
        adam_id: str,
        doc: dict,
        classic_assets: list,
        hls_url: str | None,
        quality: str,
        video_quality: str,
        target: Path,
        cdn_headers: dict,
        overwrite: bool = False,
        track_meta: CatalogTrack | None = None,
        embed_metadata: bool = True,
        outputs: MediaOutputs | None = None,
        artwork_size: int = DEFAULT_ARTWORK_SIZE,
        artwork_format: str = DEFAULT_ARTWORK_FORMAT,
        faststart: bool = True,
        concurrency: int = DEFAULT_CONCURRENCY,
        target_resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None,
    ) -> dict | None:
        """Try each Classic asset in fallback order; return None to let the caller use HLS."""
        from .classic import order_classic_assets

        prefer_video = any(a.is_video for a in classic_assets) or str(getattr(link, 'kind', '')).endswith('video')
        ordered = order_classic_assets(classic_assets, video_quality=video_quality, prefer_video=prefer_video)
        last_error: MediaError | None = None
        for index, asset in enumerate(ordered):
            try:
                return self._execute_classic_track(
                    ctx,
                    link=link,
                    adam_id=adam_id,
                    doc=doc,
                    classic_assets=classic_assets,
                    asset=asset,
                    quality=quality,
                    video_quality=video_quality,
                    target=target,
                    cdn_headers=cdn_headers,
                    overwrite=overwrite,
                    track_meta=track_meta,
                    embed_metadata=embed_metadata,
                    outputs=outputs,
                    artwork_size=artwork_size,
                    artwork_format=artwork_format,
                    faststart=faststart,
                    concurrency=concurrency,
                    target_resolver=target_resolver,
                )
            except MediaError as exc:
                last_error = exc
                if index + 1 < len(ordered):
                    _log.warning(
                        'classic: asset {} key derivation failed ({}); trying next asset',
                        asset.flavor or 'classic',
                        exc,
                    )
                    continue
        if last_error is None:
            return None
        if hls_url:
            _log.warning(
                'classic: all {} asset(s) failed key derivation; falling back to HLS',
                len(ordered),
            )
            return None
        raise last_error

    def _execute_classic_track(
        self,
        ctx: dict,
        *,
        link: StoreLink,
        adam_id: str,
        doc: dict,
        classic_assets: list,
        quality: str,
        video_quality: str,
        target: Path,
        cdn_headers: dict,
        overwrite: bool = False,
        track_meta: CatalogTrack | None = None,
        embed_metadata: bool = True,
        outputs: MediaOutputs | None = None,
        artwork_size: int = DEFAULT_ARTWORK_SIZE,
        artwork_format: str = DEFAULT_ARTWORK_FORMAT,
        faststart: bool = True,
        concurrency: int = DEFAULT_CONCURRENCY,
        asset: Any = None,
        target_resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None,
    ) -> dict:
        from .classic import derive_asset_keys, describe_classic_asset, select_classic_asset
        traced_http = ctx['traced_http']
        prefer_video = link.kind in ('music-video', 'music-videos') or any(a.is_video for a in classic_assets)
        if asset is None:
            asset = select_classic_asset(classic_assets, video_quality=video_quality, prefer_video=prefer_video)
        outputs = outputs or _media_outputs(ctx)
        if asset.is_video:
            outputs = outputs.enabled(lyrics=False, artwork=True, sidecars=False)
        asset_desc = describe_classic_asset(asset)
        track_title = _extract_track_title(doc) or str(asset.metadata.get('itemName') or '')
        _log.info(
            'dispatch: id={}{} (classic {}, {}, tracks={})',
            adam_id,
            f' track={track_title!r}' if track_title else '',
            asset.flavor or 'classic',
            format_bytes(asset.file_size) if asset.file_size else '-',
            ','.join(asset_desc['tracks']) or '-',
        )
        keys_by_track = (
            derive_asset_keys(
                asset.sinfs,
                is_video=asset.is_video,
                include_subtitles=True,
                seed_context=self.classic_seed_ctx,
            )
            if self.classic_seed_ctx is not None
            else derive_asset_keys(asset.sinfs, is_video=asset.is_video, include_subtitles=True)
        )
        _log.info(
            'classic: derived {} track key(s) ({})',
            len(keys_by_track),
            ', '.join(sorted(keys_by_track.keys())),
        )
        dispatch_meta = extract_dispatch_metadata(doc, adam_id)
        if dispatch_meta is None and asset.metadata:
            meta = asset.metadata
            dur = meta.get('duration')
            sr = meta.get('sampleRate')
            rel = str(meta.get('releaseDate') or '')
            dispatch_meta = CatalogTrack(
                adam_id=str(meta.get('itemId') or adam_id),
                title=str(meta.get('itemName') or ''),
                artist=str(meta.get('artistName') or ''),
                album=str(meta.get('playlistName') or ''),
                album_artist=str(meta.get('artistName') or ''),
                genre=str(meta.get('genre') or ''),
                release_date=rel,
                duration_ms=int(dur) if isinstance(dur, int) and dur > 0 else None,
                sample_rate=int(sr) if isinstance(sr, int) and sr > 0 else None,
                artwork_url=asset.artwork_url,
                kind=asset.kind or link.kind,
            )
        resolved_track = track_meta
        if resolved_track is None and (embed_metadata or outputs.needs_artwork):
            resolved_track = self._resolve_song_meta(ctx, link, adam_id)
        merged_track = _merge_catalog_tracks(resolved_track, dispatch_meta)
        media_meta, meta_info = self._prepare_media_metadata(
            ctx,
            merged_track,
            link=link,
            adam_id=adam_id,
            embed_metadata=embed_metadata,
            outputs=outputs,
            artwork_size=artwork_size,
            artwork_format=artwork_format,
        )
        resolved_target = target
        if target_resolver is not None:
            codec_tag, quality_tag = stream_template_tags(classic_asset=asset)
            resolved_target = target_resolver(codec_tag, quality_tag, merged_track)
            resolved_target.parent.mkdir(parents=True, exist_ok=True)
        path, classic_info = download_and_decrypt_classic(
            traced_http,
            asset,
            keys_by_track,
            resolved_target,
            headers=cdn_headers,
            overwrite=overwrite,
            metadata=_enrich_track_metadata(media_meta, merged_track, adam_id),
            faststart=faststart,
            progressive=bool(ctx.get('progressive')),
            resume=bool(ctx.get('resume')),
            stream_client=getattr(self, 'http', None),
            fsync=bool(ctx.get('fsync', True)),
        )
        sidecars = _write_track_sidecars(path, meta_info, ctx, outputs, overwrite=overwrite)
        out_bytes = path.stat().st_size
        _log.info('done: wrote {} ({}, {} bytes)', path, format_bytes(out_bytes), out_bytes)
        return {
            'source': ctx['normalized_source'],
            'protocol': 'classic',
            'link': link.to_dict(),
            'quality': quality,
            'video_quality': video_quality,
            'variant': asset.flavor or 'classic',
            'key_uri': 'classic:sinf2',
            'key_uris': [f'classic:sinf2:{name}' for name in sorted(keys_by_track.keys())],
            'classic': {
                'asset': asset_desc,
                'tracks_decrypted': classic_info['tracks_decrypted'],
                'boxes_patched': classic_info['boxes_patched'],
                'chunk_verification': classic_info['chunk_verification'],
            },
            'output': str(path),
            'bytes': out_bytes,
            'metadata_applied': bool(meta_info['metadata_applied'] or classic_info['metadata_applied']),
            **sidecars,
            'faststart': bool(classic_info['faststart']),
            'concurrency': concurrency,
            'relogged_in': bool(ctx.get('relogged_in', False)),
            'precheck': ctx.get('precheck'),
            'verification': {
                'ok': bool(classic_info['chunk_verification']['ok']) if classic_info['chunk_verification'] else True,
                'warnings': list((classic_info['chunk_verification'] or {}).get('warnings', ())),
                'actual': {'bytes': out_bytes, 'tracks_decrypted': classic_info['tracks_decrypted']},
            },
            'control_requests': ctx['control_requests'],
            'media_request_count': ctx['stats']['media_request_count'],
            'fps_cert': ctx.get('fps_cert_info'),
        }

    def _bind_classic_subkeybag(
        self, doc: dict, sbsync_packet: bytes | None, *, session, store_profile,
    ) -> bool:
        """Bind Classic account fields from a full subKeyBag returned by dispatch."""
        seed_ctx = self.classic_seed_ctx
        if seed_ctx is None or seed_ctx.has_account_material or sbsync_packet is None:
            return False
        from . import sbsync as sbsync_mod
        from .subplayback import key_bag

        bag = key_bag(doc)
        if not bag:
            return False
        try:
            mid18 = sbsync_mod.machine_id18_from_guid(getattr(store_profile, 'guid', ''))
            dsid = int(session.dsid)
            decrypted = sbsync_mod.decrypt_sbsync(
                sbsync_packet, dsid=dsid, machine_id18=mid18,
            )
            if not decrypted['mac_ok']:
                _log.warning('classic: ignoring subKeyBag from sbsync with invalid MAC')
                return False
            mid60 = bytes(store_profile.state.profile_data)
            bound = seed_ctx.bind_subkeybag(
                bag,
                decrypted['plaintext'],
                dsid=dsid,
                mid18=mid18,
                android_id=store_profile.android_id,
                mid60=mid60,
            )
        except Exception as exc:  # noqa: BLE001 - optional import must not block playback
            _log.warning(
                'classic: ignoring subKeyBag account fields ({}: {})',
                type(exc).__name__, exc,
            )
            return False
        if bound:
            _log.info('classic: imported account fields from subKeyBag')
        else:
            _log.debug('classic: partial subKeyBag carried no new account fields')
        return bound

    def _call_dispatch(self, client, session, store_profile, adam_id, *, bootstrap: bool) -> tuple[dict, bytes | None]:
        """Call subPlaybackDispatch and capture the generated sbsync packet."""
        subplayback_mod.prepare_dispatch_sbsync(bootstrap=bootstrap)
        try:
            doc = dispatch_document(client, session, store_profile, adam_id)
        finally:
            packet = subplayback_mod.consume_dispatch_sbsync()
        return doc, packet

    def _execute_hls_music_video(
        self,
        ctx: dict,
        *,
        link: StoreLink,
        adam_id: str,
        quality: str,
        video_quality: str,
        target: Path,
        overwrite: bool = False,
        track_meta: CatalogTrack | None = None,
        embed_metadata: bool = True,
        outputs: MediaOutputs | None = None,
        artwork_size: int = DEFAULT_ARTWORK_SIZE,
        artwork_format: str = DEFAULT_ARTWORK_FORMAT,
        faststart: bool = True,
        concurrency: int = DEFAULT_CONCURRENCY,
        target_resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None,
    ) -> dict:
        """Download a music video from HLS (video variant + separate audio rendition)."""
        traced_http = ctx['traced_http']
        client = ctx['client']
        session = ctx['session']
        store_profile = ctx['store_profile']
        outputs = outputs or _media_outputs(ctx)
        outputs = outputs.enabled(lyrics=False, artwork=True, sidecars=False)
        clock = getattr(self, 'clock', None)
        saved_offset = getattr(clock, 'offset', None)
        try:
            developer_token = ctx.get('developer_token') or request_developer_token(
                client, session, _LoggingHttpProxy(self.http),
            )
        finally:
            if clock is not None and saved_offset is not None and hasattr(clock, 'offset'):
                clock.offset = saved_offset
        ctx['developer_token'] = developer_token
        media_token = ctx.get('media_user_token') or request_media_user_token(
            client, session, developer_token, self.clock.now(),
        )
        ctx['media_user_token'] = media_token
        manifest = request_webplayback_manifest(
            traced_http, developer_token, media_token, adam_id, self.user_agent,
        )
        master_url = manifest['hls_url']
        key_server_url = manifest.get('key_server_url') or WEBPLAYBACK_LICENSE_URL
        def _scoped_cdn_headers(target_url: str) -> dict[str, str]:
            hdrs = {'User-Agent': session.user_agent or self.user_agent, 'Accept': '*/*'}
            cookies = getattr(session, 'cookies', None)
            header_for = getattr(cookies, 'header_for', None)
            if callable(header_for):
                cookie_hdr = header_for(target_url)
                if cookie_hdr:
                    hdrs['Cookie'] = cookie_hdr
            return hdrs

        master_headers = _scoped_cdn_headers(master_url)
        response = traced_http(master_url, b'', master_headers, 'GET')
        if response.status != 200:
            raise PlaylistError('master playlist HTTP %d' % response.status)
        master = playlist_mod.parse_master(response.text())
        video_variant = master.select_video(video_quality)
        if video_variant is None:
            raise PlaylistError('no video variant matches the requested quality', quality=video_quality)
        audio_rendition = master.select_audio_for(video_variant)
        video_url = urljoin(master_url, video_variant.uri)
        audio_url = urljoin(master_url, audio_rendition.uri) if audio_rendition and audio_rendition.uri else ''
        video_headers = _scoped_cdn_headers(video_url)
        audio_headers = _scoped_cdn_headers(audio_url) if audio_url else {}
        _log.info(
            'master: selected video {} ({} {} kbps){}',
            video_quality,
            video_variant.resolution or '', int(video_variant.bandwidth // 1000),
            f' + audio {audio_rendition.group_id}' if audio_rendition is not None else '',
        )
        if not audio_url:
            raise PlaylistError('music video HLS master has no separate audio rendition')
        certificate, cert_info = self._ensure_run_certificate(ctx)
        video_media, _video_info = _fetch_media_with_info(traced_http, video_url, headers=video_headers)
        if video_media.key is None:
            raise ConfigError('video media playlist has no key URI')

        def _acquire_playlist_keys(media_playlist, label: str) -> tuple[dict[str, tuple[bytes, bytes]], list[str]]:
            seen_uris: list[str] = []
            for key_obj in (getattr(media_playlist, 'keys', ()) or (media_playlist.key,)):
                if key_obj is not None and key_obj.uri and key_obj.uri not in seen_uris:
                    seen_uris.append(key_obj.uri)
            if not seen_uris:
                raise ConfigError(f'{label} media playlist has no key URI')
            keys_map: dict[str, tuple[bytes, bytes]] = {}
            for uri in seen_uris:
                material = request_radio_ckc(
                    client, session, uri, certificate,
                    key_server_url=key_server_url, station_id=adam_id,
                )
                content_key = material.key
                if material.extended:
                    if not material.extended_payload:
                        raise ConfigError(f'{label} ExtendedCK payload is missing')
                    content_key = derive_video_key(material.extended_payload)
                keys_map[uri] = (content_key, material.iv)
            _log.info('ckc: acquired {} content key(s) for {}', len(keys_map), label)
            return keys_map, seen_uris

        video_keys_by_uri, video_key_uris = _acquire_playlist_keys(video_media, 'video')
        video_content_key, video_content_iv = video_keys_by_uri[video_media.key.uri]
        audio_media, _audio_info = _fetch_media_with_info(traced_http, audio_url, headers=audio_headers)
        if audio_media.key is None:
            raise ConfigError('audio media playlist has no key URI')
        audio_keys_by_uri, audio_key_uris = _acquire_playlist_keys(audio_media, 'audio')
        audio_content_key, audio_content_iv = audio_keys_by_uri[audio_media.key.uri]
        resolved_track = track_meta
        if resolved_track is None and (embed_metadata or outputs.needs_artwork):
            resolved_track = self._resolve_song_meta(ctx, link, adam_id)
        merged_track = _merge_catalog_tracks(resolved_track, None)
        media_meta, meta_info = self._prepare_media_metadata(
            ctx, merged_track, link=link, adam_id=adam_id,
            embed_metadata=embed_metadata, outputs=outputs,
            artwork_size=artwork_size, artwork_format=artwork_format,
        )
        resolved_target = target
        if target_resolver is not None:
            codec_tag, quality_tag = stream_template_tags(video_variant)
            resolved_target = target_resolver(codec_tag, quality_tag, merged_track)
            resolved_target.parent.mkdir(parents=True, exist_ok=True)

        path, info = download_and_decrypt_dual_hls(
            traced_http,
            video_media, video_url, video_content_key,
            audio_media, audio_url, audio_content_key,
            resolved_target,
            video_headers=video_headers,
            audio_headers=audio_headers,
            video_iv=video_content_iv,
            audio_iv=audio_content_iv,
            video_keys_by_uri=video_keys_by_uri,
            audio_keys_by_uri=audio_keys_by_uri,
            overwrite=overwrite,
            faststart=faststart,
            concurrency=concurrency,
            muxer=ctx.get('muxer_backend', 'python'),
            ffmpeg_bin='ffmpeg',
        )
        if embed_metadata and media_meta is not None and not media_meta.is_empty():
            finalize_m4a_file(path, metadata=media_meta, faststart=faststart, fsync=bool(ctx.get('fsync', True)))
        ffmpeg_verified = None
        if ctx.get('ffmpeg_verify', False):
            ffmpeg_verified = _ffmpeg_decode_verify(path)
        out_bytes = path.stat().st_size
        audio_label = audio_rendition.group_id if audio_rendition is not None else ''
        video_label = video_variant.resolution or video_quality
        resolved_quality = f'{video_label}+{audio_label}' if audio_label else video_label
        _log.info('done: wrote {} ({}, {} bytes)', path, format_bytes(out_bytes), out_bytes)
        return {
            'source': ctx['normalized_source'],
            'protocol': 'hls',
            'link': link.to_dict(),
            'quality': resolved_quality,
            'video_quality': video_quality,
            'variant': video_variant.resolution or video_variant.uri,
            'key_uri': video_media.key.uri,
            'key_uris': video_key_uris + audio_key_uris,
            'output': str(path),
            'bytes': out_bytes,
            'metadata_applied': bool(meta_info['metadata_applied']),
            'faststart': bool(info.get('faststart', faststart)),
            'concurrency': concurrency,
            'relogged_in': bool(ctx.get('relogged_in', False)),
            'precheck': ctx.get('precheck'),
            'verification': {
                'ok': ffmpeg_verified is not False,
                'warnings': ['ffmpeg decode verification failed'] if ffmpeg_verified is False else [],
                'actual': {'bytes': out_bytes},
            },
            'ffmpeg_verified': ffmpeg_verified,
            'control_requests': ctx['control_requests'],
            'media_request_count': ctx['stats']['media_request_count'],
            'fps_cert': cert_info,
        }

    def _execute_single_track(
        self,
        ctx: dict,
        *,
        link: StoreLink,
        adam_id: str,
        quality: str,
        target: Path,
        overwrite: bool = False,
        track_meta: CatalogTrack | None = None,
        embed_metadata: bool = True,
        outputs: MediaOutputs | None = None,
        artwork_size: int = DEFAULT_ARTWORK_SIZE,
        artwork_format: str = DEFAULT_ARTWORK_FORMAT,
        faststart: bool = True,
        concurrency: int = DEFAULT_CONCURRENCY,
        video_quality: str = 'best',
        write_track_cover: bool = True,
        target_resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None,
        prefetched: _PrefetchedTrackStream | None = None,
    ) -> dict:
        outputs = outputs or _media_outputs(ctx)
        if not write_track_cover:
            outputs = replace(outputs, artwork_sidecar=False)
        normalized_source = ctx['normalized_source']
        store_profile = ctx['store_profile']
        traced_http = ctx['traced_http']
        client = ctx['client']
        if target_resolver is None:
            target.parent.mkdir(parents=True, exist_ok=True)

        active_prefetched = prefetched
        amd_retried = False
        while True:
            session = ctx['session']
            cur_prefetched = (
                active_prefetched
                if (active_prefetched is not None and active_prefetched.source == normalized_source)
                else None
            )
            active_prefetched = None
            using_prefetched = cur_prefetched is not None
            is_music_video = link.kind in ('music-video', 'music-videos')
            if is_music_video:
                try:
                    return self._execute_hls_music_video(
                        ctx,
                        link=link,
                        adam_id=adam_id,
                        quality=quality,
                        video_quality=video_quality,
                        target=target,
                        overwrite=overwrite,
                        track_meta=track_meta,
                        embed_metadata=embed_metadata,
                        outputs=outputs,
                        artwork_size=artwork_size,
                        artwork_format=artwork_format,
                        faststart=faststart,
                        concurrency=concurrency,
                        target_resolver=target_resolver,
                    )
                except (FpsError, PlaylistError) as exc:
                    failure_info = classify_session_failure(error=exc)
                    if failure_info is not None:
                        if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                            continue
                    if isinstance(exc, PlaylistError) and normalized_source == 'subplayback':
                        _log.warning(
                            'video: enhanced-hls unavailable for id={} ({}); falling back to subplayback/classic',
                            adam_id, exc,
                        )
                    else:
                        raise
            if normalized_source == 'subplayback':
                seed_ctx = self.classic_seed_ctx
                need_subkeybag = (
                    seed_ctx is not None
                    and not seed_ctx.has_account_material
                    and seed_ctx.fallback_seed is None
                )
                is_music_video = link.kind in ('music-video', 'music-videos')
                if cur_prefetched is not None and cur_prefetched.doc is not None:
                    doc = cur_prefetched.doc
                    cdn_headers = dict(cur_prefetched.cdn_headers)
                    sbsync_packet = cur_prefetched.sbsync_packet
                else:
                    cdn_headers = {'User-Agent': session.user_agent or self.user_agent}
                    cookies_list = getattr(getattr(session, 'cookies', None), 'cookies', ()) or ()
                    cookie_hdr = '; '.join(f'{c.name}={c.value}' for c in cookies_list)
                    if cookie_hdr:
                        cdn_headers['Cookie'] = cookie_hdr

                    bootstrap_keybag = need_subkeybag and is_music_video
                    try:
                        doc, sbsync_packet = self._call_dispatch(
                            client, session, store_profile, adam_id,
                            bootstrap=bootstrap_keybag,
                        )
                        if not amd_retried and is_amd_clock_retryable(doc):
                            amd_retried = True
                            _log.warning(
                                'dispatch: AMD-Action refusal ({}) for id={}; retrying once with synced clock',
                                doc.get('customerMessage') or 'AMD-Action',
                                adam_id,
                            )
                            doc, sbsync_packet = self._call_dispatch(
                                client, session, store_profile, adam_id,
                                bootstrap=bootstrap_keybag,
                            )
                    except (PlaylistError, FpsError) as exc:
                        failure_info = classify_session_failure(error=exc)
                        if failure_info is not None:
                            if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                                continue
                        raise
                hls_url = dispatch_hls_playlist_url(doc)
                classic_assets = dispatch_classic_assets(doc)
                if classic_assets and (is_music_video or not hls_url):
                    if need_subkeybag:
                        self._bind_classic_subkeybag(
                            doc, sbsync_packet, session=session,
                            store_profile=store_profile,
                        )
                    classic_result = self._try_execute_classic_assets(
                        ctx,
                        link=link,
                        adam_id=adam_id,
                        doc=doc,
                        classic_assets=classic_assets,
                        hls_url=hls_url,
                        quality=quality,
                        video_quality=video_quality,
                        target=target,
                        cdn_headers=cdn_headers,
                        overwrite=overwrite,
                        track_meta=track_meta,
                        embed_metadata=embed_metadata,
                        outputs=outputs,
                        artwork_size=artwork_size,
                        artwork_format=artwork_format,
                        faststart=faststart,
                        concurrency=concurrency,
                        target_resolver=target_resolver,
                    )
                    if classic_result is not None:
                        return classic_result
                certificate, cert_info = self._ensure_run_certificate(ctx)
                if (
                    cur_prefetched is not None
                    and cur_prefetched.variant is not None
                    and cur_prefetched.quality == quality
                ):
                    master_url = cur_prefetched.master_url
                    variant = cur_prefetched.variant
                    variant_url = cur_prefetched.variant_url
                else:
                    try:
                        master_url = dispatch_playlist_url(doc)
                    except PlaylistError as error:
                        failure_info = classify_session_failure(doc=doc)
                        if failure_info is not None:
                            if self._handle_session_expired(ctx, failure_info, source_error=error, failed_session=session):
                                continue
                        default_msg = str(error.args[0]) if error.args else 'subPlaybackDispatch returned no playlist URL'
                        msg, detail = format_dispatch_failure(doc, default_message=default_msg)
                        if msg != default_msg or detail:
                            merged_detail = {**error.detail, **detail}
                            raise PlaylistError(msg, **merged_detail) from error
                        raise
                    variant, variant_url = select_variant(traced_http, master_url, quality, headers=cdn_headers)
                disp_ckc = dispatch_content_key(doc)
                track_title = _extract_track_title(doc)
                _log.info(
                    'dispatch: id={}{}{}',
                    adam_id,
                    f' track={track_title!r}' if track_title else '',
                    ' (inline CKC)' if disp_ckc else '',
                )
                _log.info(
                    'master: selected {} ({}, {} kbps)',
                    quality,
                    variant.audio or variant.codecs,
                    int(variant.bandwidth // 1000),
                )
                try:
                    media, media_info = _fetch_media_with_info(traced_http, variant_url, headers=cdn_headers)
                except (PlaylistError, FpsError) as exc:
                    if using_prefetched:
                        _log.debug('prefetch: media fetch retry with fresh dispatch for id={} ({})', adam_id, exc)
                        continue
                    raise

                unique_uris: list[str] = []
                for part in (getattr(media, 'parts', ()) or ()):
                    if part.key and part.key.uri and part.key.uri not in unique_uris:
                        unique_uris.append(part.key.uri)
                if not unique_uris and media.key and media.key.uri:
                    unique_uris.append(media.key.uri)
                if not unique_uris:
                    raise ConfigError('media playlist has no key URI')
                part_count = len(getattr(media, 'parts', ()) or media.segments)
                _log.info(
                    'media: {} segments{}, {} key(s)',
                    part_count,
                    ' (+init)' if media.map_uri else '',
                    len(unique_uris),
                )

                effective_guid = getattr(store_profile, 'guid', None) or session.guid or store_profile.store_id
                keys_by_uri = {}
                relogin_retry = False
                for uri in unique_uris:
                    try:
                        keys_by_uri[uri] = request_ckc(
                            client, session, uri, adam_id, certificate, effective_guid,
                            ckc=disp_ckc if (disp_ckc and len(unique_uris) == 1) else None,
                        )
                    except FpsError as exc:
                        failure_info = classify_session_failure(error=exc)
                        if failure_info is not None:
                            if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                                relogin_retry = True
                                break
                        if using_prefetched:
                            _log.debug('prefetch: CKC retry with fresh dispatch for id={} ({})', adam_id, exc)
                            relogin_retry = True
                            break
                        raise
                if relogin_retry:
                    continue
                _log.info(
                    'ckc: acquired {} content key(s){}',
                    len(keys_by_uri),
                    ' (inline)' if (disp_ckc and len(unique_uris) == 1) else '',
                )
                primary = keys_by_uri[unique_uris[-1]]
                dispatch_meta = extract_dispatch_metadata(doc, adam_id)
                resolved_track = track_meta
                if resolved_track is None and (embed_metadata or outputs.needs_artwork):
                    resolved_track = self._resolve_song_meta(ctx, link, adam_id)
                merged_track = _merge_catalog_tracks(resolved_track, dispatch_meta)
                media_meta, meta_info = self._prepare_media_metadata(
                    ctx,
                    merged_track,
                    link=link,
                    adam_id=adam_id,
                    embed_metadata=embed_metadata,
                    outputs=outputs,
                    artwork_size=artwork_size,
                    artwork_format=artwork_format,
                )
                resolved_target = target
                if target_resolver is not None:
                    codec_tag, quality_tag = stream_template_tags(variant)
                    resolved_target = target_resolver(codec_tag, quality_tag, merged_track)
                    resolved_target.parent.mkdir(parents=True, exist_ok=True)
                with segment_progress_context(part_count):
                    path = download_and_decrypt_segments(
                        traced_http, media, primary.key, primary.iv, variant_url, resolved_target,
                        headers=cdn_headers, keys_by_uri=keys_by_uri, overwrite=overwrite,
                        metadata=_enrich_track_metadata(media_meta, merged_track, adam_id), faststart=faststart, progressive=bool(ctx.get('progressive')), concurrency=concurrency, fsync=bool(ctx.get('fsync', True)),
                    )
                alac_info = _finalize_alac_output(
                    path, quality, ctx, variant=variant, embed_metadata=embed_metadata,
                )
                sidecars = _write_track_sidecars(path, meta_info, ctx, outputs, overwrite=overwrite)
                out_bytes = path.stat().st_size
                dispatch_vmeta = extract_dispatch_verification_meta(doc)
                declared_dur = (merged_track.duration_ms if merged_track else None) or dispatch_vmeta.get('duration_ms')
                declared_sr = (merged_track.sample_rate if merged_track else None) or dispatch_vmeta.get('sample_rate')
                variant_sr = getattr(variant, 'sample_rate', 0) or None
                verification = verify_downloaded_artifact(
                    path,
                    declared_duration_ms=declared_dur,
                    playlist_duration_ms=media_info.get('playlist_duration_ms'),
                    declared_sample_rate=declared_sr,
                    variant_sample_rate=variant_sr,
                    declared_file_size=dispatch_vmeta.get('asset_file_size'),
                    expected_stream_bytes=media_info.get('expected_ranged_bytes'),
                    chunks_info=dispatch_vmeta.get('chunks'),
                    is_hls_stream=True,
                )
                for warn in verification['warnings']:
                    _log.warning('verify: {}', warn)
                if verification['ok'] and (verification['actual'].get('duration_ms') or verification['actual'].get('sample_rate')):
                    _log.info(
                        'verify: ok (duration={}, sample_rate={}, bytes={})',
                        f"{verification['actual']['duration_ms'] / 1000.0:.2f}s" if verification['actual'].get('duration_ms') else '-',
                        verification['actual'].get('sample_rate') or '-',
                        out_bytes,
                    )
                _log.info('done: wrote {} ({}, {} bytes)', path, format_bytes(out_bytes), out_bytes)
                return {
                    'source': normalized_source,
                    'link': link.to_dict(),
                    'quality': quality,
                    'variant': variant.uri,
                    'key_uri': primary.key_uri,
                    'key_uris': list(keys_by_uri.keys()),
                    'output': str(path),
                    'bytes': out_bytes,
                    'metadata_applied': meta_info['metadata_applied'],
                    **sidecars,
                    'alac_repair': alac_info,
                    'faststart': bool(faststart),
                    'concurrency': concurrency,
                    'relogged_in': bool(ctx.get('relogged_in', False)),
                    'precheck': ctx.get('precheck'),
                    'verification': verification,
                    'control_requests': ctx['control_requests'],
                    'media_request_count': ctx['stats']['media_request_count'],
                    'fps_cert': cert_info,
                }

            certificate, cert_info = self._ensure_run_certificate(ctx)
            if (
                cur_prefetched is not None
                and cur_prefetched.variant is not None
                and cur_prefetched.quality == quality
            ):
                master_url = cur_prefetched.master_url
                variant = cur_prefetched.variant
                variant_url = cur_prefetched.variant_url
            else:
                try:
                    clock = getattr(self, 'clock', None)
                    saved_offset = getattr(clock, 'offset', None)
                    try:
                        developer_token = ctx.get('developer_token') or request_developer_token(
                            client, session, _LoggingHttpProxy(self.http),
                        )
                    finally:
                        if clock is not None and saved_offset is not None and hasattr(clock, 'offset'):
                            clock.offset = saved_offset
                    ctx['developer_token'] = developer_token
                    media_token = request_media_user_token(client, session, developer_token, self.clock.now())
                    ctx['media_user_token'] = media_token
                    _log.info('dispatch: developer/media tokens acquired (id={})', adam_id)
                    master_url = request_master_playlist(
                        traced_http, developer_token, media_token, adam_id, self.user_agent,
                    )
                except (FpsError, PlaylistError) as exc:
                    failure_info = classify_session_failure(error=exc)
                    if failure_info is not None:
                        if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                            continue
                    raise
                variant, variant_url = select_variant(traced_http, master_url, quality)
            _log.info(
                'master: selected {} ({}, {} kbps)',
                quality,
                variant.audio or variant.codecs,
                int(variant.bandwidth // 1000),
            )
            try:
                media, media_info = _fetch_media_with_info(traced_http, variant_url)
            except (PlaylistError, FpsError) as exc:
                if using_prefetched:
                    _log.debug('prefetch: media fetch retry with fresh dispatch for id={} ({})', adam_id, exc)
                    continue
                raise
            if media.key is None:
                raise ConfigError('media playlist has no key URI')
            part_count = len(getattr(media, 'parts', ()) or media.segments)
            _log.info(
                'media: {} segments{}, 1 key(s)',
                part_count,
                ' (+init)' if media.map_uri else '',
            )
            try:
                material = request_ckc(
                    client, session, media.key.uri, adam_id, certificate, store_profile.store_id,
                )
            except FpsError as exc:
                failure_info = classify_session_failure(error=exc)
                if failure_info is not None:
                    if self._handle_session_expired(ctx, failure_info, source_error=exc, failed_session=session):
                        continue
                if using_prefetched:
                    _log.debug('prefetch: CKC retry with fresh dispatch for id={} ({})', adam_id, exc)
                    continue
                raise
            _log.info('ckc: acquired 1 content key(s)')
            resolved_track = track_meta
            if resolved_track is None and (embed_metadata or outputs.needs_artwork):
                resolved_track = self._resolve_song_meta(ctx, link, adam_id)
            media_meta, meta_info = self._prepare_media_metadata(
                ctx,
                resolved_track,
                link=link,
                adam_id=adam_id,
                embed_metadata=embed_metadata,
                outputs=outputs,
                artwork_size=artwork_size,
                artwork_format=artwork_format,
            )
            resolved_target = target
            if target_resolver is not None:
                codec_tag, quality_tag = stream_template_tags(variant)
                resolved_target = target_resolver(codec_tag, quality_tag, resolved_track)
                resolved_target.parent.mkdir(parents=True, exist_ok=True)
            with segment_progress_context(part_count):
                path = download_and_decrypt_segments(
                    traced_http, media, material.key, material.iv,
                    variant_url, resolved_target, overwrite=overwrite,
                    metadata=_enrich_track_metadata(media_meta, resolved_track, adam_id), faststart=faststart, progressive=bool(ctx.get('progressive')), concurrency=concurrency, fsync=bool(ctx.get('fsync', True)),
                )
            alac_info = _finalize_alac_output(
                path, quality, ctx, variant=variant, embed_metadata=embed_metadata,
            )
            sidecars = _write_track_sidecars(path, meta_info, ctx, outputs, overwrite=overwrite)
            out_bytes = path.stat().st_size
            declared_dur = resolved_track.duration_ms if resolved_track else None
            declared_sr = resolved_track.sample_rate if resolved_track else None
            variant_sr = getattr(variant, 'sample_rate', 0) or None
            verification = verify_downloaded_artifact(
                path,
                declared_duration_ms=declared_dur,
                playlist_duration_ms=media_info.get('playlist_duration_ms'),
                declared_sample_rate=declared_sr,
                variant_sample_rate=variant_sr,
                expected_stream_bytes=media_info.get('expected_ranged_bytes'),
                is_hls_stream=True,
            )
            for warn in verification['warnings']:
                _log.warning('verify: {}', warn)
            if verification['ok'] and (verification['actual'].get('duration_ms') or verification['actual'].get('sample_rate')):
                _log.info(
                    'verify: ok (duration={}, sample_rate={}, bytes={})',
                    f"{verification['actual']['duration_ms'] / 1000.0:.2f}s" if verification['actual'].get('duration_ms') else '-',
                    verification['actual'].get('sample_rate') or '-',
                    out_bytes,
                )
            _log.info('done: wrote {} ({}, {} bytes)', path, format_bytes(out_bytes), out_bytes)
            return {
                'source': normalized_source,
                'link': link.to_dict(),
                'quality': quality,
                'variant': variant.uri,
                'key_uri': material.key_uri,
                'key_uris': [material.key_uri],
                'output': str(path),
                'bytes': out_bytes,
                'metadata_applied': meta_info['metadata_applied'],
                **sidecars,
                'alac_repair': alac_info,
                'faststart': bool(faststart),
                'concurrency': concurrency,
                'relogged_in': bool(ctx.get('relogged_in', False)),
                'precheck': ctx.get('precheck'),
                'verification': verification,
                'control_requests': ctx['control_requests'],
                'media_request_count': ctx['stats']['media_request_count'],
                'fps_cert': cert_info,
            }

    def run(self, url: str, quality: str = 'alac', out: str | None = None, *,
            store_state=None, source: str = 'subplayback',
            session_path=None, cert_path=None,
            tracks: str | None = None, overwrite: bool = False,
            skip_existing: bool = True,
            name_template: str | None = None,
            playlist_name_template: str | None = None,
            dir_template: str | None = None,
            playlist_dir_template: str | None = None,
            disc_dir_template: str | None = None,
            explicit_tag: str = DEFAULT_EXPLICIT_TAG,
            clean_tag: str = DEFAULT_CLEAN_TAG,
            apple_master_tag: str = DEFAULT_APPLE_MASTER_TAG,
            default_dir_layout: bool | None = None,
            embed_metadata: bool = True, embed_artwork: bool = True,
            artwork_size: int = DEFAULT_ARTWORK_SIZE,
            artwork_format: str = DEFAULT_ARTWORK_FORMAT,
            fetch_lyrics: bool = True, media_user_token: str | None = None,
            lyrics_format: str = 'lrc', save_sidecars: bool = True,
            media_outputs: MediaOutputs = MediaOutputs(),
            alac_repair: bool = True, ffmpeg_verify: bool = False,
            faststart: bool = True,
            concurrency: int = DEFAULT_CONCURRENCY,
            relogin: bool = False, email: str | None = None,
            password_file=None, password_provider=None,
            two_factor=None,
            skip_precheck: bool = False,
            lease: bool = False,
            video_quality: str = 'best',
            duration: float | None = None,
            track_limit: int = DEFAULT_RADIO_TRACK_LIMIT,
            quality_priority: tuple[str, ...] | None = None,
            save_playlist: bool = False,
            muxer: str = 'none',
            progressive: bool = True,
            resume: bool = True,
            song_concurrency: int = 4,
            subtitles: str = 'sidecar',
            fsync: bool = True) -> dict:
        """Resolve, download, decrypt, and tag a single track, collection, or radio station URL."""
        song_concurrency = validate_concurrency(song_concurrency)
        link = parse_link(url)
        if link.kind == 'station':
            return self.run_radio(
                url,
                quality=quality,
                out=out,
                duration=duration,
                storefront=link.storefront,
                store_state=store_state,
                session_path=session_path,
                cert_path=cert_path,
                overwrite=overwrite,
                embed_metadata=embed_metadata,
                embed_artwork=embed_artwork and media_outputs.embed_artwork,
                artwork_size=artwork_size,
                artwork_format=artwork_format,
                media_user_token=media_user_token,
                faststart=faststart,
                relogin=relogin,
                email=email,
                password_file=password_file,
                password_provider=password_provider,
                two_factor=two_factor,
                skip_precheck=skip_precheck,
                video_quality=video_quality,
                concurrency=concurrency,
                track_limit=track_limit,
                name_template=name_template,
                playlist_name_template=playlist_name_template,
                dir_template=dir_template,
                playlist_dir_template=playlist_dir_template,
                disc_dir_template=disc_dir_template,
                explicit_tag=explicit_tag,
                clean_tag=clean_tag,
                apple_master_tag=apple_master_tag,
                default_dir_layout=default_dir_layout,
                fetch_lyrics=fetch_lyrics and media_outputs.embed_lyrics,
                source=source,
                lease=lease,
                muxer=muxer,
                progressive=progressive,
                resume=resume,
                subtitles=subtitles,
            )
        quality = validate_quality(quality)
        video_quality = validate_video_quality(video_quality)
        concurrency = validate_concurrency(concurrency)
        artwork_format = validate_artwork_format(artwork_format)
        if name_template is not None:
            validate_name_template(name_template)
        if playlist_name_template is not None:
            validate_name_template(playlist_name_template)
        if dir_template is not None:
            validate_dir_template(dir_template)
        if playlist_dir_template is not None:
            validate_dir_template(playlist_dir_template)
        if disc_dir_template is not None:
            disc_dir_template = validate_disc_dir_template(disc_dir_template)
        explicit_tag = validate_template_tag(explicit_tag, option='explicit_tag')
        clean_tag = validate_template_tag(clean_tag, option='clean_tag')
        apple_master_tag = validate_template_tag(apple_master_tag, option='apple_master_tag')
        effective_template = DEFAULT_NAME_TEMPLATE if name_template is None else name_template
        ctx = self._prepare_run_context(
            store_state=store_state, source=source,
            session_path=session_path, cert_path=cert_path,
            relogin=relogin, email=email,
            password_file=password_file, password_provider=password_provider,
            two_factor=two_factor,
            skip_precheck=skip_precheck,
            lease=lease,
        )
        ctx['lyrics_format'] = lyrics_format
        ctx['media_outputs'] = media_outputs.enabled(
            lyrics=fetch_lyrics, artwork=embed_artwork, sidecars=save_sidecars,
        )
        ctx['alac_repair'] = bool(alac_repair)
        ctx['ffmpeg_verify'] = bool(ffmpeg_verify)
        ctx['quality_priority'] = validate_quality_priority(quality_priority)
        ctx['save_playlist'] = bool(save_playlist)
        ctx['muxer'] = str(muxer or 'none').strip().lower()
        ctx['muxer_backend'] = resolve_muxer(ctx['muxer'])
        ctx['progressive'] = bool(progressive)
        ctx['resume'] = bool(resume)
        ctx['fsync'] = bool(fsync)
        self._run_subscription_precheck(ctx)
        if media_user_token:
            ctx['media_user_token'] = media_user_token
            ctx['media_user_token_source'] = 'explicit'
        link = parse_link(url)

        if _is_collection_link(link):
            if tracks is not None:
                parse_track_selection(tracks)
            default_out = Path('.') if out is None and link.kind == 'album' else Path('downloads')
            out_dir = _resolve_batch_output_dir(out, default=default_out)
            _log.info(
                'link: kind={} id={} quality={} source={} (collection)',
                link.kind,
                link.resource_id,
                quality,
                ctx['normalized_source'],
            )
            _, cert_info = self._ensure_run_certificate(ctx)
            collection = self._resolve_catalog(ctx, link)
            selected = select_tracks(collection.tracks, tracks)
            is_default_layout = (out is None) if default_dir_layout is None else bool(default_dir_layout)
            is_playlist_collection = collection.kind == 'playlist'
            if is_playlist_collection and name_template is None:
                track_template = playlist_name_template or DEFAULT_PLAYLIST_NAME_TEMPLATE
            else:
                track_template = effective_template
            needs_stream_tags = any(
                template_uses_deferred_fields(tmpl)
                for tmpl in (dir_template, playlist_dir_template, track_template)
            )
            track_dirs: list[Path] = []
            if needs_stream_tags:
                summary_dir = out_dir
            else:
                track_dirs = [
                    _track_output_dir(
                        out_dir, track, collection.kind,
                        is_default=is_default_layout, dir_template=dir_template,
                        playlist_dir_template=playlist_dir_template,
                        disc_dir_template=disc_dir_template,
                        playlist_name=collection.title if is_playlist_collection else None,
                        explicit_tag=explicit_tag, clean_tag=clean_tag,
                        apple_master_tag=apple_master_tag,
                    )
                    for track in selected
                ]
                unique_dirs = list(dict.fromkeys(track_dirs))
                summary_dir = unique_dirs[0] if len(unique_dirs) == 1 else out_dir
            _log.info(
                'catalog: {} {} ({}) -> {}/{} tracks via {}',
                collection.kind,
                collection.resource_id,
                collection.title or 'untitled',
                len(selected),
                len(collection.tracks),
                collection.source,
            )
            succeeded: list[dict] = []
            failed: list[dict] = []
            skipped: list[dict] = []
            completed: list[dict] = []
            used_names: set[str] = set()
            playlist_cover = None
            if is_playlist_collection and selected and not needs_stream_tags:
                playlist_cover = _write_collection_cover(
                    track_dirs[0], collection, ctx, artwork_size=artwork_size,
                    artwork_format=artwork_format, overwrite=overwrite,
                )
            lease_summary = None
            try:
                if selected:
                    self._start_lease(ctx)

                collection_dir_tmpl = _effective_dir_template(
                    collection.kind,
                    is_default=is_default_layout,
                    dir_template=dir_template,
                    playlist_dir_template=playlist_dir_template,
                    playlist_name=collection.title if is_playlist_collection else None,
                )
                collection_needs_dir_stream = template_uses_stream_fields(collection_dir_tmpl)
                collection_group_keys = [
                    _dir_group_key(
                        track,
                        collection.kind,
                        collection_id=collection.resource_id,
                        playlist_name=collection.title if is_playlist_collection else None,
                    )
                    for track in selected
                ]
                dir_group_tags: dict[tuple[Any, ...], tuple[str, str]] = {}
                prefetched_streams: dict[int, _PrefetchedTrackStream] = {}
                if collection_needs_dir_stream and len(selected) > 1:
                    probe_items = [
                        (
                            pos,
                            StoreLink(
                                kind='music-video' if track.kind in ('music-video', 'music-videos') else 'song',
                                resource_id=track.adam_id,
                                storefront=collection.storefront,
                                url=link.url,
                                track_id=track.adam_id,
                            ),
                            track.adam_id,
                            collection_group_keys[pos - 1],
                            True,
                        )
                        for pos, track in enumerate(selected, 1)
                    ]
                    dir_group_tags, prefetched_streams = self._prefetch_dir_group_tags(
                        ctx,
                        probe_items,
                        quality=quality,
                        quality_priority=ctx.get('quality_priority', ()),
                        video_quality=video_quality,
                        song_concurrency=song_concurrency,
                        lease=lease,
                    )

                # Reserve filenames in catalog order, before any worker starts.
                if needs_stream_tags:
                    targets = [out_dir] * len(selected)
                else:
                    targets = [
                        _unique_batch_target(
                            track_dir, track, track_template, used_names,
                            playlist_index=pos if is_playlist_collection else None,
                            playlist_name=collection.title if is_playlist_collection else None,
                            explicit_tag=explicit_tag, clean_tag=clean_tag,
                            apple_master_tag=apple_master_tag,
                        )
                        for pos, (track, track_dir) in enumerate(zip(selected, track_dirs), 1)
                    ]

                if overwrite and not needs_stream_tags:
                    ctx['cover_positions'] = {path: pos for pos, path in enumerate(targets)}

                def _run_collection_item(pos, track, target, *, reserve):
                    self._renew_lease_if_needed(ctx)
                    resolved_holder: list[Path] = []
                    resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None
                    group_key = collection_group_keys[pos - 1]
                    if needs_stream_tags:
                        _log.info(
                            'track {}/{}: id={}{}',
                            pos,
                            len(selected),
                            track.adam_id,
                            f' title={track.title!r}' if track.title else '',
                        )

                        def _resolve_collection_target(
                            codec_tag: str,
                            quality_tag: str,
                            resolved_track: CatalogTrack | None = None,
                        ) -> Path:
                            naming_track = resolved_track if resolved_track is not None else track
                            dir_codec, dir_quality = (
                                dir_group_tags.get(group_key, (codec_tag, quality_tag))
                                if group_key is not None
                                else (codec_tag, quality_tag)
                            )
                            t_dir = _track_output_dir(
                                out_dir, naming_track, collection.kind,
                                is_default=is_default_layout, dir_template=dir_template,
                                playlist_dir_template=playlist_dir_template,
                                disc_dir_template=disc_dir_template,
                                playlist_name=collection.title if is_playlist_collection else None,
                                codec=dir_codec, quality=dir_quality,
                                explicit_tag=explicit_tag, clean_tag=clean_tag,
                                apple_master_tag=apple_master_tag,
                            )
                            with reserve(pos):
                                resolved = _unique_batch_target(
                                    t_dir, naming_track, track_template, used_names,
                                    playlist_index=pos if is_playlist_collection else None,
                                    playlist_name=collection.title if is_playlist_collection else None,
                                    codec=codec_tag, quality=quality_tag,
                                    explicit_tag=explicit_tag, clean_tag=clean_tag,
                                    apple_master_tag=apple_master_tag,
                                )
                                if overwrite:
                                    ctx.setdefault('cover_positions', {})[resolved] = pos - 1
                                resolved_holder.append(resolved)
                                return resolved

                        resolver = _resolve_collection_target
                    else:
                        _log.info(
                            'track {}/{}: id={}{} -> {}',
                            pos,
                            len(selected),
                            track.adam_id,
                            f' title={track.title!r}' if track.title else '',
                            target,
                        )
                    track_link = StoreLink(
                        kind='music-video' if track.kind in ('music-video', 'music-videos') else 'song',
                        resource_id=track.adam_id,
                        storefront=collection.storefront,
                        url=link.url,
                        track_id=track.adam_id,
                    )
                    try:
                        result = self._execute_track_with_fallback(
                            ctx, link=track_link, adam_id=track.adam_id,
                            quality=quality, quality_priority=ctx.get('quality_priority', ()),
                            skip_existing=skip_existing,
                            target=target,
                            overwrite=overwrite, track_meta=track,
                            embed_metadata=embed_metadata,
                            artwork_size=artwork_size, artwork_format=artwork_format,
                            faststart=faststart,
                            concurrency=concurrency,
                            video_quality=video_quality,
                            write_track_cover=not is_playlist_collection,
                            target_resolver=resolver,
                            prefetched=prefetched_streams.get(pos),
                        )
                        if result.get('skipped'):
                            return 'skip', {
                                'index': pos,
                                'adam_id': track.adam_id,
                                'title': track.title,
                                'output': result['output'],
                                'skip_reason': result.get('skip_reason', 'already_exists'),
                            }
                        return 'ok', {
                            'index': pos,
                            'adam_id': track.adam_id,
                            'title': track.title,
                            'output': result['output'],
                            'bytes': result['bytes'],
                            'variant': result['variant'],
                            'key_uri': result['key_uri'],
                            'metadata_applied': result['metadata_applied'],
                            'artwork_embedded': result['artwork_embedded'],
                            'artwork_sidecar': result.get('artwork_sidecar'),
                            'lyrics_sidecar': result.get('lyrics_sidecar'),
                            'lyrics_status': result['lyrics_status'],
                            'faststart': result['faststart'],
                        }
                    except Exception as exc:
                        _log.error(
                            'track {}/{} failed (id={}): {}',
                            pos,
                            len(selected),
                            track.adam_id,
                            exc,
                        )
                        return 'err', {
                            'index': pos,
                            'adam_id': track.adam_id,
                            'title': track.title,
                            'output': str(resolved_holder[-1]) if resolved_holder else str(target),
                            'error_type': type(exc).__name__,
                            'error': str(exc),
                        }

                for state, payload in _run_song_jobs(
                    list(zip(selected, targets)), _run_collection_item,
                    song_concurrency=song_concurrency, lease=lease, ordered_targets=needs_stream_tags,
                ):
                    if state == 'ok':
                        succeeded.append(payload)
                        completed.append(payload)
                    elif state == 'skip':
                        skipped.append(payload)
                        completed.append(payload)
                    else:
                        failed.append(payload)
            finally:
                lease_summary = self._stop_lease(ctx)
            if needs_stream_tags and completed:
                written_dirs = list(dict.fromkeys(
                    Path(item['output']).parent for item in completed if item.get('output')
                ))
                if len(written_dirs) == 1:
                    summary_dir = written_dirs[0]
                if is_playlist_collection:
                    for written_dir in written_dirs:
                        cover_written = _write_collection_cover(
                            written_dir, collection, ctx, artwork_size=artwork_size,
                            artwork_format=artwork_format, overwrite=overwrite,
                        )
                        if cover_written and playlist_cover is None:
                            playlist_cover = cover_written
            playlist_path = _write_batch_playlist(summary_dir, completed, ctx)
            _log.info(
                'batch done: {}/{} succeeded, {} skipped, {} failed (dir={})',
                len(succeeded),
                len(selected),
                len(skipped),
                len(failed),
                summary_dir,
            )
            return {
                'mode': 'batch',
                'source': ctx['normalized_source'],
                'link': link.to_dict(),
                'collection': {
                    **collection.to_dict(),
                    'selected_tracks': len(selected),
                    **({'artwork_sidecar': playlist_cover} if playlist_cover else {}),
                },
                'quality': quality,
                'name_template': track_template,
                'output_dir': str(summary_dir),
                'total': len(selected),
                'succeeded_count': len(succeeded),
                'skipped_count': len(skipped),
                'failed_count': len(failed),
                'succeeded': succeeded,
                'skipped': skipped,
                'failed': failed,
                'concurrency': concurrency,
                'song_concurrency': 1 if lease else song_concurrency,
                'relogged_in': bool(ctx.get('relogged_in', False)),
                'precheck': ctx.get('precheck'),
                'lease': lease_summary,
                'playlist': playlist_path,
                'control_requests': ctx['control_requests'],
                'media_request_count': ctx['stats']['media_request_count'],
                'fps_cert': cert_info,
            }

        adam_id = link.track_id or link.resource_id
        if tracks is not None:
            select_tracks([adam_id], tracks)
        _log.info(
            'link: kind={} id={} quality={} source={}',
            link.kind,
            adam_id,
            quality,
            ctx['normalized_source'],
        )
        single_meta: CatalogTrack | None = None
        out_is_dir = _is_directory_output(out) or (
            bool(default_dir_layout) and out is not None and not Path(str(out)).expanduser().suffix
        )
        use_name_template = (out is None) or out_is_dir or (name_template is not None)
        if use_name_template or (dir_template is not None):
            single_meta = self._resolve_song_meta(ctx, link, adam_id)
        single_name_template = effective_template if use_name_template else None
        single_needs_stream_tags = any(
            template_uses_deferred_fields(tmpl)
            for tmpl in (dir_template, single_name_template)
        )
        single_resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None
        if single_needs_stream_tags:
            target = (
                Path('downloads')
                if out is None and link.kind in ('music-video', 'music-videos')
                else Path('.') if out is None else Path(str(out)).expanduser()
            )

            def _resolve_single_target(
                codec_tag: str,
                quality_tag: str,
                resolved_track: CatalogTrack | None = None,
            ) -> Path:
                return _resolve_single_output(
                    out, adam_id, link.kind,
                    track=resolved_track if resolved_track is not None else single_meta,
                    name_template=single_name_template,
                    dir_template=dir_template,
                    disc_dir_template=disc_dir_template,
                    default_dir_layout=default_dir_layout,
                    codec=codec_tag,
                    quality=quality_tag,
                    explicit_tag=explicit_tag,
                    clean_tag=clean_tag,
                    apple_master_tag=apple_master_tag,
                )

            single_resolver = _resolve_single_target
        else:
            target = _resolve_single_output(
                out, adam_id, link.kind,
                track=single_meta,
                name_template=single_name_template,
                dir_template=dir_template,
                disc_dir_template=disc_dir_template,
                default_dir_layout=default_dir_layout,
                explicit_tag=explicit_tag,
                clean_tag=clean_tag,
                apple_master_tag=apple_master_tag,
            )
        lease_summary = None
        try:
            self._start_lease(ctx)
            result = self._execute_track_with_fallback(
                ctx, link=link, adam_id=adam_id, quality=quality,
                quality_priority=ctx.get('quality_priority', ()),
                skip_existing=skip_existing,
                target=target, overwrite=overwrite,
                track_meta=single_meta,
                embed_metadata=embed_metadata,
                artwork_size=artwork_size, artwork_format=artwork_format,
                faststart=faststart,
                concurrency=concurrency,
                video_quality=video_quality,
                target_resolver=single_resolver,
            )
        finally:
            lease_summary = self._stop_lease(ctx)
        if isinstance(result, dict):
            result['lease'] = lease_summary
        return result

    def run_radio(
        self,
        station: str,
        quality: str = 'auto',
        out: str | None = None,
        *,
        duration: float | None = None,
        storefront: str | None = None,
        store_state=None,
        session_path=None,
        cert_path=None,
        overwrite: bool = False,
        embed_metadata: bool = True,
        embed_artwork: bool = True,
        artwork_size: int = DEFAULT_ARTWORK_SIZE,
        artwork_format: str = DEFAULT_ARTWORK_FORMAT,
        media_user_token: str | None = None,
        faststart: bool = True,
        relogin: bool = False,
        email: str | None = None,
        password_file=None,
        password_provider=None,
        two_factor=None,
        skip_precheck: bool = False,
        list_variants: bool = False,
        dry_run: bool = False,
        event: str = RADIO_DEFAULT_EVENT,
        video_quality: str = 'best',
        concurrency: int = DEFAULT_CONCURRENCY,
        track_limit: int = DEFAULT_RADIO_TRACK_LIMIT,
        name_template: str | None = None,
        playlist_name_template: str | None = None,
        dir_template: str | None = None,
        playlist_dir_template: str | None = None,
        disc_dir_template: str | None = None,
        explicit_tag: str = DEFAULT_EXPLICIT_TAG,
        clean_tag: str = DEFAULT_CLEAN_TAG,
        apple_master_tag: str = DEFAULT_APPLE_MASTER_TAG,
        default_dir_layout: bool | None = None,
        fetch_lyrics: bool = True,
        source: str = 'subplayback',
        lease: bool = False,
        used_names: set[str] | None = None,
        muxer: str = 'none',
        progressive: bool = True,
        resume: bool = True,
        subtitles: str = 'sidecar',
    ) -> dict:
        """Resolve any Apple Music ``ra.`` station (tracks queue, VOD episode, or live stream)."""
        station_id, url_storefront = normalize_station_id(station)
        quality = validate_quality(quality)
        video_quality = validate_video_quality(video_quality)
        concurrency_val = validate_concurrency(concurrency)
        artwork_format = validate_artwork_format(artwork_format)
        subtitles_mode = validate_subtitles_mode(subtitles)
        duration_val = validate_radio_duration(duration) if duration is not None else None
        limit_val = validate_radio_track_limit(track_limit)
        if name_template is not None:
            validate_name_template(name_template)
        if playlist_name_template is not None:
            validate_name_template(playlist_name_template)
        if dir_template is not None:
            validate_dir_template(dir_template)
        if playlist_dir_template is not None:
            validate_dir_template(playlist_dir_template)
        if disc_dir_template is not None:
            disc_dir_template = validate_disc_dir_template(disc_dir_template)
        explicit_tag = validate_template_tag(explicit_tag, option='explicit_tag')
        clean_tag = validate_template_tag(clean_tag, option='clean_tag')
        apple_master_tag = validate_template_tag(apple_master_tag, option='apple_master_tag')
        effective_template = DEFAULT_NAME_TEMPLATE if name_template is None else name_template
        ctx = self._prepare_run_context(
            store_state=store_state,
            source=source,
            session_path=session_path,
            cert_path=cert_path,
            relogin=relogin,
            email=email,
            password_file=password_file,
            password_provider=password_provider,
            two_factor=two_factor,
            skip_precheck=skip_precheck,
            lease=lease,
        )
        ctx['progressive'] = bool(progressive)
        ctx['resume'] = bool(resume)
        if media_user_token:
            ctx['media_user_token'] = media_user_token
            ctx['media_user_token_source'] = 'explicit'

        api_token, mut, token_err = self._ensure_amp_lyrics_tokens(ctx)
        if not api_token or not mut:
            api_token, mut, token_err = self._ensure_amp_lyrics_tokens(ctx, force_refresh=True)
        if not api_token or not mut:
            raise FpsError(
                'failed to acquire Android AMP tokens for radio; run `hiro login` to refresh session',
                detail=token_err or 'unavailable',
            )

        session = ctx['session']
        client = ctx['client']
        http = ctx['traced_http']
        ua = str(getattr(session, 'user_agent', '') or getattr(client, 'user_agent', '') or BUNDLE_VERSION)
        sf = storefront or url_storefront or storefront_country_code(getattr(session, 'storefront', '') or '143441')

        try:
            station_info = fetch_station_info(
                http, station_id, sf, api_token, mut, user_agent=ua,
                artwork_size=artwork_size, artwork_format=artwork_format,
            )
        except PlaylistError as exc:
            if exc.detail.get('status') == 401:
                api_token, mut, token_err = self._ensure_amp_lyrics_tokens(ctx, force_refresh=True)
                if not api_token or not mut:
                    raise FpsError(
                        'failed to refresh Android AMP tokens after 401 on station lookup',
                        detail=token_err or 'unavailable',
                    ) from exc
                station_info = fetch_station_info(
                    http, station_id, sf, api_token, mut, user_agent=ua,
                    artwork_size=artwork_size, artwork_format=artwork_format,
                )
            else:
                raise

        station_type = station_info.station_type
        if station_type != 'tracks' and station_info.requires_subscription is False:
            ctx['precheck'] = {
                'skipped': True,
                'ok': True,
                'state': 'not_required',
                'source': 'station_catalog',
                'requests': 0,
            }
        else:
            self._run_subscription_precheck(ctx)
        _log.info(
            'radio: station={} ({}) storefront={} type={} is_live={} is_video={} (android native)',
            station_info.station_id,
            station_info.name or 'untitled',
            station_info.storefront,
            station_type,
            station_info.is_live,
            station_info.is_video,
        )

        # Tracks-based stations (personal, editorial, artistSeeded, query):
        # dynamically fetch upcoming songs via /v1/me/stations/next-tracks and run the normal track pipeline.
        if station_type == 'tracks':
            try:
                tracks = fetch_station_next_tracks(
                    http,
                    station_info.station_id,
                    api_token,
                    mut,
                    limit=limit_val,
                    user_agent=ua,
                )
            except PlaylistError as exc:
                if exc.detail.get('status') == 401:
                    api_token, mut, token_err = self._ensure_amp_lyrics_tokens(ctx, force_refresh=True)
                    if not api_token or not mut:
                        raise FpsError(
                            'failed to refresh Android AMP tokens after 401 on station next-tracks',
                            detail=token_err or 'unavailable',
                        ) from exc
                    tracks = fetch_station_next_tracks(
                        http,
                        station_info.station_id,
                        api_token,
                        mut,
                        limit=limit_val,
                        user_agent=ua,
                    )
                else:
                    raise

            planned_dir = Path('downloads') if out is None else Path(out).expanduser()
            if list_variants or dry_run:
                return {
                    'mode': 'list-variants' if list_variants else 'dry-run',
                    'kind': 'station',
                    'station_type': 'tracks',
                    'dry_run': bool(dry_run),
                    'auth_path': 'android_native',
                    'station': station_info.to_dict(),
                    'requested_quality': quality,
                    'track_limit': limit_val,
                    'planned_output_dir': str(planned_dir),
                    'total': len(tracks),
                    'tracks': [t.to_dict() for t in tracks],
                    'precheck': ctx.get('precheck'),
                    'control_requests': ctx['control_requests'],
                    'media_request_count': ctx['stats']['media_request_count'],
                }

            out_dir = _resolve_batch_output_dir(out)
            _, cert_info = self._ensure_run_certificate(ctx)
            _log.info(
                'radio: tracks station {} ({}) -> fetched {} track(s) -> {}',
                station_info.station_id,
                station_info.name or 'untitled',
                len(tracks),
                out_dir,
            )
            succeeded: list[dict] = []
            failed: list[dict] = []
            local_used_names: set[str] = used_names if used_names is not None else set()
            lease_summary = None
            station_url = station_info.url or f'https://music.apple.com/{station_info.storefront}/station/{station_info.station_id}'
            try:
                if tracks:
                    self._start_lease(ctx)
                station_playlist_naming = name_template is None and playlist_name_template is not None
                station_template = playlist_name_template if (name_template is None and playlist_name_template is not None) else effective_template
                is_default_layout = (out is None) if default_dir_layout is None else bool(default_dir_layout)
                station_needs_stream = any(
                    template_uses_deferred_fields(tmpl)
                    for tmpl in (dir_template, playlist_dir_template, station_template)
                )
                station_dir_tmpl = _effective_dir_template(
                    'playlist',
                    is_default=is_default_layout,
                    dir_template=dir_template,
                    playlist_dir_template=playlist_dir_template,
                    playlist_name=station_info.name if station_playlist_naming else None,
                )
                station_group_key = _dir_group_key(
                    None,
                    'playlist',
                    collection_id=station_info.station_id,
                    playlist_name=station_info.name if station_playlist_naming else None,
                )
                station_dir_group_tags: dict[tuple[Any, ...], tuple[str, str]] = {}
                station_prefetched: dict[int, _PrefetchedTrackStream] = {}
                if template_uses_stream_fields(station_dir_tmpl) and len(tracks) > 1:
                    station_probe_items = [
                        (
                            pos,
                            StoreLink(
                                kind='music-video' if tr.kind in ('music-video', 'music-videos') else 'song',
                                resource_id=tr.adam_id,
                                storefront=station_info.storefront,
                                url=station_url,
                                track_id=tr.adam_id,
                            ),
                            tr.adam_id,
                            station_group_key,
                            True,
                        )
                        for pos, tr in enumerate(tracks, 1)
                    ]
                    station_dir_group_tags, station_prefetched = self._prefetch_dir_group_tags(
                        ctx,
                        station_probe_items,
                        quality=quality,
                        quality_priority=(),
                        video_quality=video_quality,
                        song_concurrency=1,
                        lease=lease,
                    )
                for pos, track in enumerate(tracks, 1):
                    self._renew_lease_if_needed(ctx)
                    station_resolved: list[Path] = []
                    station_resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None
                    if station_needs_stream:
                        target = out_dir

                        def _resolve_station_target(
                            codec_tag: str,
                            quality_tag: str,
                            resolved_track: CatalogTrack | None = None,
                        ) -> Path:
                            naming_track = resolved_track if resolved_track is not None else track
                            dir_codec, dir_quality = (
                                station_dir_group_tags.get(station_group_key, (codec_tag, quality_tag))
                                if station_group_key is not None
                                else (codec_tag, quality_tag)
                            )
                            t_dir = _track_output_dir(
                                out_dir, naming_track, 'playlist',
                                is_default=is_default_layout, dir_template=dir_template,
                                playlist_dir_template=playlist_dir_template,
                                disc_dir_template=disc_dir_template,
                                playlist_name=station_info.name if station_playlist_naming else None,
                                codec=dir_codec, quality=dir_quality,
                                explicit_tag=explicit_tag, clean_tag=clean_tag,
                                apple_master_tag=apple_master_tag,
                            )
                            resolved = _unique_batch_target(
                                t_dir, naming_track, station_template, local_used_names,
                                playlist_index=pos if station_playlist_naming else None,
                                playlist_name=station_info.name if station_playlist_naming else None,
                                codec=codec_tag, quality=quality_tag,
                                explicit_tag=explicit_tag, clean_tag=clean_tag,
                                apple_master_tag=apple_master_tag,
                            )
                            station_resolved.append(resolved)
                            return resolved

                        station_resolver = _resolve_station_target
                        _log.info(
                            'track {}/{}: id={}{}',
                            pos,
                            len(tracks),
                            track.adam_id,
                            f' title={track.title!r}' if track.title else '',
                        )
                    else:
                        target = _unique_batch_target(
                            _track_output_dir(
                                out_dir, track, 'playlist',
                                is_default=is_default_layout, dir_template=dir_template,
                                playlist_dir_template=playlist_dir_template,
                                disc_dir_template=disc_dir_template,
                                playlist_name=station_info.name if station_playlist_naming else None,
                                explicit_tag=explicit_tag, clean_tag=clean_tag,
                                apple_master_tag=apple_master_tag,
                            ),
                            track, station_template, local_used_names,
                            playlist_index=pos if station_playlist_naming else None,
                            playlist_name=station_info.name if station_playlist_naming else None,
                            explicit_tag=explicit_tag, clean_tag=clean_tag,
                            apple_master_tag=apple_master_tag,
                        )
                        _log.info(
                            'track {}/{}: id={}{} -> {}',
                            pos,
                            len(tracks),
                            track.adam_id,
                            f' title={track.title!r}' if track.title else '',
                            target,
                        )
                    track_link = StoreLink(
                        kind='music-video' if track.kind in ('music-video', 'music-videos') else 'song',
                        resource_id=track.adam_id,
                        storefront=station_info.storefront,
                        url=station_url,
                        track_id=track.adam_id,
                    )
                    try:
                        result = self._execute_single_track(
                            ctx,
                            link=track_link,
                            adam_id=track.adam_id,
                            quality=quality,
                            target=target,
                            overwrite=overwrite,
                            track_meta=track,
                            embed_metadata=embed_metadata,
                            outputs=MediaOutputs().enabled(lyrics=fetch_lyrics, artwork=embed_artwork, sidecars=False),
                            artwork_size=artwork_size,
                            artwork_format=artwork_format,
                            faststart=faststart,
                            concurrency=concurrency_val,
                            video_quality=video_quality,
                            target_resolver=station_resolver,
                            prefetched=station_prefetched.get(pos),
                        )
                        succeeded.append({
                            'index': pos,
                            'adam_id': track.adam_id,
                            'title': track.title,
                            'output': result['output'],
                            'bytes': result['bytes'],
                            'variant': result['variant'],
                            'key_uri': result['key_uri'],
                            'metadata_applied': result['metadata_applied'],
                            'artwork_embedded': result['artwork_embedded'],
                            'lyrics_status': result['lyrics_status'],
                            'faststart': result['faststart'],
                        })
                    except Exception as exc:  # noqa: BLE001
                        _log.error(
                            'track {}/{} failed (id={}): {}',
                            pos,
                            len(tracks),
                            track.adam_id,
                            exc,
                        )
                        failed.append({
                            'index': pos,
                            'adam_id': track.adam_id,
                            'title': track.title,
                            'output': str(station_resolved[-1]) if station_resolved else str(target),
                            'error_type': type(exc).__name__,
                            'error': str(exc),
                        })
            finally:
                lease_summary = self._stop_lease(ctx)
            _log.info(
                'radio tracks done: {}/{} succeeded, {} failed (dir={})',
                len(succeeded),
                len(tracks),
                len(failed),
                out_dir,
            )
            return {
                'mode': 'radio',
                'kind': 'station',
                'station_type': 'tracks',
                'auth_path': 'android_native',
                'station_id': station_info.station_id,
                'station_name': station_info.name,
                'storefront': station_info.storefront,
                'is_live': False,
                'quality': quality,
                'name_template': effective_template,
                'output_dir': str(out_dir),
                'total': len(tracks),
                'succeeded_count': len(succeeded),
                'failed_count': len(failed),
                'succeeded': succeeded,
                'failed': failed,
                'concurrency': concurrency_val,
                'precheck': ctx.get('precheck'),
                'lease': lease_summary,
                'control_requests': ctx['control_requests'],
                'media_request_count': ctx['stats']['media_request_count'],
                'fps_cert': cert_info,
            }

        # Stream-based stations (VOD episodes, live linear radio, video episodes/broadcasts).
        asset = fetch_radio_play_asset(
            http, station_info.play_params, api_token, mut, user_agent=ua
        )
        resolved = resolve_radio_playlist(
            http,
            asset.hls_url,
            quality=quality,
            video_quality=video_quality,
            prefer_video=station_info.is_video,
            headers={'User-Agent': ua},
        )
        is_video = bool(resolved.is_video or station_info.is_video)
        from urllib.parse import urljoin as _urljoin
        ext = '.mp4' if is_video else '.m4a'
        default_name = sanitize_filename(station_info.name or station_info.station_id) + ext
        if out is None:
            if used_names is not None:
                target = _unique_station_target(Path('.'), default_name, station_info.station_id, used_names)
            else:
                target = Path(default_name)
        elif _is_directory_output(out) or used_names is not None:
            target_dir = Path(out).expanduser()
            if used_names is not None:
                target = _unique_station_target(target_dir, default_name, station_info.station_id, used_names)
            else:
                target = target_dir / default_name
        else:
            target = Path(out)

        if list_variants or dry_run:
            peeked_playlist = resolved.direct_playlist
            if peeked_playlist is None and resolved.media_url:
                try:
                    pl_resp = http(
                        resolved.media_url,
                        b'',
                        {'User-Agent': ua, 'Accept': '*/*'},
                        'GET',
                    )
                    if pl_resp.status == 200 and pl_resp.body:
                        parsed_peek = parse_radio_media_playlist(
                            pl_resp.body.decode('utf-8', errors='replace'),
                            resolved.media_url,
                        )
                        if parsed_peek.segments or parsed_peek.endlist:
                            peeked_playlist = parsed_peek
                except Exception as exc:  # noqa: BLE001
                    _log.debug('radio inspect playlist peek skipped: {}', exc)
            if peeked_playlist is not None:
                detected_vod = bool(peeked_playlist.endlist)
            else:
                detected_vod = (station_type == 'episode') or (not station_info.is_live)
            planned_duration = (
                duration_val
                if duration_val is not None
                else (None if detected_vod else DEFAULT_RADIO_DURATION)
            )
            serialized_variants = [
                {
                    'bandwidth': v.bandwidth,
                    'codecs': v.codecs,
                    'audio': v.audio,
                    'resolution': v.resolution,
                    'describe': v.describe(),
                    'uri': _urljoin(asset.hls_url, v.uri),
                }
                for v in resolved.variants
            ]
            serialized_audio = [
                {
                    'group_id': r.group_id,
                    'name': r.name,
                    'language': r.language,
                    'channels': r.channels,
                    'default': r.default,
                    'uri': _urljoin(asset.hls_url, r.uri),
                }
                for r in resolved.audio_renditions
            ]
            serialized_subtitles = [
                {
                    'group_id': r.group_id,
                    'name': r.name,
                    'language': r.language,
                    'default': r.default,
                    'forced': r.forced,
                    'characteristics': r.characteristics,
                    'uri': _urljoin(asset.hls_url, r.uri),
                }
                for r in resolved.subtitle_renditions
            ]
            if resolved.selected_variant is not None:
                selected_variant_dict: dict[str, Any] = {
                    'bandwidth': resolved.selected_variant.bandwidth,
                    'codecs': resolved.selected_variant.codecs,
                    'audio': resolved.selected_variant.audio,
                    'resolution': resolved.selected_variant.resolution,
                    'describe': resolved.describe,
                    'uri': resolved.media_url,
                }
            else:
                selected_variant_dict = {
                    'bandwidth': 0,
                    'codecs': '',
                    'audio': '',
                    'resolution': '',
                    'describe': resolved.describe,
                    'uri': resolved.media_url,
                }
            result_inspect: dict[str, Any] = {
                'mode': 'list-variants' if list_variants else 'dry-run',
                'kind': 'station',
                'station_type': station_type,
                'is_vod': detected_vod,
                'is_video': is_video,
                'is_dual_track': resolved.is_dual_track,
                'is_direct_media': resolved.is_direct_media,
                'is_geoblocked': is_geoblocked_radio_url(resolved.media_url),
                'has_drm': asset.has_drm,
                'dry_run': bool(dry_run),
                'auth_path': 'android_native',
                'station': station_info.to_dict(),
                'key_server_url': asset.key_server_url,
                'cert_url': asset.cert_url,
                'hls_url': asset.hls_url,
                'requested_quality': quality,
                'requested_video_quality': video_quality if is_video else None,
                'duration_requested': planned_duration,
                'planned_output': str(target),
                'selected_variant': selected_variant_dict,
                'variants': serialized_variants,
                'precheck': ctx.get('precheck'),
                'control_requests': ctx['control_requests'],
                'media_request_count': ctx['stats']['media_request_count'],
            }
            if peeked_playlist is not None:
                result_inspect['playlist_segments'] = len(peeked_playlist.segments)
                result_inspect['playlist_duration_sec'] = round(
                    sum(seg.duration for seg in peeked_playlist.segments), 3
                )
            if serialized_audio:
                result_inspect['audio_renditions'] = serialized_audio
            if serialized_subtitles:
                result_inspect['subtitle_renditions'] = serialized_subtitles
            if resolved.is_dual_track and resolved.selected_audio_rendition is not None:
                result_inspect['selected_audio_rendition'] = {
                    'group_id': resolved.selected_audio_rendition.group_id,
                    'name': resolved.selected_audio_rendition.name,
                    'uri': resolved.audio_url,
                }
            return result_inspect

        cert_der: bytes | None = None
        if not asset.has_drm:
            cert_info = {'source': 'none', 'reason': 'clear-stream'}
        elif cert_path is not None or asset.cert_url == FPS_CERT_URL:
            cert_der, cert_info = self._ensure_run_certificate(ctx)
        else:
            safe_id = sanitize_filename(station_info.station_id)
            cached_radio_cert = self._path(f'radio_cert_{safe_id}.der')
            if cached_radio_cert.is_file():
                cert_der = cached_radio_cert.read_bytes()
                cert_info = {'source': 'cache', 'path': str(cached_radio_cert)}
            else:
                cert_der = fetch_radio_certificate(http, asset.cert_url, user_agent=ua)
                _write_bytes_atomic(cached_radio_cert, cert_der)
                cert_info = {'source': 'fetched', 'path': str(cached_radio_cert)}

        track_meta: TrackMetadata | None = None
        artwork_embedded = False
        if embed_metadata:
            art_bytes = None
            art_mime = ''
            if embed_artwork and station_info.artwork_url:
                try:
                    art_res = fetch_artwork(
                        http,
                        station_info.artwork_url,
                        size=artwork_size,
                        artwork_format=artwork_format,
                    )
                    if art_res is not None:
                        art_bytes, art_mime = art_res
                        artwork_embedded = bool(art_bytes)
                except Exception as exc:  # noqa: BLE001
                    _log.debug('radio artwork fetch skipped: {}', exc)
            track_meta = station_info.to_track_metadata(artwork=art_bytes, artwork_mime=art_mime)

        subtitle_tracks: list[dict[str, Any]] = []
        if resolved.subtitle_renditions:
            for rendition in resolved.subtitle_renditions:
                subtitle_tracks.append({
                    'url': _urljoin(asset.hls_url, rendition.uri),
                    'language': rendition.language,
                    'name': rendition.name,
                    'default': rendition.default,
                    'forced': rendition.forced,
                })

        if resolved.is_dual_track:
            rec = record_radio_dual_stream(
                http,
                client,
                session,
                resolved.media_url,
                resolved.audio_url,
                cert_der,
                target,
                duration=duration_val,
                key_server_url=asset.key_server_url,
                event=event,
                headers={'User-Agent': ua},
                overwrite=overwrite,
                metadata=track_meta,
                faststart=faststart,
                concurrency=concurrency_val,
                station_id=station_info.station_id,
                key_server_query_parameters=asset.key_server_query_parameters,
                muxer=ctx.get('muxer_backend', resolve_muxer(muxer)),
                subtitle_tracks=subtitle_tracks,
                subtitles=subtitles_mode,
            )
        else:
            rec = record_radio_stream(
                http,
                client,
                session,
                resolved.media_url,
                cert_der,
                target,
                duration=duration_val,
                key_server_url=asset.key_server_url,
                event=event,
                headers={'User-Agent': ua},
                overwrite=overwrite,
                metadata=track_meta,
                faststart=faststart,
                concurrency=concurrency_val,
                station_id=station_info.station_id,
                key_server_query_parameters=asset.key_server_query_parameters,
                initial_playlist=resolved.direct_playlist,
            )
            if subtitle_tracks:
                sub_max_duration = (
                    float(rec['duration_recorded'])
                    if (duration_val is not None or not rec.get('is_vod'))
                    else None
                )
                rec['subtitles'] = download_radio_subtitles(
                    http,
                    subtitle_tracks,
                    target,
                    headers={'User-Agent': ua, 'Accept': '*/*'},
                    overwrite=overwrite,
                    mode=subtitles_mode,
                    base_decode_time=rec.get('base_decode_time'),
                    media_timescale=rec.get('media_timescale'),
                    max_duration=sub_max_duration,
                    concurrency=concurrency_val,
                )
        actual_info = inspect_mp4_artifact(target)
        _log.info(
            'radio: wrote {} ({}, {:.1f}s, {} segs, {} key(s))',
            rec['output'],
            format_bytes(int(rec['bytes'])),
            float(rec['duration_recorded']),
            int(rec['segments_recorded']),
            len(rec['key_uris']),
        )
        return {
            'mode': 'radio',
            'kind': 'station',
            'station_type': station_type,
            'is_video': is_video,
            'is_vod': bool(rec.get('is_vod', False)),
            'is_dual_track': resolved.is_dual_track,
            'is_geoblocked': is_geoblocked_radio_url(resolved.media_url),
            'has_drm': asset.has_drm,
            'auth_path': 'android_native',
            'station_id': station_info.station_id,
            'station_name': station_info.name,
            'storefront': station_info.storefront,
            'is_live': station_info.is_live,
            'key_server_url': asset.key_server_url,
            'output': rec['output'],
            'bytes': rec['bytes'],
            'quality': quality,
            'variant': resolved.describe,
            'duration_requested': rec['duration_requested'],
            'duration_recorded': rec['duration_recorded'],
            'segments_recorded': rec['segments_recorded'],
            'key_uris': rec['key_uris'],
            'key_rotations': rec['key_rotations'],
            'polls': rec['polls'],
            'subtitles': rec.get('subtitles', []),
            'subtitles_mode': subtitles_mode,
            'metadata_applied': bool(embed_metadata),
            'artwork_embedded': artwork_embedded,
            'faststart': bool(faststart),
            'verification': {'actual': actual_info, 'warnings': []},
            'precheck': ctx.get('precheck'),
            'control_requests': ctx['control_requests'],
            'media_request_count': ctx['stats']['media_request_count'],
            'fps_cert': cert_info,
        }

    def run_batch(self, urls: list[str] | tuple[str, ...], quality: str = 'alac',
                  out: str | None = None, *, store_state=None,
                  source: str = 'subplayback', session_path=None,
                  cert_path=None, tracks: str | None = None,
                  overwrite: bool = False, name_template: str | None = None,
                  skip_existing: bool = True,
                  playlist_name_template: str | None = None,
                  dir_template: str | None = None,
                  playlist_dir_template: str | None = None,
                  disc_dir_template: str | None = None,
                  explicit_tag: str = DEFAULT_EXPLICIT_TAG,
                  clean_tag: str = DEFAULT_CLEAN_TAG,
                  apple_master_tag: str = DEFAULT_APPLE_MASTER_TAG,
                  default_dir_layout: bool | None = None,
                  embed_metadata: bool = True, embed_artwork: bool = True,
                  artwork_size: int = DEFAULT_ARTWORK_SIZE,
                  artwork_format: str = DEFAULT_ARTWORK_FORMAT,
                  fetch_lyrics: bool = True, media_user_token: str | None = None,
                  lyrics_format: str = 'lrc', save_sidecars: bool = True,
                  media_outputs: MediaOutputs = MediaOutputs(),
                  alac_repair: bool = True, ffmpeg_verify: bool = False,
                  faststart: bool = True,
                  concurrency: int = DEFAULT_CONCURRENCY,
                  relogin: bool = False, email: str | None = None,
                  password_file=None, password_provider=None,
                  two_factor=None,
                  skip_precheck: bool = False,
                  lease: bool = False,
                  video_quality: str = 'best',
                  duration: float | None = None,
                  track_limit: int = DEFAULT_RADIO_TRACK_LIMIT,
                  quality_priority: tuple[str, ...] | None = None,
                  save_playlist: bool = False,
                  muxer: str = 'none',
                  progressive: bool = True,
                  resume: bool = True,
                  song_concurrency: int = 4,
                  subtitles: str = 'sidecar',
                  fsync: bool = True) -> dict:
        """Process multiple media URLs under shared session/lease state and return a summary."""
        quality = validate_quality(quality)
        video_quality = validate_video_quality(video_quality)
        concurrency = validate_concurrency(concurrency)
        song_concurrency = validate_concurrency(song_concurrency)
        artwork_format = validate_artwork_format(artwork_format)
        duration_val = validate_radio_duration(duration) if duration is not None else None
        limit_val = validate_radio_track_limit(track_limit)
        subtitles_mode = validate_subtitles_mode(subtitles)
        if name_template is not None:
            validate_name_template(name_template)
        if playlist_name_template is not None:
            validate_name_template(playlist_name_template)
        if dir_template is not None:
            validate_dir_template(dir_template)
        if playlist_dir_template is not None:
            validate_dir_template(playlist_dir_template)
        if disc_dir_template is not None:
            disc_dir_template = validate_disc_dir_template(disc_dir_template)
        explicit_tag = validate_template_tag(explicit_tag, option='explicit_tag')
        clean_tag = validate_template_tag(clean_tag, option='clean_tag')
        apple_master_tag = validate_template_tag(apple_master_tag, option='apple_master_tag')
        effective_template = DEFAULT_NAME_TEMPLATE if name_template is None else name_template
        url_list = [u.strip() for u in (urls or ()) if isinstance(u, str) and u.strip()]
        if not url_list:
            raise ConfigError('at least one URL is required for batch run')
        if tracks is not None:
            parse_track_selection(tracks)
        out_dir = _resolve_batch_output_dir(out)
        is_default_layout = (out is None) if default_dir_layout is None else bool(default_dir_layout)
        ctx = self._prepare_run_context(
            store_state=store_state, source=source,
            session_path=session_path, cert_path=cert_path,
            relogin=relogin, email=email,
            password_file=password_file, password_provider=password_provider,
            two_factor=two_factor,
            skip_precheck=skip_precheck,
            lease=lease,
        )
        ctx['lyrics_format'] = lyrics_format
        ctx['media_outputs'] = media_outputs.enabled(
            lyrics=fetch_lyrics, artwork=embed_artwork, sidecars=save_sidecars,
        )
        ctx['alac_repair'] = bool(alac_repair)
        ctx['ffmpeg_verify'] = bool(ffmpeg_verify)
        ctx['quality_priority'] = validate_quality_priority(quality_priority)
        ctx['save_playlist'] = bool(save_playlist)
        ctx['muxer'] = str(muxer or 'none').strip().lower()
        ctx['muxer_backend'] = resolve_muxer(ctx['muxer'])
        ctx['progressive'] = bool(progressive)
        ctx['resume'] = bool(resume)
        ctx['fsync'] = bool(fsync)
        if media_user_token:
            ctx['media_user_token'] = media_user_token
            ctx['media_user_token_source'] = 'explicit'

        succeeded: list[dict] = []
        failed: list[dict] = []
        skipped: list[dict] = []
        completed: list[dict] = []
        collections: list[dict] = []
        queue: list[tuple[StoreLink, str, CatalogTrack | None, str]] = []
        queue_dirs: list[Path] = []
        queue_kinds: list[str] = []
        queue_playlists: list[str] = []
        queue_playlist_indices: list[int | None] = []
        queue_collection_indices: list[int | None] = []
        playlist_collections: dict[int, CatalogCollection] = {}
        station_links: list[StoreLink] = []
        parsed_links: list[StoreLink] = []
        batch_needs_stream_tags = any(
            template_uses_deferred_fields(tmpl)
            for tmpl in (dir_template, playlist_dir_template, effective_template, playlist_name_template)
        )

        for raw_url in url_list:
            try:
                link = parse_link(raw_url)
            except Exception as exc:
                _log.error('batch input invalid ({}): {}', sanitize_url(raw_url), exc)
                failed.append({
                    'url': raw_url,
                    'adam_id': None,
                    'title': '',
                    'error_type': type(exc).__name__,
                    'error': str(exc),
                })
                continue
            parsed_links.append(link)

        all_stations = bool(parsed_links) and all(lk.kind == 'station' for lk in parsed_links) and not failed
        cert_info: dict[str, Any] | None = None
        if not all_stations:
            self._run_subscription_precheck(ctx)
            _, cert_info = self._ensure_run_certificate(ctx)

        for link in parsed_links:
            if link.kind == 'station':
                station_links.append(link)
                continue
            if _is_collection_link(link):
                try:
                    collection = self._resolve_catalog(ctx, link)
                    selected = select_tracks(collection.tracks, tracks)
                except Exception as exc:
                    _log.error('catalog resolution failed ({} {}): {}', link.kind, link.resource_id, exc)
                    failed.append({
                        'url': link.url,
                        'adam_id': link.resource_id,
                        'title': '',
                        'error_type': type(exc).__name__,
                        'error': str(exc),
                    })
                    continue
                collections.append({
                    **collection.to_dict(),
                    'selected_tracks': len(selected),
                })
                col_idx = len(collections) - 1
                if collection.kind == 'playlist' and selected:
                    playlist_collections[col_idx] = collection
                _log.info(
                    'catalog: {} {} ({}) -> {}/{} tracks via {}',
                    collection.kind,
                    collection.resource_id,
                    collection.title or 'untitled',
                    len(selected),
                    len(collection.tracks),
                    collection.source,
                )
                for col_pos, track in enumerate(selected, 1):
                    track_link = StoreLink(
                        kind='music-video' if track.kind in ('music-video', 'music-videos') else 'song',
                        resource_id=track.adam_id,
                        storefront=collection.storefront,
                        url=link.url,
                        track_id=track.adam_id,
                    )
                    queue.append((track_link, track.adam_id, track, track.kind))
                    queue_kinds.append(collection.kind)
                    queue_playlists.append(collection.title if collection.kind == 'playlist' else '')
                    queue_playlist_indices.append(col_pos if collection.kind == 'playlist' else None)
                    queue_collection_indices.append(col_idx)
                    if not batch_needs_stream_tags:
                        queue_dirs.append(
                            _track_output_dir(
                                out_dir, track, collection.kind,
                                is_default=is_default_layout, dir_template=dir_template,
                                playlist_dir_template=playlist_dir_template,
                                disc_dir_template=disc_dir_template,
                                playlist_name=collection.title if collection.kind == 'playlist' else None,
                                explicit_tag=explicit_tag, clean_tag=clean_tag,
                                apple_master_tag=apple_master_tag,
                            )
                        )
                if collection.kind == 'playlist' and selected and not batch_needs_stream_tags:
                    playlist_cover = _write_collection_cover(
                        _track_output_dir(
                            out_dir, selected[0], collection.kind,
                            is_default=is_default_layout, dir_template=dir_template,
                            playlist_dir_template=playlist_dir_template,
                            disc_dir_template=disc_dir_template,
                            playlist_name=collection.title,
                            explicit_tag=explicit_tag, clean_tag=clean_tag,
                            apple_master_tag=apple_master_tag,
                        ),
                        collection, ctx, artwork_size=artwork_size,
                        artwork_format=artwork_format, overwrite=overwrite,
                    )
                    if playlist_cover:
                        for previous in collections[:-1]:
                            if previous.get('artwork_sidecar') == playlist_cover:
                                previous.pop('artwork_sidecar', None)
                        collections[-1]['artwork_sidecar'] = playlist_cover
            else:
                adam_id = link.track_id or link.resource_id
                single_kind = 'music-video' if link.kind in ('music-video', 'music-videos') else 'song'
                single_meta = self._resolve_song_meta(ctx, link, adam_id)
                queue.append((link, adam_id, single_meta, link.kind))
                queue_kinds.append(single_kind)
                queue_playlists.append('')
                queue_playlist_indices.append(None)
                queue_collection_indices.append(None)
                if not batch_needs_stream_tags:
                    queue_dirs.append(
                        _track_output_dir(
                            out_dir,
                            single_meta if single_meta is not None else CatalogTrack(adam_id=adam_id, kind=single_kind),
                            single_kind,
                            is_default=is_default_layout,
                            dir_template=dir_template,
                            playlist_dir_template=playlist_dir_template,
                            disc_dir_template=disc_dir_template,
                            explicit_tag=explicit_tag, clean_tag=clean_tag,
                            apple_master_tag=apple_master_tag,
                        )
                    )

        prefetch_pairs = [
            (track_link, adam_id)
            for (track_link, adam_id, track_meta, kind) in queue
            if track_meta is None
        ]
        if prefetch_pairs:
            self.prefetch_song_metadata(ctx, prefetch_pairs)
        used_names: set[str] = set()
        lease_summary = None
        try:
            if queue:
                self._start_lease(ctx)

            batch_group_keys: list[tuple[Any, ...] | None] = []
            batch_probe_items: list[tuple[int, StoreLink, str, tuple[Any, ...] | None, bool]] = []
            for pos, (track_link, adam_id, track_meta, _kind) in enumerate(queue, 1):
                item_kind = queue_kinds[pos - 1]
                item_playlist = item_kind == 'playlist'
                item_playlist_name = (queue_playlists[pos - 1] or None) if item_playlist else None
                item_dir_tmpl = _effective_dir_template(
                    item_kind,
                    is_default=is_default_layout,
                    dir_template=dir_template,
                    playlist_dir_template=playlist_dir_template,
                    playlist_name=item_playlist_name,
                )
                item_group_key = _dir_group_key(
                    track_meta,
                    item_kind,
                    collection_index=queue_collection_indices[pos - 1],
                    playlist_name=item_playlist_name,
                )
                batch_group_keys.append(item_group_key)
                batch_probe_items.append((
                    pos,
                    track_link,
                    adam_id,
                    item_group_key,
                    template_uses_stream_fields(item_dir_tmpl),
                ))
            batch_dir_group_tags: dict[tuple[Any, ...], tuple[str, str]] = {}
            batch_prefetched: dict[int, _PrefetchedTrackStream] = {}
            if batch_needs_stream_tags and len(queue) > 1:
                batch_dir_group_tags, batch_prefetched = self._prefetch_dir_group_tags(
                    ctx,
                    batch_probe_items,
                    quality=quality,
                    quality_priority=ctx.get('quality_priority', ()),
                    video_quality=video_quality,
                    song_concurrency=song_concurrency,
                    lease=lease,
                )

            # Assign duplicate names before dispatch, just as for a single collection.
            targets: list[Path] = []
            if batch_needs_stream_tags:
                targets = [out_dir] * len(queue)
            else:
                for index, (_, adam_id, track_meta, kind) in enumerate(queue):
                    naming_track = _batch_naming_track(track_meta, adam_id, kind)
                    item_playlist = queue_kinds[index] == 'playlist'
                    item_template = effective_template
                    if item_playlist and name_template is None:
                        item_template = playlist_name_template or DEFAULT_PLAYLIST_NAME_TEMPLATE
                    targets.append(_unique_batch_target(
                        queue_dirs[index], naming_track, item_template, used_names,
                        playlist_index=queue_playlist_indices[index] if item_playlist else None,
                        playlist_name=(queue_playlists[index] or None) if item_playlist else None,
                        explicit_tag=explicit_tag, clean_tag=clean_tag,
                        apple_master_tag=apple_master_tag,
                    ))
            if overwrite and not batch_needs_stream_tags:
                ctx['cover_positions'] = {path: pos for pos, path in enumerate(targets)}

            def _run_queue_item(pos, track_link, adam_id, track_meta, kind, *, reserve):
                self._renew_lease_if_needed(ctx)
                title = track_meta.title if track_meta is not None else ''
                item_kind = queue_kinds[pos - 1]
                item_playlist = item_kind == 'playlist'
                target = targets[pos - 1]
                item_group_key = batch_group_keys[pos - 1]
                resolved_holder: list[Path] = []
                resolver: Callable[[str, str, CatalogTrack | None], Path] | None = None
                if batch_needs_stream_tags:
                    item_template = effective_template
                    if item_playlist and name_template is None:
                        item_template = playlist_name_template or DEFAULT_PLAYLIST_NAME_TEMPLATE
                    item_playlist_name = (queue_playlists[pos - 1] or None) if item_playlist else None
                    item_playlist_index = queue_playlist_indices[pos - 1] if item_playlist else None

                    def _resolve_batch_target(
                        codec_tag: str,
                        quality_tag: str,
                        resolved_track: CatalogTrack | None = None,
                    ) -> Path:
                        naming_track = _batch_naming_track(resolved_track or track_meta, adam_id, kind)
                        dir_codec, dir_quality = (
                            batch_dir_group_tags.get(item_group_key, (codec_tag, quality_tag))
                            if item_group_key is not None
                            else (codec_tag, quality_tag)
                        )
                        t_dir = _track_output_dir(
                            out_dir, naming_track, item_kind,
                            is_default=is_default_layout, dir_template=dir_template,
                            playlist_dir_template=playlist_dir_template,
                            disc_dir_template=disc_dir_template,
                            playlist_name=item_playlist_name,
                            codec=dir_codec, quality=dir_quality,
                            explicit_tag=explicit_tag, clean_tag=clean_tag,
                            apple_master_tag=apple_master_tag,
                        )
                        with reserve(pos):
                            resolved = _unique_batch_target(
                                t_dir, naming_track, item_template, used_names,
                                playlist_index=item_playlist_index,
                                playlist_name=item_playlist_name,
                                codec=codec_tag, quality=quality_tag,
                                explicit_tag=explicit_tag, clean_tag=clean_tag,
                                apple_master_tag=apple_master_tag,
                            )
                            if overwrite:
                                ctx.setdefault('cover_positions', {})[resolved] = pos - 1
                            resolved_holder.append(resolved)
                            return resolved

                    resolver = _resolve_batch_target
                    _log.info(
                        'track {}/{}: id={}{}',
                        pos,
                        len(queue),
                        adam_id,
                        f' title={title!r}' if title else '',
                    )
                else:
                    _log.info(
                        'track {}/{}: id={}{} -> {}',
                        pos,
                        len(queue),
                        adam_id,
                        f' title={title!r}' if title else '',
                        target,
                    )
                try:
                    result = self._execute_track_with_fallback(
                        ctx, link=track_link, adam_id=adam_id,
                        quality=quality, quality_priority=ctx.get('quality_priority', ()),
                        skip_existing=skip_existing,
                        target=target,
                        overwrite=overwrite, track_meta=track_meta,
                        embed_metadata=embed_metadata,
                        artwork_size=artwork_size, artwork_format=artwork_format,
                        faststart=faststart,
                        concurrency=concurrency,
                        video_quality=video_quality,
                        write_track_cover=not item_playlist,
                        target_resolver=resolver,
                        prefetched=batch_prefetched.get(pos),
                    )
                    if result.get('skipped'):
                        return 'skip', {
                            'index': pos,
                            'url': track_link.url,
                            'adam_id': adam_id,
                            'title': title,
                            'output': result['output'],
                            'skip_reason': result.get('skip_reason', 'already_exists'),
                        }
                    return 'ok', {
                        'index': pos,
                        'url': track_link.url,
                        'adam_id': adam_id,
                        'title': title,
                        'output': result['output'],
                        'bytes': result['bytes'],
                        'variant': result['variant'],
                        'key_uri': result['key_uri'],
                        'metadata_applied': result['metadata_applied'],
                        'artwork_embedded': result['artwork_embedded'],
                        'artwork_sidecar': result.get('artwork_sidecar'),
                        'lyrics_sidecar': result.get('lyrics_sidecar'),
                        'lyrics_status': result['lyrics_status'],
                        'faststart': result['faststart'],
                    }
                except Exception as exc:
                    _log.error('track {}/{} failed (id={}): {}', pos, len(queue), adam_id, exc)
                    return 'err', {
                        'index': pos,
                        'url': track_link.url,
                        'adam_id': adam_id,
                        'title': title,
                        'output': str(resolved_holder[-1]) if resolved_holder else str(target),
                        'error_type': type(exc).__name__,
                        'error': str(exc),
                    }

            for state, payload in _run_song_jobs(
                queue, _run_queue_item, song_concurrency=song_concurrency, lease=lease,
                ordered_targets=batch_needs_stream_tags,
            ):
                if state == 'ok':
                    succeeded.append(payload)
                    completed.append(payload)
                elif state == 'skip':
                    skipped.append(payload)
                    completed.append(payload)
                else:
                    failed.append(payload)
            if batch_needs_stream_tags and playlist_collections:
                for col_idx, col_obj in playlist_collections.items():
                    col_dirs = list(dict.fromkeys(
                        Path(item['output']).parent
                        for item in completed
                        if item.get('output')
                        and 1 <= int(item.get('index') or 0) <= len(queue_collection_indices)
                        and queue_collection_indices[int(item['index']) - 1] == col_idx
                    ))
                    playlist_cover = None
                    for col_dir in col_dirs:
                        written_cover = _write_collection_cover(
                            col_dir, col_obj, ctx, artwork_size=artwork_size,
                            artwork_format=artwork_format, overwrite=overwrite,
                        )
                        if written_cover and playlist_cover is None:
                            playlist_cover = written_cover
                    if playlist_cover:
                        for previous in collections[:col_idx]:
                            if previous.get('artwork_sidecar') == playlist_cover:
                                previous.pop('artwork_sidecar', None)
                        collections[col_idx]['artwork_sidecar'] = playlist_cover
        finally:
            lease_summary = self._stop_lease(ctx)

        station_prechecks: list[dict[str, Any]] = []
        for station_link in station_links:
            try:
                station_res = self.run_radio(
                    station_link.url,
                    quality=quality,
                    out=str(out_dir),
                    duration=duration_val,
                    storefront=station_link.storefront,
                    store_state=store_state,
                    session_path=session_path,
                    cert_path=cert_path,
                    overwrite=overwrite,
                    embed_metadata=embed_metadata,
                    embed_artwork=embed_artwork and media_outputs.embed_artwork,
                    artwork_size=artwork_size,
                    artwork_format=artwork_format,
                    media_user_token=media_user_token,
                    faststart=faststart,
                    relogin=False,
                    email=email,
                    password_file=password_file,
                    password_provider=password_provider,
                    two_factor=two_factor,
                    skip_precheck=skip_precheck,
                    video_quality=video_quality,
                    concurrency=concurrency,
                    track_limit=limit_val,
                    name_template=name_template,
                    playlist_name_template=playlist_name_template,
                    dir_template=dir_template,
                    playlist_dir_template=playlist_dir_template,
                    disc_dir_template=disc_dir_template,
                    explicit_tag=explicit_tag,
                    clean_tag=clean_tag,
                    apple_master_tag=apple_master_tag,
                    default_dir_layout=is_default_layout,
                    fetch_lyrics=fetch_lyrics and media_outputs.embed_lyrics,
                    source=source,
                    lease=lease,
                    used_names=used_names,
                    muxer=muxer,
                    progressive=progressive,
                    resume=resume,
                    subtitles=subtitles_mode,
                )
                raw_ctrl = station_res.get('control_requests')
                if isinstance(ctx.get('control_requests'), list) and isinstance(raw_ctrl, list):
                    ctx['control_requests'].extend(raw_ctrl)
                ctx['stats']['media_request_count'] += int(station_res.get('media_request_count') or 0)
                if cert_info is None and isinstance(station_res.get('fps_cert'), dict):
                    cert_info = station_res.get('fps_cert')
                if isinstance(station_res.get('precheck'), dict):
                    station_prechecks.append(station_res['precheck'])
                if station_res.get('station_type') == 'tracks':
                    for item in station_res.get('succeeded') or []:
                        entry = dict(item)
                        entry.setdefault('url', station_link.url)
                        succeeded.append(entry)
                        completed.append(entry)
                    for item in station_res.get('failed') or []:
                        entry = dict(item)
                        entry.setdefault('url', station_link.url)
                        failed.append(entry)
                else:
                    raw_keys = station_res.get('key_uris')
                    first_key = raw_keys[0] if isinstance(raw_keys, list) and raw_keys else None
                    entry = {
                        'index': len(succeeded) + len(failed) + 1,
                        'url': station_link.url,
                        'adam_id': station_res.get('station_id') or station_link.resource_id,
                        'title': station_res.get('station_name') or '',
                        'output': station_res.get('output'),
                        'bytes': station_res.get('bytes'),
                        'variant': station_res.get('variant'),
                        'key_uri': first_key,
                        'metadata_applied': station_res.get('metadata_applied'),
                        'artwork_embedded': station_res.get('artwork_embedded'),
                        'lyrics_status': None,
                        'faststart': station_res.get('faststart'),
                        'station_type': station_res.get('station_type'),
                    }
                    succeeded.append(entry)
                    completed.append(entry)
            except Exception as exc:
                _log.error('station failed (id={}): {}', station_link.resource_id, exc)
                failed.append({
                    'url': station_link.url,
                    'adam_id': station_link.resource_id,
                    'title': '',
                    'error_type': type(exc).__name__,
                    'error': str(exc),
                })

        if ctx.get('precheck') is None and station_prechecks:
            ctx['precheck'] = _summarize_station_prechecks(station_prechecks)
        total_items = len(succeeded) + len(skipped) + len(failed)

        playlist_path = _write_batch_playlist(out_dir, completed, ctx)
        _log.info(
            'batch done: {}/{} succeeded, {} skipped, {} failed (dir={})',
            len(succeeded),
            total_items,
            len(skipped),
            len(failed),
            out_dir,
        )
        return {
            'mode': 'batch',
            'source': ctx['normalized_source'],
            'inputs': url_list,
            'collections': collections,
            'quality': quality,
            'name_template': effective_template,
            'output_dir': str(out_dir),
            'total': total_items,
            'succeeded_count': len(succeeded),
            'skipped_count': len(skipped),
            'failed_count': len(failed),
            'succeeded': succeeded,
            'skipped': skipped,
            'failed': failed,
            'concurrency': concurrency,
            'song_concurrency': 1 if lease else song_concurrency,
            'relogged_in': bool(ctx.get('relogged_in', False)),
            'precheck': ctx.get('precheck'),
            'lease': lease_summary,
            'playlist': playlist_path,
            'control_requests': ctx['control_requests'],
            'media_request_count': ctx['stats']['media_request_count'],
            'fps_cert': cert_info,
        }


def _run_song_jobs(items, run_item, *, song_concurrency: int, lease: bool, ordered_targets: bool):
    """Yield results in input order. Lease renewals must stay serial."""
    if lease or song_concurrency == 1 or len(items) <= 1:
        for pos, item in enumerate(items, 1):
            yield run_item(pos, *item, reserve=nullcontext)
        return

    from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait

    # Dispatch and downloads run concurrently. Only the filename reservation
    # must follow input order so collisions match the serial dry-run.
    condition = threading.Condition()
    next_pos = 1
    finished: set[int] = set()

    def advance(pos):
        nonlocal next_pos
        if pos < next_pos:
            return
        finished.add(pos)
        while next_pos in finished:
            finished.remove(next_pos)
            next_pos += 1
        condition.notify_all()

    @contextmanager
    def reserve(pos):
        with condition:
            condition.wait_for(lambda: pos <= next_pos)
            yield
            advance(pos)

    def run(pos, *item):
        try:
            return run_item(pos, *item, reserve=reserve)
        finally:
            # A failed dispatch must free its worker even if an earlier track
            # has not reached the resolver yet.
            if ordered_targets:
                with condition:
                    advance(pos)

    # Only submit work for free slots. On Ctrl+C the remaining items have
    # never entered the executor, so shutdown only waits for active tracks.
    jobs = iter(enumerate(items, 1))
    results: list[Any] = [None] * len(items)
    pending: dict[Future, int] = {}
    pool = ThreadPoolExecutor(max_workers=song_concurrency, thread_name_prefix='hiro-song')
    try:
        while True:
            while len(pending) < song_concurrency:
                job = next(jobs, None)
                if job is None:
                    break
                pos, item = job
                pending[pool.submit(run, pos, *item)] = pos
            if not pending:
                break
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                results[pending.pop(future) - 1] = future.result()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    yield from results


def _is_collection_link(link: StoreLink) -> bool:
    return (link.kind == 'album' and link.track_id is None) or link.kind in ('playlist', 'artist', 'isrc')


def _enrich_track_metadata(
    meta: TrackMetadata | None,
    track: CatalogTrack | None,
    adam_id: str,
) -> TrackMetadata | None:
    """Fill the extended AMDL-aligned tag fields that catalog and dispatch data can supply."""
    if meta is None:
        return None
    updates: dict[str, Any] = {}
    if track is not None:
        if track.isrc and not meta.isrc:
            updates['isrc'] = track.isrc
        if track.copyright and not meta.copyright:
            updates['copyright'] = track.copyright
        if track.record_label and not meta.publisher:
            updates['publisher'] = track.record_label
        if track.upc and not meta.upc:
            updates['upc'] = track.upc
        if track.artists and not meta.artists:
            updates['artists'] = track.artists
        if track.album_artists and not meta.album_artists:
            updates['album_artists'] = track.album_artists
        if track.is_compilation and not meta.compilation:
            updates['compilation'] = True
        if track.content_rating and not meta.rating:
            rating_val = 1 if track.content_rating.lower() in ('explicit', '1') else (
                2 if track.content_rating.lower() in ('clean', 'cleaned', '2') else 0
            )
            if rating_val:
                updates['rating'] = rating_val
        for meta_field, raw_id in (
            ('playlist_id', track.album_id),
            ('artist_id', track.artist_id),
            ('composer_id', track.composer_id),
            ('genre_id', track.genre_id),
            ('storefront_id', track.storefront_id),
        ):
            if not getattr(meta, meta_field) and raw_id and str(raw_id).isdigit() and int(raw_id) > 0:
                updates[meta_field] = int(raw_id)
        if track.release_date and not meta.release_time:
            updates['release_time'] = track.release_date
    for name, value in (
        ('sort_title', meta.title),
        ('sort_artist', meta.artist),
        ('sort_album', meta.album),
        ('sort_album_artist', meta.album_artist or meta.artist),
        ('sort_composer', meta.composer),
        ('performer', meta.artist),
        ('release_time', meta.release_date),
    ):
        if value and name not in updates and not getattr(meta, name):
            updates[name] = value
    if not meta.catalog_id and adam_id.isdigit() and int(adam_id) > 0:
        updates['catalog_id'] = int(adam_id)
    if not updates:
        return meta
    return replace(meta, **updates)


def _ffmpeg_decode_verify(path: Path) -> bool | None:
    """Decode the first audio track once with ffmpeg to prove the file is playable.

    Returns ``None`` when ffmpeg is unavailable or cannot be executed, so callers
    can distinguish "not checked" from a real decode failure.
    """
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        _log.info('ffmpeg verify: skipped (ffmpeg not found)')
        return None
    try:
        completed = subprocess.run(
            [ffmpeg, '-v', 'error', '-xerror', '-i', str(path),
             '-map', '0:v:0?', '-map', '0:a:0?', '-f', 'null', '-'],
            capture_output=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - host dependent
        _log.warning('ffmpeg verify: failed to run ffmpeg: {}', exc)
        return None
    stderr_lines = completed.stderr.decode('utf-8', 'replace').strip().splitlines()
    if completed.returncode != 0 or stderr_lines:
        _log.warning(
            'ffmpeg verify: decode errors: {}',
            stderr_lines[0] if stderr_lines else f'exit code {completed.returncode}',
        )
        return False
    _log.info('ffmpeg verify: decoded cleanly ({})', path)
    return True


def _is_alac_quality(quality: str, variant: Any = None) -> bool:
    if variant is not None:
        return bool(getattr(variant, 'is_alac', False))
    normalized = (quality or '').strip().lower()
    return normalized in ('alac', 'hi-res') or 'alac' in normalized


def _finalize_alac_output(
    path: Path,
    quality: str,
    ctx: dict,
    *,
    variant: Any = None,
    embed_metadata: bool = True,
) -> dict | None:
    """Scan, repair, and tag damaged ALAC escape frames in a freshly written track."""
    enabled = bool(ctx.get('alac_repair', True))
    verify_with_ffmpeg = bool(ctx.get('ffmpeg_verify', False))
    report: dict | None = None
    if enabled and _is_alac_quality(quality, variant):
        try:
            scan = scan_alac_file(path)
        except MediaError as exc:
            _log.debug('alac scan skipped ({}): {}', path, exc)
            scan = None
        if scan is not None:
            damaged = len(scan.damaged_frames)
            repaired = 0
            alac_broken_tag = ''
            if damaged:
                _log.warning('alac: {} damaged frame(s) in {}; repairing', damaged, path)
                repair_report = None
                try:
                    repair_report = repair_alac_file(path)
                    repaired = repair_report.repaired_count
                    _log.info('alac: repaired {}/{} frame(s)', repaired, damaged)
                except MediaError as exc:
                    _log.warning('alac repair failed ({}): {}', path, exc)
                alac_broken_tag = format_alac_broken_tag(
                    repair_report if repair_report is not None else scan,
                    checked_at=datetime.now(timezone.utc),
                    by='hiro',
                )
                if alac_broken_tag and embed_metadata:
                    try:
                        write_alac_broken_tag(
                            path,
                            alac_broken_tag,
                            fsync=bool(ctx.get('fsync', True)),
                        )
                    except MediaError as exc:
                        _log.warning('alac tag write failed ({}): {}', path, exc)
            report = {
                'frames': scan.total_frames,
                'escape_frames': scan.escape_frames,
                'damaged': damaged,
                'repaired': repaired,
            }
            if alac_broken_tag:
                report['alac_broken'] = alac_broken_tag
    if verify_with_ffmpeg:
        if report is None:
            report = {}
        report['ffmpeg_verified'] = _ffmpeg_decode_verify(path)
    return report


def _write_track_sidecars(
    path: Path, meta_info: dict, ctx: dict, outputs: MediaOutputs, *, overwrite: bool = False,
) -> dict:
    lyrics = _write_lyrics_sidecar(path, meta_info, ctx, outputs, overwrite=overwrite)
    cover = _write_cover_sidecar(path, meta_info, ctx, outputs, overwrite=overwrite)
    status = meta_info['lyrics_status']
    if status == 'fetched':
        status = 'sidecar' if lyrics else 'sidecar_failed'
    elif lyrics and status != 'embedded':
        status = 'sidecar'
    return {
        'lyrics_status': status,
        'lyrics_sidecar': lyrics,
        'artwork_embedded': meta_info['artwork_embedded'],
        'artwork_sidecar': cover,
    }


def _write_lyrics_sidecar(
    path: Path, meta_info: dict, ctx: dict, outputs: MediaOutputs | None = None, *, overwrite: bool = False,
) -> str | None:
    """Write a lyrics sidecar (txt/lrc/ttml) next to ``path`` when requested."""
    if not (outputs or _media_outputs(ctx)).lyrics_sidecar:
        return None
    ttml = str(meta_info.get('lyrics_ttml') or '')
    if not ttml:
        return None
    lyrics_format = str(meta_info.get('lyrics_format') or 'plain')
    try:
        name = lyrics_sidecar_name(str(path), lyrics_format)
        content = render_lyrics(ttml, lyrics_format, translation=True, transliteration=True)
    except ValueError as exc:
        _log.warning('lyrics sidecar skipped: {}', exc)
        return None
    if not content:
        return None
    sidecar = path.with_name(name)
    try:
        payload = content if content.endswith('\n') else content + '\n'
        with sidecar.open('w' if overwrite else 'x', encoding='utf-8') as handle:
            handle.write(payload)
            handle.flush()
            if bool(ctx.get('fsync', True)):
                os.fsync(handle.fileno())
    except FileExistsError:
        _log.info('lyrics sidecar exists; keeping existing file ({})', sidecar)
        return None
    except OSError as exc:
        _log.warning('lyrics sidecar write failed ({}): {}', sidecar, exc)
        return None
    _log.info('lyrics sidecar: {}', sidecar)
    return str(sidecar)


def _cover_sidecar_extension(mime: str) -> str:
    """Map a cover image MIME type to a file extension."""
    return {'image/png': '.png', 'image/webp': '.webp'}.get((mime or '').lower(), '.jpg')


def _write_cover_sidecar(
    path: Path, meta_info: dict, ctx: dict, outputs: MediaOutputs | None = None, *, overwrite: bool = False,
) -> str | None:
    """Write a ``cover.<ext>`` sidecar next to ``path`` from cached cover bytes."""
    if not (outputs or _media_outputs(ctx)).artwork_sidecar:
        return None
    data = meta_info.get('artwork_bytes')
    if not data:
        return None
    sidecar = path.with_name('cover' + _cover_sidecar_extension(str(meta_info.get('artwork_mime') or '')))
    try:
        # Exclusive creation protects existing files even across processes.
        # Only explicit replacement needs to honor the input order.
        with _run_lock(ctx, 'cover_write_lock') if overwrite else nullcontext():
            if overwrite:
                position = ctx.get('cover_positions', {}).get(path, 0)
                written = ctx.setdefault('written_cover_positions', {})
                if written.get(sidecar, -1) > position:
                    return None
            with sidecar.open('wb' if overwrite else 'xb') as handle:
                handle.write(data)
                handle.flush()
                if bool(ctx.get('fsync', True)):
                    os.fsync(handle.fileno())
            if overwrite:
                written[sidecar] = position
    except FileExistsError:
        _log.info('cover sidecar exists; keeping existing file ({})', sidecar)
        return None
    except OSError as exc:
        _log.warning('cover sidecar write failed ({}): {}', sidecar, exc)
        return None
    _log.info('cover sidecar: {}', sidecar)
    return str(sidecar)


def _write_collection_cover(
    collection_dir: Path,
    collection: CatalogCollection,
    ctx: dict,
    *,
    artwork_size: int = DEFAULT_ARTWORK_SIZE,
    artwork_format: str = DEFAULT_ARTWORK_FORMAT,
    overwrite: bool = False,
) -> str | None:
    """Write a single collection ``cover.<ext>`` sidecar from the collection's own artwork.

    Playlist covers are written once per collection directory; a collection without
    its own artwork writes no cover (no per-track fallback).
    """
    if not _media_outputs(ctx).artwork_sidecar:
        return None
    artwork_url = str(getattr(collection, 'artwork_url', '') or '')
    if not artwork_url:
        return None
    try:
        cached = fetch_artwork_cached(
            COVER_CACHE,
            ctx['traced_http'],
            artwork_url,
            size=artwork_size,
            max_width=int(getattr(collection, 'artwork_width', 0) or 0),
            max_height=int(getattr(collection, 'artwork_height', 0) or 0),
            artwork_format=artwork_format,
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning('collection artwork fetch failed: {}', exc)
        return None
    if not cached:
        return None
    data, mime = cached
    sidecar = Path(collection_dir) / ('cover' + _cover_sidecar_extension(mime))
    try:
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        with sidecar.open('wb' if overwrite else 'xb') as handle:
            handle.write(data)
            handle.flush()
            if bool(ctx.get('fsync', True)):
                os.fsync(handle.fileno())
    except FileExistsError:
        _log.info('collection cover sidecar exists; keeping existing file ({})', sidecar)
        return None
    except OSError as exc:
        _log.warning('collection cover sidecar write failed ({}): {}', sidecar, exc)
        return None
    _log.info('playlist cover sidecar: {}', sidecar)
    return str(sidecar)


def _write_batch_playlist(out_dir: Path, succeeded: list[dict], ctx: dict) -> str | None:
    """Write a ``playlist.m3u8`` listing downloaded tracks when ``save_playlist`` is set."""
    if not bool(ctx.get('save_playlist', False)):
        return None
    entries: list[tuple[str, str]] = []
    for item in succeeded:
        output = item.get('output') if isinstance(item, dict) else None
        if not output:
            continue
        output_path = Path(str(output))
        try:
            rel_path = output_path.resolve().relative_to(Path(out_dir).resolve())
        except ValueError:
            rel_path = Path(output_path.name)
        title = str(item.get('title') or Path(str(output)).stem)
        entries.append((title, str(rel_path).replace(os.sep, '/')))
    if not entries:
        return None
    playlist = Path(out_dir) / 'playlist.m3u8'
    lines = ['#EXTM3U']
    for title, rel in entries:
        lines.append(f'#EXTINF:-1,{title}')
        lines.append(rel)
    try:
        playlist.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    except OSError as exc:
        _log.warning('playlist export failed ({}): {}', playlist, exc)
        return None
    _log.info('playlist export: {} ({} track(s))', playlist, len(entries))
    return str(playlist)


def _quality_candidates(quality: str, quality_priority=None) -> list[str]:
    """Return the ordered, de-duplicated quality fallback chain."""
    candidates: list[str] = []
    for candidate in (quality, *(tuple(quality_priority or ()))):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates or [quality]


def lossless_mismatch_warning(requested_quality: str, actual_codec: str | None) -> str | None:
    """Return a warning when a lossless request resolved to a lossy codec (anti fake-lossless)."""
    if requested_quality not in ('alac', 'hi-res'):
        return None
    codec = (actual_codec or '').lower()
    if not codec or 'alac' in codec:
        return None
    lossy = ('aac', 'mp4a', 'ac-3', 'ec-3', 'atmos', 'opus', 'mp3')
    if any(tag in codec for tag in lossy):
        return f'requested {requested_quality} but resolved codec {actual_codec!r} is lossy'
    return None


def _merge_catalog_tracks(primary: CatalogTrack | None, fallback: CatalogTrack | None) -> CatalogTrack | None:
    if primary is None:
        return fallback
    if fallback is None:
        return primary
    is_compilation = primary.is_compilation or fallback.is_compilation
    return CatalogTrack(
        adam_id=primary.adam_id or fallback.adam_id,
        title=primary.title or fallback.title,
        track_number=primary.track_number if primary.track_number is not None else fallback.track_number,
        disc_number=primary.disc_number if primary.disc_number is not None else fallback.disc_number,
        kind=primary.kind or fallback.kind,
        artist=primary.artist or fallback.artist,
        album=primary.album or fallback.album,
        album_artist=primary.album_artist or fallback.album_artist,
        release_date=primary.release_date or fallback.release_date,
        genre=primary.genre or fallback.genre,
        composer=primary.composer or fallback.composer,
        track_total=primary.track_total if primary.track_total is not None else fallback.track_total,
        disc_total=primary.disc_total if primary.disc_total is not None else fallback.disc_total,
        artwork_url=primary.artwork_url or fallback.artwork_url,
        artwork_width=primary.artwork_width or fallback.artwork_width,
        artwork_height=primary.artwork_height or fallback.artwork_height,
        has_lyrics=primary.has_lyrics or fallback.has_lyrics,
        isrc=primary.isrc or fallback.isrc,
        duration_ms=primary.duration_ms if primary.duration_ms is not None else fallback.duration_ms,
        sample_rate=primary.sample_rate if primary.sample_rate is not None else fallback.sample_rate,
        bit_rate=primary.bit_rate if primary.bit_rate is not None else fallback.bit_rate,
        playlist_index=primary.playlist_index if primary.playlist_index is not None else fallback.playlist_index,
        copyright=primary.copyright or fallback.copyright,
        record_label=primary.record_label or fallback.record_label,
        upc=primary.upc or fallback.upc,
        content_rating=primary.content_rating or fallback.content_rating,
        album_id=primary.album_id or fallback.album_id,
        artist_id=primary.artist_id or fallback.artist_id,
        composer_id=primary.composer_id or fallback.composer_id,
        genre_id=primary.genre_id or fallback.genre_id,
        storefront_id=primary.storefront_id or fallback.storefront_id,
        album_release_date=primary.album_release_date or fallback.album_release_date,
        artists=primary.artists or fallback.artists,
        album_artists=() if is_compilation else (primary.album_artists or fallback.album_artists),
        is_compilation=is_compilation,
        is_apple_digital_master=primary.is_apple_digital_master or fallback.is_apple_digital_master,
        album_content_rating=(
            primary.album_content_rating
            if primary.album_content_rating is not None
            else fallback.album_content_rating
        ),
        album_is_apple_digital_master=(
            primary.album_is_apple_digital_master
            if primary.album_is_apple_digital_master is not None
            else fallback.album_is_apple_digital_master
        ),
    )


def _is_directory_output(out: str | None) -> bool:
    if out is None:
        return False
    raw = str(out)
    path = Path(raw).expanduser()
    return raw.endswith(('/', '\\')) or path.is_dir()


def _track_filename(
    adam_id: str,
    kind: str = 'songs',
    *,
    track: CatalogTrack | None = None,
    name_template: str | None = None,
    playlist_index: int | None = None,
    playlist_name: str | None = None,
    playlist_artist: str | None = None,
    codec: str | None = None,
    quality: str | None = None,
    explicit_tag: str = DEFAULT_EXPLICIT_TAG,
    clean_tag: str = DEFAULT_CLEAN_TAG,
    apple_master_tag: str = DEFAULT_APPLE_MASTER_TAG,
) -> str:
    ext = '.mp4' if kind in ('music-video', 'music-videos') else '.m4a'
    if name_template is not None:
        target_track = track if track is not None else CatalogTrack(adam_id=adam_id, kind=kind)
        return format_track_filename(
            target_track, template=name_template, ext=ext,
            playlist_index=playlist_index,
            playlist_name=playlist_name or None,
            playlist_artist=playlist_artist or None,
            codec=codec,
            quality=quality,
            explicit_tag=explicit_tag,
            clean_tag=clean_tag,
            apple_master_tag=apple_master_tag,
        )
    return f'{adam_id}{ext}'


def _batch_naming_track(track: CatalogTrack | None, adam_id: str, kind: str) -> CatalogTrack:
    """Dispatch-only metadata defaults to songs even for a music-video link."""
    if track is None:
        return CatalogTrack(adam_id=adam_id, kind=kind)
    if kind in ('music-video', 'music-videos') and track.kind != kind:
        return replace(track, kind=kind)
    return track


def _unique_batch_target(
    out_dir: Path,
    track: CatalogTrack,
    name_template: str,
    used_names: set[str],
    *,
    playlist_index: int | None = None,
    playlist_name: str | None = None,
    playlist_artist: str | None = None,
    codec: str | None = None,
    quality: str | None = None,
    explicit_tag: str = DEFAULT_EXPLICIT_TAG,
    clean_tag: str = DEFAULT_CLEAN_TAG,
    apple_master_tag: str = DEFAULT_APPLE_MASTER_TAG,
) -> Path:
    name = _track_filename(
        track.adam_id, track.kind, track=track, name_template=name_template,
        playlist_index=playlist_index, playlist_name=playlist_name, playlist_artist=playlist_artist,
        codec=codec, quality=quality,
        explicit_tag=explicit_tag, clean_tag=clean_tag, apple_master_tag=apple_master_tag,
    )
    dir_key = out_dir.as_posix().lower()
    key = f'{dir_key}\x00{name.lower()}'
    if key in used_names:
        stem, dot, ext = name.rpartition('.')
        base, suffix = (stem, f'.{ext}') if dot else (name, '')
        name = f'{base} ({track.adam_id}){suffix}'
        key = f'{dir_key}\x00{name.lower()}'
        # A playlist can include the very same song more than twice.
        repeat = 2
        while key in used_names:
            name = f'{base} ({track.adam_id}-{repeat}){suffix}'
            key = f'{dir_key}\x00{name.lower()}'
            repeat += 1
    used_names.add(key)
    return out_dir / name


def _unique_station_target(
    out_dir: Path,
    default_name: str,
    station_id: str,
    used_names: set[str],
) -> Path:
    name = default_name
    key = name.lower()
    if key in used_names:
        stem, dot, ext = name.rpartition('.')
        candidate = f'{stem} ({station_id}).{ext}' if dot else f'{name} ({station_id})'
        suffix_idx = 2
        while candidate.lower() in used_names:
            candidate = f'{stem} ({station_id}-{suffix_idx}).{ext}' if dot else f'{name} ({station_id}-{suffix_idx})'
            suffix_idx += 1
        name = candidate
        key = name.lower()
    used_names.add(key)
    return out_dir / name


def _summarize_station_prechecks(prechecks: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not prechecks:
        return None
    if len(prechecks) == 1:
        return dict(prechecks[0])
    states = [str(item['state']) for item in prechecks if item.get('state')]
    unique_states = list(dict.fromkeys(states))
    sources = [str(item['source']) for item in prechecks if item.get('source')]
    unique_sources = list(dict.fromkeys(sources))
    return {
        'skipped': all(bool(item.get('skipped', False)) for item in prechecks),
        'ok': all(bool(item.get('ok', True)) for item in prechecks),
        'state': unique_states[0] if len(unique_states) == 1 else ('mixed' if unique_states else 'unknown'),
        'states': unique_states,
        'source': unique_sources[0] if len(unique_sources) == 1 else 'station_batch',
        'requests': sum(int(item.get('requests') or 0) for item in prechecks),
        'stations': len(prechecks),
    }


def _resolve_single_output(
    out: str | None,
    adam_id: str,
    kind: str,
    *,
    track: CatalogTrack | None = None,
    name_template: str | None = None,
    dir_template: str | None = None,
    disc_dir_template: str | None = None,
    default_dir_layout: bool | None = None,
    codec: str | None = None,
    quality: str | None = None,
    explicit_tag: str = DEFAULT_EXPLICIT_TAG,
    clean_tag: str = DEFAULT_CLEAN_TAG,
    apple_master_tag: str = DEFAULT_APPLE_MASTER_TAG,
) -> Path:
    is_default = (out is None) if default_dir_layout is None else bool(default_dir_layout)

    def _apply_single_subdir(base: Path) -> Path:
        if kind in ('music-video', 'music-videos'):
            return base / 'music-videos' if is_default else base
        if dir_template is not None and (track is not None or codec or quality):
            target_track = track if track is not None else CatalogTrack(adam_id=adam_id, kind=kind)
            sub = format_dir_name(
                target_track, template=dir_template, codec=codec, quality=quality,
                explicit_tag=explicit_tag, clean_tag=clean_tag, apple_master_tag=apple_master_tag,
            )
            target_dir = base / sub if sub else base
            if disc_dir_template and track is not None:
                disc_sub = format_disc_dir_name(track, template=disc_dir_template)
                if disc_sub:
                    target_dir = target_dir / disc_sub
            return target_dir
        return base

    if out is None:
        default_base = Path('downloads') if kind in ('music-video', 'music-videos') else Path('.')
        base = _apply_single_subdir(default_base)
        return base / _track_filename(
            adam_id, kind, track=track, name_template=name_template, codec=codec, quality=quality,
            explicit_tag=explicit_tag, clean_tag=clean_tag, apple_master_tag=apple_master_tag,
        )
    raw = str(out)
    path = Path(raw).expanduser()
    as_dir = raw.endswith(('/', '\\')) or path.is_dir() or (bool(default_dir_layout) and not path.suffix)
    if as_dir:
        target_dir = _apply_single_subdir(path)
        target_dir.mkdir(parents=True, exist_ok=True)
        return target_dir / _track_filename(
            adam_id, kind, track=track, name_template=name_template, codec=codec, quality=quality,
            explicit_tag=explicit_tag, clean_tag=clean_tag, apple_master_tag=apple_master_tag,
        )
    return path


def _resolve_batch_output_dir(out: str | None, *, default: Path = Path('downloads')) -> Path:
    target = default if out is None else Path(out).expanduser()
    if target.exists() and not target.is_dir():
        raise ConfigError(
            'output path for album/playlist/batch download must be a directory',
            path=str(target),
        )
    target.mkdir(parents=True, exist_ok=True)
    return target


def _append_disc_subdir(base: Path, track: CatalogTrack, disc_dir_template: str | None) -> Path:
    if not disc_dir_template:
        return base
    disc_sub = format_disc_dir_name(track, template=disc_dir_template)
    return base / disc_sub if disc_sub else base


def _effective_dir_template(
    collection_kind: str,
    *,
    is_default: bool,
    dir_template: str | None = None,
    playlist_dir_template: str | None = None,
    playlist_name: str | None = None,
) -> str | None:
    """Return the active directory template for ``collection_kind``, or ``None``."""
    if not is_default and dir_template is None and playlist_dir_template is None:
        return None
    if is_default and collection_kind in ('music-video', 'music-videos'):
        return None
    if collection_kind == 'playlist':
        if playlist_dir_template is not None:
            return playlist_dir_template
        if dir_template is not None and ('{playlist' in dir_template or not is_default):
            return dir_template
        if playlist_name:
            return DEFAULT_PLAYLIST_DIR_TEMPLATE
        return None
    if collection_kind in ('album', 'artist'):
        if dir_template is not None:
            return dir_template
        return None if collection_kind == 'album' else DEFAULT_DIR_TEMPLATE
    if collection_kind in ('song', 'songs', 'isrc') and dir_template is not None:
        return dir_template
    return None


def _dir_group_key(
    track: CatalogTrack | None,
    collection_kind: str,
    *,
    collection_index: int | None = None,
    collection_id: str = '',
    playlist_name: str | None = None,
) -> tuple[Any, ...] | None:
    """Group tracks that should share one folder-level ``(codec, quality)`` tag."""
    if collection_kind == 'playlist':
        if collection_index is not None:
            return ('playlist', collection_index)
        if collection_id:
            return ('playlist', collection_id)
        if playlist_name:
            return ('playlist_name', playlist_name.casefold())
        return ('playlist', 0)
    if collection_kind == 'album':
        if collection_index is not None:
            return ('album_col', collection_index)
        if collection_id:
            return ('album', collection_id)
    if track is not None:
        if track.album_id:
            return ('album', track.album_id)
        if track.album:
            album_artist = (track.album_artist or track.artist or '').strip().casefold()
            return ('album_name', album_artist, track.album.strip().casefold())
    return None


def _track_output_dir(
    base: Path,
    track: CatalogTrack,
    collection_kind: str,
    *,
    is_default: bool,
    dir_template: str | None = None,
    playlist_dir_template: str | None = None,
    disc_dir_template: str | None = None,
    playlist_name: str | None = None,
    playlist_artist: str | None = None,
    codec: str | None = None,
    quality: str | None = None,
    explicit_tag: str = DEFAULT_EXPLICIT_TAG,
    clean_tag: str = DEFAULT_CLEAN_TAG,
    apple_master_tag: str = DEFAULT_APPLE_MASTER_TAG,
) -> Path:
    """Resolve a collection track's directory using default layout or explicit templates."""
    if not is_default and dir_template is None and playlist_dir_template is None:
        if collection_kind in ('album', 'artist') and disc_dir_template:
            return _append_disc_subdir(base, track, disc_dir_template)
        return base
    if is_default and collection_kind in ('music-video', 'music-videos'):
        return base / 'music-videos'
    template = _effective_dir_template(
        collection_kind,
        is_default=is_default,
        dir_template=dir_template,
        playlist_dir_template=playlist_dir_template,
        playlist_name=playlist_name,
    )
    if template is None:
        if collection_kind in ('album', 'artist') and disc_dir_template:
            return _append_disc_subdir(base, track, disc_dir_template)
        return base
    if collection_kind == 'playlist':
        name = format_dir_name(
            track, template=template, playlist_name=playlist_name, playlist_artist=playlist_artist,
            codec=codec, quality=quality, tag='',
            explicit_tag=explicit_tag, clean_tag=clean_tag, apple_master_tag=apple_master_tag,
        )
        if name:
            return base / name
        return base
    if collection_kind in ('album', 'artist', 'song', 'songs', 'isrc'):
        name = format_dir_name(
            track, template=template, codec=codec, quality=quality,
            explicit_tag=explicit_tag, clean_tag=clean_tag, apple_master_tag=apple_master_tag,
        )
        target = base / name if name else base
        return _append_disc_subdir(target, track, disc_dir_template)
    return base


def _normalize_run_source(source: str) -> str:
    if source == 'subplayback':
        return 'subplayback'
    if source == 'enhanced-hls':
        return 'enhanced-hls'
    raise ConfigError('unknown playback source: ' + str(source))


def _validate_der_certificate(data: bytes) -> None:
    if not data:
        raise ValueError('certificate payload is empty')
    offset = 0
    total = len(data)
    count = 0
    while offset < total:
        if offset + 2 > total or data[offset] != 0x30:
            raise ValueError(f'missing ASN.1 DER SEQUENCE tag (0x30) at offset {offset}')
        length_byte = data[offset + 1]
        if length_byte < 0x80:
            header_len = 2
            content_len = length_byte
        elif length_byte == 0x80:
            raise ValueError(f'indefinite-length BER encoding is not valid DER at offset {offset}')
        else:
            num_len_bytes = length_byte & 0x7F
            if num_len_bytes > 4 or offset + 2 + num_len_bytes > total:
                raise ValueError(f'truncated DER length header at offset {offset}')
            content_len = int.from_bytes(data[offset + 2:offset + 2 + num_len_bytes], 'big')
            header_len = 2 + num_len_bytes
        if content_len <= 0 or offset + header_len + content_len > total:
            raise ValueError(
                f'DER length mismatch at offset {offset} (needs {offset + header_len + content_len} bytes, got {total})'
            )
        offset += header_len + content_len
        count += 1
    if count == 0:
        raise ValueError('certificate payload contained no DER structures')


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f'.{target.name}.',
        suffix='.part',
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_fps_certificate(
    runtime: 'Runtime',
    cert_path=None,
    *,
    http=None,
) -> tuple[bytes, dict]:
    if cert_path is not None:
        path = Path(cert_path).expanduser()
        if not path.exists():
            raise ConfigError(
                f'FPS certificate file not found at {path}. '
                'Pass a valid DER file via --cert <path>, or omit --cert to auto-fetch and cache it.'
            )
        return path.read_bytes(), {'source': 'explicit', 'path': str(path)}

    cache_path = runtime.state_dir / 'fps_cert.der'
    if cache_path.is_file():
        cached = cache_path.read_bytes()
        if cached:
            return cached, {'source': 'cache', 'path': str(cache_path)}

    http_call = http or runtime._http_callable()
    headers = {'User-Agent': runtime.user_agent} if getattr(runtime, 'user_agent', None) else None
    # Static CDN responses (e.g. s.mzstatic.com) may carry a cached Date header
    # that lags real time by hours; never let it skew the auth/OTP clock.
    clock = getattr(runtime, 'clock', None)
    saved_offset = getattr(clock, 'offset', None)
    try:
        fetched = fetch_fps_certificate(http_call, headers=headers)
    except Exception as error:
        raise FpsError(
            f'failed to auto-fetch FPS certificate from {FPS_CERT_URL}: {error}. '
            f'Place a valid DER certificate manually at {cache_path} or pass --cert <path>.'
        ) from error
    finally:
        if clock is not None and saved_offset is not None and hasattr(clock, 'offset'):
            clock.offset = saved_offset

    try:
        _validate_der_certificate(fetched)
    except ValueError as error:
        raise FpsError(
            f'auto-fetched FPS certificate from {FPS_CERT_URL} is invalid ({error}). '
            f'Place a valid DER certificate manually at {cache_path} or pass --cert <path>.'
        ) from error

    _write_bytes_atomic(cache_path, fetched)
    return fetched, {'source': 'fetched', 'path': str(cache_path)}

