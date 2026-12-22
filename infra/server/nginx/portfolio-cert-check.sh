#!/usr/bin/env bash
# 本番 VM（portfolio-web）の TLS 証明書の有効期限を読み取り専用で確認する（portfolio-cert-check.service から実行）。
# 検証用に環境変数 CERT_CHECK_NOW で現在時刻を外から渡せる（UNIX 秒または date -d が解釈できる形式）。
# 対象ファイルは既定で 3 つ。テスト用に CERT_CHECK_FILES（コロン区切り）で上書きできる。
set -euo pipefail

if [[ $# -ne 0 ]]; then
  printf 'portfolio-cert-check: Usage: %s\n' "$0" >&2
  exit 2
fi

if ! command -v openssl >/dev/null 2>&1; then
  echo "portfolio-cert-check: [NG] openssl コマンドが見つからない"
  exit 1
fi

now_epoch=""
if [[ -n "${CERT_CHECK_NOW:-}" ]]; then
  if [[ "${CERT_CHECK_NOW}" =~ ^[0-9]+$ ]]; then
    now_input="@${CERT_CHECK_NOW}"
  else
    now_input="${CERT_CHECK_NOW}"
  fi
  if ! now_epoch="$(LC_ALL=C date -u -d "${now_input}" +%s 2>/dev/null)"; then
    printf 'portfolio-cert-check: [NG] CERT_CHECK_NOW の時刻を解釈できない (%s)\n' "${CERT_CHECK_NOW}"
    exit 1
  fi
else
  now_epoch="$(date +%s)"
fi

if [[ -n "${CERT_CHECK_FILES:-}" ]]; then
  IFS=: read -r -a cert_files <<< "${CERT_CHECK_FILES}"
else
  cert_files=(
    "/etc/ssl/portfolio/origin.crt"
    "/etc/nginx/portfolio/aop-ca.crt"
    "/etc/nginx/portfolio/aop-client.crt"
  )
fi

ok_count=0
warn_count=0
ng_count=0

check_cert() {
  local cert_path="$1"
  local enddate_line="" enddate_str="" not_after_epoch="" remaining_sec=0 remaining_days=0

  if [[ ! -f "${cert_path}" ]]; then
    ng_count=$((ng_count + 1))
    printf 'portfolio-cert-check: [NG] %s: ファイルが存在しない\n' "${cert_path}"
    return
  fi

  if [[ ! -r "${cert_path}" ]]; then
    ng_count=$((ng_count + 1))
    printf 'portfolio-cert-check: [NG] %s: ファイルを読み取れない\n' "${cert_path}"
    return
  fi

  if ! enddate_line="$(openssl x509 -enddate -noout -in "${cert_path}" 2>/dev/null)"; then
    ng_count=$((ng_count + 1))
    printf 'portfolio-cert-check: [NG] %s: 証明書として読み取れない\n' "${cert_path}"
    return
  fi

  if [[ "${enddate_line}" != notAfter=* ]]; then
    ng_count=$((ng_count + 1))
    printf 'portfolio-cert-check: [NG] %s: 有効期限の形式が想定外 (%s)\n' "${cert_path}" "${enddate_line}"
    return
  fi

  enddate_str="${enddate_line#notAfter=}"
  if ! not_after_epoch="$(LC_ALL=C date -u -d "${enddate_str}" +%s 2>/dev/null)"; then
    ng_count=$((ng_count + 1))
    printf 'portfolio-cert-check: [NG] %s: 有効期限を秒に変換できない (%s)\n' "${cert_path}" "${enddate_str}"
    return
  fi

  # 期限切れかどうかは日数ではなく秒で比較する（切れる時刻が今以下なら NG）。
  if (( not_after_epoch <= now_epoch )); then
    ng_count=$((ng_count + 1))
    printf 'portfolio-cert-check: [NG] %s: 期限切れ (notAfter=%s)\n' "${cert_path}" "${enddate_str}"
    return
  fi

  remaining_sec=$((not_after_epoch - now_epoch))
  remaining_days=$((remaining_sec / 86400))

  if (( remaining_days <= 60 )); then
    warn_count=$((warn_count + 1))
    printf 'portfolio-cert-check: [要確認] %s: 残り %d 日 (notAfter=%s)\n' "${cert_path}" "${remaining_days}" "${enddate_str}"
  else
    ok_count=$((ok_count + 1))
    printf 'portfolio-cert-check: [OK] %s: 残り %d 日 (notAfter=%s)\n' "${cert_path}" "${remaining_days}" "${enddate_str}"
  fi
}

for cert_file in "${cert_files[@]}"; do
  check_cert "${cert_file}"
done

printf 'portfolio-cert-check: OK: %d / 要確認: %d / NG: %d\n' "${ok_count}" "${warn_count}" "${ng_count}"

# Slack への通知と Healthchecks.io への ping は portfolio-run-report.sh が行う。

if (( ng_count > 0 )); then
  exit 1
fi
