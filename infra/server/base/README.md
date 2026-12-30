# 本番 VM（portfolio-web）の初期設定手順

本番の VM（`portfolio-web`）の初期設定（sshd、zram、journald、`tailscaled` の OOM 保護、`rsyslog` の停止）と確認を行うスクリプトと手順です。IP アドレス、ユーザー名、プロジェクト ID などの値はここには書きません。

空の VM の構築は [`infra/server/rebuild/README.md`](../rebuild/README.md) のとおりに行います。

すべての確認・設定スクリプトは、誤実行を防ぐため最初に `hostname -s` が `portfolio-web` であることを確認し、異なる場合は何もせずに終了します（起動時に systemd から呼ばれる `portfolio-zram.sh` を除く。配置時に `setup-zram.sh` が確認します）。

## ファイル一覧

- `../lib/rollback.sh`：`source` で読み込む自動ロールバック用ライブラリ（`arm_rollback` など）
- `../lib/confirm-change.sh`：自動ロールバックのタイマーを止めて変更を確定するスクリプト
- `check-first-boot.sh`：初回起動状態・Tailscale・シリアルコンソール・sshd・zram・ファイアウォールの読み取り専用確認
- `check-ipv6-reach.sh`：外部 IPv6 だけでの各接続先・時刻同期・Tailscale netcheck の読み取り専用確認
- `setup-sshd.sh`：sshd の設定（`/etc/ssh/sshd_config.d/10-portfolio.conf`）を自動ロールバック付きで適用
- `setup-zram.sh`・`portfolio-zram.sh`・`portfolio-zram.service`：zram スワップ用スクリプトと systemd ユニットの配置・有効化
- `portfolio-journald.conf`：journald の保持期間とサイズ上限の設定（`/etc/systemd/journald.conf.d/portfolio.conf` に配置。`SystemMaxUse=1G`、`MaxRetentionSec=90day`、`MaxFileSec=1week`）
- `portfolio-tailscaled-oom.conf`：`tailscaled.service` の OOM 保護 drop-in（`/etc/systemd/system/tailscaled.service.d/portfolio-oom.conf` に配置。`OOMScoreAdjust=-900`）
- `apply-limits.sh`：上記の 2 つの設定ファイルを適用または削除（`--remove`）するスクリプト。`tailscaled` は再起動せず、`choom` で動いているプロセスに反映する
- `apply-rsyslog-off.sh`：`rsyslog.service` と `syslog.socket` を無効化・マスクして停止、または元に戻す（`--remove`）スクリプト。停止後に残っている `rsyslog` のログファイルの一覧（名前とサイズ）を表示する（削除はしない）

## 実行手順

### 1. スクリプトを VM にコピーする

手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）にコピーします。

```bash
scp -r infra/server <admin_username>@portfolio-web:~/
```

リポジトリのスクリプトは実行権限なしで管理しているため、VM に SSH でログインして実行権限を付けます。

```bash
chmod +x ~/server/lib/confirm-change.sh ~/server/base/*.sh
```

### 2. 初回起動の確認（`check-first-boot.sh`）

読み取り専用です。`sudo` で実行します。

```bash
sudo ~/server/base/check-first-boot.sh
```

- `NG` が 1 つでもあれば先に進まず、原因を確認します。
- ファイアウォールのルールや `netfilter-mode` に「要確認」が出た場合も、先に進まず、内容を確認して判断します。

### 3. IPv6 での疎通確認（`check-ipv6-reach.sh`）

読み取り専用です。`sudo` なしで実行します。

```bash
~/server/base/check-ipv6-reach.sh
```

- `NG` が 1 つでもあれば先に進まず、外部 IPv4 アドレスを追加するか、apt リポジトリを変更するかを検討します。

### 4. sshd の設定（`setup-sshd.sh`）

`sudo` で実行します。設定の検証（`sshd -t`）に通ったあと、10 分後に設定を元に戻すタイマーを作成してから `ssh.service` を再起動します。

```bash
sudo ~/server/base/setup-sshd.sh
```

- **今の SSH セッションを閉じずに**、別の端末（または別ウィンドウ）から Tailscale 経由で新しく SSH ログインできることを確認します。
- ログインできたら、10 分以内に次を実行して確定します。

```bash
sudo ~/server/lib/confirm-change.sh sshd
```

- 確定しなければ、10 分後に自動で元の設定に戻ります。

### 5. zram スワップの設定（`setup-zram.sh`）

`sudo` で実行します。`zram` のカーネルモジュールがない場合は、パッケージをインストールせずにエラーで終了します。

```bash
sudo ~/server/base/setup-zram.sh
```

### 6. 再起動後の確認

VM を再起動します（手順 4 の確定が済んでいることを確認してから行います）。

```bash
sudo reboot
```

再起動後、Tailscale 経由で再度ログインし、次を確認します。

```bash
swapon --show
sudo sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin|pubkeyauthentication|authenticationmethods|allowusers|x11forwarding|allowagentforwarding|maxauthtries|logingracetime) '
sudo ~/server/base/check-first-boot.sh
```

- `swapon --show` に zram があること
- `sshd -T` に設定した値が残っていること
- `check-first-boot.sh` で `NG` がなく、tailscaled の `netfilter-mode` が `off` のままであること

### 7. シリアルコンソールでのログイン確認

手順とコマンドは [`infra/terraform/prod/README.md`](../../terraform/prod/README.md) の「シリアルコンソールを開ける・閉める」に従います。

1. `serial_port_enable` を `true` にして Terraform を `plan`・`apply` する。
2. シリアルコンソールへ接続し、初期設定で作ったユーザー名とシリアルコンソール用のパスワードでログインできることを確認する。
3. `serial_port_enable` を `false` に戻して Terraform を `plan`・`apply` する。
4. 閉じたあとに、Tailscale 経由で新しく SSH ログインできることをもう一度確認する（メタデータの `ssh-keys` を削除した際に、Google のエージェントが `authorized_keys` から初期設定の鍵まで消していないことを確認するため）。

### 8. journald と `tailscaled` の OOM 保護の適用（`apply-limits.sh`）

`sudo` で実行します。配置後に失敗したときや中断されたときは、2 つのファイルを実行前の状態に戻し、`daemon-reload`・journald の再起動・`choom` を行います。適用すると、重要なファイルの監視（`file-watch`）が `tailscaled` の drop-in の追加を Slack に通知します。

```bash
sudo bash ~/server/base/apply-limits.sh
```

次を確認します。

- 最後の行が `NG: 0` であること（journald の 3 項目の最後の値、journald の稼働と書き込み確認、`tailscaled` の `OOMScoreAdjust` と `/proc/<MainPID>/oom_score_adj` が `-900`、`tailscaled` の `MainPID` が実行前と同じ）
- 新しい SSH 接続ができること

### 9. `rsyslog` の停止（`apply-rsyslog-off.sh`）

`rsyslog` は、journald と同じログを `/var/log/syslog` などにも書いています。また、Google Cloud のイメージの設定（`/etc/rsyslog.d/90-google.conf`）はログを `/dev/console` にも書きますが、`rsyslog` のユーザーには権限がないため失敗し、警告が journald に残り続けます。そのため `rsyslog` を止め、syslog のログは journald だけに残します。Nginx や apt などが直接書くログファイルは変わりません。

`sudo` で実行します。`rsyslog.service` と `syslog.socket` を `disable --now` の後に `mask` します。この途中で失敗または中断したときは、`--remove` と同じ処理で戻します。ただし、実行前から 2 つとも `mask` されて止まっていた場合と、停止後の確認で NG になった場合は戻しません。`file-watch` を導入済みの VM では、ユニットの変更が Slack に通知されます。

```bash
sudo bash ~/server/base/apply-rsyslog-off.sh
```

次を確認します。

- 最後の行が `NG: 0` であること（2 つのユニットが `masked` かつ `inactive` または `failed`、`rsyslogd` のプロセスなし、`/etc/systemd/system/syslog.service` なし、`logger` で書いた 1 行を `journalctl` で読める）
- 残っている `rsyslog` のログファイル（`/var/log/` の `syslog*`・`kern.log*`・`auth.log*`・`mail.log*`・`mail.err*`・`user.log*`・`cron.log*`・`ufw.log*` のうち通常のファイル）の名前とサイズが表示されること（残っていても NG にはなりません）

#### 残ったログファイルの削除（手動）

`rsyslog` を止めた後は、現在のログファイル（`/var/log/syslog` など）が空になった時点で logrotate のローテーションが止まり、`/var/log/syslog.1` などが残り続けます。次の手順で、手動で削除します。

1. 1 行目に journald の最も古い記録の日時を、その下に、ファイルごとの最初の行の日時を古い順に表示します（`空` と `日時として読めない` は末尾）。日時はどちらも UTC です。行の中身は表示しません。

   ```bash
   sudo bash <<'EOF'
   shopt -s nullglob
   printf '%s  journald\n' "$(journalctl -q --no-pager --utc -o short-iso | awk '{print $1; exit}')"
   for f in /var/log/{syslog,kern.log,auth.log,mail.log,mail.err,user.log,cron.log,ufw.log}*; do
     [[ -f "${f}" && ! -L "${f}" ]] || continue
     if [[ ! -s "${f}" ]]; then
       when="空"
     else
       ts="$(zcat -f -- "${f}" | awk 'NF {print $1; exit}')"
       when="$(LC_ALL=C date -u -d "${ts:-読めない}" +%Y-%m-%dT%H:%M:%S+00:00 2>/dev/null || echo 日時として読めない)"
     fi
     printf '%s  %s\n' "${when}" "${f}"
   done | LC_ALL=C sort
   EOF
   ```

2. **journald より古いファイルか、`日時として読めない` と表示されたファイルがあれば、削除しません。** journald に残っていないログが消えるためです。`空` のファイルは削除してかまいません。
3. なければ、現在のログファイル（`/var/log/syslog` など）も含めて、表示されたファイルの名前を並べて `sudo rm --` で削除します。ワイルドカードは使いません。`--remove` で戻すと、`rsyslog` が現在のログファイルを作り直します。

## 自動ロールバック（`lib/rollback.sh`）の使い方と注意点

`sshd` やファイアウォールの設定を変更するときに、ロックアウトされても自動で元の設定に戻すための仕組みです。

- 呼び出し側のスクリプトは `lib/rollback.sh` を `source` で読み込み、変更前のファイルのバックアップとロールバックスクリプトを `/var/lib/portfolio/rollback/<名前>/` に作成してから、`arm_rollback <名前> <秒> <ロールバックスクリプト>` を呼びます（通常は `600` 秒）。
- `arm_rollback` は `systemd-run` で `portfolio-rollback-<名前>.timer` を作ります。同じ名前のタイマーがすでに動いている場合は作らずにエラーで終了します。
- 確認が済んだら `sudo ~/server/lib/confirm-change.sh <名前>` でタイマーを止めて確定します。タイマーがすでになければエラーで終了します。
- **変更を確定する前に再起動しないこと**：`systemd-run` の一時的なタイマーのため、再起動するとタイマーは消えます。もし確定前に再起動してしまった場合は、現在の設定や接続状態を確認し、`/var/lib/portfolio/rollback/<名前>/rollback.sh`（再起動しても残る）を手動で `sudo` 実行して元に戻すかどうかを判断してください。

## 戻し方

- **sshd**：確定前なら 10 分待つと自動で戻ります。確定後に戻す場合は `/etc/ssh/sshd_config.d/10-portfolio.conf` を削除して `sudo systemctl restart ssh.service` を実行します。
- **zram**：`sudo systemctl disable --now portfolio-zram.service` を実行します。
- **journald と `tailscaled` の OOM 保護**：`sudo bash ~/server/base/apply-limits.sh --remove` を実行します（2 つのファイルと空になったディレクトリを削除し、`daemon-reload`・journald の再起動・`choom` を行います。`tailscaled` が動いていない場合は `choom` とその確認を省きます）。
- **`rsyslog`**：`sudo bash ~/server/base/apply-rsyslog-off.sh --remove` を実行します（2 つのユニットを `unmask` し、`rsyslog.service` を `enable` した後に `syslog.socket` と `rsyslog.service` を起動します）。戻すと、止める前に出ていた `/dev/console` に書き込めないという警告が、再び出ます。ログファイルを削除済みの場合、`/var/log/syslog` などのファイルは `rsyslog` が作り直します。
