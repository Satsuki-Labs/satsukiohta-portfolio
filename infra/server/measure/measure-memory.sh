#!/usr/bin/env bash
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

echo "=== System Info ==="
echo "timestamp_utc: $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
echo "kernel: $(uname -r)"
echo "nproc: $(nproc)"
echo "uptime: $(cat /proc/uptime)"
echo

echo "=== /proc/meminfo ==="
grep -E '^(MemTotal|MemFree|MemAvailable|Buffers|Cached|Shmem|SReclaimable|SwapTotal|SwapFree):' /proc/meminfo
echo

echo "=== free -m ==="
free -m
echo

echo "=== Top 15 Services by cgroup memory.current (MiB) ==="
if [ -d /sys/fs/cgroup/system.slice ]; then
  while IFS= read -r svc_dir; do
    mem_file="${svc_dir}/memory.current"
    if [ -r "${mem_file}" ]; then
      bytes="$(cat "${mem_file}" 2>/dev/null || true)"
      if [[ "${bytes}" =~ ^[0-9]+$ ]]; then
        svc_name="$(basename "${svc_dir}")"
        awk -v b="${bytes}" -v n="${svc_name}" 'BEGIN { printf "%10.2f MiB  %s\n", b / 1048576, n }'
      fi
    fi
  done < <(find /sys/fs/cgroup/system.slice -maxdepth 2 -type d -name '*.service' 2>/dev/null) \
    | sort -rn | awk 'NR <= 15'
else
  echo "/sys/fs/cgroup/system.slice not found"
fi
echo

echo "=== Top 15 Processes by PSS (MiB) ==="
for smaps in /proc/[0-9]*/smaps_rollup; do
  [ -r "${smaps}" ] || continue
  pid_dir="${smaps%/smaps_rollup}"
  pid="${pid_dir#/proc/}"
  comm_file="${pid_dir}/comm"
  [ -r "${comm_file}" ] || continue

  pss_kb="$(awk '/^Pss:/ { print $2; exit }' "${smaps}" 2>/dev/null || true)"
  [ -n "${pss_kb}" ] || continue
  comm="$(tr -d '\r\n' < "${comm_file}" 2>/dev/null || true)"
  [ -n "${comm}" ] || continue

  awk -v k="${pss_kb}" -v p="${pid}" -v c="${comm}" 'BEGIN { printf "%10.2f MiB  pid=%-7s %s\n", k / 1024, p, c }'
done | sort -rn | awk 'NR <= 15'
