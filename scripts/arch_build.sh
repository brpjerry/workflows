#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PKGBUILD_DIR="${PKGBUILD_DIR:-packaging/arch}"
OUTPUT_DIR="${OUTPUT_DIR:-dist}"
SOURCE_MODE="${SOURCE_MODE:-archive}"
ARCHIVE_NAME="${ARCHIVE_NAME:-source.tar}"
ARCHIVE_PREFIX="${ARCHIVE_PREFIX:-source}"
PREPARE_CMD="${PREPARE_CMD:-}"
PKGVER="${PKGVER:-}"
PKGREL="${PKGREL:-}"
RELEASE_TAG="${RELEASE_TAG:-}"
AUR_DEPENDS="${AUR_DEPENDS:-}"
MAKEPKG_ENV="${MAKEPKG_ENV:-}"
EXPORT_PATHS="${EXPORT_PATHS:-}"
FREE_DISK_SPACE="${FREE_DISK_SPACE:-false}"
IMAGE="${IMAGE:-docker.io/library/archlinux:base}"
ALLOW_DEBUG="${ALLOW_DEBUG:-false}"
NOCHECK="${NOCHECK:-false}"
CONTAINER_ENGINE="${CONTAINER_ENGINE:-}"

SNAPSHOT_ONLY="false"
STAGING_DIR_ARG=""
REPO_ROOT_ARG=""

usage() {
  cat <<'EOF'
Usage: arch_build.sh [--snapshot-only] [--staging-dir DIR] [--repo-root DIR]

Environment variables control build parameters (see actions/arch-build/action.yml).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --snapshot-only)
      SNAPSHOT_ONLY="true"
      shift
      ;;
    --staging-dir)
      [[ $# -ge 2 ]] || { echo "arch-build: ERROR: --staging-dir requires a value" >&2; exit 1; }
      STAGING_DIR_ARG="$2"
      shift 2
      ;;
    --repo-root)
      [[ $# -ge 2 ]] || { echo "arch-build: ERROR: --repo-root requires a value" >&2; exit 1; }
      REPO_ROOT_ARG="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "arch-build: ERROR: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

fail() {
  echo "arch-build: ERROR: $*" >&2
  exit 1
}

validate_bool() {
  local name="$1"
  local value="$2"
  case "$value" in
    true|false) ;;
    *) fail "${name} must be 'true' or 'false' (got '${value}')" ;;
  esac
}

validate_bool "FREE_DISK_SPACE" "$FREE_DISK_SPACE"
validate_bool "ALLOW_DEBUG" "$ALLOW_DEBUG"
validate_bool "NOCHECK" "$NOCHECK"

case "$SOURCE_MODE" in
  archive|prepare|git-local) ;;
  *) fail "Unsupported SOURCE_MODE '${SOURCE_MODE}' (expected archive, prepare, or git-local)" ;;
esac

if [[ -n "$PKGVER" && ! "$PKGVER" =~ ^[A-Za-z0-9._+]+$ ]]; then
  fail "Invalid PKGVER '${PKGVER}' (must contain only letters, digits, '.', '_', or '+')"
fi

if [[ -n "$PKGREL" && ! "$PKGREL" =~ ^[1-9][0-9]*(\.[0-9]+)?$ ]]; then
  fail "Invalid PKGREL '${PKGREL}' (must be a positive integer or decimal pkgrel)"
fi

if [[ -n "$REPO_ROOT_ARG" ]]; then
  REPO_ROOT="$(cd "$REPO_ROOT_ARG" && pwd)"
else
  REPO_ROOT="$(git rev-parse --show-toplevel)" || fail "Must be run inside a git repository"
fi

# Verify committed HEAD exists and working tree is strictly clean.
COMMIT="$(git -C "$REPO_ROOT" rev-parse --verify HEAD)" || fail "Could not resolve git HEAD"
if [[ ! "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  fail "Unexpected git HEAD commit SHA: '${COMMIT}'"
fi

DIRTY_STATUS="$(git -C "$REPO_ROOT" status --porcelain --untracked-files=normal --ignore-submodules=none)"
if [[ -n "$DIRTY_STATUS" ]]; then
  echo "arch-build: ERROR: working tree is dirty; commit or clean changes before building:" >&2
  printf '%s\n' "$DIRTY_STATUS" >&2
  exit 1
fi

SOURCE_DATE_EPOCH="$(git -C "$REPO_ROOT" log -1 --format=%ct "$COMMIT")"
if [[ ! "$SOURCE_DATE_EPOCH" =~ ^[0-9]+$ ]]; then
  fail "Could not determine SOURCE_DATE_EPOCH from ${COMMIT}"
fi

WORK_ROOT="$(mktemp -d)"
cleanup() {
  rm -rf "$WORK_ROOT"
}
trap cleanup EXIT

if [[ -n "$STAGING_DIR_ARG" ]]; then
  mkdir -p "$STAGING_DIR_ARG"
  STAGING_DIR="$(cd "$STAGING_DIR_ARG" && pwd -P)"
  first_entry="$(find "$STAGING_DIR" -mindepth 1 -maxdepth 1 -printf x -quit)"
  [[ -z "$first_entry" ]] || fail "Staging directory must be empty: ${STAGING_DIR}"
else
  STAGING_DIR="${WORK_ROOT}/staging"
  mkdir -p "$STAGING_DIR"
fi

CONFIG_DIR="${WORK_ROOT}/config"
mkdir -p "$CONFIG_DIR"

stage_pkgbuild_files() {
  local src_dir="$1"
  local dst_dir="$2"
  local skip_archive="$3"
  local repo_real src_real prefix entry meta mode base

  [[ -d "$src_dir" ]] || fail "PKGBUILD directory not found: ${src_dir}"
  repo_real="$(cd "$REPO_ROOT" && pwd -P)"
  src_real="$(realpath -m -- "$src_dir")"
  [[ "$src_real" == "$repo_real" || "$src_real" == "${repo_real%/}/"* ]] || fail "PKGBUILD directory escapes repository: ${src_dir}"
  [[ "$(git -C "$src_real" rev-parse --show-toplevel)" == "$repo_real" ]] || fail "PKGBUILD directory belongs to a different Git worktree: ${src_dir}"

  prefix="$(git -C "$src_real" rev-parse --show-prefix)"
  git -C "$REPO_ROOT" ls-tree -z "${COMMIT}:${prefix%/}" > "${WORK_ROOT}/recipe-tree" || fail "Could not read committed recipe tree for ${src_dir}"
  while IFS= read -r -d '' entry; do
    meta="${entry%%$'\t'*}"
    base="${entry#*$'\t'}"
    mode="${meta%% *}"
    [[ "$mode" == 100644 || "$mode" == 100755 ]] || continue
    case "$base" in
      .*|"$skip_archive"|*.sh|*.py|namcap-ignore.txt|*.md|README*|*.pkg.tar.zst)
        continue
        ;;
    esac
    git -C "$REPO_ROOT" cat-file blob "${meta##* }" > "${dst_dir}/${base}"
    chmod "${mode#100}" "${dst_dir}/${base}"
  done < "${WORK_ROOT}/recipe-tree"
  [[ -f "${dst_dir}/PKGBUILD" ]] || fail "Expected a committed regular PKGBUILD in ${src_dir}"
}

stamp_pkgbuild_versions() {
  local pkgbuild_file="$1"
  local tmp_file

  if [[ -n "$PKGVER" ]]; then
    tmp_file="${WORK_ROOT}/PKGBUILD.pkgver"
    awk -v val="$PKGVER" '
      {
        gsub(/@VERSION@/, val)
        gsub(/@PKGVER@/, val)
        if (match($0, /^pkgver=("[^"\\]*"|\047[^\047]*\047|[A-Za-z0-9._+@${}:-]*)/)) {
          rest = substr($0, RLENGTH + 1)
          if (rest == "" || rest ~ /^[[:blank:];&|<>]/) $0 = "pkgver=" val rest
        }
        print
      }
    ' "$pkgbuild_file" > "$tmp_file"
    mv "$tmp_file" "$pkgbuild_file"
  fi

  if [[ -n "$PKGREL" ]]; then
    tmp_file="${WORK_ROOT}/PKGBUILD.pkgrel"
    awk -v val="$PKGREL" '
      {
        gsub(/@PKGREL@/, val)
        if (match($0, /^pkgrel=("[^"\\]*"|\047[^\047]*\047|[A-Za-z0-9._+@${}:-]*)/)) {
          rest = substr($0, RLENGTH + 1)
          if (rest == "" || rest ~ /^[[:blank:];&|<>]/) $0 = "pkgrel=" val rest
        }
        print
      }
    ' "$pkgbuild_file" > "$tmp_file"
    mv "$tmp_file" "$pkgbuild_file"
  fi
}

replace_first_skip_sha256() {
  local pkgbuild_file="$1"
  local sha="$2"
  local tmp_file="${WORK_ROOT}/PKGBUILD.sha256"
  local status=0

  awk -v sha="$sha" -v sq="'" '
    BEGIN {
      in_sums = 0
      replaced = 0
    }
    {
      code = $0
      sub(/#.*/, "", code)

      if (!in_sums && code ~ /^sha256sums(_[A-Za-z0-9_]+)?=\(/) {
        in_sums = 1
      }

      entries = code
      sub(/\).*/, ")", entries)
      if (in_sums && !replaced && match(entries, /(^|[(\t ]|\[0\]=)(SKIP|"SKIP"|\047SKIP\047)([)\t ]|$)/)) {
        pre = substr($0, 1, RSTART - 1)
        token = substr($0, RSTART, RLENGTH)
        post = substr($0, RSTART + RLENGTH)
        sub(/["\047]?SKIP["\047]?/, sq sha sq, token)
        $0 = pre token post
        replaced = 1
      }

      if (in_sums && code ~ /\)/) {
        in_sums = 0
      }

      print
    }
    END {
      if (!replaced) {
        exit 2
      }
    }
  ' "$pkgbuild_file" > "$tmp_file" || status=$?

  if [[ "$status" -ne 0 ]]; then
    fail "Could not find a 'SKIP' entry in sha256sums=(...) of ${pkgbuild_file} to replace with ${sha}"
  fi

  mv "$tmp_file" "$pkgbuild_file"

  if ! grep -qF "'${sha}'" "$pkgbuild_file"; then
    fail "Verification failed: expected SHA-256 '${sha}' was not found in staged PKGBUILD"
  fi
}

build_deterministic_archive() {
  local dst_archive="$1"
  local clean_prefix="${ARCHIVE_PREFIX#/}"
  clean_prefix="${clean_prefix%/}"

  if [[ -z "$clean_prefix" || "$clean_prefix" == *".."* ]]; then
    fail "Invalid ARCHIVE_PREFIX '${ARCHIVE_PREFIX}'"
  fi
  if [[ "$ARCHIVE_NAME" == *"/"* || "$ARCHIVE_NAME" == *".."* || -z "$ARCHIVE_NAME" ]]; then
    fail "Invalid ARCHIVE_NAME '${ARCHIVE_NAME}'"
  fi

  local raw_tar="${WORK_ROOT}/raw.tar"
  local rev_dir="${WORK_ROOT}/rev"
  mkdir -p "${rev_dir}/${clean_prefix}"
  printf '%s\n' "$COMMIT" > "${rev_dir}/${clean_prefix}/.source-revision"
  chmod 0644 "${rev_dir}/${clean_prefix}/.source-revision"

  git -C "$REPO_ROOT" archive --format=tar --prefix="${clean_prefix}/" "$COMMIT" > "$raw_tar"
  tar \
    --append \
    --file="$raw_tar" \
    --directory="$rev_dir" \
    --mtime="@${SOURCE_DATE_EPOCH}" \
    --owner=0 \
    --group=0 \
    --numeric-owner \
    --mode='u=rw,go=r' \
    --pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime \
    "${clean_prefix}/.source-revision"

  case "$ARCHIVE_NAME" in
    *.tar.gz|*.tgz)
      gzip -n -c "$raw_tar" > "$dst_archive"
      ;;
    *)
      cp "$raw_tar" "$dst_archive"
      ;;
  esac
  chmod 0644 "$dst_archive"
}

write_aur_depends_config() {
  local out_file="${CONFIG_DIR}/aur-depends.txt"
  : > "$out_file"

  local line token bare
  local -a tokens=()
  if [[ -n "$AUR_DEPENDS" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      line="${line%%#*}"
      read -r -a tokens <<< "$line"
      for token in "${tokens[@]}"; do
        bare="${token%%[<>=]*}"
        [[ -n "$bare" ]] && printf '%s\n' "$bare" >> "$out_file"
      done
    done <<< "$AUR_DEPENDS"
  fi

  if [[ -s "$out_file" ]]; then
    sort -u "$out_file" -o "$out_file"
  fi
}

write_makepkg_env_config() {
  local out_file="${CONFIG_DIR}/makepkg.env"
  : > "$out_file"

  local has_source="false"
  local has_ref="false"
  local line key

  if [[ -n "$MAKEPKG_ENV" ]]; then
    while IFS= read -r line; do
      # Skip blank lines and comment lines.
      [[ "$line" =~ ^[[:space:]]*$ ]] && continue
      [[ "$line" =~ ^[[:space:]]*# ]] && continue
      if [[ ! "$line" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]]; then
        fail "Invalid MAKEPKG_ENV entry (expected KEY=VALUE): ${line}"
      fi
      key="${line%%=*}"
      [[ "$key" == "_source" ]] && has_source="true"
      [[ "$key" == "_ref" ]] && has_ref="true"
      printf '%s\n' "$line" >> "$out_file"
    done <<< "$MAKEPKG_ENV"
  fi

  if [[ "$SOURCE_MODE" == "git-local" ]]; then
    if [[ "$has_source" == "false" ]]; then
      printf '_source=git+file:///repo\n' >> "$out_file"
    fi
    if [[ "$has_ref" == "false" ]]; then
      printf '_ref=commit=%s\n' "$COMMIT" >> "$out_file"
    fi
  fi
}

write_export_paths_config() {
  local out_file="${CONFIG_DIR}/export-paths.txt"
  : > "$out_file"

  local line src dst
  if [[ -n "$EXPORT_PATHS" ]]; then
    while IFS= read -r line; do
      [[ "$line" =~ ^[[:space:]]*$ ]] && continue
      [[ "$line" =~ ^[[:space:]]*# ]] && continue
      if [[ "$line" != *:* ]]; then
        fail "Invalid EXPORT_PATHS entry (expected container_src:host_rel_dst): ${line}"
      fi
      src="${line%%:*}"
      dst="${line#*:}"
      if [[ -z "$src" || -z "$dst" ]]; then
        fail "Invalid EXPORT_PATHS entry (empty src or dst): ${line}"
      fi
      if [[ "$dst" == /* || "$dst" == ".." || "$dst" == "../"* || "$dst" == *"/.." || "$dst" == *"/../"* ]]; then
        fail "Invalid EXPORT_PATHS destination (must be a safe relative path): ${dst}"
      fi
      printf '%s:%s\n' "$src" "$dst" >> "$out_file"
    done <<< "$EXPORT_PATHS"
  fi
}

write_aur_depends_config
write_makepkg_env_config
write_export_paths_config

REPO_MOUNT_DIR=""
MOUNT_STAGING="false"

case "$SOURCE_MODE" in
  archive)
    stage_pkgbuild_files "${REPO_ROOT}/${PKGBUILD_DIR}" "$STAGING_DIR" "$ARCHIVE_NAME"
    build_deterministic_archive "${STAGING_DIR}/${ARCHIVE_NAME}"
    ARCHIVE_SHA256="$(sha256sum "${STAGING_DIR}/${ARCHIVE_NAME}" | awk '{print $1}')"
    replace_first_skip_sha256 "${STAGING_DIR}/PKGBUILD" "$ARCHIVE_SHA256"
    stamp_pkgbuild_versions "${STAGING_DIR}/PKGBUILD"
    MOUNT_STAGING="true"
    echo "arch-build: staged archive=${ARCHIVE_NAME} sha256=${ARCHIVE_SHA256} commit=${COMMIT:0:12}"
    ;;
  prepare)
    [[ -n "$PREPARE_CMD" ]] || fail "PREPARE_CMD is required when SOURCE_MODE=prepare"
    REPO_MOUNT_DIR="${WORK_ROOT}/repo"
    if [[ "$SNAPSHOT_ONLY" == "true" ]]; then
      REPO_MOUNT_DIR="${STAGING_DIR}/repo"
    fi
    mkdir -p "$REPO_MOUNT_DIR"
    git -C "$REPO_ROOT" archive --format=tar "$COMMIT" | tar -xf - -C "$REPO_MOUNT_DIR"
    rm -f -- "${REPO_MOUNT_DIR}/.source-revision"
    printf '%s\n' "$COMMIT" > "${REPO_MOUNT_DIR}/.source-revision"
    chmod -R a+rX "$REPO_MOUNT_DIR"
    echo "arch-build: exported clean repo tree for prepare-cmd commit=${COMMIT:0:12}"
    ;;
  git-local)
    REPO_MOUNT_DIR="${WORK_ROOT}/repo"
    if [[ "$SNAPSHOT_ONLY" == "true" ]]; then
      REPO_MOUNT_DIR="${STAGING_DIR}/repo"
    fi
    git clone --no-local --quiet "$REPO_ROOT" "$REPO_MOUNT_DIR"
    git -C "$REPO_MOUNT_DIR" remote remove origin
    git -C "$REPO_MOUNT_DIR" checkout --quiet --detach "$COMMIT"
    chmod -R a+rX "$REPO_MOUNT_DIR"
    if [[ -z "$PREPARE_CMD" ]]; then
      stage_pkgbuild_files "${REPO_ROOT}/${PKGBUILD_DIR}" "$STAGING_DIR" ""
      stamp_pkgbuild_versions "${STAGING_DIR}/PKGBUILD"
      MOUNT_STAGING="true"
    fi
    echo "arch-build: prepared clean git-local clone commit=${COMMIT:0:12}"
    ;;
esac

if [[ "$SNAPSHOT_ONLY" == "true" ]]; then
  echo "arch-build: --snapshot-only complete (${STAGING_DIR})"
  exit 0
fi

mkdir -p "$OUTPUT_DIR"
OUTPUT_ABS="$(cd "$OUTPUT_DIR" && pwd -P)"
first_output="$(find "$OUTPUT_ABS" -mindepth 1 -maxdepth 1 -printf x -quit)"
[[ -z "$first_output" ]] || fail "Use an empty output directory for each build: ${OUTPUT_ABS}"

if [[ -z "$CONTAINER_ENGINE" ]]; then
  if command -v docker >/dev/null 2>&1; then
    CONTAINER_ENGINE="docker"
  elif command -v podman >/dev/null 2>&1; then
    CONTAINER_ENGINE="podman"
  else
    fail "Neither docker nor podman found in PATH"
  fi
fi

if [[ "$FREE_DISK_SPACE" == "true" ]]; then
  echo "arch-build: freeing host runner disk space"
  free_targets=(
    /usr/share/dotnet
    /usr/local/lib/android
    /opt/ghc
    /opt/hostedtoolcache
    /usr/local/share/boost
  )
  if command -v sudo >/dev/null 2>&1; then
    sudo rm -rf "${free_targets[@]}"
  else
    rm -rf "${free_targets[@]}"
  fi
fi

CHOWN_OUTPUT="false"
if [[ "$CONTAINER_ENGINE" == "docker" ]]; then
  CHOWN_OUTPUT="true"
fi

run_args=(
  run --rm
  -v "${SCRIPT_DIR}/container_build.sh:/scripts/container_build.sh:ro"
  -v "${CONFIG_DIR}:/config:ro"
  -v "${OUTPUT_ABS}:/output"
  -e "SOURCE_MODE=${SOURCE_MODE}"
  -e "PREPARE_CMD=${PREPARE_CMD}"
  -e "PKGBUILD_DIR=${PKGBUILD_DIR}"
  -e "PKGVER=${PKGVER}"
  -e "PKGREL=${PKGREL}"
  -e "RELEASE_TAG=${RELEASE_TAG}"
  -e "SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH}"
  -e "SOURCE_REVISION=${COMMIT}"
  -e "ALLOW_DEBUG=${ALLOW_DEBUG}"
  -e "NOCHECK=${NOCHECK}"
  -e "CHOWN_OUTPUT=${CHOWN_OUTPUT}"
  -e "HOST_UID=$(id -u)"
  -e "HOST_GID=$(id -g)"
)

if [[ "$MOUNT_STAGING" == "true" ]]; then
  chmod -R a+rX "$STAGING_DIR"
  run_args+=(-v "${STAGING_DIR}:/staging:ro")
fi

if [[ -n "$REPO_MOUNT_DIR" ]]; then
  run_args+=(-v "${REPO_MOUNT_DIR}:/repo:ro")
fi

run_args+=("$IMAGE" /bin/bash /scripts/container_build.sh)

echo "arch-build: running container build via ${CONTAINER_ENGINE} (${IMAGE})"
"$CONTAINER_ENGINE" "${run_args[@]}"
