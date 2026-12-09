#!/usr/bin/env bash
# portfolio-firewall.service から呼ばれ、ipset と iptables/ip6tables のルールを復元する。
# ネットワーク設定前の起動直後はホスト名が localhost のため、ここではホスト名を確認しない。
# 配置時に apply-firewall.sh がホスト名を確認する。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Must be run as root." >&2
  exit 1
fi

if [[ $# -ne 1 || "$1" != "start" ]]; then
  printf 'Usage: %s start\n' "$0" >&2
  exit 2
fi

FW_DIR="/etc/portfolio/firewall"
IPSETS_FILE="${FW_DIR}/ipsets"
RULES_V4="${FW_DIR}/rules.v4"
RULES_V6="${FW_DIR}/rules.v6"
CLOUDFLARE_SET="cloudflare-v6"

if [[ ! -f "${RULES_V4}" || ! -f "${RULES_V6}" ]]; then
  echo "Error: Required firewall rule files are missing in ${FW_DIR}." >&2
  exit 1
fi

# iptables のルールが ipset を参照するため、必ず ipset を先に復元・作成する。
if [[ -f "${IPSETS_FILE}" ]]; then
  ipset restore -exist < "${IPSETS_FILE}"
else
  ipset create -exist "${CLOUDFLARE_SET}" hash:net family inet6
fi

iptables-restore < "${RULES_V4}"
ip6tables-restore < "${RULES_V6}"
