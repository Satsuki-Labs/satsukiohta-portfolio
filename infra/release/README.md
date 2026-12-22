# GitHub Pages へのリリース

`main` への push で次のいずれかが変わると、[release.yml](../../.github/workflows/release.yml) が動きます。

- `cmd/api/**`、`internal/**`、`go.mod`、`go.sum`
- `infra/release/*.sh`、`.github/workflows/release.yml`

## 処理の流れ

1. `test` が [go.yml](../../.github/workflows/go.yml) を呼び、Go とリリース用スクリプトをテストします。
2. `build` が最新の `main` を取得します。対象の commit より後に上記のパスを変更した commit があれば、古い実行を再実行してもビルドと公開をスキップします。変更が revert されていても同じです。
3. `build.sh` が Linux amd64 用の `bin/portfolio-api` と commit SHA を記した `VERSION` をアーカイブにまとめます。`make-site.sh` が公開用のディレクトリを作り、ワークフローがその中身を Pages 用の成果物としてアップロードします。
4. `deploy` が GitHub Pages のサイト全体を次の 2 ファイルで置き換えます。

- `portfolio-<SHA>.tar.gz` は最新のアーカイブです。
- `latest.json` は次の 5 項目を含む 1 行の JSON です。

| キー | 内容 |
|---|---|
| `release` | HEAD から最初の親だけをたどって数えた commit 数（HEAD を含みます） |
| `commit` | アーカイブ名に使った 40 桁の commit SHA |
| `sha256` | アーカイブの SHA-256（小文字の 16 進数 64 桁） |
| `size` | アーカイブのバイト数 |
| `migration` | `db/migrations/` の SQL ファイル名の先頭 4 桁を数値にした最大値 |

## GitHub の設定と再実行

Pages の公開元を GitHub Actions に設定し、Environment `github-pages` を使えるブランチを `main` に限定します。

再実行するときは **Re-run all jobs** を選びます。公開だけが失敗したときに失敗したジョブだけを再実行すると、`build` で後続の変更を確認できません。

## ローカルでのビルド

完全な履歴があり、未コミットの変更がないリポジトリのルートで実行します。Linux で Bash、Git、Go（`go.mod` のバージョン）、GNU tar、gzip、GNU coreutils、GNU findutils を使います。

```bash
out=$(mktemp -d)
archive=$(bash infra/release/build.sh "$out/dist")
bash infra/release/make-site.sh "$archive" "$out/site"
cat "$out/site/latest.json"
```

`publish.sh` と `select-old-versions.sh` は使っていません。R2 の配布用バケットと一緒に削除します。
