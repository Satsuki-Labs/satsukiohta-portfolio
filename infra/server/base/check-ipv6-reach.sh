#!/usr/bin/env bash
# 外部 IPv6 だけで本番が接続する各宛先・時刻合わせ・Tailscale に到達できるかを確認する。
# 読み取り専用。sudo なしで実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

ok_count=0
ng_count=0

report_ok() {
  ok_count=$((ok_count + 1))
  printf '[OK] %s: %s\n' "$1" "$2"
}

report_ng() {
  ng_count=$((ng_count + 1))
  printf '[NG] %s: %s\n' "$1" "$2"
}

is_ip_literal() {
  local val="$1"
  [[ "${val}" =~ ^[0-9]+(\.[0-9]+){3}$ || "${val}" == *:* ]]
}

check_endpoint() {
  local label="$1"
  local url="$2"
  local host is_ip aaaa_out http_code curl_rc display_url

  is_ip=0
  host="${url#*://}"
  host="${host%%/*}"
  if [[ "${host}" == \[* ]]; then
    is_ip=1
    host="${host#\[}"
    host="${host%%\]*}"
  else
    host="${host%%:*}"
    if is_ip_literal "${host}"; then
      is_ip=1
    fi
  fi

  if [[ "${is_ip}" -eq 1 ]]; then
    display_url="<IPアドレスのため省略>"
  else
    display_url="${url}"
  fi

  # glibc の getent ahostsv6 は IPv4 のみのホストでも ::ffff: を返すことがあるため除外する。
  aaaa_out="$(getent ahostsv6 "${host}" 2>/dev/null | grep -Ev '^[[:space:]]*::ffff:' || true)"
  if [[ -z "${aaaa_out}" ]]; then
    report_ng "${label} (${display_url})" "AAAA がない"
    return
  fi

  curl_rc=0
  http_code="$(curl -6 -s -o /dev/null --max-time 10 -w '%{http_code}' "${url}")" || curl_rc=$?
  if [[ "${curl_rc}" -eq 0 && "${http_code}" != "000" ]]; then
    report_ok "${label} (${display_url})" "AAAA あり・接続成功 (HTTP ${http_code})"
  else
    report_ng "${label} (${display_url})" "つながらない (curl exit=${curl_rc})"
  fi
}

echo "=== 1. apt（イメージの既定） ==="
ubuntu_sources="/etc/apt/sources.list.d/ubuntu.sources"
if [[ -r "${ubuntu_sources}" ]]; then
  mapfile -t apt_uris < <(
    awk '
      /^[[:space:]]*#/ { next }
      /^URIs:[[:space:]]*/ {
        in_uris = 1
        sub(/^URIs:[[:space:]]*/, "")
        for (i = 1; i <= NF; i++) {
          if (!seen[$i]++) print $i
        }
        next
      }
      in_uris && /^[[:space:]]+[^[:space:]]/ {
        for (i = 1; i <= NF; i++) {
          if (!seen[$i]++) print $i
        }
        next
      }
      { in_uris = 0 }
    ' "${ubuntu_sources}"
  )

  if [[ "${#apt_uris[@]}" -eq 0 ]]; then
    report_ng "apt（イメージの既定）" "${ubuntu_sources} から URIs を取得できなかった"
  else
    for uri in "${apt_uris[@]}"; do
      while [[ "${uri}" == */ ]]; do
        uri="${uri%/}"
      done
      check_endpoint "apt（イメージの既定）" "${uri}/dists/noble/Release"
    done
  fi
else
  report_ng "apt（イメージの既定）" "${ubuntu_sources} が見つからない"
fi
echo

echo "=== 2. apt（本家・替え先） ==="
check_endpoint "apt（本家）" "http://archive.ubuntu.com/ubuntu/dists/noble/Release"
check_endpoint "apt（本家・セキュリティ）" "http://security.ubuntu.com/ubuntu/dists/noble-security/Release"
echo

echo "=== 3. 外部サービス ==="
check_endpoint "Tailscale controlplane" "https://controlplane.tailscale.com/"
check_endpoint "Tailscale pkgs" "https://pkgs.tailscale.com/stable/"
check_endpoint "Healthchecks.io" "https://hc-ping.com/"
check_endpoint "Cloudflare API" "https://api.cloudflare.com/client/v4/ips"
check_endpoint "UptimeRobot API" "https://api.uptimerobot.com/"
echo

echo "=== 4. 時刻合わせ ==="
ntp_sync="$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)"
ntp_server="$(timedatectl show-timesync -p ServerName --value 2>/dev/null || true)"

if [[ -z "${ntp_server}" ]] && command -v chronyc >/dev/null 2>&1; then
  chrony_out="$(chronyc sources 2>/dev/null || true)"
  ntp_server="$(printf '%s\n' "${chrony_out}" | awk '$1 == "^*" { print $2; exit }')"
  if [[ -z "${ntp_server}" ]]; then
    ntp_server="$(printf '%s\n' "${chrony_out}" | awk '$1 ~ /^\^/ { print $2; exit }')"
  fi
fi

if [[ -z "${ntp_server}" ]]; then
  ntp_server_display="（取得不可）"
elif is_ip_literal "${ntp_server}"; then
  ntp_server_display="（IPアドレスのため非表示）"
else
  ntp_server_display="${ntp_server}"
fi

if [[ "${ntp_sync}" == "yes" ]]; then
  report_ok "時刻合わせ" "NTPSynchronized=yes, サーバー=${ntp_server_display}"
else
  report_ng "時刻合わせ" "NTPSynchronized=${ntp_sync:-不明}, サーバー=${ntp_server_display}"
fi
echo

echo "=== 5. Tailscale netcheck ==="
if command -v tailscale >/dev/null 2>&1; then
  nc_rc=0
  nc_out="$(tailscale netcheck 2>&1)" || nc_rc=$?
  # * IPv6: 行には公開 IPv6 アドレスが含まれるため yes/no のみを抽出する。
  ts_ipv6="$(printf '%s\n' "${nc_out}" | sed -nE 's/^[[:space:]]*\*[[:space:]]*IPv6:[[:space:]]*(yes|no|true|false).*/\1/Ip' | head -n 1 || true)"
  ts_derp="$(printf '%s\n' "${nc_out}" | sed -nE 's/^[[:space:]]*\*[[:space:]]*Nearest DERP:[[:space:]]*(.+)$/\1/Ip' | head -n 1 | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' || true)"
  if [[ -n "${ts_derp}" ]] && is_ip_literal "${ts_derp}"; then
    ts_derp="（IPアドレスのため非表示）"
  fi
  if [[ "${nc_rc}" -eq 0 && ( "${ts_ipv6,,}" == "yes" || "${ts_ipv6,,}" == "true" ) ]]; then
    report_ok "Tailscale netcheck" "IPv6=${ts_ipv6}, 最寄りDERP=${ts_derp:-不明}"
  else
    report_ng "Tailscale netcheck" "IPv6=${ts_ipv6:-不明}, 最寄りDERP=${ts_derp:-不明} (exit=${nc_rc})"
  fi
else
  report_ng "Tailscale netcheck" "tailscale コマンドが見つからない"
fi
echo

echo "=== 結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
