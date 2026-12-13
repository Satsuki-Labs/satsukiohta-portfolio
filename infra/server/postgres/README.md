# 本番 VM（portfolio-web）の PostgreSQL 16 設定手順

本番の VM（`portfolio-web`、メモリ 1GB）で PostgreSQL 16 を Unix ソケットと peer 認証のみで動かし、メモリ使用量を抑えた設定を適用するためのファイルと手順です。IP アドレス、管理用ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- TCP では待ち受けず（`listen_addresses = ''`）、ローカルの Unix ソケット（`/var/run/postgresql/.s.PGSQL.5432`）のみで接続を受けます。
- DB ロールにパスワードは付けず、`pg_hba.conf` と `pg_ident.conf` による peer 認証とユーザー対応表（map `portfolio`）で、許可した Linux ユーザーと DB ロールの組だけを通します。
- `apply-postgres.sh` は、最初に `hostname -s` が `portfolio-web` であることと root であることを確認し、前提を満たさない場合は何も変更せずに終了します。配置・検証・再起動に失敗した場合は、動かす直前の状態へ自動で戻します。

## ファイル一覧

- `portfolio.conf`：PostgreSQL 16 の追加設定（`/etc/postgresql/16/main/conf.d/portfolio.conf` に配置）
- `pg_hba.conf`：認証設定（`/etc/postgresql/16/main/pg_hba.conf` を置き換え）
- `pg_ident.conf`：peer 認証の Linux ユーザー・DB ロール対応表（`/etc/postgresql/16/main/pg_ident.conf` を置き換え）
- `apply-postgres.sh`：前提確認・バックアップ・3 ファイルの配置・事前検証・再起動・反映確認を行うスクリプト

## 設定値の一覧（`portfolio.conf`）

パッケージの `postgresql.conf` は書き換えず、`conf.d/portfolio.conf` に以下の 15 項目だけを置きます。

| 設定 | 値 | 既定 | 理由 |
|---|---|---|---|
| `listen_addresses` | `''`（空） | `localhost` | TCP で待ち受けず Unix ソケットだけで受ける |
| `ssl` | `off` | `on` | TCP で待たないため使わない（既定では作り置きの証明書を読む） |
| `max_connections` | `20` | `100` | 既定の 100 では接続が増えたときにメモリが尽きるため 20 に絞る |
| `shared_buffers` | `32MB` | `128MB` | データは数十 MB までの見込みであり、メモリ 1GB に合わせて抑える |
| `work_mem` | `2MB` | `4MB` | 並べ替え 1 回ごとの上限を小さくし、接続が重なったときの消費を抑える |
| `maintenance_work_mem` | `16MB` | `64MB` | 表が小さいため、保守処理のメモリ上限を抑える |
| `autovacuum_max_workers` | `1` | `3` | 表が小さく同時に複数動かす必要がないため 1 に抑える |
| `max_parallel_workers` | `0` | `8` | 共有 CPU 2 コアの小さい VM で並列ワーカーを起こさない |
| `max_parallel_workers_per_gather` | `0` | `2` | 問い合わせごとの並列処理を起こさない |
| `jit` | `off` | `on` | 小さい問い合わせでは効果がなく、動くとメモリを使うため無効にする |
| `huge_pages` | `off` | `try` | 小さい VM で huge pages は使わない |
| `effective_cache_size` | `128MB` | `4GB` | 問い合わせ計画の見積もり用の値であり、実際のメモリ量に合わせる |
| `timezone` | `'Etc/UTC'` | クラスタ作成時の地域 | サーバーの時計に合わせ UTC を明示し、環境で変わらないようにする |
| `log_timezone` | `'Etc/UTC'` | クラスタ作成時の地域 | ログの時刻も UTC を明示し、環境で変わらないようにする |
| `log_min_duration_statement` | `1000` | 無効（`-1`） | 1 秒（1000 ms）を超えた SQL 文をログに残す |

## 実行手順

### 1. VM に写す（手元の PC → VM）

[`../base/README.md`](../base/README.md) の手順 1 と同じつなぎ方で、`infra/server/` に加えて、リポジトリのルートの `db/` も VM の `~/` に写します（VM 上に `~/server/postgres/` と `~/db/` ができます）。

Windows から写すと実行権限が付かないことがあるため、VM に SSH で入ったあとで実行権限を付けます。

```bash
chmod +x ~/server/postgres/*.sh ~/db/*.sh ~/db/tests/*.sh
```

### 2. PostgreSQL 16 を入れる（VM）

Ubuntu の main リポジトリから `postgresql-16` をインストールします。入れた直後は既定の設定で `127.0.0.1` と `::1` の 5432 番を待ち受けますが、ファイアウォールは外から 5432 番を通しません。次の手順で TCP の待ち受けをなくします。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends postgresql-16
```

### 3. `apply-postgres.sh` を動かす（VM）

`sudo` で実行します。何度動かしても同じ結果になります。反映のために `postgresql@16-main.service` が再起動するため、数秒間は DB に接続できません。

```bash
sudo ~/server/postgres/apply-postgres.sh
```

- 出力のすべての確認項目（サービス状態、TCP 5432 待ち受けなし、Unix ソケット、`SHOW` 15 項目、`pg_file_settings`、`pg_hba_file_rules`、`pg_ident_file_mappings`、`server_encoding`、`pg_extension`）が `[OK]` で、`NG: 0` であることを確かめます。
- 末尾のメモリ使用量（`MemoryCurrent` と `free -m`）は参考値であり、`OK / NG` の件数には含まれません。

### 4. ロール・DB・最初の表を作る（VM）

`db/migrate.sh` を `--step` 付きで実行し、各 SQL の中身と表・権限の変化を画面で確認しながら適用します。詳細は [`../../../db/README.md`](../../../db/README.md) を参照してください。

```bash
sudo ~/db/migrate.sh --step
```

## まだ入っていないもの

以下の項目は後の工程で追加するため、この段階では入れていません。

- Linux ユーザー `portfolio_deploy` と `portfolio_api` の作成（今回は DB ロールのみ作成）
- `deploys`・`schema_migrations` 以外の表と処理用ロール、バックアップ用ロール
- 毎朝の状態確認が DB を読むための `pg_ident.conf` の行
- PostgreSQL の systemd ユニットに対するメモリ上限の設定

## 戻し方

### 設定を初回適用前の状態に戻す

初回実行時に `/var/lib/portfolio/postgres-backup/` へ退避した `pg_hba.conf` と `pg_ident.conf` を写し戻し、`conf.d/portfolio.conf` を削除して再起動します。

```bash
sudo cp -a /var/lib/portfolio/postgres-backup/pg_hba.conf /etc/postgresql/16/main/pg_hba.conf
sudo cp -a /var/lib/portfolio/postgres-backup/pg_ident.conf /etc/postgresql/16/main/pg_ident.conf
sudo rm -f /etc/postgresql/16/main/conf.d/portfolio.conf
sudo systemctl restart postgresql@16-main.service
```

### PostgreSQL ごと削除する

クラスタとデータベース内のデータもすべて消去されます。

```bash
sudo apt-get purge postgresql-16 postgresql-common postgresql-client-16
```
