# 本番 VM（portfolio-web）の通知土台手順

本番の VM（`portfolio-web`）の毎朝の定期確認（07:20 の日次ヘルスチェック、07:25 の証明書の有効期限の監視）の結果を Slack に通知し、処理が止まったことを Healthchecks.io の合図の途切れで検知するためのスクリプトと systemd 設定です。IP アドレス、ユーザー名、ID、workers.dev のサブドメイン名、秘密の値はこのファイルに書きません。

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

## 秘密情報の一覧

| 名前 | 内容 | 使う場所 | 正本・再取得方法 | Bitwarden のアイテム名 |
|---|---|---|---|---|
| `SLACK_WEBHOOK_URL` | Slack の Incoming Webhook URL | Worker（`portfolio-slack-relay`） | Slack のアプリの Incoming Webhooks の画面で再表示できる | `portfolio / cloudflare / slack-webhook-prod` |
| `RELAY_KEY` | Slack 中継 Worker の認証キー（32 文字以上のランダムな文字列、英数字と `-`・`_` のみ。`put-credential.sh` が検査する。`slack-relay-key` と同じ値） | Worker（`portfolio-slack-relay`） | Cloudflare から読み出せない。正本は Bitwarden。Bitwarden から失ったら作り直し、Worker と VM の両方に入れ直す | `portfolio / prod / slack-relay-key` |
| `slack-relay-url` | Slack 中継 Worker の URL（末尾 `/notify` まで） | `/etc/credstore/`（`portfolio-health.service`、`portfolio-cert-check.service`、`portfolio-notify-test.service`） | Worker の「Domains」（2026-12 時点）のホスト名から組み立て直せる | `portfolio / prod / slack-relay-url` |
| `slack-relay-key` | Slack 中継 Worker の認証キー（32 文字以上のランダムな文字列、英数字と `-`・`_` のみ。`put-credential.sh` が検査する。`RELAY_KEY` と同じ値） | `/etc/credstore/`（`portfolio-health.service`、`portfolio-cert-check.service`、`portfolio-notify-test.service`） | VM の `/etc/credstore/slack-relay-key` は root だけが読めるファイルで、VM を作り直すと失われる。正本は Bitwarden。Bitwarden から失ったら作り直し、Worker と VM の両方に入れ直す | `portfolio / prod / slack-relay-key` |
| `hc-ping-health` | 毎朝の日次ヘルスチェック（07:20）用の Healthchecks.io Ping URL | `/etc/credstore/`（`portfolio-health.service`） | Healthchecks.io の該当チェックの画面で再表示できる | `portfolio / prod / healthchecks-ping-daily` |
| `hc-ping-cert-check` | 毎朝の証明書の有効期限の監視（07:25）用の Healthchecks.io Ping URL | `/etc/credstore/`（`portfolio-cert-check.service`） | Healthchecks.io の該当チェックの画面で再表示できる | `portfolio / prod / healthchecks-ping-cert` |

## 実行手順

1. **Cloudflare の準備**
   - Cloudflare の API トークンに、Account のポリシーとして **Workers Scripts** の **Edit** 権限を追加します（Zone の権限とは別のポリシーとして追加します。詳細は [`infra/terraform/prod/README.md`](../../terraform/prod/README.md) を参照してください）。
   - `workers.dev` のサブドメインがまだなければ、Cloudflare 管理画面の **Workers & Pages**（2026-12 時点）で決めます。`workers.dev` のサブドメインはアカウントに 1 つで、アカウント内のすべての Worker の URL に含まれるため、変更するとほかの Worker の URL も変わります。
2. **Worker のデプロイ**
   - `infra/terraform/prod/` で `terraform apply` を実行し、Worker（`portfolio-slack-relay`）と `workers.dev` の経路を作ります。
3. **Slack と Worker の secret 設定**
   - Slack で本番用の Incoming Webhook を作ります。
   - 認証キー（32 文字以上のランダムな文字列、英数字と `-`・`_` のみ）を 1 つ作り、クリップボードにコピーします（PowerShell。画面には表示されません）。

   ```powershell
   $b = [byte[]]::new(36); $r = [Security.Cryptography.RandomNumberGenerator]::Create(); try { $r.GetBytes($b) } finally { $r.Dispose() }; ([Convert]::ToBase64String($b) -replace '\+','-' -replace '/','_') | Set-Clipboard
   ```

   - 認証キーは Worker の secret（`RELAY_KEY`）と VM の両方に同じ値を入れる必要があります。Worker の secret は Cloudflare から読み出せず、VM の `/etc/credstore/slack-relay-key` は root だけが読めるファイルで VM を作り直すと失われます。また、上のコマンドを再実行すると別の値になります。作った直後に「秘密情報の一覧」にある Bitwarden のアイテム名（`portfolio / prod / slack-relay-key`）で保存し、以後は Bitwarden からコピーして使います。
   - Worker に secret の `SLACK_WEBHOOK_URL` と `RELAY_KEY` を登録してデプロイします（Cloudflare 管理画面の `portfolio-slack-relay` で、Settings の「Variables and Secrets」から種類を **Secret**、環境を **Production** にして追加し、デプロイする。2026-12 時点）。
   - Worker の URL を確認し、「秘密情報の一覧」にある Bitwarden のアイテム名（`portfolio / prod / slack-relay-url`）で保存します。URL は Worker の「Domains」（2026-12 時点）に表示される Production のホスト名の先頭に `https://`、末尾に `/notify` を付けたもの（`https://portfolio-slack-relay.<サブドメイン>.workers.dev/notify`）です。
   - secret が設定されているかを確認します（認証キーは送らないため、Slack には届きません）。`401` が返れば、secret が 2 つとも設定されていて形式のチェック（`SLACK_WEBHOOK_URL` が `https://hooks.slack.com/` で始まる、`RELAY_KEY` が 32 文字以上）を通ったことを表します。`500` の場合は未設定または形式が不正です。Webhook URL が実際に有効か、認証キーが VM と一致するかは、手順 7 の通知テストで確認します。

   ```powershell
   curl.exe -s -o NUL -w '%{http_code}\n' -X POST -A portfolio-check 'https://portfolio-slack-relay.<サブドメイン>.workers.dev/notify'
   ```

4. **Healthchecks.io の監視作成**
   - Healthchecks.io で監視を 2 つ作ります（Schedule は Cron 式、Timezone は `Asia/Tokyo`、Grace はどちらも 1 時間）：
     - 日次ヘルスチェック：`20 7 * * *`
     - 証明書の有効期限の監視：`25 7 * * *`
   - 2 つの Ping URL を、「秘密情報の一覧」にあるそれぞれの Bitwarden のアイテム名（`portfolio / prod / healthchecks-ping-daily`、`portfolio / prod / healthchecks-ping-cert`）で保存します。
5. **再デプロイで secret が残るかの確認**
   - 2026-12-15 に、Cloudflare プロバイダー 5.29.0 で再デプロイ後も secret が残ることを確認済みです。
   - 改めて確認する場合は、`infra/workers/slack-relay/worker.js` のコメントを 1 文字変更してもう一度 `terraform apply` を実行し、手順 3 の認証キーなしの POST が再デプロイ後も `401` を返すことを確認します（手順 7 の通知テストを行わずに確認できます。`500` を返す場合は secret が消えているため、Cloudflare 管理画面から secret を入れ直し、`keep_bindings` の動きを調べるまで次の `terraform apply` は行いません）。
   - 確認用に `worker.js` を変更した場合は、元に戻してもう一度 `terraform apply` を実行し、デプロイ済みの内容をリポジトリと一致させます。
6. **ファイルのコピーと秘密情報の配置**
   - 手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）に写します（`scp` のつなぎ方は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。
   - VM に SSH で入り、実行権限を付けます。

   ```bash
   chmod +x ~/server/notify/*.sh
   ```

   - 続けて、4 つの秘密情報を 1 つずつ置きます。プロンプトが出たら Bitwarden から対応する値を貼り付けて Enter を押します（画面には表示されません）。Slack の Webhook URL は VM には置きません。

   | 名前（引数） | 入力する値 |
   |---|---|
   | `slack-relay-url` | Worker の URL（末尾 `/notify` まで） |
   | `slack-relay-key` | 認証キー（Worker の `RELAY_KEY` と同じ値） |
   | `hc-ping-health` | 日次ヘルスチェック用の Ping URL |
   | `hc-ping-cert-check` | 証明書の有効期限の監視用の Ping URL |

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
   - 通知テストのログを確認します。journal に `portfolio-notify: 送信に失敗しました (curl exit=22)` が出ている場合は、Worker が 400 以上を返したことを表します。

   ```bash
   sudo journalctl -u portfolio-notify-test.service -n 50 --no-pager
   ```

   - `/etc/credstore/` の秘密情報がそろっているか、持ち主と許可が `root:root 0600` かを確認します。

   ```bash
   sudo ~/server/notify/put-credential.sh --list
   ```

   - VM の認証キーが Worker と一致しているかを VM で確認します（本文が空の JSON なので Slack には届きません。値は表示されません）。`400` なら一致、`401` なら不一致です。不一致のときは認証キーを作り直して Worker と VM の両方に入れ直します。

   ```bash
   sudo bash -c 'set -euo pipefail; url=$(</etc/credstore/slack-relay-url); key=$(</etc/credstore/slack-relay-key); printf "url = \"%s\"\nheader = \"Authorization: Bearer %s\"\n" "$url" "$key" | curl -q -s -o /dev/null -w "%{http_code}\n" --proto =https --connect-timeout 5 --max-time 15 -A portfolio-check -H "Content-Type: application/json" -d "{}" -K -'
   ```

   - Worker の応答の HTTP ステータスコードの意味は [`infra/workers/README.md`](../../workers/README.md) の表を確認します。
   - Worker の secret の 2 つ（`SLACK_WEBHOOK_URL` と `RELAY_KEY`）が設定されているかを確認します（Cloudflare 管理画面の `portfolio-slack-relay` で Settings の「Variables and Secrets」、2026-12 時点）。
   - Healthchecks.io で片方のチェックだけが up になるときは、`hc-ping-health` と `hc-ping-cert-check` に同じ Ping URL を設定していないかを確認します。

## 戻し方

drop-in を消して `daemon-reload` すると、毎朝の 2 つの確認は前の形（結果を journal に残すだけ）に戻ります。

```bash
sudo rm /etc/systemd/system/portfolio-health.service.d/notify.conf /etc/systemd/system/portfolio-cert-check.service.d/notify.conf
sudo systemctl daemon-reload
```

あわせて次を行います：

- Healthchecks.io の 2 つの監視が鳴らないよう、画面で **Pause** にします。
- Worker を消す場合は、`infra/terraform/prod/workers.tf` を削除して `terraform apply` を実行します。
