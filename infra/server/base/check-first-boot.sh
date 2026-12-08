#!/usr/bin/env bash
# 本番 VM（portfolio-web）の初回起動状態を読み取り専用で確認する。
# 何もインストールせず、何も書き換えない。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

ok_count=0
warn_count=0
ng_count=0

report_ok() {
  ok_count=$((ok_count + 1))
  printf '[OK] %s: %s\n' "$1" "$2"
}

report_warn() {
  warn_count=$((warn_count + 1))
  printf '[要確認] %s: %s\n' "$1" "$2"
}

report_ng() {
  ng_count=$((ng_count + 1))
  printf '[NG] %s: %s\n' "$1" "$2"
}

report_info() {
  printf '[情報] %s: %s\n' "$1" "$2"
}

echo "=== 1. cloud-init ==="
if command -v cloud-init >/dev/null 2>&1; then
  ci_rc=0
  ci_out="$(cloud-init status --long 2>&1)" || ci_rc=$?
  ci_status="$(printf '%s\n' "${ci_out}" | awk -F':[[:space:]]*' '$1 == "status" { print $2; exit }')"
  ci_has_errors_key=0
  ci_errors=""
  if grep -q '^errors:' <<< "${ci_out}"; then
    ci_has_errors_key=1
    ci_errors="$(printf '%s\n' "${ci_out}" | awk -F':[[:space:]]*' '$1 == "errors" { print $2; exit }')"
  fi
  ci_has_rec_key=0
  ci_rec_errors=""
  if grep -q '^recoverable_errors:' <<< "${ci_out}"; then
    ci_has_rec_key=1
    ci_rec_errors="$(printf '%s\n' "${ci_out}" | awk -F':[[:space:]]*' '$1 == "recoverable_errors" { print $2; exit }')"
  fi

  ci_errors_ok=1
  if [[ "${ci_has_errors_key}" -eq 1 && "${ci_errors}" != "[]" ]]; then
    ci_errors_ok=0
  fi
  ci_rec_ok=1
  if [[ "${ci_has_rec_key}" -eq 1 && "${ci_rec_errors}" != "{}" && "${ci_rec_errors}" != "[]" ]]; then
    ci_rec_ok=0
  fi

  if [[ "${ci_rc}" -eq 0 && "${ci_status}" == "done" && "${ci_errors_ok}" -eq 1 && "${ci_rec_ok}" -eq 1 ]]; then
    report_ok "cloud-init" "完了・エラーなし (status=done)"
  else
    report_ng "cloud-init" "未完了またはエラーあり (exit=${ci_rc}, status=${ci_status:-不明}, errors_ok=${ci_errors_ok}, recoverable_ok=${ci_rec_ok})"
  fi
else
  report_ng "cloud-init" "cloud-init コマンドが見つからない"
fi
echo

echo "=== 2. ユーザーと sudo グループ ==="
sudo_user="${SUDO_USER:-}"
sudo_user_valid=0
if [[ -z "${sudo_user}" || "${sudo_user}" == "root" || "${sudo_user}" == "ubuntu" ]]; then
  report_ng "SUDO_USER" "SUDO_USER が未設定か root または ubuntu である"
else
  if grep -qx 'sudo' < <(id -nG "${sudo_user}" 2>/dev/null | tr ' ' '\n'); then
    sudo_user_valid=1
    report_ok "SUDO_USER" "root でも ubuntu でもなく sudo グループに所属している"
  else
    report_ng "SUDO_USER" "sudo グループに所属していない"
  fi
fi

if id -u ubuntu >/dev/null 2>&1; then
  report_ng "ubuntu ユーザー" "ubuntu ユーザーが存在する"
else
  report_ok "ubuntu ユーザー" "存在しない"
fi
echo

echo "=== 3. OS Login ==="
oslogin_meta_rc=0
oslogin_meta="$(curl -fsS --max-time 5 -H 'Metadata-Flavor: Google' 'http://169.254.169.254/computeMetadata/v1/instance/attributes/enable-oslogin' 2>/dev/null)" || oslogin_meta_rc=$?
oslogin_meta="$(printf '%s' "${oslogin_meta}" | tr -d '\r\n')"

if [[ "${oslogin_meta_rc}" -eq 0 && "${oslogin_meta}" == "FALSE" ]]; then
  report_ok "OS Login (メタデータ)" "enable-oslogin は FALSE"
else
  report_ng "OS Login (メタデータ)" "enable-oslogin が FALSE ではない (exit=${oslogin_meta_rc}, value=${oslogin_meta:-取得不可})"
fi

if [[ -r /etc/nsswitch.conf ]]; then
  if awk '!/^[[:space:]]*#/ && /oslogin/ { found = 1; exit } END { exit !found }' /etc/nsswitch.conf; then
    report_ng "OS Login (nsswitch.conf)" "/etc/nsswitch.conf に oslogin の記載がある"
  else
    report_ok "OS Login (nsswitch.conf)" "/etc/nsswitch.conf に oslogin はない"
  fi
else
  report_ng "OS Login (nsswitch.conf)" "/etc/nsswitch.conf を読めない"
fi
echo

echo "=== 4. Tailscale ==="
if command -v tailscale >/dev/null 2>&1; then
  ts_rc=0
  ts_json="$(tailscale status --json 2>/dev/null)" || ts_rc=$?
  if [[ "${ts_rc}" -ne 0 || -z "${ts_json}" ]]; then
    report_ng "Tailscale 接続・タグ・鍵期限" "tailscale status --json の取得に失敗した (exit=${ts_rc})"
  elif ! command -v python3 >/dev/null 2>&1; then
    report_ng "Tailscale 接続・タグ・鍵期限" "python3 が見つからないため JSON を解析できない"
  else
    ts_parsed="$(printf '%s\n' "${ts_json}" | python3 -I -c '
import json, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print("parse_error=1")
    sys.exit(0)
state = str(data.get("BackendState") or "")
self_node = data.get("Self") or {}
online = bool(self_node.get("Online") is True)
tags = self_node.get("Tags")
if not isinstance(tags, list):
    tags = []
tags_exact = (tags == ["tag:prod"])
key_exp = self_node.get("KeyExpiry")
no_expiry = (key_exp is None) or (key_exp == "") or (isinstance(key_exp, str) and key_exp.startswith("0001-01-01"))
print("parse_error=0")
print(f"state={state}")
print(f"online={str(online).lower()}")
print(f"tags_exact={str(tags_exact).lower()}")
print(f"tags_count={len(tags)}")
print(f"no_expiry={str(no_expiry).lower()}")
')"
    ts_parse_error="$(printf '%s\n' "${ts_parsed}" | awk -F= '$1 == "parse_error" { print $2; exit }')"
    ts_state="$(printf '%s\n' "${ts_parsed}" | awk -F= '$1 == "state" { print $2; exit }')"
    ts_online="$(printf '%s\n' "${ts_parsed}" | awk -F= '$1 == "online" { print $2; exit }')"
    ts_tags_exact="$(printf '%s\n' "${ts_parsed}" | awk -F= '$1 == "tags_exact" { print $2; exit }')"
    ts_tags_count="$(printf '%s\n' "${ts_parsed}" | awk -F= '$1 == "tags_count" { print $2; exit }')"
    ts_no_expiry="$(printf '%s\n' "${ts_parsed}" | awk -F= '$1 == "no_expiry" { print $2; exit }')"

    if [[ "${ts_parse_error}" != "0" ]]; then
      report_ng "Tailscale 接続・タグ・鍵期限" "JSON の解析に失敗した"
    else
      if [[ "${ts_state}" == "Running" && "${ts_online}" == "true" ]]; then
        report_ok "Tailscale 接続" "接続中 (BackendState=Running, Online=true)"
      else
        report_ng "Tailscale 接続" "未接続または停止中 (BackendState=${ts_state:-不明}, Online=${ts_online:-不明})"
      fi

      if [[ "${ts_tags_exact}" == "true" ]]; then
        report_ok "Tailscale タグ" "tag:prod のみ (件数=1)"
      else
        report_ng "Tailscale タグ" "tag:prod のみではない (件数=${ts_tags_count:-不明})"
      fi

      if [[ "${ts_no_expiry}" == "true" ]]; then
        report_ok "Tailscale 鍵の期限" "期限なし"
      else
        report_ng "Tailscale 鍵の期限" "期限あり"
      fi
    fi
  fi

  ts_nf_rc=0
  ts_nf_out="$(tailscale get netfilter-mode 2>&1)" || ts_nf_rc=$?
  ts_nf_val="$(printf '%s' "${ts_nf_out}" | tr -d '\r\n' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
  if [[ "${ts_nf_rc}" -eq 0 && "${ts_nf_val}" == "off" ]]; then
    report_ok "Tailscale netfilter-mode" "off"
  elif [[ "${ts_nf_rc}" -eq 0 && ( "${ts_nf_val}" == "on" || "${ts_nf_val}" == "nodivert" ) ]]; then
    report_ng "Tailscale netfilter-mode" "off ではない (${ts_nf_val})"
  else
    report_warn "Tailscale netfilter-mode" "tailscale get netfilter-mode で値を取得できなかった (exit=${ts_nf_rc})"
  fi
else
  report_ng "Tailscale" "tailscale コマンドが見つからない"
fi
echo

echo "=== 5. シリアルコンソール ==="
sg_active="$(systemctl is-active serial-getty@ttyS0.service 2>/dev/null || true)"
sg_enabled="$(systemctl is-enabled serial-getty@ttyS0.service 2>/dev/null || true)"
if [[ "${sg_active}" == "active" || "${sg_enabled}" == "enabled" || "${sg_enabled}" == "enabled-runtime" ]]; then
  report_ok "serial-getty@ttyS0.service" "有効または稼働中 (active=${sg_active:-不明}, enabled=${sg_enabled:-不明})"
else
  report_ng "serial-getty@ttyS0.service" "有効でも稼働中でもない (active=${sg_active:-不明}, enabled=${sg_enabled:-不明})"
fi

if [[ "${sudo_user_valid}" -eq 1 ]]; then
  passwd_state="$(passwd -S "${sudo_user}" 2>/dev/null | awk '{ print $2 }' || true)"
  if [[ "${passwd_state}" == "P" ]]; then
    report_ok "SUDO_USER のパスワード" "設定あり (P)"
  else
    report_ng "SUDO_USER のパスワード" "状態が P ではない (${passwd_state:-不明})"
  fi
else
  report_ng "SUDO_USER のパスワード" "SUDO_USER が不正なため確認できない"
fi
echo

echo "=== 6. sshd の現在の設定（比較用・判定対象外） ==="
if command -v sshd >/dev/null 2>&1; then
  sshd_rc=0
  sshd_t_out="$(sshd -T 2>/dev/null)" || sshd_rc=$?
  if [[ "${sshd_rc}" -eq 0 ]]; then
    report_info "sshd -T" "現在の設定値は以下のとおり"
    for key in passwordauthentication kbdinteractiveauthentication permitrootlogin pubkeyauthentication allowusers; do
      val="$(printf '%s\n' "${sshd_t_out}" | awk -v k="${key}" 'tolower($1) == k { $1 = ""; sub(/^ /, ""); print; exit }')"
      printf '  %s: %s\n' "${key}" "${val:-（未設定）}"
    done
  else
    report_warn "sshd -T" "sshd -T の実行に失敗した (exit=${sshd_rc})"
  fi
else
  report_warn "sshd -T" "sshd コマンドが見つからない"
fi
echo

echo "=== 7. スワップと zram モジュール ==="
swapon_out="$(swapon --show 2>/dev/null || true)"
if [[ -n "${swapon_out}" ]]; then
  report_info "スワップ (swapon --show)" "あり"
  printf '%s\n' "${swapon_out}"
else
  report_info "スワップ (swapon --show)" "なし"
fi

if modinfo zram >/dev/null 2>&1; then
  report_ok "zram カーネルモジュール" "あり"
else
  report_warn "zram カーネルモジュール" "なし（手順5で止まる見込み）"
fi
echo

echo "=== 8. ファイアウォール ==="
ipt_count=0
if command -v iptables-save >/dev/null 2>&1; then
  ipt_out="$(iptables-save 2>/dev/null || true)"
  ipt_count="$(printf '%s\n' "${ipt_out}" | awk '/^-A / { c++ } END { print c + 0 }')"
  report_info "iptables-save" "ルール数=${ipt_count}"
  if [[ -n "${ipt_out}" ]]; then
    printf '%s\n' "${ipt_out}"
  else
    echo "  （出力なし）"
  fi
else
  report_info "iptables-save" "コマンドなし（ルール数=0）"
fi

ip6t_count=0
if command -v ip6tables-save >/dev/null 2>&1; then
  ip6t_out="$(ip6tables-save 2>/dev/null || true)"
  ip6t_count="$(printf '%s\n' "${ip6t_out}" | awk '/^-A / { c++ } END { print c + 0 }')"
  report_info "ip6tables-save" "ルール数=${ip6t_count}"
  if [[ -n "${ip6t_out}" ]]; then
    printf '%s\n' "${ip6t_out}"
  else
    echo "  （出力なし）"
  fi
else
  report_info "ip6tables-save" "コマンドなし（ルール数=0）"
fi

nft_count=0
if command -v nft >/dev/null 2>&1; then
  nft_out="$(nft list ruleset 2>/dev/null || true)"
  nft_json_rc=0
  nft_json_out="$(nft -j list ruleset 2>/dev/null)" || nft_json_rc=$?
  if [[ "${nft_json_rc}" -eq 0 && -n "${nft_json_out}" ]] && command -v python3 >/dev/null 2>&1; then
    nft_count="$(printf '%s\n' "${nft_json_out}" | python3 -I -c '
import json, sys
try:
    data = json.load(sys.stdin)
    items = data.get("nftables", [])
    print(sum(1 for x in items if isinstance(x, dict) and "rule" in x))
except Exception:
    print(-1)
')"
  else
    nft_count=-1
  fi
  if [[ ! "${nft_count}" =~ ^[0-9]+$ ]]; then
    nft_count="$(printf '%s\n' "${nft_out}" | awk '
      /^[[:space:]]*$/ { next }
      /^[[:space:]]*#/ { next }
      /^[[:space:]]*(table|chain|set|map|flowtable|counter|quota|limit)[[:space:]]/ { next }
      /^[[:space:]]*type[[:space:]].*hook[[:space:]]/ { next }
      /^[[:space:]]*\}[[:space:]]*$/ { next }
      { c++ }
      END { print c + 0 }
    ')"
  fi
  report_info "nft list ruleset" "ルール数=${nft_count}"
  if [[ -n "${nft_out}" ]]; then
    printf '%s\n' "${nft_out}"
  else
    echo "  （出力なし）"
  fi
else
  report_info "nft list ruleset" "コマンドなし（ルール数=0）"
fi

if (( ipt_count > 0 || ip6t_count > 0 || nft_count > 0 )); then
  report_warn "ファイアウォールのルール" "ルールが1件以上ある（iptables=${ipt_count}, ip6tables=${ip6t_count}, nft=${nft_count}）"
else
  report_ok "ファイアウォールのルール" "ルールなし（iptables=0, ip6tables=0, nft=0）"
fi

if [[ -d /etc/iptables ]]; then
  report_warn "/etc/iptables/" "ディレクトリあり"
else
  report_ok "/etc/iptables/" "なし"
fi

fw_service_active=0
for pkg in iptables-persistent netfilter-persistent ufw; do
  installed="なし"
  if grep -q '^install ok installed$' < <(dpkg-query -W -f='${Status}\n' "${pkg}" 2>/dev/null); then
    installed="あり"
  fi
  svc_active="$(systemctl is-active "${pkg}.service" 2>/dev/null || true)"
  svc_enabled="$(systemctl is-enabled "${pkg}.service" 2>/dev/null || true)"
  extra=""
  if [[ "${pkg}" == "ufw" ]]; then
    if command -v ufw >/dev/null 2>&1; then
      ufw_status_out="$(LC_ALL=C ufw status 2>/dev/null || true)"
      ufw_status="${ufw_status_out%%$'\n'*}"
      extra=", ufw_status=${ufw_status:-不明}"
      if [[ "${ufw_status}" != "Status: inactive" ]]; then
        fw_service_active=1
      fi
    fi
  elif [[ "${svc_active}" == "active" ]]; then
    fw_service_active=1
  fi
  report_info "${pkg}" "パッケージ=${installed}, service_active=${svc_active:-不明}, service_enabled=${svc_enabled:-不明}${extra}"
done

if [[ "${fw_service_active}" -eq 1 ]]; then
  report_warn "ファイアウォール関連サービス" "稼働中または状態不明のサービスがある"
else
  report_ok "ファイアウォール関連サービス" "いずれも未稼働"
fi
echo

echo "=== 結果 ==="
printf 'OK: %d / 要確認: %d / NG: %d\n' "${ok_count}" "${warn_count}" "${ng_count}"
if (( ng_count > 0 )); then
  exit 1
fi
