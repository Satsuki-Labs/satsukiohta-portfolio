# 本番 VM（portfolio-web）の自動更新・再起動・日次ヘルスチェック手順

本番の VM（`portfolio-web`）で、夜間のセキュリティ更新、条件付きの自動再起動、および日次ヘルスチェックを行うための設定ファイルとスクリプトです。IP アドレス、ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- **セキュリティ更新（`unattended-upgrades`）**：イメージの既定設定を生かしつつ、パッケージリストの更新（`apt update`）を JST 02:00 ごろ、セキュリティ更新の適用を JST 03:00 ごろに実行します。朝の定期処理や JST 00:10 の再起動と重ねません。
- **条件付きの再起動（`portfolio-reboot.timer`）**：再起動が必要な日だけ、JST 00:10 に再起動します（条件を満たさない場合は翌日に持ち越します）。
- **日次ヘルスチェック（`portfolio-health.timer`）**：JST 07:20 に更新の実行・失敗、パッケージ状態、再起動待ち、タイマー、ファイアウォール、失敗ユニット、入っていない更新、前日の訪問者数、重要なファイルの変更の監視、Cloudflare の IP アドレスの一覧（違い）と取得・検証、使われていないシークレット、日次の取り込みを確認し、結果を journal に残します。Slack への通知と死活監視は [`../notify/README.md`](../notify/README.md) を参照してください。
  - 訪問者数は root から DB ロール `portfolio_health` で `visitor_counts` を参照します。前日（JST）の行があり、ハッシュ数が上限以内なら OK です。行がない場合、上限超過、DB 読み取り失敗は NG です。接続と SQL のタイムアウトはそれぞれ 5 秒です。
  - [重要なファイルの変更の監視](../file-watch/README.md)は、`portfolio-file-watch.timer` が active で、最後に成功した走査が 10 分以内なら OK です。どちらかを満たさなければ NG です。VM の起動から 10 分以内で、最後の成功が 10 分以上前のときは要確認になります。監視を配置していない VM では NG になるので、先に監視を配置します。
  - 入っていない更新は、件数と名前を、セキュリティ更新、`noble-updates`、Ubuntu 以外のリポジトリ（Tailscale など）に分けて出します。1 件でもあれば要確認です。扱いは「[入っていない更新が出たとき](#入っていない更新が出たとき)」を参照してください。
  - Cloudflare の IP アドレスの一覧は、`portfolio-cloudflare-ips.py` が「Cloudflare の IP アドレスの一覧」（公開されている一覧、ipset、保存ファイル、Nginx の設定の違い）と「Cloudflare の IP アドレスの一覧の取得」（取得と検証の結果）の 2 つの項目に分けて出力します。前者は、違いがあるか VM の設定を読み取れなければ NG、公開されている一覧と比べられなければ要確認です。後者は、検証に通らなければ NG、取得できなければ、最後の成功から 36 時間未満なら要確認、36 時間以上なら NG です。直し方は [`../firewall/README.md`](../firewall/README.md) の手順 7 を参照してください。
  - 使われていないシークレットは、`/etc/credstore/` の直下にあって、`/etc/systemd/system/` のどのユニットの `LoadCredential=` にも書かれていないものです。あれば要確認です。ファイルの中身は開きません。扱いは「[使われていないシークレットが出たとき](#使われていないシークレットが出たとき)」を参照してください。
  - 日次の取り込みは、`portfolio-import-status.py` が `/etc/portfolio/daily.env` を読み、root から DB ロール `portfolio_health` で `daily_job_runs` を参照して、前日（JST）の日次ジョブの結果を確認します。取り込めなかった日があれば要確認です。日次ジョブが動いた記録がないとき、自動の取り込みの期間（7 日）を過ぎて手動での取り込みが必要な日があるとき（対象日から 30 日、Nginx のログは 27 日まで）、`daily.env` か DB を読めないときは NG です。`daily.env` を前日の 10:00（JST）以降に変更した場合は、記録がないだけなら要確認です。対処は[日次ジョブの手順](../daily/README.md#取り込めなかったとき)を参照してください。日次ジョブが同じ内容を通知するため、この項目は Slack に送りません。この項目だけが NG のときは、`portfolio-health.sh` の終了コードも 0 です。
  - 確認する対象は変更しません。記録するのは、Cloudflare の一覧を最後に取得できた時刻（`/var/lib/portfolio-health/cloudflare-ips-last-success` の更新日時）だけです。

VM のタイムゾーンは `Etc/UTC` のまま変更せず、systemd タイマーに `Asia/Tokyo` を指定して JST で動作させます。

## ファイル一覧

- `52portfolio-unattended-upgrades`：unattended-upgrades 用の追加設定（`/etc/apt/apt.conf.d/` に配置。自動再起動の無効化、syslog/journal 出力の有効化、パッケージリストの取得失敗をエラーとして扱う設定のみ）
- `apt-daily.timer.d/portfolio.conf`：`apt-daily.timer` の時刻を JST 02:00（最大 30 分のランダム遅延）に変更する drop-in
- `apt-daily-upgrade.timer.d/portfolio.conf`：`apt-daily-upgrade.timer` の時刻を JST 03:00（最大 30 分のランダム遅延）に変更する drop-in
- `portfolio-reboot.sh`：再起動の条件を確認して必要時のみ再起動するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-reboot.service`：`portfolio-reboot.sh` を実行する oneshot ユニット（`/etc/systemd/system/` に配置）
- `portfolio-reboot.timer`：毎日 JST 00:10 に `portfolio-reboot.service` を動かすタイマー（`/etc/systemd/system/` に配置）
- `portfolio-health.sh`：VM の状態を確認し結果を出力するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-import-status.py`：`portfolio-health.sh` が、日次ジョブの前日の実行結果と手動での取り込みが必要な日の確認に使うプログラム（`/usr/local/sbin/` に配置）
- `tests/test_import_status.py`：`portfolio-import-status.py` のテスト（配置しません。Linux で root として実物の PostgreSQL に対して実行します。CI でも実行します）
- [`../firewall/portfolio-cloudflare-ips.py`](../firewall/README.md)：`portfolio-health.sh` が、Cloudflare の IP アドレスの一覧の照合に使うプログラム（`/usr/local/sbin/` に配置）
- `portfolio-health.service`：`portfolio-health.sh` を実行する oneshot ユニット（`/etc/systemd/system/` に配置）
- `portfolio-health.timer`：毎日 JST 07:20 に `portfolio-health.service` を動かすタイマー（`/etc/systemd/system/` に配置）
- `apply-updates.sh`：上記 11 ファイルを配置し、タイマーの反映と確認を行うスクリプト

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

## 入っていない更新が出たとき

通知に出る名前は、分類ごとに 10 個までです。すべての名前は `apt list --upgradable` で確認します。

| 分類 | 扱い |
|---|---|
| セキュリティ更新 | 自動更新（JST 03:00 ごろ）で入ります。2 日続けて同じ名前が残るときは、`/var/log/unattended-upgrades/unattended-upgrades.log` で、入らなかった理由を確認します |
| `noble-updates` | 自動更新の対象ではありません（対象は Ubuntu の既定の `noble` と `noble-security`）。手で適用するまで残ります |
| Ubuntu 以外 | 自動更新の対象ではありません。Tailscale は、Tailscale 自身の自動更新で上がります。ほかは、手で適用するまで残ります |

### 手で適用する

更新でサービスが再起動されることがあるので、朝のジョブが動く 07:00〜10:45 と、日付の変わり目と再起動に重なる 00:00〜00:15（どちらも JST）を避けます。

1. パッケージリストを更新します。

   ```bash
   sudo apt-get update
   ```

2. 何が入るかを確認します。`--simulate` を付けているので、実際には何も変更しません。`Inst` で始まる行が入るもので、想定したパッケージだけであることを確認します。`Remv` で始まる行は削除されるものなので、1 行でもあれば適用せずに理由を調べます。

   ```bash
   sudo apt-get install --only-upgrade --simulate <名前>
   ```

3. `--simulate` を外して適用します。

   ```bash
   sudo apt-get install --only-upgrade <名前>
   ```

4. 日次ヘルスチェックを手で実行し、適用した名前が「入っていない更新」から消えたことと、`[NG]` がないことを確認します。

   ```bash
   sudo systemctl start portfolio-health.service
   sudo journalctl -u portfolio-health.service -n 30 --no-pager
   ```

- 再起動が必要になったときは、「再起動待ち」が要確認になり、次の 00:10 に自動で再起動します（「[再起動が持ち越される 4 つの場合](#再起動が持ち越される-4-つの場合)」に当てはまる日は持ち越します）。
- 更新で[監視の対象](../file-watch/README.md#対象の一覧)のファイルが変わると、1〜2 分後に、重要なファイルの変更の通知が届きます。対象は `/etc/` の全体ではなく、`/etc/systemd/system/`、`/etc/nginx/`、`/etc/postgresql/`、`/etc/pam.d/`、`/etc/apt/apt.conf.d/`、`/etc/update-motd.d/`、`/etc/passwd`、`/usr/local/sbin/` などです。通知の時刻とファイルが、適用した更新と合っていることを `/var/log/apt/history.log` で確認します。

## 使われていないシークレットが出たとき

「使われていないシークレット」に出た名前は、次の順に片付けます。先に削除すると、値が有効なまま、どこで発行したものかを追えなくなります。

1. どのユニットも使っていないことを確かめます。`<名前>` は、通知に出た名前に置き換えます。何も表示されないか、コメントの行だけなら、使われていません。

   ```bash
   sudo grep -rnF -- '<名前>' /etc/systemd/system/ /usr/local/sbin/
   ```

   これから使うために先に配置したもの（ユニットをまだ配置していないもの）であれば、削除せずにユニットを配置します。

2. 発行元（Cloudflare、Healthchecks.io、Oracle Cloud など）で、値を失効させます。名前と発行元の対応は [`../notify/README.md`](../notify/README.md) の「秘密情報の一覧」にあります。
3. VM から削除します。

   ```bash
   sudo rm -i -- '/etc/credstore/<名前>'
   ```

- `.tmp.` で始まる名前は、`put-credential.sh` が途中で強制終了されたときに残った一時ファイルです。使用中のシークレットと同じ値が入っていることがあるので、失効させる前に、`sudo cmp -s '/etc/credstore/<一時ファイル>' '/etc/credstore/<使用中の名前>' && echo 同じ` で比べます（値は表示されません）。使用中の値と同じなら、失効させずに一時ファイルだけを削除します。
- 名前に含まれる、英数字と `.`・`_`・`-` のほかの文字は、`?` に置き換えて表示します。元の名前は `sudo ls -lA /etc/credstore/` で確認します。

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
sudo rm -f /usr/local/sbin/portfolio-reboot.sh /usr/local/sbin/portfolio-health.sh /usr/local/sbin/portfolio-cloudflare-ips.py /usr/local/sbin/portfolio-import-status.py
sudo rm -rf /var/lib/portfolio-health
sudo rm -f /etc/systemd/system/apt-daily.timer.d/portfolio.conf /etc/systemd/system/apt-daily-upgrade.timer.d/portfolio.conf
sudo rmdir --ignore-fail-on-non-empty /etc/systemd/system/apt-daily.timer.d /etc/systemd/system/apt-daily-upgrade.timer.d
sudo rm -f /etc/apt/apt.conf.d/52portfolio-unattended-upgrades
sudo systemctl daemon-reload
sudo systemctl restart apt-daily.timer apt-daily-upgrade.timer
```
