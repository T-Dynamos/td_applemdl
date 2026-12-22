from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hiro import cli
from hiro.runtime import Runtime


class CliStoreStateTests(unittest.TestCase):
    def test_login_parser_defaults(self):
        args = cli.build_parser().parse_args(['login', '--email', 'user@example.com'])
        self.assertEqual(args.state, str(cli.DEFAULT_STATE))
        self.assertIsNone(args.store_state)
        self.assertFalse(hasattr(args, 'use_pet'))
        self.assertFalse(hasattr(args, 'platform'))

    def test_login_parser_store_state_and_rejects_deprecated_flags(self):
        parser = cli.build_parser()
        args = parser.parse_args([
            'login', '--email', 'user@example.com',
            '--state', 'acct', '--store-state', 'store_dir',
        ])
        self.assertEqual(args.state, 'acct')
        self.assertEqual(args.store_state, 'store_dir')
        for removed in ('--use-pet', '--no-pet', '--platform'):
            argv = ['login', '--email', 'user@example.com', removed]
            if removed == '--platform':
                argv.append('macos')
            with self.subTest(flag=removed), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    parser.parse_args(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_run_parser_rejects_deprecated_pet_and_platform_flags(self):
        parser = cli.build_parser()
        for extra in (['--use-pet'], ['--platform', 'macos']):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    parser.parse_args(['run', 'https://music.example/song/1', *extra])
                self.assertEqual(ctx.exception.code, 2)

    def test_run_parser_defaults_and_store_state(self):
        parser = cli.build_parser()
        args_default = parser.parse_args(['run', 'https://music.example/song/1'])
        self.assertEqual(args_default.state, str(cli.DEFAULT_STATE))
        self.assertIsNone(args_default.store_state)
        self.assertEqual(args_default.source, 'subplayback')
        self.assertEqual(args_default.spotify_market, 'US')

        args_explicit = parser.parse_args([
            'run', 'https://music.example/song/1',
            '--state', 'acct', '--store-state', 'store_dir',
            '--source', 'enhanced-hls',
        ])
        self.assertEqual(args_explicit.state, 'acct')
        self.assertEqual(args_explicit.store_state, 'store_dir')
        self.assertEqual(args_explicit.source, 'enhanced-hls')

        args_spotify = parser.parse_args([
            'run', 'https://open.spotify.com/playlist/abcdefghij1234567890',
            '--spotify-market', 'IN',
        ])
        self.assertEqual(args_spotify.spotify_market, 'IN')

    def test_default_state_path_uses_xdg_data_home_or_linux_default(self):
        with patch.dict('os.environ', {'XDG_DATA_HOME': '/tmp/hiro-data'}):
            self.assertEqual(cli._default_state_path(), Path('/tmp/hiro-data/hiro/state'))
        with patch.dict('os.environ', {'XDG_DATA_HOME': ''}):
            self.assertEqual(cli._default_state_path(), Path.home() / '.local/share/hiro/state')
    def test_login_forwards_default_store_state(self):
        captured = {}

        def fake_login(self, email, password, two_factor=None, *, store_state=None):
            captured['state_dir'] = str(self.state_dir)
            captured['email'] = email
            captured['password'] = password
            captured['store_state'] = store_state
            return {'status': 'ok'}

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'my-state'
            pw_file = Path(tmp) / 'pw.txt'
            pw_file.write_text('secret-pass\n', encoding='utf-8')
            out = io.StringIO()
            with patch.object(Runtime, 'login', fake_login), contextlib.redirect_stdout(out):
                code = cli.main([
                    'login', '--email', 'user@example.com',
                    '--password-file', str(pw_file),
                    '--state', str(state_dir),
                    '--json',
                ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {'status': 'ok'})
        self.assertEqual(captured['email'], 'user@example.com')
        self.assertEqual(captured['password'], 'secret-pass')
        self.assertEqual(captured['store_state'], str(state_dir))

    def test_login_forwards_explicit_store_state(self):
        calls = []

        def fake_login(self, email, password, two_factor=None, *, store_state=None):
            calls.append({'store_state': store_state})
            return {'ok': True}

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'acct'
            store_dir = Path(tmp) / 'store'
            pw_file = Path(tmp) / 'pw.txt'
            pw_file.write_text('pw', encoding='utf-8')
            with patch.object(Runtime, 'login', fake_login), contextlib.redirect_stdout(io.StringIO()):
                code1 = cli.main([
                    'login', '--email', 'user@example.com',
                    '--password-file', str(pw_file),
                    '--state', str(state_dir),
                    '--store-state', str(store_dir),
                ])
        self.assertEqual(code1, 0)
        self.assertEqual(calls, [{'store_state': str(store_dir)}])

    def test_run_forwards_store_state_default_and_explicit(self):
        calls = []

        def fake_run(self, url, quality='alac', out=None, *, spck=None, seed=None,
                     store_state=None, source='subplayback', session_path=None, cert_path=None, **kwargs):
            calls.append({'url': url, 'quality': quality, 'out': out, 'store_state': store_state, 'source': source})
            return {'done': True}

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'acct'
            store_dir = Path(tmp) / 'store'
            with patch.object(Runtime, 'run', fake_run), contextlib.redirect_stdout(io.StringIO()):
                code1 = cli.main([
                    'run', 'https://music.example/song/1',
                    '--state', str(state_dir),
                ])
                code2 = cli.main([
                    'run', 'https://music.example/song/2',
                    '--quality', 'aac', '-o', 'out.m4a',
                    '--source', 'enhanced-hls',
                    '--state', str(state_dir),
                    '--store-state', str(store_dir),
                ])
        self.assertEqual(code1, 0)
        self.assertEqual(code2, 0)
        self.assertEqual(calls, [
            {'url': 'https://music.example/song/1', 'quality': 'alac', 'out': None, 'store_state': str(state_dir), 'source': 'subplayback'},
            {'url': 'https://music.example/song/2', 'quality': 'aac', 'out': 'out.m4a', 'store_state': str(store_dir), 'source': 'enhanced-hls'},
        ])

class CliPackagingTests(unittest.TestCase):
    def test_version_flag_prints_version_and_exits_zero(self) -> None:
        from hiro import __version__

        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
            cli.build_parser().parse_args(['--version'])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(out.getvalue().strip(), f'hiro {__version__}')

    def test_error_formatting_for_hiro_and_unexpected_errors(self) -> None:
        from hiro.errors import ConfigError

        def raise_hiro(self, *_args, **_kwargs):
            raise ConfigError('missing state')

        def raise_other(self, *_args, **_kwargs):
            raise RuntimeError('unexpected failure')

        err = io.StringIO()
        with patch.object(Runtime, 'run', raise_hiro), contextlib.redirect_stderr(err):
            rc1 = cli.main(['run', 'https://example.com/1'])
        self.assertEqual(rc1, 2)
        self.assertIn('[ERROR] [config] missing state', err.getvalue())

        err2 = io.StringIO()
        with patch.object(Runtime, 'run', raise_other), contextlib.redirect_stderr(err2):
            rc2 = cli.main(['run', 'https://example.com/1'])
        self.assertEqual(rc2, 1)
        self.assertIn('[ERROR] unexpected failure', err2.getvalue())

    def test_module_entrypoint_help_and_version(self) -> None:
        import subprocess
        import sys

        proc_help = subprocess.run(
            [sys.executable, '-m', 'hiro', '--help'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_help.returncode, 0, msg=proc_help.stderr)
        for cmd in ('run', 'login', 'device', 'session', 'doctor'):
            self.assertIn(cmd, proc_help.stdout)
        parser = cli.build_parser()
        for removed in ('identity', 'link', 'spc', 'ckc'):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                parser.parse_args([removed])
            self.assertEqual(ctx.exception.code, 2)
        for argv in (
            ['login', '--email', 'u@example.com', '--sms'],
            ['login', '--email', 'u@example.com', '--sms-phone', '1'],
            ['login', '--email', 'u@example.com', '--backend', 'native'],
            ['run', 'https://example.com/song/1', '--sms'],
            ['run', 'https://example.com/song/1', '--backend', 'native'],
            ['device', 'new', '--backend', 'native'],
        ):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                parser.parse_args(argv)
            self.assertEqual(ctx.exception.code, 2)

        proc_ver = subprocess.run(
            [sys.executable, '-m', 'hiro', '--version'],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_ver.returncode, 0, msg=proc_ver.stderr)
        self.assertTrue(proc_ver.stdout.strip().startswith('hiro '))

    def test_two_factor_file_channel_reads_and_deletes_temp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code_file = Path(tmp) / 'code.txt'
            code_file.write_text(' 654321\n', encoding='utf-8')
            err = io.StringIO()
            reader = cli._two_factor('file:' + str(code_file))
            with contextlib.redirect_stderr(err):
                code = reader()
            self.assertEqual(code, '654321')
            self.assertFalse(code_file.exists())
            self.assertIn('2FA', err.getvalue())

    def test_login_help_describes_direct_only_and_omits_deprecated_flags(self) -> None:
        parser = cli.build_parser()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as ctx:
            parser.parse_args(['login', '--help'])
        self.assertEqual(ctx.exception.code, 0)
        help_text = buf.getvalue()
        self.assertIn('Sign in directly to the store', help_text)
        self.assertNotIn('--use-pet', help_text)
        self.assertNotIn('--no-pet', help_text)
        self.assertNotIn('--platform', help_text)

    def test_run_emits_single_line_fps_cert_notice_on_stderr_and_updates_help(self) -> None:
        for source, expected in (
            ('fetched', 'fetched and cached at'),
            ('cache', 'loaded from cache:'),
            ('explicit', 'loaded from --cert:'),
        ):
            with self.subTest(source=source):
                def fake_run(self, *_args, _source=source, **_kwargs):
                    return {'done': True, 'fps_cert': {'source': _source, 'path': 'state/fps_cert.der'}}

                out = io.StringIO()
                err = io.StringIO()
                with patch.object(Runtime, 'run', fake_run), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(['run', 'https://example.com/song/1', '--json'])
                self.assertEqual(rc, 0)
                parsed = json.loads(out.getvalue())
                self.assertEqual(parsed['fps_cert']['source'], source)
                err_lines = [line for line in err.getvalue().splitlines() if line.strip()]
                self.assertEqual(len(err_lines), 1)
                self.assertIn(expected, err_lines[0])

        parser = cli.build_parser()
        help_buf = io.StringIO()
        with contextlib.redirect_stdout(help_buf), self.assertRaises(SystemExit) as ctx:
            parser.parse_args(['run', '--help'])
        self.assertEqual(ctx.exception.code, 0)
        normalized = ' '.join(help_buf.getvalue().split()).replace('- ', '-')
        self.assertIn('auto-fetched cache', normalized)

if __name__ == '__main__':
    unittest.main()
