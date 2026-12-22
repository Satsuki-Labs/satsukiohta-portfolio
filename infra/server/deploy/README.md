# 本番 VM（portfolio-web）のデプロイジョブ

`portfolio-deploy.timer` が毎時 02 分から 5 分おきに `portfolio-deploy.service` を起動します。[GitHub Pages に公開した](../../release/README.md) `latest.json` のリリース番号が、`/opt/portfolio/releases/` にある番号の最大より大きいときだけ、専用ユーザー `portfolio_deploy` が API を更新します。公開元は `https://satsuki-labs.github.io/satsukiohta-portfolio/` です。検証時は `PORTFOLIO_DEPLOY_BASE_URL` で HTTPS の公開元を変更できます。

1. DB の適用済みマイグレーションが足りていることを確認し、アーカイブのサイズ、SHA-256、展開した `VERSION` を照合します。
2. `deploys` に開始を記録し、`releases/<番号>-<SHA>/` に配置します。`/opt/portfolio/current` を切り替え、API の起動失敗回数をリセットして再起動します。polkit で許可する操作は `portfolio-api.service` の `reset-failed` と `restart` だけです。
3. Unix ソケットから `/api/health` が 30 秒以内に 200 を返さなければ、前のバージョンに戻して再起動・確認します。戻り先がない場合や、戻しても起動できない場合は、次の回に再試行します。新しい修正版があれば適用します。
4. 中断した場合は次の回に `deploy-state.json` と DB の履歴を照合して再開します。自動デプロイの成功後は、手動で戻した分も含め、最後に成功した順に 3 バージョンを残します。`manual-` で始まるディレクトリは削除しません。
5. 適用結果を Slack に通知し、送信済みの ID を `notified-id` に残します。取得や照合など適用前の失敗はログに出します。適用前の失敗、復旧待ち、通知の失敗がある間は Healthchecks.io へのハートビートを止めます。未送信の結果は次の回に再送します。

## 準備

1. 手元の PC でリポジトリのルートから PowerShell でビルドします。デプロイジョブは自動更新の対象外です。ジョブ本体や依存パッケージを更新した場合もこの手順で反映します。

   ```powershell
   $env:GOOS='linux'; $env:GOARCH='amd64'; $env:CGO_ENABLED='0'; go build -trimpath -ldflags='-s -w' -o infra/server/deploy/portfolio-deploy ./cmd/deploy
   ```

2. [VM の初期設定の手順 1](../base/README.md) と同じ方法で、`infra/server/` と `db/` を VM のホームディレクトリにコピーします。VM で [PostgreSQL](../postgres/README.md) と[通知](../notify/README.md)を設定し、[マイグレーション](../../../db/README.md)を 0005 まで含めて適用します。`polkit.service` が稼働していることも確認します。
3. Healthchecks.io に名前 `portfolio-web deploy`、Period 5 分、Grace 20 分のチェックを作成します。VM で次を実行し、入力を求められたら Ping URL を貼り付けます。Slack の `slack-relay-url` と `slack-relay-key` は既存のものを使います。

   ```bash
   sudo bash ~/server/notify/put-credential.sh hc-ping-deploy
   sudo bash ~/server/notify/put-credential.sh --list
   ```

## 反映

VM を作り直した場合も、[API のユニット](../api/README.md)を先に配置します。

```bash
sudo bash ~/server/api/apply-api.sh
sudo bash ~/server/deploy/apply-deploy.sh
systemctl list-timers portfolio-deploy.timer
readlink /opt/portfolio/current
```

`apply-deploy.sh` は実行中のタイマーを止め、前提を確認してから、ユーザーと配置先を用意します。実行ファイルは `/usr/local/bin/portfolio-deploy`（root 所有）、ユニットは `/etc/systemd/system/`、ルールは `/etc/polkit-1/rules.d/50-portfolio-deploy.rules` に置きます。サービスを 1 回実行し、成功した場合だけタイマーを有効にします。`[OK]` と次回の実行時刻を確認してください。`[NG]` の場合はタイマーが無効になるため、ログで原因を確認して修正後に再実行します。

## ログの見方

```bash
sudo journalctl -u portfolio-deploy.service -n 50 --no-pager
sudo journalctl -u portfolio-api.service -n 50 --no-pager
systemctl show portfolio-deploy.service -p Result -p MemoryPeak
```

## 止め方と戻し方

次のコマンドで定期実行を止めます。API は稼働を続けます。すでに開始した処理は完了を待ち、サービスが `inactive` または `failed` になったことを確認します。停止中はハートビートも止まります。

```bash
sudo systemctl disable --now portfolio-deploy.timer
systemctl show portfolio-deploy.service -p ActiveState
```

ジョブの変更を戻す場合は、以前の実行ファイル、ユニット、ルールを手元で用意して、再度 `apply-deploy.sh` を実行します。タイマーだけを再開するときは `sudo systemctl enable --now portfolio-deploy.timer` を実行します。

## 手動のロールバック

通常は main で変更を打ち消し、新しいバージョンとして公開します。急ぐ場合は VM で一覧を確認し、`<番号>-<SHA>` を実際のディレクトリ名に置き換えて実行します。

```bash
ls -la /opt/portfolio/releases/
sudo -u portfolio_deploy /usr/local/bin/portfolio-deploy rollback '<番号>-<SHA>'
readlink /opt/portfolio/current
```

定期実行とのロックを最大 60 秒待ちます。中断したデプロイが残っていれば、先に片付けます。切り替え、再起動、動作確認、履歴の記録は自動のときと同じです。通知は次の定期実行で送ります。元のディレクトリが残るため、同じリリース番号で自動的に元に戻ることはありません。

### 手動配置のバージョンに戻す場合

`manual-` で始まるディレクトリに限り、[タイマーを止めて](#止め方と戻し方)から手で切り替えます。未完了のデプロイの記録（`/opt/portfolio/deploy-state.json`）が残っていると、次の定期実行がその戻り先に切り替えるため、あわせて削除します。未完了の履歴は、次の定期実行が API を再起動して確認し、`rolled_back` にします。次の `manual-…` を一覧にある名前に置き換えます。この操作は DB の履歴には残りません。

```bash
target='/opt/portfolio/releases/manual-…'
test -x "$target/bin/portfolio-api" &&
  sudo ln -sT "$target" /opt/portfolio/.manual-current &&
  sudo mv -Tf /opt/portfolio/.manual-current /opt/portfolio/current &&
  sudo systemctl reset-failed portfolio-api.service &&
  sudo systemctl restart portfolio-api.service &&
  curl --fail --retry 30 --retry-delay 1 --retry-all-errors --unix-socket /run/portfolio-api/api.sock http://localhost/api/health &&
  sudo rm -f /opt/portfolio/deploy-state.json &&
  echo '[OK] 切り替えました'
```

`[OK]` と表示されたら、必要に応じてタイマーを再開します。表示されないときは途中で失敗しています。タイマーは止めたまま、ログで原因を確認してください。

### DB だけを復元した場合

DB を復元するときは、先に[タイマーを止めます](#止め方と戻し方)。復元の後に `/opt/portfolio/deploy-state.json` が残っていると、DB の履歴と食い違うため、デプロイジョブは何も変えずにエラーで終了します。次の順に対応してください。

1. 使用中のバージョンと、残っている記録を確認します。

   ```bash
   readlink /opt/portfolio/current
   sudo cat /opt/portfolio/deploy-state.json
   ```

2. `deploy-state.json` があれば、API が応答していても、[手動配置のバージョンに戻す手順](#手動配置のバージョンに戻す場合)のコマンドを実行します。`target=` には、`deploy-state.json` の `previous` のパスを指定します。`[OK]` と表示されれば、`deploy-state.json` も削除されています。
3. 使用中のバージョンが `<番号>-<SHA>` の形なら、同じ名前を指定して実行し、復元で消えた履歴を記録し直します。

   ```bash
   sudo -u portfolio_deploy /usr/local/bin/portfolio-deploy rollback "$(basename "$(readlink /opt/portfolio/current)")"
   ```

4. `deploy-state.json` の `target` をもう一度適用する場合は、[次の節](#ロールバックしたリリースをもう一度適用する場合)の手順でそのディレクトリを削除します。削除しないと、次の番号が公開されるまで適用されません。
5. `sudo systemctl enable --now portfolio-deploy.timer` でタイマーを再開し、次回の実行が成功することを確認します。

`previous` が `null` の場合は、手順 2〜4 の代わりに、`deploy-state.json`、`current`、`releases/` の下の `target` のディレクトリを `sudo` で削除します。タイマーを再開すると、最初のデプロイからやり直します。

### ロールバックしたリリースをもう一度適用する場合

[タイマーを止め](#止め方と戻し方)、公開中の `latest.json` と `releases/` の一覧、`current` を確認します。失敗した最新のバージョンが使用中でなく、復旧待ちの状態ファイルもない場合に限り、そのディレクトリだけを削除します。番号の最大値が下がるため、次回の実行で再取得します。

```bash
name='<番号>-<SHA>'
dir="/opt/portfolio/releases/$name"
if [[ "$name" =~ ^[0-9]+-[0-9a-f]{40}$ ]] && [[ -d "$dir" && ! -e /opt/portfolio/deploy-state.json ]] &&
   current="$(readlink -e /opt/portfolio/current)" && [[ "$current" != "$dir" ]]; then
  sudo -u portfolio_deploy rm -r -- "$dir"
fi
sudo systemctl enable --now portfolio-deploy.timer
```
