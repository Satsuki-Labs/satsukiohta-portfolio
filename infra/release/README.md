# ビルド・署名・R2 への配布手順

`main` ブランチへのマージごとに、GitHub Actions（`.github/workflows/release.yml`）がテスト、ビルド、署名、Cloudflare R2 の配布用バケット `portfolio-dist` へのアップロードを行う仕組みと、準備・運用手順です。

## 何をするか

`main` にマージすると、`.github/workflows/release.yml` が次の順で処理を行います。

1. Go のテストとリリース用スクリプトのテストを実行します（`.github/workflows/go.yml` を呼び出します）。
2. Go の実行ファイル（`bin/api`）と `VERSION`（commit の SHA 40 文字と改行）を、再現可能な `.tar.gz` アーカイブにまとめます。
3. GitHub の artifact attestations（Sigstore の bundle）でアーカイブに署名します。
4. アーカイブと bundle を R2 の `portfolio-dist` バケットにアップロードし、読み戻してファイルの一致と署名を検証してから、`latest` を書き換えます。

R2 の `portfolio-dist` バケットに置くオブジェクトの名前は次のとおりです（`SHA` は 40 文字の小文字の 16 進数の commit SHA）。

| オブジェクト名 | 内容 |
|---|---|
| `versions/portfolio-${SHA}.tar.gz` | 配布用アーカイブ（`VERSION` と `bin/api`） |
| `versions/portfolio-${SHA}.sigstore.json` | アーカイブに対する Sigstore の bundle（JSON） |
| `latest` | 最新バージョンの commit SHA（40 文字と改行のみ） |

アップロード後に `versions/` の古いバージョンを片付けます。新しいほうから 5 バージョンと、`latest` が指すバージョンを残し、それ以外の古いバージョンを削除します。

## 準備（最初の 1 回と、鍵を作り直すとき）

1. Terraform でバケット `portfolio-dist` を作成します（[`../terraform/prod/README.md`](../terraform/prod/README.md) を参照してください）。
2. GitHub リポジトリの設定で Environment `release` を作成し、デプロイできるブランチを `main` だけに制限します。
3. Cloudflare の R2 の画面（R2 object storage → Account Details → API Tokens）で、次の設定の Account API token を作成します。
   - 名前：`github-release-portfolio-dist`（トークンの一覧で用途を見分けるため）
   - 権限：Object Read & Write
   - 対象のバケット：`portfolio-dist` のみ
   - 有効期限：付けない（期限切れで気づかないうちに配布が止まるのを防ぐため。漏れたおそれがあれば、作り直して古いトークンを削除します）
4. 表示された Access Key ID と Secret Access Key、およびアカウント ID（同じ R2 の画面の Account Details に表示されます）を、`gh secret set` で Environment `release` のシークレットに登録します。コマンド履歴に値を残さないよう `--body` は付けず、入力を求められたところに貼り付けます。

```bash
gh secret set R2_ACCOUNT_ID --env release --repo Satsuki-Labs/satsukiohta-portfolio
gh secret set R2_ACCESS_KEY_ID --env release --repo Satsuki-Labs/satsukiohta-portfolio
gh secret set R2_SECRET_ACCESS_KEY --env release --repo Satsuki-Labs/satsukiohta-portfolio
```

Access Key ID と Secret Access Key は、GitHub に入れたあとどこにも残しません（後から入力する場面がなく、紛失した場合は作り直すため）。Bitwarden には、値を入れずに、どこにあるかと作り直し方だけを記録します。

## 鍵を作り直すとき

新しい Account API token を作成して上の `gh secret set` で `R2_ACCESS_KEY_ID` と `R2_SECRET_ACCESS_KEY` を入れ直し、古いトークンを Cloudflare の画面で削除します。

## 手元で検証する方法

アーカイブと bundle のファイルを手元に持っているとき、次のコマンドで署名を検証できます。特定の commit に絞る場合は `--source-digest` を追加してください。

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

## 手元でビルドする方法

Linux 環境で次を実行すると、`dist/` にアーカイブを作成します（Windows の Git Bash では動作を確かめていません）。

```bash
bash infra/release/build.sh dist
```
