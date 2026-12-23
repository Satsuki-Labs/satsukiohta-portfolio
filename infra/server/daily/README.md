# 日次ジョブ

`portfolio-daily.timer` が毎朝 7:00、8:00、9:00、10:00（JST）に `portfolio-daily@auto.service` を起動します。専用ユーザー `portfolio_daily` で UptimeRobot API v3 から応答時間と障害の記録を取得し、PostgreSQL に日ごとの確定値を保存します。停止中に時刻を過ぎた場合は、起動後に 1 回実行します。

## 処理の流れ

1. 実行中のリリースの `VERSION` を読み、DB のアドバイザリーロックで自動実行と手動実行の重複を防ぎます。対象日の判定には起動時の DB 時刻を使います。
2. 監視先が `https://satsukiohta.dev/api/health` と一致することを確認します。直近 24 時間の応答時間のうち、開始日以降かつ 23 時間 55 分前より新しい計測値だけを追加します。古い値は間引かれているため、後日の再取り込みでは補えません。
3. 7:00 以降は、開始日以降の直近 7 日間（前日まで）から成功済みの日を除き、古い順に処理します。ダウンと復旧を別々に記録し、その日の 0:00 から翌日 0:00 までに重なる停止時間を集計します。複数の障害の期間が重なる部分は 1 回だけ数え、未復旧ならその日の終わりまでを含めます。
4. 停止秒数、応答時間の平均と p95、実際の件数と想定件数（5 分間隔で 288 件）を、成功履歴と同じトランザクションで保存します。計測値がない場合は平均と p95 を NULL にします。停止も計測値もない日は API で計測の有無を確認し、未計測なら確定しません。失敗した日は理由を記録して、ほかの日に進みます。
5. 30 日を過ぎた応答時間のうち、確定値がある日の分だけを削除します。10:00 以降は失敗した日と自動取り込みの期限を過ぎた未処理日をまとめて Slack に通知します。応答時間を取得できず、当日の値が 1 件も保存されていない場合も通知します。開始日当日のように対象日がない日でも、取得の失敗を検知するためです。期限切れの通知に成功した日は `expired` を記録し、次回の通知から除外します。
6. 通知が不要か、通知に成功した場合に Healthchecks.io にハートビートを送ります。取り込みに失敗した日があっても、失敗の履歴を記録できれば正常終了します。DB 接続、ロック、設定、履歴の保存、生データの削除、通知のいずれかに失敗するとハートビートを送らず異常終了します。

## 準備

- [DB マイグレーション](../../../db/README.md)を 0015 まで適用してから、`bin/portfolio-daily` を含む[リリース](../../release/README.md)をデプロイします。
- [通知の設定](../notify/README.md)を済ませ、`portfolio-notify.sh` と `portfolio-ping.sh`、`slack-relay-url` と `slack-relay-key` を用意します。
- Healthchecks.io に `portfolio-web daily` を作成します。スケジュールは Cron `0 10 * * *`、タイムゾーンは `Asia/Tokyo`、Grace は 1 時間です。10:00 の実行が完了しなければ 11:00 ごろに検知します。
- UptimeRobot API v3 の Read-only キーを用意します。アカウント内のすべてのモニターを参照できるため、コマンドラインや設定ファイルに書かず、次のコマンドの入力待ちで貼り付けます。

```bash
sudo bash ~/server/notify/put-credential.sh hc-ping-daily
sudo bash ~/server/notify/put-credential.sh uptimerobot-api-key
sudo bash ~/server/notify/put-credential.sh --list
```

`slack-relay-url`、`slack-relay-key`、`hc-ping-daily`、`uptimerobot-api-key` の 4 件が `root:root 0600` で配置されていることを確認します。

## 適用

[VM の初期設定](../base/README.md)と同じ方法で `infra/server/` を VM のホームディレクトリにコピーし、VM で実行します。

```bash
sudo bash ~/server/daily/apply-daily.sh
```

既存のタイマーを停止し、日付指定を含めた全インスタンスの終了を待ちます。前提を確認してからユーザーとユニットを用意し、`auto` が 1 回正常終了したらタイマーを有効にします。適用中は手動実行を開始しないでください。

初回に `/etc/portfolio/daily.env` がなければ、`UPTIMEROBOT_MONITOR_ID=none` だけを書いたファイルを `root:root 0644` で作成します。この状態では API に接続せず、取り込み履歴や計測値を追加せずにハートビートを送ります。既存の設定は維持します。タイマーの配置後に `daily.env` がなくなっている場合、`apply-daily.sh` は何も変更せずエラーで終了します。設定を復元してから再実行してください。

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

設定は次の起動から反映されます。取り込みだけを無効にするには、ファイルを `UPTIMEROBOT_MONITOR_ID=none` の 1 行に戻します。

## 動作の確認

```bash
systemctl list-timers portfolio-daily.timer
sudo journalctl -u portfolio-daily@auto.service -n 50 --no-pager
sudo -u postgres psql -X -d portfolio -c "SELECT * FROM daily_availability ORDER BY target_date DESC LIMIT 7"
```

次回の起動時刻と Healthchecks.io の最終受信時刻を確認します。開始日当日は応答時間だけが保存され、最初の確定値は翌日 7:00 以降に作られます。停止秒数を UptimeRobot の同じ日付の記録と照合します。

## 手動の取り込み

自動実行と重ならない時間に、対象日をインスタンス名にして実行します。次は 7 日前の例です。

```bash
target="$(TZ=Asia/Tokyo date -d '7 days ago' +%F)"
sudo systemctl start "portfolio-daily@${target}.service"
sudo journalctl -u "portfolio-daily@${target}.service" -n 50 --no-pager
```

開始日以降で、30 日前から前日までを指定できます。前日分は 7:00 以降に実行します。成功済みの日はスキップします。手動実行は Slack 通知もハートビートも送らず、失敗すると終了コード 1 を返します。失敗したユニットは、毎朝の[日次ヘルスチェック](../updates/README.md)で通知されます。原因を確認した後、`sudo systemctl reset-failed "portfolio-daily@${target}.service"` で失敗の状態を解除します。

## 取り込めなかったとき

```bash
sudo -u postgres psql -X -d portfolio -c "SELECT target_date, event, failure_reason, occurred_at, job_version FROM daily_job_runs WHERE task='uptimerobot' ORDER BY daily_job_run_id DESC LIMIT 30"
sudo journalctl -u 'portfolio-daily@*.service' --since yesterday --no-pager
```

- `wrong_monitor` は監視先 URL とモニター ID、`not_measured` は対象日の監視状態と開始日を確認します。
- `credential_error` と `unauthorized` はキーの配置と権限を確認します。`rate_limited` は次の試行を待ちます。`timeout`、`network_error`、`http_error`、`invalid_response` は journal で通信エラー、HTTP ステータス、応答形式を確認します。
- `db_error` か `internal_error` の場合と、開始の履歴だけが残っている場合は、同じ時刻の PostgreSQL とサービスのログを調べます。`expired` の日は、自動取り込みの対象外です。原因を解消してから手動で取り込みます。
- 復旧の行がないダウンが UptimeRobot の記録から消えた場合は、`invalid_response` が続きます。復旧した時刻を確認し、DB のオーナー権限で `outage_events` に `recovered` の行を 1 件追加してから取り込みます。

## 止め方

Healthchecks.io のチェックを一時停止し、タイマーを無効にします。実行中のサービスがある場合は完了まで待ちます。

```bash
sudo systemctl disable --now portfolio-daily.timer
systemctl list-units --state=activating,active,deactivating,reloading 'portfolio-daily@*.service'
```

再開時は `sudo systemctl enable --now portfolio-daily.timer` を実行し、チェックを再開します。

## 戻し方

先に定期実行を止めます。以前のユニットに戻す場合は、対応する実行ファイルがあることを確認して、以前の `apply-daily.sh` で再適用します。日次ジョブを含まないバージョンに戻す間は停止したままにします。

取り込みを始める前であれば、DB も導入前に戻せます。

1. main で変更を revert します。
2. 3 テーブルと `uptimerobot` の履歴がすべて空であることを確認します。行がある場合は、ここで中止します。
3. オーナー権限の 1 つのトランザクションで、次を実行します。
   - `daily_availability`、`response_time_samples`、`outage_events` の順に削除する
   - `daily_job_runs_task_check` を [0008](../../../db/migrations/0008_create_daily_job_runs.sql) の定義に戻す
   - `schema_migrations` の 12〜15 の行を削除する
