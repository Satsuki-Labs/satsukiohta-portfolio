#!/usr/bin/env bash
# 本番 VM（portfolio-web）の内部で Origin CA 用の秘密鍵と CSR を生成する。
# 秘密鍵は /etc/ssl/portfolio/origin.key（root:root, 0600）に置き、VM の外に出さない。
# 既存の鍵がある場合は --force を付けない限り上書きせずに終了する。sudo で実行する。
set -euo pipefail

if [[ "$(hostname -s 2>/dev/null || true)" != "portfolio-web" ]]; then
  echo "Error: hostname -s does not match portfolio-web. Aborting." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: Run this script with sudo." >&2
  exit 1
fi

force=0
key_type="ecdsa"
for arg in "$@"; do
  case "${arg}" in
    --force)
      force=1
      ;;
    --rsa)
      key_type="rsa"
      ;;
    *)
      printf 'Usage: %s [--force] [--rsa]\n' "$0" >&2
      exit 2
      ;;
  esac
done

if ! command -v openssl >/dev/null 2>&1; then
  echo "Error: Required command not found: openssl" >&2
  exit 1
fi

SSL_DIR="/etc/ssl/portfolio"
KEY_FILE="${SSL_DIR}/origin.key"
CRT_FILE="${SSL_DIR}/origin.crt"

if [[ -e "${KEY_FILE}" && "${force}" -eq 0 ]]; then
  echo "Error: ${KEY_FILE} はすでに存在します。作り直す場合は --force を付けて実行してください。" >&2
  exit 1
fi

umask 077
tmp_dir="$(mktemp -d)"
cleanup() {
  rm -rf -- "${tmp_dir}"
}
trap cleanup EXIT

tmp_key="${tmp_dir}/origin.key"
tmp_csr="${tmp_dir}/origin.csr"
tmp_cnf="${tmp_dir}/origin-csr.cnf"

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

if [[ "${key_type}" == "ecdsa" ]]; then
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:prime256v1 -out "${tmp_key}"
else
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out "${tmp_key}"
fi

openssl req -new -key "${tmp_key}" -sha256 -config "${tmp_cnf}" -out "${tmp_csr}"

install -d -m 0700 -o root -g root "${SSL_DIR}"
install -m 0600 -o root -g root "${tmp_key}" "${KEY_FILE}"

echo "秘密鍵を ${KEY_FILE} に保存しました（鍵の種類: ${key_type}、権限: 0600、所有者: root）。"
echo
echo "=== 以下の CSR を Cloudflare の Origin Server 証明書作成画面に貼り付けてください ==="
echo "ホスト名は satsukiohta.dev と *.satsukiohta.dev、有効期限は 730 日（2 年）を選びます。"
echo
cat "${tmp_csr}"
echo
echo "=== 受け取った証明書の配置と次の手順 ==="
echo "1. 以下の 2 つの命令はまとめて貼らず、1 行ずつ順に実行してください。"
echo "   まず次を実行し、受け取った証明書（PEM）を貼り付けて Enter を押し、Ctrl+D で入力を終えます："
echo "   sudo tee ${CRT_FILE} > /dev/null"
echo "   Ctrl+D で保存を終えてから、次の命令を実行して権限を変更します："
echo "   sudo chmod 0644 ${CRT_FILE}"
echo "2. 証明書を置いたあと、次を実行して Nginx の設定を適用します："
echo "   sudo ~/server/nginx/apply-nginx.sh --verify-client optional"
echo "   ※ optional は最初の 1 回だけです。すでに on で動いているとき（証明書の作り直し）は --verify-client on で動かします。"
