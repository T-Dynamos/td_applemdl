"""Spotify public-playlist retrieval and conservative Apple Music matching."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .errors import ConfigError, PlaylistError
from .live import CatalogTrack, search_catalog_songs, search_isrc

SPOTIFY_API = 'https://api.spotify.com/v1'
SPOTIFY_TOKEN_URL = 'https://accounts.spotify.com/api/token'
_SPOTIFY_HOSTS = frozenset({'open.spotify.com', 'spotify.com', 'www.spotify.com'})
_PLAYLIST_ID_RE = re.compile(r'^[A-Za-z0-9]{10,64}$')
_ISRC_RE = re.compile(r'^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$')


@dataclass(frozen=True)
class SpotifyTrack:
    """A Spotify playlist track with its source position and matching identifiers."""

    position: int
    spotify_id: str
    title: str
    artists: tuple[str, ...]
    isrc: str
    duration_ms: int | None


@dataclass(frozen=True)
class SpotifyPlaylist:
    """A Spotify playlist's ordered tracks and unavailable item diagnostics."""

    playlist_id: str
    title: str
    total_items: int
    tracks: tuple[SpotifyTrack, ...]
    unavailable: tuple[dict[str, object], ...]


@dataclass(frozen=True)
class TrackMatch:
    """The Apple Music match outcome for one Spotify playlist track."""

    spotify_track: SpotifyTrack
    apple_track: CatalogTrack | None
    status: str
    candidate_ids: tuple[str, ...] = ()


class SpotifyDownloadCache:
    """Persist completed Spotify track IDs and correlate them with batch results."""

    _VERSION = 1

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.tracks: dict[str, dict[str, str]] = {}
        self.cached_skips: list[dict[str, object]] = []
        self._pending_by_url: dict[str, list[dict[str, str | int] | None]] = {}
        self._dirty = False
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError('could not read Spotify download cache', path=str(self.path)) from exc
        if (
            not isinstance(raw, dict)
            or type(raw.get('version')) is not int
            or raw['version'] != self._VERSION
            or not isinstance(raw.get('tracks'), dict)
        ):
            raise ConfigError('Spotify download cache has an unsupported format', path=str(self.path))
        for spotify_id, record in raw['tracks'].items():
            if (
                not isinstance(spotify_id, str)
                or not spotify_id
                or not isinstance(record, dict)
                or not isinstance(record.get('apple_music_id'), str)
                or not isinstance(record.get('output'), str)
            ):
                raise ConfigError('Spotify download cache contains an invalid track entry', path=str(self.path))
            self.tracks[spotify_id] = {
                'apple_music_id': record['apple_music_id'],
                'output': record['output'],
            }

    def queue_input(self, url: str, reference: dict[str, str | int] | None = None) -> None:
        """Remember batch input order so outcomes can be tied to Spotify IDs."""
        self._pending_by_url.setdefault(url, []).append(reference)

    def completed_track(self, spotify_id: str) -> dict[str, str] | None:
        """Return a cached track only while its output file is still present."""
        record = self.tracks.get(spotify_id)
        if record is None:
            return None
        output = Path(record['output']).expanduser()
        try:
            stat = output.stat()
        except FileNotFoundError:
            stat = None
        except OSError as exc:
            raise ConfigError(
                'could not inspect cached Spotify download',
                spotify_id=spotify_id,
                path=str(output),
            ) from exc
        if stat is None or not output.is_file() or stat.st_size == 0:
            del self.tracks[spotify_id]
            self._dirty = True
            return None
        return record

    def record_batch_results(self, summary: dict[str, object]) -> None:
        """Cache successful and already-existing outputs from a batch summary."""
        outcomes: list[tuple[int, int, str, dict[str, object]]] = []
        sequence = 0
        for status in ('succeeded', 'skipped', 'failed'):
            rows = summary.get(status)
            if not isinstance(rows, list):
                continue
            for item in rows:
                if not isinstance(item, dict):
                    continue
                index = item.get('index')
                order = index if isinstance(index, int) and not isinstance(index, bool) else 2**31
                outcomes.append((order, sequence, status, item))
                sequence += 1
        outcomes.sort(key=lambda result: (result[0], result[1]))
        for _, _, status, item in outcomes:
            url = item.get('url')
            if not isinstance(url, str):
                continue
            pending = self._pending_by_url.get(url)
            if not pending:
                continue
            reference = pending.pop(0)
            if reference is None or status == 'failed':
                continue
            apple_music_id = reference['apple_music_id']
            if str(item.get('adam_id') or '') != apple_music_id:
                continue
            output = item.get('output')
            if isinstance(output, str):
                self.record_download(reference, output)

    def record_download(self, reference: dict[str, str | int], output: str) -> None:
        """Record a completed Spotify-to-Apple track mapping if its file exists."""
        path = Path(output).expanduser().resolve()
        try:
            stat = path.stat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise ConfigError('could not inspect downloaded Spotify track', path=str(path)) from exc
        if not path.is_file() or stat.st_size == 0:
            return
        spotify_id = str(reference['spotify_id'])
        self.tracks[spotify_id] = {
            'apple_music_id': str(reference['apple_music_id']),
            'output': str(path),
        }
        self._dirty = True

    def save(self) -> None:
        """Atomically persist cache changes."""
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {'version': self._VERSION, 'tracks': self.tracks},
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )
        fd, tmp_name = tempfile.mkstemp(
            prefix='.spotify-downloads-',
            suffix='.tmp',
            dir=str(self.path.parent),
        )
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except OSError as exc:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise ConfigError('could not save Spotify download cache', path=str(self.path)) from exc


def is_spotify_url(url: str) -> bool:
    """Return whether a URL uses a recognized Spotify web host."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme.lower() in {'http', 'https'} and (parsed.hostname or '').lower() in _SPOTIFY_HOSTS


def spotify_playlist_id(url: str) -> str:
    """Extract a playlist ID from a Spotify public playlist URL."""
    if not is_spotify_url(url):
        raise PlaylistError('not a Spotify URL', kind='spotify')
    segments = [part for part in urlsplit(url).path.split('/') if part]
    try:
        playlist_index = segments.index('playlist')
    except ValueError as exc:
        raise PlaylistError('Spotify URLs must identify a playlist', kind='spotify') from exc
    if playlist_index + 1 >= len(segments):
        raise PlaylistError('Spotify playlist URL is missing its playlist ID', kind='spotify')
    playlist_id = segments[playlist_index + 1]
    if not _PLAYLIST_ID_RE.fullmatch(playlist_id):
        raise PlaylistError('Spotify playlist URL has an invalid playlist ID', kind='spotify')
    return playlist_id


def normalize_market(value: str) -> str:
    """Validate and uppercase a two-letter Spotify market code."""
    market = str(value).strip().upper()
    if len(market) != 2 or not market.isalpha() or not market.isascii():
        raise ConfigError('--spotify-market must be a two-letter country code', market=value)
    return market


def spotirip_credentials_path() -> Path:
    """Return the default SpotiRip-Lossless credentials path or its environment override."""
    override = os.environ.get('SPOTIRIP_LOSSLESS_CREDENTIALS', '').strip()
    if override:
        return Path(override).expanduser()
    data_home = Path(os.environ.get('XDG_DATA_HOME', '')).expanduser()
    if not data_home.is_absolute():
        data_home = Path.home() / '.local' / 'share'
    return data_home / 'spotirip-lossless' / 'credentials.json'


def find_spotirip_binary() -> str | None:
    """Find the SpotiRip-Lossless executable used to read its stored login credentials."""
    override = os.environ.get('SPOTIRIP_LOSSLESS_BIN', '').strip()
    if override:
        return str(Path(override).expanduser())
    binary = shutil.which('td_spotdl')
    if binary:
        return binary
    local_binary = Path.home() / '.local' / 'bin' / 'td_spotdl'
    return str(local_binary) if local_binary.is_file() else None


def fetch_spotify_playlist_via_resolver(
    binary: str,
    credentials_path: str | Path,
    url: str,
    *,
    timeout: float = 600,
) -> SpotifyPlaylist:
    """Ask SpotiRip-Lossless to export a playlist using its stored Spotify session."""
    playlist_id = spotify_playlist_id(url)
    command = [
        binary,
        '--export-playlist',
        '--credentials',
        str(Path(credentials_path).expanduser()),
        url,
    ]
    try:
        result = subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise PlaylistError('SpotiRip-Lossless playlist export timed out', kind='spotify', id=playlist_id) from exc
    except OSError as exc:
        raise ConfigError('could not start the SpotiRip-Lossless resolver', executable=binary) from exc
    if result.returncode != 0:
        raise PlaylistError(
            f'SpotiRip-Lossless playlist export failed with exit status {result.returncode}',
            kind='spotify',
            id=playlist_id,
        )
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PlaylistError('SpotiRip-Lossless returned invalid playlist JSON', kind='spotify', id=playlist_id) from exc
    if not isinstance(document, dict):
        raise PlaylistError('SpotiRip-Lossless returned an invalid playlist object', kind='spotify', id=playlist_id)
    raw_tracks = document.get('tracks')
    if not isinstance(raw_tracks, list):
        raise PlaylistError('SpotiRip-Lossless playlist JSON has no track list', kind='spotify', id=playlist_id)
    tracks: list[SpotifyTrack] = []
    for item in raw_tracks:
        if not isinstance(item, dict):
            raise PlaylistError('SpotiRip-Lossless returned an invalid track entry', kind='spotify', id=playlist_id)
        raw_position = item.get('position')
        spotify_id = item.get('spotify_id')
        title = item.get('title')
        if not isinstance(raw_position, int) or raw_position <= 0 or not isinstance(spotify_id, str):
            raise PlaylistError('SpotiRip-Lossless returned incomplete track identity', kind='spotify', id=playlist_id)
        raw_artists = item.get('artists')
        artists = tuple(
            artist.strip() for artist in raw_artists
            if isinstance(artist, str) and artist.strip()
        ) if isinstance(raw_artists, list) else ()
        raw_isrc = item.get('isrc')
        isrc = str(raw_isrc or '').strip().upper()
        if not _ISRC_RE.fullmatch(isrc):
            isrc = ''
        raw_duration = item.get('duration_ms')
        duration_ms = raw_duration if isinstance(raw_duration, int) and raw_duration >= 0 else None
        tracks.append(SpotifyTrack(
            position=raw_position,
            spotify_id=spotify_id,
            title=title.strip() if isinstance(title, str) else '',
            artists=artists,
            isrc=isrc,
            duration_ms=duration_ms,
        ))
    raw_unavailable = document.get('unavailable')
    unavailable = tuple(
        {
            'position': item.get('position'),
            'title': item.get('title') or 'Unavailable Spotify item',
            'reason': item.get('reason') or 'unavailable playlist item',
        }
        for item in raw_unavailable
        if isinstance(item, dict)
    ) if isinstance(raw_unavailable, list) else ()
    raw_total = document.get('total_items')
    total_items = raw_total if isinstance(raw_total, int) and raw_total >= 0 else len(tracks) + len(unavailable)
    title = document.get('title')
    return SpotifyPlaylist(
        playlist_id=str(document.get('playlist_id') or playlist_id),
        title=title.strip() if isinstance(title, str) and title.strip() else f'Spotify playlist {playlist_id}',
        total_items=total_items,
        tracks=tuple(tracks),
        unavailable=unavailable,
    )


def fetch_spotify_access_token(http, client_id: str, client_secret: str) -> str:
    """Obtain an application token using Spotify's client-credentials grant."""
    client_id = client_id.strip()
    client_secret = client_secret.strip()
    if not client_id.strip() or not client_secret.strip():
        raise ConfigError(
            'Spotify playlist import requires SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET '
            'environment variables from a Spotify developer app'
        )
    credentials = base64.b64encode(f'{client_id}:{client_secret}'.encode('utf-8')).decode('ascii')
    response = http(
        SPOTIFY_TOKEN_URL,
        urlencode({'grant_type': 'client_credentials'}).encode('ascii'),
        {
            'Authorization': 'Basic ' + credentials,
            'Content-Type': 'application/x-www-form-urlencoded',
            'Accept': 'application/json',
        },
        'POST',
    )
    if response.status != 200:
        raise PlaylistError(
            f'Spotify token request failed with HTTP {response.status}; check the configured app credentials',
            kind='spotify',
        )
    document = _response_json(response.body, 'Spotify token service')
    token = document.get('access_token') if isinstance(document, dict) else None
    if not isinstance(token, str) or not token:
        raise PlaylistError('Spotify token response did not contain an access token', kind='spotify')
    return token


def fetch_spotify_playlist(http, url: str, access_token: str, market: str = 'US') -> SpotifyPlaylist:
    """Fetch all playlist items in order, following Spotify's offset pagination."""
    playlist_id = spotify_playlist_id(url)
    country = normalize_market(market)
    limit = 100
    offset = 0
    title = ''
    total_items = 0
    tracks: list[SpotifyTrack] = []
    unavailable: list[dict[str, object]] = []
    while True:
        query = urlencode({'limit': str(limit), 'offset': str(offset), 'market': country})
        endpoint = f'{SPOTIFY_API}/playlists/{playlist_id}/items?{query}'
        response = http(
            endpoint,
            b'',
            {'Authorization': 'Bearer ' + access_token, 'Accept': 'application/json'},
            'GET',
        )
        if response.status != 200:
            message = f'Spotify playlist request failed with HTTP {response.status}'
            if response.status == 404:
                message += ' (the playlist may be private, removed, or unavailable through the API)'
            raise PlaylistError(message, kind='spotify', id=playlist_id)
        document = _response_json(response.body, 'Spotify playlist API')
        if not isinstance(document, dict):
            raise PlaylistError('Spotify playlist API returned an invalid response', kind='spotify', id=playlist_id)
        if not title:
            title = str(document.get('name') or '')
        raw_items = document.get('items')
        if not isinstance(raw_items, list):
            raise PlaylistError('Spotify playlist response did not contain an item list', kind='spotify', id=playlist_id)
        raw_total = document.get('total')
        if isinstance(raw_total, int) and raw_total >= 0:
            total_items = raw_total

        for index, raw_item in enumerate(raw_items):
            item = raw_item if isinstance(raw_item, dict) else {}
            raw_track = item.get('item') or item.get('track')
            if not isinstance(raw_track, dict) or raw_track.get('type') != 'track':
                unavailable.append({
                    'position': offset + index + 1,
                    'title': str(raw_track.get('name') or 'Unavailable Spotify item') if isinstance(raw_track, dict) else 'Unavailable Spotify item',
                    'reason': 'playlist item is unavailable or is not a song',
                })
                continue
            artists_data = raw_track.get('artists')
            artists = tuple(
                str(artist.get('name') or '').strip()
                for artist in artists_data
                if isinstance(artist, dict) and str(artist.get('name') or '').strip()
            ) if isinstance(artists_data, list) else ()
            external_ids = raw_track.get('external_ids')
            isrc = str(external_ids.get('isrc') or '').strip().upper() if isinstance(external_ids, dict) else ''
            if not _ISRC_RE.fullmatch(isrc):
                isrc = ''
            raw_duration = raw_track.get('duration_ms')
            tracks.append(SpotifyTrack(
                position=offset + index + 1,
                spotify_id=str(raw_track.get('id') or ''),
                title=str(raw_track.get('name') or '').strip(),
                artists=artists,
                isrc=isrc,
                duration_ms=raw_duration if isinstance(raw_duration, int) and raw_duration >= 0 else None,
            ))
        offset += len(raw_items)
        if not raw_items or (total_items and offset >= total_items) or len(raw_items) < limit:
            break
    if not total_items:
        total_items = offset
    return SpotifyPlaylist(
        playlist_id=playlist_id,
        title=title or f'Spotify playlist {playlist_id}',
        total_items=total_items,
        tracks=tuple(tracks),
        unavailable=tuple(unavailable),
    )


def match_spotify_tracks(
    http,
    tracks: tuple[SpotifyTrack, ...],
    storefront: str,
    developer_token: str,
) -> tuple[TrackMatch, ...]:
    """Match Spotify recordings to Apple catalog IDs, preferring ISRC and avoiding guesses."""
    isrc_cache: dict[str, tuple[CatalogTrack, ...]] = {}
    search_cache: dict[str, tuple[CatalogTrack, ...]] = {}
    matches: list[TrackMatch] = []
    for spotify_track in tracks:
        candidates: tuple[CatalogTrack, ...] = ()
        if spotify_track.isrc:
            if spotify_track.isrc not in isrc_cache:
                try:
                    result = search_isrc(http, spotify_track.isrc, storefront, developer_token)
                    isrc_cache[spotify_track.isrc] = tuple(
                        candidate for candidate in result.tracks
                        if not candidate.isrc or candidate.isrc.upper() == spotify_track.isrc
                    )
                except PlaylistError as exc:
                    if 'no catalog result for ISRC' not in str(exc):
                        raise
                    isrc_cache[spotify_track.isrc] = ()
            candidates = isrc_cache[spotify_track.isrc]
            selected = _choose_candidate(spotify_track, candidates, require_text=False)
            if selected is not None:
                status, apple_track = selected
                matches.append(TrackMatch(
                    spotify_track, apple_track, status,
                    tuple(candidate.adam_id for candidate in candidates[:5]),
                ))
                continue
            if candidates:
                matches.append(TrackMatch(
                    spotify_track, None, 'ambiguous',
                    tuple(candidate.adam_id for candidate in candidates[:5]),
                ))
                continue

        query = ' '.join((spotify_track.title, *spotify_track.artists[:2])).strip()
        if not query:
            matches.append(TrackMatch(spotify_track, None, 'unmatched'))
            continue
        if query not in search_cache:
            search_cache[query] = search_catalog_songs(http, query, storefront, developer_token)
        candidates = search_cache[query]
        selected = _choose_candidate(spotify_track, candidates, require_text=True)
        if selected is None:
            status = 'ambiguous' if _has_ambiguous_candidates(spotify_track, candidates) else 'unmatched'
            matches.append(TrackMatch(
                spotify_track, None, status,
                tuple(candidate.adam_id for candidate in candidates[:5]),
            ))
            continue
        status, apple_track = selected
        matches.append(TrackMatch(
            spotify_track, apple_track, status,
            tuple(candidate.adam_id for candidate in candidates[:5]),
        ))
    return tuple(matches)


def _response_json(body: bytes, service: str) -> object:
    try:
        return json.loads(body)
    except (json.JSONDecodeError, TypeError) as exc:
        raise PlaylistError(f'{service} returned invalid JSON', kind='spotify') from exc


def _normalize_text(value: str) -> str:
    decomposed = unicodedata.normalize('NFKD', value).casefold()
    normalized = ''.join(
        char if char.isalnum() else ' '
        for char in decomposed
        if not unicodedata.combining(char)
    )
    return ' '.join(normalized.split())


def _text_match(spotify_track: SpotifyTrack, candidate: CatalogTrack) -> tuple[bool, bool]:
    title_matches = _normalize_text(spotify_track.title) == _normalize_text(candidate.title)
    spotify_artists = {_normalize_text(artist) for artist in spotify_track.artists}
    apple_artists = {
        _normalize_text(artist)
        for artist in (candidate.artists or (candidate.artist,))
        if artist
    }
    artist_matches = bool(spotify_artists.intersection(apple_artists))
    return title_matches, artist_matches


def _candidate_distance(spotify_track: SpotifyTrack, candidate: CatalogTrack) -> int | None:
    if spotify_track.duration_ms is None or candidate.duration_ms is None:
        return None
    return abs(spotify_track.duration_ms - candidate.duration_ms)


def _eligible_candidates(
    spotify_track: SpotifyTrack,
    candidates: tuple[CatalogTrack, ...],
    *,
    require_text: bool,
) -> list[tuple[tuple[int, int, int], CatalogTrack]]:
    ranked: list[tuple[tuple[int, int, int], CatalogTrack]] = []
    for candidate in candidates:
        title_matches, artist_matches = _text_match(spotify_track, candidate)
        distance = _candidate_distance(spotify_track, candidate)
        if require_text:
            if not title_matches or not artist_matches:
                continue
            if distance is not None and distance > 15_000:
                continue
        rank = (
            int(title_matches),
            int(artist_matches),
            -(distance if distance is not None else 0),
        )
        ranked.append((rank, candidate))
    ranked.sort(key=lambda row: row[0], reverse=True)
    return ranked


def _has_ambiguous_candidates(spotify_track: SpotifyTrack, candidates: tuple[CatalogTrack, ...]) -> bool:
    eligible = _eligible_candidates(spotify_track, candidates, require_text=True)
    return len(eligible) > 1 and _same_confidence(spotify_track, eligible[0], eligible[1])


def _same_confidence(
    spotify_track: SpotifyTrack,
    first: tuple[tuple[int, int, int], CatalogTrack],
    second: tuple[tuple[int, int, int], CatalogTrack],
) -> bool:
    first_rank, first_track = first
    second_rank, second_track = second
    if first_rank[:2] != second_rank[:2]:
        return False
    first_distance = _candidate_distance(spotify_track, first_track)
    second_distance = _candidate_distance(spotify_track, second_track)
    return first_distance is None or second_distance is None or abs(first_distance - second_distance) < 1000


def _choose_candidate(
    spotify_track: SpotifyTrack,
    candidates: tuple[CatalogTrack, ...],
    *,
    require_text: bool,
) -> tuple[str, CatalogTrack] | None:
    eligible = _eligible_candidates(spotify_track, candidates, require_text=require_text)
    if not eligible:
        return None
    if len(eligible) > 1 and _same_confidence(spotify_track, eligible[0], eligible[1]):
        return None
    return ('matched', eligible[0][1])
