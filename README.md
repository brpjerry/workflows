# workflows

Shared GitHub Actions reusable workflows, composite actions, and helper scripts for Arch Linux and cross-platform packaging and releases across `brpjerry/*` repositories.

Pin consumers to a full 40-character commit SHA from this repository:

```yaml
uses: brpjerry/workflows/.github/workflows/<workflow>.yml@<40-char-commit-sha>
# or for custom job layouts:
uses: brpjerry/workflows/actions/<action>@<40-char-commit-sha>
```

## Reusable Workflows

Each reusable workflow fetches its scripts from `job.workflow_repository` at `job.workflow_sha` into `${{ runner.temp }}`. The toolkit repository must allow anonymous HTTPS fetches. Consumers pin the toolkit once in `uses:`.

- **`.github/workflows/arch-package.yml`**: Checks out the caller repo, optionally runs version-sync (`preflight.py --check-sync`), lints `check-script` with `shellcheck`, optionally derives a CI snapshot `pkgver`, runs `arch_build.sh` (supporting `nocheck: true` to pass `--nocheck` to `makepkg`) and `arch_check.sh`, and uploads `.pkg.tar.zst` packages (plus optional CI `SHA256SUMS` and separate extra artifacts). Emits `outputs.commit`.
- **`.github/workflows/release-preflight.yml`**: Checks out the triggering tag commit (`github.sha` on tag push, `refs/tags/<dispatch-tag>` on `workflow_dispatch`), validates tag/manifest/PKGBUILD/notes via `preflight.py`, optionally rejects Arch-only rebuild tags (`reject-arch-only: true`) or forces full CI (`force-ci: true`), gates `skip-ci=true` releases by default (`require-ci-passed: 'auto'`) on a passing CI run on the tagged commit or the merged PR that produced it (requires `actions: read` and `pull-requests: read` permissions on the calling workflow), and emits `tag`, `commit`, `version`, `pkgver`, `pkgrel`, `arch-only`, `prerelease`, `skip-ci`, and `notes-file`.
- **`.github/workflows/release-publish.yml`** downloads artifacts matching `artifact-pattern` (default `release-*`) into separate directories under `${{ runner.temp }}/release-assets`. It serializes publication per tag and can leave a verified draft. Grant `contents: write` to the calling job.

## Actions

### 1. `actions/preflight`

Validates release tags, checks version alignment across project manifests and static `PKGBUILD`s, locates optional release notes, and emits normalized release metadata. The action and standalone script require Python 3.11 or later on `PATH` as `python3`.

**Supported tag forms**

`X.Y.Z` below stands for one or more dot-separated numeric components.
- Normal release: `vX.Y.Z` (`pkgver=X.Y.Z`, `pkgrel=1`, `arch-only=false`, `prerelease=false`)
- Arch-only rebuild: `vX.Y.Z-N` where `N >= 2` (`pkgver=X.Y.Z`, `pkgrel=N`, `arch-only=true`, `prerelease=false`; `-0` and `-1` are rejected)
- Prerelease: `vX.Y.Z-(alpha|beta|rc)[.N|N]` (`pkgver=X.Y.Z<pre-without-dots>`, `pkgrel=1`, `arch-only=false`, `prerelease=true`)

**Supported manifest formats** (`manifest-format` and `extra-version-files`)
`auto`, `cargo-workspace`, `cargo-package`, `pyproject`, `pkgbuild`, `cmake-mv`, `package-json`, `tauri-conf`, `plain`.

**Inputs**
- `tag` (default `''`): Release tag (required unless `check-sync` is `'true'`).
- `check-sync` (default `'false'`) verifies version agreement without a tag. It outputs `version` and an Arch-compatible `pkgver`. The latter is empty when the synced version has no supported Arch spelling.
- `manifest-path` (default `''`): Path to primary version manifest.
- `manifest-format` (default `'auto'`): Manifest format override.
- `pkgbuild-path` (default `''`): Path to static `PKGBUILD` (`@VERSION@` templates are skipped).
- `extra-version-files` (default `''`): Newline-separated `<format>:<path>` entries.
- `notes-dir` (default `'release-notes'`): Directory checked for `<notes-dir>/<tag>.md`.
- `require-notes` (default `'false'`): Fail if `<notes-dir>/<tag>.md` is missing or empty.
- `allow-pkgrel-override` (default `'false'`): Permit `pkgrel=1` in static `PKGBUILD` on Arch-only rebuild tags `vX.Y.Z-N` when `arch-build` stamps `pkgrel`.
- `force-ci` (default `'false'`): Force `skip-ci=false` even on minor, patch, or Arch-only rebuild tags.
- `require-ci-passed` (default `'false'` in the composite action, `'auto'` in `release-preflight.yml`): Verify `ci-workflow` passed on the tagged commit or the merged PR (`merge_commit_sha == commit`) that produced it. `'auto'` enforces the gate whenever `skip-ci` is `'true'`, `'true'` always enforces it, and `'false'` disables it.
- `ci-workflow` (default `'.github/workflows/ci.yml'`): Repo-relative workflow path required by `require-ci-passed`.

**Outputs**
`tag`, `commit`, `version`, `pkgver`, `pkgrel`, `arch-only`, `prerelease`, `skip-ci`, `notes-file`. (`skip-ci` is `'true'` for minor/patch releases where any component after the major number is non-zero and for Arch-only `-pkgrel` rebuilds, and `'false'` for major `vX.0.0` releases, prereleases, or whenever `force-ci` is `'true'`.)

**Example**
```yaml
- name: Preflight
  id: preflight
  uses: brpjerry/workflows/actions/preflight@<commit-sha>
  with:
    tag: ${{ github.ref_name }}
    manifest-path: Cargo.toml
    pkgbuild-path: packaging/arch/PKGBUILD
    allow-pkgrel-override: 'true'
```

`scripts/preflight.py` also supports `--check-sync` for PR CI workflows to verify that `manifest-path`, `pkgbuild-path`, and `extra-version-files` stay aligned without requiring a git tag.

---

### 2. `actions/arch-build`

Builds Arch Linux `.pkg.tar.zst` packages inside `docker.io/library/archlinux:base`. Archive mode produces a deterministic source tarball. Final packages depend on the Arch packages available at build time. Set `CONTAINER_ENGINE=podman` for local Podman builds. The host build script needs GNU `find` and GNU `realpath` on `PATH`.

- Refuses dirty git working trees before staging and requires an empty `output-dir` for each build.
- `source-mode: archive` (default): exports committed `HEAD` via `git archive`, injects deterministic `.source-revision` using `SOURCE_DATE_EPOCH`, stages committed non-script sidecar files from `pkgbuild-dir`, replaces the first `'SKIP'` entry in `sha256sums=(...)` with the computed SHA-256, and verifies replacement.
- `source-mode: prepare`: mounts a clean exported repository tree read-only at `/repo` and runs `prepare-cmd` inside the Arch container (receiving `RELEASE_TAG`, `PKGBUILD_PKGREL`, `PKGBUILD_PKGVER`, `SOURCE_REVISION`, and `SOURCE_DATE_EPOCH`). When `pkgver` or `pkgrel` inputs are supplied, `container_build.sh` also stamps them onto `/build/PKGBUILD` after `prepare-cmd` completes so repository prepare scripts do not need to re-implement tag/prerelease/rebuild parsing.
- `source-mode: git-local`: mounts a clean credential-free local git clone at `/repo:ro` and passes `_source=git+file:///repo` and `_ref=commit=<HEAD>` (optionally running `prepare-cmd`).
- Direct recipe staging copies Git blob contents. For Git LFS sidecars, those contents are pointer files. Use `prepare-cmd` to materialize and verify the referenced objects in `/build` before packaging.
- Excludes dependencies listed in the `aur-depends` input, `<pkgbuild-dir>/aur-depends`, or the prepared `/build/aur-depends` file when resolving repository dependencies.
- Refuses `*-debug-*.pkg.tar.zst` packages unless `allow-debug: 'true'`.
- Supports `nocheck: 'true'` to pass `--nocheck` to `makepkg` (skipping `check()` and `checkdepends` installation).
- Verifies `.PKGINFO` `pkgver` against `pkgver`/`pkgrel` inputs when supplied.

**Example**
```yaml
- name: Build Arch package
  uses: brpjerry/workflows/actions/arch-build@<commit-sha>
  with:
    pkgbuild-dir: packaging/arch
    output-dir: dist
    pkgver: ${{ needs.preflight.outputs.pkgver }}
    pkgrel: ${{ needs.preflight.outputs.pkgrel }}
```

---

### 3. `actions/arch-check`

Installs and verifies built `.pkg.tar.zst` packages inside a **fresh** `docker.io/library/archlinux:base` container with zero workspace leakage by default. The host check script needs GNU `realpath` on `PATH`.

1. Validates `.PKGINFO` `license` fields (rejecting missing, empty, `unknown`, or bare `custom`).
2. Installs packages via `pacman -U` (with `--assume-installed` from input and `packaging/arch/aur-depends` if present) **before** installing check tools so runtime `depends` are strictly verified.
3. Verifies file integrity via `pacman -Qkk` (with `NoExtract` overridden for tested package docs).
4. Optionally validates `/usr/share/doc/<pkgname>/source-revision` contains a 40-char commit SHA (`check-source-revision: 'true'`).
5. Runs `check-script` (when configured and not `'none'`) as an unprivileged `tester` user from `/tmp` and checks for unexpected files in `/root` **before** installing check tooling so tools cannot mask undeclared runtime dependencies.
6. Installs and runs `namcap` (filtering regexes in `namcap-ignore` and failing on any remaining ` E: ` error or tool failure), `desktop-file-validate` for installed `.desktop` files, and `systemd-analyze verify` plus dependency-link checks (`*.wants`, `*.requires`, `*.upholds`) for installed systemd units.

**Example**
```yaml
- name: Verify Arch package
  uses: brpjerry/workflows/actions/arch-check@<commit-sha>
  with:
    packages-dir: dist
    check-script: packaging/arch/check.sh
    check-source-revision: 'true'
```

---

### 4. `actions/publish-release`

Protect release tags from updates and give each tag one release writer. Set the following concurrency group on every job that publishes that tag, including jobs in other workflows in the repository:

```yaml
concurrency:
  group: publish-${{ needs.preflight.outputs.tag }}
  cancel-in-progress: false
```

The action stages assets on a draft and verifies their digests before publication:

1. Walks `files-dir`, skips directory symlinks, and fails on directory enumeration errors or candidate file symlinks that resolve outside `files-dir`. It ignores any pre-existing `SHA256SUMS`, rejects duplicate basenames, empty sets, `.db`/`.files` pacman repo databases, and `*-debug-*.pkg.tar.zst` (unless `allow-debug: 'true'`), and generates one unified sorted `SHA256SUMS` ending with `# commit: <commit>`.
2. Verifies the remote GitHub tag ref (peeling annotated tags up to 4 hops) resolves to `commit`.
3. Refuses duplicate or already-published releases; resumes an existing draft only if `target_commitish == commit` (updating requested title, prerelease flag, and notes file if supplied), otherwise creates a new draft with `--verify-tag`.
4. Uploads all assets and `SHA256SUMS` with `--clobber`.
5. Fetches the draft release by ID, verifies the exact asset set, every asset's `sha256:` digest, unchanged draft identity, and unchanged remote tag ref before flipping `draft=false` (unless `draft-only: 'true'`). Pass `mark-latest: 'false'` on Arch-only `pkgrel` rebuilds so `releases/latest` remains on the full cross-platform release.

**Example**
```yaml
- name: Publish release
  uses: brpjerry/workflows/actions/publish-release@<commit-sha>
  with:
    tag: ${{ needs.preflight.outputs.tag }}
    commit: ${{ needs.preflight.outputs.commit }}
    title: my-app ${{ needs.preflight.outputs.tag }}
    files-dir: artifacts
    notes-file: ${{ needs.preflight.outputs.notes-file }}
    prerelease: ${{ needs.preflight.outputs.prerelease }}
    mark-latest: ${{ needs.preflight.outputs.arch-only != 'true' }}
    github-token: ${{ secrets.GITHUB_TOKEN }}
```

## Development

```bash
shellcheck scripts/*.sh tests/fixtures/hello-pkg/*.sh
python3 -m unittest discover -s tests -v
```
