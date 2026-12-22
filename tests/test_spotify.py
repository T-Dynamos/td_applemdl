from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hiro import cli, spotify
from hiro.errors import ConfigError, PlaylistError
from hiro.live import CatalogCollection, CatalogTrack, search_catalog_songs
from hiro.runtime import Runtime
from hiro.spotify import SpotifyPlaylist, SpotifyTrack, TrackMatch


class SpotifyUrlTests(unittest.TestCase):
    def test_detects_playlist_urls_with_locale_and_query(self):
        self.assertTrue(spotify.is_spotify_url('https://open.spotify.com/intl-gb/playlist/abcdefghij1234567890?si=abc'))
        self.assertEqual(
            spotify.spotify_playlist_id('https://open.spotify.com/intl-gb/playlist/abcdefghij1234567890?si=abc'),
            'abcdefghij1234567890',
        )

    def test_rejects_spotify_track_url_as_playlist(self):
        with self.assertRaises(PlaylistError):
            spotify.spotify_playlist_id('https://open.spotify.com/track/abcdefghij1234567890')

    def test_market_must_be_two_ascii_letters(self):
        self.assertEqual(spotify.normalize_market('in'), 'IN')
        with self.assertRaises(ConfigError):
            spotify.normalize_market('USA')


class SpotifyDownloadCacheTests(unittest.TestCase):
    def test_only_successful_tracks_are_cached_and_missing_outputs_are_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output = root / 'track.m4a'
            output.write_bytes(b'audio')
            cache = spotify.SpotifyDownloadCache(root / 'state' / 'spotify-downloads.json')
            reference = {
                'spotify_id': 'spotify-id',
                'apple_music_id': '123',
                'title': 'Song',
                'position': 1,
            }
            cache.queue_input('https://music.apple.com/us/song/123', reference)
            cache.record_batch_results({
                'succeeded': [{
                    'index': 1,
                    'url': 'https://music.apple.com/us/song/123',
                    'adam_id': '123',
                    'output': str(output),
                }],
                'skipped': [],
                'failed': [],
            })
            cache.save()

            loaded = spotify.SpotifyDownloadCache(cache.path)
            self.assertEqual(loaded.completed_track('spotify-id')['output'], str(output.resolve()))
            output.unlink()
            self.assertIsNone(loaded.completed_track('spotify-id'))
            loaded.save()
            self.assertEqual(spotify.SpotifyDownloadCache(cache.path).tracks, {})

    def test_failed_batch_items_are_not_cached(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = spotify.SpotifyDownloadCache(Path(tmp) / 'spotify-downloads.json')
            cache.queue_input('https://music.apple.com/us/song/123', {
                'spotify_id': 'spotify-id',
                'apple_music_id': '123',
                'title': 'Song',
                'position': 1,
            })
            cache.record_batch_results({
                'succeeded': [],
                'skipped': [],
                'failed': [{
                    'index': 1,
                    'url': 'https://music.apple.com/us/song/123',
                    'adam_id': '123',
                    'output': '/missing/track.m4a',
                }],
            })
            cache.save()
            self.assertEqual(cache.tracks, {})
            self.assertFalse(cache.path.exists())


class SpotifyApiTests(unittest.TestCase):
    def test_spotirip_credentials_default_to_xdg_data_home(self):
        with patch.dict('os.environ', {
            'XDG_DATA_HOME': '/tmp/hiro-test-data',
            'SPOTIRIP_LOSSLESS_CREDENTIALS': '',
        }):
            self.assertEqual(
                spotify.spotirip_credentials_path(),
                Path('/tmp/hiro-test-data/spotirip-lossless/credentials.json'),
            )

    def test_spotirip_export_json_is_parsed_for_matching(self):
        payload = {
            'playlist_id': 'abcdefghij1234567890',
            'title': 'Playlist',
            'total_items': 2,
            'tracks': [{
                'position': 1,
                'spotify_id': 'spotify-id',
                'title': 'Song',
                'artists': ['Artist'],
                'isrc': 'USABC1234567',
                'duration_ms': 180000,
            }],
            'unavailable': [{
                'position': 2,
                'title': 'Episode',
                'reason': 'item is not a Spotify track',
            }],
        }
        response = SimpleNamespace(returncode=0, stdout=json.dumps(payload))
        with patch('hiro.spotify.subprocess.run', return_value=response) as run_process:
            playlist = spotify.fetch_spotify_playlist_via_resolver(
                '/usr/bin/td_spotdl',
                '/tmp/spotify/credentials.json',
                'https://open.spotify.com/playlist/abcdefghij1234567890',
            )
        command = run_process.call_args.args[0]
        self.assertEqual(command[:3], ['/usr/bin/td_spotdl', '--export-playlist', '--credentials'])
        self.assertEqual(command[3], '/tmp/spotify/credentials.json')
        self.assertEqual(playlist.title, 'Playlist')
        self.assertEqual(playlist.tracks[0].isrc, 'USABC1234567')
        self.assertEqual(playlist.unavailable[0]['position'], 2)

    def test_token_uses_client_credentials_and_playlist_pagination(self):
        calls = []

        def http(url, body, headers, method):
            calls.append((url, body, headers, method))
            if url == spotify.SPOTIFY_TOKEN_URL:
                return SimpleNamespace(status=200, body=b'{"access_token":"token"}')
            offset = int(url.split('offset=')[1].split('&')[0])
            if offset == 0:
                items = [
                    {'item': {
                        'type': 'track',
                        'id': f'id{index}',
                        'name': f'Track {index}',
                        'artists': [{'name': 'Artist'}],
                        'external_ids': {'isrc': f'USABC{index:07d}'},
                        'duration_ms': 100000,
                    }}
                    for index in range(100)
                ]
                total = 101
            else:
                items = [{'item': {
                    'type': 'track',
                    'id': 'last',
                    'name': 'Last track',
                    'artists': [{'name': 'Artist'}],
                    'external_ids': {},
                    'duration_ms': 90000,
                }}]
                total = 101
            return SimpleNamespace(
                status=200,
                body=json.dumps({'name': 'Playlist', 'total': total, 'items': items}).encode(),
            )

        token = spotify.fetch_spotify_access_token(http, 'client', 'secret')
        playlist = spotify.fetch_spotify_playlist(
            http,
            'https://open.spotify.com/playlist/abcdefghij1234567890',
            token,
            'IN',
        )
        self.assertEqual(token, 'token')
        self.assertEqual(playlist.title, 'Playlist')
        self.assertEqual(playlist.total_items, 101)
        self.assertEqual(len(playlist.tracks), 101)
        self.assertEqual(playlist.tracks[0].position, 1)
        self.assertEqual(playlist.tracks[-1].position, 101)
        self.assertIn('offset=100', calls[-1][0])
        self.assertEqual(calls[0][3], 'POST')
        self.assertEqual(
            calls[0][2]['Authorization'],
            'Basic ' + base64.b64encode(b'client:secret').decode('ascii'),
        )

    def test_missing_credentials_are_explicit(self):
        with self.assertRaisesRegex(ConfigError, 'SPOTIFY_CLIENT_ID'):
            spotify.fetch_spotify_access_token(lambda *_args: None, '', '')


class SpotifyMatchingTests(unittest.TestCase):
    def test_apple_catalog_text_search_parses_song_results(self):
        calls = []
        payload = {
            'results': {
                'songs': {
                    'data': [{
                        'id': '321',
                        'type': 'songs',
                        'attributes': {
                            'name': 'Song',
                            'artistName': 'Artist',
                            'durationInMillis': 180000,
                            'isrc': 'USABC1234567',
                        },
                    }],
                },
            },
        }

        def http(url, body, headers, method):
            calls.append((url, headers, method))
            return SimpleNamespace(status=200, body=json.dumps(payload).encode())

        tracks = search_catalog_songs(http, 'Song Artist', 'gb', 'dev-token')
        self.assertEqual(tracks[0].adam_id, '321')
        self.assertEqual(tracks[0].title, 'Song')
        self.assertIn('/catalog/gb/search?', calls[0][0])
        self.assertIn('term=Song+Artist', calls[0][0])
        self.assertEqual(calls[0][1]['Authorization'], 'Bearer dev-token')
        self.assertEqual(calls[0][2], 'GET')

    def test_prefers_isrc_search(self):
        track = SpotifyTrack(1, 'spotify-id', 'Song', ('Artist',), 'USABC1234567', 180000)
        apple = CatalogTrack(
            adam_id='123',
            title='Song',
            artist='Artist',
            artists=('Artist',),
            isrc=track.isrc,
            duration_ms=180000,
        )
        collection = CatalogCollection('isrc', track.isrc, 'us', 'ISRC', (apple,), 'amp-isrc')
        with patch('hiro.spotify.search_isrc', return_value=collection) as search_isrc, \
                patch('hiro.spotify.search_catalog_songs') as search_text:
            matches = spotify.match_spotify_tracks(lambda *_args: None, (track,), 'us', 'dev-token')
        self.assertEqual(matches[0].status, 'matched')
        self.assertEqual(matches[0].apple_track.adam_id, '123')
        search_isrc.assert_called_once()
        search_text.assert_not_called()

    def test_falls_back_to_exact_title_and_artist_search(self):
        track = SpotifyTrack(1, 'spotify-id', 'Beyonce', ('Artist',), '', 180000)
        apple = CatalogTrack(
            adam_id='456',
            title='Beyoncé',
            artist='Artist',
            artists=('Artist',),
            duration_ms=180300,
        )
        with patch('hiro.spotify.search_catalog_songs', return_value=(apple,)) as search_text:
            matches = spotify.match_spotify_tracks(lambda *_args: None, (track,), 'us', 'dev-token')
        self.assertEqual(matches[0].status, 'matched')
        self.assertEqual(matches[0].apple_track.adam_id, '456')
        search_text.assert_called_once()

    def test_text_matching_preserves_non_latin_titles(self):
        track = SpotifyTrack(1, 'spotify-id', '夜に駆ける', ('YOASOBI',), '', 240000)
        apple = CatalogTrack(
            adam_id='789',
            title='夜に駆ける',
            artist='YOASOBI',
            artists=('YOASOBI',),
            duration_ms=240000,
        )
        with patch('hiro.spotify.search_catalog_songs', return_value=(apple,)):
            matches = spotify.match_spotify_tracks(lambda *_args: None, (track,), 'jp', 'dev-token')
        self.assertEqual(matches[0].status, 'matched')
        self.assertEqual(matches[0].apple_track.adam_id, '789')

    def test_falls_back_to_text_search_when_isrc_is_not_in_catalog(self):
        track = SpotifyTrack(1, 'spotify-id', 'Song', ('Artist',), 'USABC1234567', 180000)
        apple = CatalogTrack(
            adam_id='654',
            title='Song',
            artist='Artist',
            artists=('Artist',),
            duration_ms=180000,
        )
        missing = PlaylistError(f'no catalog result for ISRC {track.isrc}', kind='isrc')
        with patch('hiro.spotify.search_isrc', side_effect=missing), \
                patch('hiro.spotify.search_catalog_songs', return_value=(apple,)) as search_text:
            matches = spotify.match_spotify_tracks(lambda *_args: None, (track,), 'us', 'dev-token')
        self.assertEqual(matches[0].status, 'matched')
        self.assertEqual(matches[0].apple_track.adam_id, '654')
        search_text.assert_called_once()

    def test_selects_top_candidate_when_text_matches_are_ambiguous(self):
        track = SpotifyTrack(1, 'spotify-id', 'Song', ('Artist',), '', 180000)
        apple_tracks = (
            CatalogTrack(adam_id='2', title='Song', artist='Artist', artists=('Artist',), duration_ms=180100),
            CatalogTrack(adam_id='1', title='Song', artist='Artist', artists=('Artist',), duration_ms=180000),
        )
        with patch('hiro.spotify.search_catalog_songs', return_value=apple_tracks):
            matches = spotify.match_spotify_tracks(lambda *_args: None, (track,), 'us', 'dev-token')
        self.assertEqual(matches[0].status, 'matched')
        self.assertEqual(matches[0].apple_track.adam_id, '1')
        self.assertEqual(matches[0].candidate_ids, ('2', '1'))

    def test_reports_unmatched_when_text_does_not_agree(self):
        track = SpotifyTrack(1, 'spotify-id', 'Song', ('Artist',), '', 180000)
        apple = CatalogTrack(adam_id='1', title='Different song', artist='Artist', artists=('Artist',))
        with patch('hiro.spotify.search_catalog_songs', return_value=(apple,)):
            matches = spotify.match_spotify_tracks(lambda *_args: None, (track,), 'us', 'dev-token')
        self.assertEqual(matches[0].status, 'unmatched')
        self.assertIsNone(matches[0].apple_track)


class SpotifyCliTests(unittest.TestCase):
    def test_tracks_option_selects_positions_in_spotify_playlist(self):
        first = SpotifyTrack(1, 'spotify-1', 'First', ('Artist',), '', 100000)
        second = SpotifyTrack(2, 'spotify-2', 'Second', ('Artist',), '', 100000)
        playlist = SpotifyPlaylist('abcdefghij1234567890', 'Playlist', 2, (first, second), ())
        apple = CatalogTrack(adam_id='222', title='Second', artist='Artist')
        runtime = SimpleNamespace(http=object())
        args = SimpleNamespace(spotify_market='US', tracks='2')
        captured = {}

        def fake_match(_http, tracks, _storefront, _token):
            captured['positions'] = [track.position for track in tracks]
            return (TrackMatch(second, apple, 'matched'),)

        with patch.dict('os.environ', {
            'SPOTIFY_CLIENT_ID': 'client',
            'SPOTIFY_CLIENT_SECRET': 'secret',
        }), patch('hiro.cli.fetch_spotify_access_token', return_value='spotify-token'), \
                patch('hiro.cli.find_spotirip_binary', return_value=None), \
                patch('hiro.cli.fetch_spotify_playlist', return_value=playlist), \
                patch('hiro.cli.scrape_developer_token', return_value='apple-token'), \
                patch('hiro.cli.match_spotify_tracks', side_effect=fake_match):
            urls, _, failures = cli._expand_spotify_playlists(
                runtime,
                ['https://open.spotify.com/playlist/abcdefghij1234567890'],
                args,
            )
        self.assertEqual(captured['positions'], [2])
        self.assertEqual(urls, ['https://music.apple.com/us/song/222'])
        self.assertEqual(failures, [])

    def test_run_auto_expands_spotify_playlist_into_batch_downloads(self):
        spotify_track = SpotifyTrack(1, 'spotify-id', 'Song', ('Artist',), '', 180000)
        slower_candidate = CatalogTrack(
            adam_id='124', title='Song', artist='Artist', artists=('Artist',), duration_ms=180100,
        )
        top_candidate = CatalogTrack(
            adam_id='123', title='Song', artist='Artist', artists=('Artist',), duration_ms=180000,
        )
        playlist = SpotifyPlaylist('abcdefghij1234567890', 'Playlist', 1, (spotify_track,), ())
        summary = {
            'mode': 'batch',
            'total': 1,
            'succeeded_count': 1,
            'skipped_count': 0,
            'failed_count': 0,
            'succeeded': [{'title': 'Song', 'bytes': 1}],
            'skipped': [],
            'failed': [],
        }
        captured = {}

        def fake_batch(self, urls, quality, out, **kwargs):
            captured['urls'] = urls
            return dict(summary)

        with patch.dict('os.environ', {
            'SPOTIFY_CLIENT_ID': 'client',
            'SPOTIFY_CLIENT_SECRET': 'secret',
        }), patch('hiro.cli.fetch_spotify_access_token', return_value='spotify-token'), \
                patch('hiro.cli.find_spotirip_binary', return_value=None), \
                patch('hiro.cli.fetch_spotify_playlist', return_value=playlist), \
                patch('hiro.cli.scrape_developer_token', return_value='apple-token'), \
                patch('hiro.spotify.search_catalog_songs', return_value=(
                    slower_candidate, top_candidate,
                )), patch.object(Runtime, 'run_batch', fake_batch), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main([
                'run',
                'https://open.spotify.com/playlist/abcdefghij1234567890',
                '--skip-precheck',
                '--json',
            ])
        self.assertEqual(code, 0)
        self.assertEqual(
            captured['urls'],
            ['https://music.apple.com/us/song/123'],
        )
        result = json.loads(output.getvalue())
        self.assertEqual(result['spotify_playlists'][0]['title'], 'Playlist')

    def test_spotify_cache_skips_downloads_but_imports_new_playlist_tracks_to_current_dir(self):
        first_track = SpotifyTrack(1, 'spotify-old', 'Old song', ('Artist',), '', 180000)
        new_track = SpotifyTrack(2, 'spotify-new', 'New song', ('Artist',), '', 180000)
        first_playlist = SpotifyPlaylist('abcdefghij1234567890', 'Playlist', 1, (first_track,), ())
        updated_playlist = SpotifyPlaylist(
            'abcdefghij1234567890', 'Playlist', 2, (first_track, new_track), (),
        )
        apple_tracks = {
            'spotify-old': CatalogTrack(adam_id='111', title='Old song', artist='Artist'),
            'spotify-new': CatalogTrack(adam_id='222', title='New song', artist='Artist'),
        }
        playlist_reads = iter((first_playlist, updated_playlist, updated_playlist))
        match_calls = []
        batch_calls = []

        def fake_match(_http, tracks, _storefront, _token):
            tracks = tuple(tracks)
            match_calls.append([track.spotify_id for track in tracks])
            return tuple(TrackMatch(track, apple_tracks[track.spotify_id], 'matched') for track in tracks)

        def fake_batch(_runtime, urls, _quality, out, **_kwargs):
            batch_calls.append((list(urls), Path(out)))
            succeeded = []
            for index, url in enumerate(urls, 1):
                adam_id = url.rsplit('/', 1)[-1]
                output = Path(out) / f'{adam_id}.m4a'
                output.write_bytes(b'audio')
                succeeded.append({
                    'index': index,
                    'url': url,
                    'adam_id': adam_id,
                    'title': apple_tracks[
                        'spotify-old' if adam_id == '111' else 'spotify-new'
                    ].title,
                    'output': str(output),
                    'bytes': 5,
                })
            return {
                'mode': 'batch',
                'total': len(urls),
                'succeeded_count': len(succeeded),
                'skipped_count': 0,
                'failed_count': 0,
                'succeeded': succeeded,
                'skipped': [],
                'failed': [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = Path.cwd()
            os.chdir(root)
            try:
                with patch.dict('os.environ', {
                    'SPOTIFY_CLIENT_ID': 'client',
                    'SPOTIFY_CLIENT_SECRET': 'secret',
                }), patch('hiro.cli.fetch_spotify_access_token', return_value='spotify-token'), \
                        patch('hiro.cli.find_spotirip_binary', return_value=None), \
                        patch('hiro.cli.fetch_spotify_playlist', side_effect=lambda *_args: next(playlist_reads)), \
                        patch('hiro.cli.scrape_developer_token', return_value='apple-token'), \
                        patch('hiro.cli.match_spotify_tracks', side_effect=fake_match), \
                        patch.object(Runtime, 'run_batch', fake_batch):
                    results = []
                    for _ in range(3):
                        output = io.StringIO()
                        with contextlib.redirect_stdout(output):
                            code = cli.main([
                                'run',
                                'https://open.spotify.com/playlist/abcdefghij1234567890',
                                '--state', str(root / 'state'),
                                '--skip-precheck',
                                '--json',
                            ])
                        self.assertEqual(code, 0)
                        results.append(json.loads(output.getvalue()))
            finally:
                os.chdir(previous)

        self.assertEqual(match_calls, [['spotify-old'], ['spotify-new']])
        self.assertEqual([urls for urls, _out in batch_calls], [
            ['https://music.apple.com/us/song/111'],
            ['https://music.apple.com/us/song/222'],
        ])
        self.assertEqual([out for _urls, out in batch_calls], [Path('.'), Path('.')])
        self.assertEqual(results[1]['skipped_count'], 1)
        self.assertEqual(results[1]['succeeded_count'], 1)
        self.assertEqual(results[1]['spotify_playlists'][0]['cached_skipped_count'], 1)
        self.assertEqual(results[2]['skipped_count'], 2)
        self.assertEqual(results[2]['total'], 2)

    def test_run_prefers_spotirip_stored_credentials_resolver(self):
        spotify_track = SpotifyTrack(1, 'spotify-id', 'Song', ('Artist',), 'USABC1234567', 180000)
        apple_track = CatalogTrack(adam_id='123', title='Song', artist='Artist')
        playlist = SpotifyPlaylist('abcdefghij1234567890', 'Playlist', 1, (spotify_track,), ())
        summary = {
            'mode': 'batch',
            'total': 1,
            'succeeded_count': 1,
            'skipped_count': 0,
            'failed_count': 0,
            'succeeded': [{'title': 'Song'}],
            'skipped': [],
            'failed': [],
        }

        with patch('hiro.cli.find_spotirip_binary', return_value='/usr/bin/td_spotdl'), \
                patch('hiro.cli.spotirip_credentials_path', return_value=Path('/tmp/spotirip/credentials.json')), \
                patch('hiro.cli.fetch_spotify_playlist_via_resolver', return_value=playlist) as resolver, \
                patch('hiro.cli.fetch_spotify_access_token') as client_credentials, \
                patch('hiro.cli.scrape_developer_token', return_value='apple-token'), \
                patch('hiro.cli.match_spotify_tracks', return_value=(
                    TrackMatch(spotify_track, apple_track, 'matched'),
                )), patch.object(Runtime, 'run_batch', return_value=dict(summary)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main([
                'run',
                'https://open.spotify.com/playlist/abcdefghij1234567890',
                '--skip-precheck',
                '--json',
            ])
        self.assertEqual(code, 0)
        resolver.assert_called_once_with(
            '/usr/bin/td_spotdl',
            Path('/tmp/spotirip/credentials.json'),
            'https://open.spotify.com/playlist/abcdefghij1234567890',
        )
        client_credentials.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())['spotify_playlists'][0]['matched_count'], 1)

    def test_matching_failures_are_added_to_partial_download_summary(self):
        matched_track = SpotifyTrack(1, 'spotify-1', 'Song', ('Artist',), '', 180000)
        unmatched_track = SpotifyTrack(2, 'spotify-2', 'Unknown', ('Artist',), '', 180000)
        playlist = SpotifyPlaylist(
            'abcdefghij1234567890',
            'Playlist',
            2,
            (matched_track, unmatched_track),
            (),
        )
        apple_track = CatalogTrack(adam_id='123', title='Song', artist='Artist')
        captured = {}

        def fake_batch(self, urls, quality, out, **kwargs):
            captured['urls'] = urls
            return {
                'mode': 'batch',
                'total': 1,
                'succeeded_count': 1,
                'skipped_count': 0,
                'failed_count': 0,
                'succeeded': [{'title': 'Song'}],
                'skipped': [],
                'failed': [],
            }

        with patch.dict('os.environ', {
            'SPOTIFY_CLIENT_ID': 'client',
            'SPOTIFY_CLIENT_SECRET': 'secret',
        }), patch('hiro.cli.fetch_spotify_access_token', return_value='spotify-token'), \
                patch('hiro.cli.find_spotirip_binary', return_value=None), \
                patch('hiro.cli.fetch_spotify_playlist', return_value=playlist), \
                patch('hiro.cli.scrape_developer_token', return_value='apple-token'), \
                patch('hiro.cli.match_spotify_tracks', return_value=(
                    TrackMatch(matched_track, apple_track, 'matched'),
                    TrackMatch(unmatched_track, None, 'unmatched'),
                )), patch.object(Runtime, 'run_batch', fake_batch), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main([
                'run',
                'https://open.spotify.com/playlist/abcdefghij1234567890',
                '--skip-precheck',
                '--json',
            ])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(captured['urls'], ['https://music.apple.com/us/song/123'])
        self.assertEqual(result['total'], 2)
        self.assertEqual(result['failed_count'], 1)
        self.assertEqual(result['failed'][0]['spotify_position'], 2)

    def test_unmatched_playlist_tracks_are_counted_as_failures(self):
        spotify_track = SpotifyTrack(4, 'spotify-id', 'Unknown', ('Artist',), '', 180000)
        playlist = SpotifyPlaylist('abcdefghij1234567890', 'Playlist', 1, (spotify_track,), ())
        with patch.dict('os.environ', {
            'SPOTIFY_CLIENT_ID': 'client',
            'SPOTIFY_CLIENT_SECRET': 'secret',
        }), patch('hiro.cli.fetch_spotify_access_token', return_value='spotify-token'), \
                patch('hiro.cli.find_spotirip_binary', return_value=None), \
                patch('hiro.cli.fetch_spotify_playlist', return_value=playlist), \
                patch('hiro.cli.scrape_developer_token', return_value='apple-token'), \
                patch('hiro.cli.match_spotify_tracks', return_value=(
                    TrackMatch(spotify_track, None, 'unmatched'),
                )), patch.object(Runtime, 'run_batch') as run_batch, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            code = cli.main([
                'run',
                'https://open.spotify.com/playlist/abcdefghij1234567890',
                '--skip-precheck',
                '--json',
            ])
        self.assertEqual(code, 1)
        run_batch.assert_not_called()
        result = json.loads(output.getvalue())
        self.assertEqual(result['failed_count'], 1)
        self.assertEqual(result['failed'][0]['spotify_position'], 4)


if __name__ == '__main__':
    unittest.main()
