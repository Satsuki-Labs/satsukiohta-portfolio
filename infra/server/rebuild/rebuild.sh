#!/usr/bin/env bash
# 空の本番 VM（portfolio-web）を、決まった順番で構築する。sudo で実行する。
# 利用者が実行した側（表示役）は systemd-run で本体を起動し、ログを表示するだけにする。
# SSH が切れても本体は続き、同じコマンドを再実行すると終わっていない手順から再開する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 2
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 2
fi

usage() {
  printf 'Usage: sudo bash %s [--status]\n' "$0" >&2
  exit 2
}

mode="run"
if [[ $# -eq 0 ]]; then
  mode="run"
elif [[ $# -eq 1 && "$1" == "--status" ]]; then
  mode="status"
elif [[ $# -eq 1 && "$1" == "--worker" ]]; then
  mode="worker"
else
  usage
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="${SCRIPT_DIR}/$(basename -- "${BASH_SOURCE[0]}")"
SERVER_DIR="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
BASE_DIR="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
DB_DIR="${BASE_DIR}/db"

STATE_DIR="/var/lib/portfolio-rebuild"
DONE_DIR="${STATE_DIR}/done"
APPLIED_DIR="${STATE_DIR}/applied"
DURATIONS_DIR="${STATE_DIR}/durations"
COMPLETED_FILE="${STATE_DIR}/completed"
STARTED_FILE="${STATE_DIR}/started"
EXIT_FILE="${STATE_DIR}/exit"
LOG_OFFSET_FILE="${STATE_DIR}/log-offset"
ORIGIN_CSR_FILE="${STATE_DIR}/origin.csr"
SKIPPED_LOG_SHIP_FILE="${STATE_DIR}/skipped-log-ship"

LOG_FILE="/var/log/portfolio-rebuild.log"
LOCK_FILE="/run/portfolio-rebuild.lock"
UNIT_BASE="portfolio-rebuild"
UNIT_NAME="${UNIT_BASE}.service"
# パッケージの更新の後に needrestart が構築の本体を再起動しないようにする設定。構築が終わったら消す。
NEEDRESTART_CONF="/etc/needrestart/conf.d/portfolio-rebuild.conf"

# 手順の一覧（順番を変えない）。
STEP_NAMES=(
  "first-boot"
  "guest-agent"
  "ipset"
  "sshd"
  "zram"
  "limits"
  "firewall"
  "cloudflare-ips"
  "packages"
  "postgres"
  "origin-key"
  "prepare"
  "inputs"
  "migrate"
  "nginx"
  "nginx-hardening"
  "updates"
  "os-upgrade"
  "notify"
  "backup"
  "api"
  "deploy"
  "metrics"
  "daily"
  "log-ship"
  "file-watch"
  "finish"
)

STEP_DESCS=(
  "初回起動状態の確認"
  "ゲストエージェントの Cloud Logging 送信を無効化"
  "apt-get update と ipset のインストール"
  "sshd の設定適用"
  "zram スワップの設定"
  "journald・tailscaled OOM 保護の適用と rsyslog の停止"
  "ファイアウォールの適用"
  "Cloudflare IPv6 一覧の照合と ipset 反映"
  "nginx・postgresql-16・age のインストール"
  "PostgreSQL 設定の適用"
  "Origin CA 秘密鍵と CSR の準備"
  "シークレット・証明書・設定・DB の準備確認"
  "入力ファイルの配置"
  "DB ロールとマイグレーションの適用"
  "Nginx 設定の適用（mTLS 必須）"
  "Nginx の systemd ハードニング適用"
  "自動更新・条件付き再起動・ヘルスチェックの適用"
  "OS パッケージ一覧の更新とセキュリティ更新の適用"
  "通知スクリプトと drop-in の配置"
  "DB バックアップジョブの適用"
  "API ユニットの配置"
  "デプロイジョブの適用と API 稼働の確認"
  "使用率取得ジョブの適用"
  "日次ジョブの適用"
  "ログ外部転送の適用"
  "重要ファイル変更監視の適用"
  "タイマー・証明書・ヘルスチェックの最終確認"
)

STEP_READMES=(
  "infra/server/base/README.md"
  "infra/server/log-ship/README.md"
  "infra/server/firewall/README.md"
  "infra/server/base/README.md"
  "infra/server/base/README.md"
  "infra/server/base/README.md"
  "infra/server/firewall/README.md"
  "infra/server/firewall/README.md"
  "infra/server/rebuild/README.md"
  "infra/server/postgres/README.md"
  "infra/server/nginx/README.md"
  "infra/server/rebuild/README.md"
  "infra/server/rebuild/README.md"
  "db/README.md"
  "infra/server/nginx/README.md"
  "infra/server/nginx/README.md"
  "infra/server/updates/README.md"
  "infra/server/updates/README.md"
  "infra/server/notify/README.md"
  "infra/server/backup/README.md"
  "infra/server/api/README.md"
  "infra/server/deploy/README.md"
  "infra/server/metrics/README.md"
  "infra/server/daily/README.md"
  "infra/server/log-ship/README.md"
  "infra/server/file-watch/README.md"
  "infra/server/rebuild/README.md"
)

STEP_COUNT="${#STEP_NAMES[@]}"

is_unit_running() {
  local state
  state="$(systemctl show -p ActiveState --value "$1" 2>/dev/null || true)"
  # 存在しないユニットは inactive になる。空は、systemd の更新などで状態を取得できなかったときなので、動いているとみなす。
  case "${state}" in
    activating|active|deactivating|reloading|"") return 0 ;;
    *) return 1 ;;
  esac
}

# --status は読み取りだけを行う。対象の判定をせず、状態のディレクトリも作らない。
show_status() {
  local i name st started_text=""
  if [[ -e "${COMPLETED_FILE}" ]]; then
    echo "状態: 構築完了"
  elif is_unit_running "${UNIT_NAME}"; then
    echo "状態: 実行中（${UNIT_NAME}）"
  elif [[ -d "${STATE_DIR}" ]]; then
    if [[ -f "${STARTED_FILE}" ]]; then
      started_text="$(< "${STARTED_FILE}")"
    fi
    if [[ -n "${started_text}" ]]; then
      echo "状態: 構築途中（開始日: ${started_text}）"
    else
      echo "状態: 構築途中"
    fi
  else
    echo "状態: 未実行（状態ディレクトリなし）"
  fi
  echo

  for (( i = 0; i < STEP_COUNT; i++ )); do
    name="${STEP_NAMES[i]}"
    if [[ "${name}" == "prepare" || "${name}" == "inputs" ]]; then
      st="毎回実行"
    elif [[ -f "${DONE_DIR}/${name}" ]]; then
      if [[ "${name}" == "log-ship" && -f "${SKIPPED_LOG_SHIP_FILE}" ]]; then
        st="済み（未適用）"
      else
        st="済み"
      fi
    elif [[ -f "${APPLIED_DIR}/${name}" ]]; then
      st="確定待ち"
    else
      st="未完了"
    fi
    printf '[%2d/%d] %-16s %s\n' "$((i + 1))" "${STEP_COUNT}" "${name}" "${st}"
  done
}

if [[ "${mode}" == "status" ]]; then
  show_status
  exit 0
fi

# run と worker では SUDO_USER と配置元ディレクトリを確認する。
allow_user="${SUDO_USER:-}"
if [[ -z "${allow_user}" || "${allow_user}" == "root" ]]; then
  echo "Error: SUDO_USER must be set to a non-root user." >&2
  exit 2
fi
if [[ ! "${allow_user}" =~ ^[a-z_][a-z0-9_-]*$ ]] || ! passwd_entry="$(getent passwd "${allow_user}" 2>/dev/null)"; then
  echo "Error: SUDO_USER is not a valid local user: ${allow_user}" >&2
  exit 2
fi
IFS=':' read -r _ _ _ _ _ sudo_home _ <<< "${passwd_entry}"
if [[ -z "${sudo_home}" || ! -d "${sudo_home}" ]]; then
  echo "Error: SUDO_USER のホームディレクトリが見つかりません: ${sudo_home:-空}" >&2
  exit 2
fi
INPUT_DIR="${sudo_home}/rebuild-input"

if [[ ! -d "${SERVER_DIR}" || ! -d "${DB_DIR}" ]]; then
  echo "Error: server/ または db/ が見つかりません（期待した場所: ${BASE_DIR}）。" >&2
  exit 2
fi

if [[ -L "${STATE_DIR}" || ( -e "${STATE_DIR}" && ! -d "${STATE_DIR}" ) ]]; then
  echo "Error: ${STATE_DIR} がディレクトリではありません。何も変えずに終了します。" >&2
  exit 2
fi

check_empty_vm_target() {
  local -a existing=()
  local p
  for p in /etc/portfolio /opt/portfolio /var/lib/portfolio /etc/postgresql; do
    if [[ -e "${p}" || -L "${p}" ]]; then
      existing+=("${p}")
    fi
  done
  shopt -s nullglob
  for p in /etc/systemd/system/portfolio-*; do
    existing+=("${p}")
  done
  shopt -u nullglob

  if (( ${#existing[@]} > 0 )); then
    echo "Error: この VM は空の構築対象ではありません。次の項目が存在するため、何も変えずに終了します:" >&2
    printf '  %s\n' "${existing[@]}" >&2
    return 1
  fi
  return 0
}

# 自分の祖先のプロセスから sshd を探し、接続プロセスの開始時刻（起動後の秒数、小数第 2 位）を返す。
find_ssh_start_sec() {
  local clk_tck pid stat_line comm after_comm ppid starttime depth=0
  local -a fields=()
  clk_tck="$(getconf CLK_TCK 2>/dev/null || true)"
  if [[ ! "${clk_tck}" =~ ^[1-9][0-9]*$ ]]; then
    return 0
  fi
  pid="$$"
  while [[ "${pid}" =~ ^[1-9][0-9]*$ ]] && (( pid > 1 && depth < 64 )); do
    depth=$((depth + 1))
    [[ -r "/proc/${pid}/stat" ]] || break
    stat_line="$(< "/proc/${pid}/stat")" || break
    comm="${stat_line#*(}"
    comm="${comm%)*}"
    after_comm="${stat_line##*) }"
    read -r -a fields <<< "${after_comm}"
    # /proc/<pid>/stat の 3 番目（state）が fields[0]。ppid は 4 番目（[1]）、starttime は 22 番目（[19]）。
    ppid="${fields[1]:-}"
    starttime="${fields[19]:-}"
    if [[ "${comm}" == "sshd" || "${comm}" == "sshd-session" ]]; then
      if [[ "${ppid}" =~ ^[1-9][0-9]*$ ]] && (( ppid > 1 )) && [[ "${starttime}" =~ ^[0-9]+$ ]]; then
        awk -v st="${starttime}" -v hz="${clk_tck}" 'BEGIN { printf "%.2f\n", st / hz }'
        return 0
      fi
    fi
    [[ "${ppid}" != "${pid}" ]] || break
    pid="${ppid}"
  done
  return 0
}

tail_log_until_stopped() {
  local offset="$1" current_size final_size
  local -a pipe_rc=()
  while true; do
    current_size="$(stat -c %s "${LOG_FILE}" 2>/dev/null || printf '%s' "${offset}")"
    if [[ "${current_size}" =~ ^[0-9]+$ ]] && (( current_size > offset )); then
      pipe_rc=(0 0)
      tail -c "+$((offset + 1))" "${LOG_FILE}" | head -c "$((current_size - offset))" || pipe_rc=("${PIPESTATUS[@]}")
      if (( pipe_rc[1] != 0 || (pipe_rc[0] != 0 && pipe_rc[0] != 141) )); then
        return 1
      fi
      offset="${current_size}"
    fi
    if is_unit_running "${UNIT_NAME}"; then
      sleep 0.2
    else
      # 本体が終了した後に残った末尾のログを漏らさず表示する。
      final_size="$(stat -c %s "${LOG_FILE}" 2>/dev/null || printf '%s' "${offset}")"
      if [[ "${final_size}" =~ ^[0-9]+$ ]] && (( final_size > offset )); then
        tail -c "+$((offset + 1))" "${LOG_FILE}"
      fi
      break
    fi
  done
}

# =============================================================================
# 表示役（利用者が実行した側）
# =============================================================================
run_controller() {
  local cmd ssh_start_sec log_offset worker_rc

  for cmd in systemctl systemd-run flock stat tail head awk getconf install date rm sleep; do
    if ! command -v "${cmd}" >/dev/null 2>&1; then
      echo "Error: Required command not found: ${cmd}" >&2
      exit 2
    fi
  done

  if [[ -e "${COMPLETED_FILE}" ]]; then
    echo "構築は終わっている。1 つだけ適用するときは各ディレクトリの README を参照してください。"
    exit 0
  fi

  if [[ ! -d "${STATE_DIR}" ]]; then
    if ! check_empty_vm_target; then
      exit 2
    fi
  fi

  if [[ -L "${LOG_FILE}" || ( -e "${LOG_FILE}" && ! -f "${LOG_FILE}" ) ]]; then
    echo "Error: ${LOG_FILE} が通常ファイルではありません。何も変えずに終了します。" >&2
    exit 2
  fi

  ssh_start_sec="$(find_ssh_start_sec)"

  exec 9>"${LOCK_FILE}"
  flock 9

  if [[ -e "${COMPLETED_FILE}" ]]; then
    flock -u 9
    exec 9>&-
    echo "構築は終わっている。1 つだけ適用するときは各ディレクトリの README を参照してください。"
    exit 0
  fi

  if is_unit_running "${UNIT_NAME}"; then
    log_offset="0"
    if [[ -f "${LOG_OFFSET_FILE}" ]]; then
      log_offset="$(tr -d '[:space:]' < "${LOG_OFFSET_FILE}")"
      [[ "${log_offset}" =~ ^[0-9]+$ ]] || log_offset="0"
    fi
    flock -u 9
    exec 9>&-
    echo "構築はすでに実行中です。実行中のログを表示します。"
  else
    if [[ ! -d "${STATE_DIR}" ]]; then
      if ! check_empty_vm_target; then
        flock -u 9
        exec 9>&-
        exit 2
      fi
    fi

    # 途中で中断しても判定を誤らないよう、ほかの変更より前に状態のディレクトリと開始日を作る。
    install -d -m 0700 -o root -g root "${STATE_DIR}" "${DONE_DIR}" "${APPLIED_DIR}" "${DURATIONS_DIR}"
    if [[ ! -f "${STARTED_FILE}" ]]; then
      TZ=Asia/Tokyo date +%Y-%m-%d > "${STARTED_FILE}"
      chmod 0600 "${STARTED_FILE}"
    fi

    rm -f -- "${EXIT_FILE}"
    if [[ ! -e "${LOG_FILE}" ]]; then
      install -m 0600 -o root -g root /dev/null "${LOG_FILE}"
    else
      chown root:root "${LOG_FILE}"
      chmod 0600 "${LOG_FILE}"
    fi

    log_offset="$(stat -c %s "${LOG_FILE}")"
    printf '%s\n' "${log_offset}" > "${LOG_OFFSET_FILE}"
    chmod 0600 "${LOG_OFFSET_FILE}"

    if [[ -d "${NEEDRESTART_CONF%/*}" ]]; then
      printf '%s\n' '$nrconf{override_rc}{qr(^portfolio-rebuild\.service$)} = 0;' > "${NEEDRESTART_CONF}"
    fi

    # 前の回が 0 以外で終わるとユニットが failed で残り起動できないためリセットする。
    systemctl reset-failed "${UNIT_NAME}" 2>/dev/null || true

    systemd-run \
      --unit="${UNIT_BASE}" \
      --service-type=exec \
      --description="Portfolio VM rebuild" \
      --setenv="SUDO_USER=${allow_user}" \
      --setenv="HOME=/root" \
      --setenv="PORTFOLIO_REBUILD_SSH_START=${ssh_start_sec}" \
      -p "StandardOutput=append:${LOG_FILE}" \
      -p "StandardError=append:${LOG_FILE}" \
      -- /bin/bash "${SCRIPT_PATH}" --worker 9>&- >/dev/null

    flock -u 9
    exec 9>&-
  fi

  tail_log_until_stopped "${log_offset}"

  if [[ -f "${EXIT_FILE}" ]]; then
    worker_rc="$(tr -d '[:space:]' < "${EXIT_FILE}")"
    if [[ "${worker_rc}" =~ ^[0-9]+$ ]]; then
      exit "${worker_rc}"
    fi
  fi
  exit 1
}

if [[ "${mode}" == "run" ]]; then
  run_controller
fi

# =============================================================================
# 本体（--worker：systemd-run の一時的なユニットの中で実行される）
# =============================================================================
SSH_START_SEC="${PORTFOLIO_REBUILD_SSH_START:-}"
current_step=""
current_readme=""
planned_exit=""
step_tmp_dir=""

worker_on_exit() {
  local rc=$?
  local final_rc tmp_exit=""
  set +e
  trap '' EXIT

  if [[ -n "${step_tmp_dir}" && -d "${step_tmp_dir}" ]]; then
    rm -rf -- "${step_tmp_dir}" 2>/dev/null || true
  fi

  if [[ -n "${planned_exit}" ]]; then
    final_rc="${planned_exit}"
  elif (( rc == 0 )); then
    final_rc=0
  else
    if [[ -n "${current_step}" ]]; then
      echo >&2
      printf '[NG] 手順 %s が失敗しました（終了コード: %d）\n' "${current_step}" "${rc}" >&2
      printf '確認する README: %s\n' "${current_readme}" >&2
      echo "原因を直してから、同じコマンドをもう一度実行してください:" >&2
      echo "  sudo bash ~/server/rebuild/rebuild.sh" >&2
    fi
    final_rc=1
  fi

  if [[ -d "${STATE_DIR}" ]]; then
    if tmp_exit="$(mktemp "${STATE_DIR}/.exit.tmp.XXXXXX" 2>/dev/null)"; then
      printf '%d\n' "${final_rc}" > "${tmp_exit}"
      chmod 0600 "${tmp_exit}" 2>/dev/null || true
      mv -f -- "${tmp_exit}" "${EXIT_FILE}" 2>/dev/null || rm -f -- "${tmp_exit}" 2>/dev/null || true
    fi
  fi
  exit "${final_rc}"
}
trap worker_on_exit EXIT

# ヘルパー：100 分の 1 秒の整数に変換する（小数第 2 位までの正確な比較用）。
to_centisec() {
  local val="$1" sec frac
  [[ "${val}" =~ ^([0-9]+)\.([0-9]{1,2})$ ]] || return 1
  sec="${BASH_REMATCH[1]}"
  frac="${BASH_REMATCH[2]}"
  if (( ${#frac} == 1 )); then
    frac="${frac}0"
  fi
  printf '%d\n' "$(( 10#${sec} * 100 + 10#${frac} ))"
}

is_real_date() {
  local d="$1"
  [[ "${d}" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] \
    && [[ "$(LC_ALL=C date -u -d "${d}" +%Y-%m-%d 2>/dev/null || true)" == "${d}" ]]
}

record_duration() {
  local name="$1" sec="$2" prev=0
  if [[ -f "${DURATIONS_DIR}/${name}" ]]; then
    prev="$(tr -d '[:space:]' < "${DURATIONS_DIR}/${name}")"
    [[ "${prev}" =~ ^[0-9]+$ ]] || prev=0
  fi
  printf '%d\n' "$((prev + sec))" > "${DURATIONS_DIR}/${name}"
  chmod 0600 "${DURATIONS_DIR}/${name}"
}

mark_done() {
  # 電源断や強制再起動で、設定ファイルが空のまま「済み」の印だけが残らないよう、先にディスクへ書き込む。
  sync
  local name="$1"
  : > "${DONE_DIR}/${name}"
  chmod 0600 "${DONE_DIR}/${name}"
}

# 起動直後の自動更新がロックを持っていることがあるため、失敗したら 10 秒おきに最長 10 分まで繰り返す。
run_apt_with_retry() {
  local deadline=$((SECONDS + 600)) rc=0
  while true; do
    rc=0
    DEBIAN_FRONTEND=noninteractive "$@" || rc=$?
    if (( rc == 0 )); then
      return 0
    fi
    if (( SECONDS >= deadline )); then
      echo "Error: 10 分間再試行しましたが失敗しました (exit=${rc}): $*" >&2
      return "${rc}"
    fi
    echo "apt/dpkg が失敗しました (exit=${rc})。10 秒後に再試行します..." >&2
    sleep 10
  done
}

# ユニットが止まるまで待つ。
wait_unit_stopped() {
  while is_unit_running "$1"; do
    sleep 2
  done
}

# 起動の直後は時刻合わせが終わっておらず、適用の後の到達確認が NG になるので、先に待つ。
wait_time_sync() {
  local wait_i
  for (( wait_i = 0; wait_i < 24; wait_i++ )); do
    if [[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)" == "yes" ]]; then
      return 0
    fi
    sleep 5
  done
  echo "Error: 2 分待っても時刻合わせが終わりません。timedatectl timesync-status で確認してください。" >&2
  return 1
}

# sshd と firewall の適用・確定を扱う。
# 返り値ではなくグローバル変数 rollback_step_state に confirmed / applied / waiting を入れる。
rollback_step_state=""
run_rollback_step() {
  local name="$1" script_path="$2"
  local timer="portfolio-rollback-${name}.timer"
  local service="portfolio-rollback-${name}.service"
  local applied_file="${APPLIED_DIR}/${name}"
  local cur_boot_id saved_boot_id saved_uptime ssh_cs applied_cs confirm_rc applied_uptime

  rollback_step_state="applied"
  cur_boot_id="$(tr -d '[:space:]' < /proc/sys/kernel/random/boot_id)"

  if [[ -f "${applied_file}" ]]; then
    saved_boot_id=""
    saved_uptime=""
    read -r saved_boot_id saved_uptime < "${applied_file}" || true

    if [[ "${saved_boot_id}" == "${cur_boot_id}" ]] && systemctl is-active --quiet "${timer}"; then
      if [[ -n "${SSH_START_SEC}" ]] && ssh_cs="$(to_centisec "${SSH_START_SEC}")" && applied_cs="$(to_centisec "${saved_uptime}")" && (( ssh_cs > applied_cs )); then
        confirm_rc=0
        bash "${SERVER_DIR}/lib/confirm-change.sh" "${name}" || confirm_rc=$?
        if (( confirm_rc == 0 )); then
          rm -f -- "${applied_file}"
          mark_done "${name}"
          rollback_step_state="confirmed"
          return 0
        fi
        echo "Warning: ${name} の確定に失敗しました (exit=${confirm_rc})。記録を消して適用し直します。" >&2
        rm -f -- "${applied_file}"
      else
        echo "${name} は適用済みですが、適用後に新しく開いた SSH 接続ではないため確定しません。"
        rollback_step_state="waiting"
        return 0
      fi
    else
      echo "${name} の適用の記録がありますが、タイマーが動いていないか起動 ID が変わっています。記録を消して適用し直します。"
      rm -f -- "${applied_file}"
    fi
  elif systemctl is-active --quiet "${timer}" || is_unit_running "${service}"; then
    printf 'Error: 前回の %s の適用が確認を通らず、自動ロールバック（%s）を待っています。\n' "${name}" "${timer}" >&2
    echo "最長 10 分で設定が元に戻ります。戻ってから、もう一度実行してください。" >&2
    return 1
  fi

  # タイマーが動いた直後なら、設定が元に戻り終わるのを待つ。
  wait_unit_stopped "${service}"
  wait_time_sync
  bash "${script_path}"
  sync

  read -r applied_uptime _ < /proc/uptime
  printf '%s %s\n' "${cur_boot_id}" "${applied_uptime}" > "${applied_file}"
  chmod 0600 "${applied_file}"
  rollback_step_state="applied"
}

# -----------------------------------------------------------------------------
# 各手順の実装（すべて set -euo pipefail が有効な状態で直接呼ばれる）
# -----------------------------------------------------------------------------
step_first_boot() {
  bash "${SERVER_DIR}/base/check-first-boot.sh"
}

step_guest_agent() {
  bash "${SERVER_DIR}/log-ship/disable-guest-agent-logging.sh"
}

step_ipset() {
  run_apt_with_retry dpkg --configure -a
  run_apt_with_retry apt-get -y --no-install-recommends -o DPkg::Lock::Timeout=600 update
  run_apt_with_retry apt-get -y --no-install-recommends -o DPkg::Lock::Timeout=600 install ipset
}

step_sshd() {
  run_rollback_step "sshd" "${SERVER_DIR}/base/setup-sshd.sh"
}

step_zram() {
  bash "${SERVER_DIR}/base/setup-zram.sh"
}

step_limits() {
  bash "${SERVER_DIR}/base/apply-limits.sh" || return 1
  bash "${SERVER_DIR}/base/apply-rsyslog-off.sh" || return 1
}

step_firewall() {
  run_rollback_step "firewall" "${SERVER_DIR}/firewall/apply-firewall.sh"
}

step_cloudflare_ips() {
  local bundle_file="${SCRIPT_DIR}/cloudflare-ips-v6.txt"
  local cf_script="${SERVER_DIR}/firewall/portfolio-cloudflare-ips.py"
  local fetched_text fetched_sha256

  if [[ ! -f "${bundle_file}" || -L "${bundle_file}" || ! -r "${bundle_file}" ]]; then
    echo "Error: ${bundle_file} が通常のファイルとして見つかりません。make-bundle.sh で作った tar を展開してください。" >&2
    return 1
  fi

  fetched_text="$(/usr/bin/python3 -I "${cf_script}" fetch)"
  if [[ -z "${fetched_text}" ]]; then
    echo "Error: portfolio-cloudflare-ips.py fetch の出力が空です。" >&2
    return 1
  fi

  /usr/bin/python3 -I -c '
import ipaddress
import sys

bundle_path = sys.argv[1]

def load_networks(text, label):
    nets = set()
    for lineno, raw in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            net = ipaddress.IPv6Network(line, strict=True)
        except ValueError:
            print(f"Error: {label} の {lineno} 行目が IPv6 の範囲ではありません: {line}", file=sys.stderr)
            sys.exit(1)
        if net.network_address.scope_id is not None:
            print(f"Error: {label} の {lineno} 行目にスコープ ID があります", file=sys.stderr)
            sys.exit(1)
        nets.add(net)
    if not nets:
        print(f"Error: {label} に IPv6 の範囲が 1 件もありません", file=sys.stderr)
        sys.exit(1)
    return nets

with open(bundle_path, "r", encoding="utf-8") as f:
    bundle_nets = load_networks(f.read(), bundle_path)
fetched_nets = load_networks(sys.stdin.read(), "portfolio-cloudflare-ips.py fetch")

if bundle_nets != fetched_nets:
    key = lambda n: (int(n.network_address), n.prefixlen)
    print("Error: PC で取得した Cloudflare IPv6 一覧と、VM が API から取得した一覧が一致しません。", file=sys.stderr)
    print("--- cloudflare-ips-v6.txt (PC) ---", file=sys.stderr)
    for n in sorted(bundle_nets, key=key):
        print(f"  {n}", file=sys.stderr)
    print("--- portfolio-cloudflare-ips.py fetch (VM) ---", file=sys.stderr)
    for n in sorted(fetched_nets, key=key):
        print(f"  {n}", file=sys.stderr)
    sys.exit(1)
' "${bundle_file}" <<< "${fetched_text}"

  # update-cloudflare-ipset.sh と同じ計算で SHA-256 を求める。
  fetched_sha256="$(/usr/bin/python3 -I -c '
import hashlib, sys
print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())
' <<< "${fetched_text}")"

  bash "${SERVER_DIR}/firewall/update-cloudflare-ipset.sh" --apply "${fetched_sha256}"
}

step_packages() {
  run_apt_with_retry dpkg --configure -a
  run_apt_with_retry apt-get -y --no-install-recommends -o DPkg::Lock::Timeout=600 update
  run_apt_with_retry apt-get -y --no-install-recommends -o DPkg::Lock::Timeout=600 install nginx postgresql-16 age
}

step_postgres() {
  bash "${SERVER_DIR}/postgres/apply-postgres.sh"
}

step_origin_key() {
  local key_file="/etc/ssl/portfolio/origin.key"
  local tmp_out tmp_csr tmp_cnf

  step_tmp_dir="$(mktemp -d "${STATE_DIR}/.origin.tmp.XXXXXX")"
  if [[ ! -e "${key_file}" ]]; then
    tmp_out="${step_tmp_dir}/make-origin.out"
    tmp_csr="${step_tmp_dir}/origin.csr"
    # 出力にある手作業の案内は、構築のコマンドでは使わないので表示しない。CSR は prepare が表示する。
    bash "${SERVER_DIR}/nginx/make-origin-csr.sh" > "${tmp_out}"
    awk '
      /^-----BEGIN CERTIFICATE REQUEST-----$/ { in_csr = 1 }
      in_csr { print }
      /^-----END CERTIFICATE REQUEST-----$/ { in_csr = 0; exit }
    ' "${tmp_out}" > "${tmp_csr}"
    if [[ ! -s "${tmp_csr}" ]] || ! openssl req -in "${tmp_csr}" -noout >/dev/null 2>&1; then
      echo "Error: make-origin-csr.sh の出力から有効な CSR を抽出できませんでした。" >&2
      return 1
    fi
    install -m 0600 -o root -g root "${tmp_csr}" "${ORIGIN_CSR_FILE}"
    echo "秘密鍵を ${key_file} に作り、CSR を ${ORIGIN_CSR_FILE} に保存しました。"
  elif [[ ! -f "${ORIGIN_CSR_FILE}" ]]; then
    tmp_cnf="${step_tmp_dir}/origin-csr.cnf"
    tmp_csr="${step_tmp_dir}/origin.csr"
    cat > "${tmp_cnf}" <<'EOF'
[req]
distinguished_name = req_dn
req_extensions = v3_req
prompt = no

[req_dn]
CN = satsukiohta.dev

[v3_req]
subjectAltName = DNS:satsukiohta.dev,DNS:*.satsukiohta.dev
EOF
    openssl req -new -key "${key_file}" -sha256 -config "${tmp_cnf}" -out "${tmp_csr}"
    install -m 0600 -o root -g root "${tmp_csr}" "${ORIGIN_CSR_FILE}"
    echo "既存の秘密鍵から CSR を作り直し、${ORIGIN_CSR_FILE} に保存しました。"
  else
    openssl req -in "${ORIGIN_CSR_FILE}" -noout >/dev/null
    echo "既存の秘密鍵と CSR（${ORIGIN_CSR_FILE}）を使用します。"
  fi
  rm -rf -- "${step_tmp_dir}"
  step_tmp_dir=""
}

step_prepare() {
  local -a issues=()
  local show_csr=0
  local cred_out="" cred_rc=0 line cred_count=0 saw_same=0
  local today_utc started_date=""

  add_issue() {
    issues+=("$1")
  }

  # 1. シークレット
  cred_out="$(bash "${SERVER_DIR}/notify/put-credential.sh" --list 2>&1)" || cred_rc=$?
  if (( cred_rc != 0 && cred_rc != 1 )); then
    add_issue "シークレット: put-credential.sh --list の実行に失敗しました (exit=${cred_rc})"
  else
    while IFS= read -r line; do
      [[ -n "${line}" ]] || continue
      if [[ "${line}" == "同じ中身: "* ]]; then
        saw_same=1
        if [[ "${line}" != "同じ中身: なし" ]]; then
          add_issue "シークレット: ${line}"
        fi
      elif [[ "${line}" == *": "* ]]; then
        cred_count=$((cred_count + 1))
        if [[ "${line#*: }" != "あり（root:root 0600）" ]]; then
          add_issue "シークレット: ${line}"
        fi
      else
        add_issue "シークレット: 想定外の出力 (${line})"
      fi
    done <<< "${cred_out}"
    if (( cred_count == 0 || saw_same == 0 )); then
      add_issue "シークレット: put-credential.sh --list の出力を解析できませんでした"
    elif (( cred_rc != 0 && ${#issues[@]} == 0 )); then
      add_issue "シークレット: put-credential.sh --list が異常終了しました (exit=${cred_rc})"
    fi
  fi

  if [[ -L "${INPUT_DIR}" ]]; then
    add_issue "入力フォルダ: ${INPUT_DIR} がシンボリックリンクです"
  fi

  # 2. origin.crt
  local origin_crt="${INPUT_DIR}/origin.crt"
  local origin_key="/etc/ssl/portfolio/origin.key"
  if [[ -L "${origin_crt}" ]]; then
    add_issue "rebuild-input/origin.crt: シンボリックリンクは使えません"
  elif [[ ! -f "${origin_crt}" || ! -r "${origin_crt}" ]]; then
    add_issue "rebuild-input/origin.crt: ファイルがありません"
    show_csr=1
  else
    local crt_pub="" key_pub=""
    if ! crt_pub="$(openssl x509 -in "${origin_crt}" -pubkey -noout 2>/dev/null)"; then
      add_issue "rebuild-input/origin.crt: 証明書として読み取れません"
    else
      if ! key_pub="$(openssl pkey -in "${origin_key}" -pubout 2>/dev/null)"; then
        add_issue "rebuild-input/origin.crt: ${origin_key} から公開鍵を読み取れません"
      elif [[ -z "${crt_pub}" || "${crt_pub}" != "${key_pub}" ]]; then
        add_issue "rebuild-input/origin.crt: 公開鍵が ${origin_key} と一致しません"
      fi
      if ! openssl x509 -in "${origin_crt}" -checkend 0 -noout >/dev/null 2>&1; then
        add_issue "rebuild-input/origin.crt: 証明書の期限が切れています"
      fi
    fi
  fi

  # 3. aop-ca.crt と aop-client.crt
  local aop_ca="${INPUT_DIR}/aop-ca.crt"
  local aop_client="${INPUT_DIR}/aop-client.crt"
  local aop_ca_ok=0 aop_client_ok=0
  if [[ -L "${aop_ca}" ]]; then
    add_issue "rebuild-input/aop-ca.crt: シンボリックリンクは使えません"
  elif [[ ! -f "${aop_ca}" || ! -r "${aop_ca}" ]]; then
    add_issue "rebuild-input/aop-ca.crt: ファイルがありません"
  elif ! openssl x509 -in "${aop_ca}" -noout >/dev/null 2>&1; then
    add_issue "rebuild-input/aop-ca.crt: 証明書として読み取れません"
  else
    aop_ca_ok=1
  fi

  if [[ -L "${aop_client}" ]]; then
    add_issue "rebuild-input/aop-client.crt: シンボリックリンクは使えません"
  elif [[ ! -f "${aop_client}" || ! -r "${aop_client}" ]]; then
    add_issue "rebuild-input/aop-client.crt: ファイルがありません"
  elif ! openssl x509 -in "${aop_client}" -noout >/dev/null 2>&1; then
    add_issue "rebuild-input/aop-client.crt: 証明書として読み取れません"
  else
    aop_client_ok=1
    if ! openssl x509 -in "${aop_client}" -checkend 0 -noout >/dev/null 2>&1; then
      add_issue "rebuild-input/aop-client.crt: 証明書の期限が切れています"
    fi
  fi

  if (( aop_ca_ok && aop_client_ok )); then
    if ! openssl verify -CAfile "${aop_ca}" -no-CApath -no-CAstore "${aop_client}" >/dev/null 2>&1; then
      add_issue "rebuild-input/aop-client.crt: aop-ca.crt で検証できません（または期限切れ）"
    fi
  fi

  # 4. backup-recipient.txt（portfolio-backup.sh の正規表現に合わせる）
  local recipient_file="${INPUT_DIR}/backup-recipient.txt"
  if [[ -L "${recipient_file}" ]]; then
    add_issue "rebuild-input/backup-recipient.txt: シンボリックリンクは使えません"
  elif [[ ! -f "${recipient_file}" || ! -r "${recipient_file}" ]]; then
    add_issue "rebuild-input/backup-recipient.txt: ファイルがありません"
  else
    local recipient=""
    IFS= read -r -d '' recipient < "${recipient_file}" || true
    recipient="${recipient%$'\n'}"
    if [[ ! "${recipient}" =~ ^age1[023456789acdefghjklmnpqrstuvwxyz]{58}$ ]]; then
      add_issue "rebuild-input/backup-recipient.txt: X25519 の公開鍵（age1...）1 行だけではありません"
    fi
  fi

  # 5. expires-backup-write-url と expires-honeypot-read-url
  today_utc="$(date -u +%Y-%m-%d)"
  local exp_name exp_path exp_val
  for exp_name in expires-backup-write-url expires-honeypot-read-url; do
    exp_path="${INPUT_DIR}/${exp_name}"
    if [[ -L "${exp_path}" ]]; then
      add_issue "rebuild-input/${exp_name}: シンボリックリンクは使えません"
    elif [[ ! -f "${exp_path}" || ! -r "${exp_path}" ]]; then
      add_issue "rebuild-input/${exp_name}: ファイルがありません"
    else
      exp_val=""
      IFS= read -r -d '' exp_val < "${exp_path}" || true
      exp_val="${exp_val%$'\n'}"
      if ! is_real_date "${exp_val}"; then
        add_issue "rebuild-input/${exp_name}: 実在する YYYY-MM-DD の 1 行だけではありません"
      elif [[ ! "${exp_val}" > "${today_utc}" ]]; then
        add_issue "rebuild-input/${exp_name}: 今日（UTC ${today_utc}）より後の日付にしてください"
      fi
    fi
  done

  # 6. daily.env
  local daily_env="${INPUT_DIR}/daily.env"
  if [[ -f "${STARTED_FILE}" ]]; then
    started_date="$(tr -d '[:space:]' < "${STARTED_FILE}")"
  fi
  if [[ -L "${daily_env}" ]]; then
    add_issue "rebuild-input/daily.env: シンボリックリンクは使えません"
  elif [[ ! -f "${daily_env}" || ! -r "${daily_env}" ]]; then
    add_issue "rebuild-input/daily.env: ファイルがありません"
  else
    local -a req_keys=(
      UPTIMEROBOT_MONITOR_ID
      RESOURCE_USAGE_START_DATE
      KERNEL_LOG_START_DATE
      NGINX_LOG_START_DATE
      CLOUDFLARE_HTTP_REQUESTS_START_DATE
      CLOUDFLARE_FIREWALL_EVENTS_START_DATE
      HONEYPOT_START_DATE
    )
    local k val
    for k in "${req_keys[@]}"; do
      if ! grep -q "^${k}=" "${daily_env}"; then
        add_issue "rebuild-input/daily.env: ${k} がありません"
      fi
    done

    if grep -q '^UPTIMEROBOT_MONITOR_ID=' "${daily_env}"; then
      val="$(sed -n 's/^UPTIMEROBOT_MONITOR_ID=//p' "${daily_env}" | tail -n 1)"
      if [[ "${val}" != "none" ]]; then
        if [[ ! "${val}" =~ ^[1-9][0-9]*$ ]]; then
          add_issue "rebuild-input/daily.env: UPTIMEROBOT_MONITOR_ID は none または 1 以上の整数にしてください"
        fi
        if ! grep -q '^UPTIMEROBOT_START_DATE=' "${daily_env}"; then
          add_issue "rebuild-input/daily.env: UPTIMEROBOT_MONITOR_ID が有効なときは UPTIMEROBOT_START_DATE が必要です"
        else
          local ur_start
          ur_start="$(sed -n 's/^UPTIMEROBOT_START_DATE=//p' "${daily_env}" | tail -n 1)"
          if ! is_real_date "${ur_start}"; then
            add_issue "rebuild-input/daily.env: UPTIMEROBOT_START_DATE が実在する YYYY-MM-DD の日付ではありません"
          fi
        fi
      fi
    fi

    for k in KERNEL_LOG_START_DATE NGINX_LOG_START_DATE; do
      if grep -q "^${k}=" "${daily_env}"; then
        val="$(sed -n "s/^${k}=//p" "${daily_env}" | tail -n 1)"
        if [[ "${val}" != "none" ]]; then
          if ! is_real_date "${val}"; then
            add_issue "rebuild-input/daily.env: ${k} が実在する YYYY-MM-DD の日付ではありません"
          elif ! is_real_date "${started_date}"; then
            add_issue "rebuild-input/daily.env: 構築開始日（${STARTED_FILE}）を読み取れないため ${k} を検証できません"
          elif [[ ! "${val}" > "${started_date}" ]]; then
            add_issue "rebuild-input/daily.env: ${k} は none か、構築開始日（${started_date}）より後の日付にしてください"
          fi
        fi
      fi
    done
  fi

  # 7. DB
  local db_count="" db_rc=0
  db_count="$(runuser -u postgres -- psql -X -At -v ON_ERROR_STOP=1 -d portfolio \
    -c "SELECT CASE WHEN to_regclass('public.schema_migrations') IS NOT NULL THEN (SELECT count(*) FROM public.schema_migrations) ELSE 0 END" \
    2>/dev/null)" || db_rc=$?
  if (( db_rc != 0 )) || [[ ! "${db_count}" =~ ^[0-9]+$ ]] || (( db_count < 1 )); then
    add_issue "DB: データベース portfolio の public.schema_migrations に 1 行以上ありません（バックアップからリストアしてください）"
  fi

  if (( ${#issues[@]} > 0 )); then
    echo
    echo "=== 準備が足りない項目（${#issues[@]} 件） ==="
    printf '  - %s\n' "${issues[@]}"
    if (( show_csr )) && [[ -f "${ORIGIN_CSR_FILE}" ]]; then
      echo
      echo "=== Origin CA 証明書用の CSR（Cloudflare に貼り付けてください） ==="
      cat "${ORIGIN_CSR_FILE}"
    fi
    echo
    echo "不足・誤りをそろえてから、同じコマンドをもう一度実行してください:"
    echo "  sudo bash ~/server/rebuild/rebuild.sh"
    current_step=""
    current_readme=""
    planned_exit=20
    exit 20
  fi

  echo "[OK] すべての準備項目を確認しました。"
}

step_inputs() {
  if [[ -L "${INPUT_DIR}" || ! -d "${INPUT_DIR}" ]]; then
    echo "Error: 入力フォルダが通常のディレクトリではありません: ${INPUT_DIR}" >&2
    return 1
  fi

  local dir
  for dir in /etc/ssl/portfolio /etc/nginx/portfolio /etc/portfolio /etc/portfolio/expires.d; do
    if [[ -L "${dir}" ]]; then
      echo "Error: 配置先ディレクトリがシンボリックリンクです: ${dir}" >&2
      return 1
    fi
  done

  # /etc/ssl/portfolio は 0700 のままにする。
  install -d -m 0700 -o root -g root /etc/ssl/portfolio
  install -d -m 0755 -o root -g root /etc/nginx/portfolio /etc/portfolio /etc/portfolio/expires.d

  local -a pairs=(
    "origin.crt:/etc/ssl/portfolio/origin.crt"
    "aop-ca.crt:/etc/nginx/portfolio/aop-ca.crt"
    "aop-client.crt:/etc/nginx/portfolio/aop-client.crt"
    "backup-recipient.txt:/etc/portfolio/backup-recipient.txt"
    "expires-backup-write-url:/etc/portfolio/expires.d/backup-write-url"
    "expires-honeypot-read-url:/etc/portfolio/expires.d/honeypot-read-url"
    "daily.env:/etc/portfolio/daily.env"
  )
  local pair src_name dst src
  for pair in "${pairs[@]}"; do
    src_name="${pair%%:*}"
    dst="${pair#*:}"
    src="${INPUT_DIR}/${src_name}"
    if [[ -L "${src}" || ! -f "${src}" || ! -r "${src}" ]]; then
      echo "Error: 入力ファイルが通常の読み取り可能ファイルではありません: ${src}" >&2
      return 1
    fi
    if [[ -L "${dst}" ]]; then
      echo "Error: 配置先がシンボリックリンクです: ${dst}" >&2
      return 1
    fi
    if [[ -f "${dst}" ]] && cmp -s -- "${src}" "${dst}" && [[ "$(stat -c '%u:%g %a' "${dst}")" == "0:0 644" ]]; then
      echo "[変更なし] ${dst}"
    else
      install -m 0644 -o root -g root -- "${src}" "${dst}"
      echo "[配置] ${dst}"
    fi
  done
}

step_migrate() {
  bash "${DB_DIR}/migrate.sh"
}

step_nginx() {
  bash "${SERVER_DIR}/nginx/apply-nginx.sh" --verify-client on
}

step_nginx_hardening() {
  bash "${SERVER_DIR}/nginx/apply-nginx-hardening.sh"
}

step_updates() {
  bash "${SERVER_DIR}/updates/apply-updates.sh"
}

step_os_upgrade() {
  local svc prev_id props
  for svc in apt-daily.service apt-daily-upgrade.service; do
    # タイマーで動いている途中なら、終わるのを待ってから、もう 1 回動かす。
    wait_unit_stopped "${svc}"
    prev_id="$(systemctl show -p InvocationID "${svc}")"
    echo "${svc} を実行しています（数分かかることがあります）..."
    # 更新で D-Bus や systemd が入れ替わると接続が切れ、処理が続いていても start が失敗を返す。
    # start の終了コードでは判断せず、ユニットが止まるのを待って、今回の実行の結果を調べる。
    systemctl start "${svc}" || true
    wait_unit_stopped "${svc}"
    props="$(systemctl show -p Result -p InvocationID "${svc}")"
    if ! grep -qx 'Result=success' <<< "${props}" || grep -qxF "${prev_id}" <<< "${props}" || grep -qx 'InvocationID=' <<< "${props}"; then
      echo "Error: ${svc} が成功しませんでした（${props//$'\n'/、}）。journalctl -u ${svc} で確認してください。" >&2
      return 1
    fi
    echo "[OK] ${svc} が完了しました。"
  done
}

step_notify() {
  bash "${SERVER_DIR}/notify/apply-notify.sh" --no-run
}

step_backup() {
  bash "${SERVER_DIR}/backup/apply-backup.sh"
}

step_api() {
  bash "${SERVER_DIR}/api/apply-api.sh"
}

step_deploy() {
  bash "${SERVER_DIR}/deploy/apply-deploy.sh"
  if [[ ! -L /opt/portfolio/current || ! -d /opt/portfolio/current ]]; then
    echo "Error: /opt/portfolio/current が存在しません。" >&2
    return 1
  fi
  local api_state
  api_state="$(systemctl is-active portfolio-api.service 2>/dev/null || true)"
  if [[ "${api_state}" != "active" ]]; then
    echo "Error: portfolio-api.service が active ではありません (state=${api_state:-不明})。" >&2
    return 1
  fi
  echo "[OK] /opt/portfolio/current の存在と portfolio-api.service の active を確認しました。"
}

step_metrics() {
  bash "${SERVER_DIR}/metrics/apply-metrics.sh"
}

step_daily() {
  bash "${SERVER_DIR}/daily/apply-daily.sh"
}

step_log_ship() {
  local sa_list=""
  sa_list="$(curl -q -fsS --connect-timeout 3 --max-time 10 \
    -H 'Metadata-Flavor: Google' \
    'http://169.254.169.254/computeMetadata/v1/instance/service-accounts/')"
  if [[ -z "${sa_list//[[:space:]]/}" ]]; then
    echo "サービスアカウントが割り当てられていないため、log-ship は未適用として飛ばします。"
    : > "${SKIPPED_LOG_SHIP_FILE}"
    chmod 0600 "${SKIPPED_LOG_SHIP_FILE}"
    return 0
  fi
  rm -f -- "${SKIPPED_LOG_SHIP_FILE}"
  bash "${SERVER_DIR}/log-ship/apply-log-ship.sh" --init
}

step_file_watch() {
  # apply-file-watch.sh --init は、基準（state.json）がすでにあれば作り直さずにサービス確認とタイマー有効化へ進む。
  bash "${SERVER_DIR}/file-watch/apply-file-watch.sh" --init
}

step_finish() {
  local -a timers=(
    portfolio-reboot.timer
    portfolio-health.timer
    portfolio-cert-check.timer
    portfolio-deploy.timer
    portfolio-metrics.timer
    portfolio-daily.timer
    portfolio-backup.timer
    portfolio-file-watch.timer
  )
  if [[ ! -f "${SKIPPED_LOG_SHIP_FILE}" ]]; then
    timers+=(portfolio-log-ship.timer)
  fi

  local check_failed=0 t active_st enabled_st
  echo "=== タイマーの確認 ==="
  for t in "${timers[@]}"; do
    active_st="$(systemctl is-active "${t}" 2>/dev/null || true)"
    enabled_st="$(systemctl is-enabled "${t}" 2>/dev/null || true)"
    if [[ "${active_st}" == "active" && "${enabled_st}" == "enabled" ]]; then
      printf '[OK] %s: active / enabled\n' "${t}"
    else
      printf '[NG] %s: active=%s, enabled=%s\n' "${t}" "${active_st:-不明}" "${enabled_st:-不明}"
      check_failed=1
    fi
  done

  echo
  echo "=== 証明書の有効期限の監視（portfolio-cert-check.service） ==="
  local cert_rc=0 cert_result=""
  systemctl start portfolio-cert-check.service || cert_rc=$?
  cert_result="$(systemctl show -p Result --value portfolio-cert-check.service 2>/dev/null || true)"
  if (( cert_rc == 0 )) && [[ "${cert_result}" == "success" ]]; then
    echo "[OK] portfolio-cert-check.service: success"
  else
    printf '[NG] portfolio-cert-check.service: exit=%d, Result=%s\n' "${cert_rc}" "${cert_result:-不明}"
    check_failed=1
  fi

  echo
  echo "=== ヘルスチェック（人が内容を確かめる） ==="
  local health_out="" health_rc=0 shown=0 line
  health_out="$(/usr/local/sbin/portfolio-health.sh 2>&1)" || health_rc=$?
  while IFS= read -r line; do
    if [[ "${line}" == *"[NG]"* || "${line}" == *"[要確認]"* ]]; then
      printf '%s\n' "${line}"
      shown=1
    fi
  done <<< "${health_out}"
  if (( ! shown )); then
    echo "（[NG] および [要確認] の行はありません）"
  fi
  printf '（portfolio-health.sh の終了コード: %d。前日より古いバックアップから戻した場合は訪問者数などが [NG] になるため、ここでは失敗にしません）\n' "${health_rc}"

  if (( check_failed )); then
    echo >&2
    echo "Error: タイマーまたは portfolio-cert-check.service の確認に失敗しました。" >&2
    return 1
  fi
}

# -----------------------------------------------------------------------------
# メインループ（手順を順番に実行する）
# -----------------------------------------------------------------------------
run_worker() {
  local i name desc readme fn_name step_start step_elapsed
  local total_sec=0 dur_file dur_val

  for (( i = 0; i < STEP_COUNT; i++ )); do
    name="${STEP_NAMES[i]}"
    desc="${STEP_DESCS[i]}"
    readme="${STEP_READMES[i]}"
    fn_name="step_${name//-/_}"

    # sshd と firewall の両方が確定するまで、cloudflare-ips に進まない。
    if [[ "${name}" == "cloudflare-ips" ]]; then
      if [[ ! -f "${DONE_DIR}/sshd" || ! -f "${DONE_DIR}/firewall" ]]; then
        echo
        echo "sshd とファイアウォールの確定待ちです。"
        echo "10 分以内に、新しい SSH 接続で同じコマンドを実行してください（既存の接続の再利用ではなく、新しく接続してください）。"
        echo "  sudo bash ~/server/rebuild/rebuild.sh"
        planned_exit=10
        exit 10
      fi
    fi

    if [[ "${name}" != "prepare" && "${name}" != "inputs" && -f "${DONE_DIR}/${name}" ]]; then
      printf '[%d/%d] %s：済み\n' "$((i + 1))" "${STEP_COUNT}" "${name}"
      continue
    fi

    printf '\n[%d/%d] %s：%s\n' "$((i + 1))" "${STEP_COUNT}" "${name}" "${desc}"
    step_start="${SECONDS}"
    current_step="${name}"
    current_readme="${readme}"

    # if や || の中に入れず直接呼び、手順内の 1 コマンドの失敗も set -e で即座に手順の失敗にする。
    "${fn_name}"

    current_step=""
    current_readme=""
    step_elapsed=$((SECONDS - step_start))
    record_duration "${name}" "${step_elapsed}"

    if [[ "${name}" == "sshd" || "${name}" == "firewall" ]]; then
      case "${rollback_step_state}" in
        confirmed)
          printf '[%d/%d] %s：確定完了（%d 秒）\n' "$((i + 1))" "${STEP_COUNT}" "${name}" "${step_elapsed}"
          ;;
        waiting)
          printf '[%d/%d] %s：確定待ち（%d 秒）\n' "$((i + 1))" "${STEP_COUNT}" "${name}" "${step_elapsed}"
          ;;
        *)
          printf '[%d/%d] %s：適用完了・確定待ち（%d 秒）\n' "$((i + 1))" "${STEP_COUNT}" "${name}" "${step_elapsed}"
          ;;
      esac
    elif [[ "${name}" == "prepare" || "${name}" == "inputs" ]]; then
      printf '[%d/%d] %s：完了（%d 秒）\n' "$((i + 1))" "${STEP_COUNT}" "${name}" "${step_elapsed}"
    else
      mark_done "${name}"
      printf '[%d/%d] %s：完了（%d 秒）\n' "$((i + 1))" "${STEP_COUNT}" "${name}" "${step_elapsed}"
    fi
  done

  rm -f -- "${NEEDRESTART_CONF}"
  sync
  TZ=Asia/Tokyo date '+%Y-%m-%dT%H:%M:%S+09:00' > "${COMPLETED_FILE}"
  chmod 0600 "${COMPLETED_FILE}"

  shopt -s nullglob
  for dur_file in "${DURATIONS_DIR}"/*; do
    dur_val="$(tr -d '[:space:]' < "${dur_file}")"
    if [[ "${dur_val}" =~ ^[0-9]+$ ]]; then
      total_sec=$((total_sec + dur_val))
    fi
  done
  shopt -u nullglob

  echo
  echo "=== 構築が完了しました ==="
  printf '手順の所要時間合計: %d 秒（%d 分 %d 秒）\n' "${total_sec}" "$((total_sec / 60))" "$((total_sec % 60))"
  if [[ -f "${SKIPPED_LOG_SHIP_FILE}" ]]; then
    echo "飛ばした手順: log-ship（未適用）"
  else
    echo "飛ばした手順: なし"
  fi
  echo
  echo "このあと人が確認・実施すること（詳細は infra/server/rebuild/README.md を参照）:"
  echo "  - 上のヘルスチェックの [NG]・[要確認] の内容を確認する"
  echo "  - 一時停止していた Healthchecks.io のチェックを再開する"
  echo "  - 公開鍵を新しく配置したため、その日のうちにバックアップのリストア確認を行う（infra/server/backup/README.md）"
  echo "  - rsyslog を止める前に作られた古いログのファイルを削除する（infra/server/base/README.md）"
}

run_worker
