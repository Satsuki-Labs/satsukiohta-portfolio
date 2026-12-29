#!/usr/bin/env bash
# 本番 VM（portfolio-web）の再構築に使うファイルを 1 つの tar にまとめる。
# 手元の PC の Git Bash で実行する。リポジトリの中にはファイルを作らない。
# 使い方: bash infra/server/rebuild/make-bundle.sh <出力する tar のパス>
set -euo pipefail

if [[ $# -ne 1 || -z "$1" ]]; then
  printf 'Usage: %s <output.tar>\n' "$0" >&2
  exit 2
fi

out_arg="$1"
if [[ -d "${out_arg}" || -L "${out_arg}" ]]; then
  echo "Error: 出力先がディレクトリまたはシンボリックリンクです: ${out_arg}" >&2
  exit 1
fi

out_parent="$(dirname -- "${out_arg}")"
out_base="$(basename -- "${out_arg}")"
if [[ -z "${out_base}" || "${out_base}" == "." || "${out_base}" == ".." ]]; then
  echo "Error: 出力先のファイル名が不正です: ${out_arg}" >&2
  exit 1
fi
if ! out_dir="$(cd -- "${out_parent}" 2>/dev/null && pwd)"; then
  echo "Error: 出力先のディレクトリが見つかりません: ${out_parent}" >&2
  exit 1
fi
out_path="${out_dir}/${out_base}"

for cmd in git curl go tar mktemp mv rm chmod; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "Error: Required command not found: ${cmd}" >&2
    exit 1
  fi
done

native_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -m "$1"
  else
    printf '%s\n' "$1"
  fi
}

LATEST_JSON_URL="https://satsuki-labs.github.io/satsukiohta-portfolio/latest.json"
CF_IPV6_URL="https://www.cloudflare.com/ips-v6"

repo_root="$(git rev-parse --show-toplevel)"
cd -- "${repo_root}"

# 追跡しているファイルに変更があれば、作らずに終わる。
tracked_status="$(git --no-optional-locks status --porcelain --untracked-files=no)"
if [[ -n "${tracked_status}" ]]; then
  echo "Error: 追跡しているファイルに未コミットの変更があるため、バンドルを作成せずに終了します。" >&2
  echo "${tracked_status}" >&2
  exit 1
fi

head_commit="$(git rev-parse HEAD)"
if [[ ! "${head_commit}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Error: HEAD の commit を取得できませんでした。" >&2
  exit 1
fi

work_dir=""
tmp_out=""
cleanup() {
  if [[ -n "${tmp_out}" && -e "${tmp_out}" ]]; then
    rm -f -- "${tmp_out}" || true
  fi
  if [[ -n "${work_dir}" && -d "${work_dir}" ]]; then
    rm -rf -- "${work_dir}" || true
  fi
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/portfolio-rebuild-bundle.XXXXXXXXXX")"
stage_dir="${work_dir}/stage"
mkdir -p -- "${stage_dir}"

# JSON の解析と IPv6 の範囲の検証を、Go 標準ライブラリで行う。
cat > "${work_dir}/helper.go" <<'GO'
package main

import (
	"encoding/json"
	"fmt"
	"net/netip"
	"os"
	"regexp"
	"strings"
)

type latestManifest struct {
	Release int64  `json:"release"`
	Commit  string `json:"commit"`
}

func parseLatest(path string) error {
	raw, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	var m latestManifest
	if err := json.Unmarshal(raw, &m); err != nil {
		return fmt.Errorf("JSON の解析に失敗しました: %w", err)
	}
	if m.Release < 1 {
		return fmt.Errorf("release の値が不正です: %d", m.Release)
	}
	if !regexp.MustCompile(`^[0-9a-f]{40}$`).MatchString(m.Commit) {
		return fmt.Errorf("commit が 40 桁の 16 進数ではありません: %q", m.Commit)
	}
	fmt.Printf("%d %s\n", m.Release, m.Commit)
	return nil
}

func validateIPv6(inPath, outPath string) error {
	raw, err := os.ReadFile(inPath)
	if err != nil {
		return err
	}
	text := strings.ReplaceAll(string(raw), "\r\n", "\n")
	text = strings.ReplaceAll(text, "\r", "\n")
	lines := strings.Split(text, "\n")
	var valid []string
	for i, line := range lines {
		if line == "" {
			if i == len(lines)-1 {
				continue
			}
			return fmt.Errorf("空行が含まれています（%d 行目）", i+1)
		}
		if strings.TrimSpace(line) != line {
			return fmt.Errorf("前後に空白があります（%d 行目）", i+1)
		}
		p, err := netip.ParsePrefix(line)
		if err != nil || !p.IsValid() || !p.Addr().Is6() || p.Addr().Is4In6() || p.Addr().Zone() != "" || p.Masked() != p {
			return fmt.Errorf("IPv6 の範囲の形式ではない行があります（%d 行目）: %q", i+1, line)
		}
		valid = append(valid, line)
	}
	if len(valid) == 0 {
		return fmt.Errorf("IPv6 の範囲が 1 件もありません")
	}
	out := strings.Join(valid, "\n") + "\n"
	return os.WriteFile(outPath, []byte(out), 0o644)
}

func main() {
	if len(os.Args) < 3 {
		fmt.Fprintln(os.Stderr, "invalid helper args")
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "latest":
		err = parseLatest(os.Args[2])
	case "ipv6":
		if len(os.Args) != 4 {
			fmt.Fprintln(os.Stderr, "invalid ipv6 args")
			os.Exit(2)
		}
		err = validateIPv6(os.Args[2], os.Args[3])
	default:
		err = fmt.Errorf("unknown command: %s", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
GO

# 1. 公開中のリリースの commit を取得して確認する。
echo "公開中のリリース情報を取得しています: ${LATEST_JSON_URL}"
curl -q -fsS --proto =https --connect-timeout 10 --max-time 30 -o "${work_dir}/latest.json" "${LATEST_JSON_URL}"

latest_out=""
if ! latest_out="$(go run "$(native_path "${work_dir}/helper.go")" latest "$(native_path "${work_dir}/latest.json")")"; then
  echo "Error: latest.json から公開中のリリースの番号と commit を読み取れませんでした。" >&2
  echo "git fetch と、main の最新への切り替えを確認したうえで、latest.json の内容を確認してください。" >&2
  exit 1
fi
read -r release_num release_commit <<< "${latest_out}"

if [[ ! "${release_commit}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Error: 公開中のリリースの commit が 40 桁の 16 進数ではありません: ${release_commit}" >&2
  echo "git fetch を行い、main の最新に切り替えてから再実行してください。" >&2
  exit 1
fi
if ! git cat-file -e "${release_commit}^{commit}" 2>/dev/null; then
  echo "Error: 公開中のリリースの commit (${release_commit}) が手元のリポジトリに見つかりません。" >&2
  echo "git fetch を実行し、main の最新に切り替えてから再実行してください。" >&2
  exit 1
fi
if ! git merge-base --is-ancestor "${release_commit}" HEAD; then
  echo "Error: 公開中のリリースの commit (${release_commit}) が HEAD (${head_commit}) の祖先ではありません。" >&2
  echo "git fetch を実行し、main の最新に切り替えてから再実行してください。" >&2
  exit 1
fi

# 2. Cloudflare の IPv6 一覧を公式サイトから取得して検証する。
echo "Cloudflare の IPv6 一覧を取得しています: ${CF_IPV6_URL}"
curl -q -fsS --proto =https --connect-timeout 10 --max-time 30 -o "${work_dir}/cloudflare-ips-v6.raw" "${CF_IPV6_URL}"

if ! go run "$(native_path "${work_dir}/helper.go")" ipv6 \
  "$(native_path "${work_dir}/cloudflare-ips-v6.raw")" \
  "$(native_path "${work_dir}/cloudflare-ips-v6.txt")"; then
  echo "Error: Cloudflare の IPv6 一覧の検証に失敗しました。" >&2
  exit 1
fi

# 3. HEAD の infra/server/ と db/ を取り出し、db/migrations/ だけ公開中のリリースに置き換える。
mkdir -p -- "${work_dir}/head-server" "${work_dir}/head-db"
git archive HEAD infra/server | tar -x -C "${work_dir}/head-server"
mv -- "${work_dir}/head-server/infra/server" "${stage_dir}/server"

mkdir -p -- "${stage_dir}/server/rebuild"
cp -- "${work_dir}/cloudflare-ips-v6.txt" "${stage_dir}/server/rebuild/cloudflare-ips-v6.txt"
chmod 0644 -- "${stage_dir}/server/rebuild/cloudflare-ips-v6.txt"

git archive HEAD db | tar -x -C "${work_dir}/head-db"
mv -- "${work_dir}/head-db/db" "${stage_dir}/db"
rm -rf -- "${stage_dir}/db/migrations"

if ! git archive "${release_commit}" db/migrations | tar -x -C "${stage_dir}"; then
  echo "Error: 公開中のリリース (${release_commit}) から db/migrations/ を取り出せませんでした。" >&2
  exit 1
fi

shopt -s nullglob
mig_files=("${stage_dir}/db/migrations/"*.sql)
shopt -u nullglob
if (( ${#mig_files[@]} == 0 )); then
  echo "Error: 公開中のリリース (${release_commit}) の db/migrations/ に SQL ファイルがありません。" >&2
  exit 1
fi

max_mig_num=0
for mig_file in "${mig_files[@]}"; do
  base="$(basename -- "${mig_file}")"
  if [[ "${base}" =~ ^([0-9]{4})_ ]]; then
    num=$((10#${BASH_REMATCH[1]}))
    if (( num > max_mig_num )); then
      max_mig_num="${num}"
    fi
  fi
done
if (( max_mig_num == 0 )); then
  echo "Error: マイグレーションの最大番号を特定できませんでした。" >&2
  exit 1
fi
max_mig_str="$(printf '%04d' "${max_mig_num}")"

# 4. cmd/deploy を Linux amd64 向けにビルドして配置する（オプションは infra/server/deploy/README.md に合わせる）。
echo "cmd/deploy をビルドしています..."
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build \
  -trimpath \
  -ldflags='-s -w' \
  -o "$(native_path "${stage_dir}/server/deploy/portfolio-deploy")" \
  ./cmd/deploy
chmod 0755 -- "${stage_dir}/server/deploy/portfolio-deploy"

# 5. 一時ファイルに tar を作成し、成功したときだけ出力先に配置する。
tmp_out="$(mktemp "${out_dir}/.bundle.tmp.XXXXXX")"
tar -C "${stage_dir}" -cf - server db > "${tmp_out}"
mv -f -- "${tmp_out}" "${out_path}"
tmp_out=""

echo
echo "=== バンドルを作成しました ==="
printf '出力先:                 %s\n' "${out_arg}"
printf 'infra/server/ の commit: %s\n' "${head_commit}"
printf '公開中のリリース:        #%s (%s)\n' "${release_num}" "${release_commit}"
printf 'マイグレーション最大番号: %s\n' "${max_mig_str}"
echo
echo "=== VM へ送って展開するコマンド ==="
printf '/c/Windows/System32/OpenSSH/ssh.exe <ユーザー名>@portfolio-web '\''tar x --recursive-unlink --no-same-owner -C ~'\'' < %q\n' "${out_arg}"
