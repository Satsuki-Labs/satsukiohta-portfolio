# 空の本番 VM（portfolio-web）の構築コマンド

空の Ubuntu 24.04 の本番 VM（`portfolio-web`）に、`infra/server/` の適用スクリプトと `db/migrate.sh` を決まった順番で実行し、配信を再開できる状態まで構築するコマンドです。個々の設定処理は書き写さず、各ディレクトリの適用スクリプトをそのまま呼び出します。

## いつ使うか

**空の VM の初期構築・再構築のときにだけ使います。**

- すでに稼働している VM や、このコマンドを使わずに構築した VM（`/var/lib/portfolio-rebuild/` がない状態で `/etc/portfolio`・`/opt/portfolio`・`/var/lib/portfolio`・`/etc/systemd/system/portfolio-*`・`/etc/postgresql` のいずれかがある VM）では、何も変更せずに終了コード `2` で終了します。
- すでにこのコマンドで構築が終わっている VM（`/var/lib/portfolio-rebuild/completed` がある VM）では、何も変更せずに終了コード `0` で終了します。
- 動いている VM に個別の設定を適用し直すときは、対象ディレクトリの README の手順どおりに、該当する `apply-*.sh` だけを実行してください。

## 所要時間

検証用 VM（メモリ 1GB）で、コマンドが動いている時間は合計で約 4 分でした。長いのは、OS の更新（約 1〜2 分）と、使用率の行が追加されるのを待つ時間（最長約 1 分）です。人の準備の時間は含みません。本番環境の VM は CPU が遅いので、これより長くかかる見込みです。

## ファイル一覧

| ファイル | 実行場所 | 役割 |
|---|---|---|
| `make-bundle.sh` | 手元の PC（Git Bash） | VM に渡す `server/` と `db/` を 1 つの tar にまとめる |
| `rebuild.sh` | 本番 VM（`sudo bash` で実行） | 決まった順番で構築を実行・再開する（`--status` で進捗確認） |
| `tests/test-steps.sh` | PC / CI | `infra/server/` の全 `apply-*.sh`・`setup-*.sh` が `rebuild.sh` から呼ばれていることと構文を確認する |

## 使い方

ここでは VM の中の構築に必要な手順だけを書きます。

### 1. 手元の PC（Git Bash）で tar を作る

リポジトリのルートで、追跡しているファイルに未コミットの変更がないことを確認してから実行します。`main` の最新をチェックアウトし、`git fetch` で公開中のリリースの commit を手元に取得しておきます。

```bash
bash infra/server/rebuild/make-bundle.sh "$HOME/Downloads/portfolio-rebuild.tar"
```

`make-bundle.sh` は次のファイルを 1 つの tar にまとめます（リポジトリの中にはファイルを作りません）。

- `server/`：HEAD の `infra/server/`、`cmd/deploy` をビルドした `server/deploy/portfolio-deploy`、`https://www.cloudflare.com/ips-v6` から取得・検証した `server/rebuild/cloudflare-ips-v6.txt`
- `db/`：HEAD の `db/`（ただし `db/migrations/` は `latest.json` が指す公開中のリリースの commit のものだけ）

最後に、`infra/server/` の commit、公開中のリリースの番号と commit、マイグレーションの最大番号、および VM へ送って展開するコマンドが表示されます。

### 2. tar を VM に送って展開する

手元の PC の Git Bash から、`make-bundle.sh` が表示したコマンドで VM のホームディレクトリに展開します。`--recursive-unlink` により、以前に展開した古い `server/` や `db/` のファイルを残さず置き換えます。

```bash
/c/Windows/System32/OpenSSH/ssh.exe <ユーザー名>@portfolio-web 'tar x --recursive-unlink --no-same-owner -C ~' < "$HOME/Downloads/portfolio-rebuild.tar"
```

### 3. VM で構築を実行する

VM に SSH でログインし、`sudo bash` で実行します。

```bash
sudo bash ~/server/rebuild/rebuild.sh
```

進捗だけを確認したいときは `--status` を付けます（読み取り専用で、状態ディレクトリも作りません）。

```bash
sudo bash ~/server/rebuild/rebuild.sh --status
```

### 4. 止まったときにすること

人の操作が必要な箇所で 2 回停止します。

#### 1 回目：終了コード `10`（`sshd` と `firewall` の確定待ち）

`sshd` と `firewall` を適用した直後に停止します。それぞれ 10 分後に設定を元に戻す自動ロールバックタイマーが動いています。

- 10 分以内に、**新しい SSH 接続**（既存の接続や多重化セッションの再利用ではない新しい接続）を開き、同じコマンドをもう一度実行します。
- 適用後に新しく開始された SSH 接続から実行すると、自動で `lib/confirm-change.sh` が実行されて確定し、次の手順（`cloudflare-ips`）へ進みます。
- 適用前からの接続や、シリアルコンソールなど SSH 以外の端末から実行した場合は確定せず、再び終了コード `10` で停止します。
- 10 分を過ぎて自動ロールバックが動いたあとに実行すると、`sshd` や `firewall` を最初から適用し直します。

#### 2 回目：終了コード `20`（`prepare` の準備待ち）

PostgreSQL の適用と Origin CA 秘密鍵・CSR の作成が終わった時点で、`prepare` が足りないもの・誤っているものをすべて一覧表示して停止します。`origin.crt` がまだない場合は、Cloudflare に貼り付ける CSR も画面に表示されます。

次をそろえてから、同じコマンド（`sudo bash ~/server/rebuild/rebuild.sh`）をもう一度実行します。

1. **シークレットの配置**：`sudo bash ~/server/notify/put-credential.sh <名前>` で必要なシークレットをすべて配置し、`sudo bash ~/server/notify/put-credential.sh --list` で全項目が `あり（root:root 0600）`、`同じ中身: なし` になるようにします。値の取得方法は[通知の README](../notify/README.md#秘密情報の一覧)にあります。
2. **入力ファイルの配置**：`~/rebuild-input/` に[入力のファイル](#入力のファイル)をすべて置きます（シンボリックリンク不可）。
3. **DB のリストア**：[バックアップとリストアの手順](../backup/README.md#リストア)に従い、手元の PC でバックアップを復号して VM の `restore-db.sh` に流し込みます。このとき `decrypt-backup.sh --recipient-out <ファイル>` を使うと、復号と同時に公開鍵ファイル（`backup-recipient.txt`）も作れるため、秘密鍵の貼り付けを 1 回で済ませられます。

`prepare` と `inputs` は完了記録を残さず毎回実行されるため、入力ファイルを直して再実行すれば反映されます。

### 5. 構築完了後に人がすること

終了コード `0` で構築が完了したら、次を行います。

- 最後の `finish` で表示された `portfolio-health.sh` の `[NG]`・`[要確認]` の内容を確認する（前日より古いバックアップから戻した場合、前日の訪問者数がないため `[NG]` が出る）。
- 一時停止していた Healthchecks.io のチェックを再開する。
- 公開鍵を新しく配置したため、その日のうちに[リストアできることの確認](../backup/README.md#リストアできることの確認)を行う。
- `rsyslog` を止める前に作られた古いログのファイルを削除する。手順は [`infra/server/base/README.md`](../base/README.md) の「古いログのファイルの削除（手動）」のとおり。

## 終了コード

| 値 | 意味 |
|---|---|
| `0` | 構築が終わった。または、すでに構築が終わっている |
| `1` | 手順の途中で失敗した（または強制終了・再起動で終了コードの記録がない） |
| `2` | 何も変えずに終了した（引数の誤り、構築対象ではない VM、`SUDO_USER` が未設定・`root` など） |
| `10` | `sshd`・`firewall` の確定待ち。10 分以内に新しい SSH 接続から同じコマンドを実行する |
| `20` | 人の準備待ち。表示された不足・誤りをそろえてから同じコマンドを実行する |

## 手順の一覧

この順番で実行します。1 つ終わるごとに `/var/lib/portfolio-rebuild/done/<手順名>` に記録し、次の実行では `済み` と表示して飛ばします（`prepare` と `inputs` は毎回実行）。

| 番号 | 名前 | 内容 |
|---|---|---|
| 1 | `first-boot` | `base/check-first-boot.sh` で初回起動状態を確認する |
| 2 | `guest-agent` | `log-ship/disable-guest-agent-logging.sh` でゲストエージェントのログ送信を無効化する |
| 3 | `ipset` | `dpkg --configure -a`、`apt-get update`、`ipset` のインストール（ロック待ちは最大 10 分再試行） |
| 4 | `sshd` | `base/setup-sshd.sh` を適用する（確定は `firewall` 後とまとめて行う） |
| 5 | `zram` | `base/setup-zram.sh` で zram スワップを設定する |
| 6 | `limits` | `base/apply-limits.sh` で journald と `tailscaled` の OOM 保護を適用し、`base/apply-rsyslog-off.sh` で `rsyslog` を止める |
| 7 | `firewall` | `firewall/apply-firewall.sh` を適用する。`sshd` と `firewall` が両方確定していなければ終了コード `10` で停止 |
| 8 | `cloudflare-ips` | `server/rebuild/cloudflare-ips-v6.txt` と `portfolio-cloudflare-ips.py fetch` の出力を集合として照合し、一致したら `update-cloudflare-ipset.sh --apply <SHA-256>` で反映する |
| 9 | `packages` | `nginx`、`postgresql-16`、`age` をインストールする（ロック待ちは最大 10 分再試行） |
| 10 | `postgres` | `postgres/apply-postgres.sh` で PostgreSQL 設定を適用する |
| 11 | `origin-key` | `/etc/ssl/portfolio/origin.key` がなければ `nginx/make-origin-csr.sh` を実行し、CSR 部分だけを `/var/lib/portfolio-rebuild/origin.csr` に保存する（鍵があって CSR がない場合は既存の鍵から CSR を作り直す） |
| 12 | `prepare` | シークレット・証明書・設定ファイル・DB の準備をすべて検査する（不足・誤りがあれば終了コード `20`、毎回実行） |
| 13 | `inputs` | `~/rebuild-input/` の各ファイルを配置する（中身と権限が同じなら書き換えない、毎回実行） |
| 14 | `migrate` | `db/migrate.sh` でロールと公開中リリース分の未適用マイグレーションを適用する |
| 15 | `nginx` | `nginx/apply-nginx.sh --verify-client on` で Nginx と証明書期限監視を適用する |
| 16 | `nginx-hardening` | `nginx/apply-nginx-hardening.sh` で Nginx の systemd ハードニングを適用する |
| 17 | `updates` | `updates/apply-updates.sh` で自動更新・再起動・ヘルスチェックを適用する |
| 18 | `os-upgrade` | `apt-daily.service` と `apt-daily-upgrade.service` を順に起動し完了まで待つ |
| 19 | `notify` | `notify/apply-notify.sh --no-run` で通知スクリプトと drop-in を配置する |
| 20 | `backup` | `backup/apply-backup.sh` で DB バックアップジョブを適用する |
| 21 | `api` | `api/apply-api.sh` で API ユニットを配置する |
| 22 | `deploy` | `deploy/apply-deploy.sh` を実行し、`/opt/portfolio/current` の存在と `portfolio-api.service` が active であることを確認する |
| 23 | `metrics` | `metrics/apply-metrics.sh` で使用率取得ジョブを適用する |
| 24 | `daily` | `daily/apply-daily.sh` で日次ジョブを適用する |
| 25 | `log-ship` | メタデータサーバーのサービスアカウント一覧が空なら未適用として飛ばし、あれば `log-ship/apply-log-ship.sh --init` を実行する |
| 26 | `file-watch` | `file-watch/apply-file-watch.sh --init` で重要ファイル変更監視を適用する（基準作成後に中断していた場合もそのまま続行） |
| 27 | `finish` | 各タイマー（active / enabled）と `portfolio-cert-check.service` を確認し、`portfolio-health.sh` の `[NG]`・`[要確認]` を表示して `completed` を作成する |

## 入力のファイル

`~/`（`SUDO_USER` のホームディレクトリ）の `rebuild-input/` に配置します。いずれも通常のファイルで置くこと（シンボリックリンクは誤りとして拒否します）。

| `~/rebuild-input/` のファイル | 配置先（すべて `root:root 0644`） | `prepare` での条件 |
|---|---|---|
| `origin.crt` | `/etc/ssl/portfolio/origin.crt`（ディレクトリは `0700`） | 証明書として読め、`/etc/ssl/portfolio/origin.key` と公開鍵が一致し、期限切れでない |
| `aop-ca.crt`（[作り方](../nginx/README.md)） | `/etc/nginx/portfolio/aop-ca.crt` | 証明書として読める |
| `aop-client.crt` | `/etc/nginx/portfolio/aop-client.crt` | `aop-ca.crt` で検証でき、期限切れでない |
| `backup-recipient.txt` | `/etc/portfolio/backup-recipient.txt` | `age1` で始まる X25519 の公開鍵 1 行のみ（`portfolio-backup.sh` と同じ形式） |
| `expires-backup-write-url` | `/etc/portfolio/expires.d/backup-write-url` | 実在する `YYYY-MM-DD` 1 行のみで、今日（UTC）より後 |
| `expires-honeypot-read-url` | `/etc/portfolio/expires.d/honeypot-read-url` | 実在する `YYYY-MM-DD` 1 行のみで、今日（UTC）より後 |
| `daily.env`（[項目](../daily/README.md#モニターの設定)） | `/etc/portfolio/daily.env` | `apply-daily.sh` が要る 7 項目がすべてある。`UPTIMEROBOT_MONITOR_ID` が `none` でなければ 1 以上の整数かつ `UPTIMEROBOT_START_DATE` が実在する `YYYY-MM-DD`。`KERNEL_LOG_START_DATE` と `NGINX_LOG_START_DATE` は `none` か構築開始日（`started`、JST）より後の日付 |

## 途中で失敗・SSH 切断・VM 再起動したとき

- **手順の途中で失敗したとき**：失敗した手順名、終了コード、参照する README を表示して終了コード `1` で止まります。原因を直してから `sudo bash ~/server/rebuild/rebuild.sh` をもう一度実行すると、終わった手順を飛ばして失敗した手順から再開します。
  - `sshd` や `firewall` の適用途中で失敗してロールバックタイマーだけが残っている場合は、その案内が出ます。最長 10 分で設定が元に戻るので、待ってから再実行してください。
- **SSH が切断されたとき**：本体は systemd の一時的なユニット（`portfolio-rebuild.service`）の中で動き続けます。SSH で再接続して同じコマンドを実行すると、新しく起動せず、動いている本体のログをその回の先頭から表示します。
- **VM が再起動したとき**：終わった手順の記録は `/var/lib/portfolio-rebuild/done/` に残っています。再起動後に同じコマンドを実行すると、途中だった手順からやり直します（`apt-get` は事前に `dpkg --configure -a` を実行します）。

## しくみ

- `rebuild.sh` は、本体を systemd の一時的なユニット（`portfolio-rebuild.service`）として起動し、自分はログを表示するだけです。ログは `/var/log/portfolio-rebuild.log` に残ります。
- 進み具合は `/var/lib/portfolio-rebuild/` に記録します。強制的に再起動しても、設定が書き込まれないまま「済み」になることがないように、記録の前に `sync` を実行します。
- `sshd` と `firewall` は、適用より後に始まった SSH 接続から実行されたときだけ確定します。接続の開始時刻は、`sshd` のプロセスの開始時刻で調べます。

## テスト

PC または CI で、全適用スクリプトの呼び出し漏れと構文を確認できます。

```bash
bash infra/server/rebuild/tests/test-steps.sh
```
