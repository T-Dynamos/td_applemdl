import unittest
from itertools import product
from unittest import mock
import base64
import json
import plistlib
import tempfile
from pathlib import Path

from hiro.auth.adi_state import PROFILE_STORE, StateBody
from hiro.auth.profile import DeviceProfile
from hiro.auth.store import STORE_BAG_URL, CookieJar, StoreSession
from tests._fixtures_ckc import build_ckc_for_test, with_fixed_spc
from hiro import spc as spc_mod
from hiro import cli
from hiro.config import load_config
from hiro.live import CatalogTrack, _join
from hiro.media import strip_protection
from tests._fixtures_mp4 import build_init, build_segment, read_mp4_metadata
from hiro.runtime import MediaOutputs, Runtime
from hiro.identity import build_identity

SPCK = bytes(range(1, 17))
SEED = 7
CONTENT_KEY = bytes(range(16, 32))
CONTENT_IV = bytes(range(32, 48))


class FakeSap:
    def sign(self, body: bytes) -> bytes:
        return b'SIG'


class FakeResponse:
    def __init__(self, status, body=b'', headers=None):
        self.status = status
        self.body = body
        self.headers = headers or []
        self.text = lambda: body.decode('utf-8', 'replace')


class FakeHttp:
    # Minimal stand-in for HttpClient: dispatch is delegated to a handler.

    def __init__(self, handler):
        self.handler = handler

    def request(self, method, url, headers=None, body=None):
        return self.handler(url, body or b'', headers or {}, method)

    def get(self, url, **kwargs):
        return self.request('GET', url, **kwargs)


class FakeWorld:
    def __init__(self, cert_der):
        self.init = build_init()
        self.samples = [bytes((i * 5) & 0xFF for i in range(48))]
        self.segment = build_segment(self.samples, CONTENT_KEY)
        self.media = '\n'.join(['#EXTM3U', '#EXT-X-MAP:URI="init.mp4"',
                                 '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://amp-api.example/p1/c1"',
                                 'seg1.m4s'])
        self.master = '\n'.join(['#EXTM3U',
                                 '#EXT-X-STREAM-INF:BANDWIDTH=100,CODECS="alac",AUDIO="audio-alac-stereo-48000-24"',
                                 'v.m3u8'])
        self.materials = spc_mod._parse_with_materials(
            spc_mod.build_spc(cert_der, 'skd://amp-api.example/p1/c1', 1234, spck=SPCK, seed=SEED).data,
            SPCK)
        self.requests = []

    def __call__(self, url, body, headers, method):
        self.requests.append((url, body, headers, method))
        if method == 'GET' and url.rstrip('/').endswith('music.apple.com'):
            return FakeResponse(200, b'<html><script src="/assets/index~a.js"></script></html>')
        if 'index~a.js' in url:
            return FakeResponse(200, b'var t="eyJhbGciOiJFUzI1NiJ9.eyJpc3MiOiJhbXAifQ.c2ln";')
        if url.endswith('master.m3u8'):
            return FakeResponse(200, self.master.encode())
        if url.endswith('v.m3u8'):
            return FakeResponse(200, self.media.encode())
        if url.endswith('seg1.m4s'):
            return FakeResponse(200, self.segment)
        if url.endswith('init.mp4'):
            return FakeResponse(200, self.init)
        if 'create' in url and 'Token' in url:
            return FakeResponse(200, json.dumps({'token': 'media-token'}).encode())
        if url.endswith('/subPlaybackDispatch'):
            doc = {'status': 0, 'songList': [{'songId': 1234, 'mp-hls-playlist-url': 'https://cdn.example/master.m3u8'}]}
            return FakeResponse(200, plistlib.dumps(doc))
        if url.endswith('/webPlayback'):
            return FakeResponse(200, json.dumps({'data': [{'attributes': {'hls': 'https://cdn.example/master.m3u8'}}]}).encode())
        if url.endswith('/fps'):
            blob = build_ckc_for_test(r1=self.materials.r1,
                                       anti_replay_seed=self.materials.anti_replay_seed,
                                       sk=self.materials.sk, content_key=CONTENT_KEY,
                                       content_iv=CONTENT_IV)
            return FakeResponse(200, json.dumps({'version': 1, 'status': 0,
                                                 'ckc': base64.b64encode(blob).decode()}).encode())
        return FakeResponse(404)


class TestRuntime(Runtime):
    def open_sap(self, client, platform: str = 'android'):
        self.last_sap_platform = platform
        return FakeSap()

    def store_session(self):
        return StoreSession(guid='g', user_agent='ua', machine_id='mid',
                            storefront='sf', cookies=CookieJar(),
                            account={'dsPersonId': '1', 'passwordToken': 'pt'})


class RuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.state = Path(self.folder.name)
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        import datetime
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'fps')])
        now = datetime.datetime(2024, 1, 1)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(1)
                .not_valid_before(now).not_valid_after(now + datetime.timedelta(days=30))
                .sign(key, hashes.SHA256()))
        self.cert_der = cert.public_bytes(serialization.Encoding.DER)
        (self.state / 'fps_cert.der').write_bytes(self.cert_der)
        self.identity = build_identity('4b83c5e60a33f2d6')
        profile = DeviceProfile(android_id=self.identity.android_id, guid=self.identity.guid,
                                state=StateBody(profile=PROFILE_STORE, profile_data=bytes(60),
                                                secondary=bytes(272), encrypted_seed=bytes(32),
                                                extra_data=bytes(8)))
        (self.state / 'device.json').write_text(json.dumps(profile.to_dict()), encoding='utf-8')
        self.store_state = Path(self.folder.name) / 'store_state'
        self.store_state.mkdir()
        (self.store_state / 'device.json').write_text(json.dumps(profile.to_dict()), encoding='utf-8')
        (self.state / 'store.json').write_text(json.dumps({'guid': 'g', 'user_agent': 'ua',
                                                            'machine_id': 'mid', 'storefront': 'sf',
                                                            'cookies': [], 'account': {}}), encoding='utf-8')

    def tearDown(self) -> None:
        self.folder.cleanup()

    def _runtime(self) -> TestRuntime:
        world = FakeWorld(self.cert_der)
        runtime = TestRuntime.create(self.state, http=FakeHttp(world), clock=lambda: 1700000000.0,
                                     user_agent='ua', store_state=self.store_state)
        runtime.world = world
        return runtime

    def test_missing_state_raises(self) -> None:
        runtime = Runtime.create(self.state, http=FakeHttp(lambda *a: None), clock=lambda: 0.0)
        self.assertIsNotNone(runtime.device())
        empty = self.state / 'empty_state'
        empty.mkdir()
        missing_rt = Runtime.create(empty, http=FakeHttp(lambda *a: None), clock=lambda: 0.0)
        self.assertIsNone(missing_rt.device())
        with self.assertRaises(Exception):
            missing_rt.store_session()

    @with_fixed_spc(SPCK, SEED)
    def test_run_produces_plaintext(self) -> None:
        runtime = self._runtime()
        out = self.state / 'out.mp4'
        summary = runtime.run('https://music.apple.com/us/song/x/1234', 'alac', str(out),
                              )
        self.assertTrue(out.exists())
        data = out.read_bytes()
        self.assertTrue(data.startswith(b'\x00\x00\x00\x1cftypM4A '))
        self.assertNotIn(b'moof', data)
        self.assertNotIn(b'sinf', data)
        self.assertNotIn(b'enca', data)
        self.assertTrue(data.endswith(b''.join(runtime.world.samples)))
        self.assertEqual(summary['quality'], 'alac')
        self.assertEqual(summary['source'], 'subplayback')
        self.assertIn('key_uri', summary)
        self.assertFalse(any('/webPlayback' in req[0] for req in runtime.world.requests))

    @with_fixed_spc(SPCK, SEED)
    def test_independent_lyrics_and_artwork_outputs(self):
        runtime = self._runtime()
        parser = cli.build_parser()
        track = CatalogTrack(adam_id='1234', title='Demo', artwork_url='https://example.org/cover.jpg')
        ttml = '<tt><body><div><p begin="00:01.00">Hello</p></div></body></tt>'
        image = b'\xff\xd8\xff\xe0' + bytes(32)
        switches = ('embed-lyrics', 'lyrics-sidecar', 'embed-artwork', 'artwork-sidecar')
        cases = [
            ([f'--no-{key}' for key, on in zip(switches, enabled) if not on], enabled)
            for enabled in product((True, False), repeat=4)
        ]
        cases.extend([
            (['--no-sidecars'], (True, False, True, False)),
            (['--no-lyrics', '--lyrics-sidecar'], (False, False, True, True)),
            (['--no-artwork', '--artwork-sidecar'], (True, True, False, False)),
            (['--no-metadata', '--no-embed-artwork', '--no-embed-lyrics'], (False, True, False, True)),
        ])
        for index, (flags, enabled) in enumerate(cases):
            embed_lyrics, lyric_file, embed_artwork, cover_file = enabled
            path = self.state / str(index) / 'song.m4a'
            args = parser.parse_args(['run', 'https://music.apple.com/us/song/x/1234', '--state', str(self.state), '-o', str(path), *flags])
            with (
                self.subTest(flags=flags),
                mock.patch.object(Runtime, 'create', return_value=runtime),
                mock.patch.object(cli, 'emit_action_output') as emit,
                mock.patch.object(runtime, '_resolve_song_meta', return_value=track),
                mock.patch.object(runtime, '_ensure_amp_lyrics_tokens', return_value=('dev', 'user', '')),
                mock.patch('hiro.runtime.fetch_amp_lyrics', return_value={'ttml': ttml}) as lyrics,
                mock.patch('hiro.runtime.fetch_artwork_cached', return_value=(image, 'image/jpeg')) as artwork,
            ):
                self.assertEqual(cli._run(args), 0)
                summary = emit.call_args.args[1]
                tags = read_mp4_metadata(path)
                self.assertEqual(lyrics.called, embed_lyrics or lyric_file)
                self.assertEqual(artwork.called, embed_artwork or cover_file)
                self.assertEqual(bool(tags.get('lyrics')), embed_lyrics)
                self.assertEqual(bool(tags.get('artwork_bytes')), embed_artwork)
                self.assertEqual(summary['artwork_embedded'], embed_artwork)
                self.assertEqual(bool(summary['artwork_sidecar']), cover_file)
                self.assertEqual(bool(summary['lyrics_sidecar']), lyric_file)
                status = 'embedded' if embed_lyrics else 'sidecar' if lyric_file else 'disabled'
                self.assertEqual(summary['lyrics_status'], status)
                self.assertEqual(path.with_suffix('.lrc').exists(), lyric_file)
                self.assertEqual(path.with_name('cover.jpg').exists(), cover_file)
                if lyric_file:
                    self.assertIn('Hello', path.with_suffix('.lrc').read_text(encoding='utf-8'))
                if cover_file:
                    self.assertEqual(path.with_name('cover.jpg').read_bytes(), image)

    @with_fixed_spc(SPCK, SEED)
    def test_batch_embeds_lyrics_and_writes_only_cover(self):
        runtime = self._runtime()
        track = CatalogTrack(adam_id='1234', title='Demo', artwork_url='https://example.org/cover.jpg')
        ttml = '<tt><body><div><p begin="00:01.00">Hello</p></div></body></tt>'
        folder = self.state / 'batch'
        with (
            mock.patch.object(runtime, '_resolve_song_meta', return_value=track),
            mock.patch.object(runtime, '_ensure_amp_lyrics_tokens', return_value=('dev', 'user', '')),
            mock.patch('hiro.runtime.fetch_amp_lyrics', return_value={'ttml': ttml}),
            mock.patch('hiro.runtime.fetch_artwork_cached', return_value=(b'cover', 'image/jpeg')),
        ):
            result = runtime.run_batch(['https://music.apple.com/us/song/x/1234'], out=str(folder),
                                       media_outputs=MediaOutputs(lyrics_sidecar=False), song_concurrency=1)
        self.assertEqual(result['failed'], [])
        song = Path(result['succeeded'][0]['output'])
        self.assertIsNone(result['succeeded'][0]['lyrics_sidecar'])
        self.assertEqual(result['succeeded'][0]['artwork_sidecar'], str(song.with_name('cover.jpg')))
        self.assertIn('Hello', read_mp4_metadata(song)['lyrics'])
        self.assertTrue(read_mp4_metadata(song)['artwork_bytes'])
        self.assertFalse(song.with_suffix('.lrc').exists())
        self.assertEqual(song.with_name('cover.jpg').read_bytes(), b'cover')

    def test_legacy_namespace_needs_no_individual_switches(self):
        args = cli.build_parser().parse_args(['run', 'https://music.apple.com/us/song/x/1234'])
        for field in ('embed_lyrics', 'embed_artwork', 'lyrics_sidecar', 'artwork_sidecar'):
            delattr(args, field)
        with mock.patch.object(Runtime, 'create') as create, mock.patch.object(cli, 'emit_action_output'):
            create.return_value.run.return_value = {}
            self.assertEqual(cli._run(args), 0)
            self.assertNotIn('media_outputs', create.return_value.run.call_args.kwargs)

    def test_output_config_and_batch_overrides(self):
        cfg = self.state / 'hiro.toml'
        cfg.write_text('[run]\nartwork = false\nembed_lyrics = false\nlyrics_sidecar = false\n'
                       'embed_artwork = false\nartwork_sidecar = false\n', encoding='utf-8')
        parser = cli.build_parser(config=load_config(cfg))
        urls = ['https://music.apple.com/us/song/x/1234', 'https://music.apple.com/us/song/y/2345']
        self.assertTrue(parser.parse_args(['run', *urls]).no_artwork)
        args = parser.parse_args(['run', *urls, '--artwork', '--embed-lyrics', '--artwork-sidecar'])
        self.assertFalse(args.no_artwork)
        with mock.patch.object(Runtime, 'create') as create, mock.patch.object(cli, 'emit_action_output'):
            create.return_value.run_batch.return_value = {}
            self.assertEqual(cli._run(args), 0)
            options = create.return_value.run_batch.call_args.kwargs
            self.assertEqual(options['media_outputs'], MediaOutputs(lyrics_sidecar=False, embed_artwork=False))

    @with_fixed_spc(SPCK, SEED)
    def test_run_enhanced_hls_source_preserved(self) -> None:
        runtime = self._runtime()
        out = self.state / 'out-hls.mp4'
        summary = runtime.run('https://music.apple.com/us/song/x/1234', 'alac', str(out),
                              source='enhanced-hls')
        self.assertTrue(out.exists())
        self.assertEqual(summary['source'], 'enhanced-hls')
        self.assertTrue(any('/webPlayback' in req[0] for req in runtime.world.requests))
    def test_save_and_load_json(self) -> None:
        runtime = self._runtime()
        runtime.save_json('probe.json', {'value': 7})
        self.assertEqual(json.loads((self.state / 'probe.json').read_text(encoding='utf-8')), {'value': 7})

    def test_open_sap_strips_amd_and_storefront_headers(self) -> None:
        runtime = Runtime.create(self.state, http=FakeHttp(lambda *a: FakeResponse(404)), clock=lambda: 1700000010.0)
        fake_client = mock.Mock()
        fake_client.load_bag.return_value = {'sign-sap-setup-cert': 'https://a', 'sign-sap-setup': 'https://b'}
        fake_client.base_headers.return_value = {
            'User-Agent': 'ua',
            'Content-Type': 'application/x-apple-plist',
            'Accept-Language': 'en-US',
            'X-Apple-Store-Front': '143441',
            'X-Apple-AMD-M': 'mid',
            'X-Apple-AMD': 'otp',
        }
        with mock.patch('hiro.backends.port.open_sap_session', return_value=FakeSap()) as open_sap_mock:
            runtime.open_sap(fake_client)
        passed_headers = open_sap_mock.call_args.args[2]
        self.assertNotIn('X-Apple-AMD', passed_headers)
        self.assertNotIn('X-Apple-AMD-M', passed_headers)
        self.assertNotIn('X-Apple-Store-Front', passed_headers)
        self.assertEqual(passed_headers['User-Agent'], 'ua')
        self.assertEqual(open_sap_mock.call_args.kwargs.get('platform'), 'android')

    def test_open_sap_forwards_platform(self) -> None:
        runtime = Runtime.create(self.state, http=FakeHttp(lambda *a: FakeResponse(404)), clock=lambda: 1700000010.0)
        fake_client = mock.Mock()
        fake_client.load_bag.return_value = {'sign-sap-setup-cert': 'https://a', 'sign-sap-setup': 'https://b'}
        fake_client.base_headers.return_value = {'User-Agent': 'ua'}
        for platform in ('android', 'macos'):
            with self.subTest(platform=platform):
                with mock.patch('hiro.backends.port.open_sap_session', return_value=FakeSap()) as open_sap_mock:
                    runtime.open_sap(fake_client, platform=platform)
                self.assertEqual(open_sap_mock.call_args.kwargs.get('platform'), platform)

    def test_login_always_uses_direct_even_with_main_device(self) -> None:
        auth_url = 'https://buy.example/auth/v1/native'
        for label, kwargs in (('default', {}),):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / 'state'
                state.mkdir()
                # 即使主状态目录存在 device.json，默认与 --no-pet 也必须直连而非走 GSA+PET
                (state / 'device.json').write_text(
                    (self.state / 'device.json').read_text(encoding='utf-8'), encoding='utf-8')
                seen = []

                def handler(url, body, headers, method):
                    seen.append((method, url, dict(headers), body))
                    if method == 'GET' and url.startswith(STORE_BAG_URL):
                        return FakeResponse(200, plistlib.dumps({
                            'authenticateAccount': auth_url,
                            'storeFrontId': '143462',
                            'storefront-header-suffix': '-1,31',
                        }))
                    if method == 'POST' and url == auth_url:
                        return FakeResponse(
                            200,
                            plistlib.dumps({
                                'm-allowed': True,
                                'action': {'kind': 'SetUserAndReset'},
                                'dsPersonId': '99002',
                                'passwordToken': 'direct-store-token',
                            }),
                            headers=[('x-set-apple-store-front', '143462-1,31')],
                        )
                    raise AssertionError(f'unexpected request to {url}')

                runtime = TestRuntime.create(state, http=FakeHttp(handler),
                                             clock=lambda: 1700000000.0, user_agent='ua',
                                             store_state=self.store_state)
                result = runtime.login('user@example.com', 'secret', **kwargs)
                self.assertTrue(seen[0][1].startswith(STORE_BAG_URL))
                self.assertEqual(seen[1][1], auth_url)
                _, _, auth_headers, auth_body = seen[1]
                payload = plistlib.loads(auth_body)
                self.assertEqual(payload['password'], 'secret')
                self.assertEqual(payload['guid'], self.identity.guid)
                self.assertNotIn('credentialSource', payload)
                self.assertNotIn('X-DSID', auth_headers)
                self.assertFalse((state / 'account.json').exists())
                self.assertEqual(result['adsid'], '')
                self.assertEqual(result['dsid'], '99002')
                self.assertEqual(runtime.last_sap_platform, 'android')

    def test_login_writes_111b_guid_into_session_json_and_handles_2fa(self) -> None:
        auth_url = 'https://buy.example/auth/v1/native'
        seen = []

        def handler(url, body, headers, method):
            seen.append((method, url, dict(headers), body))
            if method == 'GET' and url.startswith(STORE_BAG_URL):
                return FakeResponse(200, plistlib.dumps({
                    'authenticateAccount': auth_url,
                    'storeFrontId': '143441',
                    'storefront-header-suffix': ' t:amp31',
                }))
            if method == 'POST' and url == auth_url:
                payload = plistlib.loads(body)
                if payload.get('attempt') == '1':
                    return FakeResponse(200, plistlib.dumps({
                        'failureType': '-5000',
                        'errorCode': '-22947',
                        'customerMessage': 'Check the account information you entered and try again.',
                        'm-allowed': False,
                    }))
                return FakeResponse(
                    200,
                    plistlib.dumps({
                        'status': -128,
                        'm-allowed': True,
                        'action': {'kind': 'SetUserAndReset'},
                        'dsPersonId': '99001',
                        'passwordToken': 'pt-2fa-ok',
                    }),
                    headers=[('x-set-apple-store-front', '143462-1,31')],
                )
            raise AssertionError(f'unexpected request to {url}')

        (self.state / 'store.json').unlink(missing_ok=True)
        (self.state / 'session.json').unlink(missing_ok=True)
        runtime = TestRuntime.create(
            self.state, http=FakeHttp(handler), clock=lambda: 1700000000.0,
            user_agent='ua', store_state=self.store_state,
        )
        result = runtime.login('user@example.com', 'secret', two_factor=lambda: '246810')
        self.assertEqual(result['dsid'], '99001')
        self.assertEqual(result['storefront'], '143462-1,31')
        p1 = plistlib.loads(seen[1][3])
        p2 = plistlib.loads(seen[2][3])
        self.assertEqual(p1['guid'], self.identity.guid)
        self.assertEqual(len(p1['guid']), 111)
        self.assertEqual(p1['attempt'], '1')
        self.assertEqual(p2['guid'], self.identity.guid)
        self.assertEqual(p2['attempt'], '2')
        self.assertEqual(p2['password'], 'secret246810')
        session_doc = json.loads((self.state / 'session.json').read_text(encoding='utf-8'))
        store_doc = json.loads((self.state / 'store.json').read_text(encoding='utf-8'))
        self.assertEqual(session_doc['guid'], self.identity.guid)
        self.assertEqual(len(session_doc['guid']), 111)
        self.assertEqual(store_doc['guid'], self.identity.guid)

    def test_login_auto_without_main_device_skips_gsa_and_uses_111b_direct(self) -> None:
        from hiro.errors import ConfigError

        auth_url = 'https://buy.example/auth/v1/native'
        seen = []

        def handler(url, body, headers, method):
            seen.append((method, url, dict(headers), body))
            if method == 'GET' and url.startswith(STORE_BAG_URL):
                return FakeResponse(200, plistlib.dumps({
                    'authenticateAccount': auth_url,
                    'storeFrontId': '143441',
                    'storefront-header-suffix': ' t:amp31',
                }))
            if method == 'POST' and url == auth_url:
                return FakeResponse(
                    200,
                    plistlib.dumps({
                        'status': -128,
                        'm-allowed': True,
                        'action': {'kind': 'SetUserAndReset'},
                        'dsPersonId': '556677',
                        'passwordToken': 'pt-auto-direct',
                    }),
                    headers=[('x-set-apple-store-front', '143462-1,31')],
                )
            raise AssertionError(f'unexpected request to {url}')

        with tempfile.TemporaryDirectory() as tmp:
            empty_state = Path(tmp) / 'empty_state'
            empty_state.mkdir()
            runtime = TestRuntime.create(
                empty_state, http=FakeHttp(handler), clock=lambda: 1700000000.0,
                user_agent='ua', store_state=self.store_state,
            )
            result = runtime.login('user@example.com', 'secret')  # auto (use_pet=None)
            self.assertEqual(result['adsid'], '')
            self.assertEqual(result['dsid'], '556677')
            payload = plistlib.loads(seen[1][3])
            self.assertEqual(payload['guid'], self.identity.guid)
            session_doc = json.loads((empty_state / 'session.json').read_text(encoding='utf-8'))
            self.assertEqual(session_doc['guid'], self.identity.guid)

            # Deprecated use_pet keyword is no longer accepted by Runtime.login
            with self.assertRaises(TypeError):
                runtime.login('user@example.com', 'secret', use_pet=True)  # type: ignore[call-arg]

    def test_run_subplayback_dispatch_3058_and_29004_friendly_hints(self) -> None:
        from hiro.errors import PlaylistError

        for code, expected in (('3058', 'device slot limit'), ('-29004', 'Invalid device state')):
            with self.subTest(code=code):
                def handler(url, body, headers, method, _code=code):
                    if url.endswith('/subPlaybackDispatch'):
                        return FakeResponse(200, plistlib.dumps({'failureType': _code, 'errorCode': _code}))
                    raise AssertionError(f'unexpected request to {url}')

                runtime = TestRuntime.create(
                    self.state, http=FakeHttp(handler), clock=lambda: 1700000000.0,
                    user_agent='ua', store_state=self.store_state,
                )
                with self.assertRaises(PlaylistError) as ctx:
                    runtime.run('https://music.apple.com/jp/song/6833400794',
                                store_state=self.store_state)
                self.assertIn(code, str(ctx.exception))
                self.assertIn(expected, str(ctx.exception))

    @with_fixed_spc(SPCK, SEED)
    def test_fps_cert_cache_hit_skips_network_fetch(self) -> None:
        from hiro.live import FPS_CERT_URL

        runtime = self._runtime()
        out = self.state / 'out-cache.mp4'
        summary = runtime.run(
            'https://music.apple.com/us/song/x/1234', 'alac', str(out),
        )
        self.assertTrue(out.exists())
        self.assertEqual(summary['fps_cert'], {'source': 'cache', 'path': str(self.state / 'fps_cert.der')})
        self.assertFalse(any(req[0] == FPS_CERT_URL for req in runtime.world.requests))

    @with_fixed_spc(SPCK, SEED)
    def test_fps_cert_missing_auto_fetches_and_caches_atomically(self) -> None:
        from hiro.live import FPS_CERT_URL

        cache_file = self.state / 'fps_cert.der'
        cache_file.unlink()
        self.assertFalse(cache_file.exists())

        world = FakeWorld(self.cert_der)
        cert_fetches = []

        def handler(url, body, headers, method):
            if url == FPS_CERT_URL:
                cert_fetches.append((method, url, headers))
                return FakeResponse(200, self.cert_der + self.cert_der)
            return world(url, body, headers, method)

        runtime = TestRuntime.create(
            self.state, http=FakeHttp(handler), clock=lambda: 1700000000.0,
            user_agent='ua', store_state=self.store_state,
        )
        out1 = self.state / 'out-fetch1.mp4'
        summary1 = runtime.run(
            'https://music.apple.com/us/song/x/1234', 'alac', str(out1),
        )
        self.assertEqual(len(cert_fetches), 1)
        self.assertEqual(cert_fetches[0][0], 'GET')
        self.assertTrue(cache_file.is_file())
        self.assertEqual(cache_file.read_bytes(), self.cert_der + self.cert_der)
        self.assertEqual(list(self.state.glob('*.part')), [])
        self.assertEqual(summary1['fps_cert'], {'source': 'fetched', 'path': str(cache_file)})
        self.assertTrue(
            any(req.get('path', '').endswith('skdtool_2021_certbundle.bin') for req in summary1['control_requests'])
        )

        # Second run hits cache and makes no additional certificate request.
        out2 = self.state / 'out-fetch2.mp4'
        summary2 = runtime.run(
            'https://music.apple.com/us/song/x/1234', 'alac', str(out2),
        )
        self.assertEqual(len(cert_fetches), 1)
        self.assertEqual(summary2['fps_cert'], {'source': 'cache', 'path': str(cache_file)})

    def test_fps_cert_auto_fetch_failures_report_manual_guidance(self) -> None:
        from hiro.errors import FpsError, NetError
        from hiro.live import FPS_CERT_URL
        from hiro.runtime import _resolve_fps_certificate

        cache_file = self.state / 'fps_cert.der'
        cases = (
            ('http-503', lambda u, b, h, m: FakeResponse(503, b'unavailable')),
            ('empty-body', lambda u, b, h, m: FakeResponse(200, b'')),
            ('non-der-html', lambda u, b, h, m: FakeResponse(200, b'<html>not a cert</html>')),
            ('truncated-der', lambda u, b, h, m: FakeResponse(200, b'\x30\x82\x05\x50abc')),
            ('network-error', lambda u, b, h, m: (_ for _ in ()).throw(NetError('transport failure', url=u))),
        )
        for label, handler in cases:
            with self.subTest(case=label):
                if cache_file.exists():
                    cache_file.unlink()
                runtime = TestRuntime.create(
                    self.state, http=FakeHttp(handler), clock=lambda: 1700000000.0,
                    user_agent='ua', store_state=self.store_state,
                )
                with self.assertRaises(FpsError) as ctx:
                    _resolve_fps_certificate(runtime)[0]
                msg = str(ctx.exception)
                self.assertIn('--cert', msg)
                self.assertIn(str(cache_file), msg)
                self.assertIn(FPS_CERT_URL, msg)
                self.assertFalse(cache_file.exists())
                self.assertEqual(list(self.state.glob('*.part')), [])

    @with_fixed_spc(SPCK, SEED)
    def test_fps_cert_explicit_path_takes_priority_and_missing_explicit_errors(self) -> None:
        from hiro.errors import ConfigError
        from hiro.live import FPS_CERT_URL

        cache_file = self.state / 'fps_cert.der'
        # Even if cache holds invalid/different bytes, explicit --cert must win.
        cache_file.write_bytes(b'stale-cache-not-used')
        explicit = Path(self.folder.name) / 'custom_fps.der'
        explicit.write_bytes(self.cert_der)

        world = FakeWorld(self.cert_der)

        def handler(url, body, headers, method):
            if url == FPS_CERT_URL:
                raise AssertionError('explicit --cert must not trigger network fetch')
            return world(url, body, headers, method)

        runtime = TestRuntime.create(
            self.state, http=FakeHttp(handler), clock=lambda: 1700000000.0,
            user_agent='ua', store_state=self.store_state,
        )
        out = self.state / 'out-explicit.mp4'
        summary = runtime.run(
            'https://music.apple.com/us/song/x/1234', 'alac', str(out),
            cert_path=explicit,
        )
        self.assertEqual(summary['fps_cert'], {'source': 'explicit', 'path': str(explicit)})
        self.assertEqual(cache_file.read_bytes(), b'stale-cache-not-used')

        missing_explicit = Path(self.folder.name) / 'does_not_exist.der'
        with self.assertRaises(ConfigError) as ctx:
            runtime.run(
                'https://music.apple.com/us/song/x/1234', 'alac',
                str(Path(self.folder.name) / 'out-missing-cert.mp4'),
                cert_path=missing_explicit,
            )
        self.assertIn('--cert', str(ctx.exception))
        self.assertEqual(cache_file.read_bytes(), b'stale-cache-not-used')

    def test_fps_cert_auto_fetch_preserves_clock_offset_against_stale_cdn_date(self) -> None:
        from hiro.live import FPS_CERT_URL
        from hiro.net import Clock
        from hiro.runtime import _resolve_fps_certificate

        cache_file = self.state / 'fps_cert.der'
        cache_file.unlink()
        clock = Clock(offset=0.0)

        def handler(url, body, headers, method):
            if url == FPS_CERT_URL:
                # Simulate HttpClient.request updating clock from a stale cached CDN Date header.
                clock.update_from_headers({'Date': 'Thu, 01 Jan 2026 00:00:00 GMT'})
                return FakeResponse(200, self.cert_der)
            raise AssertionError(f'unexpected request to {url}')

        runtime = TestRuntime.create(
            self.state, http=FakeHttp(handler), clock=clock,
            user_agent='ua', store_state=self.store_state,
        )
        got = _resolve_fps_certificate(runtime)[0]
        self.assertEqual(got, self.cert_der)
        self.assertEqual(clock.offset, 0.0)
