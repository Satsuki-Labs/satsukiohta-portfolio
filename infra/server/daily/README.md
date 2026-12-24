# 日次ジョブ

`portfolio-daily.timer` が毎朝 7:00、8:00、9:00、10:00（JST）に `portfolio-daily@auto.service` を起動します。専用ユーザー `portfolio_daily` で次の 7 つを日ごとに集計し、PostgreSQL に確定値を保存します。停止中に時刻を過ぎた場合は、起動後に 1 回実行します。

| 処理 | 集計するもの | 保存先 |
|---|---|---|
| `uptimerobot` | UptimeRobot API v3 から取得した応答時間と障害の記録 | `daily_availability`、`outage_events` |
| `resource_usage` | 1 分ごとの使用率とロードアベレージ | `daily_resource_usage` |
| `kernel_log` | journal に記録された、iptables が拒否したパケット | `server_block_counts` |
| `nginx_access_log` | Nginx のアクセスログの処理時間、mTLS の拒否、レート制限の拒否 | `nginx_request_duration_counts`、`server_block_counts` |
| `cloudflare_http_requests` | Cloudflare の GraphQL Analytics API から取得した、訪問者のリクエストのステータスコード別の件数 | `cloudflare_status_counts` |
| `cloudflare_firewall_events` | 同じ API から取得した、ファイアウォールのイベントのアクション・検知元・国ごとの件数 | `cloudflare_block_counts` |
| `honeypot` | ハニーポットの VM が Oracle の Object Storage に書き込んだ 1 日分のファイルのセッション数、コマンドの実行回数、送信元数、稼働状況 | [ハニーポットの確定値 7 テーブル](../../../db/README.md) |

## 処理の流れ

1. 実行中のリリースの `VERSION` を読み、DB のアドバイザリーロックで自動実行と手動実行の重複を防ぎます。対象日の判定には起動時の DB 時刻を使います。
2. UptimeRobot の監視先が `https://satsukiohta.dev/api/health` と一致することを確認し、直近 24 時間の応答時間を取得します。UptimeRobot は直近の計測を分単位の時刻で返し、時間が経つと同じ計測を 5 分刻みの時刻で返します。重複を防ぐため、計測時刻を 5 分単位で切り捨てて保存します。切り捨てた時刻が開始日以降かつ取得時刻の 23 時間 55 分前より新しく、取得時点でその 5 分が終わっているものだけを追加します。応答時間が `null` の計測は除き、同じ 5 分に複数の計測があれば平均を四捨五入して 1 行にします。古い値は間引かれているため、後日の再取り込みでは補えません。
3. 7:00 以降は、上の表の順に、処理ごとの開始日以降の直近 7 日間（前日まで）から成功済みの日を除き、古い順に処理します。確定値は成功履歴と同じトランザクションで保存します。失敗した日は理由を記録して、ほかの日とほかの処理に進みます。
4. `uptimerobot` では、ダウンと復旧を別々に記録し、その日の 0:00 から翌日 0:00 までに重なる停止時間を集計します。複数の障害の期間が重なる部分は 1 回だけ数え、未復旧ならその日の終わりまでを含めます。停止秒数、応答時間の平均と p95、実際の件数と想定件数（5 分間隔で 288 件）を保存します。ダウンの 10 分前から復旧までの計測は、平均、p95、件数に含めません（生データには残します）。数える計測が 1 件もない場合は平均と p95 を NULL にします。停止も計測値もない日は API で計測の有無を確認し、未計測なら確定しません。
5. `kernel_log` と `nginx_access_log` では、ログを 1 行ずつ読んで件数だけを数えます。読み取りの上限は、処理ごとに全対象日の合計で 2 分（手動実行では 3 分）です。対象日より前の記録が残っていない日は、ログが失われた可能性があるため確定しません。形式に合わない行は 1 日 10 行まで無視し、行数だけを journal に残します。0 件の項目の行は作りません。
6. `cloudflare_http_requests` と `cloudflare_firewall_events` では、API トークンで読めるゾーンが 1 つだけであることを確認し、対象日（JST）の統計を取得します。取得の上限は、処理ごとに全対象日の合計で 1 分（手動実行では 3 分）です。どちらの件数も、サンプリングを補正した推定値です。翌日の 1:00 以降のリクエストの統計がまだ 1 件もないときは、対象日の統計もそろっていないとみなし、確定しません。
   - ステータスコード別の件数は、`satsukiohta.dev` への訪問者のリクエストを数え、`/api/health` と UptimeRobot のリクエストを除きます。
   - ファイアウォールのイベントは、検証用のサブドメインを含むゾーン全体の分を、ブロック以外のアクションも含めて保存します。ブロックとして数えるアクションは、`cloudflare_actions` の `is_block` で区別します。1 回の取得が上限の 10,000 行に達したら、期間を半分に分けて取得し直します。
7. `honeypot` は最後に実行し、1 日分の JSON を検証してセッションと送信元を 1 件ずつ集計します。明細は残しません。セッションがなくても `honeypot_daily_summaries` を作成し、確定値と成功履歴をまとめてコミットします。取得は 1 リクエスト 30 秒、全対象日で 1 分（手動は 3 分）までです。
8. 30 日を過ぎた応答時間と使用率の生データのうち、確定値がある日の分だけを削除します。`none` にした処理の生データは削除しません。
9. 10:00 以降は失敗した日と自動取り込みの期限を過ぎた未処理日をまとめて Slack に通知します。応答時間を取得できず、当日の値が 1 件も保存されていない場合も通知します。開始日当日のように対象日がない日でも、取得の失敗を検知するためです。期限切れの通知に成功した日は `expired` を記録し、次回の通知から除外します。
10. ハニーポットの状態は取り込んだ回にまとめて 1 通送ります。失敗の通知があればその後に、失敗の通知を送れなかった場合も試みます。各通知とハートビートはそれぞれ 1 分、全体は自動で 12 分、手動で 18 分までです。
11. 通知が不要か、通知に成功した場合に Healthchecks.io にハートビートを送ります。取り込みに失敗した日があっても、失敗の履歴を記録できれば正常終了します。DB 接続、ロック、設定、履歴の保存、生データの削除、通知のいずれかに失敗するとハートビートを送らず異常終了します。

## 準備

- [DB マイグレーション](../../../db/README.md)を 0023 まで適用してから、`bin/portfolio-daily` を含む[リリース](../../release/README.md)をデプロイします。
  - 0016 は、`UPTIMEROBOT_MONITOR_ID=none` で UptimeRobot の取り込みを止めていて、`response_time_samples` が 0 行の間に適用します。0016 に対応する前の `portfolio-daily` は、計測時刻を分単位のまま保存しようとして、CHECK 制約で失敗するためです。前のバージョンに戻すときも、取り込みを止めたままにします。
- [通知の設定](../notify/README.md)を済ませ、`portfolio-notify.sh` と `portfolio-ping.sh`、`slack-relay-url` と `slack-relay-key` を用意します。
- [Nginx](../nginx/README.md) を適用し、journal を `/var/log/journal` に保存している状態にします。どちらかのログのディレクトリがないと、ユニットは起動しません。
- Healthchecks.io に `portfolio-web daily` を作成します。スケジュールは Cron `0 10 * * *`、タイムゾーンは `Asia/Tokyo`、Grace は 1 時間です。10:00 の実行が完了しなければ 11:00 ごろに検知します。
- UptimeRobot API v3 の Read-only キーを用意します。アカウント内のすべてのモニターを参照できるため、コマンドラインや設定ファイルに書かず、下のコマンドの入力待ちで貼り付けます。
- Cloudflare の API トークンを用意します。権限は「ゾーン」の「Analytics」の「読み取り」だけにし、対象のゾーンはこのサイトの 1 つに絞ります。複数のゾーンを読めるトークンでは `wrong_zone` で失敗します。UptimeRobot のキーと同じ方法で貼り付けます。

```bash
sudo bash ~/server/notify/put-credential.sh hc-ping-daily
sudo bash ~/server/notify/put-credential.sh uptimerobot-api-key
sudo bash ~/server/notify/put-credential.sh cloudflare-api-token
sudo bash ~/server/notify/put-credential.sh honeypot-read-url
sudo bash ~/server/notify/put-credential.sh --list
```

`slack-relay-url`、`slack-relay-key`、`hc-ping-daily`、`uptimerobot-api-key`、`cloudflare-api-token`、`honeypot-read-url` の 6 件が `root:root 0600` で配置されていることを確認します。

## 適用

[VM の初期設定](../base/README.md)と同じ方法で `infra/server/` を VM のホームディレクトリにコピーし、VM で実行します。

```bash
sudo bash ~/server/daily/apply-daily.sh
```

既存のタイマーを停止し、日付指定を含めた全インスタンスの終了を待ちます。前提を確認してからユーザーとユニットを用意し、`auto` が 1 回正常終了したらタイマーを有効にします。適用中は手動実行を開始しないでください。

初回に `/etc/portfolio/daily.env` がなければ、次の 7 行を書いたファイルを `root:root 0644` で作成します。この状態では API に接続せず、ログも読まず、取り込み履歴や計測値を追加せずにハートビートを送ります。

```ini
UPTIMEROBOT_MONITOR_ID=none
RESOURCE_USAGE_START_DATE=none
KERNEL_LOG_START_DATE=none
NGINX_LOG_START_DATE=none
CLOUDFLARE_HTTP_REQUESTS_START_DATE=none
CLOUDFLARE_FIREWALL_EVENTS_START_DATE=none
HONEYPOT_START_DATE=none
```

既存のファイルには書き込みません。7 つの設定に不足や形式の誤りがあれば、足す行か設定名を表示し、何も変更せずエラーで終了します。設定の行が足りない環境では、先に足りない行を `none` で足してから、新しいバージョンをデプロイします。設定がないと、`portfolio-daily` は何も実行せず異常終了します。以前のバージョンは、足した行を無視します。

タイマーの配置後に `daily.env` がなくなっている場合、`apply-daily.sh` は何も変更せずエラーで終了します。設定を復元してから再実行してください。

## モニターの設定

DB のバックアップからリストアできることを確認してから、本番ドメインの `/api/health` を監視するモニターを指定します。開始日は公開翌日の JST の日付です。公開当日は 1 日分の計測がそろいません。

```bash
sudoedit /etc/portfolio/daily.env
```

次の 2 行は架空の設定例です。実際のモニター ID と開始日に置き換えます。

```ini
UPTIMEROBOT_MONITOR_ID=123
UPTIMEROBOT_START_DATE=2001-01-19
```

モニターを作り直して ID を変えるときは、変える前に次の 2 つを確認し、`UPTIMEROBOT_START_DATE` も ID を変えた日の翌日にします。ID を変えた日の確定値は作られません。

- 前日までの取り込みがすべて成功していること（[取り込めなかったとき](#取り込めなかったとき)の 1 つ目のクエリ）。取り込んでいない日のダウンは、新しいモニターからは取得できません。
- 復旧の行がないダウンが `outage_events` に残っていないこと（下のクエリが行を返さないこと）

復旧の行がないダウンが残ったまま、ID を変えたり、その障害の記録を UptimeRobot から削除したりすると、対応する復旧を取得できず、以後の日が `invalid_response` で失敗します。

```bash
sudo -u postgres psql -X -d portfolio -c "SELECT d.incident_id, d.occurred_at FROM outage_events d LEFT JOIN outage_events r ON r.down_event_id = d.outage_event_id WHERE d.event = 'down' AND r.outage_event_id IS NULL"
```

## 使用率、ログ、Cloudflare、ハニーポットの開始日

DB のバックアップからリストアできることを確認してから、`/etc/portfolio/daily.env` に処理ごとの開始日（JST）を書きます。

| 設定 | 処理 | 開始日 |
|---|---|---|
| `RESOURCE_USAGE_START_DATE` | `resource_usage` | 1 日分の生データがそろう最初の日 |
| `KERNEL_LOG_START_DATE` | `kernel_log` | 1 日分のログがそろう最初の日 |
| `NGINX_LOG_START_DATE` | `nginx_access_log` | 公開した日の翌日 |
| `CLOUDFLARE_HTTP_REQUESTS_START_DATE` | `cloudflare_http_requests` | 公開した日の翌日 |
| `CLOUDFLARE_FIREWALL_EVENTS_START_DATE` | `cloudflare_firewall_events` | 検証のためのブロックを含まない最初の日 |
| `HONEYPOT_START_DATE` | `honeypot` | 最初に自動で取り込む日の 7 日前。ファイルと参照値がそろうまで `none` にし、手動も停止 |

開始日が 7 日より前の場合、7 日前より古い日は自動では取り込まれません。[手動の取り込み](#手動の取り込み)の手順でまとめて取り込みます。

設定は次の起動から反映されます。一部の取り込みを止めるには、止めたい処理の値を `none` にします。UptimeRobot は `UPTIMEROBOT_MONITOR_ID` を `none` にします。

## 動作の確認

```bash
systemctl list-timers portfolio-daily.timer
sudo journalctl -u portfolio-daily@auto.service -n 50 --no-pager
sudo -u postgres psql -X -d portfolio -c "SELECT * FROM daily_availability ORDER BY target_date DESC LIMIT 7"
sudo -u postgres psql -X -d portfolio -c "SELECT * FROM daily_resource_usage ORDER BY target_date DESC LIMIT 7"
sudo -u postgres psql -X -d portfolio -c "SELECT * FROM server_block_counts ORDER BY target_date DESC, defense_layer, destination_port_group LIMIT 30"
sudo -u postgres psql -X -d portfolio -c "SELECT * FROM nginx_request_duration_counts ORDER BY target_date DESC, duration_from_ms LIMIT 30"
sudo -u postgres psql -X -d portfolio -c "SELECT * FROM cloudflare_status_counts ORDER BY target_date DESC, status_code LIMIT 30"
sudo -u postgres psql -X -d portfolio -c "SELECT * FROM cloudflare_block_counts ORDER BY target_date DESC, event_count DESC LIMIT 30"
```

次回の起動時刻と Healthchecks.io の最終受信時刻を確認します。開始日当日は応答時間だけが保存され、最初の確定値は翌日 7:00 以降に作られます。ブロックやリクエストが 0 件の日は件数の行がないため、`daily_job_runs` の `succeeded` の行で取り込みの成功を確認します。停止秒数を UptimeRobot の同じ日付の記録と照合します。

## 手動の取り込み

自動実行と重ならない時間に、対象日をインスタンス名にして実行します。次は 7 日前の例です。

```bash
target="$(TZ=Asia/Tokyo date -d '7 days ago' +%F)"
sudo systemctl start "portfolio-daily@${target}.service"
sudo journalctl -u "portfolio-daily@${target}.service" -n 50 --no-pager
```

過ぎた日をまとめて取り込むときは、最も古い日と最も新しい日を指定し、1 日ずつ順に実行します。次は 20 日前から 8 日前までの例です。

```bash
for i in $(seq 20 -1 8); do
  target="$(TZ=Asia/Tokyo date -d "${i} days ago" +%F)"
  sudo systemctl start "portfolio-daily@${target}.service" || echo "失敗: ${target}"
done
```

指定した日に有効な処理をすべて実行します。ハニーポットは自動の開始日にかかわらず 2026-12-22 以降で 60 日前から前日まで、ほかは開始日以降で 30 日前から前日までです。31〜60 日前はハニーポットだけを実行し、応答時間も保存しません。ファイルは書き込みから 30 日で消えるので、残っているうちに古い日から取り込みます。Nginx のログは 28 日で削除されるため、`nginx_access_log` を取り込めるのは対象日の 27 日後までです。Cloudflare の統計は 31 日で消えます。前日分は 7:00 以降に実行します。成功済みの日はスキップします。手動実行は Slack 通知もハートビートも送らず、失敗すると終了コード 1 を返します。失敗したユニットは、毎朝の[日次ヘルスチェック](../updates/README.md)で通知されます。原因を確認した後、`sudo systemctl reset-failed "portfolio-daily@${target}.service"` で失敗の状態を解除します。

## 取り込めなかったとき

```bash
sudo -u postgres psql -X -d portfolio -c "SELECT task, target_date, event, failure_reason, occurred_at, job_version FROM daily_job_runs ORDER BY daily_job_run_id DESC LIMIT 100"
sudo journalctl -u 'portfolio-daily@*.service' --since yesterday --no-pager
```

- `wrong_monitor` は監視先 URL とモニター ID を確認します。
- `not_measured` は、UptimeRobot なら対象日の監視状態と開始日を確認します。Cloudflare では、対象日の翌日の 1:00 以降（1 日分）に、リクエストの統計が 1 件もないときに記録します。統計の反映が遅れているだけなら、次の試行で取り込みます。続くときは、外部からの監視が動いているか、対象日が 31 日より前でないか、API トークンの対象のゾーンがこのサイトのものかを確認します。
- `credential_error` と `unauthorized` はキーまたは読み取り URL の配置と権限を確認します。`rate_limited` は次の試行を待ちます。`timeout`、`network_error`、`http_error`、`invalid_response` は journal で通信エラー、HTTP ステータス、応答形式を確認します。
- `wrong_zone` は、Cloudflare の API トークンで読めるゾーンが 1 つではありません。トークンの対象を、このサイトのゾーンだけにします。
- `api_error` は、Cloudflare の API がエラーを返しています。journal の `code` と `path` で原因を調べます。`code` が空のエラーもあります。
- `unknown_value` は、Cloudflare またはハニーポットのデータに参照テーブルにない値があります。下の[参照テーブルに値を足す](#参照テーブルに値を足す)の手順で行を足します。
- `log_missing` は、対象日より前の記録がログに残っていません。保持期間を過ぎたか、ログの削除や VM の再作成で失われています。`/var/log/nginx` のファイルの日時か、下のコマンドで journal の最も古い記録を確認します。残っていない日は取り込めません。
- `invalid_log` は、形式に合わない行が 1 日に 10 行を超えています。Nginx なら、`nginx.conf` の `log_format` が変わっていないかを確認します。
- `log_error` は、ログを読めない、`journalctl` が失敗したか警告を出した、読み取り中にローテーションが続いた、のどれかです。journal のエラーを確認します。ローテーション中なら次の試行を待ちます。権限のエラーなら、ユニットの `SupplementaryGroups=adm` とログのグループを確認します。`journalctl` の警告なら、下の「journal のファイルが壊れたとき」の手順で直します。
- ログの処理の `timeout` は、読み取りが上限を過ぎています。ログの大きさを確認し、手動で 1 日ずつ取り込みます。`cloudflare_firewall_events` の `timeout` も、イベントが多くて取得が上限を過ぎた可能性があるため、手動で 1 日ずつ取り込みます。
- `db_error` か `internal_error` の場合と、開始の履歴だけが残っている場合は、同じ時刻の PostgreSQL とサービスのログを調べます。`expired` の日は、自動取り込みの対象外です。原因を解消してから手動で取り込みます。
- 復旧の行がないダウンが UptimeRobot の記録から消えた場合は、`invalid_response` が続きます。復旧した時刻を確認し、DB のオーナー権限で `outage_events` に `recovered` の行を 1 件追加してから取り込みます。

```bash
sudo ls -l --time-style=long-iso /var/log/nginx/
sudo journalctl --quiet --no-pager --lines=+1 _TRANSPORT=kernel
sudo journalctl --verify
```

### ハニーポットの取り込みに失敗したとき

- `file_missing` は Oracle のコンソールでハニーポットの VM の状態を確認します。侵入への対応で意図して停止した VM は、起動しません。それ以外の理由で停止していれば起動し、稼働中ならその VM で `sudo journalctl -u honeypot-export.service -u honeypot-upload.service --since yesterday` を実行し、対象日の生成・送信結果を確認します。
- `url_unusable` は期限と読み取り権限を確認し、必要なら URL を作り直して[読み取りを確認](#ハニーポットの読み取り用の-url-の確認)します。URL はログやコマンドの引数に含めません。
- `file_too_large` は生成側でファイルが 10,000,000 バイトを超えていないか、`invalid_file` は journal に記録された項目と生成側の形式・件数・時刻を照合します。`unknown_field` は余分なフィールドです。通信エラーやタイムアウトは IPv6 接続と取得時間を確認します。

### ハニーポットの状態通知が届いたとき

本番で `sudo journalctl -u portfolio-daily@auto.service -n 200 --no-pager` を確認します。コミット後に該当項目を記録します。手動実行では journal だけに残し、Slack の送信に失敗しても再通知しません。

- 停止が合計 1 時間以上、またはセッションが 0 件の日は、ハニーポットの VM で Cowrie の稼働状態、対象日の journal と接続ログを確認します。
- 前日分で更新の成功記録がないか 2 日以上古いときは、APT の自動更新ログと `/var/lib/apt/periodic/` の更新日時を確認します。再起動待ちが 24 時間を超えたときは `/run/reboot-required` と再起動履歴を確認します。

### 参照テーブルに値を足す

ハニーポットは、journal の制約名と値を分類ルールに照らして確認します。新しいルールは次の順で適用します。

1. 新しいルールで生成したファイルを検証環境で取り込み、サイズ・分類名の種類数・集計行数が上限内であることを確認します。
2. 本番でオーナーロールのマイグレーションを適用します。[参照テーブル](../../../db/README.md)に新しい名前と `display_name` を追加し、`honeypot_ruleset_versions` にバージョン、変更日、変更した分類の配列、変更内容を追加します。過去の名前は削除しません。
3. ハニーポットに新しいルールを適用します。先に適用すると `unknown_value` で失敗します。失敗済みの日は参照値の追加後に再試行します。

#### Cloudflare

journal の `unknown_value` の行で、値（`action`、`source`、`country`）と、違反した制約の名前を確認します。制約の名前に入っているカラムが、行を足す参照テーブルを表します。

| 制約 | 参照テーブル |
|---|---|
| `cloudflare_block_counts_cloudflare_action_fkey` | `cloudflare_actions` |
| `cloudflare_block_counts_cloudflare_source_fkey` | `cloudflare_sources` |
| `cloudflare_block_counts_country_fkey` | `countries` |

journal に出た値のまま、表示する名前を付けて、オーナーロールで追加します。次の 3 つの `INSERT` は架空の値の例です。必要なものだけを実行します。`is_block` は、リクエストを拒否するアクションだけ `true` にします。

```bash
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d portfolio <<'SQL'
SET ROLE portfolio_owner;
INSERT INTO cloudflare_actions (cloudflare_action, display_name, is_block) VALUES ('newaction', '新しいアクション', false);
INSERT INTO cloudflare_sources (cloudflare_source, display_name) VALUES ('newsource', '新しい検知元');
INSERT INTO countries (country, display_name) VALUES ('ZZ', '新しい国');
SQL
```

次の試行で取り込まれます。1 回の失敗で journal に残るのは 1 つの組み合わせだけなので、ほかにも足りない値があれば、もう一度 `unknown_value` で失敗します。

### journal のファイルが壊れたとき

壊れたファイルが `/var/log/journal` に残っている間は、`kernel_log` の失敗が続きます。先にファイルを移動すると、失われた分を除いた件数が確定するため、次の順に進めます。

1. `sudo journalctl --verify` で壊れたファイルを特定し、`sudo journalctl --header --file=<ファイル>` で記録の期間を調べます。
2. `/etc/portfolio/daily.env` の `KERNEL_LOG_START_DATE` を、その期間の最後の日の翌日に変えます。それより前の未処理の日は、壊れていない日も含めて取り込まれなくなります。期間がわからなければ、今日の翌日にします。
3. 壊れたファイルを `/var/log/journal` の外に移します。

## ハニーポットの読み取り用の URL の確認

ハニーポットの VM は、1 日分のデータのファイルを Oracle の Object Storage のバケット `portfolio-honeypot-transfer` に書き込みます。本番の VM は、読み取り用の事前認証済みリクエスト（PAR）の URL でそのファイルを読みます。`none` の間も URL と期限ファイルを配置します。

`check-honeypot-url.sh` は、配置した URL で読み取りだけができることを確かめるスクリプトです。URL を作り直したときに、次の順に実行します。先に、[適用](#適用)と同じ方法で `infra/server/` を VM にコピーします。

1. 読み取り用の URL を配置します。画面の案内が出たら貼り付けます。

   ```bash
   sudo bash ~/server/notify/put-credential.sh honeypot-read-url
   ```

2. ハニーポットの VM から、書き込み用の URL で確認用のファイルを書き込みます。`check-20260102T030405Z` のような、`check-` の後ろに UTC の日時が続く名前です。ファイル名と SHA-256 を控えます。
3. 本番の VM で次の全体を貼り付けて実行し、手順 2 のファイル名を入力します。

   ```bash
   {
     read -r -p 'ファイル名（check- で始まる）: ' name
     sudo bash ~/server/daily/check-honeypot-url.sh "$name"
   }
   ```

4. すべて `[OK]` で、SHA-256 が手順 2 と一致することを確認します。
5. URL の期限の日付を、`/etc/portfolio/expires.d/honeypot-read-url` に書きます。書き方は [URL の期限の監視](../nginx/README.md#url-の期限の監視)にあります。

一時的なユニットの中で URL を読み込み、次の 3 つを IPv6 で確かめます。URL と応答の本文は表示しません。

| 確認 | `[OK]` の条件 | `[NG]` のときに確認すること |
|---|---|---|
| 指定したファイルの読み取り | HTTP 200 | `ObjectNotFound` ならファイル名。ほかの 401、403、404 なら、URL の期限が切れていないか、削除されていないか、書き込み用の URL を配置していないか。curl の終了コードが 0 以外なら、IPv6 の通信（`63` は、応答が 1KB を超えている） |
| 一覧の取得の拒否 | HTTP 404 | HTTP 200 なら、一覧の取得を許可した URL になっている。それ以外は、拒否を確認できていないので、もう一度実行する |
| 書き込みの拒否 | HTTP 404 | HTTP 200 なら、書き込みもできる URL になっている。表示された名前のファイルが、バケットに作られている。それ以外は、拒否を確認できていないので、もう一度実行する |

読み取りが `[NG]` のときは、残りの 2 つを確かめずに終了します。一覧の取得か書き込みが HTTP 200 で `[NG]` になった URL は使わず、書き込み用と一緒に 2 本とも作り直します。

## 止め方

Healthchecks.io のチェックを一時停止し、タイマーを無効にします。実行中のサービスがある場合は完了まで待ちます。

```bash
sudo systemctl disable --now portfolio-daily.timer
systemctl list-units --state=activating,active,deactivating,reloading 'portfolio-daily@*.service'
```

再開時は `sudo systemctl enable --now portfolio-daily.timer` を実行し、チェックを再開します。

## 戻し方

先に定期実行を止めます。以前のユニットに戻す場合は、対応する実行ファイルがあることを確認して、以前の `apply-daily.sh` で再適用します。日次ジョブを含まないバージョンに戻す間は停止したままにします。

適用済みのマイグレーションは、DB とファイルの両方に残します。0016 に対応する前のバージョンに戻す場合の注意は、[準備](#準備)にあります。
