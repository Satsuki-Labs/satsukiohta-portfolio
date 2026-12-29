# 本番 VM（portfolio-web）の DB のバックアップとリストア

`portfolio-backup.timer` が毎日 10:30（日本時間）に `portfolio-backup.service` を起動します。専用ユーザー `portfolio_backup` が DB `portfolio` を `pg_dump` で書き出し、[age](https://github.com/FiloSottile/age) で暗号化して、Oracle の Object Storage のバケット `portfolio-db-backup` に送ります。バックアップは 90 日で自動的に削除されます。

- VM に置くのは暗号化用の公開鍵と、書き込み専用の事前認証済みリクエスト（PAR）の URL だけです。復号用の秘密鍵は置きません。
- 平文はディスクに書かず、`pg_dump` と age の両方が成功したときだけ送信します。適用済みのマイグレーションの記録がない DB は、空とみなして送信しません。
- 対象は DB だけです。ロール、OS の設定、シークレット、ログは含まれません。
- 失敗すると Slack に通知します。ジョブが実行されなかったことは Healthchecks.io が通知します。

IP アドレス、ネームスペース、公開鍵、URL などの値はこのファイルに書きません。

## ファイル一覧

| ファイル | 配置先 | 役割 |
|---|---|---|
| `portfolio-backup.sh` | `/usr/local/sbin/portfolio-backup.sh` | DB を書き出し、暗号化して送信する |
| `portfolio-backup.service` | `/etc/systemd/system/portfolio-backup.service` | `portfolio-run-report.sh` を通してバックアップを 1 回実行する |
| `portfolio-backup.timer` | `/etc/systemd/system/portfolio-backup.timer` | 毎日 10:30（日本時間）に実行する |
| `apply-backup.sh` | 配置しない（`~/server/backup/` から実行） | 前提を確認して配置し、1 回実行してからタイマーを有効にする |
| `decrypt-backup.sh` | 配置しない（手元の PC で実行） | 暗号化されたファイルを復号し、標準出力に書く（`--recipient-out` で公開鍵も同時に書き出せる） |
| `restore-db.sh` | 配置しない（`~/server/backup/` から実行） | 復号したダンプを標準入力から受け取り、空の DB に戻す |
| `count-rows.sh` | 配置しない（`~/server/backup/` から実行） | テーブルごとの件数を表示する |
| `tests/test-backup.sh` | 配置しない（検証用 VM で実行） | バックアップとリストアのテスト。本番 VM では実行しない |

## 事前に置くもの

| VM のファイル | 内容 | 置き方 |
|---|---|---|
| `/etc/portfolio/backup-recipient.txt` | age の公開鍵 1 行 | [鍵の作成と取り替え](#鍵の作成と取り替え) |
| `/etc/portfolio/expires.d/backup-write-url` | URL の期限の日付 1 行（`YYYY-MM-DD`、UTC） | [URL の作成と作り直し](#url-の作成と作り直し) |
| `/etc/credstore/backup-write-url` | バケットへの書き込み用の PAR の URL | 同上 |
| `/etc/credstore/hc-ping-backup` | Healthchecks.io の Ping URL | 下の手順 3 |
| `/etc/credstore/slack-relay-url`、`slack-relay-key` | Slack への通知に使う値 | [通知の設定](../notify/README.md)で配置済みのものを使う |

## 適用

空の VM を再構築する場合は、[構築のコマンド](../rebuild/README.md)のとおりに実行します。以下は、すでに稼働している VM にバックアップのジョブだけを適用する手順です。

1. [VM の初期設定の手順 1](../base/README.md) と同じ方法で、`infra/server/` と `db/` を VM のホームディレクトリにコピーします。
2. VM で age をインストールし、設定用のディレクトリを作成します。

   ```bash
   sudo apt-get update
   sudo apt-get install -y --no-install-recommends age
   sudo install -d -m 0755 -o root -g root /etc/portfolio /etc/portfolio/expires.d
   ```

3. Healthchecks.io に名前 `portfolio-web backup` のチェックを作成します（Schedule は Cron 式の `30 10 * * *`、Timezone は `Asia/Tokyo`、Grace は 1 時間）。Ping URL を Bitwarden に保存し、VM で次を実行して貼り付けます。

   ```bash
   sudo bash ~/server/notify/put-credential.sh hc-ping-backup
   ```

4. [公開鍵](#鍵の作成と取り替え)と、[URL と期限の日付](#url-の作成と作り直し)を配置します。
5. DB のロールを追加し、変更したスクリプトを配置します。`--verify-client` には必ず `on` を指定します。`optional` にすると、mTLS の検証が必須でなくなります。

   ```bash
   sudo bash ~/server/postgres/apply-postgres.sh
   sudo bash ~/db/migrate.sh
   sudo bash ~/server/notify/apply-notify.sh
   sudo bash ~/server/nginx/apply-nginx.sh --verify-client on
   ```

6. バックアップのジョブを適用します。

   ```bash
   sudo bash ~/server/backup/apply-backup.sh
   systemctl list-timers portfolio-backup.timer
   ```

   前提を 1 つでも満たさなければ、何も変更せずに終了します。バックアップの実行に失敗した場合は、タイマーを実行前の状態のままにします（初回は無効、すでに有効だったときは有効）。このときも Slack に通知が届きます。

7. 期限の監視を 1 回実行し、`backup-write-url` の行が出ることを確認します。Healthchecks.io のチェックが up になったことも確認します。

   ```bash
   sudo systemctl start portfolio-cert-check.service
   sudo journalctl -u portfolio-cert-check.service -n 20 --no-pager
   ```

8. 公開鍵を新しく置いたときは、その日のうちに[リストアできることを確認します](#リストアできることの確認)。

## 手動で 1 回実行する

```bash
sudo systemctl start portfolio-backup.service
sudo journalctl -u portfolio-backup.service -n 20 --no-pager
```

「書き出し」と「送信」が `[OK]` なら成功です。

バックアップの実行中は、マイグレーションがロック待ちのタイムアウト（5 秒）で失敗することがあります。その場合は、バックアップが終わってから `migrate.sh` をもう一度実行します。

## 失敗したとき

自動の再実行は翌日の 10:30 です。初回の適用で失敗したときは、タイマーが無効のままなので、自動では再実行されません。原因を直したら、手動で 1 回実行します（初回の適用では `apply-backup.sh` をもう一度実行します）。

失敗が続いている間も、古いバックアップは取得から 90 日で削除されます。すぐに直せないときは、[ライフサイクルポリシーのルールを無効にするとき](#ライフサイクルポリシーのルールを無効にするとき)に当てはまるかを確認します。

```bash
sudo journalctl -u portfolio-backup.service -n 50 --no-pager
```

| ログ | 確認すること |
|---|---|
| `[NG] 書き出し`（公開鍵） | `/etc/portfolio/backup-recipient.txt` が `age1` で始まる 1 行だけか |
| `[NG] 書き出し`（マイグレーションの記録） | PostgreSQL が稼働しているか、`apply-postgres.sh` と `migrate.sh` を適用したか、DB が空になっていないか。`sudo bash ~/db/migrate.sh --status` で確認する |
| `[NG] 書き出し`（pg_dump exit） | 直前の `pg_dump` のエラー。60 秒以内にロックを取得できない場合も失敗する |
| `[NG] 送信: シークレット` | `sudo bash ~/server/notify/put-credential.sh --list` で配置を確認し、[URL を配置し直す](#url-の作成と作り直し) |
| `[NG] 送信: HTTP 401`、`403`、`404` | URL の期限が切れていないか、削除されていないか。直らなければ [URL を作り直す](#url-の作成と作り直し) |
| `[NG] 送信: HTTP` のほかの番号 | Oracle の障害、[容量の上限](#容量を埋められたとき)、リクエスト数の無料枠 |
| `[NG] 送信: curl の終了コード` | VM からの IPv6 の通信。`28` はタイムアウト |
| 有効期限の監視（`portfolio-cert-check.service`）の `[NG]` `backup-write-url` | `/etc/portfolio/expires.d/backup-write-url` に期限の日付が 1 行だけあるか。期限切れなら [URL を作り直す](#url-の作成と作り直し) |
| `portfolio-run-report:` で始まる行 | バックアップではなく、通知の失敗。[通知の README](../notify/README.md) を参照する |

## URL の作成と作り直し

URL の期限は 1 年です。残り 60 日になると、毎朝 7:25 の[有効期限の監視](../nginx/README.md)が Slack に通知します。URL は Terraform で作りません。値が state に平文で残るためです。値は VM だけに置き、ほかの場所に控えません。

1. Oracle の Cloud Shell で URL を作成します。URL と期限の日付が表示されます。

   ```bash
   expires="$(date -u -d '+1 year' +%Y-%m-%d)"
   ns="$(oci os ns get --query data --raw-output)"
   uri="$(oci os preauth-request create --bucket-name portfolio-db-backup --name "backup-write-until-${expires}" --access-type AnyObjectWrite --time-expires "${expires}" --query 'data."access-uri"' --raw-output)"
   printf 'https://%s.objectstorage.ap-tokyo-1.ds.oci.customer-oci.com%s\n%s\n' "$ns" "$uri" "$expires"
   ```

2. VM に URL を配置します。画面の案内が出たら貼り付けます。

   ```bash
   sudo bash ~/server/notify/put-credential.sh backup-write-url
   ```

3. VM に期限の日付を配置します。

   ```bash
   read -r -p '期限の日付（YYYY-MM-DD）: ' expires
   printf '%s\n' "$expires" | sudo tee /etc/portfolio/expires.d/backup-write-url > /dev/null
   sudo chmod 0644 /etc/portfolio/expires.d/backup-write-url
   ```

4. 作り直しのときは、[手動で 1 回実行](#手動で-1-回実行する)して成功を確認してから、[古い URL を削除](#url-の削除)します。

### URL の削除

Oracle の Cloud Shell で URL の一覧を表示し、削除する URL の `id` を入力します。書き込み用の URL は、`type` が `AnyObjectWrite` です。

```bash
oci os preauth-request list --bucket-name portfolio-db-backup --all --query 'data[].{id:id,name:name,type:"access-type",expires:"time-expires"}' --output table
```

```bash
read -r -p '削除する URL の id: ' id
```

```bash
oci os preauth-request delete --bucket-name portfolio-db-backup --par-id "$id"
```

## 容量を埋められたとき

バケットのコンパートメントには 3GB の上限があります。URL が漏れて不要なデータで埋められると、バックアップも送信できません。新しい URL を作っても書き込めないので、次の順に対応します。

1. 漏れた [URL を削除](#url-の削除)します。先に保持ルールを外すと、その URL で既存のファイルを上書きされるためです。URL は VM にしかないので、誤って貼り付けたなど、漏れた理由がわかっているときを除き、侵入が疑われるものとして、[ライフサイクルポリシーのルールも無効](#ライフサイクルポリシーのルールを無効にするとき)にします。
2. 残すバックアップを Oracle が記録した更新時刻で選び、[リストアの手順 2](#リストア) の方法で手元の PC にダウンロードします。
3. 保持ルールを削除し、不要なファイルを消してから、同じ名前（`retain-90-days`）と日数（90 日）で保持ルールを設定し直します。
4. [新しい URL を作って配置](#url-の作成と作り直し)し、手動で 1 回実行して成功を確認します。侵入が疑われるときは、この VM には配置せず、[VM を作り直す手順](../rebuild/README.md)の中で行います。
5. ライフサイクルポリシーのルールを無効にしているときは、[有効に戻します](#ライフサイクルポリシーのルールを無効にするとき)。

## ライフサイクルポリシーのルールを無効にするとき

取得から 90 日を過ぎたバックアップは、ライフサイクルポリシーのルール `delete-after-90-days` が削除します。次のどちらかのときだけ、このルールを無効にします。

- 侵入が疑われるとき。VM が動いていても、必ず無効にします。侵入の時期がわかるまで、どれが侵入より前のバックアップかを決められないためです。先に、書き込み用の [URL をすべて削除](#url-の削除)します。
- 最後に成功したバックアップから 90 日以内に、次のバックアップを成功させる見込みがないとき。最後の成功から 60 日たっても次が成功していなければ、見込みがないものとして扱います。無効にしないと、バックアップがすべて削除されます。

迷ったら、侵入が疑われるものとして扱います。

無効にするには、Oracle のコンソールでコンパートメント `portfolio-backup` のバケット `portfolio-db-backup` を開き、**Policies** の **Lifecycle policy rules** で、`delete-after-90-days` のメニューから **Disable** を選びます。有効に戻すまで、バケットの Terraform は適用しません。適用すると、ルールが有効に戻ります。

有効に戻すときは、次の順に行います。

1. 新しいバックアップが成功したことを確認します。
2. 残しておくファイルを、[リストアの手順 2](#リストア) の方法で PC にダウンロードします。有効に戻すと、すべてのファイルが、取得から 90 日で削除されるようになるためです。侵入の後は、侵入より前のファイルを必ず含めます。
3. 同じメニューから **Enable** を選びます。すでに 90 日を過ぎているファイルは、次の実行で削除されます。
4. バケットの Terraform で `terraform plan` を実行し、差分がないことを確認します。

## PC の準備

鍵の作成、公開鍵の配置、リストアは、手元の PC の Git Bash で行います。初めて行うときは、PowerShell で age をインストールします。

```powershell
winget install --id FiloSottile.age --exact
```

Git Bash を開き直し、2 つともバージョンが表示されることを確認します。

```bash
age --version
age-keygen --version
```

VM への接続には Windows の OpenSSH（`ssh.exe`）を使います。Git Bash の `ssh` は Windows の `ssh-agent` に登録した鍵を使えず、SSH 鍵のパスフレーズと age の秘密鍵の入力待ちが重なるためです。先に 1 回ログインし、パスフレーズを聞かれないことを確認します。

```bash
read -r -p 'SSH の接続先（ユーザー名@ホスト名）: ' vm
/c/Windows/System32/OpenSSH/ssh.exe "$vm" hostname
```

## 鍵の作成と取り替え

秘密鍵は Bitwarden にだけ保存します。なくすと、それまでのバックアップは復元できません。

先に [PC の準備](#pc-の準備)を済ませます。

1. 新しく作るときだけ、秘密鍵を作成します。`[OK]` と表示されたら、`AGE-SECRET-KEY-1` で始まる行がクリップボードに入っているので、Bitwarden に保存します。画面とファイルには出力しません。Windows のクリップボードの履歴が有効なら、保存した後に履歴（Windows キー + V）からも削除します。取り替えのときは、古い鍵を別の名前で残します。

   ```bash
   key="$(age-keygen 2>/dev/null | sed -n '/^AGE-SECRET-KEY-1/p')"
   if [[ -n "$key" ]]; then
     printf '%s' "$key" | clip.exe && echo '[OK] クリップボードにコピーしました'
   else
     echo '[NG] 秘密鍵を作成できませんでした'
   fi
   unset key
   ```

2. Bitwarden に保存した秘密鍵から公開鍵を作り、VM に配置します。保存した値と公開鍵が対になっていることを保証するため、作成時に表示された公開鍵は使いません。再構築のときもこの手順から始めます。

   ```bash
   read -r -p 'SSH の接続先（ユーザー名@ホスト名）: ' vm
   read -rs -p '秘密鍵（画面には表示されません）: ' key; echo
   public_key="$(printf '%s\n' "$key" | age-keygen -y)" &&
     printf '%s\n' "$public_key" | /c/Windows/System32/OpenSSH/ssh.exe -o BatchMode=yes "$vm" 'sudo tee /etc/portfolio/backup-recipient.txt > /dev/null && sudo chmod 0644 /etc/portfolio/backup-recipient.txt'
   unset key
   ```

3. 初めて配置したときは、[適用](#適用)の続きに戻ります。取り替えのときは、バックアップを[手動で 1 回実行](#手動で-1-回実行する)し、その日のうちに[リストアできることを確認](#リストアできることの確認)します。対になっていない公開鍵でも暗号化と送信は成功するので、失敗の通知では気づけません。

古い鍵は、リストアの確認が終わり、古い鍵で暗号化したファイルがすべて削除されるまで消しません。通常は 90 日です。ライフサイクルポリシーのルールを無効にしていた間は延びます。

## リストア

復号は手元の PC（ローカルの VM を含む）で行い、復号した中身を SSH で渡します。秘密鍵を本番 VM に置きません。PC では、[準備](#pc-の準備)を済ませた Git Bash を使います。PowerShell のパイプはバイナリを壊すことがあるため使いません。

1. 侵入が疑われるときは、最初に、書き込み用の URL（事前認証済みリクエスト）を[すべて削除](#url-の削除)します。取得から 90 日を過ぎたファイルは保持ルールで保護されず、漏れた URL で上書きできるためです。続けて、[ライフサイクルポリシーのルールを無効](#ライフサイクルポリシーのルールを無効にするとき)にします。侵入の疑いがないときも、このリンク先の 2 つ目の条件に当てはまれば無効にします。DB だけを戻すときも含めて、停止するジョブ（デプロイ、日次ヘルスチェック、使用率の取得、日次ジョブ、バックアップ）の Healthchecks.io のチェックも一時停止します。
2. 使うファイルを選び、すぐに PC にダウンロードします。侵入の後は、ファイル名の日時ではなく、Oracle が記録した更新時刻が侵入より前のものを選びます。URL と公開鍵が漏れると、偽のバックアップを置けるためです。
   - Oracle の Cloud Shell で、ファイル名と更新時刻の一覧を表示します。

     ```bash
     oci os object list --bucket-name portfolio-db-backup --prefix portfolio- --all --query 'data[].{name:name,modified:"time-modified",size:size}' --output table
     ```

   - 使うファイルの名前を入力します。

     ```bash
     read -r -p 'ファイル名: ' name
     ```

   - そのファイルだけを読み取れる、期限 1 時間の URL を作ります。

     ```bash
     ns="$(oci os ns get --query data --raw-output)"
     uri="$(oci os preauth-request create --bucket-name portfolio-db-backup --name restore --access-type ObjectRead --object-name "$name" --time-expires "$(date -u -d '+1 hour' +%Y-%m-%dT%H:%M:%SZ)" --query 'data."access-uri"' --raw-output)"
     printf 'https://%s.objectstorage.ap-tokyo-1.ds.oci.customer-oci.com%s\n' "$ns" "$uri"
     ```

   - PC の Git Bash で、同じファイル名と、表示された URL を入力します。`[OK]` の後に表示されるパスを、手順 5 で使います。

     ```bash
     read -r -p 'ファイル名: ' name
     read -rs -p 'URL（画面には表示されません）: ' url; echo
     curl -q -fS -o "$HOME/Downloads/$name" -K - <<< "url = \"$url\"" && echo "[OK] $HOME/Downloads/$name"
     unset url
     ```

3. DB だけを戻すときは、VM で、DB を使うサービスとタイマーを停止します。再構築した VM にはまだないので、手順 4 に進みます。

   ```bash
   sudo systemctl stop portfolio-reboot.timer portfolio-deploy.timer portfolio-backup.timer portfolio-health.timer portfolio-metrics.timer portfolio-daily.timer portfolio-api.service
   systemctl is-active portfolio-deploy.service portfolio-backup.service portfolio-health.service portfolio-metrics.service 'portfolio-daily@*.service'
   ```

   2 行目の結果に `activating` があれば、終わるまで待ちます。実行中だったデプロイが API を起動し直すことがあるので、待った後に、もう一度 1 行目を実行します。

4. 戻し先を用意します。
   - 再構築のとき：[構築のコマンド](../rebuild/README.md)が PostgreSQL の設定を適用済みで、することはありません。空の DB は、手順 5 の `restore-db.sh` が作成します。
   - DB だけを戻すとき：今の DB の名前を変えて残します。

     ```bash
     sudo -u postgres psql -X -d postgres -c 'ALTER DATABASE portfolio RENAME TO portfolio_old'
     ```

     `portfolio_old` がすでにあるというエラーになったときは、前回のリストアで残した DB があります。今の DB は変わっていません。残っている DB が不要なことを確認して削除してから、もう一度実行します。

5. PC のリポジトリのルートで、復号して戻します。ファイルのパスは絶対パスで、引用符を付けずに入力します（`~` は使えません）。`restore-db.sh` が `db/roles.sql` を適用し、ロールと空の DB を作成します。DB `portfolio` にテーブルが 1 つでもあれば、何も変更せずに終了します。

   ```bash
   set -o pipefail
   read -r -p 'SSH の接続先（ユーザー名@ホスト名）: ' vm
   read -r -p 'ダウンロードしたファイルのパス: ' file
   bash infra/server/backup/decrypt-backup.sh "$file" | /c/Windows/System32/OpenSSH/ssh.exe -o BatchMode=yes "$vm" 'sudo bash ~/server/backup/restore-db.sh' && echo '[OK] リストアが完了しました'
   ```

   `decrypt-backup.sh` に `--recipient-out <ファイル>` を付けると、入力した秘密鍵から `age-keygen -y` で公開鍵を作り、復号に成功したときだけそのファイルに書き出します（失敗したときは途中のファイルを残しません）。再構築のときに、復号と公開鍵ファイルの作成を 1 回の秘密鍵貼り付けで済ませるために使えます。

   手順 4 で `ALTER DATABASE` と表示された後に中止し、元の DB に戻すときは、VM で次を実行してから手順 8 に進みます。途中まで作った DB は `portfolio_failed` に名前を変えて残し、何も削除しません。動作を確認した後で、`portfolio_failed` を削除します。

   ```bash
   sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d postgres <<'SQL'
   SELECT 'ALTER DATABASE portfolio RENAME TO portfolio_failed'
   WHERE EXISTS (SELECT FROM pg_database WHERE datname = 'portfolio')
     AND EXISTS (SELECT FROM pg_database WHERE datname = 'portfolio_old') \gexec
   ALTER DATABASE portfolio_old RENAME TO portfolio;
   SQL
   ```

   `portfolio_failed` がすでにあるというエラーになったときは、前回の中止で残した DB が不要なことを確認して削除してから、もう一度実行します。

6. 表示された件数とマイグレーションの番号を確認し、VM で権限を確認してから、未適用のマイグレーションを適用します。

   ```bash
   sudo -u postgres psql -X -d portfolio -c '\dp'
   ```

   - DB だけを戻すとき：デプロイジョブは新しいリリースがなければマイグレーションを適用しないため、使用中のバージョンの `db/migrations/` を指定して適用します（`releases/` の最大の番号のディレクトリは使いません。ロールバックしたリリースのマイグレーションを適用してしまうことがあるためです）。使用中のバージョンに `db/migrations/` がなければ、そのバージョンの commit（`/opt/portfolio/current/VERSION`）をチェックアウトし、その `db/` を VM にコピーして `sudo bash ~/db/migrate.sh` を実行します。

     ```bash
     sudo /usr/local/sbin/portfolio-migrate.sh --dir /opt/portfolio/current/db/migrations
     ```

   - 再構築のとき：[構築のコマンド](../rebuild/README.md)が公開中のリリースの `db/migrations/` を適用します。

7. DB だけを戻したときは、[デプロイの README の「DB だけを復元した場合」](../deploy/README.md#db-だけを復元した場合)に従って、デプロイの記録を合わせます。
8. サービスとタイマーを再開します。再構築のときは、[構築のコマンド](../rebuild/README.md)の続きを実行して適用します。

   ```bash
   sudo systemctl start portfolio-api.service portfolio-health.timer portfolio-deploy.timer portfolio-metrics.timer portfolio-daily.timer portfolio-backup.timer portfolio-reboot.timer
   ```

9. 手順 1 で URL を削除したときは、先に[新しい URL を作って配置](#url-の作成と作り直し)します。[手動で 1 回実行](#手動で-1-回実行する)し、新しいバックアップが成功したことを確認します。ライフサイクルポリシーのルールを無効にしているときは、[有効に戻します](#ライフサイクルポリシーのルールを無効にするとき)。一時停止した Healthchecks.io のチェックも再開します。

DB だけを戻したときは、結果を確認した後で、残した DB を削除します。削除すると元に戻せません。

```bash
sudo -u postgres psql -X -d postgres -c 'DROP DATABASE portfolio_old'
```

### リストアできることの確認

本番の DB には触れず、PostgreSQL 16 だけをインストールしたローカルの VM に戻します。

1. 本番 VM で、バックアップの直前と直後にテーブルごとの件数を記録します。

   ```bash
   sudo bash ~/server/backup/count-rows.sh
   sudo systemctl start portfolio-backup.service
   sudo bash ~/server/backup/count-rows.sh
   ```

2. 上の手順 2 でダウンロードしたファイルと、`infra/server/`、`db/` を、ローカルの VM のホームディレクトリにコピーします。ローカルの VM に age をインストールし、VM の中のターミナルで復号して戻します。秘密鍵は Bitwarden から取り出し、案内が出たら貼り付けます。ファイルのパスは絶対パスで入力します。

   ```bash
   set -o pipefail
   read -r -p 'ダウンロードしたファイルのパス: ' file
   sudo -v
   bash ~/server/backup/decrypt-backup.sh "$file" | sudo bash ~/server/backup/restore-db.sh && echo '[OK] リストアが完了しました'
   ```

3. 件数を比べます。直前と直後で変わらないテーブルは同じ件数、増えたテーブルは直前以上、直後以下であることを確認します。表示された所要時間も記録します。終わったら、PC とローカルの VM のファイルを削除し、**ローカルの VM で**戻した DB を削除します。

   ```bash
   sudo -u postgres dropdb portfolio
   ```

## テストの実行方法

**注意：手元の検証用 VM で実行してください。本番 VM では実行しないでください。**

ホスト名を `portfolio-web` にした検証用 VM に、`infra/server/` と `db/` をコピーし、PostgreSQL 16 と age をインストールして実行します。テスト用のクラスターを 2 つ作成し、終わったら削除します。リトライの待ち時間を含めて 3 分ほどかかります。

```bash
sudo bash ~/server/backup/tests/test-backup.sh
```

すべての項目が `[OK]` で、`OK: 11 / NG: 0` となることを確認します。

## 止め方

```bash
sudo systemctl disable --now portfolio-backup.timer
```

止めている間は新しいバックアップが作られず、古いものは 90 日で削除されます。長く止めるときは、Healthchecks.io のチェックを一時停止し、[ライフサイクルポリシーのルールを無効にするとき](#ライフサイクルポリシーのルールを無効にするとき)に当てはまるかを確認します。
