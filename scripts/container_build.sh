#!/usr/bin/env bash
set -euo pipefail

fail() {
  echo "container-build: ERROR: $*" >&2
  exit 1
}

NOCHECK="${NOCHECK:-false}"
case "$NOCHECK" in
  true|false) ;;
  *) fail "NOCHECK must be 'true' or 'false' (got '${NOCHECK}')" ;;
esac

makepkg_extra_args=()
if [[ "$NOCHECK" == "true" ]]; then
  makepkg_extra_args+=(--nocheck)
fi

base_pkgs=(base-devel git)
if [[ -n "${PREPARE_CMD:-}" ]]; then
  base_pkgs+=(python)
fi

echo "container-build: updating Arch container and installing ${base_pkgs[*]}"
pacman -Syu --noconfirm --needed "${base_pkgs[@]}"

if ! id -u builder >/dev/null 2>&1; then
  useradd --create-home builder
fi
printf 'builder ALL=(ALL) NOPASSWD: /usr/bin/pacman\n' > /etc/sudoers.d/builder
chmod 0440 /etc/sudoers.d/builder

git config --global --add safe.directory '*'
runuser -u builder -- git config --global --add safe.directory '*'

mkdir -p /build
if [[ -d /staging ]]; then
  cp -a /staging/. /build/
fi
chown -R builder:builder /build

makepkg_env_args=(
  "SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH}"
  "MAKEFLAGS=-j$(nproc)"
)
if [[ -s /config/makepkg.env ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -n "$line" ]] && makepkg_env_args+=("$line")
  done < /config/makepkg.env
fi

if [[ -n "${PREPARE_CMD:-}" ]]; then
  prepare_env_args=("${makepkg_env_args[@]}")
  [[ -n "${SOURCE_REVISION:-}" ]] && prepare_env_args+=("SOURCE_REVISION=${SOURCE_REVISION}")
  [[ -n "${RELEASE_TAG:-}" ]] && prepare_env_args+=("RELEASE_TAG=${RELEASE_TAG}")
  [[ -n "${PKGREL:-}" ]] && prepare_env_args+=("PKGBUILD_PKGREL=${PKGREL}")
  [[ -n "${PKGVER:-}" ]] && prepare_env_args+=("PKGBUILD_PKGVER=${PKGVER}")

  echo "container-build: running prepare-cmd inside container"
  (
    cd /repo
    runuser -u builder -- env "${prepare_env_args[@]}" bash -euo pipefail -c "$PREPARE_CMD"
  )
fi

[[ -f /build/PKGBUILD ]] || fail "/build/PKGBUILD does not exist after staging/prepare"

# Stamp explicit PKGVER / PKGREL onto prepared PKGBUILDs so repo prepare scripts
# do not need to re-implement release tag, prerelease, or rebuild pkgrel logic.
if [[ -n "${PREPARE_CMD:-}" && ( -n "${PKGVER:-}" || -n "${PKGREL:-}" ) ]]; then
  [[ ! -L /build/PKGBUILD ]] || fail "/build/PKGBUILD must not be a symlink"
  if [[ -n "${PKGVER:-}" ]]; then
    [[ "$PKGVER" =~ ^[A-Za-z0-9._+]+$ ]] || fail "Invalid PKGVER '${PKGVER}'"
    tmp_pkgbuild="$(mktemp /tmp/PKGBUILD.pkgver.XXXXXX)"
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
    ' /build/PKGBUILD > "$tmp_pkgbuild"
    install -o builder -g builder -m 0644 "$tmp_pkgbuild" /build/PKGBUILD
    rm -f "$tmp_pkgbuild"
  fi
  if [[ -n "${PKGREL:-}" ]]; then
    [[ "$PKGREL" =~ ^[1-9][0-9]*(\.[0-9]+)?$ ]] || fail "Invalid PKGREL '${PKGREL}'"
    tmp_pkgbuild="$(mktemp /tmp/PKGBUILD.pkgrel.XXXXXX)"
    awk -v val="$PKGREL" '
      {
        gsub(/@PKGREL@/, val)
        if (match($0, /^pkgrel=("[^"\\]*"|\047[^\047]*\047|[A-Za-z0-9._+@${}:-]*)/)) {
          rest = substr($0, RLENGTH + 1)
          if (rest == "" || rest ~ /^[[:blank:];&|<>]/) $0 = "pkgrel=" val rest
        }
        print
      }
    ' /build/PKGBUILD > "$tmp_pkgbuild"
    install -o builder -g builder -m 0644 "$tmp_pkgbuild" /build/PKGBUILD
    rm -f "$tmp_pkgbuild"
  fi
fi

# Collect AUR dependencies from config and any prepared aur-depends file.
declare -A aur_dep_set=()
load_aur_dep_file() {
  local f="$1"
  local line token bare
  local -a tokens=()
  [[ -f "$f" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%%#*}"
    read -r -a tokens <<< "$line"
    for token in "${tokens[@]}"; do
      bare="${token%%[<>=]*}"
      [[ -n "$bare" ]] && aur_dep_set["$bare"]=1
    done
  done < "$f"
}

load_aur_dep_file /config/aur-depends.txt
load_aur_dep_file /build/aur-depends
if [[ -n "${PKGBUILD_DIR:-}" && -f "/repo/${PKGBUILD_DIR}/aur-depends" ]]; then
  load_aur_dep_file "/repo/${PKGBUILD_DIR}/aur-depends"
fi

if [[ "${#aur_dep_set[@]}" -gt 0 ]]; then
  echo "container-build: resolving repo dependencies excluding AUR deps: ${!aur_dep_set[*]}"
  srcinfo="$(runuser -u builder -- env "${makepkg_env_args[@]}" bash -euo pipefail -c 'cd /build && makepkg --printsrcinfo')"
  arch_name="$(uname -m)"

  declare -A local_provides=()
  declare -A seen_deps=()
  install_deps=()

  while IFS= read -r line; do
    trimmed="${line#"${line%%[![:space:]]*}"}"
    case "$trimmed" in
      "pkgname = "*)
        val="${trimmed#pkgname = }"
        local_provides["${val%%[<>=]*}"]=1
        ;;
      "provides = "*|"provides_${arch_name} = "*)
        val="${trimmed#*= }"
        local_provides["${val%%[<>=]*}"]=1
        ;;
    esac
  done <<< "$srcinfo"

  while IFS= read -r line; do
    trimmed="${line#"${line%%[![:space:]]*}"}"
    val=""
    case "$trimmed" in
      "depends = "*|"makedepends = "*)
        val="${trimmed#*= }"
        ;;
      "checkdepends = "*)
        [[ "$NOCHECK" == "true" ]] || val="${trimmed#*= }"
        ;;
      "depends_${arch_name} = "*|"makedepends_${arch_name} = "*)
        val="${trimmed#*= }"
        ;;
      "checkdepends_${arch_name} = "*)
        [[ "$NOCHECK" == "true" ]] || val="${trimmed#*= }"
        ;;
    esac
    [[ -n "$val" ]] || continue
    bare="${val%%[<>=]*}"
    [[ -n "${aur_dep_set[$bare]+x}" ]] && continue
    [[ -n "${local_provides[$bare]+x}" ]] && continue
    if [[ -z "${seen_deps[$val]+x}" ]]; then
      seen_deps["$val"]=1
      install_deps+=("$val")
    fi
  done <<< "$srcinfo"

  if [[ "${#install_deps[@]}" -gt 0 ]]; then
    echo "container-build: installing repo build/runtime deps: ${install_deps[*]}"
    pacman -S --noconfirm --needed --asdeps "${install_deps[@]}"
  fi

  makepkg_cmd=(makepkg --noconfirm --nodeps "${makepkg_extra_args[@]}")
  echo "container-build: running ${makepkg_cmd[*]}"
  runuser -u builder -- env "${makepkg_env_args[@]}" bash -euo pipefail -c 'cd /build && exec "$@"' _ "${makepkg_cmd[@]}"
else
  makepkg_cmd=(makepkg --syncdeps --noconfirm "${makepkg_extra_args[@]}")
  echo "container-build: running ${makepkg_cmd[*]}"
  runuser -u builder -- env "${makepkg_env_args[@]}" bash -euo pipefail -c 'cd /build && exec "$@"' _ "${makepkg_cmd[@]}"
fi

shopt -s nullglob
built_pkgs=(/build/*.pkg.tar.zst)
shopt -u nullglob

if [[ "${#built_pkgs[@]}" -eq 0 ]]; then
  fail "makepkg produced zero *.pkg.tar.zst packages"
fi

for pkg in "${built_pkgs[@]}"; do
  base="$(basename "$pkg")"
  if [[ "${ALLOW_DEBUG:-false}" != "true" && "$base" == *-debug-*.pkg.tar.zst ]]; then
    fail "Refusing debug package '${base}' (add options=(!debug) to PKGBUILD or pass allow-debug=true)"
  fi

  actual_ver="$(bsdtar -xOf "$pkg" .PKGINFO | awk -F' = ' '$1 == "pkgver" && !seen { print $2; seen = 1 }')"
  if [[ -z "$actual_ver" ]]; then
    fail "Could not read pkgver from .PKGINFO of ${base}"
  fi

  ver_no_epoch="${actual_ver#*:}"
  if [[ -n "${PKGVER:-}" && -n "${PKGREL:-}" ]]; then
    expected_ver="${PKGVER}-${PKGREL}"
    if [[ "$ver_no_epoch" != "$expected_ver" ]]; then
      fail "${base}: .PKGINFO pkgver '${actual_ver}' != expected '${expected_ver}'"
    fi
  elif [[ -n "${PKGVER:-}" ]]; then
    if [[ "$ver_no_epoch" != "${PKGVER}-"* ]]; then
      fail "${base}: .PKGINFO pkgver '${actual_ver}' does not match expected pkgver '${PKGVER}'"
    fi
  elif [[ -n "${PKGREL:-}" ]]; then
    if [[ "$ver_no_epoch" != *"-${PKGREL}" ]]; then
      fail "${base}: .PKGINFO pkgver '${actual_ver}' does not match expected pkgrel '${PKGREL}'"
    fi
  fi

  cp "$pkg" "/output/${base}"
  chmod 0644 "/output/${base}"
  if [[ "${CHOWN_OUTPUT:-false}" == "true" ]]; then
    chown "${HOST_UID}:${HOST_GID}" "/output/${base}"
  fi
  echo "container-build: exported ${base} (pkgver=${actual_ver})"
done

if [[ -s /config/export-paths.txt ]]; then
  while IFS=: read -r src dst || [[ -n "$src" || -n "$dst" ]]; do
    [[ -n "$src" ]] || continue
    if [[ "$src" == /* ]]; then
      src_path="$src"
    else
      src_path="/build/${src}"
    fi
    [[ -e "$src_path" ]] || fail "export-paths source not found: ${src_path}"
    dst_path="/output/${dst}"
    [[ ! -e "$dst_path" && ! -L "$dst_path" ]] || fail "Export destination already exists: ${dst}"
    mkdir -p "$(dirname "$dst_path")"
    cp -a "$src_path" "$dst_path"
    if [[ "${CHOWN_OUTPUT:-false}" == "true" ]]; then
      chown -R "${HOST_UID}:${HOST_GID}" "$dst_path"
    fi
    echo "container-build: exported extra path ${src} -> ${dst}"
  done < /config/export-paths.txt
fi
