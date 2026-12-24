# 本番 VM（portfolio-web）の自動更新・再起動・日次ヘルスチェック手順

本番の VM（`portfolio-web`）で、夜間のセキュリティ更新、条件付きの自動再起動、および日次ヘルスチェックを行うための設定ファイルとスクリプトです。IP アドレス、ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- **セキュリティ更新（`unattended-upgrades`）**：イメージの既定設定を生かしつつ、パッケージリストの更新（`apt update`）を JST 02:00 ごろ、セキュリティ更新の適用を JST 03:00 ごろに実行します。朝の定期処理や JST 00:10 の再起動と重ねません。
- **条件付きの再起動（`portfolio-reboot.timer`）**：再起動が必要な日だけ、JST 00:10 に再起動します（条件を満たさない場合は翌日に持ち越します）。
- **日次ヘルスチェック（`portfolio-health.timer`）**：JST 07:20 に更新の実行・失敗、パッケージ状態、再起動待ち、タイマー、ファイアウォール、失敗ユニット、対象外の保留更新、前日の訪問者数、重要なファイルの変更の監視を確認し、結果を journal に残します。Slack への通知と死活監視は [`../notify/README.md`](../notify/README.md) を参照してください。
  - 訪問者数は root から DB ロール `portfolio_health` で `visitor_counts` を参照します。前日（JST）の行があり、ハッシュ数が上限以内なら OK です。行がない場合、上限超過、DB 読み取り失敗は NG です。接続と SQL のタイムアウトはそれぞれ 5 秒です。
  - [重要なファイルの変更の監視](../file-watch/README.md)は、`portfolio-file-watch.timer` が active で、最後に成功した走査が 10 分以内なら OK です。どちらかを満たさなければ NG です。VM の起動から 10 分以内で、最後の成功が 10 分以上前のときは要確認になります。監視を配置していない VM では NG になるので、先に監視を配置します。

VM のタイムゾーンは `Etc/UTC` のまま変更せず、systemd タイマーに `Asia/Tokyo` を指定して JST で動作させます。

## ファイル一覧

- `52portfolio-unattended-upgrades`：unattended-upgrades 用の追加設定（`/etc/apt/apt.conf.d/` に配置。自動再起動の無効化、syslog/journal 出力の有効化、パッケージリストの取得失敗をエラーとして扱う設定のみ）
- `apt-daily.timer.d/portfolio.conf`：`apt-daily.timer` の時刻を JST 02:00（最大 30 分のランダム遅延）に変更する drop-in
- `apt-daily-upgrade.timer.d/portfolio.conf`：`apt-daily-upgrade.timer` の時刻を JST 03:00（最大 30 分のランダム遅延）に変更する drop-in
- `portfolio-reboot.sh`：再起動の条件を確認して必要時のみ再起動するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-reboot.service`：`portfolio-reboot.sh` を実行する oneshot ユニット（`/etc/systemd/system/` に配置）
- `portfolio-reboot.timer`：毎日 JST 00:10 に `portfolio-reboot.service` を動かすタイマー（`/etc/systemd/system/` に配置）
- `portfolio-health.sh`：VM の状態を読み取り専用で確認し結果を出力するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-health.service`：`portfolio-health.sh` を実行する oneshot ユニット（`/etc/systemd/system/` に配置）
- `portfolio-health.timer`：毎日 JST 07:20 に `portfolio-health.service` を動かすタイマー（`/etc/systemd/system/` に配置）
- `apply-updates.sh`：上記 9 ファイルを配置し、タイマーの反映と確認を行うスクリプト

## 実行時刻の一覧

| 処理 | ユニット | JST | UTC | 備考 |
|---|---|---|---|---|
| パッケージリストの更新 | `apt-daily.timer` | 02:00（+ 最大 30 分） | 17:00（+ 最大 30 分） | `Persistent=true`（既定） |
| セキュリティ更新の適用 | `apt-daily-upgrade.timer` | 03:00（+ 最大 30 分） | 18:00（+ 最大 30 分） | `Persistent=true`（既定） |
| 条件付き再起動 | `portfolio-reboot.timer` | 00:10 | 15:10 | `Persistent=` なし（逃した分を昼に実行しない） |
| 日次ヘルスチェック | `portfolio-health.timer` | 07:20 | 22:20 | `Persistent=true` |

## 実行手順

### 1. VM にコピーする

手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）にコピーします（`scp` の接続方法は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。

リポジトリのスクリプトは実行権限なしで管理しているため、VM に SSH でログインして実行権限を付けます。

```bash
chmod +x ~/server/updates/*.sh
```

### 2. `apply-updates.sh` を実行する

`sudo` で実行します。何度実行しても同じ結果になります。イメージの前提（`/etc/apt/apt.conf.d/20auto-upgrades` に `APT::Periodic::Unattended-Upgrade "1";` があることなど）を満たさない場合は何も変更せずに終了します。

```bash
sudo ~/server/updates/apply-updates.sh
```

- 適用から 30 分ほどの間に、パッケージリストの更新とセキュリティ更新が 1 回ずつ実行されることがあります（タイマーの時刻を変えて起動し直すと、実行されなかった分として扱われるため）。
- 出力の `apt-config dump`、`TimersCalendar`、4 つのタイマーの `active` 状態、`portfolio-reboot.sh --dry-run` がすべて `[OK]` であることを確認します。
- 末尾に表示される `portfolio-health.sh` の出力は VM の現在状態の確認であり、`apply-updates.sh` 自体の `OK / NG` 数には含まれません。

## 動作確認

配置後に動作を手動で確認する場合は、以下を実行します。

- 再起動の判断を試す（実際には再起動しません）：

```bash
sudo /usr/local/sbin/portfolio-reboot.sh --dry-run
```

- 日次ヘルスチェックを手動で実行し、journal の出力を確認する：

```bash
sudo systemctl start portfolio-health.service
sudo journalctl -u portfolio-health.service -n 30 --no-pager
```

- セキュリティ更新のドライラン（実際にはパッケージをインストールしません）：

```bash
sudo unattended-upgrade --dry-run -v
```

## 再起動が持ち越される 4 つの場合

`portfolio-reboot.sh` は上から順に次を確認し、1 つでも当てはまれば再起動せずに終了コード `0` で終了します。

1. `/run/reboot-required` が存在しない（再起動が不要）。
2. 起動してから 1 時間（3600 秒）たっていない（連続した再起動を防ぐため）。
3. `portfolio-rollback-*.timer` が動いている（設定変更の確認中に再起動してロールバック機構が消えるのを防ぐため）。
4. `/run/portfolio-visits/` が存在し、その中に今日（JST）の日付（`YYYY-MM-DD`）で始まらないファイルが 1 つでもある（前日までの訪問者数の書き出しが終わっていないため）。

## 戻し方

SSH 接続に影響する変更はないため、自動ロールバックは使いません。設定を元に戻す場合は次の順に実行します。

```bash
sudo systemctl disable --now portfolio-reboot.timer portfolio-health.timer
sudo rm -f /etc/systemd/system/portfolio-reboot.timer /etc/systemd/system/portfolio-reboot.service /etc/systemd/system/portfolio-health.timer /etc/systemd/system/portfolio-health.service
sudo rm -f /usr/local/sbin/portfolio-reboot.sh /usr/local/sbin/portfolio-health.sh
sudo rm -f /etc/systemd/system/apt-daily.timer.d/portfolio.conf /etc/systemd/system/apt-daily-upgrade.timer.d/portfolio.conf
sudo rmdir --ignore-fail-on-non-empty /etc/systemd/system/apt-daily.timer.d /etc/systemd/system/apt-daily-upgrade.timer.d
sudo rm -f /etc/apt/apt.conf.d/52portfolio-unattended-upgrades
sudo systemctl daemon-reload
sudo systemctl restart apt-daily.timer apt-daily-upgrade.timer
```
