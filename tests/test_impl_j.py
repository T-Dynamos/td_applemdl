from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hiro import cli
from hiro.config import load_config
from hiro.errors import ConfigError
from hiro.live import CatalogCollection, CatalogTrack
from hiro.runtime import (
    Runtime,
    _resolve_batch_output_dir,
    _resolve_single_output,
    _track_output_dir,
)
from hiro.urls import (
    DEFAULT_DIR_TEMPLATE,
    DEFAULT_NAME_TEMPLATE,
    format_dir_name,
    format_track_filename,
    validate_dir_template,
)


VIDEO_KIND = 'music-video'


class DefaultNameTemplateTests(unittest.TestCase):
    def test_default_template_value(self) -> None:
        self.assertEqual(DEFAULT_NAME_TEMPLATE, '{disc}-{track:02d} {title}')

    def test_zero_padding_and_disc_default(self) -> None:
        track = CatalogTrack(adam_id='1', title='Song A', track_number=3, disc_number=2)
        self.assertEqual(format_track_filename(track), '2-03 Song A.m4a')
        no_disc = CatalogTrack(adam_id='2', title='Song B', track_number=9)
        self.assertEqual(format_track_filename(no_disc), '1-09 Song B.m4a')

    def test_missing_track_falls_back_to_title(self) -> None:
        track = CatalogTrack(adam_id='3', title='Only Title', disc_number=1)
        self.assertEqual(format_track_filename(track), 'Only Title.m4a')

    def test_safe_cleaning_and_empty_fallback(self) -> None:
        track = CatalogTrack(adam_id='4', title='A/B: C*D?', track_number=1)
        self.assertEqual(format_track_filename(track), '1-01 A_B_ C_D_.m4a')
        self.assertEqual(format_track_filename(CatalogTrack(adam_id='5')), '5.m4a')

    def test_legacy_artist_title_template_compatible(self) -> None:
        track = CatalogTrack(adam_id='6', title='Song', artist='Band')
        self.assertEqual(format_track_filename(track, template='{artist} - {title}'), 'Band - Song.m4a')


class DirTemplateTests(unittest.TestCase):
    def test_default_dir_template(self) -> None:
        self.assertEqual(DEFAULT_DIR_TEMPLATE, '{album_artist}/{album}')
        track = CatalogTrack(adam_id='1', album='Best Album', album_artist='Band X')
        self.assertEqual(format_dir_name(track), 'Band X/Best Album')

    def test_dir_template_sanitizes_field_values(self) -> None:
        track = CatalogTrack(adam_id='1', album='A/B', album_artist='Band')
        self.assertEqual(format_dir_name(track), 'Band/A_B')

    def test_dir_template_missing_fields_yield_empty(self) -> None:
        self.assertEqual(format_dir_name(CatalogTrack(adam_id='1')), '')

    def test_empty_badge_only_removes_template_separators(self) -> None:
        for name in ('-', '- (Deluxe)', 'X - - Y', 'X -'):
            with self.subTest(name=name):
                track = CatalogTrack(adam_id='1', artist='Band', album=name, title=name)
                self.assertEqual(format_dir_name(track), f'Band/{name}')
                self.assertEqual(format_dir_name(track, template='{artist}/{album} - {tag}'), f'Band/{name}')
                self.assertEqual(format_dir_name(track, template='{artist}/- {tag}/{album}'), f'Band/{name}')
                self.assertEqual(format_track_filename(track, template='{title}'), f'{name}.m4a')
                self.assertEqual(format_track_filename(track, template='{tag} - {title}'), f'{name}.m4a')

    def test_validate_dir_template(self) -> None:
        self.assertEqual(validate_dir_template('{artist}/{album}'), '{artist}/{album}')
        for bad in ('../{album}', '/{album}', 'a\\b', '{unknown}', ''):
            with self.assertRaises(ConfigError):
                validate_dir_template(bad)


class OutputDirectoryTests(unittest.TestCase):
    def test_batch_default_dir_is_downloads(self) -> None:
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                self.assertEqual(_resolve_batch_output_dir(None), Path('downloads'))
                self.assertTrue(Path('downloads').is_dir())
            finally:
                os.chdir(previous)

    def test_single_default_song_is_flat_in_current_directory(self) -> None:
        self.assertEqual(_resolve_single_output(None, '123', 'song'), Path('.') / '123.m4a')

    def test_single_default_video_uses_downloads_mv_videos(self) -> None:
        self.assertEqual(
            _resolve_single_output(None, '123', VIDEO_KIND),
            Path('downloads') / 'music-videos' / '123.mp4',
        )

    def test_track_output_dir_applies_album_template_only_for_default_collection(self) -> None:
        track = CatalogTrack(adam_id='1', album='Best Album', album_artist='Band X')
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, 'album', is_default=True),
            Path('downloads'),
        )
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, 'album', is_default=False),
            Path('downloads'),
        )
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, 'playlist', is_default=True),
            Path('downloads'),
        )
        video_kind = 'music-video'
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, video_kind, is_default=True),
            Path('downloads') / 'music-videos',
        )
        self.assertEqual(
            _track_output_dir(Path('downloads'), track, 'playlist', is_default=True),
            Path('downloads'),
        )

    def test_custom_dir_template_override(self) -> None:
        track = CatalogTrack(adam_id='1', album='Best Album', album_artist='Band X')
        cases = (
            ('album', True, '{album_artist}', None, Path('downloads') / 'Band X'),
            ('album', False, '{album_artist}/{album}', None, Path('downloads') / 'Band X' / 'Best Album'),
            ('playlist', False, 'lists/{playlist}', 'My List', Path('downloads') / 'lists' / 'My List'),
        )
        for kind, is_def, tmpl, pl_name, expected in cases:
            with self.subTest(kind=kind, is_default=is_def, tmpl=tmpl):
                self.assertEqual(
                    _track_output_dir(
                        Path('downloads'), track, kind,
                        is_default=is_def, dir_template=tmpl, playlist_name=pl_name,
                    ),
                    expected,
                )

    def test_single_config_dir_video_uses_music_videos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'downloads'
            target = _resolve_single_output(
                str(base) + '/', '123', VIDEO_KIND,
                track=CatalogTrack(adam_id='123', title='Clip', kind=VIDEO_KIND),
                name_template=DEFAULT_NAME_TEMPLATE,
                default_dir_layout=True,
            )
            self.assertEqual(target, base / 'music-videos' / 'Clip.mp4')


class ConfigAndCliDirTemplateTests(unittest.TestCase):
    def test_config_accepts_dir_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'hiro.toml'
            cfg.write_text('[run]\ndir_template = "{artist}/{album}"\n', encoding='utf-8')
            loaded = load_config(cfg)
            self.assertEqual(loaded.values_for(('run',))['dir_template'], '{artist}/{album}')

    def test_cli_run_accepts_dir_template(self) -> None:
        args = cli.build_parser().parse_args(
            ['run', '--dir-template', '{artist}/{album}', 'https://example.com/x']
        )
        self.assertEqual(args.dir_template, '{artist}/{album}')


class DefaultLayoutAndNamingRegressionTests(unittest.TestCase):
    @staticmethod
    def _ctx() -> dict:
        return {
            'normalized_source': 'subplayback',
            'control_requests': [],
            'stats': {'media_request_count': 0},
            'precheck': None,
        }

    @staticmethod
    def _fake_result(target: Path) -> dict:
        return {
            'output': str(target), 'bytes': 1, 'variant': 'v', 'key_uri': 'k',
            'metadata_applied': True, 'artwork_embedded': False,
            'lyrics_status': 'unavailable', 'faststart': True,
        }

    def test_single_track_without_out_uses_default_name_template(self) -> None:
        cases = (
            ('song', 'https://music.apple.com/cn/song/demo/1001'),
            ('album_track', 'https://music.apple.com/cn/album/demo/9000?i=1001'),
        )
        for label, url in cases:
            with self.subTest(case=label):
                captured: list[Path] = []
                rt = object.__new__(Runtime)
                meta = CatalogTrack(
                    adam_id='1001', title='Morning Light', artist='Band X',
                    album='Best Album', album_artist='Band X', track_number=3, disc_number=1,
                )
                with tempfile.TemporaryDirectory() as tmp:
                    prev = os.getcwd()
                    os.chdir(tmp)
                    try:
                        def fake_exec(ctx, **kw):
                            captured.append(Path(kw['target']))
                            return self._fake_result(kw['target'])
                        with patch.object(rt, '_prepare_run_context', side_effect=lambda **kw: self._ctx()), \
                             patch.object(rt, '_run_subscription_precheck', lambda c: None), \
                             patch.object(rt, '_start_lease', lambda c: None), \
                             patch.object(rt, '_stop_lease', lambda c: None), \
                             patch.object(rt, '_resolve_song_meta', lambda c, link, aid: meta), \
                             patch.object(rt, '_execute_track_with_fallback', fake_exec):
                            rt.run(url, 'alac', None)
                    finally:
                        os.chdir(prev)
                self.assertEqual(captured, [Path('1-03 Morning Light.m4a')])

    def test_artist_collection_uses_per_album_subdirs_without_cross_dir_collision(self) -> None:
        captured: list[Path] = []
        rt = object.__new__(Runtime)
        artist_col = CatalogCollection(
            kind='artist', resource_id='555', storefront='cn', title='Band X',
            tracks=(
                CatalogTrack(adam_id='101', title='Intro', artist='Band X', album='Album A', album_artist='Band X', track_number=1, disc_number=1),
                CatalogTrack(adam_id='201', title='Intro', artist='Band X', album='Album B', album_artist='Band X', track_number=1, disc_number=1),
            ),
            source='amp-artist',
        )
        with tempfile.TemporaryDirectory() as tmp:
            prev = os.getcwd()
            os.chdir(tmp)
            try:
                def fake_exec(ctx, **kw):
                    captured.append(Path(kw['target']))
                    return self._fake_result(kw['target'])
                with patch.object(rt, '_prepare_run_context', side_effect=lambda **kw: self._ctx()), \
                     patch.object(rt, '_run_subscription_precheck', lambda c: None), \
                     patch.object(rt, '_ensure_run_certificate', lambda c: (None, None)), \
                     patch.object(rt, '_start_lease', lambda c: None), \
                     patch.object(rt, '_renew_lease_if_needed', lambda c: None), \
                     patch.object(rt, '_stop_lease', lambda c: None), \
                     patch.object(rt, '_resolve_catalog', lambda c, link: artist_col), \
                     patch.object(rt, '_execute_track_with_fallback', fake_exec):
                    summary = rt.run('https://music.apple.com/cn/artist/band-x/555', 'alac', None)
            finally:
                os.chdir(prev)
        self.assertEqual(summary['output_dir'], 'downloads')
        self.assertEqual(
            captured,
            [
                Path('downloads') / 'Band X' / 'Album A' / '1-01 Intro.m4a',
                Path('downloads') / 'Band X' / 'Album B' / '1-01 Intro.m4a',
            ],
        )

    def test_album_default_layout_is_flat_for_default_and_configured_output(self) -> None:
        album_col = CatalogCollection(
            kind='album', resource_id='9000', storefront='cn', title='Best Album',
            tracks=(
                CatalogTrack(adam_id='101', title='Song One', artist='Band X', album='Best Album', album_artist='Band X', track_number=1, disc_number=1),
            ),
            source='amp-catalog',
        )
        cases = (
            ('default_current_dir', ['run', 'https://music.apple.com/cn/album/best/9000'], Path('1-01 Song One.m4a'), None),
            ('config_out_no_cli_o', ['run', 'https://music.apple.com/cn/album/best/9000'], Path('downloads') / '1-01 Song One.m4a', 'out = "downloads/"\n'),
            ('explicit_cli_o_flat', ['run', 'https://music.apple.com/cn/album/best/9000', '-o', 'custom/'], Path('custom') / '1-01 Song One.m4a', 'out = "downloads/"\n'),
            ('explicit_cli_o_with_dir_template', ['run', 'https://music.apple.com/cn/album/best/9000', '-o', 'custom/', '--dir-template', '{album_artist}/{album}'], Path('custom') / 'Band X' / 'Best Album' / '1-01 Song One.m4a', 'out = "downloads/"\n'),
        )
        for label, argv, expected, config_text in cases:
            with self.subTest(case=label):
                captured: list[Path] = []
                rt = object.__new__(Runtime)
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    if config_text is not None:
                        (root / 'hiro.toml').write_text(config_text, encoding='utf-8')
                    prev = os.getcwd()
                    os.chdir(root)
                    try:
                        def fake_exec(ctx, **kw):
                            captured.append(Path(kw['target']))
                            return self._fake_result(kw['target'])
                        with patch.object(Runtime, 'create', return_value=rt), \
                             patch.object(rt, '_prepare_run_context', side_effect=lambda **kw: self._ctx()), \
                             patch.object(rt, '_run_subscription_precheck', lambda c: None), \
                             patch.object(rt, '_ensure_run_certificate', lambda c: (None, None)), \
                             patch.object(rt, '_start_lease', lambda c: None), \
                             patch.object(rt, '_renew_lease_if_needed', lambda c: None), \
                             patch.object(rt, '_stop_lease', lambda c: None), \
                             patch.object(rt, '_resolve_catalog', lambda c, link: album_col), \
                             patch.object(rt, '_execute_track_with_fallback', fake_exec), \
                             contextlib.redirect_stdout(io.StringIO()):
                            rc = cli.main(argv)
                    finally:
                        os.chdir(prev)
                self.assertEqual(rc, 0)
                self.assertEqual(captured, [expected])

    def test_single_default_output_is_current_directory(self) -> None:
        captured: list[Path] = []
        rt = object.__new__(Runtime)
        track = CatalogTrack(adam_id='123', title='Song One', artist='Band X')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = os.getcwd()
            os.chdir(root)
            try:
                def fake_exec(ctx, **kwargs):
                    captured.append(Path(kwargs['target']))
                    return self._fake_result(kwargs['target'])
                with patch.object(Runtime, 'create', return_value=rt), \
                     patch.object(rt, '_prepare_run_context', side_effect=lambda **kw: self._ctx()), \
                     patch.object(rt, '_run_subscription_precheck', lambda c: None), \
                     patch.object(rt, '_ensure_run_certificate', lambda c: (None, None)), \
                     patch.object(rt, '_start_lease', lambda c: None), \
                     patch.object(rt, '_renew_lease_if_needed', lambda c: None), \
                     patch.object(rt, '_stop_lease', lambda c: None), \
                     patch.object(rt, '_resolve_song_meta', lambda *args: track), \
                     patch.object(rt, '_execute_track_with_fallback', fake_exec), \
                     contextlib.redirect_stdout(io.StringIO()):
                    rc = cli.main(['run', 'https://music.apple.com/cn/song/example/123'])
            finally:
                os.chdir(previous)
        self.assertEqual(rc, 0)
        self.assertEqual(captured, [Path('Song One.m4a')])

    def test_run_batch_playlist_index_starts_at_one_and_album_query_stays_flat(self) -> None:
        captured: list[Path] = []
        rt = object.__new__(Runtime)
        album_col = CatalogCollection(
            kind='album', resource_id='9000', storefront='cn', title='Album A',
            tracks=(
                CatalogTrack(adam_id='101', title='A1', artist='Band', album='Album A', album_artist='Band', track_number=1, disc_number=1),
                CatalogTrack(adam_id='102', title='A2', artist='Band', album='Album A', album_artist='Band', track_number=2, disc_number=1),
            ),
            source='amp-catalog',
        )
        pl_col = CatalogCollection(
            kind='playlist', resource_id='pl.1', storefront='cn', title='My List',
            tracks=(
                CatalogTrack(adam_id='201', title='P1', artist='Singer'),
            ),
            source='amp-catalog',
        )
        single_meta = CatalogTrack(
            adam_id='301', title='Single Track', artist='Solo',
            album='Solo Alb', album_artist='Solo', track_number=4, disc_number=1,
        )
        with tempfile.TemporaryDirectory() as tmp:
            prev = os.getcwd()
            os.chdir(tmp)
            try:
                def fake_exec(ctx, **kw):
                    captured.append(Path(kw['target']))
                    return self._fake_result(kw['target'])
                with patch.object(rt, '_prepare_run_context', side_effect=lambda **kw: self._ctx()), \
                     patch.object(rt, '_run_subscription_precheck', lambda c: None), \
                     patch.object(rt, '_ensure_run_certificate', lambda c: (None, None)), \
                     patch.object(rt, '_start_lease', lambda c: None), \
                     patch.object(rt, '_renew_lease_if_needed', lambda c: None), \
                     patch.object(rt, '_stop_lease', lambda c: None), \
                     patch.object(rt, '_resolve_catalog', side_effect=lambda c, link: album_col if link.kind == 'album' else pl_col), \
                     patch.object(rt, '_resolve_song_meta', lambda c, link, aid: single_meta), \
                     patch.object(rt, 'prefetch_song_metadata', lambda c, pairs: None), \
                     patch.object(rt, '_execute_track_with_fallback', fake_exec):
                    summary = rt.run_batch(
                        [
                            'https://music.apple.com/cn/album/a/9000',
                            'https://music.apple.com/cn/playlist/my-list/pl.1',
                            'https://music.apple.com/cn/album/solo/8888?i=301',
                        ],
                        'alac', 'downloads/', default_dir_layout=True, song_concurrency=1,
                    )
            finally:
                os.chdir(prev)
        self.assertEqual(summary['succeeded_count'], 4)
        self.assertEqual(
            captured,
            [
                Path('downloads') / '1-01 A1.m4a',
                Path('downloads') / '1-02 A2.m4a',
                Path('downloads') / 'playlists' / 'My List' / '01. Singer - P1.m4a',
                Path('downloads') / '1-04 Single Track.m4a',
            ],
        )

    def test_dry_run_matches_default_layout_with_config_out_and_single_song(self) -> None:
        from tests.test_config_dryrun import _InspectWorld, _make_fake_runtime
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / 'state'
            state_dir.mkdir()
            (root / 'hiro.toml').write_text('out = "downloads/"\n', encoding='utf-8')
            stub_rt = _make_fake_runtime(state_dir, _InspectWorld())
            prev = os.getcwd()
            os.chdir(root)
            try:
                out_album = io.StringIO()
                out_song = io.StringIO()
                with patch.object(Runtime, 'create', return_value=stub_rt), \
                     contextlib.redirect_stdout(out_album), contextlib.redirect_stderr(io.StringIO()):
                    rc_album = cli.main(['run', 'https://music.apple.com/us/album/demo/999', '--tracks', '1', '--dry-run'])
                (root / 'hiro.toml').unlink()
                with patch.object(Runtime, 'create', return_value=stub_rt), \
                     contextlib.redirect_stdout(out_song), contextlib.redirect_stderr(io.StringIO()):
                    rc_song = cli.main(['run', 'https://music.apple.com/us/song/1234', '--dry-run'])
            finally:
                os.chdir(prev)
        self.assertEqual(rc_album, 0)
        self.assertEqual(rc_song, 0)
        album_payload = json.loads(out_album.getvalue())
        song_payload = json.loads(out_song.getvalue())
        self.assertEqual(
            Path(album_payload['tracks'][0]['output']),
            Path('downloads') / '1-01 First Song.m4a',
        )
        self.assertEqual(
            Path(album_payload['output_dir']),
            Path('downloads'),
        )
        self.assertEqual(
            Path(song_payload['tracks'][0]['output']),
            Path('1-01 Track 1234.m4a'),
        )


class ExtendedTemplatesAndConfigTests(unittest.TestCase):
    def test_example_config_file_parses_cleanly(self) -> None:
        example = Path(__file__).resolve().parent.parent / 'hiro.toml.example'
        self.assertTrue(example.is_file())
        loaded = load_config(example)
        run_vals = loaded.values_for(('run',))
        self.assertEqual(run_vals['out'], 'downloads')
        self.assertEqual(run_vals['quality'], 'alac')
        self.assertEqual(run_vals['quality_priority'], ('alac', 'aac'))
        self.assertNotIn('dir_template', run_vals)
        self.assertEqual(run_vals['playlist_dir_template'], 'playlists/{playlist}')
        self.assertEqual(run_vals['disc_dir_template'], '')
        self.assertEqual(run_vals['explicit_tag'], '[E]')
        self.assertEqual(run_vals['clean_tag'], '[C]')
        self.assertEqual(run_vals['apple_master_tag'], '[M]')
        self.assertEqual(run_vals['lyrics_format'], 'lrc')
        self.assertIs(run_vals['save_sidecars'], True)

    def test_config_supports_quality_priority_array_and_new_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'hiro.toml'
            cfg.write_text(
                '[run]\n'
                'quality_priority = ["alac", "aac"]\n'
                'playlist_dir_template = "pl/{playlist}"\n'
                'disc_dir_template = "CD{disc:02d}"\n'
                'no_sidecars = true\n'
                'lease = true\n',
                encoding='utf-8',
            )
            loaded = load_config(cfg)
            vals = loaded.values_for(('run',))
            self.assertEqual(vals['quality_priority'], ('alac', 'aac'))
            self.assertEqual(vals['playlist_dir_template'], 'pl/{playlist}')
            self.assertEqual(vals['disc_dir_template'], 'CD{disc:02d}')
            self.assertIs(vals['save_sidecars'], False)
            self.assertIs(vals['lease'], True)

            bad_arr = Path(tmp) / 'bad.toml'
            bad_arr.write_text('quality_priority = [123]\n', encoding='utf-8')
            with self.assertRaises(ConfigError):
                load_config(bad_arr)

            conflict = Path(tmp) / 'conflict.toml'
            conflict.write_text('save_sidecars = true\nno_sidecars = true\n', encoding='utf-8')
            with self.assertRaises(ConfigError):
                load_config(conflict)

    def test_extended_placeholders_in_dir_and_filename_templates(self) -> None:
        track = CatalogTrack(
            adam_id='6788200543',
            title='Dear Cupid',
            artist='Penthouse',
            album='Neon Garden',
            album_artist='Penthouse',
            track_number=1,
            track_total=10,
            disc_number=1,
            disc_total=2,
            release_date='2026-07-01',
            album_release_date='2026-07-29',
            record_label='Victor Entertainment',
            copyright='℗ 2026 Victor Entertainment',
            upc='4988002999999',
            isrc='JPVI02601814',
            album_id='9001',
            artist_id='555',
        )
        self.assertEqual(
            format_dir_name(track, template='{album_artist}/{year} - {album} [{label}] ({album_id})'),
            'Penthouse/2026 - Neon Garden [Victor Entertainment] (9001)',
        )
        self.assertEqual(
            format_track_filename(
                track,
                template='{disc}-{track:02d} of {track_total:02d} {title} [{isrc}] ({release_date})',
            ),
            '1-01 of 10 Dear Cupid [JPVI02601814] (2026-07-29).m4a',
        )
        # Dict without explicit 'year' falls back to release_date[:4] in format_dir_name.
        self.assertEqual(
            format_dir_name({'album_artist': 'A', 'album': 'B', 'release_date': '2025-11-01'}, template='{year}/{album}'),
            '2025/B',
        )

    def test_playlist_dir_template_isolated_from_album_dir_template(self) -> None:
        track = CatalogTrack(
            adam_id='1', title='Song', album='Album A', album_artist='Band X',
            album_release_date='2026-05-01',
        )
        # Album dir_template without {playlist} does not clobber default playlist folder layout.
        self.assertEqual(
            _track_output_dir(
                Path('downloads'), track, 'playlist', is_default=True,
                dir_template='{album_artist}/{year} - {album}', playlist_name='Daily Mix',
            ),
            Path('downloads') / 'playlists' / 'Daily Mix',
        )
        # Explicit playlist_dir_template overrides playlists cleanly.
        self.assertEqual(
            _track_output_dir(
                Path('downloads'), track, 'playlist', is_default=True,
                dir_template='{album_artist}/{year} - {album}',
                playlist_dir_template='my-lists/{playlist}',
                playlist_name='Daily Mix',
            ),
            Path('downloads') / 'my-lists' / 'Daily Mix',
        )

    def test_disc_dir_template_only_inserted_for_multidisc(self) -> None:
        from hiro.urls import validate_disc_dir_template

        single_disc = CatalogTrack(
            adam_id='1', title='One', album='Alb', album_artist='Band',
            disc_number=1, disc_total=1,
        )
        multi_disc = CatalogTrack(
            adam_id='2', title='Two', album='Alb', album_artist='Band',
            disc_number=2, disc_total=2,
        )
        self.assertEqual(
            _track_output_dir(
                Path('downloads'), single_disc, 'album', is_default=True,
                disc_dir_template='CD{disc}',
            ),
            Path('downloads'),
        )
        self.assertEqual(
            _track_output_dir(
                Path('downloads'), multi_disc, 'album', is_default=True,
                disc_dir_template='CD{disc}',
            ),
            Path('downloads') / 'CD2',
        )
        self.assertEqual(
            _track_output_dir(
                Path('custom'), multi_disc, 'album', is_default=False,
                disc_dir_template='Disc {disc:02d}',
            ),
            Path('custom') / 'Disc 02',
        )
        for bad in ('CD/1', '../CD{disc}', 'Disc', '{album}'):
            with self.assertRaises(ConfigError):
                validate_disc_dir_template(bad)

    def test_single_song_respects_dir_template_and_config_out_without_trailing_slash(self) -> None:
        track = CatalogTrack(
            adam_id='1001', title='Dear Cupid', artist='Penthouse',
            album='Neon Garden', album_artist='Penthouse',
            track_number=1, disc_number=2, disc_total=2,
            album_release_date='2026-07-29',
        )
        # Explicit dir_template applies to single songs when outputting to a directory.
        self.assertEqual(
            _resolve_single_output(
                None, '1001', 'song', track=track,
                name_template=DEFAULT_NAME_TEMPLATE,
                dir_template='{album_artist}/{year} - {album}',
                disc_dir_template='CD{disc}',
            ),
            Path('Penthouse') / '2026 - Neon Garden' / 'CD2' / '2-01 Dear Cupid.m4a',
        )
        # Config-sourced `out = "downloads"` without trailing slash is treated as a directory.
        with tempfile.TemporaryDirectory() as tmp:
            target_root = Path(tmp) / 'music_out'
            resolved = _resolve_single_output(
                str(target_root), '1001', 'song', track=track,
                name_template=DEFAULT_NAME_TEMPLATE,
                dir_template='{album_artist}/{album}',
                default_dir_layout=True,
            )
            self.assertEqual(
                resolved,
                target_root / 'Penthouse' / 'Neon Garden' / '2-01 Dear Cupid.m4a',
            )
        # Explicit CLI file path `-o custom.m4a` still writes straight to that file.
        self.assertEqual(
            _resolve_single_output(
                'custom.m4a', '1001', 'song', track=track,
                name_template=DEFAULT_NAME_TEMPLATE,
                dir_template='{album_artist}/{album}',
                default_dir_layout=False,
            ),
            Path('custom.m4a'),
        )

    def test_cli_accepts_playlist_and_disc_dir_template_flags(self) -> None:
        args = cli.build_parser().parse_args([
            'run',
            '--dir-template', '{album_artist}/{year} - {album}',
            '--playlist-dir-template', 'lists/{playlist}',
            '--disc-dir-template', 'CD{disc}',
            'https://music.apple.com/jp/album/demo/1',
        ])
        self.assertEqual(args.dir_template, '{album_artist}/{year} - {album}')
        self.assertEqual(args.playlist_dir_template, 'lists/{playlist}')
        self.assertEqual(args.disc_dir_template, 'CD{disc}')

    def test_codec_and_quality_template_tags_and_stream_derivation(self) -> None:
        from hiro.classic import ClassicAsset
        from hiro.m3u8 import Variant
        from hiro.urls import stream_template_tags, template_uses_stream_fields

        cases = [
            (Variant('a.m3u8', 1781673, 'alac', 'audio-alac-stereo-44100-24', average_bandwidth=1652980), ('ALAC', '24-bit 44.1kHz')),
            (Variant('a.m3u8', 950000, 'alac', 'audio-alac-stereo-44100-16'), ('ALAC', '16-bit 44.1kHz')),
            (Variant('a.m3u8', 3200000, 'alac', 'audio-alac-stereo-96000-24'), ('ALAC', '24-bit 96kHz')),
            (Variant('a.m3u8', 9000000, 'alac', 'audio-alac-stereo-192000-24'), ('ALAC', '24-bit 192kHz')),
            (Variant('a.m3u8', 770124, 'ec-3', 'audio-atmos-2768', average_bandwidth=770125), ('Atmos', '768kbps')),
            (Variant('a.m3u8', 450124, 'ec-3', 'audio-atmos-2448', average_bandwidth=450125), ('Atmos', '448kbps')),
            (Variant('a.m3u8', 768000, 'ec-3', 'audio-atmos-16'), ('Atmos', '768kbps')),
            (Variant('a.m3u8', 384000, 'ac-3', 'audio-ac3-384'), ('AC-3', '384kbps')),
            (Variant('a.m3u8', 266256, 'mp4a.40.2', 'audio-stereo-256', average_bandwidth=255747), ('AAC', '256kbps')),
            (Variant('a.m3u8', 262897, 'mp4a.40.2', 'audio-stereo-256-binaural'), ('AAC-Binaural', '256kbps')),
            (Variant('a.m3u8', 263846, 'mp4a.40.2', 'audio-stereo-256-downmix'), ('AAC-Downmix', '256kbps')),
            (Variant('a.m3u8', 74841, 'mp4a.40.5', 'audio-HE-stereo-64'), ('HE-AAC', '64kbps')),
            (Variant('a.m3u8', 77182, 'mp4a.40.5', 'audio-HE-stereo-64-binaural'), ('HE-AAC-Binaural', '64kbps')),
            (Variant('v.m3u8', 5200000, 'hvc1.2.20000000.L123.B0', 'audio-stereo-256', resolution='1920x1080'), ('HEVC', '1080p')),
        ]
        for variant, expected in cases:
            with self.subTest(audio=variant.audio, codecs=variant.codecs):
                self.assertEqual(stream_template_tags(variant), expected)

        classic_mv = ClassicAsset('1080p', 'https://cdn/mv.m4v', 1000, 'm4v', 'music-video', '', (), None, {})
        classic_audio = ClassicAsset('28:plus256', 'https://cdn/a.m4a', 1000, 'm4a', 'song', '', (), None, {'bitRate': 256})
        self.assertEqual(stream_template_tags(classic_asset=classic_mv), ('AVC', '1080p'))
        self.assertEqual(stream_template_tags(classic_asset=classic_audio), ('AAC', '256kbps'))

        self.assertTrue(template_uses_stream_fields('{album_artist}/{album} [{codec}]'))
        self.assertTrue(template_uses_stream_fields('{album_artist}/{album} [{quality}]'))
        self.assertFalse(template_uses_stream_fields('{album_artist}/{album}'))
        self.assertFalse(template_uses_stream_fields('{{codec}}/{album}'))

        track = CatalogTrack(
            adam_id='1001', title='Song One', artist='Band X',
            album='Best Album', album_artist='Band X', track_number=1, disc_number=1,
        )
        self.assertEqual(
            validate_dir_template('{codec}/{album_artist}/{album} [{quality}]'),
            '{codec}/{album_artist}/{album} [{quality}]',
        )
        self.assertEqual(
            format_dir_name(
                track,
                template='{album_artist}/{album} [{codec} {quality}]',
                codec='ALAC',
                quality='24-bit 96kHz',
            ),
            'Band X/Best Album [ALAC 24-bit 96kHz]',
        )
        self.assertEqual(
            _track_output_dir(
                Path('downloads'), track, 'album', is_default=True,
                dir_template='{codec}/{album_artist}/{album} [{quality}]',
                codec='Atmos', quality='768kbps',
            ),
            Path('downloads') / 'Atmos' / 'Band X' / 'Best Album [768kbps]',
        )
        self.assertEqual(
            _resolve_single_output(
                None, '1001', 'song', track=track,
                name_template='{disc}-{track:02d} {title} [{codec}]',
                dir_template='{album_artist}/{album} [{quality}]',
                codec='AAC', quality='256kbps',
            ),
            Path('Band X') / 'Best Album [256kbps]' / '1-01 Song One [AAC].m4a',
        )

    def test_content_tag_placeholder_album_vs_track_and_config_overrides(self) -> None:
        from hiro.urls import format_content_tag, format_track_filename, validate_template_tag

        cases = [
            ('explicit', False, '[E]', '[C]', '[M]', '[E]'),
            ('clean', False, '[E]', '[C]', '[M]', '[C]'),
            ('explicit', True, '[E]', '[C]', '[M]', '[M] [E]'),
            ('clean', True, '[E]', '[C]', '[M]', '[M] [C]'),
            ('', True, '[E]', '[C]', '[M]', '[M]'),
            ('', False, '[E]', '[C]', '[M]', ''),
            ('explicit', True, '(E)', '(C)', '', '(E)'),
            ('explicit', False, '', '[C]', '[M]', ''),
        ]
        for rating, master, e_tag, c_tag, m_tag, expected in cases:
            with self.subTest(rating=rating, master=master, e_tag=e_tag, m_tag=m_tag):
                self.assertEqual(
                    format_content_tag(
                        content_rating=rating,
                        is_apple_digital_master=master,
                        explicit_tag=e_tag,
                        clean_tag=c_tag,
                        apple_master_tag=m_tag,
                    ),
                    expected,
                )

        for bad in ('a/b', 'a\\b', '..', '.', 'bad\nline'):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                validate_template_tag(bad, option='explicit_tag')

        # Album folder uses album-level rating/master so all tracks stay in one folder,
        # while filenames use track-level rating/master and strip empty trailing spaces.
        explicit_track = CatalogTrack(
            adam_id='1', title='Wild Song', artist='Band X', album='Hot Album', album_artist='Band X',
            track_number=1, disc_number=1, content_rating='explicit', is_apple_digital_master=True,
            album_content_rating='explicit', album_is_apple_digital_master=True,
        )
        regular_track = CatalogTrack(
            adam_id='2', title='Calm Interlude', artist='Band X', album='Hot Album', album_artist='Band X',
            track_number=2, disc_number=1, content_rating='', is_apple_digital_master=False,
            album_content_rating='explicit', album_is_apple_digital_master=True,
        )
        for tr in (explicit_track, regular_track):
            self.assertEqual(
                format_dir_name(tr, template='{album_artist}/{album} {tag}'),
                'Band X/Hot Album [M] [E]',
            )
            self.assertEqual(
                format_dir_name(tr, template='{album_artist}/{album} {tag}', apple_master_tag=''),
                'Band X/Hot Album [E]',
            )
        self.assertEqual(
            format_track_filename(explicit_track, template='{disc}-{track:02d} {title} {tag}'),
            '1-01 Wild Song [M] [E].m4a',
        )
        self.assertEqual(
            format_track_filename(regular_track, template='{disc}-{track:02d} {title} {tag}'),
            '1-02 Calm Interlude.m4a',
        )
        # Empty {tag} strips dangling dash separators in folders and collapses duplicate dashes in filenames.
        self.assertEqual(
            format_dir_name(explicit_track, template='{album} - {tag}', explicit_tag='', apple_master_tag=''),
            'Hot Album',
        )
        self.assertEqual(
            format_track_filename(
                explicit_track,
                template='{album} - {tag} - {artist}',
                explicit_tag='',
                apple_master_tag='',
            ),
            'Hot Album - Band X.m4a',
        )

        # Playlist folders suppress {tag} so tracks with mixed ratings share one playlist folder.
        self.assertEqual(
            _track_output_dir(
                Path('downloads'), explicit_track, 'playlist', is_default=True,
                playlist_dir_template='playlists/{playlist} {tag}', playlist_name='Daily Mix',
            ),
            Path('downloads') / 'playlists' / 'Daily Mix',
        )

        # Config and CLI both accept empty string to disable individual badges.
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'hiro.toml'
            cfg.write_text(
                '[run]\n'
                'explicit_tag = "(Explicit)"\n'
                'clean_tag = ""\n'
                'apple-master-tag = ""\n',
                encoding='utf-8',
            )
            vals = load_config(cfg).values_for(('run',))
            self.assertEqual(vals['explicit_tag'], '(Explicit)')
            self.assertEqual(vals['clean_tag'], '')
            self.assertEqual(vals['apple_master_tag'], '')

        args = cli.build_parser().parse_args([
            'run', '--explicit-tag', '', '--clean-tag', '[Clean]', '--apple-master-tag', '',
            'https://music.apple.com/jp/album/demo/1',
        ])
        self.assertEqual(args.explicit_tag, '')
        self.assertEqual(args.clean_tag, '[Clean]')
        self.assertEqual(args.apple_master_tag, '')

    def test_stream_template_rank_and_collection_tag_selection(self) -> None:
        from types import SimpleNamespace
        from hiro.m3u8 import Variant
        from hiro.urls import select_collection_stream_tags, stream_template_rank, stream_template_tags

        alac_16_44 = Variant(uri='a.m3u8', bandwidth=1000000, codecs='alac', audio='audio-alac-stereo-44100-16')
        alac_24_44 = Variant(uri='b.m3u8', bandwidth=1500000, codecs='alac', audio='audio-alac-stereo-44100-24')
        alac_24_48 = Variant(uri='c.m3u8', bandwidth=1800000, codecs='alac', audio='audio-alac-stereo-48000-24')
        alac_24_96 = Variant(uri='d.m3u8', bandwidth=3600000, codecs='alac', audio='audio-alac-stereo-96000-24')
        atmos_768 = Variant(uri='e.m3u8', bandwidth=768000, codecs='ec-3', audio='audio-atmos-2768')
        aac_256 = Variant(uri='f.m3u8', bandwidth=256000, codecs='mp4a.40.2', audio='audio-stereo-256')
        classic_mv = SimpleNamespace(
            is_video=True,
            flavor='1080p',
            file_size=50_000_000,
            file_extension='m4v',
            chunks=None,
            sinfs=(),
            kind='music-video',
            metadata={},
        )

        cases = [
            (
                'mixed_lossless_rates',
                [(alac_24_44, None, 0), (alac_24_48, None, 0), (alac_16_44, None, 0)],
                ('ALAC', '24-bit 48kHz'),
            ),
            (
                'hires_beats_cd',
                [(alac_24_48, None, 0), (alac_24_96, None, 0)],
                ('ALAC', '24-bit 96kHz'),
            ),
            (
                'primary_priority_beats_fallback',
                [(atmos_768, None, 0), (alac_24_48, None, 1)],
                ('Atmos', '768kbps'),
            ),
            (
                'alac_beats_aac_fallback',
                [(aac_256, None, 1), (alac_16_44, None, 0)],
                ('ALAC', '16-bit 44.1kHz'),
            ),
            (
                'audio_beats_bonus_video',
                [(None, classic_mv, 0), (alac_16_44, None, 0)],
                ('ALAC', '16-bit 44.1kHz'),
            ),
        ]
        for label, entries, expected in cases:
            with self.subTest(case=label):
                ranked = []
                for variant, classic_asset, cand_idx in entries:
                    codec_tag, quality_tag = stream_template_tags(variant, classic_asset=classic_asset)
                    rank = stream_template_rank(variant, classic_asset=classic_asset, candidate_index=cand_idx)
                    ranked.append((rank, codec_tag, quality_tag))
                self.assertEqual(select_collection_stream_tags(ranked), expected)


if __name__ == '__main__':
    unittest.main()