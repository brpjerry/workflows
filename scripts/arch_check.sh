#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PACKAGES_DIR="${PACKAGES_DIR:-dist}"
PACKAGES="${PACKAGES:-}"
CHECK_SCRIPT="${CHECK_SCRIPT:-packaging/arch/check.sh}"
CHECK_FILES_DIR="${CHECK_FILES_DIR:-}"
ASSUME_INSTALLED="${ASSUME_INSTALLED:-}"
PRE_INSTALL_PACKAGES="${PRE_INSTALL_PACKAGES:-}"
NAMCAP_IGNORE="${NAMCAP_IGNORE:-packaging/arch/namcap-ignore.txt}"
RUN_NAMCAP="${RUN_NAMCAP:-true}"
CHECK_LICENSE="${CHECK_LICENSE:-true}"
CHECK_SOURCE_REVISION="${CHECK_SOURCE_REVISION:-false}"
IMAGE="${IMAGE:-docker.io/library/archlinux:base}"
CONTAINER_ENGINE="${CONTAINER_ENGINE:-}"

fail() {
  echo "arch-check: ERROR: $*" >&2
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

validate_bool "RUN_NAMCAP" "$RUN_NAMCAP"
validate_bool "CHECK_LICENSE" "$CHECK_LICENSE"
validate_bool "CHECK_SOURCE_REVISION" "$CHECK_SOURCE_REVISION"

workspace="$(pwd -P)"

resolve_input_path() {
  local raw="$1"
  local resolved
  resolved="$(realpath -m -- "$raw")"
  if [[ "$raw" != /* ]]; then
    [[ "$resolved" == "$workspace" || "$resolved" == "${workspace%/}/"* ]] || fail "Relative input leaves the workspace: ${raw}"
  fi
  printf '%s\n' "$resolved"
}

PACKAGES_ABS="$(resolve_input_path "$PACKAGES_DIR")"
[[ -d "$PACKAGES_ABS" ]] || fail "PACKAGES_DIR does not exist: ${PACKAGES_DIR}"

AUR_DEPENDS_ABS="$(resolve_input_path "packaging/arch/aur-depends")"

NAMCAP_IGNORE_ABS=""
if [[ -n "$NAMCAP_IGNORE" ]]; then
  NAMCAP_IGNORE_ABS="$(resolve_input_path "$NAMCAP_IGNORE")"
fi

CHECK_SCRIPT_ABS=""
if [[ -n "$CHECK_SCRIPT" && "$CHECK_SCRIPT" != "none" ]]; then
  CHECK_SCRIPT_RESOLVED="$(resolve_input_path "$CHECK_SCRIPT")"
  if [[ -f "$CHECK_SCRIPT_RESOLVED" ]]; then
    CHECK_SCRIPT_ABS="$CHECK_SCRIPT_RESOLVED"
  elif [[ "$CHECK_SCRIPT" != "packaging/arch/check.sh" ]]; then
    fail "Explicit CHECK_SCRIPT file not found: ${CHECK_SCRIPT}"
  else
    echo "arch-check: default check script '${CHECK_SCRIPT}' not found; skipping custom check script"
  fi
fi

CHECK_FILES_ABS=""
if [[ -n "$CHECK_FILES_DIR" ]]; then
  CHECK_FILES_ABS="$(resolve_input_path "$CHECK_FILES_DIR")"
  [[ -d "$CHECK_FILES_ABS" ]] || fail "CHECK_FILES_DIR does not exist: ${CHECK_FILES_DIR}"
fi

WORK_ROOT="$(mktemp -d)"
cleanup() {
  rm -rf "$WORK_ROOT"
}
trap cleanup EXIT

CONFIG_DIR="${WORK_ROOT}/config"
mkdir -p "$CONFIG_DIR"

# Collect --assume-installed entries from explicit input and packaging/arch/aur-depends.
ASSUME_FILE="${CONFIG_DIR}/assume-installed.txt"
: > "$ASSUME_FILE"

append_assume_entries() {
  local line token
  local -a tokens=()
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%%#*}"
    read -r -a tokens <<< "$line"
    for token in "${tokens[@]}"; do
      [[ -n "$token" ]] && printf '%s\n' "$token" >> "$ASSUME_FILE"
    done
  done
}

if [[ -n "$ASSUME_INSTALLED" ]]; then
  append_assume_entries <<< "$ASSUME_INSTALLED"
fi

if [[ -f "$AUR_DEPENDS_ABS" ]]; then
  append_assume_entries < "$AUR_DEPENDS_ABS"
fi

if [[ -s "$ASSUME_FILE" ]]; then
  sort -u "$ASSUME_FILE" -o "$ASSUME_FILE"
fi

# Copy namcap-ignore file into config if present.
if [[ -n "$NAMCAP_IGNORE_ABS" ]]; then
  if [[ -f "$NAMCAP_IGNORE_ABS" ]]; then
    cp "$NAMCAP_IGNORE_ABS" "${CONFIG_DIR}/namcap-ignore.txt"
  elif [[ "$NAMCAP_IGNORE" != "packaging/arch/namcap-ignore.txt" ]]; then
    fail "Explicit NAMCAP_IGNORE file not found: ${NAMCAP_IGNORE}"
  fi
fi

if [[ -z "$CONTAINER_ENGINE" ]]; then
  if command -v docker >/dev/null 2>&1; then
    CONTAINER_ENGINE="docker"
  elif command -v podman >/dev/null 2>&1; then
    CONTAINER_ENGINE="podman"
  else
    fail "Neither docker nor podman found in PATH"
  fi
fi

chmod -R a+rX "$CONFIG_DIR"

run_args=(
  run --rm
  -v "${SCRIPT_DIR}/container_check.sh:/scripts/container_check.sh:ro"
  -v "${CONFIG_DIR}:/config:ro"
  -v "${PACKAGES_ABS}:/packages:ro"
  -e "PACKAGES=${PACKAGES}"
  -e "PRE_INSTALL_PACKAGES=${PRE_INSTALL_PACKAGES}"
  -e "RUN_NAMCAP=${RUN_NAMCAP}"
  -e "CHECK_LICENSE=${CHECK_LICENSE}"
  -e "CHECK_SOURCE_REVISION=${CHECK_SOURCE_REVISION}"
)

if [[ -n "$CHECK_SCRIPT_ABS" ]]; then
  run_args+=(-v "${CHECK_SCRIPT_ABS}:/checks/check.sh:ro")
fi

if [[ -n "$CHECK_FILES_ABS" ]]; then
  run_args+=(-v "${CHECK_FILES_ABS}:/repo:ro")
fi

run_args+=("$IMAGE" /bin/bash /scripts/container_check.sh)

echo "arch-check: running fresh container verification via ${CONTAINER_ENGINE} (${IMAGE})"
"$CONTAINER_ENGINE" "${run_args[@]}"
