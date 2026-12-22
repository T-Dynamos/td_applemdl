"""Regression tests for IMPL-L: AMDecrypt-aligned playlist naming."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hiro import cli
from hiro.config import load_config
from hiro.errors import ConfigError
from hiro.live import CatalogCollection, CatalogTrack
from hiro.runtime import Runtime, _track_output_dir, _unique_batch_target
from hiro.urls import (
    DEFAULT_NAME_TEMPLATE,
    DEFAULT_PLAYLIST_NAME_TEMPLATE,
    format_dir_name,
    format_track_filename,
    validate_name_template,
)


def _track(adam_id: str, title: str, artist: str = 'Band', **kw) -> CatalogTrack:
    return CatalogTrack(adam_id=adam_id, title=title, artist=artist, **kw)


class PlaylistTemplateConstantTests(unittest.TestCase):
    def test_default_playlist_template_value(self) -> None:
        self.assertEqual(DEFAULT_PLAYLIST_NAME_TEMPLATE, '{playlist_index:02d}. {artist} - {title}')

    def test_name_template_fields_include_playlist(self) -> None:
        self.assertEqual(
            validate_name_template('{playlist_index:02d}. {artist} - {title}'),
            '{playlist_index:02d}. {artist} - {title}',
        )
        self.assertEqual(validate_name_template('{playlist}::{title}'), '{playlist}::{title}')
        self.assertEqual(validate_name_template('{playlist_artist} - {title}'), '{playlist_artist} - {title}')
        with self.assertRaises(ConfigError):
            validate_name_template('{bogus} {title}')


class PlaylistFilenameTests(unittest.TestCase):
    def test_indexed_playlist_naming(self) -> None:
        track = _track('9', 'Song')
        self.assertEqual(
            format_track_filename(track, template=DEFAULT_PLAYLIST_NAME_TEMPLATE, playlist_index=2),
            '02. Band - Song.m4a',
        )

    def test_missing_index_falls_back_to_artist_title(self) -> None:
        track = _track('9', 'Song')
        self.assertEqual(
            format_track_filename(track, template=DEFAULT_PLAYLIST_NAME_TEMPLATE),
            'Band - Song.m4a',
        )

    def test_custom_playlist_template_with_index(self) -> None:
        track = _track('9', 'Song')
        self.assertEqual(
            format_track_filename(track, template='{playlist_index:02d}. {title}', playlist_index=5),
            '05. Song.m4a',
        )

    def test_album_default_unaffected(self) -> None:
        track = _track('9', 'Song', track_number=3, disc_number=1)
        self.assertEqual(format_track_filename(track), '1-03 Song.m4a')
        self.assertEqual(format_track_filename(track, template=DEFAULT_NAME_TEMPLATE), '1-03 Song.m4a')

    def test_legacy_template_compatibility(self) -> None:
        track = _track('9', 'Song')
        self.assertEqual(format_track_filename(track, template='{artist} - {title}'), 'Band - Song.m4a')

    def test_playlist_name_and_artist_fields_render(self) -> None:
        track = _track('9', 'Song')
        out = format_track_filename(
            track,
            template='{playlist_index:02d} {playlist} - {title}',
            playlist_index=1,
            playlist_name='My List',
            playlist_artist='Curator',
        )
        self.assertEqual(out, '01 My List - Song.m4a')


class CatalogTrackPlaylistFieldTests(unittest.TestCase):
    def test_playlist_index_defaults_none(self) -> None:
        self.assertIsNone(CatalogTrack(adam_id='1').playlist_index)

    def test_to_dict_includes_playlist_index_when_set(self) -> None:
        self.assertEqual(CatalogTrack(adam_id='1', playlist_index=4).to_dict()['playlist_index'], 4)
        self.assertNotIn('playlist_index', CatalogTrack(adam_id='1').to_dict())


class PlaylistDirectoryTests(unittest.TestCase):
    def test_playlist_uses_playlists_subdir_when_named(self) -> None:
        track = _track('1', 'Song', album='Alb', album_artist='AA')
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, 'playlist', is_default=True, playlist_name='My List'),
            Path('downloads') / 'playlists' / 'My List',
        )

    def test_playlist_without_name_stays_flat_for_compat(self) -> None:
        track = _track('1', 'Song')
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, 'playlist', is_default=True),
            Path('downloads'),
        )

    def test_playlist_custom_dir_template(self) -> None:
        track = _track('1', 'Song')
        self.assertEqual(
            _track_output_dir(
                Path('downloads'), track, 'playlist', is_default=True,
                playlist_name='My List', dir_template='lists/{playlist}',
            ),
            Path('downloads') / 'lists' / 'My List',
        )

    def test_default_album_directory_stays_flat(self) -> None:
        track = _track('1', 'Song', album='Alb', album_artist='AA')
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, 'album', is_default=True),
            Path('downloads'),
        )


class UniqueBatchTargetTests(unittest.TestCase):
    def test_playlist_index_applied_through_helper(self) -> None:
        used: set[str] = set()
        target = _unique_batch_target(
            Path('out'), _track('7', 'Song'), DEFAULT_PLAYLIST_NAME_TEMPLATE, used,
            playlist_index=3, playlist_name='My List',
        )
        self.assertEqual(target.name, '03. Band - Song.m4a')

    def test_dedup_still_applies(self) -> None:
        used: set[str] = set()
        t = _track('7', 'Song')
        first = _unique_batch_target(Path('out'), t, DEFAULT_PLAYLIST_NAME_TEMPLATE, used, playlist_index=1)
        second = _unique_batch_target(Path('out'), t, DEFAULT_PLAYLIST_NAME_TEMPLATE, used, playlist_index=1)
        self.assertEqual(first.name, '01. Band - Song.m4a')
        self.assertEqual(second.name, '01. Band - Song (7).m4a')


class ConfigAndCliTests(unittest.TestCase):
    def test_config_accepts_playlist_name_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'hiro.toml'
            cfg.write_text('[run]\nplaylist_name_template = "{playlist_index:02d}. {title}"\n', encoding='utf-8')
            loaded = load_config(cfg)
        self.assertEqual(loaded.values_for(('run',))['playlist_name_template'], '{playlist_index:02d}. {title}')

    def test_config_rejects_bad_playlist_name_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'hiro.toml'
            cfg.write_text('[run]\nplaylist_name_template = "{bogus}"\n', encoding='utf-8')
            with self.assertRaises(ConfigError):
                load_config(cfg)

    def test_cli_run_and_radio_accept_playlist_name_template(self) -> None:
        parser = cli.build_parser()
        a = parser.parse_args(['run', 'https://x/song/1', '--playlist-name-template', '{playlist_index:02d}. {title}'])
        self.assertEqual(a.playlist_name_template, '{playlist_index:02d}. {title}')
        b = parser.parse_args(['radio', 'ra.1', '--playlist-name-template', '{playlist_index:02d}. {title}'])
        self.assertEqual(b.playlist_name_template, '{playlist_index:02d}. {title}')
        c = parser.parse_args(['run', 'https://x/song/1'])
        self.assertIsNone(c.playlist_name_template)


def _fake_collection() -> CatalogCollection:
    return CatalogCollection(
        kind='playlist', resource_id='pl.demo', storefront='jp', title='My List',
        tracks=(_track('101', 'One'), _track('102', 'Two')), source='amp-catalog',
    )


def _fake_result(target) -> dict:
    return {
        'output': str(target), 'bytes': 1, 'variant': 'v', 'key_uri': 'k',
        'metadata_applied': True, 'artwork_embedded': False,
        'lyrics_status': 'unavailable', 'faststart': True,
    }


class RuntimePlaylistInjectionTests(unittest.TestCase):
    def _ctx(self) -> dict:
        return {
            'normalized_source': 'subplayback',
            'control_requests': [],
            'stats': {'media_request_count': 0},
            'precheck': None,
        }

    def test_run_playlist_default_naming_and_playlists_dir(self) -> None:
        captured: list[str] = []
        rt = object.__new__(Runtime)
        with tempfile.TemporaryDirectory() as tmp:
            prev = os.getcwd()
            os.chdir(tmp)
            try:
                def fake_exec(ctx, **kw):
                    captured.append(str(kw['target']))
                    return _fake_result(kw['target'])
                with patch.object(rt, '_prepare_run_context', side_effect=lambda **kw: self._ctx()), \
                     patch.object(rt, '_run_subscription_precheck', lambda c: None), \
                     patch.object(rt, '_ensure_run_certificate', lambda c: (None, None)), \
                     patch.object(rt, '_start_lease', lambda c: None), \
                     patch.object(rt, '_renew_lease_if_needed', lambda c: None), \
                     patch.object(rt, '_stop_lease', lambda c: None), \
                     patch.object(rt, '_resolve_catalog', lambda c, link: _fake_collection()), \
                     patch.object(rt, '_execute_track_with_fallback', fake_exec):
                    summary = rt.run('https://music.apple.com/jp/playlist/demo/pl.demo', 'alac', None)
            finally:
                os.chdir(prev)
        self.assertEqual(summary['name_template'], DEFAULT_PLAYLIST_NAME_TEMPLATE)
        self.assertTrue(str(summary['output_dir']).replace('\\', '/').endswith('downloads/playlists/My List'))
        self.assertEqual([Path(p).name for p in captured], ['01. Band - One.m4a', '02. Band - Two.m4a'])

    def test_run_batch_playlist_uses_playlist_naming_and_station_none(self) -> None:
        captured: list[str] = []
        rt = object.__new__(Runtime)
        with tempfile.TemporaryDirectory() as tmp:
            prev = os.getcwd()
            os.chdir(tmp)
            try:
                def fake_exec(ctx, **kw):
                    captured.append(str(kw['target']))
                    return _fake_result(kw['target'])
                def fake_resolve_meta(ctx, link, adam_id):
                    return _track(adam_id, 'Single')
                with patch.object(rt, '_prepare_run_context', side_effect=lambda **kw: self._ctx()), \
                     patch.object(rt, '_run_subscription_precheck', lambda c: None), \
                     patch.object(rt, '_ensure_run_certificate', lambda c: (None, None)), \
                     patch.object(rt, '_start_lease', lambda c: None), \
                     patch.object(rt, '_renew_lease_if_needed', lambda c: None), \
                     patch.object(rt, '_stop_lease', lambda c: None), \
                     patch.object(rt, '_resolve_catalog', lambda c, link: _fake_collection()), \
                     patch.object(rt, '_resolve_song_meta', fake_resolve_meta), \
                     patch.object(rt, 'prefetch_song_metadata', lambda c, pairs: None), \
                     patch.object(rt, '_execute_track_with_fallback', fake_exec):
                    summary = rt.run_batch(
                        ['https://music.apple.com/jp/playlist/demo/pl.demo', 'https://music.apple.com/jp/song/x/5001'],
                        'alac', None, song_concurrency=1,
                    )
            finally:
                os.chdir(prev)
        self.assertEqual(summary['succeeded_count'], 3)
        names = [Path(p).name for p in captured]
        self.assertIn('01. Band - One.m4a', names)
        self.assertIn('02. Band - Two.m4a', names)
        self.assertIn('Single.m4a', names)


if __name__ == '__main__':
    unittest.main()
