#!/usr/bin/env bash
# 本番 VM（portfolio-web）の条件付き自動再起動を行う（portfolio-reboot.service から実行）。
# 配置時に apply-updates.sh がホスト名を確認するため、ここではホスト名を確認しない。root で実行する。
set -euo pipefail

VISITS_DIR="/run/portfolio-visits"
REBOOT_REQUIRED_FILE="/run/reboot-required"
REBOOT_PKGS_FILE="/run/reboot-required.pkgs"
MIN_UPTIME_SECONDS=3600

if [[ "${EUID}" -ne 0 ]]; then
  echo "portfolio-reboot: Error: Must be run as root." >&2
  exit 1
fi

dry_run=0
if [[ $# -eq 0 ]]; then
  dry_run=0
elif [[ $# -eq 1 && "$1" == "--dry-run" ]]; then
  dry_run=1
else
  printf 'portfolio-reboot: Usage: %s [--dry-run]\n' "$0" >&2
  exit 2
fi

# 1. 再起動が必要か確認する。
if [[ ! -e "${REBOOT_REQUIRED_FILE}" ]]; then
  printf 'portfolio-reboot: 再起動は要らない（%s がない）\n' "${REBOOT_REQUIRED_FILE}"
  exit 0
fi

# 2. 起動してから1時間以上たっているか確認する（再起動の連続を防ぐ）。
read -r uptime_raw _ < /proc/uptime
uptime_sec="${uptime_raw%%.*}"
if [[ ! "${uptime_sec}" =~ ^[0-9]+$ ]]; then
  echo "portfolio-reboot: Error: Failed to parse /proc/uptime." >&2
  exit 1
fi
if (( uptime_sec < MIN_UPTIME_SECONDS )); then
  printf 'portfolio-reboot: 起動したばかりなので持ち越す（起動後 %d 秒）\n' "${uptime_sec}"
  exit 0
fi

# 3. 設定変更の自動ロールバックタイマーが動いていないか確認する。
rollback_timers="$(systemctl list-units --type=timer --state=active --no-legend --plain 'portfolio-rollback-*.timer')"
if [[ -n "${rollback_timers//[[:space:]]/}" ]]; then
  first_timer="${rollback_timers%%$'\n'*}"
  first_timer="${first_timer%% *}"
  printf 'portfolio-reboot: 設定を確かめている途中なので持ち越す（%s）\n' "${first_timer}"
  exit 0
fi

# 4. 前日以前の訪問者数ファイルが /run/portfolio-visits/ に残っていないか確認する。
if [[ -d "${VISITS_DIR}" ]]; then
  today_jst="$(TZ=Asia/Tokyo date +%F)"
  shopt -s nullglob dotglob
  visit_entries=("${VISITS_DIR}"/*)
  shopt -u nullglob dotglob
  if (( ${#visit_entries[@]} > 0 )); then
    for entry in "${visit_entries[@]}"; do
      entry_name="${entry##*/}"
      if [[ "${entry_name}" != "${today_jst}"* ]]; then
        printf 'portfolio-reboot: 前の日の訪問者の数を書き終えていないので持ち越す（%s）\n' "${entry_name}"
        exit 0
      fi
    done
  fi
fi

# 5. 条件を満たしたため再起動する（--dry-run 時は実行しない）。
if [[ -r "${REBOOT_PKGS_FILE}" ]]; then
  while IFS= read -r pkg || [[ -n "${pkg}" ]]; do
    [[ -n "${pkg}" ]] || continue
    printf 'portfolio-reboot: 対象パッケージ: %s\n' "${pkg}"
  done < "${REBOOT_PKGS_FILE}"
fi

if [[ "${dry_run}" -eq 1 ]]; then
  printf 'portfolio-reboot: 再起動する（試しなので、しない）\n'
  exit 0
fi

printf 'portfolio-reboot: 再起動を実行する\n'
exec systemctl reboot
