# 本番 VM（portfolio-web）の通知・死活監視設定手順

本番の VM（`portfolio-web`）の毎朝の定期確認（07:20 の日次ヘルスチェック、07:25 の証明書と URL の有効期限の監視）の結果を Slack に通知し、ジョブの停止を Healthchecks.io への ping 途絶（タイムアウト）で検知するためのスクリプトと systemd 設定です。IP アドレス、ユーザー名、ID、workers.dev のサブドメイン名、秘密の値はこのファイルに書きません。5 分おきの[デプロイジョブ](../deploy/README.md)、毎日 10:30 の [DB のバックアップ](../backup/README.md)、[日次ジョブ](../daily/README.md)も、同じ送信スクリプトを使います。日次ジョブは取り込み失敗とハニーポットの状態を別々に通知します。有効期限の通知では `honeypot-read-url` を「ハニーポットの読み取り URL」と表示します。

- **Slack 通知**：本番 VM は IPv6 のみのため、自分の Cloudflare Worker（`portfolio-slack-relay`）に送り、Worker が Slack の Incoming Webhook に中継します。Slack 中継 Worker への送信処理および接続先情報の参照は `portfolio-notify.sh` のみに集約しています。日次ヘルスチェック（`--name health`）では、「日次の取り込み」の行は Slack の通知の判定・文面・結果の件数から除き、journal にだけ残します（日次ジョブの失敗は `portfolio-daily` が送るため）。
- **月曜の通知（週次点検の材料）**：日次ヘルスチェックは、`[NG]` があった日と、途中で異常終了した日だけ Slack に送ります。月曜（日本時間）だけは、`[NG]` がなくても `[要確認]` が 1 件以上あれば、その行をまとめて 1 通送ります（`portfolio-run-report.sh` の `--weekly-warn`）。`[要確認]` もなければ送りません。急ぎの対応は不要なので、メンションは付けません。月曜に `portfolio-health.service` を手で実行すると、もう一度届きます。
- **死活監視（Healthchecks.io）**：通知不要な回、または Slack 送信に成功した回のみ ping（HTTP GET）を送信します。Slack 送信に失敗した回は ping を送らないため、Healthchecks.io 側でタイムアウト（未着）として検知できます。
- **秘密情報の配置**：`/etc/credstore/`（`root:root`、`0700`）に 1 項目 1 ファイル（`root:root`、`0600`）で配置し、systemd の `LoadCredential=` で必要なサービスユニットにのみ渡します。

## ファイル一覧

| ファイル | 配置先 | 役割 |
|---|---|---|
| `portfolio-notify.sh` | `/usr/local/sbin/portfolio-notify.sh` | 標準入力から受け取ったメッセージを Slack 中継 Worker へ送信する |
| `portfolio-ping.sh` | `/usr/local/sbin/portfolio-ping.sh` | 指定したチェック名の Healthchecks.io へ ping（GET）を 1 回送信する |
| `portfolio-run-report.sh` | `/usr/local/sbin/portfolio-run-report.sh` | 定期チェックや DB のバックアップを実行して出力を journal に記録し、結果に応じて Slack 通知と ping を行う |
| `portfolio-notify-test.sh` | `/usr/local/sbin/portfolio-notify-test.sh` | テスト通知用メッセージを `portfolio-notify.sh` に渡して送信する |
| `portfolio-notify-test.service` | `/etc/systemd/system/portfolio-notify-test.service` | 手動実行用の通知テストサービス（タイマーなし） |
| `portfolio-health.service.d/notify.conf` | `/etc/systemd/system/portfolio-health.service.d/notify.conf` | `portfolio-health.service` の `ExecStart` を `portfolio-run-report.sh` でラップし、必要なクレデンシャルを渡す drop-in |
| `portfolio-cert-check.service.d/notify.conf` | `/etc/systemd/system/portfolio-cert-check.service.d/notify.conf` | `portfolio-cert-check.service` の `ExecStart` を `portfolio-run-report.sh` でラップし、必要なクレデンシャルを渡す drop-in |
| `tests/test-run-report.sh` | 配置しない | `portfolio-run-report.sh` の月曜の通知のテスト。送信と ping は行わない（CI でも実行する） |
| `put-credential.sh` | 配置しない（`~/server/notify/` から実行） | `/etc/credstore/` に秘密情報を 1 つずつ置く（または `--list` で、配置の状態と、中身が同じファイルがないかを確認する） |
| `apply-notify.sh` | 配置しない（`~/server/notify/` から実行） | 上記 7 ファイルを配置し、drop-in の反映および通知・ping の動作を確認する |

## 秘密情報の一覧

| 名前 | 内容 | 使う場所 | 正本・再取得方法 |
|---|---|---|---|
| `SLACK_WEBHOOK_URL` | Slack の Incoming Webhook URL | Worker（`portfolio-slack-relay`） | Slack のアプリの Incoming Webhooks の画面で再表示できる |
| `RELAY_KEY` | Slack 中継 Worker の認証キー（32 文字以上のランダムな文字列、英数字と `-`・`_` のみ。`put-credential.sh` が検査する。`slack-relay-key` と同じ値） | Worker（`portfolio-slack-relay`） | 正本は Bitwarden（Cloudflare からは読み出せず、VM のファイルは VM を作り直すと失われる）。Bitwarden から失ったら作り直し、Worker と VM の両方に登録し直す |
| `slack-relay-url` | Slack 中継 Worker の URL（末尾 `/notify` まで） | VM（`/etc/credstore/` 経由で `portfolio-health.service`、`portfolio-cert-check.service`、`portfolio-deploy.service`、`portfolio-backup.service`、`portfolio-metrics.service`、`portfolio-daily@.service`、`portfolio-file-watch.service`、`portfolio-notify-test.service`） | Worker の「Domains」（2026-12 時点）のホスト名から組み立て直せる |
| `slack-relay-key` | Slack 中継 Worker の認証キー（`RELAY_KEY` と同じ値） | VM（`/etc/credstore/` 経由で `portfolio-health.service`、`portfolio-cert-check.service`、`portfolio-deploy.service`、`portfolio-backup.service`、`portfolio-metrics.service`、`portfolio-daily@.service`、`portfolio-file-watch.service`、`portfolio-notify-test.service`） | `RELAY_KEY` と同じ |
| `hc-ping-health` | 毎朝の日次ヘルスチェック（07:20）用の Healthchecks.io Ping URL | VM（`/etc/credstore/` 経由で `portfolio-health.service`） | Healthchecks.io の該当チェックの画面で再表示できる |
| `hc-ping-cert-check` | 毎朝の証明書の有効期限の監視（07:25）用の Healthchecks.io Ping URL | VM（`/etc/credstore/` 経由で `portfolio-cert-check.service`） | Healthchecks.io の該当チェックの画面で再表示できる |
| `hc-ping-deploy` | [デプロイジョブ](../deploy/README.md) 用の Healthchecks.io Ping URL | VM（`/etc/credstore/` 経由で `portfolio-deploy.service`） | Healthchecks.io の該当チェックの画面で再表示できる |
| `hc-ping-backup` | [DB のバックアップ](../backup/README.md)（10:30）用の Healthchecks.io Ping URL | VM（`/etc/credstore/` 経由で `portfolio-backup.service`） | Healthchecks.io の該当チェックの画面で再表示できる |
| `backup-write-url` | [DB のバックアップ](../backup/README.md)の書き込み用の URL（Oracle の Object Storage の事前認証済みリクエスト） | VM（`/etc/credstore/` 経由で `portfolio-backup.service`） | 再表示できない。[作り直す](../backup/README.md#url-の作成と作り直し) |
| `hc-ping-metrics` | [使用率の取得](../metrics/README.md) 用の Healthchecks.io Ping URL | VM（`/etc/credstore/` 経由で `portfolio-metrics.service`） | Healthchecks.io の該当チェックの画面で再表示できる |
| `hc-ping-daily` | [日次ジョブ](../daily/README.md) 用の Healthchecks.io Ping URL | VM（`portfolio-daily@.service`） | Healthchecks.io の該当チェックの画面で再表示できる |
| `uptimerobot-api-key` | UptimeRobot API v3 の Read-only キー（英数字とハイフンのみで 20 文字以上） | VM（`portfolio-daily@.service`） | 紛失時は再発行して配置し直す |
| `cloudflare-api-token` | Cloudflare の API トークン。このサイトのゾーンの Analytics の読み取りだけを許可したもの | VM（`portfolio-daily@.service`） | 値は作成時にしか表示されない。紛失時は作り直して配置し直す |
| `honeypot-read-url` | ハニーポットのデータの受け渡し用バケット（`portfolio-honeypot-transfer`）の読み取り用の URL（Oracle の Object Storage の事前認証済みリクエスト） | VM（`portfolio-daily@.service` と [`check-honeypot-url.sh`](../daily/README.md#ハニーポットの読み取り用の-url-の確認)） | 再表示できない。書き込み用の URL と一緒に、2 本とも作り直す |

## 前提

- VM に [`../updates/README.md`](../updates/README.md)（`portfolio-health.service`）および [`../nginx/README.md`](../nginx/README.md)（`portfolio-cert-check.service`）が適用済みであること（`apply-notify.sh` は配置前の前提チェックで両ユニットとスクリプトの存在を確認します）。

## 実行手順

1. **Cloudflare の準備**
   - Cloudflare の API トークンに、Account のポリシーとして **Workers Scripts** の **Edit** 権限を追加します（Zone の権限とは別のポリシーとして追加します。詳細は [`infra/terraform/prod/README.md`](../../terraform/prod/README.md) を参照してください）。
   - `workers.dev` のサブドメインが未設定の場合は、Cloudflare 管理画面の **Workers & Pages**（2026-12 時点）で設定します。`workers.dev` のサブドメインはアカウントに 1 つで、アカウント内のすべての Worker の URL に含まれるため、変更するとほかの Worker の URL も変わります。
2. **Worker のデプロイ**
   - `infra/terraform/prod/` で [`infra/terraform/prod/README.md`](../../terraform/prod/README.md) の手順に従って `terraform plan` / `apply` を実行し、Worker（`portfolio-slack-relay`）のデプロイと `workers.dev` サブドメインでの公開設定を行います。
3. **Slack と Worker の secret 設定**
   - Slack で本番用の Incoming Webhook を作り、URL を Bitwarden に保存します。
   - 認証キーを 1 つ作り、クリップボードにコピーします（PowerShell。画面には表示されません）。

   ```powershell
   $b = [byte[]]::new(36); $r = [Security.Cryptography.RandomNumberGenerator]::Create(); try { $r.GetBytes($b) } finally { $r.Dispose() }; ([Convert]::ToBase64String($b) -replace '\+','-' -replace '/','_') | Set-Clipboard
   ```

   - 認証キーは Worker の secret（`RELAY_KEY`）と VM の両方に同じ値を登録する必要があり、上のコマンドを再実行すると別の値になります。作った直後に Bitwarden に保存し、以後は Bitwarden からコピーして使います。
   - Worker に secret の `SLACK_WEBHOOK_URL` と `RELAY_KEY` を登録し、認証キーを付けずに POST して `401` が返ることを確認します。手順と Worker の URL の形式は [`infra/workers/README.md`](../../workers/README.md) の「Secrets」を参照してください。
   - Worker の URL を Bitwarden に保存します。
4. **Healthchecks.io のチェックの作成**
   - Healthchecks.io でチェックを 2 つ作成します（Schedule は Cron 式、Timezone は `Asia/Tokyo`、Grace はどちらも 1 時間）：
     - 日次ヘルスチェック：`20 7 * * *`
     - 証明書の有効期限の監視：`25 7 * * *`
   - 2 つの Ping URL を Bitwarden に保存します。
5. **ファイルのコピーと秘密情報の配置**
   - 手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）にコピーします（`scp` コマンドの例は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。
   - リポジトリのスクリプトは実行権限なしで管理しているため、VM に SSH でログインして実行権限を付けます。

   ```bash
   chmod +x ~/server/notify/*.sh
   ```

   - 続けて、4 つの秘密情報を 1 つずつ登録します。プロンプトが出たら Bitwarden から対応する値を貼り付けて Enter を押します（画面には表示されません）。Slack の Webhook URL は VM には置きません。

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

   - 4 つすべて `root:root` / `0600` で配置されていることを確認します。`hc-ping-deploy` は[デプロイジョブの準備](../deploy/README.md#準備)、`hc-ping-metrics` は[使用率の取得の準備](../metrics/README.md#準備)、`hc-ping-daily`、`uptimerobot-api-key`、`cloudflare-api-token` は[日次ジョブの準備](../daily/README.md#準備)、`hc-ping-backup` と `backup-write-url` は [DB のバックアップの適用](../backup/README.md#適用)、`honeypot-read-url` は[ハニーポットの読み取り用の URL の確認](../daily/README.md#ハニーポットの読み取り用の-url-の確認)で登録するため、この時点では「なし」で構いません。

   ```bash
   sudo ~/server/notify/put-credential.sh --list
   ```

   - 最後に、`root:root` / `0600` のファイルどうしで中身を比べた結果が表示されます。値は表示されません。`同じ中身: なし` 以外のときは、終了コードが 1 になります。

   | 表示 | 意味 |
   |---|---|
   | `同じ中身: なし` | 中身が同じファイルはない |
   | `同じ中身: <名前>, <名前>` | 中身が同じファイルがある。同じ値を 2 か所に貼り付けているので、誤っているほうの名前で `put-credential.sh` を実行し、正しい値を登録し直す |
   | `同じ中身: 比較に失敗` | ファイルを比較できなかった |

6. **配置と動作確認**
   - `apply-notify.sh` を実行します（配置と設定の確認だけ行いたい場合は `--no-run` を付けます）。

   ```bash
   sudo ~/server/notify/apply-notify.sh
   ```

   - 出力がすべて `[OK]` であること、Slack に通知テストが届いたこと、Healthchecks.io の 2 つのチェックが up になったことを確認します。
7. **トラブルシューティング（通知・ping に失敗する場合）**
   - 通知テストのログを確認します。journal に `portfolio-notify: 送信に失敗しました (curl exit=22)` が出ている場合は、Worker が 400 以上を返したことを表します。

   ```bash
   sudo journalctl -u portfolio-notify-test.service -n 50 --no-pager
   ```

   - `/etc/credstore/` に必要なファイルがすべて揃っているか、所有者・グループとパーミッションが `root:root` / `0600` になっているか、最後の行が `同じ中身: なし` になっているかを確認します。

   ```bash
   sudo ~/server/notify/put-credential.sh --list
   ```

   - VM の認証キーが Worker と一致しているかを VM で確認します（本文が空の JSON なので Slack には届きません。値は表示されません）。`400` なら一致、`401` なら不一致です。不一致のときは認証キーを作り直して Worker と VM の両方に登録し直します。

   ```bash
   sudo bash -c 'set -euo pipefail; url=$(</etc/credstore/slack-relay-url); key=$(</etc/credstore/slack-relay-key); printf "url = \"%s\"\nheader = \"Authorization: Bearer %s\"\n" "$url" "$key" | curl -q -s -o /dev/null -w "%{http_code}\n" --proto =https --connect-timeout 5 --max-time 15 -A portfolio-check -H "Content-Type: application/json" -d "{}" -K -'
   ```

   - Worker の応答の HTTP ステータスコードの意味は [`infra/workers/README.md`](../../workers/README.md) の表を確認します。
   - Worker の secret の 2 つ（`SLACK_WEBHOOK_URL` と `RELAY_KEY`）が設定されているかを確認します（Cloudflare 管理画面の `portfolio-slack-relay` で Settings の「Variables and Secrets」、2026-12 時点）。
   - Healthchecks.io で片方のチェックだけが up になるときは、`hc-ping-health` と `hc-ping-cert-check` に同じ Ping URL を設定していないかを確認します。

## 戻し方

drop-in を消して `daemon-reload` すると、日次ヘルスチェックと証明書の有効期限の監視は、通知を送らない状態（結果は journal にだけ残る）に戻ります。

```bash
sudo rm /etc/systemd/system/portfolio-health.service.d/notify.conf /etc/systemd/system/portfolio-cert-check.service.d/notify.conf
sudo systemctl daemon-reload
```

あわせて次を行います：

- Healthchecks.io の 2 つのチェックが通知を送らないよう、管理画面で **Pause** にします。
- Worker を削除する場合は、`infra/terraform/prod/workers.tf` を削除して `terraform apply` を実行します。
