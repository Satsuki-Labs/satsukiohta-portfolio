# 本番 VM（portfolio-web）の使用率の取得

`portfolio-metrics.timer` が毎分 0 秒に `portfolio-metrics.service` を起動します。専用ユーザー `portfolio_metrics` で動く `portfolio-metrics` が、VM の CPU、メモリ、ディスクの使用率とロードアベレージを読み取り、DB の `resource_usage_samples` テーブルに 1 行追加します。ディスクの使用率が高くなったときは Slack に通知します。

実行ファイルは API と同じアーカイブに入っていて、[デプロイジョブ](../deploy/README.md)が `/opt/portfolio/current/bin/portfolio-metrics` に配置します。計算式は [`cmd/metrics/`](../../../cmd/metrics/)、カラムは [`db/migrations/`](../../../db/migrations/) の `0006_create_resource_usage_samples.sql` にあります。

## 処理の流れ

1. `/proc` とルートのファイルシステムから、現在の値を読み取ります。
2. CPU の使用率は、前回の実行からの累積値の差で計算します。前回の値は `/run/portfolio-metrics/state.json` に保存しています。
3. DB に 1 行追加します。接続できないときは、10 秒までリトライします。次の場合は行を追加せず、現在の値の保存だけを行って、成功として扱います。
   - 前回の値がない（VM の起動直後など）
   - 前回の実行から 90 秒を超えている
   - 累積値が減っているなど、差から使用率を計算できない

   前回の実行から 30 秒未満の場合も行を追加しません。このときは現在の値を保存せず、次の定期実行で 1 分の平均を計算できるよう、前回の値を残します。
4. ディスクの使用率が 80% 以上になると 1 回、その後 75% 未満に下がると 1 回、Slack に通知します。DB に追加できなかったときも通知します。通知に失敗したときは、次の実行でもう一度送ります。
5. すべて成功したときだけ、Healthchecks.io にハートビートを送ります。失敗したときは、原因を journal に出力して終了コード 1 で終わります。

通知とハートビートは、合わせて 35 秒でタイムアウトします。Slack に届いた直後にタイムアウトすると、次の実行で同じ通知がもう一度届きます。ディスクの使用率が高いまま VM を再起動したときも、もう一度届きます。

## 準備

1. [VM の初期設定の手順 1](../base/README.md) と同じ方法で、`infra/server/` と `db/` を VM のホームディレクトリにコピーします。VM で [PostgreSQL](../postgres/README.md) と[通知](../notify/README.md)を設定し、[マイグレーション](../../../db/README.md)を 0006 まで適用します。
2. `portfolio-metrics` を含むバージョンが適用されていることを確認します。

   ```bash
   ls -l /opt/portfolio/current/bin/portfolio-metrics
   ```

3. Healthchecks.io に名前 `portfolio-web metrics`、Period 1 分、Grace 15 分のチェックを作成します。VM で次を実行し、入力を求められたら Ping URL を貼り付けます。Slack の `slack-relay-url` と `slack-relay-key` は既存のものを使います。

   ```bash
   sudo bash ~/server/notify/put-credential.sh hc-ping-metrics
   sudo bash ~/server/notify/put-credential.sh --list
   ```

## 適用

```bash
sudo bash ~/server/metrics/apply-metrics.sh
```

動いているタイマーを止め、前提を確認してから、ユーザーを作り、ユニットとタイマーを `/etc/systemd/system/` に配置します。続けてサービスを 1 回実行し、成功した場合だけタイマーを有効にして、行が追加されるまで最大 180 秒待ちます。

前提の確認で `[NG]` になった場合は、何も変更せず、動いていたタイマーを再開します。その後で `[NG]` になった場合は、タイマーが無効になります。画面のメッセージとログで原因を確認し、修正後に再実行します。

## 動作の確認

```bash
systemctl list-timers portfolio-metrics.timer
sudo -u postgres psql -d portfolio -c 'SELECT * FROM resource_usage_samples ORDER BY sampled_at DESC LIMIT 5'
sudo journalctl -u portfolio-metrics.service -n 50 --no-pager
```

1 分ごとに行が増え、Healthchecks.io のチェックが up になっていることを確認します。正常に終わった回は、このサービスのログに何も出力されません。

## ディスクの使用率が高いとき

Slack に通知が届いたら、使用量の多いディレクトリを調べます。

```bash
df -h /
sudo du -xh --max-depth=2 / | sort -h | tail -20
sudo journalctl --disk-usage
sudo ls -la /opt/portfolio/releases/ /var/log/nginx/
```

- パッケージのキャッシュは `sudo apt-get clean`、journal は `sudo journalctl --vacuum-size=200M` で減らせます。journal は古いログから削除されるので、必要なログは先に保存します。
- `/var/lib/postgresql/` の中のファイルは直接削除しません。特に `pg_wal` を削除すると、DB を起動できなくなります。
- `/opt/portfolio/releases/` の中は手で削除しません。古いバージョンはデプロイジョブが削除し、3 つだけ残します。最新のディレクトリを削除すると、ロールバック前のバージョンが自動で再適用されることがあります。

使用率が 75% 未満に下がると、もう一度通知が届きます。80% 以上の通知の後、75% 未満に下がる前に VM を再起動すると、通知の状態が消えます。起動したときに 80% 未満なら、下がったことの通知は届きません。

## 止め方

```bash
sudo systemctl disable --now portfolio-metrics.timer
```

ハートビートも止まるので、Healthchecks.io のチェックを **Pause** にします。止めている間の使用率は、後から取得できません。保存済みの行は残ります。再開するときは次を実行します。

```bash
sudo systemctl enable --now portfolio-metrics.timer
```

## 戻し方

プログラムの変更は、main で revert して新しいバージョンとして公開します。急ぐ場合は[手動のロールバック](../deploy/README.md#手動のロールバック)で戻します。API も同じバージョンに戻ります。`portfolio-metrics` を含まないバージョンにロールバックすると、サービスが毎分失敗し、ハートビートが止まります。含むバージョンに切り替えるまで、「[止め方](#止め方)」の手順で止めておきます。

ユニットの変更を戻す場合は、手元の PC で以前の commit を checkout し、`infra/server/` を VM にコピーし直してから、`apply-metrics.sh` を実行します。
