#!/usr/bin/env bash
# 手元の PC（Windows の Git for Windows bash 等）で Cloudflare Authenticated Origin Pulls（mTLS）用の
# 独自 CA（RSA 4096、3650 日）とクライアント証明書（RSA 4096、730 日）を作成する。
# 出力先はリポジトリ外のディレクトリを引数で指定する（リポジトリ内の場合は何も作らず終了する）。
set -euo pipefail

usage() {
  printf 'Usage: %s [--force] "%s/portfolio-aop"\n' "$0" "\$HOME" >&2
}

force=0
out_arg=""
for arg in "$@"; do
  case "${arg}" in
    --force)
      force=1
      ;;
    --*)
      usage
      exit 2
      ;;
    *)
      if [[ -n "${out_arg}" ]]; then
        usage
        exit 2
      fi
      out_arg="${arg}"
      ;;
  esac
done

if [[ -z "${out_arg}" ]]; then
  usage
  exit 2
fi

if ! command -v openssl >/dev/null 2>&1; then
  echo "Error: Required command not found: openssl" >&2
  exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../../.." && pwd -P)"

# 存在しないディレクトリでも親をたどって物理パスを組み立てる。
resolve_abs_path() {
  local target="$1"
  local probe="${target//\\//}"
  local suffix=""
  local base=""
  local parent=""

  # 末尾の余分なスラッシュを除く（ルート "/" は除く）。
  while [[ "${probe}" != "/" && "${probe}" == */ ]]; do
    probe="${probe%/}"
  done

  while [[ ! -d "${probe}" ]]; do
    base="$(basename -- "${probe}")"
    parent="$(dirname -- "${probe}")"
    if [[ "${parent}" == "${probe}" ]]; then
      break
    fi
    if [[ -z "${suffix}" ]]; then
      suffix="${base}"
    else
      suffix="${base}/${suffix}"
    fi
    probe="${parent}"
  done

  local resolved_root=""
  if [[ -d "${probe}" ]]; then
    resolved_root="$(cd -- "${probe}" && pwd -P)"
  else
    resolved_root="${probe}"
  fi

  if [[ -n "${suffix}" ]]; then
    if [[ "${resolved_root}" == "/" ]]; then
      printf '/%s\n' "${suffix}"
    else
      printf '%s/%s\n' "${resolved_root}" "${suffix}"
    fi
  else
    printf '%s\n' "${resolved_root}"
  fi
}

out_dir="$(resolve_abs_path "${out_arg}")"

if [[ "${out_dir}" == "${REPO_ROOT}" || "${out_dir}" == "${REPO_ROOT}/"* ]]; then
  echo "Error: 出力先がリポジトリの内部です（${out_dir}）。リポジトリ外のフォルダを指定してください。" >&2
  exit 1
fi

CA_KEY="${out_dir}/aop-ca.key"
CA_CRT="${out_dir}/aop-ca.crt"
CLIENT_KEY="${out_dir}/aop-client.key"
CLIENT_CRT="${out_dir}/aop-client.crt"

if [[ "${force}" -eq 0 ]]; then
  for existing in "${CA_KEY}" "${CA_CRT}" "${CLIENT_KEY}" "${CLIENT_CRT}"; do
    if [[ -e "${existing}" ]]; then
      echo "Error: ${existing} はすでに存在します。作り直す場合は --force を付けて実行してください。" >&2
      exit 1
    fi
  done
fi

umask 077
tmp_dir="$(mktemp -d)"
cleanup() {
  rm -rf -- "${tmp_dir}"
}
trap cleanup EXIT

ca_cnf="${tmp_dir}/ca.cnf"
client_req_cnf="${tmp_dir}/client-req.cnf"
client_ext="${tmp_dir}/client-ext.cnf"
client_csr="${tmp_dir}/aop-client.csr"
ca_serial="${tmp_dir}/aop-ca.srl"

# 手元の openssl.cnf に頼らず、CA の拡張（basicConstraints=critical,CA:TRUE）を明示する。
cat > "${ca_cnf}" <<'EOF'
[req]
distinguished_name = req_dn
x509_extensions = v3_ca

[req_dn]

[v3_ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
EOF

cat > "${client_req_cnf}" <<'EOF'
[req]
distinguished_name = req_dn

[req_dn]
EOF

cat > "${client_ext}" <<'EOF'
basicConstraints = CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid,issuer
EOF

# 1. CA の秘密鍵（RSA 4096、パスフレーズなし）と自己署名証明書（3650 日）を作成する。
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out "${tmp_dir}/aop-ca.key"
MSYS2_ARG_CONV_EXCL='/CN=' openssl req -x509 -new \
  -key "${tmp_dir}/aop-ca.key" \
  -sha256 \
  -days 3650 \
  -config "${ca_cnf}" \
  -extensions v3_ca \
  -subj "/CN=satsukiohta.dev AOP CA" \
  -out "${tmp_dir}/aop-ca.crt"

# 2. Cloudflare に登録するクライアント秘密鍵（RSA 4096、パスフレーズなし）と CSR を作成する。
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out "${tmp_dir}/aop-client.key"
MSYS2_ARG_CONV_EXCL='/CN=' openssl req -new \
  -key "${tmp_dir}/aop-client.key" \
  -sha256 \
  -config "${client_req_cnf}" \
  -subj "/CN=satsukiohta.dev AOP Client" \
  -out "${client_csr}"

# 3. 独自 CA でクライアント証明書に署名する（730 日、SHA-256、basicConstraints=CA:FALSE）。
openssl x509 -req \
  -in "${client_csr}" \
  -CA "${tmp_dir}/aop-ca.crt" \
  -CAkey "${tmp_dir}/aop-ca.key" \
  -CAcreateserial \
  -CAserial "${ca_serial}" \
  -days 730 \
  -sha256 \
  -extfile "${client_ext}" \
  -out "${tmp_dir}/aop-client.crt"

mkdir -p -- "${out_dir}"
chmod 0700 "${out_dir}"
cp -- "${tmp_dir}/aop-ca.key" "${CA_KEY}"
cp -- "${tmp_dir}/aop-ca.crt" "${CA_CRT}"
cp -- "${tmp_dir}/aop-client.key" "${CLIENT_KEY}"
cp -- "${tmp_dir}/aop-client.crt" "${CLIENT_CRT}"
chmod 0600 "${CA_KEY}" "${CLIENT_KEY}"
chmod 0644 "${CA_CRT}" "${CLIENT_CRT}"

echo "mTLS（Authenticated Origin Pulls）用の証明書と鍵を作成しました。"
echo "出力先: ${out_dir}"
echo
echo "=== 次の順番で作業を進めてください ==="
echo "1. Cloudflare の管理画面（SSL/TLS → Origin Server → Authenticated Origin Pulls）の"
echo "   ゾーン単位（Zone-level）の欄に上げるファイル（有効にするのは手順 6 の Terraform で行います）："
echo "   - 証明書（Certificate）: ${CLIENT_CRT}"
echo "   - 秘密鍵（Private Key）: ${CLIENT_KEY}"
echo
echo "2. Bitwarden に保管するファイル（将来のクライアント証明書更新に必要）："
echo "   - CA の秘密鍵: ${CA_KEY}"
echo "   - CA の証明書: ${CA_CRT}"
echo
echo "3. 本番 VM（portfolio-web）の ~/ に写すファイル（どちらも公開の部分）："
echo "   - ${CA_CRT}"
echo "   - ${CLIENT_CRT}"
echo
echo "4. 上記 1〜2 が済んだあと、手元の PC から削除するファイル（秘密鍵）："
echo "   - ${CA_KEY}"
echo "   - ${CLIENT_KEY}"
