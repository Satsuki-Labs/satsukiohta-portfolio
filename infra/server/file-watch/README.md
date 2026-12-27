# 本番 VM（portfolio-web）の重要なファイルの変更の監視

`portfolio-file-watch.timer` が毎分 30 秒に `portfolio-file-watch.service` を起動します。root で動く `portfolio-file-watch.py` が重要なファイルを走査し、最後に通知した状態（基準）から変わっていれば Slack に通知します。侵入した攻撃者が、永続化や権限昇格のためにファイルを変更したことを検知するための仕組みです。

IP アドレス、ユーザー名、秘密情報の値はこのファイルに書きません。

## しくみ

1. [対象](#対象の一覧)を走査し、種類、権限、所有者、中身の SHA-256、シンボリックリンクのリンク先を基準と比べます。1 件でも読み取れなければ、途中までの結果を使わずにエラーで終わります。ただし、ホームディレクトリの中で読み取れないものは、「変更」として通知し、走査を続けます。`.ssh` 自体を読み取れないときは、中のファイルが「削除」として通知されることがあります。
2. 最初の変更は、検知した回の実行ですぐに通知します。通知を送ってから 5 分以内に見つけた変更は、5 分経過した後の実行で 1 通にまとめます。まとめている間に元に戻った変更も、「変更後に元に戻った」として通知に入れます。journal のログには、通知を待っている間に内容がさらに変わった場合（元に戻った場合を含む）も、都度記録します。
3. 変更を journal に記録するとき、dpkg（`/var/lib/dpkg/info/`・`/var/lib/dpkg/status`）、ucf（`/var/lib/ucf/`）、`deb-systemd-helper`（`/var/lib/systemd/deb-systemd-helper-enabled/`）の記録と照合し、種別（`type`）、照合結果（`check`）、パッケージ名（`package`）、前回の走査開始時刻（`since`）、`/etc/passwd`・`/etc/group` の権限のあるユーザーの増減（`accounts`）を行末に JSON で付与します。`/etc/credstore/` と 16 MiB 超のファイルは開かずに `none` とし、`/var/lib/dpkg/lock` がロックされている間は `busy` としてロック解除後の走査で再照合します。照合は合計 5 秒を上限とし、照合や補助ファイルの読み書きに失敗しても、Slack 通知や終了コードには影響させません。
4. 送信に成功すると、そのときの状態を新しい基準にします。同じ変更は繰り返し通知しません。送信に失敗したときは、基準を変えずに終了コード 3 で終わり、次の実行で送り直します。
5. 走査に成功し、通知の送信にも失敗していなければ、`last-success` を更新します（変更がない回や送信待ちの回も含みます）。[日次ヘルスチェック](../updates/README.md)の死活確認や、監視エラー通知での最終成功時刻の表示に使います。`last-scan` には成功した走査を始めた時刻を記録し、次回の走査で変更を journal に記録するときの `since` の値として使います（通知の送信に失敗した回も、状態の保存に成功していれば更新します）。

Slack 通知に入れるのは、日時、変更の種類、パスだけです（文面と間隔は変えません）。一覧は 10 件までで、11 件目以降のパスは journal で見られます。パスのうち、英数字と一部の記号（`.`、`_`、`/`、`-` など）以外の文字は `?` に置き換え、200 文字を超えた部分は省略します。

状態は `/var/lib/portfolio-file-watch/`（`root:root`、`0700`）に保存します。

| ファイル | 中身 |
|---|---|
| `state.json` | 基準、まだ通知していない変更のパスと最初に見つけた時刻、最後に通知を送った時刻、再照合待ちの情報 |
| `last-success` | 最後に走査と通知が両方成功した時刻（変更がない回や送信待ちの回を含む）。日次ヘルスチェックの死活確認と、監視エラー通知の最終成功時刻の表示に使用 |
| `last-scan` | 最後に成功した走査を始めた時刻（`--init` 時および通知の送信に失敗した回も、状態の保存に成功していれば更新）。次回の走査で journal に出力する `since` の値に使用 |
| `owners.json` | 監視対象パスとパッケージの対応（削除されたファイルの持ち主の照合に使用） |
| `accounts.json` | 前回の走査での権限のあるユーザー・グループのハッシュ一覧 |
| `lock` | 多重起動を防ぐロックファイル |

ディスクの空き不足などで状態を保存できないときも、通知は送ります。保存できるまで、同じ通知が約 5 分ごとに届きます。間隔を守るために、最後に送った時刻を `/run/portfolio-file-watch/` にも置きます。

設定作業の間だけ通知を止める機能はありません。対象のファイルを変更すると、作業ごとに 1〜3 通の通知が届きます。

## 対象の一覧

ディレクトリは、サブディレクトリの中も含みます。

| 対象 | 理由 |
|---|---|
| `/etc/ssh/`、`/etc/sudoers`、`/etc/sudoers.d/`、`/etc/systemd/system/`、`/usr/local/bin/` | ログインの設定、権限、起動するプログラムを変更できる |
| `/root` と、`/home` の直下の全ユーザーの `.ssh`、`.ssh/authorized_keys`、`.ssh/authorized_keys2` | 侵入後の永続化（ログイン手段の維持）に使われる |
| `/etc/crontab`、`/etc/cron.d/`、`/etc/cron.hourly/`、`/etc/cron.daily/`、`/etc/cron.weekly/`、`/etc/cron.monthly/`、`/etc/cron.yearly/`、`/var/spool/cron/` | 侵入後の永続化（プログラムの定期実行）に使われる |
| `/usr/local/sbin/` | 通知、バックアップ、ファイアウォールなどのスクリプトがあり、root で動く |
| `/etc/nginx/`、`/etc/portfolio/` | 防御の設定を緩められる。バックアップの公開鍵を替えられる |
| `/etc/credstore/` | 通知やバックアップの送信先を替えられる |
| `/etc/ld.so.preload`、`/etc/passwd`、`/etc/group`、`/etc/polkit-1/rules.d/` | すべてのプロセスへのライブラリの読み込み、ユーザーとグループの追加、権限の許可に使われる |
| `/etc/postgresql/` | DB に接続できるユーザーとロールの対応を変更できる |
| `/etc/pam.d/` | ログインと `sudo` の認証を弱められる |
| `/etc/apt/apt.conf.d/`、`/etc/update-motd.d/` | パッケージの更新やログインのときに、root でコマンドを実行させられる |

- `/etc/credstore/` のファイルは秘密情報なので、中身を開きません。代わりに、大きさ、更新日時（mtime）、状態の変更日時（ctime）、inode 番号を比べます。
- 16 MiB を超えるファイルも中身を読まず、`/etc/credstore/` と同じ項目を比べます。巨大な `authorized_keys` を置かれて、走査がタイムアウトするのを防ぐためです。
- `.ssh` の中のほかのファイル（秘密鍵など）は開きません。
- snap が更新のたびに `/etc/systemd/system/` に作るマウントユニットと、そのユニットへのリンクは、snapd が生成する内容と完全に一致するときだけ、監視の対象から除外します。

## 準備と適用

1. VM で[通知](../notify/README.md)を設定します。`slack-relay-url` と `slack-relay-key` は既存のものを使います。
2. [VM の初期設定の手順 1](../base/README.md) と同じ方法で、`infra/server/` を VM のホームディレクトリにコピーします。
3. 最初の配置では、`--init` を付けて実行します。今の状態が基準になるので、VM に身に覚えのない変更がないことを先に確かめます。

   ```bash
   sudo bash ~/server/file-watch/apply-file-watch.sh --init
   ```

4. 続けて[日次ヘルスチェック](../updates/README.md)を配置します。`/usr/local/sbin/portfolio-health.sh` が変わったときは、1〜2 分後に通知が 1 通届きます。

   ```bash
   sudo bash ~/server/updates/apply-updates.sh
   ```

2 回目からは、`--init` を付けずに実行します。

```bash
sudo bash ~/server/file-watch/apply-file-watch.sh
```

前提を確認してから、動いているタイマーを止め、プログラムとユニットを配置します。続けてサービスを 1 回実行し、結果を確かめてからタイマーを開始します。プログラムやユニットの中身が変わったときは、その変更の通知が届きます。

`[NG]` になったときの状態は、次のとおりです。画面のメッセージとログで原因を確認し、修正後に再実行します。

| いつ | 状態 |
|---|---|
| 配置を始める前 | ファイルは変更していない。動いていたタイマーは再開する |
| 配置を始めた後 | タイマーは無効になっている |
| 通知の送信だけに失敗したとき | タイマーは動いている。1 分ごとに再送する |

## 動作の確認

```bash
systemctl list-timers portfolio-file-watch.timer
sudo stat -c '%y' /var/lib/portfolio-file-watch/last-success
sudo journalctl -u portfolio-file-watch.service -n 50 --no-pager
```

`last-success` が 1 分ごとに更新されていることを確認します。変更がない回は、このサービスのログに何も出力されません。

通知を試すときは、空のファイルを作り、Slack に「追加」が届いてから削除します。削除の通知は、最初の通知から約 5 分後に届きます。

```bash
sudo touch /etc/portfolio/file-watch-test
```

```bash
sudo rm /etc/portfolio/file-watch-test
```

テストは、Linux の検証用 VM で root として実行します。一時ディレクトリだけを使い、Slack には送信しません。

```bash
sudo python3 -B ~/server/file-watch/tests/test_file_watch.py
```

## 通知が届いたとき

通知されたすべての変更について、自分の作業か自動更新によるものだと説明できるかを確認します。`--since` には、通知の「ログ確認」にある日時より少し前を入れます。

1. 変更の一覧を、省略された分も含めて確認します。

   ```bash
   sudo journalctl -u portfolio-file-watch.service --since "<日時> UTC" --no-pager
   ```

   ログに「（読み取れません）」と付いているファイルは、読み取れるようになるまで、中身の変更を検知できません。読み取れない原因も調べます。

2. 変更があった時間帯の、`sudo` で実行されたコマンドと SSH のログインを確認します。

   ```bash
   sudo journalctl -t sudo -t sshd --since "<日時> UTC" --no-pager
   ```

3. 変更の時刻が、パッケージの更新の時刻と一致するかを確認します。

   ```bash
   sudo tail -n 40 /var/log/apt/history.log
   ```

4. 変更されたファイルの更新日時と所有者を確認します。`/etc/credstore/` のファイルの中身は、画面に表示しません。

   ```bash
   sudo stat <変更されたファイルのパス>
   ```

すべて説明できれば、対応は不要です。1 件でも説明できない変更があれば、侵入とみなし、非公開リポジトリの手順書に従って、本番のキルスイッチを実行します。

## 監視のエラーが通知されたとき

監視が 3 回続けて失敗したときに、1 回だけ届きます。直った後に再び 3 回続くと、もう一度届きます。失敗が続いている間は、ファイルの変更が通知されないことがあります。

1. ログで原因を確認します。

   ```bash
   sudo journalctl -u portfolio-file-watch.service -n 50 --no-pager
   ```

2. 基準（`state.json`）がないか形式が違うときは、「[基準がないとき](#基準がないとき)」に進みます。
3. ディスクの空き不足や障害、読み取れないファイル、メモリ不足など、原因を説明できるときは、その原因を取り除きます。次の実行から監視が再開し、止まっていた間の変更もまとめて通知されます。
4. 原因を説明できなければ、侵入とみなし、非公開リポジトリの手順書に従って、本番のキルスイッチを実行します。

タイマー自体を停止されたときは、この通知は届きません。7:20 の日次ヘルスチェックで `[NG]` になります。

## 基準がないとき

`state.json` が消えたか壊れたときは、今の状態を新しい基準にせず、エラーで終わります。監視は止まり、数分後に「監視のエラー」の通知が届きます。

1. 誰が、いつ消したか、または壊したかを調べます。「[通知が届いたとき](#通知が届いたとき)」と同じログに加えて、ファイルの状態を確認します。

   ```bash
   sudo ls -la --time-style=full-iso /var/lib/portfolio-file-watch/
   ```

2. `state.json` にあった、まだ通知していない変更も調べます。最後に届いた通知より後の、このサービスのログにパスが残っています。監視が止まっていた間の変更は通知されないので、対象のファイルに身に覚えのない変更がないかも確かめます。
3. 説明できなければ、基準を作り直さずに、「[通知が届いたとき](#通知が届いたとき)」と同じように侵入とみなします。
4. 説明できたときだけ、基準を作り直します。壊れた `state.json` が残っていれば、先に別の名前に変えます。

   ```bash
   sudo mv /var/lib/portfolio-file-watch/state.json /var/lib/portfolio-file-watch/state.json.broken
   ```

   ```bash
   sudo bash ~/server/file-watch/apply-file-watch.sh --init
   ```

## 対象を変えるとき

1. `portfolio-file-watch.py` の先頭にある対象の一覧と、この README の「[対象の一覧](#対象の一覧)」を変更します。
2. `infra/server/` を VM にコピーし直し、`--init` を付けずに `apply-file-watch.sh` を実行します。
3. プログラム自体の「変更」と、追加した対象にあるファイルの「追加」、外した対象にあったファイルの「削除」が通知されます。一覧が変更の内容と合っていることを確認します。

## 撤去

```bash
sudo systemctl disable --now portfolio-file-watch.timer
sudo rm -f /etc/systemd/system/portfolio-file-watch.timer /etc/systemd/system/portfolio-file-watch.service
sudo rm -f /usr/local/sbin/portfolio-file-watch.py
sudo rm -rf /var/lib/portfolio-file-watch /run/portfolio-file-watch
sudo systemctl daemon-reload
```

このままでは日次ヘルスチェックが `[NG]` になるので、`portfolio-health.sh` から項目 11 を外したバージョンを[配置](../updates/README.md)します。
