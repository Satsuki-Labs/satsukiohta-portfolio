#!/usr/bin/env bash
# 本番 VM（portfolio-web）に Nginx の設定・仮ページ・logrotate・証明書の有効期限の監視を配置して反映する。
# 何度実行しても同じ結果になる。前提を満たさないときは何も変更せずに終了する。
# 配置または nginx -t が失敗したら、動かす直前の状態に戻す。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

verify_client=""
if [[ $# -eq 2 && "$1" == "--verify-client" && ( "$2" == "optional" || "$2" == "on" ) ]]; then
  verify_client="$2"
else
  printf 'Usage: %s --verify-client optional|on\n' "$0" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SRC_NGINX_CONF="${SCRIPT_DIR}/nginx.conf"
SRC_PORTFOLIO_CONF="${SCRIPT_DIR}/conf.d/portfolio.conf"
SRC_SEC_HEADERS="${SCRIPT_DIR}/portfolio/security-headers.conf"
SRC_SITE_INDEX="${SCRIPT_DIR}/portfolio/site-index.conf"
SRC_PLACEHOLDER="${SCRIPT_DIR}/placeholder/index.html"
SRC_LOGROTATE="${SCRIPT_DIR}/logrotate-nginx"
SRC_MAKE_REALIP="${SCRIPT_DIR}/make-realip-conf.sh"
SRC_CERT_SH="${SCRIPT_DIR}/portfolio-cert-check.sh"
SRC_CERT_SVC="${SCRIPT_DIR}/portfolio-cert-check.service"
SRC_CERT_TMR="${SCRIPT_DIR}/portfolio-cert-check.timer"

ORIGIN_CRT="/etc/ssl/portfolio/origin.crt"
ORIGIN_KEY="/etc/ssl/portfolio/origin.key"
AOP_CA_CRT="/etc/nginx/portfolio/aop-ca.crt"
AOP_CLIENT_CRT="/etc/nginx/portfolio/aop-client.crt"

MIN_NGINX_VER="1.24.0-2ubuntu7.21"
SET_NAME="cloudflare-v6"
INITIAL_BACKUP_DIR="/var/lib/portfolio/nginx-backup"
CHECK_SOCKET="/run/portfolio-nginx-check.sock"

# 0. 前提を確認する（1 つでも満たさなければ何も変更せずに終了する）。
for cmd in nginx dpkg-query dpkg openssl ipset systemctl ss curl; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

nginx_pkg_status="$(dpkg-query -W -f='${Status}' nginx 2>/dev/null || true)"
nginx_pkg_ver="$(dpkg-query -W -f='${Version}' nginx 2>/dev/null || true)"
if [[ "${nginx_pkg_status}" != "install ok installed" || -z "${nginx_pkg_ver}" ]]; then
  echo "Error: nginx パッケージが入っていません。何も変えずに終了します。" >&2
  exit 1
fi

if ! dpkg --compare-versions "${nginx_pkg_ver}" ge "${MIN_NGINX_VER}"; then
  echo "Error: nginx の版が古いです（現在: ${nginx_pkg_ver}、必要: ${MIN_NGINX_VER} 以上）。何も変えずに終了します。" >&2
  exit 1
fi

for src in \
  "${SRC_NGINX_CONF}" \
  "${SRC_PORTFOLIO_CONF}" \
  "${SRC_SEC_HEADERS}" \
  "${SRC_SITE_INDEX}" \
  "${SRC_PLACEHOLDER}" \
  "${SRC_LOGROTATE}" \
  "${SRC_MAKE_REALIP}" \
  "${SRC_CERT_SH}" \
  "${SRC_CERT_SVC}" \
  "${SRC_CERT_TMR}"; do
  if [[ ! -f "${src}" ]]; then
    echo "Error: 配置元のファイルが見つかりません: ${src}" >&2
    exit 1
  fi
done

for required_file in "${ORIGIN_CRT}" "${ORIGIN_KEY}" "${AOP_CA_CRT}" "${AOP_CLIENT_CRT}"; do
  if [[ ! -f "${required_file}" || ! -r "${required_file}" ]]; then
    echo "Error: 必要な証明書または鍵が見つかりません: ${required_file}" >&2
    exit 1
  fi
done

# 証明書と鍵が対になっていることを公開鍵の一致で確認する（ECDSA・RSA の両対応）。
if ! crt_pub="$(openssl x509 -in "${ORIGIN_CRT}" -pubkey -noout 2>/dev/null)"; then
  echo "Error: ${ORIGIN_CRT} から公開鍵を読み取れません。何も変えずに終了します。" >&2
  exit 1
fi
if ! key_pub="$(openssl pkey -in "${ORIGIN_KEY}" -pubout 2>/dev/null)"; then
  echo "Error: ${ORIGIN_KEY} から公開鍵を読み取れません。何も変えずに終了します。" >&2
  exit 1
fi
if [[ -z "${crt_pub}" || "${crt_pub}" != "${key_pub}" ]]; then
  echo "Error: ${ORIGIN_CRT} と ${ORIGIN_KEY} の公開鍵が一致しません。何も変えずに終了します。" >&2
  exit 1
fi

for cert_check in "${AOP_CA_CRT}" "${AOP_CLIENT_CRT}"; do
  if ! openssl x509 -in "${cert_check}" -noout >/dev/null 2>&1; then
    echo "Error: ${cert_check} を証明書として読み取れません。何も変えずに終了します。" >&2
    exit 1
  fi
done

if ! ipset_save_out="$(ipset list "${SET_NAME}" -output save 2>/dev/null)"; then
  echo "Error: ipset ${SET_NAME} が見つかりません。何も変えずに終了します。" >&2
  exit 1
fi

ipset_count="$(awk -v set_name="${SET_NAME}" '
  $1 == "add" && $2 == set_name && NF >= 3 { c++ }
  END { print c + 0 }
' <<< "${ipset_save_out}")"
if (( ipset_count < 1 )); then
  echo "Error: ipset ${SET_NAME} に範囲が1つもありません。何も変えずに終了します。" >&2
  exit 1
fi

# 1. 初回バックアップ（まだないときだけ）と、今回の一時バックアップを作成する。
if [[ ! -e "${INITIAL_BACKUP_DIR}" ]]; then
  install -d -m 0755 -o root -g root /var/lib/portfolio
  init_tmp="$(mktemp -d /var/lib/portfolio/.nginx-backup.tmp.XXXXXX)"
  if [[ -f /etc/nginx/nginx.conf ]]; then
    cp -a -- /etc/nginx/nginx.conf "${init_tmp}/nginx.conf"
  fi
  if [[ -d /etc/nginx/conf.d ]]; then
    cp -a -- /etc/nginx/conf.d "${init_tmp}/conf.d"
  fi
  if [[ -f /etc/logrotate.d/nginx ]]; then
    cp -a -- /etc/logrotate.d/nginx "${init_tmp}/logrotate-nginx"
  fi
  mv -- "${init_tmp}" "${INITIAL_BACKUP_DIR}"
fi

tmp_dir="$(mktemp -d)"
cleanup() {
  rm -rf -- "${tmp_dir}"
}
trap cleanup EXIT

save_dir="${tmp_dir}/prev"
mkdir -p -- "${save_dir}"

save_file_or_link() {
  local src="$1"
  local name="$2"
  if [[ -L "${src}" || -e "${src}" ]]; then
    cp -a -- "${src}" "${save_dir}/${name}"
    : > "${save_dir}/${name}.present"
  fi
}

save_dir_tree() {
  local src="$1"
  local name="$2"
  if [[ -d "${src}" ]]; then
    cp -a -- "${src}" "${save_dir}/${name}"
    : > "${save_dir}/${name}.present"
  fi
}

restore_file_or_link() {
  local dst="$1"
  local name="$2"
  if [[ -f "${save_dir}/${name}.present" ]]; then
    mkdir -p -- "$(dirname -- "${dst}")"
    rm -rf -- "${dst}"
    cp -a -- "${save_dir}/${name}" "${dst}"
  else
    rm -rf -- "${dst}"
  fi
}

restore_dir_tree() {
  local dst="$1"
  local name="$2"
  rm -rf -- "${dst}"
  if [[ -f "${save_dir}/${name}.present" ]]; then
    mkdir -p -- "$(dirname -- "${dst}")"
    cp -a -- "${save_dir}/${name}" "${dst}"
  fi
}

save_file_or_link "/etc/nginx/nginx.conf" "nginx.conf"
save_dir_tree "/etc/nginx/conf.d" "conf.d"
save_dir_tree "/etc/nginx/portfolio" "portfolio"
save_file_or_link "/etc/nginx/sites-enabled/default" "sites-enabled-default"
save_file_or_link "/etc/logrotate.d/nginx" "logrotate-nginx"
save_dir_tree "/var/www/portfolio-placeholder" "portfolio-placeholder"

rollback_prev() {
  restore_file_or_link "/etc/nginx/nginx.conf" "nginx.conf"
  restore_dir_tree "/etc/nginx/conf.d" "conf.d"
  restore_dir_tree "/etc/nginx/portfolio" "portfolio"
  restore_file_or_link "/etc/nginx/sites-enabled/default" "sites-enabled-default"
  restore_file_or_link "/etc/logrotate.d/nginx" "logrotate-nginx"
  restore_dir_tree "/var/www/portfolio-placeholder" "portfolio-placeholder"
}

# 2. ファイルを配置する。3. nginx -t を行う。失敗したら一時バックアップから直前の状態に戻す。
verify_tmp="${tmp_dir}/verify-client.conf"
{
  echo "# apply-nginx.sh が生成したファイル。手で編集しないこと。"
  printf 'ssl_verify_client %s;\n' "${verify_client}"
} > "${verify_tmp}"

deploy_and_test() {
  install -d -m 0755 -o root -g root /etc/nginx/conf.d /etc/nginx/portfolio /var/www/portfolio-placeholder || return 1
  install -m 0644 -o root -g root "${SRC_NGINX_CONF}" /etc/nginx/nginx.conf || return 1
  install -m 0644 -o root -g root "${SRC_PORTFOLIO_CONF}" /etc/nginx/conf.d/portfolio.conf || return 1
  install -m 0644 -o root -g root "${SRC_SEC_HEADERS}" /etc/nginx/portfolio/security-headers.conf || return 1
  install -m 0644 -o root -g root "${SRC_SITE_INDEX}" /etc/nginx/portfolio/site-index.conf || return 1
  install -m 0644 -o root -g root "${verify_tmp}" /etc/nginx/portfolio/verify-client.conf || return 1
  install -m 0644 -o root -g root "${SRC_PLACEHOLDER}" /var/www/portfolio-placeholder/index.html || return 1
  install -m 0644 -o root -g root "${SRC_LOGROTATE}" /etc/logrotate.d/nginx || return 1
  rm -f -- /etc/nginx/sites-enabled/default || return 1
  bash "${SRC_MAKE_REALIP}" --no-reload || return 1
  nginx -t || return 1
}

echo "=== Nginx 設定の配置と検証 ==="
if ! deploy_and_test; then
  echo "Error: 配置または nginx -t に失敗したため、動かす直前の状態に戻します。" >&2
  rollback_prev
  exit 1
fi
echo

# 4. 証明書の有効期限の監視を配置し、Nginx とタイマーを反映する。
echo "=== 証明書の見張りの配置と systemd 反映 ==="
install -d -m 0755 -o root -g root /usr/local/sbin /etc/systemd/system
install -m 0755 -o root -g root "${SRC_CERT_SH}" /usr/local/sbin/portfolio-cert-check.sh
install -m 0644 -o root -g root "${SRC_CERT_SVC}" /etc/systemd/system/portfolio-cert-check.service
install -m 0644 -o root -g root "${SRC_CERT_TMR}" /etc/systemd/system/portfolio-cert-check.timer

systemctl daemon-reload
systemctl enable nginx
if systemctl is-active --quiet nginx; then
  systemctl reload nginx
else
  systemctl start nginx
fi
systemctl enable --now portfolio-cert-check.timer
echo

# 5. 反映結果を確認する（どれが失敗しても最後まで進む）。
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

echo "=== 反映結果の確認 ==="

# 5-1. nginx.service が active（0.5 秒おきに最大 5 秒待つ）
nginx_state=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  nginx_state="$(systemctl is-active nginx.service 2>/dev/null || true)"
  if [[ "${nginx_state}" == "active" ]]; then
    break
  fi
  sleep 0.5
done
if [[ "${nginx_state}" == "active" ]]; then
  report_ok "nginx.service" "active"
else
  report_ng "nginx.service" "active ではない (state=${nginx_state:-不明})"
fi

# 5-2. ss -ltnH の待ち受け確認（0.5 秒おきに最大 5 秒待つ）
listen_ok=0
listen_detail=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  ss_out=""
  ss_rc=0
  ss_out="$(ss -ltnH 2>/dev/null)" || ss_rc=$?
  if [[ "${ss_rc}" -ne 0 ]]; then
    listen_detail="ss -ltnH の実行に失敗した (exit=${ss_rc})"
  else
    has_v6_443=0
    bad_sockets=()
    while IFS= read -r line; do
      [[ -n "${line//[[:space:]]/}" ]] || continue
      read -r _ _ _ local_addr _ <<< "${line}"
      if [[ "${local_addr}" == "[::]:443" ]]; then
        has_v6_443=1
      elif [[ "${local_addr}" == *:80 ]]; then
        bad_sockets+=("${local_addr}")
      elif [[ "${local_addr}" == *:443 && "${local_addr}" != \[*\]:443 ]]; then
        bad_sockets+=("${local_addr}")
      fi
    done <<< "${ss_out}"

    if (( has_v6_443 == 1 && ${#bad_sockets[@]} == 0 )); then
      listen_ok=1
      listen_detail="[::]:443 のみ待ち受け（80 番および IPv4 443 番なし）"
      break
    elif (( has_v6_443 == 0 )); then
      listen_detail="[::]:443 の待ち受けが見つからない"
    else
      listen_detail="意図しない待ち受けがある (${bad_sockets[*]})"
    fi
  fi
  sleep 0.5
done
if [[ "${listen_ok}" -eq 1 ]]; then
  report_ok "待ち受けポート" "${listen_detail}"
else
  report_ng "待ち受けポート" "${listen_detail}"
fi

# 5-3. nginx -V のモジュール確認
nginx_v_out=""
nginx_v_rc=0
nginx_v_out="$(nginx -V 2>&1)" || nginx_v_rc=$?
if [[ "${nginx_v_rc}" -ne 0 ]]; then
  report_ng "nginx -V" "実行に失敗した (exit=${nginx_v_rc})"
else
  missing_mods=()
  for mod in http_realip_module http_v2_module http_ssl_module; do
    if [[ "${nginx_v_out}" != *"${mod}"* ]]; then
      missing_mods+=("${mod}")
    fi
  done
  if (( ${#missing_mods[@]} == 0 )); then
    report_ok "nginx -V" "http_realip_module、http_v2_module、http_ssl_module を確認した"
  else
    report_ng "nginx -V" "不足しているモジュールがある (${missing_mods[*]})"
  fi
fi

# 5-4. nginx -T の設定確認（コメントを除いた行で ssl_early_data なし、ssl_verify_client が引数どおり）
nginx_t_out=""
nginx_t_rc=0
nginx_t_out="$(nginx -T 2>/dev/null)" || nginx_t_rc=$?
if [[ "${nginx_t_rc}" -ne 0 ]]; then
  report_ng "nginx -T" "実行に失敗した (exit=${nginx_t_rc})"
else
  stripped_conf="$(awk '
    {
      sub(/#.*$/, "")
      if ($0 ~ /[^[:space:]]/) {
        print
      }
    }
  ' <<< "${nginx_t_out}")"

  early_data_found=0
  if grep -Fq 'ssl_early_data' <<< "${stripped_conf}"; then
    early_data_found=1
  fi

  verify_values="$(awk '
    $1 == "ssl_verify_client" {
      val = $2
      sub(/;$/, "", val)
      print val
    }
  ' <<< "${stripped_conf}")"

  verify_ok=0
  verify_count=0
  verify_mismatch=0
  while IFS= read -r val; do
    [[ -n "${val}" ]] || continue
    verify_count=$((verify_count + 1))
    if [[ "${val}" != "${verify_client}" ]]; then
      verify_mismatch=1
    fi
  done <<< "${verify_values}"
  if (( verify_count > 0 && verify_mismatch == 0 )); then
    verify_ok=1
  fi

  if (( early_data_found == 0 && verify_ok == 1 )); then
    report_ok "nginx -T" "ssl_early_data なし、ssl_verify_client=${verify_client} を確認した"
  else
    reasons=()
    if (( early_data_found == 1 )); then
      reasons+=("ssl_early_data が含まれている")
    fi
    if (( verify_ok == 0 )); then
      reasons+=("ssl_verify_client が期待値(${verify_client})と一致しない")
    fi
    report_ng "nginx -T" "${reasons[*]}"
  fi
fi

# 5-5. 証明書の有効期限の監視のタイマーが active
cert_timer_state="$(systemctl is-active portfolio-cert-check.timer 2>/dev/null || true)"
if [[ "${cert_timer_state}" == "active" ]]; then
  report_ok "portfolio-cert-check.timer" "active"
else
  report_ng "portfolio-cert-check.timer" "active ではない (state=${cert_timer_state:-不明})"
fi

# 5-6. 確認用ソケットの応答（0.5 秒おきに最大 5 秒待つ）
check_socket_status() {
  local path="$1"
  local want="$2"
  local got=""
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    got="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 --unix-socket "${CHECK_SOCKET}" "http://localhost${path}" 2>/dev/null || true)"
    if [[ "${got}" == "${want}" ]]; then
      report_ok "確認用ソケットの ${path}" "${want}"
      return
    fi
    sleep 0.5
  done
  report_ng "確認用ソケットの ${path}" "${want} ではない (HTTP ${got:-不明})"
}
check_socket_status / 200
check_socket_status /nginx-status 204

echo
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
