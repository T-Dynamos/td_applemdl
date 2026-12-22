from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hiro import cli
from hiro.auth.adi_state import PROFILE_STORE
from hiro.backends.port import DeviceProfile
from tests._fixtures_mp4 import build_classic_mp4
from hiro.identity import build_identity
from hiro.log import REDACTED, print_stdout, setup_logging
from hiro.runtime import Runtime
from hiro.urls import STORE_HOST
from tests.test_device_admin import _create_hiro_device_dir, _make_state_body, _make_wrapper_guid


class OutputPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(setup_logging)

    def test_run_single_default_summary_json_and_quiet(self) -> None:
        sample_result = {
            "source": "subplayback",
            "quality": "alac",
            "output": "out/01 - Track.m4a",
            "bytes": 2_097_152,
            "artwork_embedded": True,
            "lyrics_status": "embedded",
            "faststart": True,
            "verification": {
                "ok": True,
                "warnings": [],
                "actual": {"duration_ms": 185400, "sample_rate": 44100, "bytes": 2_097_152},
            },
            "fps_cert": {"source": "cache", "path": "state/fps_cert.der"},
        }

        def fake_run(self, *_args, **_kwargs):
            return dict(sample_result)

        out = io.StringIO()
        err = io.StringIO()
        with patch.object(Runtime, "run", fake_run), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["run", "https://example.com/song/1"])
        self.assertEqual(rc, 0)
        text = out.getvalue().strip()
        self.assertFalse(text.startswith("{"))
        self.assertIn("out/01 - Track.m4a", text)
        self.assertIn("2.00 MiB", text)
        self.assertIn("alac 44100Hz", text)
        self.assertIn("duration=185.40s", text)
        self.assertIn("artwork=yes", text)
        self.assertIn("lyrics=embedded", text)

        out_json = io.StringIO()
        with patch.object(Runtime, "run", fake_run), contextlib.redirect_stdout(out_json), contextlib.redirect_stderr(io.StringIO()):
            rc_json = cli.main(["run", "https://example.com/song/1", "--json"])
        self.assertEqual(rc_json, 0)
        self.assertEqual(json.loads(out_json.getvalue())["output"], "out/01 - Track.m4a")

        out_q = io.StringIO()
        err_q = io.StringIO()
        with patch.object(Runtime, "run", fake_run), contextlib.redirect_stdout(out_q), contextlib.redirect_stderr(err_q):
            rc_q = cli.main(["run", "https://example.com/song/1", "-q"])
        self.assertEqual(rc_q, 0)
        self.assertEqual(out_q.getvalue(), "")
        self.assertEqual(err_q.getvalue(), "")

    def test_run_batch_summary_counts_and_redacts_errors(self) -> None:
        batch_result = {
            "mode": "batch",
            "source": "subplayback",
            "quality": "alac",
            "output_dir": "downloads",
            "total": 2,
            "succeeded_count": 1,
            "failed_count": 1,
            "succeeded": [{
                "index": 1,
                "adam_id": "101",
                "title": "First",
                "output": "downloads/01 - First.m4a",
                "bytes": 1048576,
                "artwork_embedded": True,
                "lyrics_status": "unavailable",
            }],
            "failed": [{
                "index": 2,
                "adam_id": "102",
                "title": "Second",
                "error": "HTTP 401 token=supersecret123",
            }],
        }
        with patch.object(Runtime, "run_batch", return_value=batch_result):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["run", "https://example.com/song/1", "https://example.com/song/2"])
        self.assertEqual(rc, 1)
        text = out.getvalue()
        self.assertIn("1/2 succeeded, 1 failed", text)
        self.assertIn("dir=downloads", text)
        self.assertIn("1.00 MiB", text)
        self.assertIn("artwork=1/1", text)
        self.assertIn("lyrics=0/1", text)
        self.assertNotIn("supersecret123", text)
        self.assertIn(REDACTED, text)

    def test_run_summary_reports_skipped_existing_outputs(self) -> None:
        summary = {
            "mode": "batch",
            "total": 1,
            "succeeded_count": 0,
            "skipped_count": 1,
            "failed_count": 0,
            "succeeded": [],
            "skipped": [{"title": "Already here", "output": "out/already.m4a"}],
            "failed": [],
        }
        text = cli._format_run_summary(summary)
        self.assertIn("0/1 succeeded, 1 skipped, 0 failed", text)
        self.assertIn("skipped: Already here: output already exists", text)

    def test_login_summary_omits_credentials_and_includes_guid_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pw_file = root / "pw.txt"
            pw_file.write_text("secret-pass", encoding="utf-8")
            sess_file = root / "session.json"
            sess_file.write_text(
                json.dumps({
                    "dsid": "9988776655",
                    "passwordToken": "secret-pt-value",
                    "guid": "AABBCCDDEEFF",
                    "storefront": "143441-1,29",
                    "cookies": [],
                }),
                encoding="utf-8",
            )

            def fake_login(self, *_args, **_kwargs):
                return {
                    "adsid": "secret-adsid-99",
                    "dsid": "9988776655",
                    "storefront": "143441-1,29",
                    "session": str(sess_file),
                }

            out = io.StringIO()
            with patch.object(Runtime, "login", fake_login), contextlib.redirect_stdout(out):
                rc = cli.main([
                    "login", "--email", "u@example.com",
                    "--password-file", str(pw_file),
                    "--state", str(root),
                ])
        self.assertEqual(rc, 0)
        text = out.getvalue().strip()
        self.assertIn("storefront=143441-1,29", text)
        self.assertIn("guid=store-12hex", text)
        self.assertIn(str(sess_file), text)
        self.assertNotIn("9988776655", text)
        self.assertNotIn("secret-adsid-99", text)
        self.assertNotIn("secret-pt-value", text)

    def test_classic_derive_and_decrypt_summaries_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sinf2_file = root / "a.sinf2"
            sinf2_file.write_bytes(b"dummy")
            with patch("hiro.classic.derive_track_key_iv", return_value=(b"\x11" * 16, b"\x22" * 16, 4)):
                out_cd = io.StringIO()
                with contextlib.redirect_stdout(out_cd):
                    rc_cd = cli.main(["classic", "derive", "--sinf2", str(sinf2_file), "--track", "audio"])
                self.assertEqual(rc_cd, 0)
                self.assertIn("classic derive: track=audio", out_cd.getvalue())

                out_cd_j = io.StringIO()
                with contextlib.redirect_stdout(out_cd_j):
                    rc_cd_j = cli.main(["classic", "derive", "--sinf2", str(sinf2_file), "--json"])
                self.assertEqual(rc_cd_j, 0)
                self.assertEqual(json.loads(out_cd_j.getvalue())["key"], "11" * 16)

            k_a, iv_a = bytes(range(16)), bytes(range(16, 32))
            in_p = root / "in.m4p"
            out_p = root / "out.m4a"
            keys_p = root / "keys.json"
            in_p.write_bytes(build_classic_mp4(audio_samples=[b"A" * 32], audio_key=k_a, audio_iv=iv_a))
            keys_p.write_text(json.dumps({"tracks": {"audio": {"key": k_a.hex(), "iv": iv_a.hex()}}}), encoding="utf-8")
            out_dec = io.StringIO()
            with contextlib.redirect_stdout(out_dec):
                rc_dec = cli.main(["classic", "decrypt", str(in_p), "-o", str(out_p), "--keys-json", str(keys_p)])
            self.assertEqual(rc_dec, 0)
            self.assertIn("classic decrypt:", out_dec.getvalue())
            self.assertNotIn("{", out_dec.getvalue())

    def test_device_action_and_query_output_policies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_hiro = root / "src-hiro"
            _create_hiro_device_dir(src_hiro)
            dst_hiro = root / "dst-hiro"

            out_imp = io.StringIO()
            with contextlib.redirect_stdout(out_imp):
                rc_imp = cli.main(["device", "import", str(src_hiro), "--state", str(dst_hiro)])
            self.assertEqual(rc_imp, 0)
            self.assertIn("device import:", out_imp.getvalue())
            self.assertNotIn("{", out_imp.getvalue())

            out_list = io.StringIO()
            with contextlib.redirect_stdout(out_list):
                rc_list = cli.main(["device", "list", str(root)])
            self.assertEqual(rc_list, 0)
            self.assertGreaterEqual(json.loads(out_list.getvalue())["count"], 1)

            out_rm = io.StringIO()
            with contextlib.redirect_stdout(out_rm):
                rc_rm = cli.main(["device", "remove", "--state", str(dst_hiro), "--yes"])
            self.assertEqual(rc_rm, 0)
            self.assertIn("device remove:", out_rm.getvalue())
            self.assertNotIn("{", out_rm.getvalue())

        fake_unbind = {
            "removed": True,
            "method": "POST",
            "http_status": 200,
            "pod": "55",
            "target": {"device_name": "Pixel-Old", "guid_shape": "store-12hex", "guid_preview": "AABB...EEFF"},
        }
        with patch("hiro.device_cli.remove_remote_device_slot", return_value=fake_unbind):
            out_ub = io.StringIO()
            with contextlib.redirect_stdout(out_ub):
                rc_ub = cli.main(["device", "unbind", "--remote", "--index", "1", "--yes"])
            self.assertEqual(rc_ub, 0)
            self.assertIn("device unbind: target=Pixel-Old (store-12hex)", out_ub.getvalue())

            out_ub_j = io.StringIO()
            with contextlib.redirect_stdout(out_ub_j):
                rc_ub_j = cli.main(["device", "unbind", "--remote", "--index", "1", "--yes", "--json"])
            self.assertEqual(rc_ub_j, 0)
            self.assertTrue(json.loads(out_ub_j.getvalue())["removed"])

        fake_profile = DeviceProfile(
            android_id="0123456789abcdef",
            guid=_make_wrapper_guid("0123456789abcdef"),
            state=_make_state_body(),
            storefront="143441-1,29",
        )
        class _FakeRuntime:
            state_dir = Path("state")
            def provision_device(self, username, start_url=None):
                return fake_profile
        with patch("hiro.device_cli.Runtime.create", return_value=_FakeRuntime()):
            out_new = io.StringIO()
            with contextlib.redirect_stdout(out_new):
                rc_new = cli.main(["device", "new", "--username", "bob"])
            self.assertEqual(rc_new, 0)
            self.assertIn("device new:", out_new.getvalue())
            self.assertNotIn("{", out_new.getvalue())

    def test_query_commands_keep_default_json(self) -> None:
        out_doc = io.StringIO()
        with contextlib.redirect_stdout(out_doc):
            rc_doc = cli.main(["doctor"])
        self.assertEqual(rc_doc, 0)
        self.assertIn("backends", json.loads(out_doc.getvalue()))

    def test_summary_print_survives_strict_gbk_stdout(self) -> None:
        raw = io.BytesIO()
        wrapped = io.TextIOWrapper(raw, encoding="gbk", errors="strict")
        with contextlib.redirect_stdout(wrapped):
            print_stdout("run: リック・アストリー.m4a | 1.00 MiB")
            wrapped.flush()
        decoded = raw.getvalue().decode("gbk")
        self.assertIn("run:", decoded)
        self.assertIn("\\u30fb", decoded)


if __name__ == "__main__":
    unittest.main()
