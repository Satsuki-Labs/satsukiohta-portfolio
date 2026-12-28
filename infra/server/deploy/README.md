# 本番 VM（portfolio-web）のデプロイジョブ

`portfolio-deploy.timer` が毎時 02 分から 5 分おきに `portfolio-deploy.service` を起動します。[GitHub Pages に公開した](../../release/README.md) `latest.json` のリリース番号が、`/opt/portfolio/releases/` にある番号の最大より大きいときだけ、専用ユーザー `portfolio_deploy` が API とサイトを更新します。公開元は `https://satsuki-labs.github.io/satsukiohta-portfolio/` です。検証時は `PORTFOLIO_DEPLOY_BASE_URL` で HTTPS の公開元を変更できます。

`/opt/portfolio/` に置くもの：

| パス | 内容 |
|---|---|
| `releases/<番号>-<SHA>/` | デプロイジョブが配置したバージョン。番号はリリース番号、SHA は commit |
| `releases/.staged-<番号>-<SHA>/` | 未適用のマイグレーションがあるリリースを検証後に退避したディレクトリ。失敗しても残し、再試行時にアーカイブを取り直さない。別のリリースが公開されると削除する |
| `releases/manual-…/` | デプロイジョブの導入前に、以前の `apply-api.sh` で配置したバージョン。デプロイジョブは削除しない |
| `current` | 使用中のバージョンを指すシンボリックリンク。Nginx は `current/site/` のページを配信する |
| `assets/_astro/` | CSS など、ファイル名に内容のハッシュが付くファイル。残っているバージョンの `site/_astro/` のファイルをまとめて置き、Nginx が `/_astro/` で配信する |
| `deploy-state.json` | 進行中のデプロイの状態。主な項目として、`target` は適用するバージョン、`previous` は戻り先、`manual` は手動のロールバックなら `true`、`failure_logged` は定期実行が `<対象>: failed` をログに出し終えていれば `true`（省略時は `false` として扱う）。デプロイが終わると削除する |
| `migration-state.json` | 未適用のマイグレーションがあるリリースでの、バックアップの成功・失敗時刻、続けて失敗した回数、Slack に通知したかを記録するファイル。DB の番号が足りたと確かめたとき、または別のリリースが公開されたときに削除する |
| `notified-id` | Slack への通知を処理し終えた `deploys` の `deploy_id` |

## 処理の流れ

1. Nginx の確認用ソケット（`/run/portfolio-nginx-check.sock`）の `/nginx-status` が 204 を返すことを確認します。返らなければ、中断したデプロイが残っていても、何も変えずにエラーで終了します。手動のロールバックでも同じです。
2. `latest.json` を取得し、公開中のリリースに置き換えられた古い `.staged-*` と `migration-state.json` があれば削除します（CDN が古い `latest.json` を返すことがあるため、公開中より番号が大きいものは残します）。公開中のリリース番号がすでに配置済みでなければ、対象と同じ `.staged-*` が残っている場合はそれを使い、なければアーカイブをダウンロードしてサイズ、SHA-256、展開した `VERSION` の commit、`site/index.html` を検証します。
3. DB の `schema_migrations` の最大番号を確認します。`latest.json` の `migration` 以上なら、マイグレーションの処理（バックアップを含む）を飛ばし、`migration-state.json` があれば削除して手順 5 に進みます。
4. 未適用のマイグレーションがあるときは、検証済みの一時ディレクトリを `releases/.staged-<番号>-<SHA>/` に移動し、`db/migrations/` の存在を確認してから次の順に進みます（`db/migrations/` がない古いリリースではバックアップも適用も行わずにエラーにします）。
   - `systemctl --no-ask-password start portfolio-backup.service` でバックアップを取り、終了まで待ちます。同じリリースで成功したバックアップは 24 時間使い回します。バックアップのユニットが動いて失敗したときは 6 時間待機します（その間に人が手動でバックアップを成功させていれば、次の実行で先に進みます）。
   - `/usr/local/sbin/portfolio-migrate.sh --dir <展開先>/db/migrations` を実行して未適用分を適用し、適用後に DB の最大番号を読み直して足りていることを確認し、`migration-state.json` を削除します。
   - マイグレーション SQL の適用失敗、またはバックアップのユニットを開始できない失敗が同じリリースで 2 回続けて起きたら、Slack に 1 通だけ通知します。バックアップのユニット自体が動いて失敗したときは、`portfolio-run-report.sh` から通知されるため重ねて送りません。いずれの失敗でも新しいバージョンには切り替えず、前のバージョンが動き続け、ハートビートを止めます。
5. `site/_astro/` のファイルを `assets/_astro/` に追加します。同じ名前のファイルは置き換えます。
6. DB の `deploys` テーブルに開始の行を追加し、`deploy-state.json` を作成して、バージョンを配置します。`current` を切り替え、API の起動失敗回数をリセットして再起動します。polkit で許可する操作は `portfolio-api.service` の `reset-failed`・`restart` と、`portfolio-backup.service` の `start` だけです。
7. 30 秒以内に次の 2 つを確認できなければ、前のバージョンに戻して再起動し、同じ確認をします。戻すのはプログラムだけで、適用済みのマイグレーションは戻しません。VM か Nginx が停止しているときは、戻さずにエラーで終了し、次回以降の実行で再起動と確認をやり直します。
   - API の Unix ソケットの `/api/health` が 200 を返す
   - Nginx の確認用ソケットの `/` が 200 を返し、ページの `<meta name="commit">` が `VERSION` の commit と一致する（`site/` がないバージョンでは確認しない）
8. 戻り先がない場合や、戻しても起動できない場合は復旧待ちとし、定期実行が `<対象>: failed` を 1 回だけログに出して `failure_logged` を記録し、次回の実行で起動を再試行します。それでも起動せず、新しいリリースが公開されていれば、それを適用します。手動のロールバックで失敗したときは、次の定期実行が `<対象>: failed` を 1 回だけ出します。復旧した場合は `<対象>: rolled_back`（戻り先がないときは `<対象>: succeeded`）を 1 行出します。
9. 成功とロールバックの結果、復旧できない状態、マイグレーションの連続失敗を Slack に通知します。履歴に `failed` と記録したデプロイは通知しません。取得や照合など、そのほかの適用前の失敗はログにだけ出力します。
10. 適用前の失敗（マイグレーション・バックアップの失敗を含む）、復旧待ち、通知の失敗がある間は、Healthchecks.io へのハートビートを止めます。未送信の結果は次回の実行で再送します。

途中で中断した場合は、次回の実行で `deploy-state.json` と DB の履歴を照合します。`current` の切り替え後なら続きから再開します。切り替え前なら、使用中のバージョンで API を再起動して起動を確認し、中断した分を終了扱いにして、最新のリリースを確認し直します。

自動デプロイの成功後は、手動で戻した分も含め、最後に成功した日時が新しい順に 3 バージョンを残します。続けて、残ったどのバージョンも使わないファイルを `assets/_astro/` から削除します。

## 準備

1. 手元の PC でリポジトリのルートから PowerShell でビルドします。

   ```powershell
   $env:GOOS='linux'; $env:GOARCH='amd64'; $env:CGO_ENABLED='0'; go build -trimpath -ldflags='-s -w' -o infra/server/deploy/portfolio-deploy ./cmd/deploy
   ```

   デプロイジョブ自体は自動更新の対象外です。ジョブのコードや依存パッケージを更新した場合は、ビルド、VM へのコピー、`apply-deploy.sh` の実行をやり直します。

2. [VM の初期設定の手順 1](../base/README.md) と同じ方法で、`infra/server/` と `db/` を VM のホームディレクトリにコピーします。VM で [PostgreSQL](../postgres/README.md) と[通知](../notify/README.md)を設定し、`portfolio_migrate` ロールと `pg_ident.conf` の対応を含めて反映し、[マイグレーション](../../../db/README.md)を 0005 まで含めて適用します。`polkit.service` が稼働していることも確認します。
3. Healthchecks.io に名前 `portfolio-web deploy`、Period 5 分、Grace 20 分のチェックを作成します。VM で次を実行し、入力を求められたら Ping URL を貼り付けます。Slack の `slack-relay-url` と `slack-relay-key` は既存のものを使います。

   ```bash
   sudo bash ~/server/notify/put-credential.sh hc-ping-deploy
   sudo bash ~/server/notify/put-credential.sh --list
   ```

## 反映

デプロイジョブは Nginx の確認用ソケットを使うため、先に [Nginx の設定](../nginx/README.md)を反映します。VM を作り直した場合も、[API のユニット](../api/README.md)を先に配置します。

```bash
sudo bash ~/server/api/apply-api.sh
sudo bash ~/server/deploy/apply-deploy.sh
systemctl list-timers portfolio-deploy.timer
readlink /opt/portfolio/current
```

`apply-deploy.sh` は先に前提を確認し、1 つでも満たさなければタイマーを止めずに何も変更せず終了します（`portfolio-backup.service` がまだ配置されていない場合だけ `[要確認]` を出して続行します）。その後、実行中のタイマーを止め、ユーザーと配置先を用意します。実行ファイルは `/usr/local/bin/portfolio-deploy`（root 所有）、マイグレーションスクリプトは `/usr/local/sbin/portfolio-migrate.sh`（root 所有、0755）、ユニットは `/etc/systemd/system/`、polkit のルールは `/etc/polkit-1/rules.d/50-portfolio-deploy.rules` に置きます。

続けてサービスを 1 回実行し、成功した場合だけタイマーを有効にします。新しいリリースがあれば、このときに適用されます。`[OK]` と次回の実行時刻を確認してください。`[NG]` の場合はタイマーが無効になります。画面のメッセージを確認し、サービスの実行で失敗した場合はログも確認して、修正後に再実行します。

## ログの見方と失敗したときの調べ方

```bash
sudo journalctl -u portfolio-deploy.service -n 50 --no-pager
sudo journalctl -u portfolio-api.service -n 50 --no-pager
sudo journalctl -u portfolio-backup.service -n 50 --no-pager
```

マイグレーションの適用に失敗したときは、`portfolio-deploy.service` のログに `portfolio-migrate.sh` の出力（どのファイルで失敗したか、SQL やロール不足・ロック待ちタイムアウトのエラー）が残っています。

- ロール不足（`role "…" does not exist`）のとき：VM で `sudo ~/server/postgres/apply-postgres.sh` と `sudo ~/db/migrate.sh --roles` を実行します。次の定期実行で自動的に続きから適用されます。
- SQL の誤りのとき：失敗したファイルは本番環境に適用されていないので、SQL を修正して新しいリリースを公開・承認します。
- バックアップの失敗のとき：`portfolio-backup.service` のログを確認して原因を直し、手動で 1 回バックアップ（`sudo systemctl start portfolio-backup.service`）を成功させます。6 時間の待機を待たずに次の定期実行で進みます。

## 手動で適用する

自動適用の仕組みが壊れたときは、次の手順で手動で適用します。適用が済んでいれば、次の定期実行のデプロイジョブはマイグレーションを飛ばしてそのまま切り替えに進みます。

1. [タイマーを止め](#止め方と戻し方)、実行中の `portfolio-deploy.service` が終わるのを待ちます。
2. バックアップを手動で 1 回実行し、成功を確認します。

   ```bash
   sudo systemctl start portfolio-backup.service
   sudo journalctl -u portfolio-backup.service -n 20 --no-pager
   ```

3. マイグレーションを適用します（対象ディレクトリは実際の名前に置き換えます。適用に失敗したリリースのものは、`.staged-<番号>-<SHA>` に残っています）。

   ```bash
   sudo /usr/local/sbin/portfolio-migrate.sh --dir /opt/portfolio/releases/<対象ディレクトリ>/db/migrations
   ```

   `/usr/local/sbin/portfolio-migrate.sh` 自体も壊れている場合は、手元のリポジトリの `db/` を VM の `~/` にコピーし、`sudo bash ~/db/migrate.sh --dir /opt/portfolio/releases/<対象ディレクトリ>/db/migrations` を実行します。`--dir` を付けないと、まだ公開を承認していないマイグレーションも適用されることがあります。
4. タイマーを再開します。

## 止め方と戻し方

次のコマンドで定期実行を止めます。API は稼働を続けます。すでに開始した処理は完了を待ち、サービスが `inactive` または `failed` になったことを確認します。停止中はハートビートも止まります。

```bash
sudo systemctl disable --now portfolio-deploy.timer
systemctl show portfolio-deploy.service -p ActiveState
```

再開するときは次を実行します。

```bash
sudo systemctl enable --now portfolio-deploy.timer
```

デプロイジョブの変更を戻す場合は、先に上の手順で定期実行を止め、サービスの終了と、`/opt/portfolio/deploy-state.json` がないことを確認します。`failure_logged` を含む `deploy-state.json` が残っていると、この項目に対応していないバージョンは読み込めず、エラーで終了します。残っている場合は、このファイルだけを削除せず、現在のデプロイジョブで復旧させるか、[`current` を手で切り替える場合](#current-を手で切り替える場合)の手順で、稼働するバージョンに切り替えます。その後、手元の PC で以前の commit を checkout して実行ファイルをビルドし、`infra/server/` を VM にコピーし直してから、`apply-deploy.sh` を実行します。

Nginx の設定を、確認用ソケットを追加する前に戻す場合は、デプロイジョブも同じ commit に戻します。Nginx だけを戻すと、デプロイジョブは何も適用せずエラーで終了します。先に上の手順で定期実行を止め、Nginx、デプロイジョブの順に戻します。戻している間は、リリースの公開を承認しません。戻したデプロイジョブは `assets/_astro/` にファイルを追加しないため、その間に適用したバージョンは、設定を新しくした後も CSS が 404 になります。その場合は、使用中のバージョンを指定して[手動のロールバック](#手動のロールバック)を実行すると、ファイルが追加されます。

## 手動のロールバック

手動のロールバックや `current` の手動切り替えの前に、[日次ジョブを止めて](../daily/README.md#止め方)、実行中の処理が終了するまで待ちます。戻り先のバージョンに `bin/portfolio-daily` が含まれない場合は、含むバージョンに切り替えるまで再開しません。

通常は main で変更を revert し、新しいバージョンとして公開します。この場合も[公開の承認](../../release/README.md#公開の承認と再実行)が必要です。急ぐ場合は VM で一覧を確認し、`<番号>-<SHA>` を実際のディレクトリ名に置き換えて実行します。

```bash
ls -la /opt/portfolio/releases/
sudo -u portfolio_deploy /usr/local/bin/portfolio-deploy rollback '<番号>-<SHA>'
readlink /opt/portfolio/current
```

`bin/portfolio-metrics` を含まないバージョンに戻すと、使用率の取得が毎分失敗します。先に[使用率の取得を止めます](../metrics/README.md#止め方)。次の「`current` を手で切り替える場合」も同じです。

定期実行とのロックを最大 60 秒待ちます。中断したデプロイが残っていれば、先に完了させるか、終了扱いにします。切り替え、再起動、起動確認、履歴の記録は自動のときと同じです。

通知は次の定期実行で送ります。手動のロールバックに成功した場合も、文面は「デプロイ成功」です。手動のロールバックではマイグレーションを適用せず、適用済みのマイグレーションも戻しません。ロールバック前のバージョンのディレクトリが残るため、同じリリースが自動で再適用されることはありません。

### `current` を手で切り替える場合

`portfolio-deploy rollback` は、`<番号>-<SHA>` 以外の形式を受け付けず、`deploy-state.json` に対応する開始の行が DB にないときもエラーで終了します。そのため、次の 2 つの場合は、[タイマーを止めて](#止め方と戻し方)から手で切り替えます。

- `manual-` で始まるディレクトリに戻す場合
- [DB だけを復元した場合](#db-だけを復元した場合)

`target=` の値を、切り替え先のパスに置き換えて実行します。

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

`[OK]` と表示されたら、タイマーを再開できます。表示されないときは途中で失敗しています。タイマーは止めたまま、ログで原因を確認してください。

`deploy-state.json` を削除するのは、残っていると、次の定期実行が記録された戻り先に切り替えることがあるためです。この操作は DB の履歴に残りません。未完了の開始の行があれば、次の定期実行が API を再起動して起動を確認し、`rolled_back` と記録します。

### DB だけを復元した場合

DB を復元するときは、先に[タイマーを止めます](#止め方と戻し方)。

DB だけを以前の状態に復元すると、使用中のバージョンに必要なマイグレーション番号より DB が古くなることがあります。デプロイジョブは新しいリリースがなければマイグレーションを適用しないため、復元の手順の中で[手動で適用](#手動で適用する)します。対象には、使用中のバージョンのディレクトリを指定します。

```bash
sudo /usr/local/sbin/portfolio-migrate.sh --dir /opt/portfolio/current/db/migrations
```

`releases/` にある最大の番号のディレクトリは使いません。ロールバックしたリリースの、問題のあるマイグレーションを適用してしまうことがあるためです。使用中のバージョンに `db/migrations/` がない場合（この仕組みより前のリリース）は、そのバージョンの commit（`/opt/portfolio/current/VERSION`）をチェックアウトし、その `db/` を VM にコピーして `sudo bash ~/db/migrate.sh` を実行します。

また、復元の後に `deploy-state.json` に対応する開始の行が DB にないと、デプロイジョブは `current`、`releases/`、DB の履歴を変えずにエラーで終了します。次の順に対応してください。

1. 使用中のバージョンと `deploy-state.json` を確認し、`previous`、`target`、`manual` の値を控えます。ファイルがなければ手順 3 に進みます。

   ```bash
   readlink /opt/portfolio/current
   sudo cat /opt/portfolio/deploy-state.json
   ```

2. API が応答していても、[`current` を手で切り替える場合](#current-を手で切り替える場合)のコマンドを、`target=` に `previous` のパスを指定して実行します。`[OK]` と表示されれば、`deploy-state.json` も削除されています。
3. 使用中のバージョンが `<番号>-<SHA>` の形式なら、そのバージョンを指定して手動のロールバックを実行し、使用中のバージョンの成功を DB の履歴に追加します。

   ```bash
   sudo -u portfolio_deploy /usr/local/bin/portfolio-deploy rollback "$(basename "$(readlink /opt/portfolio/current)")"
   ```

4. 控えた `target` をもう一度適用する場合は、`manual` の値に応じて手順を選びます。
   - `true` の場合は、`releases/` にある `target` のディレクトリを削除せず、控えた `target` を指定して[手動のロールバック](#手動のロールバック)を実行します。
   - `false` の場合は、[リリースをもう一度適用する場合](#リリースをもう一度適用する場合)の手順で、`releases/` にそのディレクトリがあれば削除します。残っていると、次の番号が公開されるまで適用されません。
5. タイマーを再開し、次回の実行が成功することを確認します。

`previous` が `null` の場合は、最初のデプロイの途中です。手順 2〜4 の代わりに次を実行し、`[OK]` と表示されたらタイマーを再開すると、最初のデプロイからやり直します。`name=` には `target` の値を指定します。

```bash
name='<番号>-<SHA>'
if [[ "$name" =~ ^[0-9]+-[0-9a-f]{40}$ ]]; then
  sudo rm -rf -- "/opt/portfolio/releases/$name" &&
    sudo rm -f -- /opt/portfolio/current /opt/portfolio/deploy-state.json &&
    echo '[OK] 削除しました'
else
  echo '[NG] name の形式が正しくないため、削除していません' >&2
fi
```

### リリースをもう一度適用する場合

ロールバックなどで使わなくなったリリースのうち、公開中の `latest.json` と同じ番号のものは、ディレクトリを削除すると再び適用されます。`releases/` にある番号の最大が公開中の番号より小さくなり、次回の実行で取得し直すためです。先に[タイマーを止め](#止め方と戻し方)、公開中の番号と一覧を確認します。

```bash
curl -fsS https://satsuki-labs.github.io/satsukiohta-portfolio/latest.json
ls -la /opt/portfolio/releases/
```

次のコマンドは、使用中でなく、`deploy-state.json` もない場合だけ削除します。

```bash
name='<番号>-<SHA>'
dir="/opt/portfolio/releases/$name"
if [[ "$name" =~ ^[0-9]+-[0-9a-f]{40}$ ]] && [[ -d "$dir" && ! -e /opt/portfolio/deploy-state.json ]] &&
   current="$(readlink -e /opt/portfolio/current)" && [[ "$current" != "$dir" ]]; then
  sudo -u portfolio_deploy rm -r -- "$dir" && echo "[OK] $name を削除しました"
else
  echo '[NG] 条件を満たさないため、削除していません' >&2
fi
```

`[OK]` と表示されたら、タイマーを再開します。
