#!/usr/bin/env bash
# portfolio-zram.service から呼ばれ、zram スワップの作成・解除を行う。
# 起動直後はホスト名が確定前の場合があり、配置時に setup-zram.sh がホスト名を確認済みのため、
# ここではホスト名の確認を行わない。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Must be run as root." >&2
  exit 1
fi

if [[ $# -ne 1 ]]; then
  printf 'Usage: %s start|stop\n' "$0" >&2
  exit 2
fi

case "$1" in
  start)
    if grep -q '^/dev/zram' < <(swapon --noheadings --raw --output=NAME 2>/dev/null); then
      echo "zram swap is already active; nothing to do."
      exit 0
    fi

    modprobe zram
    udevadm settle --timeout=10 || true

    mem_total_kb="$(awk '/^MemTotal:/ { print $2; exit }' /proc/meminfo)"
    if [[ -z "${mem_total_kb}" || ! "${mem_total_kb}" =~ ^[0-9]+$ || "${mem_total_kb}" -le 0 ]]; then
      echo "Error: Failed to read MemTotal from /proc/meminfo." >&2
      exit 1
    fi

    # /proc/meminfo の kB は KiB (1024 bytes)。ページサイズ (4096 bytes) の倍数に切り揃える。
    zram_size_bytes=$(( (mem_total_kb / 2) * 1024 ))
    zram_size_bytes=$(( (zram_size_bytes / 4096) * 4096 ))
    if [[ "${zram_size_bytes}" -le 0 ]]; then
      echo "Error: Calculated zram size is invalid." >&2
      exit 1
    fi

    dev=""
    for attempt in 1 2 3 4 5; do
      if zram_out="$(zramctl --find --size "${zram_size_bytes}" --algorithm zstd 2>&1)" \
        && [[ "${zram_out}" =~ ^/dev/zram[0-9]+$ ]]; then
        dev="${zram_out}"
        break
      fi

      if [[ -n "${zram_out}" ]]; then
        printf '%s\n' "${zram_out}" >&2
      fi

      if [[ "${zram_out}" =~ (/dev/zram[0-9]+) ]]; then
        zramctl --reset "${BASH_REMATCH[1]}" 2>/dev/null || true
      fi

      if [[ "${attempt}" -lt 5 ]]; then
        sleep 1
      fi
    done

    if [[ -z "${dev}" ]]; then
      echo "Error: Failed to allocate a zram device after 5 attempts." >&2
      exit 1
    fi

    if ! mkswap "${dev}" >/dev/null || ! swapon -p 100 "${dev}"; then
      zramctl --reset "${dev}" 2>/dev/null || true
      echo "Error: Failed to initialize or enable swap on ${dev}." >&2
      exit 1
    fi
    ;;

  stop)
    mapfile -t active_swaps < <(swapon --noheadings --raw --output=NAME 2>/dev/null | grep '^/dev/zram' || true)
    for dev in "${active_swaps[@]}"; do
      [[ -n "${dev}" ]] || continue
      swapoff "${dev}"
    done

    mapfile -t zram_devs < <(zramctl --noheadings --raw --output=NAME 2>/dev/null | grep '^/dev/zram' || true)
    for dev in "${zram_devs[@]}"; do
      [[ -n "${dev}" ]] || continue
      zramctl --reset "${dev}"
    done
    ;;

  *)
    printf 'Usage: %s start|stop\n' "$0" >&2
    exit 2
    ;;
esac
