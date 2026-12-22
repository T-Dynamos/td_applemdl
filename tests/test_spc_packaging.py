import sys
import tomllib
import unittest
from unittest.mock import patch

from hiro import spc as spc_mod
from hiro.errors import SpcError
from tests.helpers import REPO


def _blocked_kotone_modules() -> dict[str, None]:
    blocked = {'kotone': None}
    for name in list(sys.modules):
        if name == 'kotone' or name.startswith('kotone.'):
            blocked[name] = None
    return blocked


class SpcMissingKotoneTests(unittest.TestCase):
    def test_build_spc_raises_clear_hint_when_kotone_missing(self) -> None:
        with patch.dict(sys.modules, _blocked_kotone_modules()):
            with self.assertRaises(SpcError) as ctx:
                spc_mod.build_spc(
                    b'\x00' * 16,
                    'skd://amp-api.example/p1/c1',
                    1234,
                    spck=b'\x11' * 16,
                )
        message = str(ctx.exception)
        self.assertIn('kotone is required to build an SPC', message)
        self.assertIn('pip install git+https://github.com/SyngUp/Kotone.git', message)

    def test_parse_with_materials_raises_clear_hint_when_kotone_missing(self) -> None:
        with patch.dict(sys.modules, _blocked_kotone_modules()):
            with self.assertRaises(SpcError) as ctx:
                spc_mod._parse_with_materials(b'\x00' * 16, b'\x11' * 16)
        message = str(ctx.exception)
        self.assertIn('kotone is required to parse an SPC', message)
        self.assertIn('pip install git+https://github.com/SyngUp/Kotone.git', message)


class PackagingMetadataTests(unittest.TestCase):
    def test_pyproject_declares_kotone_git_direct_dependency_and_metadata(self) -> None:
        data = tomllib.loads((REPO / 'pyproject.toml').read_text(encoding='utf-8'))
        project = data['project']
        deps = project['dependencies']
        self.assertIn('kotone @ git+https://github.com/SyngUp/Kotone.git', deps)
        self.assertNotIn('kotone>=0.1.0', deps)
        self.assertTrue(project.get('keywords'))
        self.assertTrue(project.get('classifiers'))
        urls = project.get('urls', {})
        self.assertEqual(urls.get('Homepage'), 'https://github.com/T-Dynamos/td_applemdl')
        self.assertEqual(urls.get('Repository'), 'https://github.com/T-Dynamos/td_applemdl.git')
        self.assertEqual(urls.get('Issues'), 'https://github.com/T-Dynamos/td_applemdl/issues')


def _make_test_rsa2048_cert_der() -> bytes:
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'hiro-test-fps')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.DER)


class SpcTllvAlignmentTests(unittest.TestCase):
    def test_default_options_match_reference_client_encoding(self) -> None:
        import struct
        opts = spc_mod.SpcTllvOptions()
        self.assertEqual(
            opts.encode_security_level_report(),
            struct.pack('>IIQI', 1, 0, spc_mod.SECURITY_LEVEL_MAIN, 0),
        )
        self.assertEqual(
            opts.encode_capabilities(),
            struct.pack('>QQ', 0, spc_mod.CAPABILITIES_MAIN),
        )
        self.assertEqual(opts.encode_protocol_version_used(), struct.pack('>I', 1))
        self.assertEqual(opts.encode_protocol_versions_supported(), struct.pack('>II', 1, 2))
        self.assertEqual(
            opts.encode_supported_key_formats(),
            struct.pack(
                '>IIIQQQ',
                1,
                0,
                3,
                spc_mod.KEY_FORMAT_V1_ENCRYPTED_CK,
                spc_mod.KEY_FORMAT_EXTENDED_ALT,
                spc_mod.KEY_FORMAT_VIDEO_EXTENDED,
            ),
        )
        self.assertIsNone(opts.encode_device_info())
        self.assertIsNone(opts.encode_kext_deny_list())

    def test_baseline_and_reference_client_presets(self) -> None:
        base = spc_mod.SpcTllvOptions.baseline()
        self.assertEqual(base.security_level, spc_mod.SECURITY_LEVEL_BASELINE)
        self.assertEqual(base.capabilities_low, spc_mod.CAPABILITIES_BASELINE)
        self.assertEqual(base.protocol_versions_supported, (1,))
        self.assertIsNone(base.encode_supported_key_formats())

        ref = spc_mod.SpcTllvOptions.reference_client()
        self.assertEqual(ref.security_level, spc_mod.SECURITY_LEVEL_MAIN)
        self.assertEqual(ref.capabilities_low, spc_mod.CAPABILITIES_MAIN)
        self.assertEqual(ref.device_type, spc_mod.DEVICE_TYPE_MAC)
        self.assertIsNotNone(ref.encode_device_info())

    def test_build_spc_with_tllv_options_round_trips_aligned_blocks(self) -> None:
        import struct
        from kotone import container as kotone_container
        from kotone import tllv as kotone_tllv

        cert_der = _make_test_rsa2048_cert_der()
        opts = spc_mod.SpcTllvOptions(
            security_level=spc_mod.SECURITY_LEVEL_MAIN,
            security_level_kdl=0x23,
            capabilities_low=spc_mod.CAPABILITIES_MAIN,
            protocol_version_used=2,
            protocol_versions_supported=(1, 2),
            supported_key_formats=spc_mod.DEFAULT_SUPPORTED_KEY_FORMATS,
            device_type=spc_mod.DEVICE_TYPE_MAC,
            kext_deny_list_version=0x23,
        )
        art = spc_mod.build_spc(
            cert_der,
            'skd://example.invalid/p1/c2',
            6798854408,
            seed=4242,
            now=1700000000,
            tllv_options=opts,
        )
        parsed = kotone_container.parse_spc(
            art.data,
            expected_cert_der=cert_der,
            spck=art.materials.spck,
        )
        self.assertTrue(parsed['valid'])
        blocks = {b['tag']: b['value'] for b in kotone_tllv.parse_tllv_stream(parsed['plaintext_tllv'])}
        self.assertEqual(
            blocks[spc_mod.TAG_SECURITY_LEVEL_REPORT],
            struct.pack('>IIQI', 1, 0, spc_mod.SECURITY_LEVEL_MAIN, 0x23),
        )
        self.assertEqual(
            blocks[spc_mod.TAG_CAPABILITIES],
            struct.pack('>QQ', 0, spc_mod.CAPABILITIES_MAIN),
        )
        self.assertEqual(blocks[spc_mod.TAG_PROTOCOL_VERSION_USED], struct.pack('>I', 2))
        self.assertEqual(blocks[spc_mod.TAG_PROTOCOL_VERSIONS_SUPPORTED], struct.pack('>II', 1, 2))
        self.assertEqual(
            blocks[spc_mod.TAG_SUPPORTED_KEY_FORMATS],
            opts.encode_supported_key_formats(),
        )
        self.assertEqual(
            blocks[spc_mod.TAG_DEVICE_INFO],
            struct.pack('>QII', spc_mod.DEVICE_TYPE_MAC, 0x000F0000, 1),
        )
        self.assertEqual(blocks[spc_mod.TAG_KEXT_DENY_LIST], struct.pack('>I', 0x23))
        self.assertEqual(art.materials.asset_id, 'skd://example.invalid/p1/c2')
        self.assertEqual(art.summary['tllv_options']['security_level'], hex(spc_mod.SECURITY_LEVEL_MAIN))

    def test_windows_client_preset_golden_field_encodings(self) -> None:
        opts = spc_mod.SpcTllvOptions.windows_client()
        self.assertEqual(
            opts.encode_security_level_report().hex(),
            '00000001000000004e7fd92421d588b400000000',
        )
        self.assertEqual(
            opts.encode_capabilities().hex(),
            '0000000000000000000000000000007f',
        )
        self.assertEqual(opts.encode_protocol_version_used().hex(), '00000001')
        self.assertEqual(
            opts.encode_protocol_versions_supported().hex(),
            '000000010000000200000004',
        )
        skf = opts.encode_supported_key_formats()
        assert skf is not None
        self.assertEqual(
            skf.hex(),
            '000000010000000000000003ffffffffaf0e3d5a00000000476b5220ffffffffa628ef83',
        )
        dev = opts.encode_device_info()
        assert dev is not None
        self.assertEqual(dev.hex(), 'fffffffff1832ac90000000000000001')
        self.assertIsNone(opts.encode_streaming_indicator())
        airplay = spc_mod.SpcTllvOptions(streaming_indicator=spc_mod.STREAMING_INDICATOR_AIRPLAY).encode_streaming_indicator()
        assert airplay is not None
        self.assertEqual(airplay.hex(), 'abb0256a31843974')
        av_adapter = spc_mod.SpcTllvOptions(streaming_indicator=spc_mod.STREAMING_INDICATOR_AV_ADAPTER).encode_streaming_indicator()
        assert av_adapter is not None
        self.assertEqual(av_adapter.hex(), 'b25e8adbee01f4d5')
        ext_flags = opts.encode_windows_ext_flags()
        assert ext_flags is not None
        self.assertEqual(ext_flags.hex(), '00000000')
        self.assertIsNone(opts.encode_windows_ext_context())
        self.assertEqual(
            spc_mod.SpcTllvOptions.encode_windows_ext_context_value(0x0102030405060708).hex(),
            '87e5ac0800000000010203040506070800000000',
        )

    def test_build_spc_with_windows_client_preset_round_trips(self) -> None:
        from kotone import container as kotone_container
        from kotone import tllv as kotone_tllv

        cert_der = _make_test_rsa2048_cert_der()
        base_opts = spc_mod.SpcTllvOptions.windows_client()
        ext_ctx = spc_mod.SpcTllvOptions.encode_windows_ext_context_value(0x1122334455667788)
        opts = spc_mod.SpcTllvOptions(
            security_level=base_opts.security_level,
            security_level_kdl=base_opts.security_level_kdl,
            capabilities_low=base_opts.capabilities_low,
            capabilities_high=base_opts.capabilities_high,
            protocol_version_used=base_opts.protocol_version_used,
            protocol_versions_supported=base_opts.protocol_versions_supported,
            supported_key_formats=base_opts.supported_key_formats,
            device_type=base_opts.device_type,
            device_os_version=base_opts.device_os_version,
            device_class=base_opts.device_class,
            streaming_indicator=base_opts.streaming_indicator,
            windows_ext_flags=base_opts.windows_ext_flags,
            windows_ext_context=ext_ctx,
        )
        art = spc_mod.build_spc(
            cert_der,
            'skd://example.invalid/p1/c2',
            6798854408,
            seed=7777,
            now=1700000000,
            tllv_options=opts,
        )
        parsed = kotone_container.parse_spc(
            art.data,
            expected_cert_der=cert_der,
            spck=art.materials.spck,
        )
        self.assertTrue(parsed['valid'])
        stream = kotone_tllv.parse_tllv_stream(parsed['plaintext_tllv'])
        tags = [b['tag'] for b in stream]
        blocks = {b['tag']: b['value'] for b in stream}
        self.assertEqual(blocks[spc_mod.TAG_SECURITY_LEVEL_REPORT].hex(), '00000001000000004e7fd92421d588b400000000')
        self.assertEqual(blocks[spc_mod.TAG_CAPABILITIES].hex(), '0000000000000000000000000000007f')
        self.assertEqual(blocks[spc_mod.TAG_PROTOCOL_VERSIONS_SUPPORTED].hex(), '000000010000000200000004')
        self.assertEqual(
            blocks[spc_mod.TAG_SUPPORTED_KEY_FORMATS].hex(),
            '000000010000000000000003ffffffffaf0e3d5a00000000476b5220ffffffffa628ef83',
        )
        self.assertEqual(blocks[spc_mod.TAG_DEVICE_INFO].hex(), 'fffffffff1832ac90000000000000001')
        self.assertEqual(len(blocks[spc_mod.TAG_STREAMING_INDICATOR]), 8)
        self.assertNotIn(
            blocks[spc_mod.TAG_STREAMING_INDICATOR].hex(),
            {'abb0256a31843974', 'b25e8adbee01f4d5'},
        )
        self.assertEqual(blocks[spc_mod.TAG_WINDOWS_EXT_CONTEXT], ext_ctx)
        self.assertEqual(blocks[spc_mod.TAG_WINDOWS_EXT_FLAGS].hex(), '00000000')
        self.assertLess(tags.index(spc_mod.TAG_SECURITY_LEVEL_REPORT), tags.index(spc_mod.TAG_SUPPORTED_KEY_FORMATS))
        self.assertLess(tags.index(spc_mod.TAG_OFFLINE_SYNC), tags.index(spc_mod.TAG_WINDOWS_EXT_CONTEXT))
        self.assertLess(tags.index(spc_mod.TAG_DEVICE_INFO), tags.index(spc_mod.TAG_WINDOWS_EXT_FLAGS))


def _make_test_rsa2048_keypair() -> tuple[object, bytes]:
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'hiro-test-fps-v3')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(2)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    return key, cert.public_bytes(serialization.Encoding.DER)


class SpcV3VideoContainerTests(unittest.TestCase):
    def test_v3_key_derivation_and_cmac_golden_vector(self) -> None:
        # Cross-checked against SDK 26.0.4 base_constants.rs seeds & sample_spc_v3.b64 master key
        mk = bytes.fromhex('70623a0f828ba05e9601895a7cbb1bea')
        enc_key, enc_iv, int_key = spc_mod.derive_spc_v3_keys(mk)
        self.assertEqual(len(enc_key), 16)
        self.assertEqual(len(enc_iv), 16)
        self.assertEqual(len(int_key), 16)
        self.assertEqual(enc_key, spc_mod.ecb_encrypt(mk, spc_mod.SPC_V3_ENCRYPTION_KEY_SEED))
        self.assertEqual(enc_iv, spc_mod.ecb_encrypt(mk, spc_mod.SPC_V3_ENCRYPTION_IV_SEED))
        self.assertEqual(int_key, spc_mod.ecb_encrypt(mk, spc_mod.SPC_V3_INTEGRITY_KEY_SEED))
        tag1 = spc_mod.compute_spc_v3_cmac(int_key, b'\x00' * 32)
        tag2 = spc_mod.compute_spc_v3_cmac(int_key, b'\x00' * 31 + b'\x01')
        self.assertEqual(len(tag1), 16)
        self.assertNotEqual(tag1, tag2)

    def test_build_spc_v3_video_round_trips_with_private_key_and_detects_tamper(self) -> None:
        import hashlib
        import struct

        priv_key, cert_der = _make_test_rsa2048_keypair()
        r2_v3 = bytes(range(21))
        sk_r1_v3 = spc_mod.SKR1_V3_VERSION_UUID + bytes(range(80))
        ext_auth = spc_mod.SpcTllvOptions.encode_ext_device_auth_value(bytes(range(80)))
        art = spc_mod.build_spc_v3_video(
            cert_der,
            'skd://example.invalid/p1503996182/c2',
            6798854408,
            seed=20261207,
            now=1700000000,
            protocol_version_used=2,
            r2_v3=r2_v3,
            sk_r1_v3=sk_r1_v3,
            ext_device_auth=ext_auth,
        )
        raw = art.data
        self.assertEqual(struct.unpack('>II', raw[0:8]), (3, 0))
        self.assertEqual(raw[8:24], spc_mod.SPC_V3_PROTOCOL_VERSION_UUID)
        self.assertEqual(raw[280:312], hashlib.sha256(cert_der).digest())
        self.assertEqual(raw[312:324], b'\x00' * 12)
        plen = struct.unpack('>I', raw[324:328])[0]
        self.assertEqual(len(raw), 328 + plen + 16)
        self.assertEqual(art.summary['spc_version'], 3)
        self.assertTrue(art.summary['has_video_session_key'])

        inspected = spc_mod.inspect_spc(raw, expected_cert_der=cert_der, private_key=priv_key)
        self.assertTrue(inspected['valid'])
        self.assertTrue(inspected['checks']['rsa_decrypt_ok'])
        self.assertTrue(inspected['checks']['cmac_valid'])
        self.assertTrue(inspected['checks']['cert_hash_matches'])
        blocks = {b['tag']: b['value'] for b in inspected['tllvs']}
        tags = [b['tag'] for b in inspected['tllvs']]
        self.assertEqual(blocks[spc_mod.TAG_PROTOCOL_VERSION_USED], struct.pack('>I', 2))
        self.assertEqual(blocks[spc_mod.TAG_SECURITY_LEVEL_REPORT].hex(), '00000001000000004e7fd92421d588b400000000')
        self.assertEqual(blocks[spc_mod.TAG_R2_V3], r2_v3)
        self.assertEqual(blocks[spc_mod.TAG_SKR1_V3], sk_r1_v3)
        self.assertEqual(blocks[spc_mod.TAG_EXT_DEVICE_AUTH], ext_auth)
        self.assertLess(tags.index(spc_mod.TAG_R2), tags.index(spc_mod.TAG_R2_V3))
        self.assertLess(tags.index(spc_mod.TAG_R2_V3), tags.index(spc_mod.TAG_SKR1_V3))

        tampered = bytearray(raw)
        tampered[330] ^= 0x01
        bad = spc_mod.parse_spc_v3_container(bytes(tampered), expected_cert_der=cert_der, private_key=priv_key)
        self.assertFalse(bad['valid'])
        self.assertFalse(bad['checks']['cmac_valid'])

    def test_build_spc_v3_without_video_sk_and_sdk_main_vector_fields(self) -> None:
        import struct
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding as asym_padding

        priv_key, cert_der = _make_test_rsa2048_keypair()
        art = spc_mod.build_spc_v3_video(
            cert_der,
            'skd://example.invalid/p1503996182/c2',
            6798854408,
            seed=42,
            now=1700000000,
            protocol_version_used=1,
        )
        self.assertFalse(art.summary['has_video_session_key'])
        inspected = spc_mod.inspect_spc(art.data, expected_cert_der=cert_der, private_key=priv_key)
        self.assertTrue(inspected['valid'])
        blocks = {b['tag']: b['value'] for b in inspected['tllvs']}
        self.assertEqual(blocks[spc_mod.TAG_PROTOCOL_VERSION_USED], struct.pack('>I', 1))
        self.assertNotIn(spc_mod.TAG_R2_V3, blocks)
        self.assertNotIn(spc_mod.TAG_SKR1_V3, blocks)

        # Cross-check against local SDK 4.4.5 AppleMain spc.bin when present (non-tracked dev/tmp)
        ksm_dir = REPO / 'dev' / 'tmp' / 'fps-sdk' / '4.4.5' / 'Development' / 'Key_Server_Module'
        main_spc = ksm_dir / 'Test_Vectors' / 'security_level_AppleMain' / 'spc.bin'
        dev_key = ksm_dir / 'Development_Credentials' / 'dev_private_key.pem'
        if main_spc.exists() and dev_key.exists():
            raw_main = main_spc.read_bytes()
            self.assertEqual(len(raw_main), 2912)
            self.assertEqual(struct.unpack('>II', raw_main[:8]), (1, 0))
            priv = serialization.load_pem_private_key(dev_key.read_bytes(), password=None)
            spck = priv.decrypt(
                raw_main[24:152],
                asym_padding.OAEP(mgf=asym_padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA1(), label=None),
            )
            pt = spc_mod.cbc_decrypt(spck, raw_main[8:24], raw_main[176:])
            from kotone import tllv as kotone_tllv
            main_blocks = {b['tag']: b['value'] for b in kotone_tllv.parse_tllv_stream(pt)}
            self.assertEqual(
                blocks[spc_mod.TAG_SECURITY_LEVEL_REPORT],
                main_blocks[spc_mod.TAG_SECURITY_LEVEL_REPORT],
            )

    def test_encode_ext_device_auth_block_golden_vectors(self) -> None:
        g0_expected = (
            bytes.fromhex('0000000200000050')
            + bytes.fromhex(
                '1324c4b50303385691aea05f252e8267'
                '010d6d3bb1ea8ab4e55ce566cd0c743e'
                '481bb505a60780a7a30f7c1e4b622062'
                '33738fe21710bcbdde50d7b50d6c0dca'
                '4b005bab277a16c037d333bd7e7a9f42'
            )
        )
        g1_expected = (
            bytes.fromhex('0000000200000050')
            + bytes.fromhex(
                'e92c2ed8770c3303ccd8a474b1bf1d54'
                '3f5e496ece14006f6f70ee309e227166'
                '8baf0498615a6ba3d9d8b76abdd7640f'
                'ed5a122007bb2efa2d068ce27436b5c2'
                'c3a3ec4739599e7f8c4c71cf8a672dbf'
            )
        )
        b0 = spc_mod.encode_ext_device_auth_block(plaintext_body=bytes(80))
        b1 = spc_mod.encode_ext_device_auth_block(plaintext_body=bytes(range(80)))
        self.assertEqual(b0, g0_expected)
        self.assertEqual(b1, g1_expected)
        self.assertEqual(spc_mod.decode_ext_device_auth_block(b0)['plaintext_body'], bytes(80))
        self.assertEqual(spc_mod.decode_ext_device_auth_block(b1)['plaintext_body'], bytes(range(80)))

        with self.assertRaises(spc_mod.SpcError):
            spc_mod.encode_ext_device_auth_block(plaintext_body=b'short')
        with self.assertRaises(spc_mod.SpcError):
            spc_mod.encode_ext_device_auth_block()
        with self.assertRaises(spc_mod.SpcError):
            spc_mod.decode_ext_device_auth_block(b'short')

    def test_encode_ext_device_auth_block_structured_and_spc_packaging(self) -> None:
        import hashlib
        from dataclasses import replace

        priv_key, cert_der = _make_test_rsa2048_keypair()
        nonce = bytes.fromhex('00112233445566778899aabbccddeeff')
        material = bytes(range(0x20, 0x40))
        block = spc_mod.encode_ext_device_auth_block(
            cert_der=cert_der,
            nonce=nonce,
            session_material=material,
        )
        self.assertEqual(len(block), 88)
        decoded = spc_mod.decode_ext_device_auth_block(block)
        self.assertEqual(decoded['version'], 2)
        self.assertEqual(decoded['body_len'], 80)
        self.assertEqual(decoded['nonce'], nonce)
        self.assertEqual(decoded['flags'], 0x14080100)
        self.assertEqual(decoded['auth_type'], 4)
        self.assertEqual(decoded['cert_sha1'], hashlib.sha1(cert_der).digest())
        self.assertEqual(decoded['session_material_len'], 32)
        self.assertEqual(decoded['session_material'], material)

        opts = replace(spc_mod.SpcTllvOptions.windows_client(), ext_device_auth=block)
        art = spc_mod.build_spc_v3_video(
            cert_der,
            'skd://example.invalid/p1503996182/c2',
            6798854408,
            seed=7,
            now=1700000000,
            tllv_options=opts,
        )
        inspected = spc_mod.inspect_spc(art.data, expected_cert_der=cert_der, private_key=priv_key)
        self.assertTrue(inspected['valid'])
        blocks = {b['tag']: b['value'] for b in inspected['tllvs']}
        self.assertEqual(blocks[spc_mod.TAG_EXT_DEVICE_AUTH], block)

    def test_macos_client_preset_main_and_software_baseline(self) -> None:
        opts_main = spc_mod.SpcTllvOptions.macos_client()
        self.assertEqual(opts_main.security_level, spc_mod.SECURITY_LEVEL_MAIN)
        self.assertEqual(opts_main.capabilities_low, spc_mod.CAPABILITIES_MAIN)
        self.assertEqual(opts_main.device_type, spc_mod.DEVICE_TYPE_MAC)
        self.assertEqual(opts_main.protocol_versions_supported, (1, 2, 4))
        self.assertEqual(opts_main.kext_deny_list_version, 0)
        self.assertIsNone(opts_main.windows_ext_flags)
        self.assertEqual(opts_main.device_class, 1)

        opts_sw = spc_mod.SpcTllvOptions.macos_client(main=False)
        self.assertEqual(opts_sw.security_level, spc_mod.SECURITY_LEVEL_BASELINE)
        self.assertEqual(opts_sw.capabilities_low, spc_mod.CAPABILITIES_BASELINE)
        summary = opts_sw.describe()
        self.assertEqual(summary['device_type'], hex(spc_mod.DEVICE_TYPE_MAC))
        self.assertEqual(summary['capabilities'], hex(0x5F))
        self.assertIsNone(summary['windows_ext_flags'])

    def test_macos_device_identity_and_ext_device_auth_type_2(self) -> None:
        _, cert_der = _make_test_rsa2048_keypair()
        uuid_bytes = bytes.fromhex('0123456789abcdef0123456789abcdef')
        dev_id = spc_mod.SpcTllvOptions.encode_macos_device_identity_value(
            uuid_bytes,
            version=1,
            flags=2,
            os_version=0x001A0703,
        )
        self.assertEqual(len(dev_id), spc_mod.MACOS_DEVICE_IDENTITY_LEN)
        self.assertEqual(
            dev_id,
            bytes.fromhex(
                '0000000100000002'
                '0123456789abcdef0123456789abcdef'
                '0000000000000000001a0703'
            ),
        )
        with self.assertRaises(spc_mod.SpcError):
            spc_mod.SpcTllvOptions.encode_macos_device_identity_value(b'short')

        block = spc_mod.encode_ext_device_auth_block(
            cert_der=cert_der,
            nonce=b'\xaa' * 16,
            session_material=b'\xbb' * 32,
            auth_type=spc_mod.EXT_DEVICE_AUTH_TYPE_MACOS,
        )
        decoded = spc_mod.decode_ext_device_auth_block(block)
        self.assertEqual(decoded['auth_type'], 2)

    def test_macos_client_spc_v3_packaging_with_apple_silicon_tags(self) -> None:
        priv_key, cert_der = _make_test_rsa2048_keypair()
        dev_id = spc_mod.SpcTllvOptions.encode_macos_device_identity_value(
            bytes(range(16)),
            os_version=0x001A0703,
        )
        ext_ctx = spc_mod.SpcTllvOptions.encode_windows_ext_context_value(0x1122334455667788)
        ext_auth = spc_mod.encode_ext_device_auth_block(
            cert_der=cert_der,
            nonce=bytes(range(16)),
            session_material=bytes(range(32)),
            auth_type=spc_mod.EXT_DEVICE_AUTH_TYPE_MACOS,
        )
        mac_ext = bytes.fromhex('0102030405060708')
        as_attest = b'\x30\x82\x00\x20' + b'\x55' * 32
        as_chip = bytes(range(28))
        opts = spc_mod.SpcTllvOptions.macos_client(
            main=True,
            ext_device_auth=ext_auth,
            device_identity=dev_id,
            windows_ext_context=ext_ctx,
            macos_platform_ext=mac_ext,
            apple_silicon_attestation=as_attest,
            apple_silicon_chip_id=as_chip,
        )
        art = spc_mod.build_spc_v3_video(
            cert_der,
            'skd://example.invalid/p1503996182/c2',
            6798854408,
            seed=9,
            now=1700000000,
            tllv_options=opts,
        )
        inspected = spc_mod.inspect_spc(art.data, expected_cert_der=cert_der, private_key=priv_key)
        self.assertTrue(inspected['valid'])
        blocks = {b['tag']: b['value'] for b in inspected['tllvs']}
        self.assertEqual(blocks[spc_mod.TAG_DEVICE_IDENTITY], dev_id)
        self.assertEqual(blocks[spc_mod.TAG_EXT_DEVICE_AUTH], ext_auth)
        self.assertEqual(blocks[spc_mod.TAG_WINDOWS_EXT_CONTEXT], ext_ctx)
        self.assertEqual(blocks[spc_mod.TAG_MACOS_PLATFORM_EXT], mac_ext)
        self.assertEqual(blocks[spc_mod.TAG_APPLE_SILICON_ATTESTATION], as_attest)
        self.assertEqual(blocks[spc_mod.TAG_APPLE_SILICON_CHIP_ID], as_chip)
        self.assertNotIn(spc_mod.TAG_WINDOWS_EXT_FLAGS, blocks)

        with self.assertRaises(spc_mod.SpcError):
            spc_mod.SpcTllvOptions.macos_client(macos_platform_ext=b'short').encode_macos_platform_ext()
        with self.assertRaises(spc_mod.SpcError):
            spc_mod.SpcTllvOptions.macos_client(apple_silicon_chip_id=b'short').encode_apple_silicon_chip_id()
        with self.assertRaises(spc_mod.SpcError):
            spc_mod.SpcTllvOptions.macos_client(apple_silicon_attestation=b'').encode_apple_silicon_attestation()

    def test_macos_device_identity_from_uuid_roundtrip(self) -> None:
        uuid_str = '12345678-9ABC-DEF0-1234-56789ABCDEF0'
        encoded = spc_mod.SpcTllvOptions.encode_macos_device_identity_from_uuid(
            uuid_str.lower(),
            version=1,
            flags=0,
            os_version=0x001A0703,
        )
        self.assertEqual(len(encoded), spc_mod.MACOS_DEVICE_IDENTITY_LEN)
        decoded = spc_mod.SpcTllvOptions.decode_macos_device_identity_value(encoded)
        self.assertEqual(decoded['version'], 1)
        self.assertEqual(decoded['flags'], 0)
        self.assertEqual(decoded['platform_uuid'], bytes.fromhex('123456789abcdef0123456789abcdef0'))
        self.assertEqual(decoded['platform_uuid_str'], uuid_str)
        self.assertEqual(decoded['reserved'], (0, 0))
        self.assertEqual(decoded['os_version'], 0x001A0703)
        with self.assertRaises(spc_mod.SpcError):
            spc_mod.SpcTllvOptions.encode_macos_device_identity_from_uuid('not-a-uuid')
        with self.assertRaises(spc_mod.SpcError):
            spc_mod.SpcTllvOptions.decode_macos_device_identity_value(b'\x00' * 16)

    def test_macos_supported_key_formats_full_64bit_vs_windows_sext(self) -> None:
        mac_kf = spc_mod.SpcTllvOptions.macos_client().encode_supported_key_formats()
        win_kf = spc_mod.SpcTllvOptions.windows_client().encode_supported_key_formats()
        self.assertIsNotNone(mac_kf)
        self.assertIsNotNone(win_kf)
        assert mac_kf is not None and win_kf is not None
        self.assertEqual(len(mac_kf), 36)
        self.assertEqual(
            mac_kf.hex(),
            '000000010000000000000003'
            '58b38165af0e3d5a'
            'c548fe97476b5220'
            '657f8b8da628ef83',
        )
        self.assertNotEqual(mac_kf, win_kf)
        self.assertEqual(spc_mod.MACOS_SUPPORTED_KEY_FORMATS[2], spc_mod.KEY_FORMAT_VIDEO_EXTENDED)

    def test_macos_v3_video_preset_and_v2_main_packaging_golden(self) -> None:
        import struct

        priv_key, cert_der = _make_test_rsa2048_keypair()
        dev_id = spc_mod.SpcTllvOptions.encode_macos_device_identity_from_uuid(
            'A1B2C3D4-E5F6-4789-ABCD-0123456789AB',
            os_version=0x001A0703,
        )
        ext_auth = spc_mod.encode_ext_device_auth_block(
            cert_der=cert_der,
            nonce=b'\x11' * 16,
            session_material=b'\x22' * 32,
            auth_type=spc_mod.EXT_DEVICE_AUTH_TYPE_MACOS,
        )
        r2_v3 = b'\x01' + b'\x33' * 20
        sk_r1_v3 = spc_mod.SKR1_V3_VERSION_UUID + b'\x44' * 80
        opts_v3 = spc_mod.SpcTllvOptions.macos_v3_video(
            main=True,
            ext_device_auth=ext_auth,
            device_identity=dev_id,
            r2_v3=r2_v3,
            sk_r1_v3=sk_r1_v3,
        )
        art_v3 = spc_mod.build_spc_v3_video(
            cert_der,
            'skd://example.invalid/p1503996182/c2',
            6798854408,
            seed=19,
            now=1700000000,
            tllv_options=opts_v3,
        )
        self.assertTrue(art_v3.summary['has_video_session_key'])
        insp = spc_mod.inspect_spc(art_v3.data, expected_cert_der=cert_der, private_key=priv_key)
        self.assertTrue(insp['valid'])
        blocks = {b['tag']: b['value'] for b in insp['tllvs']}
        self.assertEqual(blocks[spc_mod.TAG_PROTOCOL_VERSION_USED], struct.pack('>I', 2))
        self.assertEqual(blocks[spc_mod.TAG_R2_V3], r2_v3)
        self.assertEqual(blocks[spc_mod.TAG_SKR1_V3], sk_r1_v3)
        self.assertEqual(blocks[spc_mod.TAG_DEVICE_IDENTITY], dev_id)
        self.assertEqual(blocks[spc_mod.TAG_EXT_DEVICE_AUTH], ext_auth)
        self.assertEqual(
            blocks[spc_mod.TAG_SECURITY_LEVEL_REPORT].hex(),
            '00000001000000004e7fd92421d588b400000000',
        )

        # macOS CoreLSKD/lskdd native SPC v2 container + Main + full 64-bit ExtendedCK declaration
        opts_v2 = spc_mod.SpcTllvOptions.macos_client(main=True, device_identity=dev_id)
        spck_v2 = b'\x55' * 16
        art_v2 = spc_mod.build_spc(
            cert_der,
            'skd://example.invalid/p1503996182/c2',
            6798854408,
            spck=spck_v2,
            seed=23,
            now=1700000000,
            tllv_options=opts_v2,
            container_version=spc_mod.SPC_V2_VERSION,
        )
        self.assertEqual(art_v2.summary['spc_version'], 2)
        from kotone import container as kotone_container
        from kotone import tllv as kotone_tllv
        v2_parsed = kotone_container.parse_spc(art_v2.data, expected_cert_der=cert_der, spck=spck_v2)
        v2_blocks = {b['tag']: b['value'] for b in kotone_tllv.parse_tllv_stream(v2_parsed['plaintext_tllv'])}
        self.assertEqual(v2_blocks[spc_mod.TAG_SECURITY_LEVEL_REPORT].hex(), '00000001000000004e7fd92421d588b400000000')
        self.assertEqual(v2_blocks[spc_mod.TAG_CAPABILITIES].hex(), '0000000000000000000000000000007f')
        self.assertEqual(v2_blocks[spc_mod.TAG_DEVICE_IDENTITY], dev_id)
        self.assertIn(bytes.fromhex('657f8b8da628ef83'), v2_blocks[spc_mod.TAG_SUPPORTED_KEY_FORMATS])

    def test_protocol_primitives_delegate_to_kotone(self) -> None:
        import kotone
        from hiro import ckc as ckc_mod

        self.assertIsInstance(spc_mod.SpcTllvOptions.macos_v3_video(), kotone.SpcTllvOptions)
        self.assertIs(ckc_mod.CkcMessage, kotone.CkcMessage)
        self.assertIs(ckc_mod.ExtendedCkPayload, kotone.ExtendedCkPayload)
        self.assertEqual(spc_mod.SPC_V3_HEADER_LEN, kotone.SPC_V3_HEADER_LEN)
