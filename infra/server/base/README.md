# 本番 VM（portfolio-web）の初期設定手順

本番の新しい VM（`portfolio-web`）を運用できる最初の形にするための確認・設定スクリプトと手順です。IP アドレス、ユーザー名、プロジェクト ID などの値はここには書きません。

すべての確認・設定スクリプトは、誤実行を防ぐため最初に `hostname -s` が `portfolio-web` であることを確認し、異なる場合は何もせずに終了します（起動時に systemd から呼ばれる `portfolio-zram.sh` を除く。配置時に `setup-zram.sh` が確認します）。

## ファイル一覧

- `../lib/rollback.sh`：`source` で読み込む自動ロールバック用ライブラリ（`arm_rollback` など）
- `../lib/confirm-change.sh`：自動ロールバックのタイマーを止めて変更を確定するスクリプト
- `check-first-boot.sh`：初回起動状態・Tailscale・シリアル・sshd・zram・ファイアウォールの読み取り専用確認
- `check-ipv6-reach.sh`：外部 IPv6 だけでの各接続先・時刻合わせ・Tailscale netcheck の読み取り専用確認
- `setup-sshd.sh`：sshd の設定（`/etc/ssh/sshd_config.d/10-portfolio.conf`）を自動ロールバック付きで適用
- `setup-zram.sh`・`portfolio-zram.sh`・`portfolio-zram.service`：zram スワップ用スクリプトと systemd ユニットの配置・有効化

## 実行手順

### 1. スクリプトを VM に写す

手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM の自分のホームに写します。

```bash
scp -r infra/server <admin_username>@portfolio-web:~/
```

VM に SSH で入り、実行権限を付けます。

```bash
chmod +x ~/server/lib/confirm-change.sh ~/server/base/*.sh
```

### 2. 初回起動の確認（`check-first-boot.sh`）

読み取り専用です。`sudo` で実行します。

```bash
sudo ~/server/base/check-first-boot.sh
```

- `NG` が 1 つでもあれば先に進まず、原因を確認します。
- ファイアウォールのルールや `netfilter-mode` に「要確認」が出た場合も、その場で止まって判断します。

### 3. IPv6 だけで届くかの確認（`check-ipv6-reach.sh`）

読み取り専用です。`sudo` なしで実行します。

```bash
~/server/base/check-ipv6-reach.sh
```

- `NG` が 1 つでもあれば先に進まず、結果をオーケストレーションに渡して、外部 IPv4 を足すか apt の置き場を替えるかを決めます。

### 4. sshd の設定（`setup-sshd.sh`）

`sudo` で実行します。設定の検証（`sshd -t`）に通ったあと、10 分後に元に戻すタイマーを仕込んでから `ssh.service` を再起動します。

```bash
sudo ~/server/base/setup-sshd.sh
```

- **今の SSH セッションを閉じずに**、別の端末（または別ウィンドウ）から Tailscale 経由で新しく SSH ログインできることを確かめます。
- 入れることを確かめたら、10 分以内に次を実行して確定します。

```bash
sudo ~/server/lib/confirm-change.sh sshd
```

- 確定しなければ、10 分後に自動で元の設定に戻ります。

### 5. zram スワップの設定（`setup-zram.sh`）

`sudo` で実行します。`zram` のカーネルモジュールがない場合は、パッケージを入れずにエラーで止まります。

```bash
sudo ~/server/base/setup-zram.sh
```

### 6. 再起動後の確認

VM を再起動します（手順 4 の確定が済んでいることを確認してから行います）。

```bash
sudo reboot
```

再起動後、Tailscale 経由で入り直し、次を確認します。

```bash
swapon --show
sudo sshd -T | grep -Ei '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin|pubkeyauthentication|authenticationmethods|allowusers|x11forwarding|allowagentforwarding|maxauthtries|logingracetime) '
sudo ~/server/base/check-first-boot.sh
```

- `swapon --show` に zram があること
- `sshd -T` に設定した値が残っていること
- `check-first-boot.sh` で `NG` がなく、tailscaled の `netfilter-mode` が `off` のままであること

### 7. シリアルコンソールでのログイン確認（ユーザーが行う）

手順とコマンドは [`infra/terraform/prod/README.md`](../../terraform/prod/README.md) の「シリアルコンソールを開ける・閉める」に従います。

1. `serial_port_enable` を `true` にして Terraform を `plan`・`apply` する。
2. シリアルコンソールへ接続し、初期設定で作ったユーザー名とシリアル用パスワードでログインできることを確かめる。
3. `serial_port_enable` を `false` に戻して Terraform を `plan`・`apply` する。
4. 閉じたあとに、Tailscale 経由で新しく SSH ログインできることをもう一度確かめる（メタデータの `ssh-keys` を外した際に、Google のエージェントが `authorized_keys` から初期設定の鍵まで消していないことを確認するため）。

### 8. IAP の規則 `allow-iap-ssh` を消す（ユーザーが行う）

手順 7 まで完了し、Tailscale とシリアルコンソールの両方で入れることを確かめてから、手で作った VM 用の IAP 規則 `allow-iap-ssh` を手動で削除します（Google Cloud の画面、または `gcloud compute firewall-rules delete`）。

- 一度消すと作り直さない運用方針のため、手順 7 の確認が終わるまでは消さないでください。

### 9. 手で作った VM `portfolio-prod` を消す（ユーザーが行う）

まだ残っていれば、手で作った古い VM `portfolio-prod` を削除します。

## 自動ロールバック（`lib/rollback.sh`）の使い方と注意点

`sshd` やファイアウォールの設定を変更するときに、締め出されても自動で元に戻すための仕組みです。

- 呼び出し側のスクリプトは `lib/rollback.sh` を `source` で読み込み、変更前のファイルの写しと戻す命令のファイルを `/var/lib/portfolio/rollback/<名前>/` に作ったうえで `arm_rollback <名前> <秒> <戻す命令のファイル>` を呼びます（通常は `600` 秒）。
- `arm_rollback` は `systemd-run` で `portfolio-rollback-<名前>.timer` を作ります。同じ名前のタイマーがすでに動いている場合は作らずにエラーで止まります。
- 確認が済んだら `sudo ~/server/lib/confirm-change.sh <名前>` でタイマーを止めて確定します。タイマーがすでになければエラーで止まります。
- **変えている途中に再起動しないこと**：`systemd-run` の一時的なタイマーのため、再起動するとタイマーは消えます。もし確定前に再起動してしまった場合は、現在の設定や接続状態を確認し、`/var/lib/portfolio/rollback/<名前>/rollback.sh`（再起動しても残る）を手動で `sudo` 実行して元に戻すかどうかを判断してください。

## 戻し方

- **sshd**：確定前なら 10 分待つと自動で戻ります。確定後に戻す場合は `/etc/ssh/sshd_config.d/10-portfolio.conf` を削除して `sudo systemctl restart ssh.service` を実行します。
- **zram**：`sudo systemctl disable --now portfolio-zram.service` を実行します。
- **IAP 規則**：`allow-iap-ssh` は削除すると元に戻せないため、Tailscale とシリアルの両方の確認が終わるまで削除しないでください。
