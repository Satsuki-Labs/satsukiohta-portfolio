# GitHub Pages へのリリース

`main` への push で次のいずれかが変わると、[release.yml](../../.github/workflows/release.yml) が動きます。

- `cmd/api/**`、`cmd/daily/**`、`cmd/metrics/**`、`internal/**`、`go.mod`、`go.sum`
- `web/**`
- `db/migrations/**`
- `infra/release/*.sh`、`.github/workflows/release.yml`

`main` を選んで手動で実行することもできます（[公開の承認と再実行](#公開の承認と再実行)）。

## 処理の流れ

1. `test` が [go.yml](../../.github/workflows/go.yml) を呼び、Go とリリース用スクリプトをテストします。
2. `build` が最新の `main` を取得します。対象の commit より後に上記のパスを変更した commit があれば、古い実行を再実行してもビルドと公開をスキップします。変更が revert されていても同じです。
3. `build` が公開中のリリースとの差分を確認できる URL と、`migration-summary.sh` によるマイグレーションの要約（適用される SQL の全文や、既存ファイル・ロール/認証設定の変更に対する警告）をジョブサマリーに出力します。公開中の commit を取得できなくても、ビルドは続けます。
4. `build.sh` が Linux amd64 用の `bin/portfolio-api`、`bin/portfolio-daily`、`bin/portfolio-metrics`、`db/migrations/*.sql`（`roles.sql` と `migrate.sh` は含めない）、`web/` を Astro でビルドした `site/`、commit SHA を記した `VERSION` をアーカイブにまとめます。全ページの `<meta name="commit">` にも同じ SHA が入ります。`make-site.sh` が公開用のディレクトリを作り、ワークフローがその中身を Pages 用の成果物としてアップロードします。保存期間は 30 日です。あわせて、`build` ジョブはアーカイブの SHA-256 を名前に含めた成果物（`release-sha256-<sha256>-attempt-<run_attempt>`、中身は `latest.json`、保存期間は 90 日）もアップロードします。この成果物は、本番 VM に適用されたリリースが GitHub Actions で承認されたものかを `ops-watch` が照合するために使います。
5. `main` 以外のブランチで実行した場合、`deploy` はスキップされ、公開されません。`main` の場合は公開の承認を待ちます。承認後、`deploy` が最新の `main` を取得し、手順 2 と同じ確認をします。後続の commit が上記のパスを変更していれば、公開せずにジョブが失敗します。
6. 確認が通ると、`deploy` が GitHub Pages のサイト全体を次の 2 ファイルで置き換えます。

- `portfolio-<SHA>.tar.gz` は最新のアーカイブです。
- `latest.json` は次の 5 項目を含む 1 行の JSON です。

| キー | 内容 |
|---|---|
| `release` | HEAD から最初の親だけをたどって数えた commit 数（HEAD を含みます） |
| `commit` | アーカイブ名に使った 40 桁の commit SHA |
| `sha256` | アーカイブの SHA-256（小文字の 16 進数 64 桁） |
| `size` | アーカイブのバイト数 |
| `migration` | `db/migrations/` の SQL ファイル名の先頭 4 桁を数値にした最大値 |

## GitHub の設定

Pages の公開元を GitHub Actions に設定し、Environment `github-pages` を使えるブランチを `main` に限定します。**Required reviewers** に公開を承認するユーザーを登録します。マージと承認を同じアカウントで行うため、**Prevent self-review** は有効にしません。管理者が承認をスキップできないように、**Allow administrators to bypass configured protection rules** を無効にします。

## 公開の承認と再実行

Actions の実行ページで、`build` のジョブサマリーにあるリンクとマイグレーションの要約を確認します。公開中の `latest.json` に記載された commit から今回の commit までの差分と、適用される SQL の全文（承認すると本番環境の DB に自動で適用されます）を確認します。公開中の番号以下のファイルに変更がある警告や、ロール・認証の設定（`db/roles.sql`、`infra/server/postgres/`）に変更がある警告が出ている場合は、承認の前に内容を確認し、ロールや認証の設定が必要なときは先に VM で適用します。確認が終わったら、**Review deployments** で `github-pages` を承認します。リンクがない場合は、[公開中の `latest.json`](https://satsuki-labs.github.io/satsukiohta-portfolio/latest.json) の `commit` を調べ、`https://github.com/Satsuki-Labs/satsukiohta-portfolio/compare/<公開中の commit>...<今回の commit>` を開きます。差分に変更が表示されない場合、今回の commit は公開中のリリースと同じか、それより古いため、承認しません。30 日以内に承認しないとジョブは失敗します。

拒否しても変更は `main` に残り、次のリリースに含まれます。公開したくない変更は revert してから、次のリリースを承認します。期限切れや拒否の後は、**Run workflow** で `main` を選び、最新の commit から実行し直します。この場合も承認が必要です。

手順 2 と 5 の確認では、上記のパスを変更していない commit は検出されません。そのため、そのような commit を手動で公開した後に、それより前のリリースの実行を承認すると、`latest.json` の `release` と `migration` が前の値に戻ります。ビルドするソースは同じなので、API と使用率の取得の動作は変わりません。新しい番号を適用した VM が、前の番号に戻ることもありません。

同じ実行をやり直すときは **Re-run all jobs** を選びます。失敗したジョブだけを再実行すると、`build` の確認が省略されます。`main` に上記のパスを変更した新しい commit がある場合、古い実行は公開前に失敗しますが、新しいリリースの承認待ちが取り消されることがあります。取り消された場合は、新しいリリースの実行で **Re-run all jobs** を選びます。

## ローカルでのビルド

完全な履歴があり、未コミットの変更がないリポジトリのルートで実行します。Linux で Bash、Git、Go（`go.mod` のバージョン）、Node.js（`web/.node-version` のバージョン）、GNU tar、gzip、GNU coreutils、GNU findutils を使います。

```bash
out=$(mktemp -d)
archive=$(bash infra/release/build.sh "$out/dist")
bash infra/release/make-site.sh "$archive" "$out/site"
cat "$out/site/latest.json"
```

`build.sh` は `web/` で `npm ci --ignore-scripts` を実行するため、`web/node_modules/` は作り直されます。標準出力はアーカイブのパスだけで、ログは標準エラー出力に出ます。
