# 本番 VM（portfolio-web）の通知土台手順

本番の VM（`portfolio-web`）の毎朝の定期確認（07:20 の状態確認、07:25 の証明書期限確認）の結果を Slack に通知し、処理が止まったことを Healthchecks.io の合図の途切れで検知するためのスクリプトと systemd 設定です。IP アドレス、ユーザー名、ID、workers.dev のサブドメイン名、秘密の値はこのファイルに書きません。

- **Slack 通知**：本番 VM は IPv6 のみのため、自分の Cloudflare Worker（`portfolio-slack-relay`）に送り、Worker が Slack の Incoming Webhook に中継します。送り方を知っているのは `portfolio-notify.sh` だけです。
- **死活監視（Healthchecks.io）**：Slack に送るものがない回、または Slack への送信に成功した回だけ合図（GET）を送ります。送信に失敗した回は合図を送らず、合図の途切れで気づきます。
- **秘密情報の置き方**：`/etc/credstore/`（root、0700）に 1 値 1 ファイル（root、0600）で置き、systemd の `LoadCredential=` で必要な処理にだけ渡します。

## ファイル一覧

| ファイル | 配置先 | 役割 |
|---|---|---|
| `portfolio-notify.sh` | `/usr/local/sbin/portfolio-notify.sh` | 標準入力の本文を Slack 中継 Worker へ 1 通送る |
| `portfolio-ping.sh` | `/usr/local/sbin/portfolio-ping.sh` | 指定した名前の Healthchecks.io 監視へ合図（GET）を 1 回送る |
| `portfolio-run-report.sh` | `/usr/local/sbin/portfolio-run-report.sh` | 定期確認を実行して出力を journal に流し、結果に応じて Slack 通知と合図を行う |
| `portfolio-notify-test.sh` | `/usr/local/sbin/portfolio-notify-test.sh` | 通知テストの文面を `portfolio-notify.sh` に渡す |
| `portfolio-notify-test.service` | `/etc/systemd/system/portfolio-notify-test.service` | 手動実行用の通知テストサービス（タイマーなし） |
| `portfolio-health.service.d/notify.conf` | `/etc/systemd/system/portfolio-health.service.d/notify.conf` | `portfolio-health.service` を `portfolio-run-report.sh` で包み、必要な秘密情報を渡す drop-in |
| `portfolio-cert-check.service.d/notify.conf` | `/etc/systemd/system/portfolio-cert-check.service.d/notify.conf` | `portfolio-cert-check.service` を `portfolio-run-report.sh` で包み、必要な秘密情報を渡す drop-in |
| `put-credential.sh` | 配置しない（`~/server/notify/` から実行） | `/etc/credstore/` に秘密情報を 1 つずつ置く（または `--list` で状態を確認する） |
| `apply-notify.sh` | 配置しない（`~/server/notify/` から実行） | 上記 7 ファイルを配置し、drop-in の反映と通知・合図の動作を確認する |

## 秘密情報の一覧（`/etc/credstore/`）

| 名前 | 内容 | 使う処理 |
|---|---|---|
| `slack-relay-url` | Slack 中継 Worker の URL（末尾 `/notify` まで） | `portfolio-health.service`、`portfolio-cert-check.service`、`portfolio-notify-test.service` |
| `slack-relay-key` | Slack 中継 Worker の認証鍵（32 文字以上の乱数） | `portfolio-health.service`、`portfolio-cert-check.service`、`portfolio-notify-test.service` |
| `hc-ping-health` | 毎朝の状態確認（07:20）用の Healthchecks.io 合図 URL | `portfolio-health.service` |
| `hc-ping-cert-check` | 毎朝の証明書確認（07:25）用の Healthchecks.io 合図 URL | `portfolio-cert-check.service` |

## 実行手順

1. **Cloudflare の準備**
   - Cloudflare の API トークンに、Account の **Workers Scripts** の **Edit** 権限を足します。
   - `workers.dev` のサブドメインがまだなければ、Cloudflare 管理画面の **Workers & Pages** で決めます。
2. **Worker のデプロイ**
   - `infra/terraform/prod/` で `terraform apply` を実行し、Worker（`portfolio-slack-relay`）と `workers.dev` の経路を作ります。
3. **Slack と Worker の secret 設定**
   - Slack で本番用の Incoming Webhook を作ります。
   - 32 文字以上の長い乱数の鍵（英数字と `-`・`_` のみ）を 1 つ作ります。
   - Cloudflare 管理画面（**Workers & Pages** → `portfolio-slack-relay` → **Settings** → **Variables and Secrets**）で、secret の `SLACK_WEBHOOK_URL` と `RELAY_KEY` を入れます。
   - 作った鍵と、Worker の URL（末尾の `/notify` まで）を Bitwarden に保存します。
4. **Healthchecks.io の監視作成**
   - Healthchecks.io で監視を 2 つ作ります（Schedule は Cron 式、Timezone は `Asia/Tokyo`、Grace はどちらも 1 時間）：
     - 状態の確かめ：`20 7 * * *`
     - 証明書の見張り：`25 7 * * *`
   - 2 つの合図の URL を Bitwarden に保存します。
5. **再デプロイで secret が残るかの確認準備**
   - `infra/workers/slack-relay/worker.js` のコメントを 1 文字変えた版でもう 1 回 `terraform apply` を実行します。
   - 後の手順 7 の「通知テスト」が届くことで secret が残ったことを確認します（届かず Worker が 500 を返す場合は secret が消えているため、Cloudflare 管理画面から secret を入れ直し、`keep_bindings` の動きを調べるまで次の `terraform apply` は行いません）。
6. **ファイルのコピーと秘密情報の配置**
   - 手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）に写します（`scp` のつなぎ方は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。
   - VM に SSH で入り、実行権限を付けます。

   ```bash
   chmod +x ~/server/notify/*.sh
   ```

   - 続けて、4 つの秘密情報を 1 つずつ置きます。プロンプトが出たら Bitwarden から値を貼り付けて Enter を押します（画面には表示されません）。

   ```bash
   sudo ~/server/notify/put-credential.sh slack-relay-url
   sudo ~/server/notify/put-credential.sh slack-relay-key
   sudo ~/server/notify/put-credential.sh hc-ping-health
   sudo ~/server/notify/put-credential.sh hc-ping-cert-check
   ```

   - 4 つすべて `root:root 0600` で置けていることを確認します。

   ```bash
   sudo ~/server/notify/put-credential.sh --list
   ```

7. **配置と動作確認**
   - `apply-notify.sh` を実行します（配置と設定の確認だけ行いたい場合は `--no-run` を付けます）。

   ```bash
   sudo ~/server/notify/apply-notify.sh
   ```

   - 出力がすべて `[OK]` であること、Slack に通知テストが届いたこと、Healthchecks.io の 2 つの監視が up になったことを確認します。
8. **つながらなかったとき**
   - 通知テストのログを確認します。

   ```bash
   sudo journalctl -u portfolio-notify-test.service -n 50 --no-pager
   ```

   - `/etc/credstore/` の秘密情報がそろっているか、持ち主と許可が `root:root 0600` かを確認します。

   ```bash
   sudo ~/server/notify/put-credential.sh --list
   ```

   - Worker の応答の HTTP ステータスコードの意味は [`infra/workers/README.md`](../../workers/README.md) の表を確認します。
   - Cloudflare 管理画面（**Workers & Pages** → `portfolio-slack-relay` → **Settings** → **Variables and Secrets**）で、secret の 2 つ（`SLACK_WEBHOOK_URL` と `RELAY_KEY`）が設定されているかを確認します。

## 戻し方

drop-in を消して `daemon-reload` すると、毎朝の 2 つの確認は前の形（結果を journal に残すだけ）に戻ります。

```bash
sudo rm /etc/systemd/system/portfolio-health.service.d/notify.conf /etc/systemd/system/portfolio-cert-check.service.d/notify.conf
sudo systemctl daemon-reload
```

あわせて次を行います：

- Healthchecks.io の 2 つの監視が鳴らないよう、画面で **Pause** にします。
- Worker を消す場合は、`infra/terraform/prod/workers.tf` を削除して `terraform apply` を実行します。
