# 本番 VM（portfolio-web）の調査用ログの送信

`portfolio-log-ship.timer` が毎分 45 秒に `portfolio-log-ship.service` を起動します。専用ユーザー `portfolio_logship` で動く `portfolio-log-ship.py` が、調査に使うログ、ハートビート、毎日の要約を IPv6・HTTPS で Cloud Logging に送信します。侵入者が VM の中のログを削除しても、直近 30 日分の調査用ログを VM の外で確認できるようにするための仕組みです。

IP アドレス、ユーザー名、プロジェクト ID、トークンなどの秘密情報はこのファイルに書きません。

## しくみ

1. 起動前の `ExecStartPre=+` で、`portfolio-log-token.py` が root 権限で GCE メタデータサーバーからアクセストークンとインスタンス情報を取得し、`/run/portfolio-log-ship/token.json`（所有者 `portfolio_logship`、モード `0400`）に保存します。既存のトークンの残り時間が 10 分以上あれば再取得しません。
2. `portfolio-log-ship.py` は `portfolio_logship`（補助グループ `systemd-journal`）で動き、VM の中に送信待ちのバッファファイルを作らず、journald と `/var/log/dpkg.log` の読み取り位置だけを `/var/lib/portfolio-log-ship/state.json` に保存します。
3. 送信に成功したとき（または HTTP 400 で個別の不正エントリだけを捨てたとき）にだけ位置を進めます。送信に失敗したときやトークンがないときは位置を変えずに終了コード 0 で終わり、次の分に同じ `insertId` で再送します。
4. 毎分の実行で `/proc/meminfo` から `MemAvailable` とスワップ使用量を記録し、日次ヘルスチェック（`portfolio-health.service`）と期限確認（`portfolio-cert-check.service`）の今日の結果がそろった後（または JST 9:00 以降）に、1 日 1 回 `portfolio-daily` を送ります。
5. 5 分ごとに `portfolio-heartbeat` を送ります。未送信のイベントが 30 分を超えた場合、または journal・`dpkg.log`・状態ファイルの読み書きに失敗した場合はハートビートを送りません。

## 送るものと送らないもの

journal の `MESSAGE` 本文をそのまま送ることはせず、送信元（`_COMM`・`_EXE`・`_UID`・`_SYSTEMD_UNIT`・`_TRANSPORT`・`_PID`）を検証したうえで、許可した項目だけを構造化して送ります。

### 送るもの

| ログ名 | 内容 |
|---|---|
| `portfolio-events` | `login`（`sshd`・`login`・`systemd-logind`。すべて `boot_id` を付与）、`sudo`（実行ユーザー・対象ユーザー・コマンドパス・成否のみ）、`file`（`portfolio-file-watch`。行末の照合結果 JSON から `type`・`check`・`package`・`since`・`accounts` を付与）、`package`（`/var/log/dpkg.log` の `install`・`upgrade`・`remove`・`purge`）、`deploy`（`portfolio-deploy` の結果とアーカイブの SHA-256）、`service`（systemd の失敗・起動失敗・再起動・OOM、および常駐サービスの起動・停止）、`oom`（カーネルの OOM kill）、`drop`（iptables の `portfolio-drop4`/`6`・`portfolio-meta4`/`6`）、`boot`（起動完了・シャットダウン開始） |
| `portfolio-heartbeat` | 5 分ごとの生存確認（ブート ID、稼働時間、送信の遅れ、捨てた件数、形式不一致件数、`login`・`file`・`package`・`deploy` ごとの形式不一致件数 `unparsed_by_kind`、欠損件数、セッション数） |
| `portfolio-daily` | 1 日 1 回の要約（日次ヘルスチェック・期限確認の件数と `[OK]`/`[要確認]`/`[NG]` の行、メモリ空きの最小値、スワップ使用量の最大値、ディスク使用率、送信イベント件数） |

### 送らないもの

- Nginx のログ、PostgreSQL のログ、API のログ
- `sudo` のコマンド引数、`PWD`、`ENV`
- `/var/log/apt/history.log`
- `iptables` ログの `MAC` 項目
- 日次ヘルスチェックの字下げした詳細行、URL、IPv4・IPv6 のアドレスと範囲、数字を含む 20 文字以上の英数字列（`[伏せ字]` に置換。切り詰める前に置換）
- `portfolio-log-ship` 自身のログと、Google ゲストエージェントのログ（事前に `disable-guest-agent-logging.sh` で無効化）

## 適用

1. ファイアウォール規則（[`../firewall/README.md`](../firewall/README.md)）を適用し、root 以外のプロセスからメタデータサーバーへの TCP 80・443 接続を拒否する規則を有効にします。
2. サービスアカウントを割り当てる前に、Google ゲストエージェントの Cloud Logging 送信を無効にします。

   ```bash
   sudo bash ~/server/log-ship/disable-guest-agent-logging.sh
   ```

3. Terraform（[`../../terraform/prod/README.md`](../../terraform/prod/README.md)）で `log_shipping_enabled = true` を適用し、VM にログ送信用のサービスアカウントを割り当てます。
4. 初回は `--init` を付けて `apply-log-ship.sh` を実行します（現在の位置から送信を開始し、過去のログは送りません）。

   ```bash
   sudo bash ~/server/log-ship/apply-log-ship.sh --init
   ```

2 回目からは `--init` を付けずに実行します。

```bash
sudo bash ~/server/log-ship/apply-log-ship.sh
```

## 動作の確認

```bash
systemctl list-timers portfolio-log-ship.timer
sudo stat -c '%U:%G %a' /run/portfolio-log-ship/token.json
sudo journalctl -u portfolio-log-ship.service -n 50 --no-pager
```

正常に送信できている間は、このサービスの journal には何も出力されません。Cloud Logging 側では `portfolio-events`、`portfolio-heartbeat`、`portfolio-daily` が届いていることを確認します。

テストは Linux 環境で root として実行します。実際の Cloud Logging には接続せず、`[::1]` のローカル HTTP サーバーと模擬の `journalctl` を使います。

```bash
sudo /usr/bin/python3 -B infra/server/log-ship/tests/test_log_ship.py
```

## 止まったときの調べ方

1. タイマーとサービスの実行結果、journal を確認します。

   ```bash
   systemctl status portfolio-log-ship.timer portfolio-log-ship.service --no-pager
   sudo journalctl -u portfolio-log-ship.service -n 50 --no-pager
   ```

2. 状態ファイルとトークンファイルの有無・権限を確認します（トークンの中身は表示しません）。

   ```bash
   sudo ls -la /var/lib/portfolio-log-ship/ /run/portfolio-log-ship/
   ```

3. 送信の失敗が続いている場合は、`state.json` の `send_failed` が `true` になっています。IPv6 の疎通や、Cloud Logging の書き込み割り当て上限、サービスアカウントの割り当てを確認します。
4. `state.json` が壊れている場合は終了コード 1 で止まります。原因を確認したうえで、壊れたファイルを退避してから `apply-log-ship.sh --init` で作り直します。

## 撤去

```bash
sudo systemctl disable --now portfolio-log-ship.timer
sudo rm -f /etc/systemd/system/portfolio-log-ship.timer /etc/systemd/system/portfolio-log-ship.service
sudo rm -f /usr/local/sbin/portfolio-log-ship.py /usr/local/sbin/portfolio-log-token.py
sudo rm -rf /var/lib/portfolio-log-ship /run/portfolio-log-ship
sudo systemctl daemon-reload
```
