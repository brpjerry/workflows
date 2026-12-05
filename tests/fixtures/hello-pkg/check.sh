#!/usr/bin/env bash
set -euo pipefail

if [[ "$(id -u)" -eq 0 ]]; then
  echo "check.sh must run as an unprivileged user" >&2
  exit 1
fi

if [[ "$PWD" != "/tmp" ]]; then
  echo "check.sh expected cwd /tmp, got ${PWD}" >&2
  exit 1
fi

if [[ -e /repo ]]; then
  echo "unexpected /repo mount present inside isolated check container" >&2
  exit 1
fi

output="$(hello-pkg)"
if [[ "$output" != "hello from hello-pkg" ]]; then
  echo "unexpected hello-pkg output: ${output}" >&2
  exit 1
fi

echo "hello-pkg check passed"
