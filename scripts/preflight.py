#!/usr/bin/env python3
"""Release preflight validation for GitHub Actions and local CI checks.

Validates strict release tag grammar, verifies version alignment across project
manifests and static PKGBUILDs, checks release notes availability, and emits
structured outputs to GITHUB_OUTPUT.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

NORMAL_TAG_RE = re.compile(r"^v(?P<ver>[0-9]+(?:\.[0-9]+)*)\Z")
ARCH_REBUILD_TAG_RE = re.compile(
    r"^v(?P<ver>[0-9]+(?:\.[0-9]+)*)-(?P<pkgrel>[2-9]|[1-9][0-9]+)\Z"
)
INVALID_REBUILD_PKGREL_RE = re.compile(
    r"^v(?P<ver>[0-9]+(?:\.[0-9]+)*)-(?P<pkgrel>0|1|0[0-9]+)\Z"
)
PRERELEASE_TAG_RE = re.compile(
    r"^v(?P<ver>[0-9]+(?:\.[0-9]+)*)-(?P<pre>(?:alpha|beta|rc)(?:\.[0-9]+|[0-9]+)?)\Z"
)
SEMVER_PRERELEASE_RE = re.compile(
    r"^(?P<ver>[0-9]+(?:\.[0-9]+)*)-(?P<pre>(?:alpha|beta|rc)(?:\.[0-9]+|[0-9]+)?)\Z"
)
TEMPLATE_VALUE_RE = re.compile(r"^@[A-Z0-9_]+@\Z")
SHELL_DEFAULT_INT_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*:-([0-9]+)\}\Z")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")

VALID_FORMATS = frozenset(
    {
        "auto",
        "cargo-workspace",
        "cargo-package",
        "pyproject",
        "pkgbuild",
        "cmake-mv",
        "package-json",
        "tauri-conf",
        "plain",
    }
)


class PreflightError(Exception):
    """Raised when preflight validation fails."""


@dataclass(frozen=True)
class ParsedTag:
    tag: str
    version: str
    pkgver: str
    pkgrel: str
    arch_only: bool
    prerelease: bool
    skip_ci: bool


@dataclass(frozen=True)
class ParsedVersion:
    path: Path
    resolved_format: str
    version: str
    pkgrel: str | None = None
    templated: bool = False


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
    raise PreflightError(f"Invalid boolean value: {value!r}")


def _should_skip_ci(ver: str, *, arch_only: bool, prerelease: bool) -> bool:
    if arch_only:
        return True
    if prerelease:
        return False
    parts = [int(part) for part in ver.split(".")]
    return any(part > 0 for part in parts[1:])


def parse_tag(tag: str) -> ParsedTag:
    if not tag or any(ch in tag for ch in ("\n", "\r")):
        raise PreflightError(f"Invalid release tag {tag!r}: tag must be a non-empty single line")

    match = NORMAL_TAG_RE.match(tag)
    if match:
        ver = match.group("ver")
        return ParsedTag(
            tag=tag,
            version=ver,
            pkgver=ver,
            pkgrel="1",
            arch_only=False,
            prerelease=False,
            skip_ci=_should_skip_ci(ver, arch_only=False, prerelease=False),
        )

    invalid_rel = INVALID_REBUILD_PKGREL_RE.match(tag)
    if invalid_rel:
        bad_rel = invalid_rel.group("pkgrel")
        raise PreflightError(
            f"Invalid Arch-only rebuild tag {tag!r}: pkgrel {bad_rel!r} is rejected "
            "(rebuild pkgrel must be an integer >= 2 with no leading zeros)"
        )

    match = ARCH_REBUILD_TAG_RE.match(tag)
    if match:
        ver = match.group("ver")
        pkgrel = match.group("pkgrel")
        return ParsedTag(
            tag=tag,
            version=ver,
            pkgver=ver,
            pkgrel=pkgrel,
            arch_only=True,
            prerelease=False,
            skip_ci=_should_skip_ci(ver, arch_only=True, prerelease=False),
        )

    match = PRERELEASE_TAG_RE.match(tag)
    if match:
        ver = match.group("ver")
        pre = match.group("pre")
        return ParsedTag(
            tag=tag,
            version=f"{ver}-{pre}",
            pkgver=f"{ver}{pre.replace('.', '')}",
            pkgrel="1",
            arch_only=False,
            prerelease=True,
            skip_ci=_should_skip_ci(ver, arch_only=False, prerelease=True),
        )

    raise PreflightError(
        f"Invalid release tag {tag!r}: expected vX.Y.Z, vX.Y.Z-N (N >= 2), "
        "or vX.Y.Z-(alpha|beta|rc)[.N|N]"
    )


def _pep440_variants(version: str) -> set[str]:
    variants = {version}
    match = SEMVER_PRERELEASE_RE.match(version)
    if not match:
        return variants
    ver = match.group("ver")
    pre = match.group("pre")
    compact = pre.replace(".", "")
    variants.add(f"{ver}{compact}")
    for prefix, short in (("alpha", "a"), ("beta", "b"), ("rc", "rc")):
        if compact.startswith(prefix):
            suffix = compact[len(prefix) :]
            if suffix:
                variants.add(f"{ver}{short}{suffix}")
            else:
                variants.add(f"{ver}{short}0")
    return variants


def _version_to_pkgver(version: str) -> str:
    match = SEMVER_PRERELEASE_RE.match(version)
    if match:
        return f"{match.group('ver')}{match.group('pre').replace('.', '')}"
    return version


def is_templated(value: str) -> bool:
    return bool(TEMPLATE_VALUE_RE.match(value))


def resolve_format(path: Path, fmt: str) -> str:
    if fmt not in VALID_FORMATS:
        valid = ", ".join(sorted(VALID_FORMATS))
        raise PreflightError(f"Unsupported manifest format {fmt!r} (valid: {valid})")
    if fmt != "auto":
        return fmt

    name = path.name
    if name == "Cargo.toml":
        return "cargo-auto"
    if name == "pyproject.toml":
        return "pyproject"
    if name == "PKGBUILD" or name.startswith("PKGBUILD."):
        return "pkgbuild"
    if name == "CMakeLists.txt":
        return "cmake-mv"
    if name == "package.json":
        return "package-json"
    if name == "tauri.conf.json" or (name.startswith("tauri.") and name.endswith(".conf.json")):
        return "tauri-conf"
    return "plain"


def _unquote_shell_value(raw: str) -> str:
    match = re.fullmatch(
        r"""(?:'([^']*)'|"([^"\\]*)"|([^\s;'"\\]*))"""
        r"(?:[ \t]*;(?:[ \t]*#.*)?|[ \t]+#.*)?",
        raw.strip(),
    )
    if not match:
        raise PreflightError(f"Expected a simple static PKGBUILD value: {raw!r}")
    return next(value for value in match.groups() if value is not None)


def _parse_pkgbuild(path: Path) -> ParsedVersion:
    text = path.read_text(encoding="utf-8")
    pkgver: str | None = None
    pkgrel: str | None = None

    for line in text.splitlines():
        if line.startswith("pkgver="):
            pkgver = _unquote_shell_value(line[len("pkgver=") :])
        elif line.startswith("pkgrel="):
            pkgrel = _unquote_shell_value(line[len("pkgrel=") :])

    if not pkgver:
        raise PreflightError(f"Could not find top-level pkgver=... in {path}")

    return ParsedVersion(
        path=path,
        resolved_format="pkgbuild",
        version=pkgver,
        pkgrel=pkgrel,
        templated=is_templated(pkgver),
    )


def _strip_cmake_comments(text: str) -> str:
    tokens = re.compile(r'\\.|"(?:\\.|[^"\\])*"|#?\[(=*)\[.*?\]\1\]|#[^\n]*', re.DOTALL)
    return tokens.sub(lambda m: " " if m.group().startswith("#") else m.group(), text)


def _parse_cmake_mv(path: Path) -> ParsedVersion:
    text = _strip_cmake_comments(path.read_text(encoding="utf-8"))

    mv_match = re.search(
        r'\b(?i:set)\s*\(\s*MV_VERSION\s+(?:"([^"]+)"|\'([^\']+)\'|([^\s\)]+))',
        text,
    )
    if mv_match:
        version = next(g for g in mv_match.groups() if g is not None).strip()
        if version:
            return ParsedVersion(path=path, resolved_format="cmake-mv", version=version)

    for proj_match in re.finditer(r"\b(?i:project)\s*\(([^)]*)\)", text, re.DOTALL):
        body = proj_match.group(1)
        ver_match = re.search(
            r'\bVERSION\s+(?:"([^"]+)"|\'([^\']+)\'|([^\s\)]+))',
            body,
        )
        if ver_match:
            version = next(g for g in ver_match.groups() if g is not None).strip()
            if version:
                return ParsedVersion(path=path, resolved_format="cmake-mv", version=version)

    raise PreflightError(
        f"Could not find set(MV_VERSION ...) or project(... VERSION ...) in {path}"
    )


def parse_manifest(path: Path, fmt: str = "auto") -> ParsedVersion:
    if not path.is_file():
        raise PreflightError(f"Version file not found: {path}")

    resolved = resolve_format(path, fmt)

    if resolved == "pkgbuild":
        return _parse_pkgbuild(path)

    if resolved == "cmake-mv":
        return _parse_cmake_mv(path)

    if resolved in {"cargo-workspace", "cargo-package", "cargo-auto"}:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise PreflightError(f"Failed to parse TOML in {path}: {exc}") from exc

        ws_ver = data.get("workspace", {}).get("package", {}).get("version")
        pkg_ver = data.get("package", {}).get("version")

        if resolved == "cargo-workspace":
            if not isinstance(ws_ver, str) or not ws_ver.strip():
                raise PreflightError(f"Missing string [workspace.package].version in {path}")
            return ParsedVersion(path=path, resolved_format="cargo-workspace", version=ws_ver.strip())

        if resolved == "cargo-package":
            if isinstance(pkg_ver, dict) and pkg_ver.get("workspace") is True:
                raise PreflightError(
                    f"{path} uses [package] version.workspace = true; use cargo-workspace format"
                )
            if not isinstance(pkg_ver, str) or not pkg_ver.strip():
                raise PreflightError(f"Missing string [package].version in {path}")
            return ParsedVersion(path=path, resolved_format="cargo-package", version=pkg_ver.strip())

        # cargo-auto: prefer [workspace.package] then [package]
        if isinstance(ws_ver, str) and ws_ver.strip():
            return ParsedVersion(path=path, resolved_format="cargo-workspace", version=ws_ver.strip())
        if isinstance(pkg_ver, str) and pkg_ver.strip():
            return ParsedVersion(path=path, resolved_format="cargo-package", version=pkg_ver.strip())
        raise PreflightError(
            f"Missing string version in [workspace.package] or [package] of {path}"
        )

    if resolved == "pyproject":
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise PreflightError(f"Failed to parse TOML in {path}: {exc}") from exc
        version = data.get("project", {}).get("version")
        if not isinstance(version, str) or not version.strip():
            raise PreflightError(f"Missing string [project].version in {path}")
        return ParsedVersion(path=path, resolved_format="pyproject", version=version.strip())

    if resolved in {"package-json", "tauri-conf"}:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise PreflightError(f"Failed to parse JSON in {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise PreflightError(f"Expected JSON object in {path}")
        version = data.get("version")
        if not isinstance(version, str) or not version.strip():
            raise PreflightError(f"Missing string top-level 'version' field in {path}")
        return ParsedVersion(path=path, resolved_format=resolved, version=version.strip())

    if resolved == "plain":
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped:
                return ParsedVersion(path=path, resolved_format="plain", version=stripped)
        raise PreflightError(f"Plain version file is empty: {path}")

    raise PreflightError(f"Unhandled manifest format: {resolved}")


def parse_extra_version_files(raw: str, base_dir: Path) -> list[tuple[str, Path]]:
    entries: list[tuple[str, Path]] = []
    for line_no, raw_line in enumerate(raw.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise PreflightError(
                f"Invalid extra-version-files entry on line {line_no}: {line!r} "
                "(expected <format>:<path>)"
            )
        fmt, rel_path = line.split(":", 1)
        fmt = fmt.strip()
        rel_path = rel_path.strip()
        if fmt not in VALID_FORMATS:
            valid = ", ".join(sorted(VALID_FORMATS))
            raise PreflightError(
                f"Invalid format {fmt!r} in extra-version-files line {line_no} (valid: {valid})"
            )
        if not rel_path:
            raise PreflightError(f"Missing file path in extra-version-files line {line_no}")
        entries.append((fmt, _resolve_input_path(rel_path, base_dir)))
    return entries


def _effective_pkgrel(raw_pkgrel: str) -> str:
    match = SHELL_DEFAULT_INT_RE.match(raw_pkgrel)
    if match:
        return match.group(1)
    return raw_pkgrel


def verify_version_against_tag(
    parsed_ver: ParsedVersion,
    parsed_tag: ParsedTag,
    *,
    check_pkgrel: bool,
    allow_pkgrel_override: bool,
) -> None:
    if parsed_ver.resolved_format == "pkgbuild":
        if not parsed_ver.templated and parsed_ver.version != parsed_tag.pkgver:
            raise PreflightError(
                f"{parsed_ver.path}: PKGBUILD pkgver={parsed_ver.version!r} does not match "
                f"expected pkgver {parsed_tag.pkgver!r} from tag {parsed_tag.tag!r}"
            )
        if check_pkgrel and parsed_ver.pkgrel is None and not parsed_ver.templated:
            raise PreflightError(f"{parsed_ver.path}: missing top-level pkgrel assignment")
        if check_pkgrel and parsed_ver.pkgrel is not None and not is_templated(parsed_ver.pkgrel):
            actual_rel = _effective_pkgrel(parsed_ver.pkgrel)
            allowed = {parsed_tag.pkgrel}
            if allow_pkgrel_override and parsed_tag.arch_only:
                allowed.add("1")
            if actual_rel not in allowed:
                raise PreflightError(
                    f"{parsed_ver.path}: PKGBUILD pkgrel={actual_rel!r} does not match "
                    f"expected pkgrel {parsed_tag.pkgrel!r} from tag {parsed_tag.tag!r}"
                )
        return

    if parsed_ver.resolved_format == "pyproject":
        acceptable = _pep440_variants(parsed_tag.version) if parsed_tag.prerelease else {parsed_tag.version}
        if parsed_ver.version not in acceptable:
            raise PreflightError(
                f"{parsed_ver.path}: version {parsed_ver.version!r} does not match "
                f"tag {parsed_tag.tag!r} (expected one of {sorted(acceptable)})"
            )
        return

    if parsed_ver.version != parsed_tag.version:
        raise PreflightError(
            f"{parsed_ver.path}: version {parsed_ver.version!r} does not match "
            f"expected version {parsed_tag.version!r} from tag {parsed_tag.tag!r}"
        )


def verify_versions_in_sync(parsed_versions: list[ParsedVersion]) -> tuple[str, str]:
    if not parsed_versions:
        raise PreflightError("No version files specified for --check-sync")

    concrete = [pv for pv in parsed_versions if not pv.templated]
    if not concrete:
        raise PreflightError("All specified version files are templated; cannot check version sync")

    pkgvers = {pv.version for pv in concrete if pv.resolved_format == "pkgbuild"}
    if len(pkgvers) > 1:
        raise PreflightError(f"Version mismatch across PKGBUILDs: {sorted(pkgvers)}")

    # Prefer an upstream non-pkgbuild, non-pyproject manifest as the canonical version reference.
    ref = next(
        (pv for pv in concrete if pv.resolved_format not in {"pkgbuild", "pyproject"}),
        next((pv for pv in concrete if pv.resolved_format != "pkgbuild"), concrete[0]),
    )
    expected_version = ref.version
    expected_pkgver = _version_to_pkgver(expected_version)
    expected_pep440 = _pep440_variants(expected_version)

    for pv in concrete:
        if pv.resolved_format == "pkgbuild":
            matches = pv.version == expected_pkgver
            if not matches and ref.resolved_format == "pyproject":
                pre = re.fullmatch(r"([0-9]+(?:\.[0-9]+)*)(alpha|beta|rc)([0-9]*)", pv.version)
                if pre:
                    base, kind, serial = pre.groups()
                    matches = ref.version in _pep440_variants(f"{base}-{kind}{serial}")
            if not matches:
                raise PreflightError(
                    f"Version mismatch: {pv.path} has pkgver={pv.version!r}, "
                    f"expected {expected_pkgver!r} (from {ref.path}: {ref.version!r})"
                )
        elif pv.resolved_format == "pyproject":
            if pv.version not in expected_pep440:
                raise PreflightError(
                    f"Version mismatch: {pv.path} has version={pv.version!r}, "
                    f"expected {expected_version!r} (from {ref.path})"
                )
        else:
            if pv.version != expected_version:
                raise PreflightError(
                    f"Version mismatch: {pv.path} has version={pv.version!r}, "
                    f"expected {expected_version!r} (from {ref.path})"
                )

    return expected_version, next(iter(pkgvers), expected_pkgver)


def get_head_commit(repo_root: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PreflightError(f"git rev-parse HEAD failed: {proc.stderr.strip()}")
    commit = proc.stdout.strip()
    if not COMMIT_SHA_RE.match(commit):
        raise PreflightError(f"Unexpected git HEAD commit SHA: {commit!r}")
    return commit


def resolve_notes_file(notes_dir: str, tag: str, require_notes: bool, base_dir: Path) -> str:
    rel_notes = Path(notes_dir) / f"{tag}.md"
    full_notes = _resolve_input_path(str(rel_notes), base_dir)
    if full_notes.is_file():
        content = full_notes.read_text(encoding="utf-8").strip()
        if not content:
            if require_notes:
                raise PreflightError(f"Release notes file is empty: {rel_notes.as_posix()}")
            return ""
        return rel_notes.as_posix()
    if require_notes:
        raise PreflightError(f"Required release notes file not found: {rel_notes.as_posix()}")
    return ""


def write_github_outputs(outputs: dict[str, str], output_path: str | None) -> None:
    if not output_path:
        return
    for key, value in outputs.items():
        if "\n" in value or "\r" in value:
            raise PreflightError(f"Refusing to write multiline value for GITHUB_OUTPUT key {key!r}")
    with Path(output_path).open("a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\n")


def _resolve_input_path(raw_path: str, base_dir: Path) -> Path:
    path = Path(raw_path)
    if path.is_absolute():
        return path
    candidate = base_dir / path
    if not candidate.resolve().is_relative_to(base_dir.resolve()):
        raise PreflightError(f"Relative input leaves the repository: {raw_path}")
    return candidate


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Validate release tags and version manifests.")
    parser.add_argument("--tag", default=os.environ.get("INPUT_TAG", ""))
    parser.add_argument("--manifest-path", default=os.environ.get("INPUT_MANIFEST_PATH", ""))
    parser.add_argument(
        "--manifest-format", default=os.environ.get("INPUT_MANIFEST_FORMAT", "auto") or "auto"
    )
    parser.add_argument("--pkgbuild-path", default=os.environ.get("INPUT_PKGBUILD_PATH", ""))
    parser.add_argument(
        "--extra-version-files", default=os.environ.get("INPUT_EXTRA_VERSION_FILES", "")
    )
    parser.add_argument(
        "--notes-dir", default=os.environ.get("INPUT_NOTES_DIR", "release-notes") or "release-notes"
    )
    parser.add_argument(
        "--require-notes", default=os.environ.get("INPUT_REQUIRE_NOTES", "false")
    )
    parser.add_argument(
        "--allow-pkgrel-override",
        default=os.environ.get("INPUT_ALLOW_PKGREL_OVERRIDE", "false"),
    )
    parser.add_argument(
        "--force-ci",
        default=os.environ.get("INPUT_FORCE_CI", "false"),
        help="Force skip-ci=false even on minor, patch, or Arch-only rebuild tags.",
    )
    parser.add_argument(
        "--check-sync",
        action="store_true",
        default=os.environ.get("INPUT_CHECK_SYNC", ""),
        help="Verify configured version files agree with each other without requiring a tag.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory for relative paths and git rev-parse HEAD.",
    )
    parser.add_argument(
        "--github-output",
        default=os.environ.get("GITHUB_OUTPUT", ""),
        help="Path to GITHUB_OUTPUT file.",
    )
    return parser


def run_preflight(args: argparse.Namespace) -> dict[str, str]:
    repo_root = Path(args.repo_root).resolve()
    require_notes = parse_bool(args.require_notes, default=False)
    allow_pkgrel_override = parse_bool(args.allow_pkgrel_override, default=False)
    force_ci = parse_bool(args.force_ci, default=False)
    check_sync = parse_bool(args.check_sync, default=False)

    parsed_sources: list[tuple[ParsedVersion, bool]] = []
    if args.manifest_path.strip():
        manifest_path = _resolve_input_path(args.manifest_path.strip(), repo_root)
        parsed = parse_manifest(manifest_path, args.manifest_format.strip() or "auto")
        parsed_sources.append((parsed, parsed.resolved_format == "pkgbuild"))

    if args.pkgbuild_path.strip():
        pkgbuild_path = _resolve_input_path(args.pkgbuild_path.strip(), repo_root)
        parsed = parse_manifest(pkgbuild_path, "pkgbuild")
        parsed_sources.append((parsed, True))

    for fmt, extra_path in parse_extra_version_files(args.extra_version_files, repo_root):
        parsed = parse_manifest(extra_path, fmt)
        parsed_sources.append((parsed, parsed.resolved_format == "pkgbuild"))

    if check_sync:
        if args.tag.strip():
            raise PreflightError("Do not specify tag together with check-sync")
        synced_version, synced_pkgver = verify_versions_in_sync([pv for pv, _ in parsed_sources])
        if not re.fullmatch(r"[A-Za-z0-9._+]+", synced_pkgver):
            synced_pkgver = ""
        sync_outputs = {"version": synced_version, "pkgver": synced_pkgver}
        write_github_outputs(sync_outputs, args.github_output or None)
        print(
            f"preflight: version sync OK ({len(parsed_sources)} file(s), "
            f"version={synced_version}, pkgver={synced_pkgver})"
        )
        return sync_outputs

    tag = args.tag
    if not tag:
        raise PreflightError("Release tag is required unless --check-sync is specified")

    parsed_tag = parse_tag(tag)
    commit = get_head_commit(repo_root)

    for parsed_ver, check_pkgrel in parsed_sources:
        verify_version_against_tag(
            parsed_ver,
            parsed_tag,
            check_pkgrel=check_pkgrel,
            allow_pkgrel_override=allow_pkgrel_override,
        )

    notes_file = resolve_notes_file(args.notes_dir.strip(), parsed_tag.tag, require_notes, repo_root)

    skip_ci = False if force_ci else parsed_tag.skip_ci

    outputs = {
        "tag": parsed_tag.tag,
        "commit": commit,
        "version": parsed_tag.version,
        "pkgver": parsed_tag.pkgver,
        "pkgrel": parsed_tag.pkgrel,
        "arch-only": "true" if parsed_tag.arch_only else "false",
        "prerelease": "true" if parsed_tag.prerelease else "false",
        "skip-ci": "true" if skip_ci else "false",
        "notes-file": notes_file,
    }
    write_github_outputs(outputs, args.github_output or None)

    print(
        f"preflight: OK tag={outputs['tag']} version={outputs['version']} "
        f"pkgver={outputs['pkgver']} pkgrel={outputs['pkgrel']} "
        f"arch-only={outputs['arch-only']} prerelease={outputs['prerelease']} "
        f"skip-ci={outputs['skip-ci']} commit={outputs['commit'][:12]}"
    )
    return outputs


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        run_preflight(args)
    except PreflightError as exc:
        print(f"preflight: ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
