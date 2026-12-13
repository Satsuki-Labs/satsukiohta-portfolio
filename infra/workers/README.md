# Cloudflare Workers

本番の VM（`portfolio-web`）から利用する Cloudflare Workers のコードを置きます。IP アドレス、アカウント ID、ゾーン ID、workers.dev のサブドメイン名、秘密の値はここに書きません。

## `slack-relay`（`portfolio-slack-relay`）

### 役目

本番の VM は外部の IPv6 アドレスのみで外へ接続し、Slack の Incoming Webhook は IPv4 でしか到達できません。`slack-relay/worker.js` は本番 VM からの通知 POST を受け取り、認証と形式を検証したうえで Slack の Incoming Webhook に中継します（1 ファイルの ES Modules で、npm や外部ライブラリは使いません）。

### 受け付ける形と応答の一覧

- **パス**：`/notify` のみ
- **メソッド**：`POST` のみ
- **ヘッダー**：
  - `Authorization: Bearer ...`（secret の `RELAY_KEY` と一致すること。定数時間で比較します）
  - `Content-Type: application/json`
  - `User-Agent` に中身のわかる名前を付けること（workers.dev の既定の防御で弾かれないため）
- **本文**：16384 バイト以内の UTF-8 JSON オブジェクトで、`text` フィールドのみを持つこと。`text` は空（空白・改行のみを含む）不可、4000 文字以内。

| HTTP ステータス | 意味 |
|---|---|
| `204` | Slack への転送に成功（本文なし） |
| `400` | 本文が JSON でない、`text` がない・文字列でない・空・4000 文字超、`text` 以外の欄がある |
| `401` | `Authorization` ヘッダーがない、または `RELAY_KEY` と一致しない |
| `404` | パスが `/notify` ではない |
| `405` | メソッドが `POST` ではない |
| `413` | `Content-Length` または実本文が 16384 バイトを超えている |
| `500` | Worker の secret が未設定、鍵が 32 文字未満、または Webhook の URL が Slack のものではない |
| `502` | Slack からの応答が 200 以外、または通信エラー・タイムアウト（8 秒） |

エラー応答は短い JSON（`{"error":"..."}`）のみを返し、秘密の値や Slack の応答本文は含めません。

### secret（2 つ）

Cloudflare の管理画面（Workers & Pages → `portfolio-slack-relay` → Settings → Variables and Secrets）で手動登録します。Terraform の state に残さないため、Terraform ファイルには書きません。

| 名前 | 内容 |
|---|---|
| `SLACK_WEBHOOK_URL` | Slack の Incoming Webhook URL（`https://hooks.slack.com/` で始まること） |
| `RELAY_KEY` | 本番 VM が `Authorization: Bearer` で送る長い乱数の鍵（32 文字以上） |

### デプロイ方法とトークン権限

- **Terraform ファイル**：[`infra/terraform/prod/workers.tf`](../terraform/prod/workers.tf)
  - `keep_bindings = ["secret_text"]` により、再デプロイ時も画面で登録した secret を残します。
  - `observability = { enabled = false }` により、リクエストのヘッダーや URL を Cloudflare のログに残しません。
- **Cloudflare API トークンに必要な権限**：Account の **Workers Scripts** を **Edit** にします。

### テストの動かし方

Node.js の標準テストランナー（`node:test`）だけで動きます。

```bash
node --test infra/workers/slack-relay/worker.test.mjs
```
