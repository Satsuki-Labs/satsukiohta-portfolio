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

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y ca-certificates curl postgresql-16 nginx

install -d -m 0755 /usr/share/keyrings
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg \
  -o /usr/share/keyrings/tailscale-archive-keyring.gpg
curl -fsSL https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list \
  -o /etc/apt/sources.list.d/tailscale.list

apt-get update
apt-get install -y tailscale
systemctl enable --now tailscaled

install -d -m 0755 /etc/postgresql/16/main/conf.d
cat <<'EOF' > /etc/postgresql/16/main/conf.d/99-measure.conf
# Temporary settings for memory measurement (Nginx / PostgreSQL pre-check)
shared_buffers = 64MB
max_connections = 20
EOF
systemctl restart postgresql

NGINX_CONF="/etc/nginx/nginx.conf"
if grep -qE '^[[:space:]]*worker_processes[[:space:]]+' "${NGINX_CONF}"; then
  sed -i -E 's/^[[:space:]]*worker_processes[[:space:]]+[^;]+;/worker_processes 1;/' "${NGINX_CONF}"
else
  sed -i '1i worker_processes 1;' "${NGINX_CONF}"
fi

nginx -t
if systemctl is-active --quiet nginx; then
  systemctl reload nginx
else
  systemctl enable --now nginx
fi

echo "Setup completed successfully."
