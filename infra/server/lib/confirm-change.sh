#!/usr/bin/env bash
# arm_rollback で仕込んだ自動ロールバックのタイマーを止めて変更を確定する。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 1 ]]; then
  printf 'Usage: %s <name>\n' "$0" >&2
  exit 2
fi

name="$1"
if [[ -z "${name}" || ! "${name}" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
  echo "Error: Invalid rollback name." >&2
  exit 2
fi

unit="portfolio-rollback-${name}"

if ! systemctl is-active --quiet "${unit}.timer"; then
  echo "戻す仕掛けはもうない（時間が過ぎて戻ったか、もう確定した）" >&2
  exit 1
fi

systemctl stop "${unit}.timer"
systemctl reset-failed "${unit}.timer" "${unit}.service" 2>/dev/null || true

echo "確定した（${unit}.timer を停止した）"
