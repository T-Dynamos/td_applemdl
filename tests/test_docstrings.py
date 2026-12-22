"""Docstring coverage measurement helper and regression checks for Hiro public APIs."""

from __future__ import annotations

import ast
import pathlib
import tomllib
import unittest
from dataclasses import dataclass

from tests.helpers import REPO

COVERED_MODULES: tuple[str, ...] = (
    "hiro/__init__.py",
    "hiro/__main__.py",
    "hiro/alac_repair.py",
    "hiro/auth/__init__.py",
    "hiro/auth/adi_arithmetic.py",
    "hiro/auth/adi_core.py",
    "hiro/auth/adi_device.py",
    "hiro/auth/adi_mac.py",
    "hiro/auth/adi_state.py",
    "hiro/auth/adi_store.py",
    "hiro/auth/adi_windows.py",
    "hiro/auth/backend.py",
    "hiro/auth/file_key.py",
    "hiro/auth/parameters.py",
    "hiro/auth/profile.py",
    "hiro/auth/provisioning.py",
    "hiro/auth/provisioning_adjust.py",
    "hiro/auth/provisioning_hardware.py",
    "hiro/auth/provisioning_messages.py",
    "hiro/auth/provisioning_session.py",
    "hiro/auth/sap.py",
    "hiro/auth/sap_certificate.py",
    "hiro/auth/sap_core.py",
    "hiro/auth/sap_driver.py",
    "hiro/auth/sap_initial.py",
    "hiro/auth/sap_session.py",
    "hiro/auth/sap_signing.py",
    "hiro/auth/state_file.py",
    "hiro/auth/state_import.py",
    "hiro/auth/store.py",
    "hiro/auth/store_tables.py",
    "hiro/auth/tables_gen.py",
    "hiro/auth/windows_session.py",
    "hiro/auth_types.py",
    "hiro/backends/__init__.py",
    "hiro/backends/port.py",
    "hiro/ckc.py",
    "hiro/classic.py",
    "hiro/classic_keybag.py",
    "hiro/classic_seed.py",
    "hiro/classic_seed_expand.py",
    "hiro/classic_sids.py",
    "hiro/cli.py",
    "hiro/config.py",
    "hiro/crypto.py",
    "hiro/defrag.py",
    "hiro/deprecated/__init__.py",
    "hiro/deprecated/gsa.py",
    "hiro/deprecated/login_flow.py",
    "hiro/deprecated/pet_login.py",
    "hiro/deprecated/srp.py",
    "hiro/device_admin.py",
    "hiro/device_cli.py",
    "hiro/doctor.py",
    "hiro/errors.py",
    "hiro/identity.py",
    "hiro/kbsync.py",
    "hiro/live.py",
    "hiro/log.py",
    "hiro/m3u8.py",
    "hiro/media.py",
    "hiro/media_pipeline.py",
    "hiro/mp4stream.py",
    "hiro/mux.py",
    "hiro/certs.py",
    "hiro/net.py",
    "hiro/radio.py",
    "hiro/runtime.py",
    "hiro/sbsync.py",
    "hiro/session.py",
    "hiro/spc.py",
    "hiro/spotify.py",
    "hiro/subplayback.py",
    "hiro/tokens.py",
    "hiro/urls.py",
    "hiro/video_kd.py",
    "hiro/wrapper_migrate/__init__.py",
    "hiro/wrapper_migrate/container.py",
    "hiro/wrapper_migrate/derive_pure.py",
    "hiro/wrapper_migrate/mutate_b.py",
    "hiro/wrapper_migrate/pure_ops.py",
    "hiro/wrapper_migrate/stages.py",
    "hiro/wrapper_migrate/v_semantic.py",
    "hiro/wrapper_migrate/v_tables.py",
    "hiro/wrapper_migrate/vcore.py",
    "hiro/wrapper_migrate/vhelper_ring.py",
    "hiro/wrapper_migrate/vhelper_tail.py",
    "hiro/wrapper_migrate/vhelper_unroll.py",
    "hiro/wrapper_migrate/xform_pure.py",
)


@dataclass(frozen=True)
class DocstringStats:
    """Aggregated AST docstring coverage counts for a set of Python modules."""

    modules_documented: int
    modules_total: int
    classes_documented: int
    classes_total: int
    functions_documented: int
    functions_total: int
    missing: tuple[str, ...]

    @property
    def public_total(self) -> int:
        """Total public classes and public functions/methods inspected."""
        return self.classes_total + self.functions_total

    @property
    def public_documented(self) -> int:
        """Total public classes and public functions/methods with docstrings."""
        return self.classes_documented + self.functions_documented

    @property
    def public_coverage_pct(self) -> float:
        """Percentage of public classes and functions/methods with docstrings."""
        if self.public_total == 0:
            return 100.0
        return (self.public_documented / self.public_total) * 100.0


def measure_docstring_coverage(paths: list[pathlib.Path] | tuple[pathlib.Path, ...]) -> DocstringStats:
    """Measure module, public class, and public function/method docstring coverage via AST."""
    mod_doc = mod_tot = cls_doc = cls_tot = fn_doc = fn_tot = 0
    missing: list[str] = []

    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO).as_posix() if path.is_absolute() else path.as_posix()
        mod_tot += 1
        if ast.get_docstring(tree):
            mod_doc += 1
        else:
            missing.append(f"{rel}:1 <module>")

        def _visit(body: list[ast.stmt], prefix: str = "") -> None:
            nonlocal cls_doc, cls_tot, fn_doc, fn_tot
            for node in body:
                if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                    cls_tot += 1
                    if ast.get_docstring(node):
                        cls_doc += 1
                    else:
                        missing.append(f"{rel}:{node.lineno} class {prefix}{node.name}")
                    _visit(node.body, f"{prefix}{node.name}.")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    is_dunder = node.name.startswith("__") and node.name.endswith("__")
                    if not node.name.startswith("_") and not is_dunder:
                        fn_tot += 1
                        if ast.get_docstring(node):
                            fn_doc += 1
                        else:
                            missing.append(f"{rel}:{node.lineno} def {prefix}{node.name}")

        _visit(tree.body)

    return DocstringStats(
        modules_documented=mod_doc,
        modules_total=mod_tot,
        classes_documented=cls_doc,
        classes_total=cls_tot,
        functions_documented=fn_doc,
        functions_total=fn_tot,
        missing=tuple(missing),
    )


class DocstringAndTypeConfigTests(unittest.TestCase):
    """Verify docstring coverage on covered public modules and mypy starter configuration."""

    def test_covered_modules_have_complete_public_docstrings(self) -> None:
        paths = [REPO / rel for rel in COVERED_MODULES]
        all_py = sorted((REPO / "hiro").rglob("*.py"))
        self.assertEqual(sorted(paths), all_py)
        stats = measure_docstring_coverage(paths)
        self.assertEqual(stats.modules_documented, stats.modules_total, stats.missing)
        self.assertEqual(stats.missing, ())
        self.assertEqual(stats.public_documented, stats.public_total)

    def test_repo_coverage_measurement_runs_cleanly(self) -> None:
        all_py = sorted((REPO / "hiro").rglob("*.py"))
        stats = measure_docstring_coverage(all_py)
        self.assertGreater(stats.modules_total, 0)
        self.assertGreater(stats.public_total, 0)
        self.assertGreaterEqual(stats.public_coverage_pct, 95.0)

    def test_pyproject_configures_mypy_and_dev_extra(self) -> None:
        data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
        dev_deps = data["project"]["optional-dependencies"]["dev"]
        self.assertTrue(any(dep.startswith("mypy") for dep in dev_deps), dev_deps)
        mypy_cfg = data["tool"]["mypy"]
        self.assertFalse(mypy_cfg["check_untyped_defs"])
        self.assertTrue(mypy_cfg["ignore_missing_imports"])
        self.assertEqual(mypy_cfg["files"], ["hiro"])
