#!/usr/bin/env bash
# 暗号化されたバックアップ 1 つを復号し、標準出力に書く。手元の PC（ローカルの VM を含む）で実行する。
# 秘密鍵は画面に表示しない入力で受け取り、ファイル・引数・環境変数・出力に出さない。
set -euo pipefail
umask 077

if [[ $# -ne 1 ]]; then
  printf 'Usage: %s FILE.dump.age | ...\n' "$0" >&2
  exit 2
fi

if [[ -t 1 ]]; then
  echo "decrypt-backup: 標準出力がターミナルのため中止します。restore-db.sh にパイプで渡してください。" >&2
  exit 1
fi

enc_file="$1"
if [[ ! -f "${enc_file}" || ! -r "${enc_file}" ]]; then
  echo "decrypt-backup: ファイルが見つからないか読み取れません: ${enc_file}" >&2
  exit 1
fi

if ! command -v age >/dev/null 2>&1; then
  echo "decrypt-backup: age コマンドが見つかりません。" >&2
  exit 1
fi

printf '秘密鍵を貼り付けて Enter を押してください（画面には表示されません）: ' >&2
raw_key=""
IFS= read -rs raw_key || true
printf '\n' >&2

identity="${raw_key#"${raw_key%%[![:space:]]*}"}"
identity="${identity%"${identity##*[![:space:]]}"}"
unset raw_key

# X25519 の秘密鍵だけを受け付ける。
if [[ ! "${identity}" =~ ^AGE-SECRET-KEY-1[023456789ACDEFGHJKLMNPQRSTUVWXYZ]{58}$ ]]; then
  echo "decrypt-backup: 入力が X25519 の秘密鍵の形式ではありません。" >&2
  exit 1
fi

# printf は bash の組み込みコマンドなので、秘密鍵はプロセスの引数に現れない。
printf '%s\n' "${identity}" | age -d -i - -- "${enc_file}"
