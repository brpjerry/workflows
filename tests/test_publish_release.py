"""Unit tests for scripts/publish_release.py using a mocked gh runner."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import publish_release as pr  # noqa: E402

SAMPLE_COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40


class FakeGitHub:
    """In-memory mock of GitHub release & git ref APIs invoked via `gh`."""

    def __init__(
        self,
        *,
        repo: str = "brpjerry/demo",
        tag_ref: dict[str, Any] | None = None,
        tag_objects: dict[str, dict[str, Any]] | None = None,
        releases: list[dict[str, Any]] | None = None,
        corrupt_asset_name: str | None = None,
        drop_asset_name: str | None = None,
        extra_remote_asset: dict[str, Any] | None = None,
        create_visibility_delay: int = 0,
    ) -> None:
        self.repo = repo
        self.tag_ref = tag_ref or {"object": {"type": "commit", "sha": SAMPLE_COMMIT}}
        self.tag_objects = tag_objects or {}
        self.releases: list[dict[str, Any]] = list(releases or [])
        self.corrupt_asset_name = corrupt_asset_name
        self.drop_asset_name = drop_asset_name
        self.extra_remote_asset = extra_remote_asset
        self.create_visibility_delay = create_visibility_delay
        self._pending_delay = 0
        self._next_id = 100
        self.calls: list[list[str]] = []
        self.uploaded_contents: dict[str, bytes] = {}

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))

        if args[0] == "api":
            endpoint = args[1]
            if endpoint.startswith(f"repos/{self.repo}/git/ref/tags/"):
                return json.dumps(self.tag_ref)
            if endpoint.startswith(f"repos/{self.repo}/git/tags/"):
                sha = endpoint.rsplit("/", 1)[-1]
                return json.dumps(self.tag_objects[sha])
            if endpoint == f"repos/{self.repo}/releases":
                if self._pending_delay > 0:
                    self._pending_delay -= 1
                    visible = [r for r in self.releases if not r.get("_delayed")]
                else:
                    visible = self.releases
                return json.dumps([visible])
            if endpoint.startswith(f"repos/{self.repo}/releases/"):
                rel_id = int(endpoint.rsplit("/", 1)[-1])
                for rel in self.releases:
                    if rel["id"] == rel_id:
                        return json.dumps(rel)
                raise pr.PublishError(f"Release {rel_id} not found")
            raise AssertionError(f"Unexpected gh api endpoint: {endpoint}")

        if args[:2] == ["release", "create"]:
            tag = args[2]
            target = args[args.index("--target") + 1]
            title = args[args.index("--title") + 1]
            rel_id = self._next_id
            self._next_id += 1
            rel = {
                "id": rel_id,
                "tag_name": tag,
                "target_commitish": target,
                "name": title,
                "draft": "--draft" in args,
                "prerelease": "--prerelease" in args,
                "assets": [],
                "html_url": f"https://github.com/{self.repo}/releases/tag/{tag}",
            }
            if self.create_visibility_delay > 0:
                rel["_delayed"] = True
                self._pending_delay = self.create_visibility_delay
            self.releases.append(rel)
            return rel["html_url"]

        if args[:2] == ["release", "upload"]:
            tag = args[2]
            clobber_idx = args.index("--clobber")
            files = args[clobber_idx + 1 :]
            rel = next(r for r in self.releases if r["tag_name"] == tag)
            assets_by_name = {a["name"]: a for a in rel.get("assets", [])}
            for file_str in files:
                path = Path(file_str)
                raw = path.read_bytes()
                self.uploaded_contents[path.name] = raw
                if path.name == self.drop_asset_name:
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                if path.name == self.corrupt_asset_name:
                    digest = "0" * 64
                assets_by_name[path.name] = {"name": path.name, "digest": f"sha256:{digest}"}
            if self.extra_remote_asset is not None:
                assets_by_name[self.extra_remote_asset["name"]] = self.extra_remote_asset
            rel["assets"] = list(assets_by_name.values())
            return ""

        if args[:2] == ["release", "edit"]:
            tag = args[2]
            rel = next(r for r in self.releases if r["tag_name"] == tag)
            if "--draft=false" in args:
                rel["draft"] = False
            if "--latest=false" in args:
                rel["make_latest"] = "false"
            return rel["html_url"]

        raise AssertionError(f"Unexpected gh command: {args}")


def _make_sample_files(root: Path) -> Path:
    sub_a = root / "arch"
    sub_b = root / "linux"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)
    (sub_a / "demo-1.0.0-1-x86_64.pkg.tar.zst").write_bytes(b"arch-pkg-bytes")
    (sub_a / "SHA256SUMS").write_text("stale-partial-sums\n", encoding="utf-8")
    (sub_b / "demo-linux-x64.tar.gz").write_bytes(b"linux-tarball-bytes")
    return root


# Bugs caught: 0, False positives: 0
class TestPublishRelease(unittest.TestCase):
    # Bugs caught: 0, False positives: 0
    def test_fresh_publish_generates_unified_sha256sums_and_publishes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            fake = FakeGitHub(create_visibility_delay=2)
            sleeps: list[float] = []

            result = pr.publish_release(
                pr.PublishConfig(
                    repo="brpjerry/demo",
                    tag="v1.0.0",
                    commit=SAMPLE_COMMIT,
                    title="demo v1.0.0",
                    files_dir=files_dir,
                    poll_interval=0.5,
                ),
                gh_runner=fake,
                sleep_fn=sleeps.append,
            )

            self.assertFalse(result["draft"])
            self.assertEqual(len(sleeps), 2)
            self.assertIn("SHA256SUMS", fake.uploaded_contents)

            sums_text = fake.uploaded_contents["SHA256SUMS"].decode("utf-8")
            lines = sums_text.splitlines()
            self.assertEqual(len(lines), 3)
            self.assertTrue(lines[0].endswith("  demo-1.0.0-1-x86_64.pkg.tar.zst"))
            self.assertTrue(lines[1].endswith("  demo-linux-x64.tar.gz"))
            self.assertEqual(lines[2], f"# commit: {SAMPLE_COMMIT}")

            create_call = next(c for c in fake.calls if c[:2] == ["release", "create"])
            self.assertIn("--verify-tag", create_call)
            self.assertIn("--draft", create_call)
            self.assertIn("--generate-notes", create_call)
            self.assertNotIn("--latest=false", create_call)

    # Bugs caught: 0, False positives: 0
    def test_resume_existing_draft_for_matching_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            existing = {
                "id": 42,
                "tag_name": "v1.0.0",
                "target_commitish": SAMPLE_COMMIT,
                "draft": True,
                "assets": [],
                "html_url": "https://github.com/brpjerry/demo/releases/tag/v1.0.0",
            }
            fake = FakeGitHub(releases=[existing])

            result = pr.publish_release(
                pr.PublishConfig(
                    repo="brpjerry/demo",
                    tag="v1.0.0",
                    commit=SAMPLE_COMMIT,
                    title="demo v1.0.0",
                    files_dir=files_dir,
                ),
                gh_runner=fake,
                sleep_fn=lambda _: None,
            )

            self.assertFalse(result["draft"])
            self.assertFalse(any(c[:2] == ["release", "create"] for c in fake.calls))
            self.assertTrue(any(c[:2] == ["release", "upload"] for c in fake.calls))
            self.assertTrue(any(c[:2] == ["release", "edit"] for c in fake.calls))

    # Bugs caught: 0, False positives: 0
    def test_refuses_draft_targeting_different_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            existing = {
                "id": 42,
                "tag_name": "v1.0.0",
                "target_commitish": OTHER_COMMIT,
                "draft": True,
                "assets": [],
            }
            fake = FakeGitHub(releases=[existing])

            with self.assertRaisesRegex(pr.PublishError, "targets"):
                pr.publish_release(
                    pr.PublishConfig(
                        repo="brpjerry/demo",
                        tag="v1.0.0",
                        commit=SAMPLE_COMMIT,
                        title="demo v1.0.0",
                        files_dir=files_dir,
                    ),
                    gh_runner=fake,
                    sleep_fn=lambda _: None,
                )

    # Bugs caught: 0, False positives: 0
    def test_refuses_already_published_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            published = {
                "id": 7,
                "tag_name": "v1.0.0",
                "target_commitish": SAMPLE_COMMIT,
                "draft": False,
                "assets": [],
            }
            fake = FakeGitHub(releases=[published])

            with self.assertRaisesRegex(pr.PublishError, "immutable"):
                pr.publish_release(
                    pr.PublishConfig(
                        repo="brpjerry/demo",
                        tag="v1.0.0",
                        commit=SAMPLE_COMMIT,
                        title="demo v1.0.0",
                        files_dir=files_dir,
                    ),
                    gh_runner=fake,
                    sleep_fn=lambda _: None,
                )
            self.assertFalse(any(c[:2] == ["release", "upload"] for c in fake.calls))

    # Bugs caught: 0, False positives: 0
    def test_refuses_moved_tag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            fake = FakeGitHub(tag_ref={"object": {"type": "commit", "sha": OTHER_COMMIT}})

            with self.assertRaisesRegex(pr.PublishError, "resolves to"):
                pr.publish_release(
                    pr.PublishConfig(
                        repo="brpjerry/demo",
                        tag="v1.0.0",
                        commit=SAMPLE_COMMIT,
                        title="demo v1.0.0",
                        files_dir=files_dir,
                    ),
                    gh_runner=fake,
                    sleep_fn=lambda _: None,
                )
            self.assertFalse(any(c[:2] == ["release", "create"] for c in fake.calls))

    # Bugs caught: 0, False positives: 0
    def test_peels_annotated_tags_and_enforces_hop_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            # 2-hop annotated tag peels cleanly to SAMPLE_COMMIT.
            fake_ok = FakeGitHub(
                tag_ref={"object": {"type": "tag", "sha": "1" * 40}},
                tag_objects={
                    "1" * 40: {"object": {"type": "tag", "sha": "2" * 40}},
                    "2" * 40: {"object": {"type": "commit", "sha": SAMPLE_COMMIT}},
                },
            )
            res = pr.publish_release(
                pr.PublishConfig(
                    repo="brpjerry/demo",
                    tag="v1.0.0",
                    commit=SAMPLE_COMMIT,
                    title="demo v1.0.0",
                    files_dir=files_dir,
                ),
                gh_runner=fake_ok,
                sleep_fn=lambda _: None,
            )
            self.assertFalse(res["draft"])

            # 5-hop tag exceeds max peel depth of 4.
            fake_deep = FakeGitHub(
                tag_ref={"object": {"type": "tag", "sha": "1" * 40}},
                tag_objects={
                    "1" * 40: {"object": {"type": "tag", "sha": "2" * 40}},
                    "2" * 40: {"object": {"type": "tag", "sha": "3" * 40}},
                    "3" * 40: {"object": {"type": "tag", "sha": "4" * 40}},
                    "4" * 40: {"object": {"type": "tag", "sha": "5" * 40}},
                    "5" * 40: {"object": {"type": "commit", "sha": SAMPLE_COMMIT}},
                },
            )
            with self.assertRaisesRegex(pr.PublishError, "peel depth"):
                pr.publish_release(
                    pr.PublishConfig(
                        repo="brpjerry/demo",
                        tag="v1.0.0",
                        commit=SAMPLE_COMMIT,
                        title="demo v1.0.0",
                        files_dir=files_dir,
                    ),
                    gh_runner=fake_deep,
                    sleep_fn=lambda _: None,
                )

    # Bugs caught: 0, False positives: 0
    def test_digest_mismatch_leaves_draft_unpublished(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            fake = FakeGitHub(corrupt_asset_name="demo-linux-x64.tar.gz")

            with self.assertRaisesRegex(pr.PublishError, "Digest mismatch"):
                pr.publish_release(
                    pr.PublishConfig(
                        repo="brpjerry/demo",
                        tag="v1.0.0",
                        commit=SAMPLE_COMMIT,
                        title="demo v1.0.0",
                        files_dir=files_dir,
                    ),
                    gh_runner=fake,
                    sleep_fn=lambda _: None,
                )

            self.assertFalse(any(c[:2] == ["release", "edit"] for c in fake.calls))
            self.assertTrue(fake.releases[0]["draft"])

    # Bugs caught: 0, False positives: 0
    def test_asset_set_mismatch_leaves_draft_unpublished(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            files_dir = _make_sample_files(Path(tmp) / "artifacts")
            fake = FakeGitHub(
                extra_remote_asset={"name": "stale.tar.gz", "digest": "sha256:" + ("f" * 64)}
            )

            with self.assertRaisesRegex(pr.PublishError, "asset set mismatch"):
                pr.publish_release(
                    pr.PublishConfig(
                        repo="brpjerry/demo",
                        tag="v1.0.0",
                        commit=SAMPLE_COMMIT,
                        title="demo v1.0.0",
                        files_dir=files_dir,
                    ),
                    gh_runner=fake,
                    sleep_fn=lambda _: None,
                )

            self.assertFalse(any(c[:2] == ["release", "edit"] for c in fake.calls))
            self.assertTrue(fake.releases[0]["draft"])

    # Bugs caught: 0, False positives: 0
    def test_rejects_duplicate_basenames_and_forbidden_assets_and_empty_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Empty (only pre-existing SHA256SUMS).
            empty_dir = root / "empty"
            empty_dir.mkdir()
            (empty_dir / "SHA256SUMS").write_text("old\n", encoding="utf-8")
            with self.assertRaisesRegex(pr.PublishError, "No release asset"):
                pr.collect_release_files(empty_dir, allow_debug=False)

            # Duplicate basename across subdirectories.
            dup_dir = root / "dup"
            (dup_dir / "a").mkdir(parents=True)
            (dup_dir / "b").mkdir(parents=True)
            (dup_dir / "a" / "foo.tar.zst").write_bytes(b"1")
            (dup_dir / "b" / "foo.tar.zst").write_bytes(b"2")
            with self.assertRaisesRegex(pr.PublishError, "Duplicate"):
                pr.collect_release_files(dup_dir, allow_debug=False)

            # Forbidden assets: .db, .db.tar.*, .files, .files.tar.*, -debug-*.pkg.tar.zst.
            for bad_name in (
                "custom.db",
                "custom.db.tar.gz",
                "custom.files",
                "custom.files.tar.zst",
                "demo-debug-1.0.0-1-x86_64.pkg.tar.zst",
            ):
                with self.subTest(filename=bad_name):
                    d = root / f"bad_{bad_name.replace('.', '_')}"
                    d.mkdir()
                    (d / bad_name).write_bytes(b"x")
                    with self.assertRaisesRegex(pr.PublishError, "Forbidden"):
                        pr.collect_release_files(d, allow_debug=False)

            # allow_debug=True permits -debug- packages, still rejects .db.
            dbg_dir = root / "allow_dbg"
            dbg_dir.mkdir()
            (dbg_dir / "demo-debug-1.0.0-1-x86_64.pkg.tar.zst").write_bytes(b"dbg")
            files = pr.collect_release_files(dbg_dir, allow_debug=True)
            self.assertEqual([p.name for p in files], ["demo-debug-1.0.0-1-x86_64.pkg.tar.zst"])

    # Bugs caught: 0, False positives: 0
    def test_draft_only_and_mark_latest_false_and_notes_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files_dir = _make_sample_files(root / "artifacts")
            notes = root / "notes.md"
            notes.write_text("# Release Notes\n", encoding="utf-8")

            # draft_only=True verifies upload and leaves draft unpublished.
            fake_draft = FakeGitHub()
            res_draft = pr.publish_release(
                pr.PublishConfig(
                    repo="brpjerry/demo",
                    tag="v1.0.0-2",
                    commit=SAMPLE_COMMIT,
                    title="demo v1.0.0-2",
                    files_dir=files_dir,
                    notes_file=notes,
                    draft_only=True,
                    mark_latest=False,
                ),
                gh_runner=fake_draft,
                sleep_fn=lambda _: None,
            )
            self.assertTrue(res_draft["draft"])
            self.assertFalse(any(c[:2] == ["release", "edit"] for c in fake_draft.calls))
            create_call = next(c for c in fake_draft.calls if c[:2] == ["release", "create"])
            self.assertIn("--notes-file", create_call)
            self.assertNotIn("--generate-notes", create_call)
            self.assertIn("--latest=false", create_call)

            # mark_latest=False passes --latest=false to edit too when publishing.
            fake_pub = FakeGitHub()
            res_pub = pr.publish_release(
                pr.PublishConfig(
                    repo="brpjerry/demo",
                    tag="v1.0.0-2",
                    commit=SAMPLE_COMMIT,
                    title="demo v1.0.0-2",
                    files_dir=files_dir,
                    draft_only=False,
                    mark_latest=False,
                ),
                gh_runner=fake_pub,
                sleep_fn=lambda _: None,
            )
            self.assertFalse(res_pub["draft"])
            edit_call = next(c for c in fake_pub.calls if c[:2] == ["release", "edit"])
            self.assertIn("--draft=false", edit_call)
            self.assertIn("--latest=false", edit_call)


if __name__ == "__main__":
    unittest.main()
