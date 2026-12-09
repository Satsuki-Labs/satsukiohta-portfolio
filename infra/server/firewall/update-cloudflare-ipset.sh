#!/usr/bin/env bash
# Cloudflare の公開 API から IPv6 の範囲を取得し、ipset（cloudflare-v6）と比較・反映する。
# 引数なしは確認のみ（何も変更しない）。--apply を付けたときだけ ipset を入れ替えて保存する。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

apply_mode=0
if [[ $# -eq 0 ]]; then
  apply_mode=0
elif [[ $# -eq 1 && "$1" == "--apply" ]]; then
  apply_mode=1
else
  printf 'Usage: %s [--apply]\n' "$0" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="${SCRIPT_DIR}/$(basename -- "${BASH_SOURCE[0]}")"
APPLY_SCRIPT="${SCRIPT_DIR}/apply-firewall.sh"

API_URL="https://api.cloudflare.com/client/v4/ips"
SET_NAME="cloudflare-v6"
FW_ETC_DIR="/etc/portfolio/firewall"
IPSETS_FILE="${FW_ETC_DIR}/ipsets"

for cmd in ipset curl python3; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

if ! ipset list -n "${SET_NAME}" >/dev/null 2>&1; then
  echo "Error: ipset ${SET_NAME} がまだありません。何も変更せずに終了します。" >&2
  echo "先に sudo ${APPLY_SCRIPT} を実行してください。" >&2
  exit 1
fi

if ! api_json="$(curl -6 -fsS --max-time 15 "${API_URL}")"; then
  echo "Error: ${API_URL} の取得に失敗しました。何も変更せずに終了します。" >&2
  exit 1
fi

if ! fetched_text="$(python3 -I -c '
import ipaddress, json, sys

try:
    data = json.load(sys.stdin)
except Exception as exc:
    print(f"Error: JSON の解析に失敗しました: {exc}", file=sys.stderr)
    sys.exit(1)

if not isinstance(data, dict) or data.get("success") is not True:
    print("Error: Cloudflare API の応答が success=true ではありません。", file=sys.stderr)
    sys.exit(1)

result = data.get("result")
if not isinstance(result, dict):
    print("Error: Cloudflare API の応答に result がありません。", file=sys.stderr)
    sys.exit(1)

cidrs = result.get("ipv6_cidrs")
if not isinstance(cidrs, list) or len(cidrs) == 0:
    print("Error: Cloudflare API の ipv6_cidrs が空または不正です。", file=sys.stderr)
    sys.exit(1)

networks = {}
for item in cidrs:
    if not isinstance(item, str) or not item.strip():
        print("Error: ipv6_cidrs に文字列以外の要素または空文字があります。", file=sys.stderr)
        sys.exit(1)
    try:
        net = ipaddress.IPv6Network(item, strict=True)
    except ValueError:
        print(f"Error: 不正な IPv6 CIDR が含まれています: {item}", file=sys.stderr)
        sys.exit(1)
    if net.prefixlen == 0:
        print(f"Error: 全範囲を示す IPv6 CIDR (::/0) は許可しません: {item}", file=sys.stderr)
        sys.exit(1)
    networks[str(net)] = net

for net in sorted(networks.values(), key=lambda n: (int(n.network_address), n.prefixlen)):
    print(str(net))
' <<< "${api_json}")"; then
  echo "Error: Cloudflare の IPv6 一覧の検証に失敗しました。何も変更せずに終了します。" >&2
  exit 1
fi

if [[ -z "${fetched_text}" ]]; then
  echo "Error: 取得した IPv6 一覧が空です。何も変更せずに終了します。" >&2
  exit 1
fi

current_raw="$(ipset list "${SET_NAME}")"
current_text="$(python3 -I -c '
import ipaddress, sys

in_members = False
networks = {}
for raw_line in sys.stdin:
    line = raw_line.strip()
    if not in_members:
        if line == "Members:":
            in_members = True
        continue
    if not line:
        continue
    token = line.split()[0]
    net = ipaddress.IPv6Network(token, strict=True)
    networks[str(net)] = net

for net in sorted(networks.values(), key=lambda n: (int(n.network_address), n.prefixlen)):
    print(str(net))
' <<< "${current_raw}")"

mapfile -t fetched_cidrs <<< "${fetched_text}"
current_cidrs=()
if [[ -n "${current_text}" ]]; then
  mapfile -t current_cidrs <<< "${current_text}"
fi

declare -A current_map=()
if (( ${#current_cidrs[@]} > 0 )); then
  for c in "${current_cidrs[@]}"; do
    [[ -n "${c}" ]] || continue
    current_map["${c}"]=1
  done
fi

declare -A fetched_map=()
to_add=()
for c in "${fetched_cidrs[@]}"; do
  [[ -n "${c}" ]] || continue
  fetched_map["${c}"]=1
  if [[ -z "${current_map["${c}"]+x}" ]]; then
    to_add+=("${c}")
  fi
done

to_remove=()
if (( ${#current_cidrs[@]} > 0 )); then
  for c in "${current_cidrs[@]}"; do
    [[ -n "${c}" ]] || continue
    if [[ -z "${fetched_map["${c}"]+x}" ]]; then
      to_remove+=("${c}")
    fi
  done
fi

echo "=== Cloudflare IPv6 範囲の比較（${SET_NAME}） ==="
printf '現在: %d 件 / 取得: %d 件 / 追加: %d 件 / 削除: %d 件\n' \
  "${#current_cidrs[@]}" "${#fetched_cidrs[@]}" "${#to_add[@]}" "${#to_remove[@]}"
echo

echo "--- 追加する範囲 (${#to_add[@]} 件) ---"
if (( ${#to_add[@]} > 0 )); then
  printf '  + %s\n' "${to_add[@]}"
else
  echo "  （なし）"
fi
echo

echo "--- 削除する範囲 (${#to_remove[@]} 件) ---"
if (( ${#to_remove[@]} > 0 )); then
  printf '  - %s\n' "${to_remove[@]}"
else
  echo "  （なし）"
fi
echo

echo "--- 取得した Cloudflare IPv6 の範囲 (${#fetched_cidrs[@]} 件) ---"
printf '  %s\n' "${fetched_cidrs[@]}"
echo

if [[ "${apply_mode}" -eq 0 ]]; then
  echo "Google Cloud のファイアウォールの規則 allow-cloudflare-https の範囲（Terraform の plan で見たもの）と同じかを見比べ、"
  echo "同じなら sudo ${SCRIPT_PATH} --apply を実行してください。"
  exit 0
fi

tmp_set="${SET_NAME}-tmp-$$"
tmp_file=""
cleanup() {
  if [[ -n "${tmp_file}" && -e "${tmp_file}" ]]; then
    rm -f -- "${tmp_file}"
  fi
  if ipset list -n "${tmp_set}" >/dev/null 2>&1; then
    ipset destroy "${tmp_set}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

ipset create "${tmp_set}" hash:net family inet6
for c in "${fetched_cidrs[@]}"; do
  ipset add "${tmp_set}" "${c}"
done

ipset swap "${tmp_set}" "${SET_NAME}"
ipset destroy "${tmp_set}"

install -d -m 0755 "${FW_ETC_DIR}"
tmp_file="$(mktemp "${FW_ETC_DIR}/.ipsets.tmp.XXXXXX")"
ipset save "${SET_NAME}" > "${tmp_file}"
chmod 0644 "${tmp_file}"
mv -f -- "${tmp_file}" "${IPSETS_FILE}"
tmp_file=""

echo "反映して保存しました（${SET_NAME}: ${#fetched_cidrs[@]} 件、保存先: ${IPSETS_FILE}）。"
