# Cloudflare Workers

本番の VM（`portfolio-web`）から利用する Cloudflare Workers のコードを管理するディレクトリです。IP アドレス、アカウント ID、ゾーン ID、workers.dev のサブドメイン名、秘密の値はここに書きません。

## `slack-relay`（`portfolio-slack-relay`）

### 概要

本番の VM は外部への通信を IPv6 のみで行いますが、Slack の Incoming Webhook は IPv4 でしか到達できません。`slack-relay/worker.js` は本番 VM からの通知 POST を受け取り、認証と形式を検証したうえで Slack の Incoming Webhook に中継します（1 ファイルの ES Modules で、npm や外部ライブラリは使いません）。

### リクエスト仕様とレスポンス一覧

- **パス**：`/notify` のみ
- **メソッド**：`POST` のみ
- **必須ヘッダー**：
  - `Authorization: Bearer ...`（Secret の `RELAY_KEY` と一致すること。定数時間で比較します）
  - `User-Agent` にクライアントを識別できる値を指定すること（`workers.dev` の標準防御でブロックされないため）
- **推奨ヘッダー**：
  - `Content-Type: application/json`（Worker 側では検証していませんが、JSON リクエストとして付与します）
- **リクエストボディ**：16384 バイト以内の UTF-8 JSON オブジェクトで、`text` フィールドのみを持つこと。`text` は空文字列および空白・改行のみは不可、4000 文字以内。

| HTTP ステータス | 意味 |
|---|---|
| `204` | Slack への転送に成功（レスポンスボディなし） |
| `400` | リクエストボディが有効な UTF-8 の JSON オブジェクトでない、`text` フィールドがない・文字列でない・空・4000 文字超、または `text` 以外のフィールドが含まれている |
| `401` | `Authorization` ヘッダーがない、または `RELAY_KEY` と一致しない |
| `404` | パスが `/notify` ではない |
| `405` | メソッドが `POST` ではない |
| `413` | `Content-Length` または実ボディサイズが 16384 バイトを超えている |
| `500` | Worker の secret が未設定、認証キーが 32 文字未満、または Webhook の URL が Slack のものではない |
| `502` | Slack からの応答が 200 以外、または通信エラー・タイムアウト（8 秒） |

エラー応答は短い JSON（`{"error":"..."}`）のみを返し、秘密の値や Slack の応答本文は含めません。

### Secrets

Terraform の state に残さないため、Worker の secret として `SLACK_WEBHOOK_URL` と `RELAY_KEY` を手動で登録し、デプロイします（Cloudflare 管理画面の `portfolio-slack-relay` で、Settings の「Variables and Secrets」から種類を **Secret**、環境を **Production** にして追加する。2026-12 時点）。

| 名前 | 内容 |
|---|---|
| `SLACK_WEBHOOK_URL` | Slack の Incoming Webhook URL（`https://hooks.slack.com/` で始まること） |
| `RELAY_KEY` | 本番 VM が `Authorization: Bearer` で送る認証キー（32 文字以上のランダムな文字列、英数字と `-`・`_` のみ。`put-credential.sh` が検査する） |

- **Worker の URL**：Worker の「Domains」（2026-12 時点）に表示される Production のホスト名の先頭に `https://`、末尾に `/notify` を付けたもの（`https://portfolio-slack-relay.<サブドメイン>.workers.dev/notify`）です。
- **設定と形式の確認**：認証キーを付けずに POST すると、secret が 2 つとも設定されていて形式のチェック（`SLACK_WEBHOOK_URL` が `https://hooks.slack.com/` で始まる、`RELAY_KEY` が 32 文字以上）を通っていれば `401`、未設定または形式が不正なら `500` が返ります（Slack には届きません。Webhook URL が実際に有効か、認証キーが VM と一致するかは、[`infra/server/notify/README.md`](../server/notify/README.md) の手順 6 の通知テストで確認します）。Windows の PowerShell 用のコマンドです（bash では `curl` と `-o /dev/null` を使います）。

```powershell
curl.exe -s -o NUL -w '%{http_code}\n' -X POST -A portfolio-check 'https://portfolio-slack-relay.<サブドメイン>.workers.dev/notify'
```

### デプロイ構成とトークン権限

- **Terraform ファイル**：[`infra/terraform/prod/workers.tf`](../terraform/prod/workers.tf)
  - `keep_bindings = ["secret_text"]` により、再デプロイ時も管理画面で登録した secret を残します（2026-12-15 に Cloudflare プロバイダー 5.29.0 で再デプロイ後も secret が残ることを確認済み）。
  - `observability = { enabled = false }` により、リクエストのヘッダーや URL を Cloudflare のログに残しません。
- **Cloudflare API トークンに必要な権限**：Account のポリシーとして **Workers Scripts** を **Edit** にします（Zone の権限とは別のポリシーとして追加します。詳細は [`infra/terraform/prod/README.md`](../terraform/prod/README.md) を参照してください）。

### 再デプロイ時に secret が維持されることの確認

Cloudflare プロバイダーのバージョンアップ等で再確認する場合は、次の順に行います。`terraform` は `infra/terraform/prod/` で、[`infra/terraform/prod/README.md`](../terraform/prod/README.md) の手順に従って実行します。`git` はリポジトリのルートで実行します。

1. `infra/workers/slack-relay/worker.js` のコメントを 1 文字変更します。`terraform plan` で `cloudflare_workers_script.slack_relay` がインプレース更新（`~`）であることを確認してから、`terraform apply` を実行します。
   - 再作成（`-/+`）の場合：Worker ごと削除されて secret が消えるため、`apply` せずに `git restore infra/workers/slack-relay/worker.js` で変更を戻します。
2. 上の「設定と形式の確認」のコマンドで `401` が返ることを確認します。
   - `500` の場合：secret が消えているか形式が不正です。管理画面で確認して再登録し、`keep_bindings` の挙動を確認するまで、以降の `terraform apply` を止めます。
3. `401` を確認できたら、`git restore infra/workers/slack-relay/worker.js` で変更を戻し、`git diff -- infra/workers/slack-relay/worker.js` に差分がないことを確認します。手順 1 と同じく `terraform plan` でインプレース更新であることを確認してから、`terraform apply` を実行します。
4. `terraform plan` で `cloudflare_workers_script.slack_relay` に差分が出ないことと、「設定と形式の確認」のコマンドで `401` が返ることを確認します。
   - `content_sha256` に差分が出る場合：変更したコードが本番に残っています（`plan` は Cloudflare 上のコードを手元のファイルと比較します）。手順 3 の `plan` と `apply` をやり直します。
   - ほかの属性に差分が出る場合：`apply` せずに内容を確認します。

### テストの実行方法

Node.js の標準テストランナー（`node:test`）だけで動きます。

```bash
node --test infra/workers/slack-relay/worker.test.mjs
```
