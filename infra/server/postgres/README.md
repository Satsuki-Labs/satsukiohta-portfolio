# 本番 VM（portfolio-web）の PostgreSQL 16 設定手順

本番の VM（`portfolio-web`、メモリ 1GB）で PostgreSQL 16 を Unix ソケットと peer 認証のみで動かし、メモリ使用量を抑えた設定を適用するためのファイルと手順です。IP アドレス、管理用ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- TCP では待ち受けず（`listen_addresses = ''`）、ローカルの Unix ソケット（`/var/run/postgresql/.s.PGSQL.5432`）のみで接続を受けます。
- DB ロールにパスワードは付けず、`pg_hba.conf` と `pg_ident.conf` による peer 認証とユーザー対応表（map `portfolio`）で、許可した Linux ユーザーと DB ロールの組だけを通します。
- `apply-postgres.sh` は、最初に `hostname -s` が `portfolio-web` であることと root であることを確認し、前提を満たさない場合は何も変更せずに終了します。配置・事前検証・再起動・リロードに失敗した場合は、動かす直前の状態へ自動で戻します。

## ファイル一覧

- `portfolio.conf`：PostgreSQL 16 の追加設定（`/etc/postgresql/16/main/conf.d/portfolio.conf` に配置）
- `pg_hba.conf`：認証設定（`/etc/postgresql/16/main/pg_hba.conf` を置き換え）
- `pg_ident.conf`：peer 認証の Linux ユーザー・DB ロール対応表（`/etc/postgresql/16/main/pg_ident.conf` を置き換え）
- `portfolio-oom.conf`：`postgresql@16-main.service` の systemd drop-in（`/etc/systemd/system/postgresql@16-main.service.d/portfolio-oom.conf` に配置。1 つのプロセスがメモリ不足で強制終了されても、サービス全体を止めない）
- `apply-postgres.sh`：前提確認・バックアップ・4 ファイルの配置・事前検証・変更内容に応じた反映・結果の確認を行うスクリプト

## 設定値の一覧（`portfolio.conf`）

パッケージの `postgresql.conf` は書き換えず、`conf.d/portfolio.conf` に以下の 15 項目だけを設定します。理由は `portfolio.conf` のコメントにあります。

| 設定 | 値 | 既定 |
|---|---|---|
| `listen_addresses` | `''`（空） | `localhost` |
| `ssl` | `off` | `on` |
| `max_connections` | `20` | `100` |
| `shared_buffers` | `32MB` | `128MB` |
| `work_mem` | `2MB` | `4MB` |
| `maintenance_work_mem` | `16MB` | `64MB` |
| `autovacuum_max_workers` | `1` | `3` |
| `max_parallel_workers` | `0` | `8` |
| `max_parallel_workers_per_gather` | `0` | `2` |
| `jit` | `off` | `on` |
| `huge_pages` | `off` | `try` |
| `effective_cache_size` | `128MB` | `4GB` |
| `timezone` | `'Etc/UTC'` | クラスタ作成時のタイムゾーン |
| `log_timezone` | `'Etc/UTC'` | クラスタ作成時のタイムゾーン |
| `log_min_duration_statement` | `1000` | 無効（`-1`） |

## 実行手順

### 1. VM にコピーする（手元の PC → VM）

[`../base/README.md`](../base/README.md) の手順 1 と同じ方法で、`infra/server/` に加えて、リポジトリのルートの `db/` も VM の `~/` にコピーします（VM 上に `~/server/postgres/` と `~/db/` ができます）。

リポジトリのスクリプトは実行権限なしで管理しているため、VM に SSH でログインして実行権限を付けます。

```bash
chmod +x ~/server/postgres/*.sh ~/db/*.sh ~/db/tests/*.sh
```

### 2. PostgreSQL 16 をインストールする（VM）

Ubuntu の main リポジトリから `postgresql-16` をインストールします。インストール直後は既定の設定で `127.0.0.1` と `::1` の TCP 5432 を待ち受けますが、ファイアウォールは外から TCP 5432 を通しません。次の手順で TCP の待ち受けをなくします。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends postgresql-16
```

### 3. `apply-postgres.sh` を実行する（VM）

`sudo` で実行します。何度実行しても同じ結果になります。配置前に 4 ファイルの内容を比較し、変更に応じて次のように反映します。配置先にファイルがない場合も変更に含めます。

- `portfolio.conf` または `portfolio-oom.conf` が変わった場合は `postgresql@16-main.service` を再起動します。既存の接続が切れ、数秒間は DB に接続できません。
- `pg_hba.conf` と `pg_ident.conf` の片方または両方だけが変わった場合は、接続を維持したままリロードします。`pg_conf_load_time()` が進むまで最大 10 秒待ちます。
- 変更がない場合は再起動もリロードもしません。
- 再起動またはリロードを伴う前回の実行が、途中で中断したか、確認で `[NG]` が出ていた場合は、変更の有無にかかわらず再起動します。`/var/lib/portfolio/postgres-apply-pending` の有無で判断します。このファイルは、再起動またはリロードを行うときだけ配置の前に作り、すべての確認が `[OK]` になったら削除します。

いずれの場合も配置後に認証設定を検証し、誤りがあれば反映前にファイルを元に戻します。

```bash
sudo ~/server/postgres/apply-postgres.sh
```

- 出力のすべての確認項目（サービス状態、`OOMPolicy`、TCP 5432 待ち受けなし、Unix ソケット、`SHOW` 15 項目、`pg_file_settings`、`pg_hba_file_rules`、`pg_ident_file_mappings`、`server_encoding`、`pg_extension`）が `[OK]` で、`NG: 0` であることを確認します。
- 末尾のメモリ使用量（`MemoryCurrent` と `free -m`）は参考値であり、`OK / NG` の件数には含まれません。

### 4. ロール・DB・テーブルを作成する（VM）

`db/migrate.sh` を `--step` 付きで実行し、各 SQL の内容とテーブル・権限の変化を画面で確認しながら適用します。ロールと DB の設定だけを反映するとき（新しいロールを追加した場合など）は、`--roles` を付けて実行します。詳細は [`../../../db/README.md`](../../../db/README.md) を参照してください。

```bash
sudo ~/db/migrate.sh --step
# ロールだけを反映するとき:
sudo ~/db/migrate.sh --roles
```

## 未実装の項目

- 日次集計用のテーブル
- PostgreSQL の systemd ユニットに対するメモリ上限の設定

## 戻し方

### 設定を初回適用前の状態に戻す

初回実行時に `/var/lib/portfolio/postgres-backup/` へ退避した `pg_hba.conf` と `pg_ident.conf` をコピーして戻し、`conf.d/portfolio.conf` と systemd の drop-in（`portfolio-oom.conf`）を削除して再起動します。

```bash
sudo cp -a /var/lib/portfolio/postgres-backup/pg_hba.conf /etc/postgresql/16/main/pg_hba.conf
sudo cp -a /var/lib/portfolio/postgres-backup/pg_ident.conf /etc/postgresql/16/main/pg_ident.conf
sudo rm -f /etc/postgresql/16/main/conf.d/portfolio.conf
sudo rm -f /etc/systemd/system/postgresql@16-main.service.d/portfolio-oom.conf
sudo systemctl daemon-reload
sudo systemctl restart postgresql@16-main.service
```

### PostgreSQL ごと削除する

クラスタとデータベース内のデータもすべて消去されます。

```bash
sudo apt-get purge postgresql-16 postgresql-common postgresql-client-16
```
