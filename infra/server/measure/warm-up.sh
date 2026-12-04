#!/usr/bin/env bash
set -euo pipefail

if [ "${EUID}" -ne 0 ]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [ ! -f /etc/hostname ] || [ "$(tr -d '[:space:]' < /etc/hostname)" != "mem-test" ]; then
  echo "Error: /etc/hostname must be 'mem-test'. Aborting to prevent running on production." >&2
  exit 1
fi

for _ in $(seq 1 50); do
  curl -fsS -o /dev/null http://127.0.0.1/
done

(cd /tmp && sudo -u postgres psql -c 'SELECT 1;')

echo "Warm-up completed successfully."
