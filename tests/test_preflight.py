"""Unit tests for scripts/preflight.py."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import preflight  # noqa: E402


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo_dir, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


# Bugs caught: 0, False positives: 0
class TestTagGrammar(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_normal_release_tags(self) -> None:
        for tag, ver in (
            ("v0.1.0", "0.1.0"),
            ("v1.2.3", "1.2.3"),
            ("v2", "2"),
            ("v2026.12.5", "2026.12.5"),
        ):
            parsed = preflight.parse_tag(tag)
            self.assertEqual(parsed.tag, tag)
            self.assertEqual(parsed.version, ver)
            self.assertEqual(parsed.pkgver, ver)
            self.assertEqual(parsed.pkgrel, "1")
            self.assertFalse(parsed.arch_only)
            self.assertFalse(parsed.prerelease)

    # Bugs caught: 0, False positives: 0
    def test_arch_only_rebuild_tags(self) -> None:
        for tag, ver, rel in (
            ("v1.2.3-2", "1.2.3", "2"),
            ("v1.2.3-9", "1.2.3", "9"),
            ("v1.2.3-10", "1.2.3", "10"),
            ("v0.4-12", "0.4", "12"),
        ):
            parsed = preflight.parse_tag(tag)
            self.assertEqual(parsed.version, ver)
            self.assertEqual(parsed.pkgver, ver)
            self.assertEqual(parsed.pkgrel, rel)
            self.assertTrue(parsed.arch_only)
            self.assertFalse(parsed.prerelease)

    # Bugs caught: 0, False positives: 0
    def test_prerelease_tags(self) -> None:
        cases = (
            ("v1.2.3-alpha", "1.2.3-alpha", "1.2.3alpha"),
            ("v1.2.3-alpha.1", "1.2.3-alpha.1", "1.2.3alpha1"),
            ("v1.2.3-beta2", "1.2.3-beta2", "1.2.3beta2"),
            ("v1.2.3-rc.1", "1.2.3-rc.1", "1.2.3rc1"),
            ("v2.0-rc12", "2.0-rc12", "2.0rc12"),
        )
        for tag, version, pkgver in cases:
            parsed = preflight.parse_tag(tag)
            self.assertEqual(parsed.version, version)
            self.assertEqual(parsed.pkgver, pkgver)
            self.assertEqual(parsed.pkgrel, "1")
            self.assertFalse(parsed.arch_only)
            self.assertTrue(parsed.prerelease)

    # Bugs caught: 0, False positives: 0
    def test_invalid_tags_rejected(self) -> None:
        invalid_tags = [
            "",
            "1.2.3",
            "v1.2.3-0",
            "v1.2.3-1",
            "v1.2.3-02",
            "v1.2.3+build.1",
            " v1.2.3",
            "v1.2.3 ",
            "v1.2.3\n",
            "v1.2 3",
            "v1.2.3-dev.1",
            "v1.2.3-rc.1-2",
            "v1.2.3-",
            "v.1.2.3",
            "v1.2.3.",
        ]
        for bad in invalid_tags:
            with self.subTest(tag=bad):
                with self.assertRaises(preflight.PreflightError):
                    preflight.parse_tag(bad)


# Bugs caught: 0, False positives: 0
class TestManifestParsers(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_cargo_workspace_and_package_and_auto(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_toml = root / "Cargo.toml"
            ws_toml.write_text(
                '[workspace.package]\nversion = "1.4.0"\n\n'
                '[package]\nname = "demo"\nversion = { workspace = true }\n',
                encoding="utf-8",
            )
            self.assertEqual(preflight.parse_manifest(ws_toml, "cargo-workspace").version, "1.4.0")
            self.assertEqual(preflight.parse_manifest(ws_toml, "auto").version, "1.4.0")
            with self.assertRaises(preflight.PreflightError):
                preflight.parse_manifest(ws_toml, "cargo-package")

            pkg_dir = root / "pkg"
            pkg_dir.mkdir()
            pkg_toml = pkg_dir / "Cargo.toml"
            pkg_toml.write_text('[package]\nname = "solo"\nversion = "2.1.0"\n', encoding="utf-8")
            self.assertEqual(preflight.parse_manifest(pkg_toml, "cargo-package").version, "2.1.0")
            self.assertEqual(preflight.parse_manifest(pkg_toml, "auto").version, "2.1.0")

    # Bugs caught: 0, False positives: 0
    def test_pyproject_and_pep440_prerelease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pyproj = Path(tmp) / "pyproject.toml"
            pyproj.write_text('[project]\nname = "demo"\nversion = "1.2.3rc1"\n', encoding="utf-8")
            parsed = preflight.parse_manifest(pyproj, "auto")
            self.assertEqual(parsed.resolved_format, "pyproject")
            self.assertEqual(parsed.version, "1.2.3rc1")

            tag = preflight.parse_tag("v1.2.3-rc.1")
            preflight.verify_version_against_tag(
                parsed, tag, check_pkgrel=False, allow_pkgrel_override=False
            )

    # Bugs caught: 0, False positives: 0
    def test_pkgbuild_parsing_and_templates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pb = root / "PKGBUILD"
            pb.write_text(
                "pkgname=demo\n"
                "pkgver='1.2.3' # comment\n"
                "pkgrel=2\n"
                "pkgver() {\n"
                "  pkgver=9.9.9\n"
                "}\n",
                encoding="utf-8",
            )
            parsed = preflight.parse_manifest(pb, "auto")
            self.assertEqual(parsed.resolved_format, "pkgbuild")
            self.assertEqual(parsed.version, "1.2.3")
            self.assertEqual(parsed.pkgrel, "2")
            self.assertFalse(parsed.templated)

            pb_tpl = root / "PKGBUILD.in"
            pb_tpl.write_text("pkgname=demo\npkgver=@VERSION@\npkgrel=@PKGREL@\n", encoding="utf-8")
            parsed_tpl = preflight.parse_manifest(pb_tpl, "auto")
            self.assertTrue(parsed_tpl.templated)
            preflight.verify_version_against_tag(
                parsed_tpl,
                preflight.parse_tag("v3.4.5"),
                check_pkgrel=True,
                allow_pkgrel_override=False,
            )

            # Concatenated shell literals must be rejected instead of taking only the quoted prefix.
            pb_concat = root / "PKGBUILD.concat"
            pb_concat.write_text("pkgname=demo\npkgver='1.2.3'.4\npkgrel=1\n", encoding="utf-8")
            with self.assertRaises(preflight.PreflightError):
                preflight.parse_manifest(pb_concat, "pkgbuild")

            # Unspaced '#' inside an unquoted value is literal in bash, not a comment.
            pb_hash = root / "PKGBUILD.hash"
            pb_hash.write_text("pkgname=demo\npkgver=1.2.3#notcomment\npkgrel=1\n", encoding="utf-8")
            self.assertEqual(preflight.parse_manifest(pb_hash, "pkgbuild").version, "1.2.3#notcomment")

            # Trailing ';' terminator (with optional comment) is valid static shell syntax.
            pb_semi = root / "PKGBUILD.semi"
            pb_semi.write_text("pkgname=demo\npkgver='1.2.3'; # ok\npkgrel=1;\n", encoding="utf-8")
            parsed_semi = preflight.parse_manifest(pb_semi, "pkgbuild")
            self.assertEqual(parsed_semi.version, "1.2.3")
            self.assertEqual(parsed_semi.pkgrel, "1")

    # Bugs caught: 0, False positives: 0
    def test_pkgbuild_missing_pkgrel_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pb = Path(tmp) / "PKGBUILD"
            pb.write_text("pkgname=demo\npkgver=1.2.3\n", encoding="utf-8")
            parsed = preflight.parse_manifest(pb, "pkgbuild")
            with self.assertRaisesRegex(preflight.PreflightError, "missing top-level pkgrel"):
                preflight.verify_version_against_tag(
                    parsed,
                    preflight.parse_tag("v1.2.3"),
                    check_pkgrel=True,
                    allow_pkgrel_override=False,
                )

    # Bugs caught: 0, False positives: 0
    def test_cmake_bracket_comments_and_case_sensitive_mv_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmake = Path(tmp) / "CMakeLists.txt"
            cmake.write_text(
                "#[[ old multiline comment\n"
                'set(MV_VERSION "0.0.1")\n'
                "]]\n"
                "#[=[\n"
                'set(MV_VERSION "0.0.2")\n'
                "]=]\n"
                'set(mv_version "0.0.3")\n'
                'message(STATUS [[ literal #[[ marker inside bracket arg ]])\n'
                'SET(MV_VERSION "5.6.7")\n'
                'message(STATUS [[ closing ]] later ]])\n',
                encoding="utf-8",
            )
            self.assertEqual(preflight.parse_manifest(cmake, "auto").version, "5.6.7")

    # Bugs caught: 0, False positives: 0
    def test_cmake_mv_and_project_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cmake_mv = root / "CMakeLists.txt"
            cmake_mv.write_text(
                '# set(MV_VERSION "0.0.0")\n'
                'set(MV_VERSION "3.2.1")\n'
                "project(demo VERSION 0.0.1)\n",
                encoding="utf-8",
            )
            self.assertEqual(preflight.parse_manifest(cmake_mv, "auto").version, "3.2.1")

            cmake_proj = root / "other_cmake.txt"
            cmake_proj.write_text(
                "cmake_minimum_required(VERSION 3.20)\n"
                "project(\n"
                "  demo\n"
                "  # VERSION 0.0.0\n"
                "  VERSION 4.5.6\n"
                "  LANGUAGES CXX\n"
                ")\n",
                encoding="utf-8",
            )
            self.assertEqual(preflight.parse_manifest(cmake_proj, "cmake-mv").version, "4.5.6")

    # Bugs caught: 0, False positives: 0
    def test_json_and_plain_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg_json = root / "package.json"
            pkg_json.write_text('{"name": "app", "version": "0.9.1"}\n', encoding="utf-8")
            self.assertEqual(preflight.parse_manifest(pkg_json, "auto").resolved_format, "package-json")
            self.assertEqual(preflight.parse_manifest(pkg_json, "auto").version, "0.9.1")

            tauri_json = root / "tauri.conf.json"
            tauri_json.write_text('{"productName": "app", "version": "0.9.1"}\n', encoding="utf-8")
            self.assertEqual(preflight.parse_manifest(tauri_json, "auto").resolved_format, "tauri-conf")
            self.assertEqual(preflight.parse_manifest(tauri_json, "auto").version, "0.9.1")

            plain = root / "VERSION"
            plain.write_text("\n  0.9.1  \nignored\n", encoding="utf-8")
            self.assertEqual(preflight.parse_manifest(plain, "auto").resolved_format, "plain")
            self.assertEqual(preflight.parse_manifest(plain, "plain").version, "0.9.1")


# Bugs caught: 0, False positives: 0
class TestPreflightWorkflow(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_check_sync_multi_file_and_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text('{"version": "1.2.3-rc.1"}\n', encoding="utf-8")
            (root / "tauri.conf.json").write_text('{"version": "1.2.3-rc.1"}\n', encoding="utf-8")
            (root / "Cargo.toml").write_text(
                '[package]\nname = "app"\nversion = "1.2.3-rc.1"\n', encoding="utf-8"
            )
            (root / "PKGBUILD").write_text("pkgver=1.2.3rc1\npkgrel=1\n", encoding="utf-8")

            rc = preflight.main(
                [
                    "--check-sync",
                    "--repo-root",
                    str(root),
                    "--manifest-path",
                    "package.json",
                    "--pkgbuild-path",
                    "PKGBUILD",
                    "--extra-version-files",
                    "tauri-conf:tauri.conf.json\ncargo-package:Cargo.toml\n",
                ]
            )
            self.assertEqual(rc, 0)

            (root / "tauri.conf.json").write_text('{"version": "1.2.4"}\n', encoding="utf-8")
            rc_bad = preflight.main(
                [
                    "--check-sync",
                    "--repo-root",
                    str(root),
                    "--manifest-path",
                    "package.json",
                    "--pkgbuild-path",
                    "PKGBUILD",
                    "--extra-version-files",
                    "tauri-conf:tauri.conf.json\n",
                ]
            )
            self.assertEqual(rc_bad, 1)

    # Bugs caught: 0, False positives: 0
    def test_check_sync_pyproject_pep440_with_pkgbuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for py_ver, pb_ver, expected_rc in (
                ("1.2.3a1", "1.2.3alpha1", 0),
                ("1.2.3b2", "1.2.3beta2", 0),
                ("1.2.3a0", "1.2.3alpha", 0),
                ("1.2.3rc1", "1.2.3rc1", 0),
                ("1.2.3a1", "1.2.3alpha2", 1),
            ):
                with self.subTest(py_ver=py_ver, pb_ver=pb_ver):
                    (root / "pyproject.toml").write_text(
                        f'[project]\nname = "demo"\nversion = "{py_ver}"\n',
                        encoding="utf-8",
                    )
                    (root / "PKGBUILD").write_text(
                        f"pkgver={pb_ver}\npkgrel=1\n",
                        encoding="utf-8",
                    )
                    rc = preflight.main(
                        [
                            "--check-sync",
                            "--repo-root",
                            str(root),
                            "--manifest-path",
                            "pyproject.toml",
                            "--pkgbuild-path",
                            "PKGBUILD",
                        ]
                    )
                    self.assertEqual(rc, expected_rc)

            # Two PKGBUILDs with conflicting Arch spellings must fail even if both map to Python 1.2.3a0.
            (root / "pyproject.toml").write_text(
                '[project]\nname = "demo"\nversion = "1.2.3a0"\n', encoding="utf-8"
            )
            (root / "PKGBUILD").write_text("pkgver=1.2.3alpha\npkgrel=1\n", encoding="utf-8")
            (root / "PKGBUILD.alt").write_text("pkgver=1.2.3alpha0\npkgrel=1\n", encoding="utf-8")
            rc_conflict = preflight.main(
                [
                    "--check-sync",
                    "--repo-root",
                    str(root),
                    "--manifest-path",
                    "pyproject.toml",
                    "--pkgbuild-path",
                    "PKGBUILD",
                    "--extra-version-files",
                    "pkgbuild:PKGBUILD.alt\n",
                ]
            )
            self.assertEqual(rc_conflict, 1)

    # Bugs caught: 0, False positives: 0
    def test_allow_pkgrel_override_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "Cargo.toml").write_text(
                '[package]\nname = "app"\nversion = "1.5.0"\n', encoding="utf-8"
            )
            (root / "PKGBUILD").write_text("pkgver=1.5.0\npkgrel=1\n", encoding="utf-8")

            # Strict mode rejects pkgrel=1 on v1.5.0-2.
            self.assertEqual(
                preflight.main(
                    [
                        "--repo-root",
                        str(root),
                        "--tag",
                        "v1.5.0-2",
                        "--manifest-path",
                        "Cargo.toml",
                        "--pkgbuild-path",
                        "PKGBUILD",
                        "--allow-pkgrel-override",
                        "false",
                    ]
                ),
                1,
            )

            # With allow-pkgrel-override=true, pkgrel=1 is allowed on v1.5.0-2.
            self.assertEqual(
                preflight.main(
                    [
                        "--repo-root",
                        str(root),
                        "--tag",
                        "v1.5.0-2",
                        "--manifest-path",
                        "Cargo.toml",
                        "--pkgbuild-path",
                        "PKGBUILD",
                        "--allow-pkgrel-override",
                        "true",
                    ]
                ),
                0,
            )

            # Wrong pkgrel=3 is still rejected even when allow-pkgrel-override=true.
            (root / "PKGBUILD").write_text("pkgver=1.5.0\npkgrel=3\n", encoding="utf-8")
            self.assertEqual(
                preflight.main(
                    [
                        "--repo-root",
                        str(root),
                        "--tag",
                        "v1.5.0-2",
                        "--manifest-path",
                        "Cargo.toml",
                        "--pkgbuild-path",
                        "PKGBUILD",
                        "--allow-pkgrel-override",
                        "true",
                    ]
                ),
                1,
            )

    # Bugs caught: 0, False positives: 0
    def test_notes_and_github_output_emission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            commit = _init_git_repo(root)
            (root / "VERSION").write_text("2.0.0\n", encoding="utf-8")
            (root / "PKGBUILD").write_text("pkgver=2.0.0\npkgrel=1\n", encoding="utf-8")
            gh_out = root / "github_output.txt"

            # Missing notes fails when require-notes=true.
            self.assertEqual(
                preflight.main(
                    [
                        "--repo-root",
                        str(root),
                        "--tag",
                        "v2.0.0",
                        "--manifest-path",
                        "VERSION",
                        "--pkgbuild-path",
                        "PKGBUILD",
                        "--require-notes",
                        "true",
                    ]
                ),
                1,
            )

            notes_dir = root / "release-notes"
            notes_dir.mkdir()
            (notes_dir / "v2.0.0.md").write_text("## Changes\n- Initial\n", encoding="utf-8")

            rc = preflight.main(
                [
                    "--repo-root",
                    str(root),
                    "--tag",
                    "v2.0.0",
                    "--manifest-path",
                    "VERSION",
                    "--pkgbuild-path",
                    "PKGBUILD",
                    "--require-notes",
                    "true",
                    "--github-output",
                    str(gh_out),
                ]
            )
            self.assertEqual(rc, 0)

            parsed_out = dict(
                line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(
                parsed_out,
                {
                    "tag": "v2.0.0",
                    "commit": commit,
                    "version": "2.0.0",
                    "pkgver": "2.0.0",
                    "pkgrel": "1",
                    "arch-only": "false",
                    "prerelease": "false",
                    "skip-ci": "false",
                    "notes-file": "release-notes/v2.0.0.md",
                },
            )

    # Bugs caught: 0, False positives: 0
    def test_skip_ci_classification_and_force_ci_override(self) -> None:
        # Major releases (vX.0.0) and prereleases run full CI; minor, patch, and Arch rebuilds skip CI.
        for tag, expected_skip in (
            ("v1.0.0", False),
            ("v2.0.0", False),
            ("v0.0.0", False),
            ("v1.0", False),
            ("v2", False),
            ("v1.0.0-rc.1", False),
            ("v0.3.0-rc.1", False),
            ("v1.2.3-beta2", False),
            ("v0.2.0-alpha", False),
            ("v0.1.0", True),
            ("v0.14.1", True),
            ("v1.2.0", True),
            ("v1.0.1", True),
            ("v1.2.3", True),
            ("v0.4.8.2", True),
            ("v1.0.0-2", True),
            ("v0.14.1-2", True),
        ):
            with self.subTest(tag=tag):
                self.assertEqual(preflight.parse_tag(tag).skip_ci, expected_skip)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            (root / "VERSION").write_text("0.14.1\n", encoding="utf-8")
            (root / "PKGBUILD").write_text("pkgver=0.14.1\npkgrel=1\n", encoding="utf-8")

            gh_out = root / "gh_output_default.txt"
            rc = preflight.main(
                [
                    "--repo-root",
                    str(root),
                    "--tag",
                    "v0.14.1",
                    "--manifest-path",
                    "VERSION",
                    "--pkgbuild-path",
                    "PKGBUILD",
                    "--github-output",
                    str(gh_out),
                ]
            )
            self.assertEqual(rc, 0)
            parsed = dict(
                line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(parsed["skip-ci"], "true")

            gh_out_forced = root / "gh_output_forced.txt"
            with patch.dict(
                os.environ,
                {
                    "INPUT_TAG": "v0.14.1-2",
                    "INPUT_MANIFEST_PATH": "VERSION",
                    "INPUT_PKGBUILD_PATH": "PKGBUILD",
                    "INPUT_ALLOW_PKGREL_OVERRIDE": "true",
                    "INPUT_FORCE_CI": "true",
                    "GITHUB_OUTPUT": str(gh_out_forced),
                },
                clear=True,
            ):
                rc = preflight.main(["--repo-root", str(root)])
                self.assertEqual(rc, 0)
            parsed_forced = dict(
                line.split("=", 1)
                for line in gh_out_forced.read_text(encoding="utf-8").splitlines()
            )
            self.assertEqual(parsed_forced["arch-only"], "true")
            self.assertEqual(parsed_forced["skip-ci"], "false")

            with patch.dict(
                os.environ,
                {
                    "INPUT_TAG": "v0.14.1",
                    "INPUT_MANIFEST_PATH": "VERSION",
                    "INPUT_FORCE_CI": "maybe",
                },
                clear=True,
            ):
                self.assertEqual(preflight.main(["--repo-root", str(root)]), 1)

    # Bugs caught: 0, False positives: 0
    def test_env_check_sync_outputs_version_and_pkgver_and_rejects_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "VERSION").write_text("0.8.0-rc.1\n", encoding="utf-8")
            (root / "PKGBUILD").write_text("pkgver=0.8.0rc1\npkgrel=1\n", encoding="utf-8")
            gh_out = root / "gh_output.txt"

            env = {
                "INPUT_CHECK_SYNC": "true",
                "INPUT_MANIFEST_PATH": "VERSION",
                "INPUT_MANIFEST_FORMAT": "plain",
                "INPUT_PKGBUILD_PATH": "PKGBUILD",
                "GITHUB_OUTPUT": str(gh_out),
            }
            with patch.dict(os.environ, env, clear=True):
                rc = preflight.main(["--repo-root", str(root)])
                self.assertEqual(rc, 0)
                parsed_out = dict(
                    line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
                )
                self.assertEqual(parsed_out, {"version": "0.8.0-rc.1", "pkgver": "0.8.0rc1"})

                os.environ["INPUT_TAG"] = "v0.8.0-rc.1"
                self.assertEqual(preflight.main(["--repo-root", str(root)]), 1)

            # PEP 440 short pyproject + concrete PKGBUILD preserves the validated PKGBUILD pkgver.
            (root / "pyproject.toml").write_text('[project]\nversion = "1.2.3a1"\n', encoding="utf-8")
            (root / "PKGBUILD").write_text("pkgver=1.2.3alpha1\npkgrel=1\n", encoding="utf-8")
            gh_out2 = root / "gh_output2.txt"
            with patch.dict(
                os.environ,
                {
                    "INPUT_CHECK_SYNC": "true",
                    "INPUT_MANIFEST_PATH": "pyproject.toml",
                    "INPUT_PKGBUILD_PATH": "PKGBUILD",
                    "GITHUB_OUTPUT": str(gh_out2),
                },
                clear=True,
            ):
                self.assertEqual(preflight.main(["--repo-root", str(root)]), 0)
                parsed2 = dict(
                    line.split("=", 1) for line in gh_out2.read_text(encoding="utf-8").splitlines()
                )
                self.assertEqual(parsed2, {"version": "1.2.3a1", "pkgver": "1.2.3alpha1"})

            # Non-Arch version string still passes sync check, emitting empty pkgver.
            (root / "DEVVER").write_text("1.2.3-dev.4\n", encoding="utf-8")
            gh_out3 = root / "gh_output3.txt"
            with patch.dict(
                os.environ,
                {
                    "INPUT_CHECK_SYNC": "true",
                    "INPUT_MANIFEST_PATH": "DEVVER",
                    "INPUT_MANIFEST_FORMAT": "plain",
                    "GITHUB_OUTPUT": str(gh_out3),
                },
                clear=True,
            ):
                self.assertEqual(preflight.main(["--repo-root", str(root)]), 0)
                parsed3 = dict(
                    line.split("=", 1) for line in gh_out3.read_text(encoding="utf-8").splitlines()
                )
                self.assertEqual(parsed3, {"version": "1.2.3-dev.4", "pkgver": ""})

    # Bugs caught: 0, False positives: 0
    def test_relative_symlink_input_escaping_repo_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "secret.txt"
            outside.write_text("9.9.9\n", encoding="utf-8")
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "VERSION").symlink_to(outside)

            with patch.dict(
                os.environ,
                {
                    "INPUT_CHECK_SYNC": "true",
                    "INPUT_MANIFEST_PATH": "VERSION",
                    "INPUT_MANIFEST_FORMAT": "plain",
                },
                clear=True,
            ):
                self.assertEqual(preflight.main(["--repo-root", str(root)]), 1)


# Bugs caught: 0, False positives: 0
class TestPriorCIGate(unittest.TestCase):
    COMMIT = "a" * 40
    PR_HEAD = "b" * 40
    REPO = "brpjerry/demo"

    def _make_runner(self, responses: dict[str, object]):
        calls: list[list[str]] = []

        def runner(args: list[str]) -> str:
            calls.append(args)
            endpoint = args[1]
            for prefix, payload in responses.items():
                if endpoint.startswith(prefix):
                    import json

                    return json.dumps(payload)
            raise AssertionError(f"Unexpected gh api call: {args}")

        return runner, calls

    # Bugs caught: 0, False positives: 0
    def test_direct_commit_pass_and_ignores_workflow_call(self) -> None:
        # A completed workflow_call run (e.g. prior skip-ci release) must NOT count as full CI.
        runner_wc, _ = self._make_runner(
            {
                f"repos/{self.REPO}/actions/workflows/ci.yml/runs?head_sha={self.COMMIT}": [
                    {
                        "workflow_runs": [
                            {
                                "id": 10,
                                "run_number": 5,
                                "path": ".github/workflows/ci.yml",
                                "head_sha": self.COMMIT,
                                "event": "workflow_call",
                                "status": "completed",
                                "conclusion": "success",
                            }
                        ]
                    }
                ],
                f"repos/{self.REPO}/commits/{self.COMMIT}/pulls": [[]],
            }
        )
        with self.assertRaises(preflight.PreflightError):
            preflight.verify_ci_passed(self.REPO, self.COMMIT, gh_runner=runner_wc)

        # A completed push run directly on the commit passes without querying pulls.
        runner_ok, calls = self._make_runner(
            {
                f"repos/{self.REPO}/actions/workflows/ci.yml/runs?head_sha={self.COMMIT}": [
                    {
                        "workflow_runs": [
                            {
                                "id": 11,
                                "run_number": 6,
                                "path": ".github/workflows/ci.yml",
                                "head_sha": self.COMMIT,
                                "event": "push",
                                "status": "completed",
                                "conclusion": "success",
                            }
                        ]
                    }
                ]
            }
        )
        msg = preflight.verify_ci_passed(self.REPO, self.COMMIT, gh_runner=runner_ok)
        self.assertIn("passed on commit", msg)
        self.assertEqual(len(calls), 1)

    # Bugs caught: 0, False positives: 0
    def test_direct_commit_failure_does_not_fallback_to_merged_pr(self) -> None:
        runner, calls = self._make_runner(
            {
                f"repos/{self.REPO}/actions/workflows/ci.yml/runs?head_sha={self.COMMIT}": [
                    {
                        "workflow_runs": [
                            {
                                "id": 20,
                                "run_number": 7,
                                "path": ".github/workflows/ci.yml",
                                "head_sha": self.COMMIT,
                                "event": "push",
                                "status": "completed",
                                "conclusion": "failure",
                            }
                        ]
                    }
                ]
            }
        )
        with self.assertRaisesRegex(preflight.PreflightError, "failed on commit"):
            preflight.verify_ci_passed(self.REPO, self.COMMIT, gh_runner=runner)
        self.assertEqual(len(calls), 1)

    # Bugs caught: 0, False positives: 0
    def test_in_progress_main_ci_falls_back_to_passed_merged_pr(self) -> None:
        runner, _ = self._make_runner(
            {
                f"repos/{self.REPO}/actions/workflows/ci.yml/runs?head_sha={self.COMMIT}": [
                    {
                        "workflow_runs": [
                            {
                                "id": 30,
                                "run_number": 8,
                                "path": ".github/workflows/ci.yml",
                                "head_sha": self.COMMIT,
                                "event": "push",
                                "status": "in_progress",
                                "conclusion": None,
                            }
                        ]
                    }
                ],
                f"repos/{self.REPO}/commits/{self.COMMIT}/pulls": [
                    [
                        {
                            "number": 42,
                            "merged_at": "2026-12-06T20:00:00Z",
                            "merge_commit_sha": self.COMMIT,
                            "base": {"repo": {"full_name": "BRPJERRY/demo"}},
                            "head": {"sha": self.PR_HEAD},
                        }
                    ]
                ],
                f"repos/{self.REPO}/actions/runs?head_sha={self.PR_HEAD}": [
                    {
                        "workflow_runs": [
                            {
                                "id": 28,
                                "run_number": 6,
                                "path": ".github/workflows/ci.yml",
                                "head_sha": self.PR_HEAD,
                                "event": "pull_request",
                                "status": "completed",
                                "conclusion": "failure",
                            },
                            {
                                "id": 29,
                                "run_number": 7,
                                "path": ".github/workflows/ci.yml",
                                "head_sha": self.PR_HEAD,
                                "event": "pull_request",
                                "status": "completed",
                                "conclusion": "success",
                            },
                            {
                                "id": 31,
                                "run_number": 4,
                                "path": ".github/workflows/desktop.yml",
                                "head_sha": self.PR_HEAD,
                                "event": "pull_request",
                                "status": "completed",
                                "conclusion": "success",
                            },
                        ]
                    }
                ],
            }
        )
        msg = preflight.verify_ci_passed(self.REPO, self.COMMIT, gh_runner=runner)
        self.assertIn("PR #42", msg)

    # Bugs caught: 0, False positives: 0
    def test_merged_pr_rejects_failed_secondary_workflow_and_unmerged_pr(self) -> None:
        # Secondary PR workflow (e.g. desktop.yml) failed -> must block release.
        runner_bad_secondary, _ = self._make_runner(
            {
                f"repos/{self.REPO}/actions/workflows/ci.yml/runs?head_sha={self.COMMIT}": [
                    {"workflow_runs": []}
                ],
                f"repos/{self.REPO}/commits/{self.COMMIT}/pulls": [
                    [
                        {
                            "number": 43,
                            "merged_at": "2026-12-06T20:00:00Z",
                            "merge_commit_sha": self.COMMIT,
                            "base": {"repo": {"full_name": self.REPO}},
                            "head": {"sha": self.PR_HEAD},
                        }
                    ]
                ],
                f"repos/{self.REPO}/actions/runs?head_sha={self.PR_HEAD}": [
                    {
                        "workflow_runs": [
                            {
                                "id": 40,
                                "run_number": 1,
                                "path": ".github/workflows/ci.yml",
                                "head_sha": self.PR_HEAD,
                                "event": "pull_request",
                                "status": "completed",
                                "conclusion": "success",
                            },
                            {
                                "id": 41,
                                "run_number": 1,
                                "path": ".github/workflows/desktop.yml",
                                "head_sha": self.PR_HEAD,
                                "event": "pull_request",
                                "status": "completed",
                                "conclusion": "failure",
                            },
                        ]
                    }
                ],
            }
        )
        with self.assertRaisesRegex(preflight.PreflightError, "desktop.yml"):
            preflight.verify_ci_passed(self.REPO, self.COMMIT, gh_runner=runner_bad_secondary)

        # Unmerged PR or mismatched merge_commit_sha -> ignored and rejected.
        runner_unmerged, _ = self._make_runner(
            {
                f"repos/{self.REPO}/actions/workflows/ci.yml/runs?head_sha={self.COMMIT}": [
                    {"workflow_runs": []}
                ],
                f"repos/{self.REPO}/commits/{self.COMMIT}/pulls": [
                    [
                        {
                            "number": 44,
                            "merged_at": None,
                            "merge_commit_sha": self.COMMIT,
                            "base": {"repo": {"full_name": self.REPO}},
                            "head": {"sha": self.PR_HEAD},
                        },
                        {
                            "number": 45,
                            "merged_at": "2026-12-06T20:00:00Z",
                            "merge_commit_sha": "c" * 40,
                            "base": {"repo": {"full_name": self.REPO}},
                            "head": {"sha": self.PR_HEAD},
                        },
                    ]
                ],
            }
        )
        with self.assertRaisesRegex(preflight.PreflightError, "no merged PR"):
            preflight.verify_ci_passed(self.REPO, self.COMMIT, gh_runner=runner_unmerged)

    # Bugs caught: 0, False positives: 0
    def test_require_ci_passed_auto_mode_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            commit = _init_git_repo(root)
            (root / "VERSION").write_text("0.14.1\n", encoding="utf-8")

            # auto + force-ci=true -> skip_ci=False -> does NOT call gh at all.
            def fail_if_called(args: list[str]) -> str:
                raise AssertionError(f"Should not call gh when skip_ci is False: {args}")

            parser = preflight.build_arg_parser()
            args_forced = parser.parse_args(
                [
                    "--repo-root",
                    str(root),
                    "--tag",
                    "v0.14.1",
                    "--manifest-path",
                    "VERSION",
                    "--force-ci",
                    "true",
                    "--require-ci-passed",
                    "auto",
                    "--repo",
                    self.REPO,
                ]
            )
            out = preflight.run_preflight(args_forced, gh_runner=fail_if_called)
            self.assertEqual(out["skip-ci"], "false")

            # auto + minor tag without force-ci -> skip_ci=True -> enforces CI gate.
            runner_ok, calls = self._make_runner(
                {
                    f"repos/{self.REPO}/actions/workflows/ci.yml/runs?head_sha={commit}": [
                        {
                            "workflow_runs": [
                                {
                                    "id": 99,
                                    "run_number": 1,
                                    "path": ".github/workflows/ci.yml",
                                    "head_sha": commit,
                                    "event": "push",
                                    "status": "completed",
                                    "conclusion": "success",
                                }
                            ]
                        }
                    ]
                }
            )
            args_auto = parser.parse_args(
                [
                    "--repo-root",
                    str(root),
                    "--tag",
                    "v0.14.1",
                    "--manifest-path",
                    "VERSION",
                    "--require-ci-passed",
                    "auto",
                    "--repo",
                    self.REPO,
                ]
            )
            out2 = preflight.run_preflight(args_auto, gh_runner=runner_ok)
            self.assertEqual(out2["skip-ci"], "true")
            self.assertEqual(len(calls), 1)

            # Invalid require-ci-passed value rejected.
            args_bad = parser.parse_args(
                [
                    "--repo-root",
                    str(root),
                    "--tag",
                    "v0.14.1",
                    "--manifest-path",
                    "VERSION",
                    "--require-ci-passed",
                    "sometimes",
                ]
            )
            with self.assertRaises(preflight.PreflightError):
                preflight.run_preflight(args_bad, gh_runner=fail_if_called)


if __name__ == "__main__":
    unittest.main()
