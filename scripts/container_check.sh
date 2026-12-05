#!/usr/bin/env bash
set -euo pipefail

fail() {
  echo "container-check: ERROR: $*" >&2
  exit 1
}

filter_namcap_output() {
  local ignore_file="${1:-}"
  local pattern_file=""
  local had_error=0
  local line
  local unignored_errors=()

  if [[ -n "$ignore_file" && -f "$ignore_file" ]]; then
    pattern_file="$(mktemp)"
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ "$line" =~ ^[[:space:]]*$ ]] && continue
      [[ "$line" =~ ^[[:space:]]*# ]] && continue
      printf '%s\n' "$line" >> "$pattern_file"
    done < "$ignore_file"
  fi

  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -n "$line" ]] || continue
    printf '%s\n' "$line"
    if [[ "$line" == "Error: "* ]]; then
      unignored_errors+=("$line")
      had_error=1
    elif [[ "$line" == *" E: "* ]]; then
      if [[ -n "$pattern_file" && -s "$pattern_file" ]] && printf '%s\n' "$line" | grep -Eq -f "$pattern_file"; then
        echo "container-check: (ignored namcap error via ignore list)"
      else
        unignored_errors+=("$line")
        had_error=1
      fi
    fi
  done

  if [[ -n "$pattern_file" ]]; then
    rm -f "$pattern_file"
  fi

  if [[ "$had_error" -ne 0 ]]; then
    echo "container-check: ERROR: unignored namcap error(s) detected:" >&2
    printf '  %s\n' "${unignored_errors[@]}" >&2
    return 1
  fi
  return 0
}

validate_source_revision_file() {
  local rev_file="$1"
  [[ -f "$rev_file" ]] || fail "Missing source-revision file: ${rev_file}"

  local byte_len nul_count nl_count cr_count rev_val
  byte_len="$(wc -c < "$rev_file")"
  nul_count="$(tr -dc '\0' < "$rev_file" | wc -c)"
  nl_count="$(tr -dc '\n' < "$rev_file" | wc -c)"
  cr_count="$(tr -dc '\r' < "$rev_file" | wc -c)"

  if (( byte_len < 40 || byte_len > 42 || nul_count != 0 || nl_count > 1 )); then
    fail "Invalid 40-char commit SHA in ${rev_file}"
  fi
  if (( cr_count > 0 && !(cr_count == 1 && nl_count == 1 && byte_len == 42) )); then
    fail "Invalid 40-char commit SHA in ${rev_file}"
  fi

  rev_val="$(<"$rev_file")"
  rev_val="${rev_val%$'\r'}"
  if [[ ! "$rev_val" =~ ^[0-9a-f]{40}$ ]]; then
    fail "Invalid 40-char commit SHA in ${rev_file}: '${rev_val}'"
  fi
  echo "container-check: verified ${rev_file} (${rev_val:0:12})"
}

# Allow unit testing container helper logic directly on the host.
if [[ "${1:-}" == "--filter-namcap" ]]; then
  filter_namcap_output "${2:-}"
  exit $?
fi
if [[ "${1:-}" == "--check-source-revision" ]]; then
  validate_source_revision_file "${2:-}"
  exit $?
fi

# 1. Select built .pkg.tar.zst packages.
selected_pkgs=()
declare -A seen_pkgs=()

shopt -s nullglob
if [[ -z "${PACKAGES:-}" ]]; then
  for pkg in /packages/*.pkg.tar.zst; do
    selected_pkgs+=("$pkg")
  done
else
  pkg_tokens=()
  IFS=$' \t\n' read -r -d '' -a pkg_tokens < <(printf '%s\0' "$PACKAGES") || true
  for token in "${pkg_tokens[@]}"; do
    [[ -n "$token" ]] || continue
    if [[ "$token" == *"/"* || "$token" == *".."* ]]; then
      fail "Invalid package selector '${token}' (must be a basename or glob inside packages-dir)"
    fi
    mapfile -d '' -t matches < <(find /packages -maxdepth 1 -type f -name '*.pkg.tar.zst' -name "$token" -print0 | sort -z)
    if [[ "${#matches[@]}" -eq 0 ]]; then
      fail "Package selector '${token}' matched no files in /packages"
    fi
    for pkg in "${matches[@]}"; do
      if [[ -z "${seen_pkgs[$pkg]+x}" ]]; then
        seen_pkgs["$pkg"]=1
        selected_pkgs+=("$pkg")
      fi
    done
  done
fi
shopt -u nullglob

if [[ "${#selected_pkgs[@]}" -eq 0 ]]; then
  fail "No *.pkg.tar.zst packages found in /packages"
fi

echo "container-check: selected ${#selected_pkgs[@]} package(s):"
printf '  %s\n' "${selected_pkgs[@]}"

# Inspect .PKGINFO for pkgname and license validation.
pkgnames=()
for pkg in "${selected_pkgs[@]}"; do
  base="$(basename "$pkg")"
  pkginfo="$(bsdtar -xOf "$pkg" .PKGINFO)" || fail "Could not extract .PKGINFO from ${base}"

  name="$(awk -F' = ' '$1 == "pkgname" { print $2; exit }' <<< "$pkginfo")"
  [[ -n "$name" ]] || fail "Missing pkgname in .PKGINFO of ${base}"
  pkgnames+=("$name")

  if [[ "${CHECK_LICENSE:-true}" == "true" ]]; then
    mapfile -t licenses < <(awk -F' = ' '$1 == "license" { print $2 }' <<< "$pkginfo")
    if [[ "${#licenses[@]}" -eq 0 ]]; then
      fail "${base}: .PKGINFO is missing required license field"
    fi
    for lic in "${licenses[@]}"; do
      trimmed="${lic#"${lic%%[![:space:]]*}"}"
      trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
      lower="${trimmed,,}"
      if [[ -z "$lower" || "$lower" == "unknown" || "$lower" == "custom" || "$lower" == "custom:" ]]; then
        fail "${base}: invalid .PKGINFO license value '${trimmed}' (use an SPDX identifier or 'custom:<name>')"
      fi
    done
  fi
done

# 2. Generate /tmp/pacman-check.conf overriding NoExtract for tested package docs.
{
  printf 'Include = /etc/pacman.conf\n\n[options]\n'
  for name in "${pkgnames[@]}"; do
    printf 'NoExtract = !usr/share/doc/%s/*\n' "$name"
  done
} > /tmp/pacman-check.conf

# 3. Update base container, optionally pre-install packages, then install built packages.
echo "container-check: running pacman -Syu"
pacman -Syu --noconfirm

if [[ -n "${PRE_INSTALL_PACKAGES:-}" ]]; then
  pre_pkgs=()
  IFS=$' \t\n' read -r -d '' -a pre_pkgs < <(printf '%s\0' "$PRE_INSTALL_PACKAGES") || true
  if [[ "${#pre_pkgs[@]}" -gt 0 ]]; then
    echo "container-check: pre-installing packages: ${pre_pkgs[*]}"
    pacman -S --noconfirm --needed "${pre_pkgs[@]}"
  fi
fi

assume_args=()
if [[ -s /config/assume-installed.txt ]]; then
  while IFS= read -r entry || [[ -n "$entry" ]]; do
    [[ -n "$entry" ]] && assume_args+=(--assume-installed "$entry")
  done < /config/assume-installed.txt
fi

assert_root_unchanged() {
  local before="$1"
  local phase="$2"
  local after new_files
  after="$(find /root -mindepth 1 2>/dev/null | sort || true)"
  new_files="$(comm -13 <(printf '%s\n' "$before" | sed '/^$/d') <(printf '%s\n' "$after" | sed '/^$/d'))"
  if [[ -n "$new_files" ]]; then
    echo "container-check: ERROR: unexpected file(s) created in /root during ${phase}:" >&2
    printf '  %s\n' "$new_files" >&2
    exit 1
  fi
}

root_before_install="$(find /root -mindepth 1 2>/dev/null | sort || true)"

echo "container-check: installing built packages with pacman -U"
pacman --config /tmp/pacman-check.conf -U --noconfirm "${assume_args[@]}" "${selected_pkgs[@]}"

assert_root_unchanged "$root_before_install" "pacman -U"

# 4. Verify installed package integrity with pacman -Qkk.
for name in "${pkgnames[@]}"; do
  echo "container-check: running pacman -Qkk ${name}"
  pacman --config /tmp/pacman-check.conf -Qkk "$name"
done

# 5. Verify source-revision if requested.
if [[ "${CHECK_SOURCE_REVISION:-false}" == "true" ]]; then
  for name in "${pkgnames[@]}"; do
    validate_source_revision_file "/usr/share/doc/${name}/source-revision"
  done
fi

# 6. Run custom check script as unprivileged tester BEFORE installing check tooling
#    so check tools cannot mask undeclared runtime dependencies.
if [[ -f /checks/check.sh ]]; then
  root_before_check="$(find /root -mindepth 1 2>/dev/null | sort || true)"
  echo "container-check: running /checks/check.sh as unprivileged tester from /tmp"
  if ! id -u tester >/dev/null 2>&1; then
    useradd --create-home tester
  fi
  runuser -u tester -- bash -lc 'cd /tmp && exec /bin/bash /checks/check.sh'
  assert_root_unchanged "$root_before_check" "check script"
fi

# Collect installed .desktop files and systemd units owned by the packages.
desktop_files=()
system_units=()
user_units=()

while IFS= read -r installed_path; do
  case "$installed_path" in
    /usr/share/applications/*.desktop)
      [[ -f "$installed_path" ]] && desktop_files+=("$installed_path")
      ;;
    /usr/lib/systemd/system/*.service|\
    /usr/lib/systemd/system/*.socket|\
    /usr/lib/systemd/system/*.timer|\
    /usr/lib/systemd/system/*.path|\
    /usr/lib/systemd/system/*.mount|\
    /usr/lib/systemd/system/*.automount|\
    /usr/lib/systemd/system/*.swap|\
    /usr/lib/systemd/system/*.target|\
    /usr/lib/systemd/system/*.slice|\
    /usr/lib/systemd/system/*.scope)
      [[ "$(dirname "$installed_path")" == "/usr/lib/systemd/system" && -f "$installed_path" && ! -L "$installed_path" ]] && system_units+=("$installed_path")
      ;;
    /usr/lib/systemd/user/*.service|\
    /usr/lib/systemd/user/*.socket|\
    /usr/lib/systemd/user/*.timer|\
    /usr/lib/systemd/user/*.path|\
    /usr/lib/systemd/user/*.mount|\
    /usr/lib/systemd/user/*.automount|\
    /usr/lib/systemd/user/*.swap|\
    /usr/lib/systemd/user/*.target|\
    /usr/lib/systemd/user/*.slice|\
    /usr/lib/systemd/user/*.scope)
      [[ "$(dirname "$installed_path")" == "/usr/lib/systemd/user" && -f "$installed_path" && ! -L "$installed_path" ]] && user_units+=("$installed_path")
      ;;
  esac
done < <(pacman -Qlq "${pkgnames[@]}")

# 7. Install check tooling AFTER pacman -U and custom check script.
check_tools=()
if [[ "${RUN_NAMCAP:-true}" == "true" ]]; then
  check_tools+=(namcap)
fi
if [[ "${#desktop_files[@]}" -gt 0 ]]; then
  check_tools+=(desktop-file-utils)
fi
if [[ "${#system_units[@]}" -gt 0 || "${#user_units[@]}" -gt 0 ]]; then
  check_tools+=(systemd)
fi

if [[ "${#check_tools[@]}" -gt 0 ]]; then
  echo "container-check: installing check tooling: ${check_tools[*]}"
  pacman -S --noconfirm --needed "${check_tools[@]}"
fi

# 8. Run namcap on each built package.
if [[ "${RUN_NAMCAP:-true}" == "true" ]]; then
  namcap_cache="$(mktemp -d)"
  for pkg in "${selected_pkgs[@]}"; do
    echo "container-check: running namcap on $(basename "$pkg")"
    if ! namcap_out="$(XDG_CACHE_HOME="$namcap_cache" namcap "$pkg" 2>&1)"; then
      printf '%s\n' "$namcap_out" >&2
      fail "namcap failed to analyze ${pkg}"
    fi
    filter_namcap_output "/config/namcap-ignore.txt" <<< "$namcap_out"
  done
fi

# 9. Validate installed .desktop files.
for df in "${desktop_files[@]}"; do
  echo "container-check: validating desktop file ${df}"
  desktop-file-validate "$df"
done

# 10. Validate systemd unit files and reject dependency links to package-owned units.
if (( ${#system_units[@]} + ${#user_units[@]} )); then
  declare -A enabled_targets=()
  declare -A enabled_system_names=()
  declare -A enabled_user_names=()
  shopt -s nullglob
  for link in /{etc,usr/lib}/systemd/system/*.{wants,requires,upholds}/*; do
    [[ -L "$link" ]] || continue
    enabled_system_names["$(basename "$link")"]="$link"
    if [[ -f "$link" ]]; then
      enabled_targets["$(realpath -- "$link")"]="$link"
    fi
  done
  for link in /{etc,usr/lib}/systemd/user/*.{wants,requires,upholds}/*; do
    [[ -L "$link" ]] || continue
    enabled_user_names["$(basename "$link")"]="$link"
    if [[ -f "$link" ]]; then
      enabled_targets["$(realpath -- "$link")"]="$link"
    fi
  done
  shopt -u nullglob
  for unit in "${system_units[@]}"; do
    unit_real="$(realpath -- "$unit")"
    unit_base="$(basename "$unit")"
    [[ -z "${enabled_targets[$unit_real]+x}" ]] || fail "Unexpected auto-enabled system unit: ${enabled_targets[$unit_real]}"
    [[ -z "${enabled_system_names[$unit_base]+x}" ]] || fail "Unexpected auto-enabled system unit link: ${enabled_system_names[$unit_base]}"
  done
  for unit in "${user_units[@]}"; do
    unit_real="$(realpath -- "$unit")"
    unit_base="$(basename "$unit")"
    [[ -z "${enabled_targets[$unit_real]+x}" ]] || fail "Unexpected auto-enabled user unit: ${enabled_targets[$unit_real]}"
    [[ -z "${enabled_user_names[$unit_base]+x}" ]] || fail "Unexpected auto-enabled user unit link: ${enabled_user_names[$unit_base]}"
  done
fi

for unit in "${system_units[@]}"; do
  echo "container-check: verifying system unit ${unit}"
  systemd-analyze --man=no verify "$unit"
done

if [[ "${#user_units[@]}" -gt 0 ]]; then
  mkdir -p /run/user/0
  for unit in "${user_units[@]}"; do
    echo "container-check: verifying user unit ${unit}"
    XDG_RUNTIME_DIR=/run/user/0 systemd-analyze --user --man=no verify "$unit"
  done
fi

echo "container-check: all checks passed"
