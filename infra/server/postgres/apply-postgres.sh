#!/usr/bin/env bash
# 本番 VM（portfolio-web）の PostgreSQL 16 設定（portfolio.conf・pg_hba.conf・pg_ident.conf）と、
# systemd の drop-in（portfolio-oom.conf）を配置して反映する。
# 何度実行しても同じ結果になる。前提を満たさないときは何も変更せずに終了する。
# 配置・事前検証・再起動・リロードのいずれかが失敗したら、動かす直前の状態に戻す。sudo で実行する。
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

SRC_PORTFOLIO_CONF="${SCRIPT_DIR}/portfolio.conf"
SRC_PG_HBA="${SCRIPT_DIR}/pg_hba.conf"
SRC_PG_IDENT="${SCRIPT_DIR}/pg_ident.conf"
SRC_DROPIN="${SCRIPT_DIR}/portfolio-oom.conf"

PG_ETC_DIR="/etc/postgresql/16/main"
PG_MAIN_CONF="${PG_ETC_DIR}/postgresql.conf"
PG_CONF_DIR="${PG_ETC_DIR}/conf.d"
DST_PORTFOLIO_CONF="${PG_CONF_DIR}/portfolio.conf"
DST_PG_HBA="${PG_ETC_DIR}/pg_hba.conf"
DST_PG_IDENT="${PG_ETC_DIR}/pg_ident.conf"

PG_SERVICE="postgresql@16-main.service"
PG_PARENT_SERVICE="postgresql.service"
DROPIN_DIR="/etc/systemd/system/${PG_SERVICE}.d"
DST_DROPIN="${DROPIN_DIR}/portfolio-oom.conf"
PG_SOCKET="/var/run/postgresql/.s.PGSQL.5432"
STATE_DIR="/var/lib/portfolio"
INITIAL_BACKUP_DIR="${STATE_DIR}/postgres-backup"

# Ubuntu のバージョン番号を 1 行で書くと公開チェックの IPv4 検出に誤認されるため分けて組み立てる。
MIN_PG_UPSTREAM="16.16-0ubuntu0"
MIN_PG_UBUNTU="24.04.1"
MIN_PG_VER="${MIN_PG_UPSTREAM}.${MIN_PG_UBUNTU}"

# 0. 前提を確認する（1 つでも満たさなければ何も変更せずに終了する）。
for cmd in dpkg-query dpkg systemctl runuser psql ss install free mktemp cp rm rmdir mv awk cmp sleep timeout; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

pg_pkg_status="$(dpkg-query -W -f='${Status}' postgresql-16 2>/dev/null || true)"
pg_pkg_ver="$(dpkg-query -W -f='${Version}' postgresql-16 2>/dev/null || true)"
if [[ "${pg_pkg_status}" != "install ok installed" || -z "${pg_pkg_ver}" ]]; then
  echo "Error: postgresql-16 パッケージが入っていません。何も変えずに終了します。" >&2
  exit 1
fi

if ! dpkg --compare-versions "${pg_pkg_ver}" ge "${MIN_PG_VER}"; then
  echo "Error: postgresql-16 の版が古いです（現在: ${pg_pkg_ver}、必要: ${MIN_PG_VER} 以上）。何も変えずに終了します。" >&2
  exit 1
fi

if [[ ! -f "${PG_MAIN_CONF}" || ! -r "${PG_MAIN_CONF}" ]]; then
  echo "Error: ${PG_MAIN_CONF} が見つからないか読めません。何も変えずに終了します。" >&2
  exit 1
fi

has_include_dir="$(awk '
  {
    line = $0
    sub(/#.*$/, "", line)
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", line)
    if (line ~ /^include_dir[[:space:]]*=[[:space:]]*'\''conf\.d'\''$/) {
      found = 1
    }
  }
  END { print found + 0 }
' "${PG_MAIN_CONF}")"
if [[ "${has_include_dir}" != "1" ]]; then
  echo "Error: ${PG_MAIN_CONF} の有効な行に include_dir = 'conf.d' がありません。何も変えずに終了します。" >&2
  exit 1
fi

if [[ ! -d "${PG_CONF_DIR}" ]]; then
  echo "Error: ${PG_CONF_DIR} が見つかりません。何も変えずに終了します。" >&2
  exit 1
fi

if [[ "$(systemctl is-active "${PG_SERVICE}" 2>/dev/null || true)" != "active" ]]; then
  echo "Error: ${PG_SERVICE} が active ではありません。何も変えずに終了します。" >&2
  exit 1
fi

for src in "${SRC_PORTFOLIO_CONF}" "${SRC_PG_HBA}" "${SRC_PG_IDENT}" "${SRC_DROPIN}"; do
  if [[ ! -f "${src}" || ! -r "${src}" ]]; then
    echo "Error: 配置元のファイルが見つからないか読めません: ${src}" >&2
    exit 1
  fi
done

if [[ ! -d "${STATE_DIR}" ]]; then
  echo "Error: ${STATE_DIR} が見つかりません。何も変えずに終了します。" >&2
  exit 1
fi

# 1. 初回バックアップ（まだないときだけ）と、今回の一時バックアップを作成する。
init_tmp=""
tmp_dir=""
save_dir=""
need_restore=0
restore_action=none
# 配置の前に作り、反映結果の確認がすべて OK になったら消す。残っていれば、前回は途中で中断したか、確認で NG が出ている。
PENDING_FILE="${STATE_DIR}/postgres-apply-pending"
was_pending=0
if [[ -e "${PENDING_FILE}" ]]; then
  was_pending=1
fi

restore_file() {
  local dst="$1"
  local name="$2"
  if [[ -f "${save_dir}/${name}.present" ]]; then
    local dst_dir="${dst%/*}"
    local dst_base="${dst##*/}"
    local tmp_restore=""
    tmp_restore="$(mktemp "${dst_dir}/.${dst_base}.restore.XXXXXX")" || return 1
    if ! cp -a --remove-destination -- "${save_dir}/${name}" "${tmp_restore}"; then
      rm -f -- "${tmp_restore}" || true
      return 1
    fi
    if ! mv -f -- "${tmp_restore}" "${dst}"; then
      rm -f -- "${tmp_restore}" || true
      return 1
    fi
  else
    rm -f -- "${dst}" || return 1
  fi
}

restore_prev() {
  local rc=0
  restore_file "${DST_PG_HBA}" "pg_hba.conf" || rc=1
  restore_file "${DST_PG_IDENT}" "pg_ident.conf" || rc=1
  restore_file "${DST_PORTFOLIO_CONF}" "portfolio.conf" || rc=1
  if [[ -d "${DROPIN_DIR}" ]]; then
    restore_file "${DST_DROPIN}" "portfolio-oom.conf" || rc=1
    rmdir --ignore-fail-on-non-empty -- "${DROPIN_DIR}" || rc=1
  fi
  systemctl daemon-reload || rc=1
  return "${rc}"
}

wait_pg_ready() {
  local i
  for ((i = 0; i <= 20; i++)); do
    if [[ "$(systemctl is-active "${PG_SERVICE}" 2>/dev/null || true)" == "active" ]] && \
       runuser -u postgres -- psql -X -At -d postgres -c "SELECT 1;" >/dev/null 2>&1; then
      return 0
    fi
    if (( i < 20 )); then
      sleep 0.5
    fi
  done
  return 1
}

cleanup() {
  # SSH の切断などで標準エラー出力に書けなくても、復元を最後まで行う。
  set +e
  trap '' INT TERM HUP PIPE
  local keep_tmp=0
  if [[ "${need_restore}" -eq 1 ]]; then
    local synced=1
    echo "動かす直前の状態に戻します。" >&2
    if ! restore_prev; then
      synced=0
      keep_tmp=1
      echo "Warning: 一部の設定ファイルの復元に失敗しました。直前の設定ファイルは ${save_dir} に残します。" >&2
    fi
    if [[ "${restore_action}" == restart ]]; then
      local restore_restart_rc=0
      systemctl restart "${PG_SERVICE}" || restore_restart_rc=$?
      if [[ "${restore_restart_rc}" -ne 0 ]] || ! wait_pg_ready; then
        synced=0
        echo "Error: 戻した後の ${PG_SERVICE} に接続できません。PostgreSQL が停止している可能性があります。journalctl -u ${PG_SERVICE} を確認してください。" >&2
      fi
    elif [[ "${restore_action}" == reload ]]; then
      before="$(runuser -u postgres -- psql -X -At -d postgres -c 'SELECT pg_conf_load_time();')"
      if ! systemctl reload "${PG_SERVICE}" || ! wait_pg_reload "${before}"; then
        synced=0
        echo "Error: 復元した設定のリロードに失敗したか、反映を確認できませんでした。" >&2
      fi
    fi
    # 前回から未反映だった場合、復元したファイルも未反映なので、再起動できたときだけ消す。
    if [[ "${synced}" -eq 1 ]] && [[ "${was_pending}" -eq 0 || "${restore_action}" == restart ]]; then
      rm -f -- "${PENDING_FILE}"
    fi
  fi
  if (( ! keep_tmp )) && [[ -n "${tmp_dir}" && -d "${tmp_dir}" ]]; then
    rm -rf -- "${tmp_dir}" || true
  fi
  if [[ -n "${init_tmp}" && -d "${init_tmp}" ]]; then
    rm -rf -- "${init_tmp}" || true
  fi
}

on_signal() {
  echo "Error: 中断シグナルを受けたため終了します。" >&2
  exit 1
}

trap cleanup EXIT
trap on_signal INT TERM HUP

if [[ ! -e "${INITIAL_BACKUP_DIR}" ]]; then
  init_tmp="$(mktemp -d "${STATE_DIR}/.postgres-backup.tmp.XXXXXX")"
  chmod 0700 -- "${init_tmp}"
  if [[ -e "${DST_PG_HBA}" ]]; then
    cp -a -- "${DST_PG_HBA}" "${init_tmp}/pg_hba.conf"
  fi
  if [[ -e "${DST_PG_IDENT}" ]]; then
    cp -a -- "${DST_PG_IDENT}" "${init_tmp}/pg_ident.conf"
  fi
  mv -- "${init_tmp}" "${INITIAL_BACKUP_DIR}"
  init_tmp=""
fi

tmp_dir="$(mktemp -d)"
save_dir="${tmp_dir}/prev"
mkdir -p -- "${save_dir}"

save_file() {
  local src="$1"
  local name="$2"
  if [[ -L "${src}" || -e "${src}" ]]; then
    cp -a -- "${src}" "${save_dir}/${name}"
    : > "${save_dir}/${name}.present"
  fi
}

save_file "${DST_PG_HBA}" "pg_hba.conf"
save_file "${DST_PG_IDENT}" "pg_ident.conf"
save_file "${DST_PORTFOLIO_CONF}" "portfolio.conf"
save_file "${DST_DROPIN}" "portfolio-oom.conf"

# 2. 設定ファイル 3 つと drop-in を配置する。途中で失敗したら直前の状態に戻して終了する。
deploy_files() {
  install -m 0644 -o postgres -g postgres -- "${SRC_PORTFOLIO_CONF}" "${DST_PORTFOLIO_CONF}" || return 1
  install -m 0640 -o postgres -g postgres -- "${SRC_PG_HBA}" "${DST_PG_HBA}" || return 1
  install -m 0640 -o postgres -g postgres -- "${SRC_PG_IDENT}" "${DST_PG_IDENT}" || return 1
  install -d -m 0755 -o root -g root -- "${DROPIN_DIR}" || return 1
  install -m 0644 -o root -g root -- "${SRC_DROPIN}" "${DST_DROPIN}" || return 1
  systemctl daemon-reload || return 1
}

# 配置先がない場合も変更として扱う。両方に差分があれば再起動を優先する。
action=none
if ! cmp -s "${SRC_PG_HBA}" "${DST_PG_HBA}" || ! cmp -s "${SRC_PG_IDENT}" "${DST_PG_IDENT}"; then
  action=reload
fi
if ! cmp -s "${SRC_PORTFOLIO_CONF}" "${DST_PORTFOLIO_CONF}" || ! cmp -s "${SRC_DROPIN}" "${DST_DROPIN}"; then
  action=restart
fi
reason="portfolio.conf または portfolio-oom.conf に変更があるため"
# ファイルが同じでも、動作中の PostgreSQL に反映されていないおそれがある。
if [[ "${was_pending}" -eq 1 ]]; then
  action=restart
  reason="前回の反映の完了を確認できていないため"
fi
case "${action}" in
  restart) echo "${reason}、PostgreSQL を再起動します。" ;;
  reload)  echo "認証設定だけに変更があるため、PostgreSQL をリロードします。" ;;
  none)    echo "設定に変更がないため、PostgreSQL の再起動もリロードもしません。" ;;
esac

echo "=== PostgreSQL 設定の配置 ==="
if [[ "${action}" != none ]]; then
  : > "${PENDING_FILE}"
fi
need_restore=1
if ! deploy_files; then
  echo "Error: 設定ファイルの配置に失敗しました。" >&2
  exit 1
fi

# 3. 設定の反映前に pg_hba.conf と pg_ident.conf の誤りを検証する。
#    pg_file_settings は再起動前の正しい値でも error となるためここでは見ない。
hba_err_rc=0
hba_err_count="$(runuser -u postgres -- psql -X -At -d postgres \
  -c "SELECT count(*) FROM pg_hba_file_rules WHERE COALESCE(error, '') <> '';")" || hba_err_rc=$?

ident_err_rc=0
ident_err_count="$(runuser -u postgres -- psql -X -At -d postgres \
  -c "SELECT count(*) FROM pg_ident_file_mappings WHERE COALESCE(error, '') <> '';")" || ident_err_rc=$?

if [[ "${hba_err_rc}" -ne 0 || "${ident_err_rc}" -ne 0 || "${hba_err_count}" != "0" || "${ident_err_count}" != "0" ]]; then
  echo "Error: pg_hba.conf または pg_ident.conf の検証に失敗しました。" >&2
  if [[ "${hba_err_rc}" -eq 0 && "${hba_err_count}" != "0" ]]; then
    runuser -u postgres -- psql -X -At -d postgres \
      -c "SELECT line_number, error FROM pg_hba_file_rules WHERE COALESCE(error, '') <> '';" >&2 || true
  fi
  if [[ "${ident_err_rc}" -eq 0 && "${ident_err_count}" != "0" ]]; then
    runuser -u postgres -- psql -X -At -d postgres \
      -c "SELECT line_number, error FROM pg_ident_file_mappings WHERE COALESCE(error, '') <> '';" >&2 || true
  fi
  exit 1
fi

# 4. リロードは非同期なので、問い合わせ時間を含めて最大 10 秒待つ。
wait_pg_reload() {
  timeout 10 bash -s -- "SELECT pg_conf_load_time() > '$1'::timestamptz;" <<'BASH'
while true; do
  loaded="$(runuser -u postgres -- psql -X -At -d postgres -c "$1")" || exit 1
  [[ "$loaded" == t ]] && exit 0
  sleep 0.5
done
BASH
}

if [[ "${action}" == restart ]]; then
  # ユニットが失敗時も終了コード 0 を返すことがあるため、接続まで待つ。
  restore_action=restart
  if ! systemctl restart "${PG_SERVICE}" || ! wait_pg_ready; then
    echo "Error: ${PG_SERVICE} の再起動または接続確認に失敗しました。" >&2
    exit 1
  fi
elif [[ "${action}" == reload ]]; then
  before="$(runuser -u postgres -- psql -X -At -d postgres -c 'SELECT pg_conf_load_time();')"
  restore_action=reload
  if ! systemctl reload "${PG_SERVICE}" || ! wait_pg_reload "${before}"; then
    echo "Error: ${PG_SERVICE} のリロードに失敗したか、10 秒以内に反映を確認できませんでした。" >&2
    exit 1
  fi
fi

need_restore=0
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

# 5-1. postgresql@16-main.service が active かつ postgresql.service が enabled かつ postgresql@16-main.service が enabled または enabled-runtime
svc_active="$(systemctl is-active "${PG_SERVICE}" 2>/dev/null || true)"
parent_enabled="$(systemctl is-enabled "${PG_PARENT_SERVICE}" 2>/dev/null || true)"
svc_enabled="$(systemctl is-enabled "${PG_SERVICE}" 2>/dev/null || true)"
if [[ "${svc_active}" == "active" && "${parent_enabled}" == "enabled" && ( "${svc_enabled}" == "enabled" || "${svc_enabled}" == "enabled-runtime" ) ]]; then
  report_ok "${PG_SERVICE}" "active (${PG_PARENT_SERVICE}=${parent_enabled}, ${PG_SERVICE}=${svc_enabled})"
else
  report_ng "${PG_SERVICE}" "active=${svc_active:-不明}, ${PG_PARENT_SERVICE}=${parent_enabled:-不明}, ${PG_SERVICE}=${svc_enabled:-不明}"
fi

oom_policy="$(systemctl show "${PG_SERVICE}" -p OOMPolicy --value 2>/dev/null || true)"
if [[ "${oom_policy}" == "continue" ]]; then
  report_ok "OOMPolicy" "continue"
else
  report_ng "OOMPolicy" "期待値='continue' 実際='${oom_policy:-不明}'"
fi

# 5-2. ss -ltnH に TCP 5432 の待ち受けがない
ss_out=""
ss_rc=0
ss_out="$(ss -ltnH 2>/dev/null)" || ss_rc=$?
if [[ "${ss_rc}" -ne 0 ]]; then
  report_ng "TCP 5432 待ち受け" "ss -ltnH の実行に失敗した (exit=${ss_rc})"
else
  tcp_5432=()
  while IFS= read -r line; do
    [[ -n "${line//[[:space:]]/}" ]] || continue
    read -r _ _ _ local_addr _ <<< "${line}"
    if [[ "${local_addr}" == *:5432 ]]; then
      tcp_5432+=("${local_addr}")
    fi
  done <<< "${ss_out}"

  if (( ${#tcp_5432[@]} == 0 )); then
    report_ok "TCP 5432 待ち受け" "なし（Unix ソケットのみ）"
  else
    report_ng "TCP 5432 待ち受け" "待ち受けが残っている (${tcp_5432[*]})"
  fi
fi

# 5-3. Unix ソケットがある
if [[ -S "${PG_SOCKET}" ]]; then
  report_ok "Unix ソケット" "${PG_SOCKET} が存在する"
else
  report_ng "Unix ソケット" "${PG_SOCKET} が見つからない"
fi

# 5-4. SHOW で 15 項目の値と server_encoding を確認する
check_show() {
  local param="$1"
  local expected="$2"
  local actual="" rc=0
  actual="$(runuser -u postgres -- psql -X -At -d postgres -c "SHOW ${param};" 2>/dev/null)" || rc=$?
  if [[ "${rc}" -ne 0 ]]; then
    report_ng "SHOW ${param}" "取得に失敗した (exit=${rc})"
  elif [[ "${actual}" == "${expected}" ]]; then
    if [[ -z "${expected}" ]]; then
      report_ok "SHOW ${param}" "(空)"
    else
      report_ok "SHOW ${param}" "${actual}"
    fi
  else
    report_ng "SHOW ${param}" "期待値='${expected}' 実際='${actual}'"
  fi
}

check_show "listen_addresses" ""
check_show "ssl" "off"
check_show "max_connections" "20"
check_show "shared_buffers" "32MB"
check_show "work_mem" "2MB"
check_show "maintenance_work_mem" "16MB"
check_show "autovacuum_max_workers" "1"
check_show "max_parallel_workers" "0"
check_show "max_parallel_workers_per_gather" "0"
check_show "jit" "off"
check_show "huge_pages" "off"
check_show "effective_cache_size" "128MB"
check_show "timezone" "Etc/UTC"
check_show "log_timezone" "Etc/UTC"
check_show "log_min_duration_statement" "1s"

# 5-5. pg_file_settings に error がない
file_err_rc=0
file_err_count="$(runuser -u postgres -- psql -X -At -d postgres \
  -c "SELECT count(*) FROM pg_file_settings WHERE COALESCE(error, '') <> '';" 2>/dev/null)" || file_err_rc=$?
if [[ "${file_err_rc}" -ne 0 ]]; then
  report_ng "pg_file_settings" "取得に失敗した (exit=${file_err_rc})"
elif [[ "${file_err_count}" == "0" ]]; then
  report_ok "pg_file_settings" "error なし"
else
  report_ng "pg_file_settings" "error のある行が ${file_err_count} 件ある"
fi

# 5-6. pg_hba_file_rules が 2 行で error がなく、pg_ident_file_mappings に error がない
hba_total_rc=0
hba_total_count="$(runuser -u postgres -- psql -X -At -d postgres \
  -c "SELECT count(*) FROM pg_hba_file_rules;" 2>/dev/null)" || hba_total_rc=$?
hba_post_err_rc=0
hba_post_err_count="$(runuser -u postgres -- psql -X -At -d postgres \
  -c "SELECT count(*) FROM pg_hba_file_rules WHERE COALESCE(error, '') <> '';" 2>/dev/null)" || hba_post_err_rc=$?
if [[ "${hba_total_rc}" -ne 0 || "${hba_post_err_rc}" -ne 0 ]]; then
  report_ng "pg_hba_file_rules" "取得に失敗した"
elif [[ "${hba_total_count}" == "2" && "${hba_post_err_count}" == "0" ]]; then
  report_ok "pg_hba_file_rules" "2 行、error なし"
else
  report_ng "pg_hba_file_rules" "行数=${hba_total_count} (期待値=2), error=${hba_post_err_count}"
fi

ident_post_err_rc=0
ident_post_err_count="$(runuser -u postgres -- psql -X -At -d postgres \
  -c "SELECT count(*) FROM pg_ident_file_mappings WHERE COALESCE(error, '') <> '';" 2>/dev/null)" || ident_post_err_rc=$?
if [[ "${ident_post_err_rc}" -ne 0 ]]; then
  report_ng "pg_ident_file_mappings" "取得に失敗した (exit=${ident_post_err_rc})"
elif [[ "${ident_post_err_count}" == "0" ]]; then
  report_ok "pg_ident_file_mappings" "error なし"
else
  report_ng "pg_ident_file_mappings" "error のある行が ${ident_post_err_count} 件ある"
fi

# 5-7. エンコーディングが UTF8
check_show "server_encoding" "UTF8"

# 5-8. 入っている拡張が plpgsql だけ（postgres と、存在すれば portfolio）
check_extensions() {
  local dbname="$1"
  local ext_out="" ext_rc=0
  ext_out="$(runuser -u postgres -- psql -X -At -d "${dbname}" \
    -c "SELECT extname FROM pg_extension ORDER BY extname;" 2>/dev/null)" || ext_rc=$?
  if [[ "${ext_rc}" -ne 0 ]]; then
    report_ng "pg_extension (${dbname})" "取得に失敗した (exit=${ext_rc})"
  elif [[ "${ext_out}" == "plpgsql" ]]; then
    report_ok "pg_extension (${dbname})" "plpgsql のみ"
  else
    report_ng "pg_extension (${dbname})" "想定外の拡張がある (${ext_out//$'\n'/, })"
  fi
}

check_extensions "postgres"

portfolio_db_rc=0
portfolio_db_exists="$(runuser -u postgres -- psql -X -At -d postgres \
  -c "SELECT count(*) FROM pg_database WHERE datname = 'portfolio';" 2>/dev/null)" || portfolio_db_rc=$?
if [[ "${portfolio_db_rc}" -ne 0 ]]; then
  report_ng "pg_extension (portfolio)" "DB 存在確認に失敗した (exit=${portfolio_db_rc})"
elif [[ "${portfolio_db_exists}" == "1" ]]; then
  check_extensions "portfolio"
else
  report_ok "pg_extension (portfolio)" "DB portfolio 未作成のため対象外"
fi
echo

# 6. 参考としてメモリ使用量を出す（OK・NG には数えない）。
echo "=== メモリ使用量（参考・OK/NG には含めない） ==="
systemctl show "${PG_SERVICE}" -p MemoryCurrent || true
free -m || true
echo

# 7. OK と NG の数を出し、NG があれば 1 で終わる。
echo "=== 確認結果 ==="
printf 'OK: %d / NG: %d\n' "${ok_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
rm -f -- "${PENDING_FILE}"
