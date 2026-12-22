#!/usr/bin/env bash
# 本番 VM（portfolio-web）に Portfolio API の実行ファイルと systemd ユニットを配置して反映する。
# 何度実行しても同じ結果になる。前提を満たさないときは何も変更せずに終了する。
# ユニットの検証・起動確認に失敗したとき、または途中で中断されたときは、ユニットファイルと current のリンク先を動かす直前の状態に戻す（作成したユーザーと releases/ の下は残す）。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SRC_BIN="${SCRIPT_DIR}/portfolio-api"
SRC_UNIT="${SCRIPT_DIR}/portfolio-api.service"

API_USER="portfolio_api"
API_SERVICE="portfolio-api.service"
DST_UNIT="/etc/systemd/system/${API_SERVICE}"
OPT_ROOT="/opt/portfolio"
RELEASES_DIR="${OPT_ROOT}/releases"
CURRENT_LINK="${OPT_ROOT}/current"
API_SOCKET="/run/portfolio-api/api.sock"
STATE_DIR="/var/lib/portfolio"

# 0. 前提を確認する（1 つでも満たさなければ何も変更せずに終了する）。
for cmd in od sha256sum adduser getent install ln mv rm cp readlink mktemp systemctl systemd-analyze curl ps ss stat runuser psql free awk tr tail; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

for src in "${SRC_BIN}" "${SRC_UNIT}"; do
  if [[ ! -f "${src}" || ! -r "${src}" ]]; then
    echo "Error: 配置元のファイルが見つからないか読めません: ${src}" >&2
    exit 1
  fi
done

elf_raw="$(od -An -tx1 -N20 -- "${SRC_BIN}" 2>/dev/null || true)"
elf_flat="${elf_raw//$'\n'/ }"
read -r -a elf_bytes <<< "${elf_flat}"
if (( ${#elf_bytes[@]} < 20 )) || \
   [[ "${elf_bytes[0]}" != "7f" || "${elf_bytes[1]}" != "45" || "${elf_bytes[2]}" != "4c" || "${elf_bytes[3]}" != "46" || \
      "${elf_bytes[4]}" != "02" || "${elf_bytes[5]}" != "01" || \
      "${elf_bytes[18]}" != "3e" || "${elf_bytes[19]}" != "00" ]]; then
  echo "Error: ${SRC_BIN} は ELF x86-64 の実行ファイルではありません。何も変えずに終了します。" >&2
  exit 1
fi

for svc in postgresql@16-main.service nginx.service; do
  if [[ "$(systemctl is-active "${svc}" 2>/dev/null || true)" != "active" ]]; then
    echo "Error: ${svc} が active ではありません。何も変えずに終了します。" >&2
    exit 1
  fi
done

if [[ ! -d "${STATE_DIR}" ]]; then
  echo "Error: ${STATE_DIR} が見つかりません。何も変えずに終了します。" >&2
  exit 1
fi

if [[ -e "${CURRENT_LINK}" && ! -L "${CURRENT_LINK}" ]]; then
  echo "Error: ${CURRENT_LINK} がシンボリックリンクではありません。何も変えずに終了します。" >&2
  exit 1
fi

src_sha_line="$(sha256sum -- "${SRC_BIN}")"
src_sha256="${src_sha_line%% *}"
version="manual-${src_sha256:0:12}"
release_dir="${RELEASES_DIR}/${version}"
release_bin_dir="${release_dir}/bin"
release_bin="${release_bin_dir}/portfolio-api"

if [[ -e "${release_dir}" ]]; then
  if [[ ! -d "${release_dir}" || ! -f "${release_bin}" ]]; then
    echo "Error: 既存のディレクトリ ${release_dir} に実行ファイルがありません。何も変えずに終了します。" >&2
    exit 1
  fi
  existing_sha_line="$(sha256sum -- "${release_bin}")"
  existing_sha256="${existing_sha_line%% *}"
  if [[ "${existing_sha256}" != "${src_sha256}" ]]; then
    echo "Error: ${release_bin} の SHA-256 が配置元と一致しません。何も変えずに終了します。" >&2
    exit 1
  fi
fi

# 状態の変数、戻すための関数、trap を、変更を始める前に用意する。
tmp_dir=""
release_tmp=""
prev_current_present=0
prev_current_target=""
prev_unit_present=0
tmp_link=""
need_restore=0
need_restart_on_restore=0

# active かつ /api/health が 200 を返すまで、0.5 秒おきに最大 10 秒待つ。
wait_api_ready() {
  local i code deadline=$((SECONDS + 10))
  for ((i = 0; i <= 20 && SECONDS <= deadline; i++)); do
    if [[ "$(systemctl is-active "${API_SERVICE}" 2>/dev/null || true)" == "active" ]]; then
      code="$(curl --connect-timeout 1 --max-time 2 --unix-socket "${API_SOCKET}" -s -o /dev/null -w '%{http_code}' http://localhost/api/health 2>/dev/null || true)"
      if [[ "${code}" == "200" ]]; then
        return 0
      fi
    fi
    if (( i < 20 )); then
      sleep 0.5
    fi
  done
  return 1
}

switch_current_link() {
  local target="$1"
  local link_tmp=""
  link_tmp="$(mktemp -u "${OPT_ROOT}/.current.tmp.XXXXXX")" || return 1
  tmp_link="${link_tmp}"
  if ! ln -s -- "${target}" "${link_tmp}"; then
    rm -f -- "${link_tmp}" || true
    tmp_link=""
    return 1
  fi
  if ! mv -T -- "${link_tmp}" "${CURRENT_LINK}"; then
    rm -f -- "${link_tmp}" || true
    tmp_link=""
    return 1
  fi
  tmp_link=""
}

restore_unit_file() {
  local dst_dir="${DST_UNIT%/*}"
  local dst_base="${DST_UNIT##*/}"
  local unit_tmp=""
  unit_tmp="$(mktemp "${dst_dir}/.${dst_base}.restore.XXXXXX")" || return 1
  if ! cp -a --remove-destination -- "${tmp_dir}/prev-unit.service" "${unit_tmp}"; then
    rm -f -- "${unit_tmp}" || true
    return 1
  fi
  if ! mv -f -- "${unit_tmp}" "${DST_UNIT}"; then
    rm -f -- "${unit_tmp}" || true
    return 1
  fi
}

restore_prev() {
  if [[ "${prev_unit_present}" -eq 1 ]]; then
    if [[ "${prev_current_present}" -eq 1 ]]; then
      switch_current_link "${prev_current_target}" || echo "Warning: ${CURRENT_LINK} の復元に失敗しました。" >&2
    else
      rm -f -- "${CURRENT_LINK}" || true
    fi
    restore_unit_file || echo "Warning: ${DST_UNIT} の復元に失敗しました。" >&2
    systemctl daemon-reload || true
    # 再起動の前に失敗したときは、稼働中の API に触れない。
    if [[ "${need_restart_on_restore}" -eq 1 ]]; then
      # 起動に失敗し続けると start-limit に達し、前のバージョンも起動できなくなるため、先に失敗回数をリセットする。
      systemctl reset-failed "${API_SERVICE}" >/dev/null 2>&1 || true
      if ! systemctl restart "${API_SERVICE}" || ! wait_api_ready; then
        echo "Warning: 戻した後の ${API_SERVICE} が /api/health に応答しません。API は停止している可能性があります。" >&2
      fi
    fi
  else
    systemctl disable --now "${API_SERVICE}" >/dev/null 2>&1 || true
    rm -f -- "${DST_UNIT}" || true
    if [[ "${prev_current_present}" -eq 1 ]]; then
      switch_current_link "${prev_current_target}" || echo "Warning: ${CURRENT_LINK} の復元に失敗しました。" >&2
    else
      rm -f -- "${CURRENT_LINK}" || true
    fi
    systemctl daemon-reload || true
    systemctl reset-failed "${API_SERVICE}" >/dev/null 2>&1 || true
  fi
}

cleanup() {
  trap '' INT TERM HUP
  if [[ -n "${tmp_link}" ]]; then
    rm -f -- "${tmp_link}" || true
  fi
  if [[ -n "${release_tmp}" && -d "${release_tmp}" ]]; then
    rm -rf -- "${release_tmp}" || true
  fi
  if [[ "${need_restore}" -eq 1 ]]; then
    echo "動かす直前の状態に戻します。" >&2
    restore_prev
    echo "詳細は journalctl -u ${API_SERVICE} を確認してください。" >&2
  fi
  if [[ -n "${tmp_dir}" && -d "${tmp_dir}" ]]; then
    rm -rf -- "${tmp_dir}" || true
  fi
}

on_signal() {
  echo "Error: 中断シグナルを受けたため終了します。" >&2
  exit 1
}

trap cleanup EXIT
trap on_signal INT TERM HUP

# 現在の current のリンク先とユニットファイルを記録する。
tmp_dir="$(mktemp -d)"
if [[ -L "${CURRENT_LINK}" ]]; then
  prev_current_present=1
  prev_current_target="$(readlink -- "${CURRENT_LINK}")"
fi

if [[ -L "${DST_UNIT}" || -e "${DST_UNIT}" ]]; then
  cp -a -- "${DST_UNIT}" "${tmp_dir}/prev-unit.service"
  prev_unit_present=1
fi

# 1. OS ユーザー portfolio_api を確認・作成する。
if passwd_entry="$(getent passwd "${API_USER}" 2>/dev/null)"; then
  IFS=':' read -r _ _ user_uid _ _ _ user_shell <<< "${passwd_entry}"
  if [[ "${user_shell}" != "/usr/sbin/nologin" ]] || ! [[ "${user_uid}" =~ ^[0-9]+$ ]] || (( user_uid >= 1000 )); then
    echo "Error: 既存のユーザー ${API_USER} の設定が想定と異なります（UID=${user_uid}, shell=${user_shell}）。何も変えずに終了します。" >&2
    exit 1
  fi
  if ! getent group "${API_USER}" >/dev/null 2>&1; then
    echo "Error: 既存のユーザー ${API_USER} に対応するグループが見つかりません。何も変えずに終了します。" >&2
    exit 1
  fi
else
  adduser --system --group --no-create-home --home /nonexistent --shell /usr/sbin/nologin "${API_USER}"
fi

# 2. 実行ファイルをバージョンごとのディレクトリに配置する。
install -d -m 0755 -o root -g root "${OPT_ROOT}" "${RELEASES_DIR}"
if [[ ! -e "${release_dir}" ]]; then
  # 一時ディレクトリで組み立ててから名前を変え、途中で止まっても不完全なバージョンのディレクトリが残らないようにする。
  release_tmp="$(mktemp -d "${RELEASES_DIR}/.release.tmp.XXXXXX")"
  chmod 0755 "${release_tmp}"
  install -d -m 0755 -o root -g root "${release_tmp}/bin"
  install -m 0755 -o root -g root -- "${SRC_BIN}" "${release_tmp}/bin/portfolio-api"
  mv -T -- "${release_tmp}" "${release_dir}"
  release_tmp=""
fi

# 3. ユニットファイルを配置して current を切り替え、検証・有効化・再起動を行う。
echo "=== API ユニットとバージョンの反映 ==="
need_restore=1
install -m 0644 -o root -g root -- "${SRC_UNIT}" "${DST_UNIT}"
switch_current_link "${release_dir}"

if ! systemd-analyze verify "${DST_UNIT}"; then
  echo "Error: systemd-analyze verify に失敗しました。" >&2
  exit 1
fi

systemctl daemon-reload
systemctl enable "${API_SERVICE}"
need_restart_on_restore=1
restart_rc=0
systemctl restart "${API_SERVICE}" || restart_rc=$?
if [[ "${restart_rc}" -ne 0 ]]; then
  echo "Error: ${API_SERVICE} の再起動に失敗しました (exit=${restart_rc})。" >&2
  exit 1
fi

# 4. 起動を待つ。
if ! wait_api_ready; then
  echo "Error: ${API_SERVICE} の起動または /api/health の確認がタイムアウトしました。" >&2
  exit 1
fi

need_restore=0
echo

# 5. 反映結果を検証する（どれが失敗しても最後まで進む）。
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

# 5-1. ユニットが active で enabled
svc_active="$(systemctl is-active "${API_SERVICE}" 2>/dev/null || true)"
svc_enabled="$(systemctl is-enabled "${API_SERVICE}" 2>/dev/null || true)"
if [[ "${svc_active}" == "active" && "${svc_enabled}" == "enabled" ]]; then
  report_ok "${API_SERVICE}" "active / enabled"
else
  report_ng "${API_SERVICE}" "active=${svc_active:-不明}, enabled=${svc_enabled:-不明}"
fi

# 5-2. プロセスの実効ユーザーが portfolio_api
main_pid="$(systemctl show -p MainPID --value "${API_SERVICE}" 2>/dev/null || true)"
if [[ "${main_pid}" =~ ^[1-9][0-9]*$ ]]; then
  ps_out="$(ps -p "${main_pid}" -o user:32= 2>/dev/null || true)"
  proc_user="${ps_out//[[:space:]]/}"
  if [[ "${proc_user}" == "${API_USER}" ]]; then
    report_ok "実行ユーザー" "${proc_user} (PID=${main_pid})"
  else
    report_ng "実行ユーザー" "期待値=${API_USER}, 実際=${proc_user:-不明} (PID=${main_pid})"
  fi
else
  report_ng "実行ユーザー" "MainPID を取得できない (MainPID=${main_pid:-空})"
fi

# 5-3. /run/portfolio-api/api.sock がソケットでパーミッションが 666
if [[ -S "${API_SOCKET}" ]]; then
  sock_perm="$(stat -c '%a' -- "${API_SOCKET}" 2>/dev/null || true)"
  if [[ "${sock_perm}" == "666" ]]; then
    report_ok "Unix ソケット" "${API_SOCKET} (mode=${sock_perm})"
  else
    report_ng "Unix ソケット" "${API_SOCKET} のパーミッションが 666 ではない (mode=${sock_perm:-不明})"
  fi
else
  report_ng "Unix ソケット" "${API_SOCKET} がソケットとして存在しない"
fi

# 5-4. TCP/UDP の待ち受けに API プロセスが含まれない
ss_tcp_rc=0
ss_udp_rc=0
ss_tcp="$(ss -ltnpH 2>/dev/null)" || ss_tcp_rc=$?
ss_udp="$(ss -lunpH 2>/dev/null)" || ss_udp_rc=$?
if [[ "${ss_tcp_rc}" -ne 0 || "${ss_udp_rc}" -ne 0 ]]; then
  report_ng "TCP/UDP 待ち受け" "ss の実行に失敗した (tcp_exit=${ss_tcp_rc}, udp_exit=${ss_udp_rc})"
elif ! [[ "${main_pid}" =~ ^[1-9][0-9]*$ ]]; then
  report_ng "TCP/UDP 待ち受け" "MainPID が不明のため確認できない"
elif [[ "${ss_tcp}" != *"pid=${main_pid},"* && "${ss_udp}" != *"pid=${main_pid},"* ]]; then
  report_ok "TCP/UDP 待ち受け" "なし（pid=${main_pid} の TCP/UDP 待ち受けなし）"
else
  report_ng "TCP/UDP 待ち受け" "pid=${main_pid} の TCP または UDP 待ち受けが見つかった"
fi

# 5-5. ソケット経由の GET /api/health が 200・{"status":"ok"}・Cache-Control: no-store
health_headers="${tmp_dir}/health.headers"
health_body="${tmp_dir}/health.body"
health_rc=0
health_code="$(curl --connect-timeout 2 --max-time 5 --unix-socket "${API_SOCKET}" -sS -D "${health_headers}" -o "${health_body}" -w '%{http_code}' http://localhost/api/health 2>/dev/null)" || health_rc=$?
if [[ "${health_rc}" -ne 0 ]]; then
  report_ng "GET /api/health" "curl の実行に失敗した (exit=${health_rc})"
else
  body_compact="$(tr -d '[:space:]' < "${health_body}")"
  cache_control="$(awk '
    {
      line = $0
      sub(/\r$/, "", line)
      colon = index(line, ":")
      if (colon > 0) {
        name = tolower(substr(line, 1, colon - 1))
        if (name == "cache-control") {
          val = substr(line, colon + 1)
          sub(/^[[:space:]]+/, "", val)
          sub(/[[:space:]]+$/, "", val)
          print val
        }
      }
    }
  ' "${health_headers}")"

  if [[ "${health_code}" == "200" && "${body_compact}" == '{"status":"ok"}' && "${cache_control}" == "no-store" ]]; then
    report_ok "GET /api/health" "200, body=${body_compact}, Cache-Control=${cache_control}"
  else
    report_ng "GET /api/health" "code=${health_code}, body=${body_compact}, Cache-Control=${cache_control:-なし}"
  fi
fi

# 5-6. ソケット経由の POST /api/health が 405
post_rc=0
post_code="$(curl --connect-timeout 2 --max-time 5 --unix-socket "${API_SOCKET}" -sS -X POST -o /dev/null -w '%{http_code}' http://localhost/api/health 2>/dev/null)" || post_rc=$?
if [[ "${post_rc}" -eq 0 && "${post_code}" == "405" ]]; then
  report_ok "POST /api/health" "405"
else
  report_ng "POST /api/health" "code=${post_code:-不明} (exit=${post_rc})"
fi

# 5-7. portfolio_api ユーザーで peer 認証により DB portfolio に接続できる
db_rc=0
db_user="$(runuser -u "${API_USER}" -- psql -X -At -d portfolio -c 'SELECT current_user' 2>/dev/null)" || db_rc=$?
if [[ "${db_rc}" -eq 0 && "${db_user}" == "${API_USER}" ]]; then
  report_ok "DB peer 認証" "current_user=${db_user}"
else
  report_ng "DB peer 認証" "current_user=${db_user:-不明} (exit=${db_rc})"
fi

# 5-8. 実行ファイルと親ディレクトリの所有者が root で、グループ・その他に書き込み権限がない
resolved_current="$(readlink -f -- "${CURRENT_LINK}" 2>/dev/null || true)"
resolved_bin="$(readlink -f -- "${CURRENT_LINK}/bin/portfolio-api" 2>/dev/null || true)"
if [[ -z "${resolved_current}" || -z "${resolved_bin}" || "${resolved_bin}" != "${resolved_current}/bin/portfolio-api" ]]; then
  report_ng "実行ファイルの権限" "${CURRENT_LINK}/bin/portfolio-api の実体を解決できない"
else
  perm_issues=()
  for check_path in "${OPT_ROOT}" "${RELEASES_DIR}" "${resolved_current}" "${resolved_current}/bin" "${resolved_bin}"; do
    owner="$(stat -c '%U' -- "${check_path}" 2>/dev/null || true)"
    mode="$(stat -c '%a' -- "${check_path}" 2>/dev/null || true)"
    if [[ "${owner}" != "root" ]] || ! [[ "${mode}" =~ ^[0-7]+$ ]]; then
      perm_issues+=("${check_path}(owner=${owner:-不明},mode=${mode:-不明})")
      continue
    fi
    if (( (8#${mode} & 8#0022) != 0 )); then
      perm_issues+=("${check_path}(mode=${mode})")
    fi
  done
  if (( ${#perm_issues[@]} == 0 )); then
    report_ok "実行ファイルの権限" "root 所有かつグループ・その他の書き込み権限なし"
  else
    report_ng "実行ファイルの権限" "不備あり (${perm_issues[*]})"
  fi
fi
echo

# 6. 参考情報を出力する（OK・NG には含めない）。
echo "=== 参考情報（OK/NG には含めない） ==="
systemctl show "${API_SERVICE}" -p MemoryCurrent -p MemoryPeak || true
sec_out="$(systemd-analyze security "${API_SERVICE}" 2>/dev/null || true)"
if [[ -n "${sec_out}" ]]; then
  tail -n 1 <<< "${sec_out}"
fi
free -m || true
echo

# 7. OK と NG の数を出力し、NG があれば 1 で終了する。
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
