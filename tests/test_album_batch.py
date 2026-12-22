from __future__ import annotations

import base64
import contextlib
import datetime
import io
import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from hiro import cli
from hiro import spc as spc_mod
from hiro.auth.adi_state import PROFILE_STORE, StateBody
from hiro.auth.profile import DeviceProfile
from tests._fixtures_ckc import build_ckc_for_test, with_fixed_spc
from hiro.errors import ConfigError, LinkError, PlaylistError
from hiro.identity import build_identity
from hiro.live import (
    fetch_amp_catalog_tracks,
    fetch_itunes_lookup_tracks,
    resolve_catalog_tracks,
    storefront_country_code,
)
from tests._fixtures_mp4 import build_init, build_segment
from hiro.net import DEFAULT_RETRIES
from hiro.runtime import Runtime
from hiro.urls import parse_track_selection, read_batch_file, select_tracks

SPCK = bytes(range(1, 17))
SEED = 11
CONTENT_KEY = bytes(range(16, 32))
CONTENT_IV = bytes(range(32, 48))


def _build_test_cert_der() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'fps-test')])
    now = datetime.datetime(2024, 1, 1)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.DER)


TEST_CERT_DER = _build_test_cert_der()


class FakeResponse:
    def __init__(self, status: int, body: bytes = b'', headers=None):
        self.status = status
        self.body = body
        self.headers = headers or []

    def text(self) -> str:
        return self.body.decode('utf-8', 'replace')

    def json(self):
        return json.loads(self.text())


class FakeHttp:
    def __init__(self, handler):
        self.handler = handler

    def request(self, method: str, url: str, headers=None, body=None):
        return self.handler(url, body or b'', headers or {}, method)

    def get(self, url: str, **kwargs):
        return self.request('GET', url, **kwargs)


def _make_store_profile() -> DeviceProfile:
    ident = build_identity('4b83c5e60a33f2d6')
    return DeviceProfile(
        android_id=ident.android_id,
        guid=ident.guid,
        state=StateBody(
            profile=PROFILE_STORE,
            profile_data=bytes(60),
            secondary=bytes(272),
            encrypted_seed=bytes(32),
            extra_data=bytes(8),
        ),
    )


def _make_store_session_dict(profile: DeviceProfile) -> dict:
    return {
        'guid': profile.guid,
        'user_agent': 'HiroTest/1.0',
        'machine_id': 'MID',
        'storefront': '143462-1,31',
        'cookies': [],
        'account': {'dsPersonId': '998877', 'passwordToken': 'tok-test'},
    }


class BatchMockWorld:
    def __init__(self, *, fail_adam_ids=None, fail_attempts=None, amp_fail=False):
        self.init_bytes = build_init()
        self.segment = build_segment([bytes((i * 7) & 0xFF for i in range(48))], CONTENT_KEY)
        self.media = '\n'.join([
            '#EXTM3U',
            '#EXT-X-MAP:URI="init.mp4"',
            '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://amp-api.example/p1/c1"',
            'seg1.m4s',
        ])
        self.master = '\n'.join([
            '#EXTM3U',
            '#EXT-X-STREAM-INF:BANDWIDTH=1200000,CODECS="alac",AUDIO="audio-alac-stereo-44100-16"',
            'v.m3u8',
        ])
        self.fail_adam_ids = set(fail_adam_ids or ())
        self.fail_attempts = dict(fail_attempts or {})
        self.amp_fail = amp_fail
        self.requests: list[tuple[str, str]] = []
        self.dispatch_attempts: dict[str, int] = {}
        self.dev_token_fetches = 0
        self.cert_fetches = 0

    def __call__(self, url: str, body: bytes, headers: dict, method: str):
        self.requests.append((method, url))
        if method == 'GET' and url.rstrip('/').endswith('music.apple.com'):
            self.dev_token_fetches += 1
            return FakeResponse(200, b'<html><script src="/assets/index~abc.js"></script></html>')
        if 'index~abc.js' in url:
            return FakeResponse(200, b'const t="eyJhbGciOiJFUzI1NiJ9.eyJpc3MiOiJhbXAifQ.c2ln";')
        if 'skdtool_2021_certbundle.bin' in url:
            self.cert_fetches += 1
            return FakeResponse(200, TEST_CERT_DER)
        if '/v1/catalog/' in url and '/albums/9000' in url:
            if self.amp_fail:
                return FakeResponse(503, b'unavailable')
            payload = {
                'data': [{
                    'id': '9000',
                    'attributes': {'name': 'Demo Album'},
                    'relationships': {
                        'tracks': {
                            'data': [
                                {'id': '1001', 'type': 'songs', 'attributes': {'name': 'Track One', 'trackNumber': 1, 'discNumber': 1}},
                                {'id': '1002', 'type': 'songs', 'attributes': {'name': 'Track Two', 'trackNumber': 2, 'discNumber': 1}},
                                {'id': '1003', 'type': 'songs', 'attributes': {'name': 'Track Three', 'trackNumber': 3, 'discNumber': 1}},
                            ],
                        },
                    },
                }],
            }
            return FakeResponse(200, json.dumps(payload).encode('utf-8'))
        if '/v1/catalog/' in url and '/artists/5555/albums' in url:
            payload = {
                'data': [
                    {'id': '9000', 'type': 'albums',
                     'attributes': {'name': 'Demo Album', 'releaseDate': '2020-01-01'}},
                ],
            }
            return FakeResponse(200, json.dumps(payload).encode('utf-8'))
        if '/v1/catalog/' in url and '/artists/5555' in url:
            payload = {
                'data': [
                    {'id': '5555', 'type': 'artists', 'attributes': {'name': 'Demo Artist'}},
                ],
            }
            return FakeResponse(200, json.dumps(payload).encode('utf-8'))
        if '/v1/catalog/' in url and '/playlists/pl.demo1' in url:
            if self.amp_fail:
                return FakeResponse(500, b'err')
            if 'offset=2' in url:
                payload = {
                    'data': [
                        {'id': '2003', 'type': 'songs', 'attributes': {'name': 'PL Three'}},
                    ],
                }
                return FakeResponse(200, json.dumps(payload).encode('utf-8'))
            payload = {
                'data': [{
                    'id': 'pl.demo1',
                    'attributes': {'name': 'Demo Playlist'},
                    'relationships': {
                        'tracks': {
                            'data': [
                                {'id': '2001', 'type': 'songs', 'attributes': {'name': 'PL One'}},
                                {'id': '2002', 'type': 'songs', 'attributes': {'name': 'PL Two'}},
                            ],
                            'next': '/v1/catalog/jp/playlists/pl.demo1/tracks?offset=2',
                        },
                    },
                }],
            }
            return FakeResponse(200, json.dumps(payload).encode('utf-8'))
        if '/lookup?id=9000' in url:
            payload = {
                'resultCount': 3,
                'results': [
                    {'wrapperType': 'collection', 'collectionId': 9000, 'collectionName': 'Fallback Album'},
                    {'wrapperType': 'track', 'kind': 'song', 'trackId': 1002, 'trackNumber': 2, 'discNumber': 1, 'trackName': 'Track Two'},
                    {'wrapperType': 'track', 'kind': 'song', 'trackId': 1001, 'trackNumber': 1, 'discNumber': 1, 'trackName': 'Track One'},
                ],
            }
            return FakeResponse(200, json.dumps(payload).encode('utf-8'))
        if url.endswith('/subPlaybackDispatch'):
            req_doc = plistlib.loads(body)
            adam_id = str(req_doc.get('salableAdamId'))
            self.dispatch_attempts[adam_id] = self.dispatch_attempts.get(adam_id, 0) + 1
            if adam_id in self.fail_adam_ids or self.fail_attempts.get(adam_id, 0) > 0:
                if self.fail_attempts.get(adam_id, 0) > 0:
                    self.fail_attempts[adam_id] -= 1
                return FakeResponse(200, plistlib.dumps({'failureType': '3077', 'customerMessage': 'unavailable'}))
            doc = {
                'status': 0,
                'songList': [{
                    'songId': int(adam_id),
                    'mp-hls-playlist-url': f'https://cdn.example/{adam_id}/master.m3u8',
                    'metadata': {'itemName': f'Song {adam_id}'},
                }],
            }
            return FakeResponse(200, plistlib.dumps(doc))
        if url.endswith('master.m3u8'):
            return FakeResponse(200, self.master.encode('utf-8'))
        if url.endswith('v.m3u8'):
            return FakeResponse(200, self.media.encode('utf-8'))
        if url.endswith('init.mp4'):
            return FakeResponse(200, self.init_bytes)
        if url.endswith('seg1.m4s'):
            return FakeResponse(200, self.segment)
        if url.endswith('/fps'):
            req = json.loads(body.decode('utf-8'))
            spc_raw = base64.b64decode(req['spc'])
            materials = spc_mod._parse_with_materials(spc_raw, SPCK)
            ckc = build_ckc_for_test(
                r1=materials.r1,
                anti_replay_seed=materials.anti_replay_seed,
                sk=materials.sk,
                content_key=CONTENT_KEY,
                content_iv=CONTENT_IV,
            )
            return FakeResponse(200, json.dumps({'status': 0, 'ckc': base64.b64encode(ckc).decode('ascii')}).encode('utf-8'))
        raise AssertionError(f'unexpected request: {method} {url}')


class TrackSelectionTests(unittest.TestCase):
    def test_parse_single_list_and_ranges(self) -> None:
        self.assertEqual(parse_track_selection('1,3,5-7'), frozenset({1, 3, 5, 6, 7}))
        self.assertEqual(parse_track_selection(' 2 , 4 - 5 '), frozenset({2, 4, 5}))
        self.assertEqual(parse_track_selection('3'), frozenset({3}))

    def test_parse_rejects_malformed_specs(self) -> None:
        for bad in ('', '   ', '0', '-1', '5-3', '1-2-3', 'abc', '1,', ',2', '1-a'):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    parse_track_selection(bad)

    def test_select_tracks_preserves_order_and_checks_empty_match(self) -> None:
        items = ['a', 'b', 'c', 'd', 'e']
        self.assertEqual(select_tracks(items, '4,1-2'), ['a', 'b', 'd'])
        self.assertEqual(select_tracks(items, None), items)
        with self.assertRaises(ConfigError):
            select_tracks(items, '9-10')


class BatchFileTests(unittest.TestCase):
    def test_read_batch_file_strips_comments_and_blanks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / 'urls.txt'
            manifest.write_text(
                '# header comment\n\n  https://music.apple.com/jp/song/1  \n# another\nhttps://music.apple.com/jp/album/9000\n',
                encoding='utf-8',
            )
            self.assertEqual(
                read_batch_file(manifest),
                [
                    'https://music.apple.com/jp/song/1',
                    'https://music.apple.com/jp/album/9000',
                ],
            )

    def test_read_batch_file_rejects_missing_dir_or_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ConfigError):
                read_batch_file(root / 'missing.txt')
            with self.assertRaises(ConfigError):
                read_batch_file(root)
            empty = root / 'empty.txt'
            empty.write_text('# only comment\n   \n', encoding='utf-8')
            with self.assertRaises(ConfigError):
                read_batch_file(empty)


class CatalogResolutionTests(unittest.TestCase):
    def test_storefront_country_code_normalization(self) -> None:
        self.assertEqual(storefront_country_code('JP'), 'jp')
        self.assertEqual(storefront_country_code('143462-1,31'), 'jp')
        self.assertEqual(storefront_country_code('143441-1,29'), 'us')
        self.assertEqual(storefront_country_code('999999-1,1', fallback='gb'), 'gb')
        self.assertEqual(storefront_country_code(None), 'us')

    def test_amp_playlist_pagination_and_catalog_id_preference(self) -> None:
        def handler(url, body, headers, method):
            if 'offset=2' in url:
                return FakeResponse(200, json.dumps({
                    'data': [
                        {'id': 'i.lib1', 'type': 'library-songs', 'attributes': {'name': 'Lib Track', 'playParams': {'catalogId': '3003'}}},
                        {'id': 'non-numeric', 'type': 'songs', 'attributes': {'name': 'Skip Me'}},
                    ],
                }).encode('utf-8'))
            return FakeResponse(200, json.dumps({
                'data': [{
                    'id': 'pl.p1',
                    'attributes': {'name': 'Paginated List'},
                    'relationships': {
                        'tracks': {
                            'data': [
                                {'id': '3001', 'type': 'songs', 'attributes': {'name': 'One'}},
                                {'id': '3002', 'type': 'songs', 'attributes': {'name': 'Two'}},
                            ],
                            'next': '/v1/catalog/jp/playlists/pl.p1/tracks?offset=2',
                        },
                    },
                }],
            }).encode('utf-8'))

        col = fetch_amp_catalog_tracks(handler, 'playlist', 'pl.p1', 'jp', 'dev-jwt')
        self.assertEqual(col.title, 'Paginated List')
        self.assertEqual(col.source, 'amp-catalog')
        self.assertEqual([t.adam_id for t in col.tracks], ['3001', '3002', '3003'])

    def test_itunes_lookup_sorts_by_disc_and_track(self) -> None:
        def handler(url, body, headers, method):
            return FakeResponse(200, json.dumps({
                'resultCount': 4,
                'results': [
                    {'wrapperType': 'collection', 'collectionId': 77, 'collectionName': 'Multi Disc'},
                    {'wrapperType': 'track', 'kind': 'song', 'trackId': 201, 'discNumber': 2, 'trackNumber': 1, 'trackName': 'D2T1'},
                    {'wrapperType': 'track', 'kind': 'song', 'trackId': 102, 'discNumber': 1, 'trackNumber': 2, 'trackName': 'D1T2'},
                    {'wrapperType': 'track', 'kind': 'song', 'trackId': 101, 'discNumber': 1, 'trackNumber': 1, 'trackName': 'D1T1'},
                ],
            }).encode('utf-8'))

        col = fetch_itunes_lookup_tracks(handler, '77', 'jp')
        self.assertEqual(col.title, 'Multi Disc')
        self.assertEqual(col.source, 'itunes-lookup')
        self.assertEqual([t.adam_id for t in col.tracks], ['101', '102', '201'])

    def test_resolve_catalog_falls_back_to_lookup_for_album_only(self) -> None:
        world = BatchMockWorld(amp_fail=True)
        col, _tok = resolve_catalog_tracks(
            world, 'album', '9000', 'jp', get_developer_token=lambda: 'dev-jwt',
        )
        self.assertEqual(col.source, 'itunes-lookup')
        self.assertEqual([t.adam_id for t in col.tracks], ['1001', '1002'])

        with self.assertRaises(PlaylistError):
            resolve_catalog_tracks(
                world, 'playlist', 'pl.demo1', 'jp', get_developer_token=lambda: 'dev-jwt',
            )


class AlbumAndBatchRuntimeTests(unittest.TestCase):
    def _make_runtime(self, tmp_dir: Path, world: BatchMockWorld) -> Runtime:
        state = tmp_dir / 'state'
        state.mkdir(parents=True, exist_ok=True)
        profile = _make_store_profile()
        (state / 'device.json').write_text(json.dumps(profile.to_dict()), encoding='utf-8')
        (state / 'store.json').write_text(json.dumps(_make_store_session_dict(profile)), encoding='utf-8')
        return Runtime.create(state, http=FakeHttp(world), clock=lambda: 1700000000.0, user_agent='HiroTest/1.0', store_state=state)

    @with_fixed_spc(SPCK, SEED)
    def test_run_album_downloads_all_tracks_into_output_dir(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'album_out'
            summary = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                'alac', str(out_dir),
            )
            self.assertEqual(summary['mode'], 'batch')
            self.assertEqual(summary['collection']['catalog_source'], 'amp-catalog')
            self.assertEqual(summary['total'], 3)
            self.assertEqual(summary['succeeded_count'], 3)
            self.assertEqual(summary['failed_count'], 0)
            for name in ('1-01 Track One.m4a', '1-02 Track Two.m4a', '1-03 Track Three.m4a'):
                f = out_dir / name
                self.assertTrue(f.is_file(), msg=f'missing {f}')
                self.assertGreater(f.stat().st_size, 0)
            self.assertEqual(world.dev_token_fetches, 1)
            self.assertEqual(world.cert_fetches, 1)

    @with_fixed_spc(SPCK, SEED)
    def test_run_album_without_output_saves_flat_in_current_directory(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = os.getcwd()
            os.chdir(root)
            try:
                rt = self._make_runtime(root, world)
                summary = rt.run(
                    'https://music.apple.com/jp/album/demo/9000',
                    'alac',
                    None,
                )
            finally:
                os.chdir(previous)
            self.assertEqual(Path(summary['output_dir']), Path('.'))
            self.assertEqual(
                [Path(item['output']).parent for item in summary['succeeded']],
                [Path('.'), Path('.'), Path('.')],
            )

    @with_fixed_spc(SPCK, SEED)
    def test_run_album_skips_existing_tracks_unless_overwrite_is_set(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'album_out'
            out_dir.mkdir()
            existing = out_dir / '1-01 Track One.m4a'
            existing.write_bytes(b'keep existing audio')

            summary = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                'alac',
                str(out_dir),
            )

            self.assertEqual(summary['succeeded_count'], 2)
            self.assertEqual(summary['skipped_count'], 1)
            self.assertEqual(summary['failed_count'], 0)
            self.assertEqual(existing.read_bytes(), b'keep existing audio')
            dispatches = [url for _, url in world.requests if url.endswith('/subPlaybackDispatch')]
            self.assertEqual(len(dispatches), 2)

            overwritten = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                'alac',
                str(out_dir),
                overwrite=True,
            )
            self.assertEqual(overwritten['succeeded_count'], 3)
            self.assertEqual(overwritten['skipped_count'], 0)
            self.assertEqual(overwritten['failed_count'], 0)
            self.assertNotEqual(existing.read_bytes(), b'keep existing audio')

    def test_run_skips_existing_resolved_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / 'track [ALAC].m4a'
            existing.write_bytes(b'keep existing audio')
            runtime = object.__new__(Runtime)

            def fake_execute(_runtime, _ctx, **kwargs):
                resolved = kwargs['target_resolver']('ALAC', '16-bit 44.1kHz', None)
                return {'output': str(resolved), 'verification': {}}

            with patch.object(Runtime, '_execute_single_track', fake_execute):
                result = runtime._execute_track_with_fallback(
                    {},
                    quality='alac',
                    quality_priority=(),
                    target=root,
                    target_resolver=lambda *_args: existing,
                    skip_existing=True,
                )

            self.assertTrue(result['skipped'])
            self.assertEqual(result['output'], str(existing))
            self.assertEqual(existing.read_bytes(), b'keep existing audio')

    @with_fixed_spc(SPCK, SEED)
    def test_run_album_with_tracks_subset(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'subset'
            summary = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                'alac', str(out_dir), tracks='1,3',
            )
            self.assertEqual(summary['total'], 2)
            self.assertEqual([x['adam_id'] for x in summary['succeeded']], ['1001', '1003'])
            self.assertTrue((out_dir / '1-01 Track One.m4a').is_file())
            self.assertFalse((out_dir / '1-02 Track Two.m4a').exists())
            self.assertTrue((out_dir / '1-03 Track Three.m4a').is_file())

    @with_fixed_spc(SPCK, SEED)
    def test_run_album_with_track_query_keeps_single_track_mode(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_file = root / 'single.m4a'
            summary = rt.run(
                'https://music.apple.com/jp/album/demo/9000?i=1002',
                'alac', str(out_file),
            )
            self.assertNotIn('mode', summary)
            self.assertEqual(summary['output'], str(out_file))
            self.assertTrue(out_file.is_file())
            self.assertFalse(any('/albums/' in u for u in world.requests))

    @with_fixed_spc(SPCK, SEED)
    def test_run_playlist_paginates_and_downloads_all(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'pl_out'
            summary = rt.run(
                'https://music.apple.com/jp/playlist/demo/pl.demo1',
                'alac', str(out_dir),
            )
            self.assertEqual(summary['succeeded_count'], 3)
            self.assertEqual([x['adam_id'] for x in summary['succeeded']], ['2001', '2002', '2003'])

    @with_fixed_spc(SPCK, SEED)
    def test_run_artist_resolves_albums_and_downloads_tracks(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'artist_out'
            summary = rt.run(
                'https://music.apple.com/jp/artist/demo/5555',
                'alac', str(out_dir),
            )
            self.assertEqual(summary['mode'], 'batch')
            self.assertEqual(summary['collection']['kind'], 'artist')
            self.assertEqual(summary['succeeded_count'], 3)
            self.assertEqual([x['adam_id'] for x in summary['succeeded']], ['1001', '1002', '1003'])

    @with_fixed_spc(SPCK, SEED)
    def test_batch_failure_does_not_abort_remaining_tracks_and_respects_overwrite(self) -> None:
        world = BatchMockWorld(fail_adam_ids={'1002'})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'partial'
            out_dir.mkdir()
            sentinel = b'ORIGINAL-KEEP'
            (out_dir / '1-01 Track One.m4a').write_bytes(sentinel)
            summary = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                'alac', str(out_dir),
            )
            self.assertEqual(summary['total'], 3)
            self.assertEqual(summary['succeeded_count'], 1)
            self.assertEqual(summary['skipped_count'], 1)
            self.assertEqual(summary['failed_count'], 1)
            self.assertEqual([x['adam_id'] for x in summary['succeeded']], ['1003'])
            self.assertEqual([x['adam_id'] for x in summary['skipped']], ['1001'])
            self.assertEqual([x['adam_id'] for x in summary['failed']], ['1002'])
            self.assertEqual((out_dir / '1-01 Track One.m4a').read_bytes(), sentinel)

            first_dispatches = [
                url for _, url in world.requests if url.endswith('/subPlaybackDispatch')
            ]
            self.assertEqual(len(first_dispatches), 4)
            self.assertEqual(world.dispatch_attempts['1002'], 3)
            world.fail_adam_ids.clear()
            summary2 = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                'alac', str(out_dir),
            )
            self.assertEqual(summary2['succeeded_count'], 1)
            self.assertEqual(summary2['skipped_count'], 2)
            self.assertEqual(summary2['failed_count'], 0)
            self.assertEqual([x['adam_id'] for x in summary2['succeeded']], ['1002'])
            self.assertEqual([x['adam_id'] for x in summary2['skipped']], ['1001', '1003'])
            self.assertTrue((out_dir / '1-02 Track Two.m4a').is_file())
            all_dispatches = [
                url for _, url in world.requests if url.endswith('/subPlaybackDispatch')
            ]
            self.assertEqual(len(all_dispatches) - len(first_dispatches), 1)

            overwritten = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                'alac', str(out_dir), overwrite=True,
            )
            self.assertEqual(overwritten['succeeded_count'], 3)
            self.assertEqual(overwritten['skipped_count'], 0)
            self.assertEqual(overwritten['failed_count'], 0)
            self.assertNotEqual((out_dir / '1-01 Track One.m4a').read_bytes(), sentinel)

    @with_fixed_spc(SPCK, SEED)
    def test_batch_retries_transient_track_failure_until_success(self) -> None:
        world = BatchMockWorld(fail_attempts={'1002': 2})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            with patch('hiro.runtime.time.sleep'):
                summary = rt.run(
                    'https://music.apple.com/jp/album/demo/9000',
                    'alac', str(root / 'retry'),
                )

            self.assertEqual(summary['succeeded_count'], 3)
            self.assertEqual(summary['failed_count'], 0)
            self.assertEqual(world.dispatch_attempts['1002'], 3)
            self.assertTrue((root / 'retry' / '1-02 Track Two.m4a').is_file())

    @with_fixed_spc(SPCK, SEED)
    def test_run_batch_mixed_urls_and_invalid_entry_continues(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'mixed'
            summary = rt.run_batch(
                [
                    'https://music.apple.com/jp/song/5001',
                    'not-a-valid-url',
                    'https://music.apple.com/jp/album/demo/9000',
                ],
                'alac', str(out_dir), tracks='2',
            )
            self.assertEqual(summary['mode'], 'batch')
            self.assertEqual(summary['total'], 3)
            self.assertEqual(summary['succeeded_count'], 2)
            self.assertEqual(summary['failed_count'], 1)
            self.assertEqual([x['adam_id'] for x in summary['succeeded']], ['5001', '1002'])
            self.assertTrue((out_dir / '5001.m4a').is_file())
            self.assertTrue((out_dir / '1-02 Track Two.m4a').is_file())

    def test_batch_rejects_regular_file_as_output_dir(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            existing = root / 'not_a_dir.m4a'
            existing.write_bytes(b'x')
            with self.assertRaises(ConfigError):
                rt.run('https://music.apple.com/jp/album/demo/9000', 'alac', str(existing))

    @with_fixed_spc(SPCK, SEED)
    def test_dir_template_codec_quality_deferred_resolution_single_album_and_fallback(self) -> None:
        world = BatchMockWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'out'

            # Album download resolves {codec} and {quality} from the actual HLS variant.
            album_res = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                quality='alac',
                out=str(out_dir),
                tracks='1-2',
                dir_template='{album} [{codec} {quality}]',
                embed_metadata=False,
                embed_artwork=False,
                fetch_lyrics=False,
                faststart=False,
                alac_repair=False,
                skip_precheck=True,
                song_concurrency=2,
            )
            self.assertEqual(album_res['succeeded_count'], 2)
            expected_dir = out_dir / 'Demo Album [ALAC 16-bit 44.1kHz]'
            self.assertEqual(Path(album_res['output_dir']), expected_dir)
            self.assertEqual(sorted(p.name for p in out_dir.iterdir()), ['Demo Album [ALAC 16-bit 44.1kHz]'])
            for item in album_res['succeeded']:
                self.assertEqual(Path(item['output']).parent, expected_dir)
                self.assertTrue(Path(item['output']).is_file())

            # Quality fallback (hi-res unavailable -> falls back to aac) lands in the actual AAC folder.
            world.master = '\n'.join([
                '#EXTM3U',
                '#EXT-X-STREAM-INF:BANDWIDTH=266256,CODECS="mp4a.40.2",AUDIO="audio-stereo-256"',
                'v.m3u8',
            ])
            fallback_out = root / 'fallback'
            single_res = rt.run(
                'https://music.apple.com/jp/album/demo/9000?i=1001',
                quality='hi-res',
                quality_priority=('hi-res', 'aac'),
                out=str(fallback_out) + '/',
                dir_template='{codec}/{quality}',
                embed_metadata=False,
                embed_artwork=False,
                fetch_lyrics=False,
                faststart=False,
                alac_repair=False,
                skip_precheck=True,
            )
            self.assertEqual(
                Path(single_res['output']),
                fallback_out / 'AAC' / '256kbps' / 'Song 1001.m4a',
            )
            self.assertTrue(Path(single_res['output']).is_file())
            self.assertEqual(sorted(p.name for p in fallback_out.iterdir()), ['AAC'])

            # Batch download resolves {codec}/{quality} for playlists without creating empty placeholder dirs.
            batch_out = root / 'batch'
            batch_res = rt.run_batch(
                ['https://music.apple.com/jp/playlist/pl.demo1'],
                quality='aac',
                out=str(batch_out),
                playlist_dir_template='playlists/{playlist} [{codec} {quality}]',
                embed_metadata=False,
                embed_artwork=False,
                fetch_lyrics=False,
                faststart=False,
                alac_repair=False,
                skip_precheck=True,
            )
            self.assertEqual(batch_res['succeeded_count'], 3)
            expected_pl_dir = batch_out / 'playlists' / 'Demo Playlist [AAC 256kbps]'
            self.assertEqual(sorted(p.name for p in (batch_out / 'playlists').iterdir()), ['Demo Playlist [AAC 256kbps]'])
            for item in batch_res['succeeded']:
                self.assertEqual(Path(item['output']).parent, expected_pl_dir)
                self.assertTrue(Path(item['output']).is_file())

    @with_fixed_spc(SPCK, SEED)
    def test_dispatch_only_batch_keeps_video_extension_in_dry_run_and_download(self) -> None:
        urls = ['https://music.apple.com/jp/music-video/demo/1001', 'https://music.apple.com/jp/song/demo/1002']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, BatchMockWorld())
            template = '{title} {tag} {codec}'
            stdout = io.StringIO()
            with patch.object(Runtime, 'create', return_value=rt), \
                 patch('hiro.cli.request_developer_token', return_value='dev-tok'), \
                 patch('hiro.cli.request_media_user_token', return_value='mut-tok'), \
                 patch('hiro.cli.request_master_playlist', side_effect=PlaylistError('no hls')), \
                 contextlib.redirect_stdout(stdout):
                rc = cli.main(['run', *urls, '-o', tmp, '--state', str(root / 'state'),
                               '--name-template', template, '--dry-run'])
            self.assertEqual(rc, 0)
            planned = json.loads(stdout.getvalue())['tracks']
            with patch('hiro.runtime.request_developer_token', return_value='dev-tok'), \
                 patch('hiro.runtime.request_media_user_token', return_value='mut-tok'), \
                 patch('hiro.runtime.request_webplayback_manifest', side_effect=PlaylistError('no hls')):
                result = rt.run_batch(urls, out=tmp, name_template=template, skip_precheck=True)
            self.assertEqual(result['failed'], [])
            for tracks in (planned, result['succeeded']):
                self.assertEqual([Path(t['output']).name for t in tracks],
                                 ['Song 1001 ALAC.mp4', 'Song 1002 ALAC.m4a'])

    @with_fixed_spc(SPCK, SEED)
    def test_album_download_applies_album_and_track_content_tags(self) -> None:
        class _RatedBatchWorld(BatchMockWorld):
            def __call__(self, url: str, body: bytes, headers: dict, method: str):
                if '/v1/catalog/' in url and '/albums/9000' in url:
                    payload = {
                        'data': [{
                            'id': '9000',
                            'attributes': {
                                'name': 'Demo Album',
                                'artistName': 'Demo Artist',
                                'contentRating': 'explicit',
                                'isMasteredForItunes': True,
                            },
                            'relationships': {
                                'tracks': {
                                    'data': [
                                        {
                                            'id': '1001',
                                            'type': 'songs',
                                            'attributes': {
                                                'name': 'Track One',
                                                'trackNumber': 1,
                                                'discNumber': 1,
                                                'contentRating': 'explicit',
                                                'isAppleDigitalMaster': True,
                                            },
                                        },
                                        {
                                            'id': '1002',
                                            'type': 'songs',
                                            'attributes': {
                                                'name': 'Track Two',
                                                'trackNumber': 2,
                                                'discNumber': 1,
                                                'isAppleDigitalMaster': False,
                                            },
                                        },
                                    ],
                                },
                            },
                        }],
                    }
                    return FakeResponse(200, json.dumps(payload).encode('utf-8'))
                return super().__call__(url, body, headers, method)

        world = _RatedBatchWorld()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = self._make_runtime(root, world)
            out_dir = root / 'out'
            res = rt.run(
                'https://music.apple.com/jp/album/demo/9000',
                quality='alac',
                out=str(out_dir),
                dir_template='{album} {tag} [{codec}]',
                name_template='{disc}-{track:02d} {title} {tag}',
                embed_metadata=False,
                embed_artwork=False,
                fetch_lyrics=False,
                faststart=False,
                alac_repair=False,
                skip_precheck=True,
            )
            self.assertEqual(res['succeeded_count'], 2)
            expected_dir = out_dir / 'Demo Album [M] [E] [ALAC]'
            self.assertEqual(Path(res['output_dir']), expected_dir)
            self.assertEqual(sorted(p.name for p in out_dir.iterdir()), ['Demo Album [M] [E] [ALAC]'])
            outputs = [Path(item['output']) for item in res['succeeded']]
            self.assertEqual(outputs, [
                expected_dir / '1-01 Track One [M] [E].m4a',
                expected_dir / '1-02 Track Two.m4a',
            ])
            for path in outputs:
                self.assertTrue(path.is_file())

            # When catalog omits contentRating but dispatch provides explicit=1,
            # actual downloads resolve {tag} from merged dispatch metadata just like --dry-run.
            class _DispatchRatedWorld(BatchMockWorld):
                def __call__(self, url: str, body: bytes, headers: dict, method: str):
                    if url.endswith('/subPlaybackDispatch'):
                        req_doc = plistlib.loads(body)
                        adam_id = str(req_doc.get('salableAdamId'))
                        doc = {
                            'status': 0,
                            'songList': [{
                                'songId': int(adam_id),
                                'mp-hls-playlist-url': f'https://cdn.example/{adam_id}/master.m3u8',
                                'metadata': {'itemName': f'Song {adam_id}', 'explicit': 1},
                            }],
                        }
                        return FakeResponse(200, plistlib.dumps(doc))
                    return super().__call__(url, body, headers, method)

            disp_rt = self._make_runtime(root / 'disp_state', _DispatchRatedWorld())
            for label, tmpl, expected_name in (
                ('tag_only', '{title} {tag}', 'Track One [E].m4a'),
                ('tag_and_codec', '{title} {tag} {codec}', 'Track One [E] ALAC.m4a'),
            ):
                disp_out = root / f'disp_{label}'
                disp_res = disp_rt.run(
                    'https://music.apple.com/jp/album/demo/9000',
                    quality='alac',
                    out=str(disp_out),
                    tracks='1',
                    name_template=tmpl,
                    embed_metadata=False,
                    embed_artwork=False,
                    fetch_lyrics=False,
                    faststart=False,
                    alac_repair=False,
                    skip_precheck=True,
                )
                self.assertEqual(disp_res['succeeded_count'], 1)
                self.assertEqual(Path(disp_res['succeeded'][0]['output']).name, expected_name)
                self.assertTrue(Path(disp_res['succeeded'][0]['output']).is_file())

    @with_fixed_spc(SPCK, SEED)
    def test_mixed_quality_album_playlist_and_artist_do_not_split_folders(self) -> None:
        masters_by_track = {
            '1001': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1500000,CODECS="alac",AUDIO="audio-alac-stereo-44100-24"\nv.m3u8',
            '1002': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1800000,CODECS="alac",AUDIO="audio-alac-stereo-48000-24"\nv.m3u8',
            '1003': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="alac",AUDIO="audio-alac-stereo-44100-16"\nv.m3u8',
            '2001': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1500000,CODECS="alac",AUDIO="audio-alac-stereo-44100-24"\nv.m3u8',
            '2002': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1800000,CODECS="alac",AUDIO="audio-alac-stereo-48000-24"\nv.m3u8',
            '2003': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="alac",AUDIO="audio-alac-stereo-44100-16"\nv.m3u8',
            '3001': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="alac",AUDIO="audio-alac-stereo-44100-16"\nv.m3u8',
            '3002': '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000000,CODECS="alac",AUDIO="audio-alac-stereo-44100-16"\nv.m3u8',
        }

        class _MixedQualityWorld(BatchMockWorld):
            def __init__(self) -> None:
                super().__init__()
                self.dispatch_ids: list[str] = []

            def __call__(self, url: str, body: bytes, headers: dict, method: str):
                if '/v1/catalog/' in url and '/albums/9000' in url:
                    payload = {
                        'data': [{
                            'id': '9000',
                            'attributes': {
                                'name': 'Mixed Album',
                                'artistName': 'Demo Artist',
                                'contentRating': 'explicit',
                            },
                            'relationships': {
                                'tracks': {
                                    'data': [
                                        {'id': '1001', 'type': 'songs', 'attributes': {'name': 'One', 'trackNumber': 1, 'discNumber': 1}},
                                        {'id': '1002', 'type': 'songs', 'attributes': {'name': 'Two', 'trackNumber': 2, 'discNumber': 1}},
                                        {'id': '1003', 'type': 'songs', 'attributes': {'name': 'Three', 'trackNumber': 3, 'discNumber': 1}},
                                    ],
                                },
                            },
                        }],
                    }
                    return FakeResponse(200, json.dumps(payload).encode('utf-8'))
                if '/v1/catalog/' in url and '/artists/555/albums' in url:
                    payload = {
                        'data': [
                            {'id': '9000', 'type': 'albums', 'attributes': {'name': 'Mixed Album', 'artistName': 'Demo Artist'}},
                            {'id': '9002', 'type': 'albums', 'attributes': {'name': 'CD Album', 'artistName': 'Demo Artist'}},
                        ],
                    }
                    return FakeResponse(200, json.dumps(payload).encode('utf-8'))
                if '/v1/catalog/' in url and '/artists/555' in url:
                    payload = {'data': [{'id': '555', 'type': 'artists', 'attributes': {'name': 'Demo Artist'}}]}
                    return FakeResponse(200, json.dumps(payload).encode('utf-8'))
                if '/v1/catalog/' in url and '/albums/9002' in url:
                    payload = {
                        'data': [{
                            'id': '9002',
                            'attributes': {'name': 'CD Album', 'artistName': 'Demo Artist'},
                            'relationships': {
                                'tracks': {
                                    'data': [
                                        {'id': '3001', 'type': 'songs', 'attributes': {'name': 'Four', 'trackNumber': 1, 'discNumber': 1}},
                                        {'id': '3002', 'type': 'songs', 'attributes': {'name': 'Five', 'trackNumber': 2, 'discNumber': 1}},
                                    ],
                                },
                            },
                        }],
                    }
                    return FakeResponse(200, json.dumps(payload).encode('utf-8'))
                if url.endswith('/subPlaybackDispatch'):
                    req_doc = plistlib.loads(body)
                    self.dispatch_ids.append(str(req_doc.get('salableAdamId')))
                if url.endswith('/master.m3u8'):
                    adam_id = url.rstrip('/').split('/')[-2]
                    if adam_id in masters_by_track:
                        return FakeResponse(200, masters_by_track[adam_id].encode('utf-8'))
                return super().__call__(url, body, headers, method)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            world = _MixedQualityWorld()
            rt = self._make_runtime(root, world)

            # 1) Mixed-quality album keeps ONE folder using the highest quality while preserving per-track filenames.
            album_out = root / 'album_out'
            album_res = rt.run(
                'https://music.apple.com/jp/album/mixed/9000',
                quality='alac',
                out=str(album_out),
                dir_template='{album} [{quality}] {tag}',
                name_template='{disc}-{track:02d} {title} [{quality}]',
                embed_metadata=False,
                embed_artwork=False,
                fetch_lyrics=False,
                faststart=False,
                alac_repair=False,
                skip_precheck=True,
                song_concurrency=3,
            )
            self.assertEqual(album_res['succeeded_count'], 3)
            expected_album_dir = album_out / 'Mixed Album [24-bit 48kHz] [E]'
            self.assertEqual(Path(album_res['output_dir']), expected_album_dir)
            self.assertEqual([p.name for p in album_out.iterdir()], ['Mixed Album [24-bit 48kHz] [E]'])
            self.assertEqual(
                [Path(item['output']) for item in album_res['succeeded']],
                [
                    expected_album_dir / '1-01 One [24-bit 44.1kHz].m4a',
                    expected_album_dir / '1-02 Two [24-bit 48kHz].m4a',
                    expected_album_dir / '1-03 Three [16-bit 44.1kHz].m4a',
                ],
            )
            # Prefetched dispatches are reused without re-dispatching each track.
            self.assertEqual(sorted(world.dispatch_ids), ['1001', '1002', '1003'])

            # 2) Playlist with {codec}/{quality} in playlist_dir_template also stays in one folder.
            pl_out = root / 'pl_out'
            pl_res = rt.run_batch(
                ['https://music.apple.com/jp/playlist/pl.demo1'],
                quality='alac',
                out=str(pl_out),
                playlist_dir_template='playlists/{playlist} [{codec} {quality}]',
                embed_metadata=False,
                embed_artwork=False,
                fetch_lyrics=False,
                faststart=False,
                alac_repair=False,
                skip_precheck=True,
                song_concurrency=2,
            )
            self.assertEqual(pl_res['succeeded_count'], 3)
            expected_pl_dir = pl_out / 'playlists' / 'Demo Playlist [ALAC 24-bit 48kHz]'
            self.assertEqual([p.name for p in (pl_out / 'playlists').iterdir()], ['Demo Playlist [ALAC 24-bit 48kHz]'])
            for item in pl_res['succeeded']:
                self.assertEqual(Path(item['output']).parent, expected_pl_dir)

            # 3) Artist collection isolates each album's folder quality independently.
            artist_out = root / 'artist_out'
            artist_res = rt.run(
                'https://music.apple.com/jp/artist/demo/555',
                quality='alac',
                out=str(artist_out),
                dir_template='{album} [{quality}]',
                embed_metadata=False,
                embed_artwork=False,
                fetch_lyrics=False,
                faststart=False,
                alac_repair=False,
                skip_precheck=True,
                song_concurrency=2,
            )
            self.assertEqual(artist_res['succeeded_count'], 5)
            self.assertEqual(
                sorted(p.name for p in artist_out.iterdir()),
                ['CD Album [16-bit 44.1kHz]', 'Mixed Album [24-bit 48kHz]'],
            )


class CliBatchAndNetOptionsTests(unittest.TestCase):
    def test_parser_supports_batch_tracks_timeout_retries(self) -> None:
        parser = cli.build_parser()
        args_run = parser.parse_args([
            'run', 'https://music.example/song/1', 'https://music.example/song/2',
            '--batch-file', 'urls.txt', '--tracks', '1,3-4', '--overwrite',
            '--timeout', '45.5', '--retries', '3', '-o', 'out_dir',
        ])
        self.assertEqual(args_run.urls, ['https://music.example/song/1', 'https://music.example/song/2'])
        self.assertEqual(args_run.batch_file, 'urls.txt')
        self.assertEqual(args_run.tracks, '1,3-4')
        self.assertTrue(args_run.overwrite)
        self.assertEqual(args_run.timeout, 45.5)
        self.assertEqual(args_run.retries, 3)

        args_login = parser.parse_args(['login', '--email', 'u@example.com', '--timeout', '12', '--retries', '0'])
        self.assertEqual(args_login.timeout, 12.0)
        self.assertEqual(args_login.retries, 0)

        args_doc = parser.parse_args(['doctor', '--net', '--timeout', '8', '--retries', '1'])
        self.assertEqual(args_doc.timeout, 8.0)
        self.assertEqual(args_doc.retries, 1)

    def test_cli_run_batch_exit_code_reflects_failures_and_forwards_net_opts(self) -> None:
        captured = {}
        real_create = Runtime.create

        def spy_create(cls, *args, **kwargs):
            captured['create_kwargs'] = dict(kwargs)
            return real_create(*args, **kwargs)

        def fake_run_batch(self, urls, quality='alac', out=None, **kwargs):
            captured['urls'] = list(urls)
            captured['kwargs'] = dict(kwargs)
            return {'mode': 'batch', 'total': 2, 'succeeded_count': 1, 'failed_count': 1, 'succeeded': [{'adam_id': '1'}], 'failed': [{'adam_id': '2'}]}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'list.txt'
            manifest.write_text('https://music.example/song/2\n', encoding='utf-8')
            out_buf = io.StringIO()
            with patch.object(Runtime, 'create', classmethod(spy_create)), \
                 patch.object(Runtime, 'run_batch', fake_run_batch), \
                 contextlib.redirect_stdout(out_buf):
                rc = cli.main([
                    'run', 'https://music.example/song/1',
                    '--batch-file', str(manifest),
                    '--tracks', '1-2',
                    '--timeout', '25',
                    '--retries', '4',
                    '--state', str(root / 'state'),
                ])
        self.assertEqual(rc, 1)
        self.assertEqual(captured['urls'], ['https://music.example/song/1', 'https://music.example/song/2'])
        self.assertEqual(captured['kwargs']['tracks'], '1-2')
        self.assertEqual(captured['create_kwargs']['timeout'], 25.0)
        self.assertEqual(captured['create_kwargs']['retries'], 4)

    def test_cli_run_single_album_returns_nonzero_when_failed_count_positive(self) -> None:
        def fake_run(self, url, quality='alac', out=None, **kwargs):
            return {'mode': 'batch', 'total': 2, 'succeeded_count': 1, 'failed_count': 1, 'succeeded': [], 'failed': [{'adam_id': '2'}]}

        with tempfile.TemporaryDirectory() as tmp:
            out_buf = io.StringIO()
            with patch.object(Runtime, 'run', fake_run), contextlib.redirect_stdout(out_buf):
                rc = cli.main(['run', 'https://music.example/jp/album/9000', '--state', tmp])
        self.assertEqual(rc, 1)

    def test_cli_run_rejects_missing_urls_and_invalid_net_flags(self) -> None:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc_no_url = cli.main(['run'])
            rc_bad_timeout = cli.main(['run', 'https://music.example/song/1', '--timeout', '0'])
            rc_bad_retries = cli.main(['run', 'https://music.example/song/1', '--retries', '-1'])
        self.assertEqual(rc_no_url, 2)
        self.assertEqual(rc_bad_timeout, 2)
        self.assertEqual(rc_bad_retries, 2)

    def test_cli_doctor_net_forwards_timeout_and_retries(self) -> None:
        captured = {}

        class FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        out_buf = io.StringIO()
        with patch('hiro.net.HttpClient', FakeClient), \
             patch('hiro.doctor.probe_endpoints', return_value={'ok': True}), \
             contextlib.redirect_stdout(out_buf):
            rc = cli.main(['doctor', '--net', '--timeout', '9.5', '--retries', '1'])
        self.assertEqual(rc, 0)
        self.assertEqual(captured['timeout'], 9.5)
        self.assertEqual(captured['retries'], 1)

    def test_runtime_create_defaults_match_default_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = Runtime.create(tmp, timeout=18.0, retries=3)
            self.assertEqual(rt.http.timeout, 18.0)
            self.assertEqual(rt.http.retries, 3)
            rt.http.close()
            rt_def = Runtime.create(tmp)
            self.assertEqual(rt_def.http.timeout, 30.0)
            self.assertEqual(rt_def.http.retries, DEFAULT_RETRIES)
            rt_def.http.close()


if __name__ == '__main__':
    unittest.main()