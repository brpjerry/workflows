"""Unit tests for scripts/arch_build.sh and namcap filtering in container_check.sh."""

from __future__ import annotations

import hashlib
import os
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ARCH_BUILD_SH = REPO_ROOT / "scripts" / "arch_build.sh"
ARCH_CHECK_SH = REPO_ROOT / "scripts" / "arch_check.sh"
CONTAINER_CHECK_SH = REPO_ROOT / "scripts" / "container_check.sh"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _create_fixture_git_repo(repo_dir: Path, pkgbuild_content: str) -> str:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)

    pkg_dir = repo_dir / "packaging" / "arch"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "PKGBUILD").write_text(pkgbuild_content, encoding="utf-8")
    (pkg_dir / "demo.service").write_text("[Unit]\nDescription=Demo\n", encoding="utf-8")
    (pkg_dir / "demo.install").write_text("post_install() { :; }\n", encoding="utf-8")
    (pkg_dir / "check.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    (pkg_dir / "prepare.py").write_text("print('skip me')\n", encoding="utf-8")
    (pkg_dir / "namcap-ignore.txt").write_text("# ignore\n", encoding="utf-8")
    (repo_dir / "app.txt").write_text("hello world\n", encoding="utf-8")

    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=repo_dir, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _run_arch_build(
    repo_dir: Path,
    staging_dir: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    # Clear inherited inputs that might leak from caller env.
    for key in (
        "PKGBUILD_DIR",
        "OUTPUT_DIR",
        "SOURCE_MODE",
        "ARCHIVE_NAME",
        "ARCHIVE_PREFIX",
        "PREPARE_CMD",
        "PKGVER",
        "PKGREL",
        "RELEASE_TAG",
        "AUR_DEPENDS",
        "MAKEPKG_ENV",
        "EXPORT_PATHS",
        "FREE_DISK_SPACE",
        "IMAGE",
        "ALLOW_DEBUG",
    ):
        env.pop(key, None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [
            "bash",
            str(ARCH_BUILD_SH),
            "--snapshot-only",
            "--repo-root",
            str(repo_dir),
            "--staging-dir",
            str(staging_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


# Bugs caught: 0, False positives: 0
class TestArchBuildSnapshot(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_snapshot_only_is_deterministic_and_stages_sidecars(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            commit = _create_fixture_git_repo(repo, pkgbuild)

            stage_a = root / "stage_a"
            stage_b = root / "stage_b"

            res_a = _run_arch_build(repo, stage_a)
            self.assertEqual(res_a.returncode, 0, msg=res_a.stderr)
            time.sleep(1.1)
            res_b = _run_arch_build(repo, stage_b)
            self.assertEqual(res_b.returncode, 0, msg=res_b.stderr)

            tar_a = stage_a / "source.tar"
            tar_b = stage_b / "source.tar"
            sha_a = _sha256(tar_a)
            sha_b = _sha256(tar_b)
            self.assertEqual(sha_a, sha_b, "staged source.tar must be byte-for-byte deterministic")

            # Verify .source-revision inside archive.
            with tarfile.open(tar_a, "r") as tf:
                rev_member = tf.extractfile("source/.source-revision")
                self.assertIsNotNone(rev_member)
                assert rev_member is not None
                self.assertEqual(rev_member.read().decode("utf-8").strip(), commit)

            # Verify SHA256 replaced SKIP in PKGBUILD.
            staged_pb = (stage_a / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn(f"sha256sums=('{sha_a}')", staged_pb)
            self.assertNotIn("'SKIP'", staged_pb)

            # Verify non-script sidecars staged and helper scripts excluded.
            self.assertTrue((stage_a / "demo.service").is_file())
            self.assertTrue((stage_a / "demo.install").is_file())
            self.assertFalse((stage_a / "check.sh").exists())
            self.assertFalse((stage_a / "prepare.py").exists())
            self.assertFalse((stage_a / "namcap-ignore.txt").exists())

    # Bugs caught: 0, False positives: 0
    def test_snapshot_only_gzip_archive_is_deterministic(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('demo-1.0.0.tar.gz')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)

            stage_a = root / "stage_a"
            stage_b = root / "stage_b"
            extra = {"ARCHIVE_NAME": "demo-1.0.0.tar.gz", "ARCHIVE_PREFIX": "demo-1.0.0"}

            res_a = _run_arch_build(repo, stage_a, extra)
            self.assertEqual(res_a.returncode, 0, msg=res_a.stderr)
            time.sleep(1.1)
            res_b = _run_arch_build(repo, stage_b, extra)
            self.assertEqual(res_b.returncode, 0, msg=res_b.stderr)

            self.assertEqual(
                _sha256(stage_a / "demo-1.0.0.tar.gz"),
                _sha256(stage_b / "demo-1.0.0.tar.gz"),
                "gzip -n archive must be deterministic across timestamps",
            )

    # Bugs caught: 0, False positives: 0
    def test_dirty_tree_refusal_for_modified_and_untracked_files(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)

            # Untracked file must be refused.
            (repo / "untracked.tmp").write_text("oops\n", encoding="utf-8")
            res_untracked = _run_arch_build(repo, root / "stage_untracked")
            self.assertNotEqual(res_untracked.returncode, 0)
            self.assertIn("dirty", res_untracked.stderr)

            (repo / "untracked.tmp").unlink()

            # Modified tracked file must be refused.
            (repo / "app.txt").write_text("modified\n", encoding="utf-8")
            res_modified = _run_arch_build(repo, root / "stage_modified")
            self.assertNotEqual(res_modified.returncode, 0)
            self.assertIn("dirty", res_modified.stderr)

            # Reset modification, disable showUntrackedFiles in git config, verify untracked still refused.
            subprocess.run(["git", "checkout", "--", "app.txt"], cwd=repo, check=True)
            subprocess.run(["git", "config", "status.showUntrackedFiles", "no"], cwd=repo, check=True)
            (repo / "sneaky.tmp").write_text("sneaky\n", encoding="utf-8")
            res_cfg = _run_arch_build(repo, root / "stage_cfg")
            self.assertNotEqual(res_cfg.returncode, 0)
            self.assertIn("dirty", res_cfg.stderr)

    # Bugs caught: 0, False positives: 0
    def test_ignored_pkg_and_sidecar_symlink_not_staged(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "outside-secret.conf"
            secret.write_text("TOP_SECRET=1\n", encoding="utf-8")

            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)
            (repo / ".gitignore").write_text("*.pkg.tar.zst\n", encoding="utf-8")
            os.symlink(secret, repo / "packaging" / "arch" / "leak.conf")
            subprocess.run(["git", "add", ".gitignore", "packaging/arch/leak.conf"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add gitignore and symlink"], cwd=repo, check=True)

            # Place a gitignored stale package right beside PKGBUILD.
            (repo / "packaging" / "arch" / "stale-0.9-1-x86_64.pkg.tar.zst").write_bytes(b"stale")

            stage = root / "stage"
            res = _run_arch_build(repo, stage)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertFalse((stage / "stale-0.9-1-x86_64.pkg.tar.zst").exists())
            self.assertFalse((stage / "leak.conf").exists())
            self.assertTrue((stage / "demo.service").is_file())

    # Bugs caught: 0, False positives: 0
    def test_prepare_mode_source_revision_symlink_does_not_overwrite_sentinel(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentinel = root / "sentinel.txt"
            sentinel.write_text("DO_NOT_OVERWRITE\n", encoding="utf-8")

            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)
            os.symlink(sentinel, repo / ".source-revision")
            subprocess.run(["git", "add", ".source-revision"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "symlink revision marker"], cwd=repo, check=True)
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
            ).stdout.strip()

            stage = root / "stage"
            res = _run_arch_build(
                repo,
                stage,
                {"SOURCE_MODE": "prepare", "PREPARE_CMD": "true"},
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "DO_NOT_OVERWRITE\n")
            staged_rev = stage / "repo" / ".source-revision"
            self.assertFalse(staged_rev.is_symlink())
            self.assertEqual(staged_rev.read_text(encoding="utf-8").strip(), commit)

    # Bugs caught: 0, False positives: 0
    def test_non_empty_staging_dir_and_output_dir_refused(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)

            # Non-empty --staging-dir must be refused without deleting existing files.
            stage = root / "existing_stage"
            (stage / "repo").mkdir(parents=True)
            keep = stage / "repo" / "important.txt"
            keep.write_text("keep\n", encoding="utf-8")

            res_stage = _run_arch_build(repo, stage, {"SOURCE_MODE": "git-local"})
            self.assertNotEqual(res_stage.returncode, 0)
            self.assertIn("must be empty", res_stage.stderr)
            self.assertEqual(keep.read_text(encoding="utf-8"), "keep\n")

            # Non-empty OUTPUT_DIR (including via symlink) must be refused before launching a container.
            out_dir = root / "dist"
            out_dir.mkdir()
            (out_dir / "old-0.1-1-any.pkg.tar.zst").write_bytes(b"old")
            env = {
                "PATH": os.environ["PATH"],
                "CONTAINER_ENGINE": "false",
                "OUTPUT_DIR": str(out_dir),
                "PKGBUILD_DIR": "packaging/arch",
            }
            res_out = subprocess.run(
                ["bash", str(ARCH_BUILD_SH), "--repo-root", str(repo)],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_out.returncode, 0)
            self.assertIn("empty output directory", res_out.stderr)

            out_link = root / "dist-link"
            os.symlink(out_dir, out_link)
            env_link = {
                "PATH": os.environ["PATH"],
                "CONTAINER_ENGINE": "false",
                "OUTPUT_DIR": str(out_link),
                "PKGBUILD_DIR": "packaging/arch",
            }
            res_out_link = subprocess.run(
                ["bash", str(ARCH_BUILD_SH), "--repo-root", str(repo)],
                env=env_link,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_out_link.returncode, 0)
            self.assertIn("empty output directory", res_out_link.stderr)

            stage_link = root / "stage-link"
            os.symlink(stage, stage_link)
            res_stage_link = _run_arch_build(repo, stage_link)
            self.assertNotEqual(res_stage_link.returncode, 0)
            self.assertIn("must be empty", res_stage_link.stderr)

    # Bugs caught: 0, False positives: 0
    def test_submodule_worktree_pkgbuild_dir_refused(self) -> None:
        pkgbuild = (
            "pkgname=enclosing\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)
            # Also commit a top-level PKGBUILD in the enclosing repo.
            (repo / "PKGBUILD").write_text(pkgbuild, encoding="utf-8")
            subprocess.run(["git", "add", "PKGBUILD"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add root pkgbuild"], cwd=repo, check=True)

            # Create a separate nested git worktree inside the enclosing repo.
            sub_origin = root / "sub-origin"
            sub_origin.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=sub_origin, check=True)
            subprocess.run(["git", "config", "user.name", "Test User"], cwd=sub_origin, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=sub_origin, check=True)
            (sub_origin / "PKGBUILD").write_text(pkgbuild.replace("enclosing", "sub"), encoding="utf-8")
            subprocess.run(["git", "add", "PKGBUILD"], cwd=sub_origin, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "sub pkgbuild"], cwd=sub_origin, check=True)

            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "submod"],
                cwd=repo,
                check=True,
            )
            subprocess.run(["git", "commit", "-q", "-m", "add submodule"], cwd=repo, check=True)

            res = _run_arch_build(repo, root / "stage_sub", {"PKGBUILD_DIR": "submod"})
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("different Git worktree", res.stderr)

    # Bugs caught: 0, False positives: 0
    def test_sha256sums_inline_comment_and_mixed_quoting(self) -> None:
        mixed_pb = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar' 'a' 'b')\n"
            "sha256sums=( # 'SKIP' inside inline comment\n"
            '  "SKIP" \'SKIP\' SKIP\n'
            ")\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, mixed_pb)

            stage = root / "stage"
            res = _run_arch_build(repo, stage)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            sha = _sha256(stage / "source.tar")
            staged_pb = (stage / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("# 'SKIP' inside inline comment", staged_pb)
            self.assertIn(f"  '{sha}' 'SKIP' SKIP\n", staged_pb)

        bare_first_pb = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar' 'a')\n"
            "sha256sums=(SKIP 'SKIP') # 'SKIP'\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, bare_first_pb)

            stage = root / "stage"
            res = _run_arch_build(repo, stage)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            sha = _sha256(stage / "source.tar")
            staged_pb = (stage / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn(f"sha256sums=('{sha}' 'SKIP') # 'SKIP'\n", staged_pb)

        indexed_pb = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar' 'a')\n"
            "sha256sums=([0]='SKIP' 'SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, indexed_pb)

            stage = root / "stage"
            res = _run_arch_build(repo, stage)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            sha = _sha256(stage / "source.tar")
            staged_pb = (stage / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn(f"sha256sums=([0]='{sha}' 'SKIP')\n", staged_pb)

    # Bugs caught: 0, False positives: 0
    def test_arch_check_rejects_relative_symlink_escaping_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.sh"
            outside.write_text("echo leak\n", encoding="utf-8")

            ws = root / "workspace"
            (ws / "dist").mkdir(parents=True)
            (ws / "packaging" / "arch").mkdir(parents=True)
            os.symlink(outside, ws / "packaging" / "arch" / "check.sh")

            env = {
                "PATH": os.environ["PATH"],
                "CONTAINER_ENGINE": "false",
                "PACKAGES_DIR": "dist",
                "CHECK_SCRIPT": "packaging/arch/check.sh",
            }
            res = subprocess.run(
                ["bash", str(ARCH_CHECK_SH)],
                cwd=ws,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("leaves the workspace", res.stderr)

    # Bugs caught: 0, False positives: 0
    def test_sha256sums_first_skip_replacement_and_missing_skip_failure(self) -> None:
        multiline_pb = (
            "pkgname=demo\n"
            "pkgver=@VERSION@\n"
            "pkgrel=1\n"
            "source=('source.tar' 'demo.service')\n"
            "sha256sums=(\n"
            "  # SKIP comment must not be replaced\n"
            "  'SKIP'\n"
            "  'SKIP'\n"
            ")\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, multiline_pb)

            stage = root / "stage"
            res = _run_arch_build(repo, stage, {"PKGVER": "2.3.4", "PKGREL": "2"})
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            sha = _sha256(stage / "source.tar")
            staged_pb = (stage / "PKGBUILD").read_text(encoding="utf-8")
            self.assertIn("pkgver=2.3.4\n", staged_pb)
            self.assertIn("pkgrel=2\n", staged_pb)
            self.assertIn("# SKIP comment must not be replaced", staged_pb)
            self.assertIn(f"  '{sha}'\n", staged_pb)
            # Second SKIP entry must remain untouched.
            self.assertIn("  'SKIP'\n", staged_pb)

        no_skip_pb = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('0000000000000000000000000000000000000000000000000000000000000000')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, no_skip_pb)

            res_fail = _run_arch_build(repo, root / "stage_fail")
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("SKIP", res_fail.stderr)

    # Bugs caught: 0, False positives: 0
    def test_git_local_snapshot_strips_origin_remote_and_credentials(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            'source=("${_source}#${_ref}")\n'
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)
            # Inject a fake credential header in source repo .git/config to verify stripping.
            subprocess.run(
                [
                    "git",
                    "config",
                    "http.https://github.com/.extraheader",
                    "AUTHORIZATION: basic SUPERSECRET",
                ],
                cwd=repo,
                check=True,
            )

            stage = root / "stage"
            res = _run_arch_build(repo, stage, {"SOURCE_MODE": "git-local"})
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            cloned_config = (stage / "repo" / ".git" / "config").read_text(encoding="utf-8")
            self.assertNotIn("SUPERSECRET", cloned_config)
            self.assertNotIn('[remote "origin"]', cloned_config)
            # git-local mode keeps sha256sums=('SKIP').
            self.assertIn("sha256sums=('SKIP')", (stage / "PKGBUILD").read_text(encoding="utf-8"))

    # Bugs caught: 0, False positives: 0
    def test_nocheck_boolean_validation(self) -> None:
        pkgbuild = (
            "pkgname=demo\n"
            "pkgver=1.0.0\n"
            "pkgrel=1\n"
            "source=('source.tar')\n"
            "sha256sums=('SKIP')\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            _create_fixture_git_repo(repo, pkgbuild)

            ok = _run_arch_build(repo, root / "stage-true", {"NOCHECK": "true"})
            self.assertEqual(ok.returncode, 0, msg=ok.stderr)

            bad = _run_arch_build(repo, root / "stage-bad", {"NOCHECK": "maybe"})
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("NOCHECK must be 'true' or 'false'", bad.stderr)


# Bugs caught: 0, False positives: 0
class TestNamcapIgnoreFilter(unittest.TestCase):
    def _run_filter(self, namcap_output: str, ignore_file: Path | None) -> subprocess.CompletedProcess[str]:
        cmd = ["bash", str(CONTAINER_CHECK_SH), "--filter-namcap"]
        if ignore_file is not None:
            cmd.append(str(ignore_file))
        return subprocess.run(cmd, input=namcap_output, capture_output=True, text=True, check=False)

    # Bugs caught: 0, False positives: 0
    def test_warnings_only_passes(self) -> None:
        out = "hello-pkg W: Description should not contain the package name.\n"
        res = self._run_filter(out, None)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    # Bugs caught: 0, False positives: 0
    def test_unignored_error_fails(self) -> None:
        out = (
            "hello-pkg W: Minor warning\n"
            "hello-pkg E: Dependency python detected and not included\n"
        )
        res = self._run_filter(out, None)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Dependency python detected", res.stderr)

    # Bugs caught: 0, False positives: 0
    def test_ignore_file_filters_matching_errors_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ignore_file = Path(tmp) / "namcap-ignore.txt"
            ignore_file.write_text(
                "\n# Ignore known bundled ELF error\n"
                "^demo E: ELF file .* outside of a valid path\\.\n",
                encoding="utf-8",
            )

            ignored_only = (
                "demo W: Some warning\n"
                "demo E: ELF file ('opt/demo/libfoo.so') outside of a valid path.\n"
            )
            res_ok = self._run_filter(ignored_only, ignore_file)
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)

            mixed = (
                "demo E: ELF file ('opt/demo/libfoo.so') outside of a valid path.\n"
                "demo E: Missing custom license directory\n"
            )
            res_fail = self._run_filter(mixed, ignore_file)
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("Missing custom license directory", res_fail.stderr)

    # Bugs caught: 0, False positives: 0
    def test_ignore_file_without_trailing_newline_and_tool_error_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # No trailing newline on the final pattern.
            ignore_file = Path(tmp) / "namcap-ignore.txt"
            ignore_file.write_text("^demo E: Ignored without newline$", encoding="utf-8")

            res_ok = self._run_filter("demo E: Ignored without newline", ignore_file)
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)

            # namcap.py prints "Error: ..." and exits 0 on invalid/corrupt files; must still fail.
            res_err = self._run_filter("Error: /packages/bad.pkg.tar not package or PKGBUILD\n", ignore_file)
            self.assertNotEqual(res_err.returncode, 0)
            self.assertIn("not package or PKGBUILD", res_err.stderr)

    # Bugs caught: 0, False positives: 0
    def test_source_revision_validation_crlf_and_nul_rejection(self) -> None:
        sha = "a" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, raw, expect_ok in (
                ("lf", (sha + "\n").encode("ascii"), True),
                ("crlf", (sha + "\r\n").encode("ascii"), True),
                ("bare", sha.encode("ascii"), True),
                ("nul_split", ("a" * 20 + "\x00" + "a" * 20 + "\n").encode("ascii"), False),
                ("double_lf", (sha + "\n\n").encode("ascii"), False),
                ("bare_cr", (sha + "\r").encode("ascii"), False),
                ("space_split", ("a" * 20 + " " + "a" * 20 + "\n").encode("ascii"), False),
            ):
                with self.subTest(case=name):
                    rev = root / f"rev_{name}"
                    rev.write_bytes(raw)
                    res = subprocess.run(
                        ["bash", str(CONTAINER_CHECK_SH), "--check-source-revision", str(rev)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if expect_ok:
                        self.assertEqual(res.returncode, 0, msg=res.stderr)
                    else:
                        self.assertNotEqual(res.returncode, 0)


if __name__ == "__main__":
    unittest.main()
