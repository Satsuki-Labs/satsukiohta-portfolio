#!/usr/bin/env bash
# 設定変更時に一時タイマーで自動ロールバックを設定するためのライブラリ。
# ほかのスクリプトから source で読み込んで使う。
set -euo pipefail

validate_rollback_name() {
  local name="${1:-}"
  if [[ -z "${name}" || ! "${name}" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]]; then
    echo "Error: Invalid rollback name." >&2
    return 1
  fi
}

rollback_unit_name() {
  local name="$1"
  validate_rollback_name "${name}" || return 1
  printf 'portfolio-rollback-%s\n' "${name}"
}

rollback_state_dir() {
  local name="$1"
  validate_rollback_name "${name}" || return 1
  printf '/var/lib/portfolio/rollback/%s\n' "${name}"
}

assert_rollback_not_active() {
  local name="$1"
  local unit
  unit="$(rollback_unit_name "${name}")" || return 1

  if systemctl is-active --quiet "${unit}.timer" || systemctl is-active --quiet "${unit}.service"; then
    echo "Error: Rollback timer ${unit}.timer is already active." >&2
    return 1
  fi

  if systemctl is-failed --quiet "${unit}.timer" || systemctl is-failed --quiet "${unit}.service"; then
    echo "Error: Previous rollback unit ${unit} is in failed state. Inspect and reset it first." >&2
    return 1
  fi
}

# Usage: arm_rollback <名前> <秒> <ロールバックスクリプト>
arm_rollback() {
  if [[ $# -ne 3 ]]; then
    echo "Usage: arm_rollback <name> <seconds> <rollback-script-file>" >&2
    return 1
  fi

  if [[ "${EUID}" -ne 0 ]]; then
    echo "Error: arm_rollback must be run as root." >&2
    return 1
  fi

  local name="$1"
  local seconds="$2"
  local rollback_script="$3"
  local unit abs_script

  unit="$(rollback_unit_name "${name}")" || return 1

  if [[ ! "${seconds}" =~ ^[1-9][0-9]*$ ]]; then
    echo "Error: seconds must be a positive integer." >&2
    return 1
  fi

  if [[ ! -f "${rollback_script}" ]]; then
    echo "Error: Rollback script file not found: ${rollback_script}" >&2
    return 1
  fi

  abs_script="$(readlink -f -- "${rollback_script}")" || return 1

  assert_rollback_not_active "${name}" || return 1

  systemd-run \
    --unit="${unit}" \
    --on-active="${seconds}s" \
    --timer-property=AccuracySec=1s \
    --description="Automatic rollback for ${name}" \
    /bin/bash "${abs_script}"
}
