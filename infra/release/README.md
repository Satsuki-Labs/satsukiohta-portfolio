# ビルド・署名・R2 への配布手順

`main` ブランチへのマージごとに、GitHub Actions（`.github/workflows/release.yml`）がテスト、ビルド、署名、Cloudflare R2 の配布用バケット `portfolio-dist` へのアップロードを行う仕組みと、準備・運用手順です。

## 処理の流れ

`main` にマージすると、`.github/workflows/release.yml` が次の順で処理を行います。

1. Go のテストとリリース用スクリプトのテストを実行します（`.github/workflows/go.yml` を呼び出します）。
2. Go の実行ファイル（`bin/api`）と `VERSION`（40 文字の commit SHA と末尾の改行）を、再現可能な `.tar.gz` アーカイブにまとめます。
3. GitHub の artifact attestations（Sigstore bundle）でアーカイブに署名します。
4. アーカイブと bundle を R2 の `portfolio-dist` バケットにアップロードし、再ダウンロードしてファイルの一致と署名を検証してから、`latest` を更新します。

R2 の `portfolio-dist` バケットに置くオブジェクトの名前は次のとおりです（`SHA` は 40 文字の commit SHA（小文字の 16 進数））。

| オブジェクト名 | 内容 |
|---|---|
| `versions/portfolio-${SHA}.tar.gz` | 配布用アーカイブ（`VERSION` と `bin/api`） |
| `versions/portfolio-${SHA}.sigstore.json` | アーカイブに対する Sigstore の bundle（JSON） |
| `latest` | 最新バージョンの commit SHA（40 文字と改行のみ） |

アップロード後に `versions/` の古いバージョンを削除します。新しいほうから 5 バージョンと `latest` が指すバージョンを残し、それ以外を削除します。

## 準備（初回）

1. Terraform でバケット `portfolio-dist` を作成します（[`../terraform/prod/README.md`](../terraform/prod/README.md) を参照してください）。
2. GitHub リポジトリの設定で Environment `release` を作成し、デプロイできるブランチを `main` だけに制限します。
3. Cloudflare ダッシュボードの R2 画面（R2 object storage → Account Details → API Tokens）で、次の設定の Account API token を作成します。
   - 名前：`github-release-portfolio-dist`
   - 権限：Object Read & Write
   - 対象のバケット：`portfolio-dist` のみ
   - 有効期限：付けない（期限切れによる意図しない停止を防ぐため。漏洩のおそれがある場合は再発行し、古いトークンを削除します）
4. 表示された Access Key ID・Secret Access Key とアカウント ID（R2 の Account Details に表示）を、`gh secret set` で Environment `release` のシークレットに登録します。コマンド履歴に残さないよう `--body` は付けず、対話プロンプトで入力します。

```bash
gh secret set R2_ACCOUNT_ID --env release --repo Satsuki-Labs/satsukiohta-portfolio
gh secret set R2_ACCESS_KEY_ID --env release --repo Satsuki-Labs/satsukiohta-portfolio
gh secret set R2_SECRET_ACCESS_KEY --env release --repo Satsuki-Labs/satsukiohta-portfolio
```

Access Key ID と Secret Access Key は、GitHub に登録したあとはどこにも保存しません（紛失した場合は再発行します）。Bitwarden には値を保存せず、設定場所と再発行手順だけを記録します。

## API トークンを再発行するとき

「準備（初回）」と同じ権限とバケットの設定で新しい Account API token を作成し、上の `gh secret set` で `R2_ACCESS_KEY_ID` と `R2_SECRET_ACCESS_KEY` を更新してから、古いトークンを Cloudflare ダッシュボードで削除します。

## ローカルで検証する方法

ダウンロードしたアーカイブと bundle に対して、次のコマンドで署名を検証できます。特定の commit に絞る場合は `--source-digest` を追加してください。

```bash
ARCHIVE=portfolio-0123456789abcdef0123456789abcdef01234567.tar.gz
BUNDLE=portfolio-0123456789abcdef0123456789abcdef01234567.sigstore.json
gh attestation verify "$ARCHIVE" \
  --bundle "$BUNDLE" \
  --repo Satsuki-Labs/satsukiohta-portfolio \
  --signer-workflow Satsuki-Labs/satsukiohta-portfolio/.github/workflows/release.yml \
  --source-ref refs/heads/main \
  --deny-self-hosted-runners
```

## ローカルでビルドする方法

Linux 環境で次を実行すると、`dist/` にアーカイブを作成します（Windows の Git Bash では動作未確認）。

```bash
bash infra/release/build.sh dist
```
