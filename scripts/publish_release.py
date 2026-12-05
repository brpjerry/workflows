#!/usr/bin/env python3
"""Atomic GitHub Release publisher with SHA-256 verification.

Protocol:
1. Collects release assets from files-dir, rejecting forbidden files, duplicate
   basenames, and empty file sets, and generates a single unified SHA256SUMS.
2. Verifies the remote GitHub tag ref resolves (peeling annotated tags up to 4
   hops) to the exact expected 40-char commit SHA.
3. Refuses duplicate or already-published releases; resumes an existing draft
   only if target_commitish matches commit, otherwise creates a new draft.
4. Uploads all assets + SHA256SUMS with --clobber.
5. Re-fetches the release by ID and verifies the exact remote asset set and
   every asset's sha256 digest before flipping draft=false.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
DEBUG_PKG_RE = re.compile(r"^.+?-debug-.+\.pkg\.tar\.zst\Z")
MAX_TAG_PEEL_HOPS = 4


class PublishError(Exception):
    """Raised when release validation, upload, or publication fails."""


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    path: Path


@dataclass(frozen=True)
class PublishConfig:
    repo: str
    tag: str
    commit: str
    title: str
    files_dir: Path
    notes_file: Path | None = None
    prerelease: bool = False
    draft_only: bool = False
    generate_notes: bool = True
    mark_latest: bool = True
    allow_debug: bool = False
    poll_retries: int = 10
    poll_interval: float = 2.0


GhRunner = Callable[[list[str]], str]
SleepFn = Callable[[float], None]


def parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None or value == "":
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise PublishError(f"Invalid boolean value: {value!r}")


def default_gh_runner(args: list[str]) -> str:
    cmd = ["gh", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        stderr = proc.stderr.strip() or proc.stdout.strip()
        raise PublishError(f"Command {' '.join(cmd)} failed (exit {proc.returncode}): {stderr}")
    return proc.stdout


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_forbidden_asset(filename: str, *, allow_debug: bool) -> str | None:
    if filename.endswith(".db") or ".db.tar." in filename:
        return "pacman repo database file (*.db / *.db.tar.*)"
    if filename.endswith(".files") or ".files.tar." in filename:
        return "pacman repo files database (*.files / *.files.tar.*)"
    if not allow_debug and DEBUG_PKG_RE.match(filename):
        return "Arch debug package (*-debug-*.pkg.tar.zst)"
    if "#" in filename:
        return "filename contains '#' (reserved by gh release upload label syntax)"
    return None


def collect_release_files(files_dir: Path, *, allow_debug: bool) -> list[ReleaseAsset]:
    if not files_dir.is_dir():
        raise PublishError(f"files-dir does not exist or is not a directory: {files_dir}")

    asset_root = files_dir.resolve()
    seen_names: dict[str, ReleaseAsset] = {}

    def walk_error(error: OSError) -> None:
        raise PublishError(f"Could not enumerate release assets: {error}") from error

    for root, _, filenames in os.walk(files_dir, onerror=walk_error):
        root_path = Path(root)
        for filename in sorted(filenames):
            full_path = root_path / filename
            try:
                lst = os.lstat(full_path)
            except OSError as exc:
                raise PublishError(
                    f"Could not stat candidate release asset {full_path}: {exc}"
                ) from exc
            if stat.S_ISLNK(lst.st_mode):
                try:
                    resolved_path = full_path.resolve()
                except OSError as exc:
                    raise PublishError(
                        f"Could not resolve candidate release asset {full_path}: {exc}"
                    ) from exc
                if not resolved_path.is_relative_to(asset_root):
                    raise PublishError(f"Release asset points outside files-dir: {full_path}")
            else:
                try:
                    resolved_path = full_path.resolve()
                except OSError as exc:
                    raise PublishError(
                        f"Could not resolve candidate release asset {full_path}: {exc}"
                    ) from exc
            try:
                st = os.stat(resolved_path)
            except OSError as exc:
                raise PublishError(
                    f"Could not stat candidate release asset {full_path}: {exc}"
                ) from exc
            if not stat.S_ISREG(st.st_mode):
                continue
            if filename == "SHA256SUMS":
                print(f"publish-release: ignoring pre-existing SHA256SUMS at {full_path}")
                continue
            reason = is_forbidden_asset(filename, allow_debug=allow_debug)
            if reason is not None:
                raise PublishError(f"Forbidden release asset {filename!r}: {reason}")
            if filename in seen_names:
                raise PublishError(
                    f"Duplicate release asset basename {filename!r}: "
                    f"{seen_names[filename].path} and {resolved_path}"
                )
            seen_names[filename] = ReleaseAsset(name=filename, path=resolved_path)

    if not seen_names:
        raise PublishError(f"No release asset files found under {files_dir}")

    return [seen_names[name] for name in sorted(seen_names)]


def write_unified_sha256sums(
    assets: list[ReleaseAsset], commit: str, out_dir: Path
) -> tuple[Path, dict[str, str]]:
    digests: dict[str, str] = {}
    lines: list[str] = []

    for asset in sorted(assets, key=lambda a: a.name):
        file_sha = sha256_file(asset.path)
        digests[asset.name] = file_sha
        lines.append(f"{file_sha}  {asset.name}\n")

    lines.append(f"# commit: {commit}\n")
    sums_path = out_dir / "SHA256SUMS"
    sums_path.write_text("".join(lines), encoding="utf-8")
    digests["SHA256SUMS"] = sha256_file(sums_path)
    return sums_path, digests


def gh_api_json(runner: GhRunner, endpoint: str, extra_args: list[str] | None = None) -> Any:
    args = ["api", endpoint]
    if extra_args:
        args.extend(extra_args)
    raw = runner(args)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PublishError(f"Failed to parse JSON from gh api {endpoint}: {exc}") from exc


def verify_remote_tag(runner: GhRunner, repo: str, tag: str, expected_commit: str) -> None:
    encoded_tag = urllib.parse.quote(tag, safe="")
    ref_data = gh_api_json(runner, f"repos/{repo}/git/ref/tags/{encoded_tag}")
    obj = ref_data.get("object")
    if not isinstance(obj, dict):
        raise PublishError(f"Unexpected git ref response for tag {tag!r}: {ref_data!r}")

    hops = 0
    while obj.get("type") == "tag":
        if hops >= MAX_TAG_PEEL_HOPS:
            raise PublishError(
                f"Annotated tag {tag!r} exceeded maximum peel depth ({MAX_TAG_PEEL_HOPS} hops)"
            )
        tag_sha = obj.get("sha")
        if not isinstance(tag_sha, str) or not tag_sha:
            raise PublishError(f"Annotated tag object missing sha for {tag!r}")
        hops += 1
        tag_data = gh_api_json(runner, f"repos/{repo}/git/tags/{tag_sha}")
        obj = tag_data.get("object")
        if not isinstance(obj, dict):
            raise PublishError(f"Unexpected annotated tag response for {tag_sha!r}: {tag_data!r}")

    obj_type = obj.get("type")
    actual_sha = obj.get("sha")
    if obj_type != "commit":
        raise PublishError(
            f"Tag {tag!r} resolved to object type {obj_type!r} instead of 'commit'"
        )
    if actual_sha != expected_commit:
        raise PublishError(
            f"Tag {tag!r} on {repo} resolves to {actual_sha!r}, expected {expected_commit!r}"
        )


def list_releases(runner: GhRunner, repo: str) -> list[dict[str, Any]]:
    data = gh_api_json(runner, f"repos/{repo}/releases", ["--paginate", "--slurp"])
    if not isinstance(data, list):
        raise PublishError(f"Unexpected releases list response: {type(data).__name__}")
    releases: list[dict[str, Any]] = []
    for item in data:
        if isinstance(item, list):
            for entry in item:
                if isinstance(entry, dict):
                    releases.append(entry)
        elif isinstance(item, dict):
            releases.append(item)
    return releases


def find_release(runner: GhRunner, repo: str, tag: str) -> dict[str, Any] | None:
    matches = [rel for rel in list_releases(runner, repo) if rel.get("tag_name") == tag]
    if len(matches) > 1:
        ids = [rel.get("id") for rel in matches]
        raise PublishError(f"Multiple releases found for tag {tag!r} on {repo}: ids={ids}")
    return matches[0] if matches else None


def verify_uploaded_assets(
    runner: GhRunner,
    repo: str,
    release_id: int,
    expected_digests: dict[str, str],
) -> dict[str, Any]:
    release = gh_api_json(runner, f"repos/{repo}/releases/{release_id}")
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise PublishError(f"Release {release_id} response missing assets list")

    remote_digests: dict[str, str | None] = {}
    for asset in assets:
        name = asset.get("name")
        if not isinstance(name, str) or not name:
            raise PublishError(f"Release {release_id} contains asset with missing name")
        if name in remote_digests:
            raise PublishError(f"Release {release_id} contains duplicate remote asset {name!r}")
        remote_digests[name] = asset.get("digest")

    expected_names = set(expected_digests)
    remote_names = set(remote_digests)
    if remote_names != expected_names:
        missing = sorted(expected_names - remote_names)
        extra = sorted(remote_names - expected_names)
        raise PublishError(
            f"Uploaded asset set mismatch on draft release {release_id}: "
            f"missing={missing}, extra={extra}"
        )

    for name in sorted(expected_names):
        expected_digest = f"sha256:{expected_digests[name]}"
        actual_digest = remote_digests[name]
        if actual_digest != expected_digest:
            raise PublishError(
                f"Digest mismatch for asset {name!r} on draft release {release_id}: "
                f"remote={actual_digest!r}, expected={expected_digest!r}"
            )

    return release


def publish_release(
    config: PublishConfig,
    *,
    gh_runner: GhRunner = default_gh_runner,
    sleep_fn: SleepFn = time.sleep,
) -> dict[str, Any]:
    if not config.repo or "/" not in config.repo:
        raise PublishError(f"Invalid repository {config.repo!r} (expected owner/name)")
    if not config.tag:
        raise PublishError("tag is required")
    if not COMMIT_SHA_RE.match(config.commit):
        raise PublishError(f"Invalid commit SHA {config.commit!r} (expected 40 lowercase hex chars)")
    if not config.title:
        raise PublishError("title is required")
    if config.notes_file is not None and not config.notes_file.is_file():
        raise PublishError(f"notes-file not found: {config.notes_file}")

    collected_assets = collect_release_files(config.files_dir, allow_debug=config.allow_debug)

    with tempfile.TemporaryDirectory(prefix="publish-release-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        staged_assets: list[ReleaseAsset] = []
        for asset in collected_assets:
            if asset.path.name == asset.name:
                staged_assets.append(asset)
            else:
                # Preserve intended basename for in-tree symlinks without reopening the symlink.
                aliased = tmp_root / asset.name
                shutil.copyfile(asset.path, aliased)
                staged_assets.append(ReleaseAsset(name=asset.name, path=aliased))

        sums_path, expected_digests = write_unified_sha256sums(
            staged_assets, config.commit, tmp_root
        )

        # Verify remote tag points to the exact expected commit before mutating releases.
        verify_remote_tag(gh_runner, config.repo, config.tag, config.commit)

        existing = find_release(gh_runner, config.repo, config.tag)
        if existing is not None:
            if existing.get("draft") is not True:
                raise PublishError(
                    f"Published release already exists for tag {config.tag!r} "
                    f"(id={existing.get('id')}); refusing to modify immutable release"
                )
            existing_target = existing.get("target_commitish")
            if existing_target != config.commit:
                raise PublishError(
                    f"Existing draft release {existing.get('id')} for tag {config.tag!r} "
                    f"targets {existing_target!r}, expected {config.commit!r}"
                )
            metadata_args = [
                "release",
                "edit",
                config.tag,
                "--repo",
                config.repo,
                "--title",
                config.title,
                f"--prerelease={str(config.prerelease).lower()}",
            ]
            if config.notes_file is not None:
                metadata_args.extend(["--notes-file", str(config.notes_file)])
            gh_runner(metadata_args)
            draft = existing
            print(
                f"publish-release: resuming existing draft id={draft['id']} "
                f"for tag={config.tag}"
            )
        else:
            create_args = [
                "release",
                "create",
                config.tag,
                "--repo",
                config.repo,
                "--verify-tag",
                "--target",
                config.commit,
                "--draft",
                "--title",
                config.title,
            ]
            if config.notes_file is not None:
                create_args.extend(["--notes-file", str(config.notes_file)])
            elif config.generate_notes:
                create_args.append("--generate-notes")
            else:
                create_args.extend(["--notes", ""])

            if config.prerelease:
                create_args.append("--prerelease")
            if not config.mark_latest:
                create_args.append("--latest=false")

            print(f"publish-release: creating draft release for tag={config.tag}")
            gh_runner(create_args)

            draft = None
            for attempt in range(config.poll_retries):
                found = find_release(gh_runner, config.repo, config.tag)
                if found is not None:
                    draft = found
                    break
                if attempt + 1 < config.poll_retries:
                    sleep_fn(config.poll_interval)

            if draft is None:
                raise PublishError(
                    f"Created draft release for tag {config.tag!r} did not appear "
                    f"after {config.poll_retries} poll attempt(s)"
                )
            if draft.get("draft") is not True:
                raise PublishError(
                    f"Newly created release {draft.get('id')} for tag {config.tag!r} is not a draft"
                )
            if draft.get("target_commitish") != config.commit:
                raise PublishError(
                    f"Newly created draft {draft.get('id')} targets "
                    f"{draft.get('target_commitish')!r}, expected {config.commit!r}"
                )

        release_id = draft.get("id")
        if not isinstance(release_id, int):
            raise PublishError(f"Draft release missing integer id: {draft!r}")

        upload_files = [str(asset.path) for asset in staged_assets] + [str(sums_path)]
        print(
            f"publish-release: uploading {len(upload_files)} asset(s) to draft id={release_id}"
        )
        gh_runner(
            [
                "release",
                "upload",
                config.tag,
                "--repo",
                config.repo,
                "--clobber",
                *upload_files,
            ]
        )

        verified = verify_uploaded_assets(gh_runner, config.repo, release_id, expected_digests)
        if (
            verified.get("draft") is not True
            or verified.get("tag_name") != config.tag
            or verified.get("target_commitish") != config.commit
        ):
            raise PublishError(f"Draft release {release_id} changed during upload")
        verify_remote_tag(gh_runner, config.repo, config.tag, config.commit)
        print(
            f"publish-release: verified {len(expected_digests)} uploaded asset digest(s) "
            f"on draft id={release_id}"
        )

        if config.draft_only:
            print(f"publish-release: draft-only=true; leaving draft id={release_id} unpublished")
            return verified

        edit_args = [
            "release",
            "edit",
            config.tag,
            "--repo",
            config.repo,
            "--draft=false",
        ]
        if not config.mark_latest:
            edit_args.append("--latest=false")

        print(f"publish-release: publishing release id={release_id} for tag={config.tag}")
        gh_runner(edit_args)

        published = gh_api_json(gh_runner, f"repos/{config.repo}/releases/{release_id}")
        if published.get("draft") is not False:
            raise PublishError(
                f"Release {release_id} for tag {config.tag!r} still has draft={published.get('draft')!r} "
                "after publish edit"
            )

        print(
            f"publish-release: published tag={config.tag} id={release_id} "
            f"url={published.get('html_url', '')}"
        )
        return published


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Atomically publish a verified GitHub Release.")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--tag", default=os.environ.get("INPUT_TAG", ""))
    parser.add_argument("--commit", default=os.environ.get("INPUT_COMMIT", ""))
    parser.add_argument("--title", default=os.environ.get("INPUT_TITLE", ""))
    parser.add_argument("--files-dir", default=os.environ.get("INPUT_FILES_DIR", ""))
    parser.add_argument("--notes-file", default=os.environ.get("INPUT_NOTES_FILE", ""))
    parser.add_argument("--prerelease", default=os.environ.get("INPUT_PRERELEASE", "false"))
    parser.add_argument("--draft-only", default=os.environ.get("INPUT_DRAFT_ONLY", "false"))
    parser.add_argument(
        "--generate-notes", default=os.environ.get("INPUT_GENERATE_NOTES", "true")
    )
    parser.add_argument("--mark-latest", default=os.environ.get("INPUT_MARK_LATEST", "true"))
    parser.add_argument("--allow-debug", default=os.environ.get("INPUT_ALLOW_DEBUG", "false"))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        if not args.files_dir.strip():
            raise PublishError("files-dir is required")
        notes_path = Path(args.notes_file.strip()) if args.notes_file.strip() else None
        config = PublishConfig(
            repo=args.repo.strip(),
            tag=args.tag.strip(),
            commit=args.commit.strip(),
            title=args.title.strip(),
            files_dir=Path(args.files_dir),
            notes_file=notes_path,
            prerelease=parse_bool(args.prerelease, default=False),
            draft_only=parse_bool(args.draft_only, default=False),
            generate_notes=parse_bool(args.generate_notes, default=True),
            mark_latest=parse_bool(args.mark_latest, default=True),
            allow_debug=parse_bool(args.allow_debug, default=False),
        )
        publish_release(config)
    except PublishError as exc:
        print(f"publish-release: ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
