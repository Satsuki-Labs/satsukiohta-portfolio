#!/usr/bin/env bash
# 暗号化されたバックアップ 1 つを復号し、標準出力に書く。手元の PC（ローカルの VM を含む）で実行する。
# --recipient-out を指定すると、入力された秘密鍵から公開鍵を作り、復号に成功したときだけそのファイルに書く。
# 秘密鍵は画面に表示しない入力で受け取り、ファイル・引数・環境変数・出力に出さない。
set -euo pipefail
umask 077

usage() {
  printf 'Usage: %s [--recipient-out FILE] FILE.dump.age | ...\n' "$0" >&2
  exit 2
}

recipient_out=""
enc_file=""
while (( $# > 0 )); do
  case "$1" in
    --recipient-out)
      if [[ -n "${recipient_out}" ]] || (( $# < 2 )) || [[ -z "$2" ]]; then
        usage
      fi
      recipient_out="$2"
      shift 2
      ;;
    --)
      shift
      if (( $# != 1 )) || [[ -n "${enc_file}" ]] || [[ -z "$1" ]]; then
        usage
      fi
      enc_file="$1"
      shift
      ;;
    -*)
      usage
      ;;
    *)
      if [[ -n "${enc_file}" || -z "$1" ]]; then
        usage
      fi
      enc_file="$1"
      shift
      ;;
  esac
done

if [[ -z "${enc_file}" ]]; then
  usage
fi

if [[ -t 1 ]]; then
  echo "decrypt-backup: 標準出力がターミナルのため中止します。restore-db.sh にパイプで渡してください。" >&2
  exit 1
fi

if [[ ! -f "${enc_file}" || ! -r "${enc_file}" ]]; then
  echo "decrypt-backup: ファイルが見つからないか読み取れません: ${enc_file}" >&2
  exit 1
fi

if ! command -v age >/dev/null 2>&1; then
  echo "decrypt-backup: age コマンドが見つかりません。" >&2
  exit 1
fi

recipient_dir=""
if [[ -n "${recipient_out}" ]]; then
  if ! command -v age-keygen >/dev/null 2>&1; then
    echo "decrypt-backup: age-keygen コマンドが見つかりません。" >&2
    exit 1
  fi
  if [[ -L "${recipient_out}" || -d "${recipient_out}" ]]; then
    echo "decrypt-backup: 公開鍵の出力先が不正です: ${recipient_out}" >&2
    exit 1
  fi
  recipient_dir="$(dirname -- "${recipient_out}")"
  if [[ ! -d "${recipient_dir}" ]]; then
    echo "decrypt-backup: 公開鍵の出力先ディレクトリが見つかりません: ${recipient_dir}" >&2
    exit 1
  fi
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

tmp_recipient=""
cleanup() {
  if [[ -n "${tmp_recipient}" ]]; then
    rm -f -- "${tmp_recipient}"
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -n "${recipient_out}" ]]; then
  # 公開鍵を作れなければ、復号を始めずに失敗で終わる。
  if ! public_key="$(printf '%s\n' "${identity}" | age-keygen -y)"; then
    echo "decrypt-backup: 公開鍵を作成できませんでした。" >&2
    exit 1
  fi
  if [[ ! "${public_key}" =~ ^age1[023456789acdefghjklmnpqrstuvwxyz]{58}$ ]]; then
    echo "decrypt-backup: 作成した公開鍵の形式が不正です。" >&2
    exit 1
  fi
  if ! tmp_recipient="$(mktemp "${recipient_dir}/.recipient.tmp.XXXXXX")"; then
    echo "decrypt-backup: 公開鍵の一時ファイルを作成できませんでした。" >&2
    exit 1
  fi
  printf '%s\n' "${public_key}" > "${tmp_recipient}"
fi

# printf は bash の組み込みコマンドなので、秘密鍵はプロセスの引数に現れない。
printf '%s\n' "${identity}" | age -d -i - -- "${enc_file}"

if [[ -n "${tmp_recipient}" ]]; then
  mv -f -- "${tmp_recipient}" "${recipient_out}"
  tmp_recipient=""
fi
