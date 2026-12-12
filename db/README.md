# データベース（PostgreSQL 16）のロールとマイグレーション

本番の PostgreSQL 16（DB `portfolio`）のロール作成、表の作り替え（マイグレーション）、および制約・権限の検証テストを管理するフォルダです。PostgreSQL 本体のインストールと設定手順は [`../infra/server/postgres/README.md`](../infra/server/postgres/README.md) を参照してください。

## ファイル一覧

- `roles.sql`：基本ロール（`portfolio_owner`・`portfolio_deploy`・`portfolio_api`）と DB `portfolio` を作成し、DB 接続権限を設定する SQL（何度流しても同じ結果になる）
- `migrate.sh`：`roles.sql` の適用と、未適用のマイグレーションを 1 つずつ単一トランザクションで適用するスクリプト
- `migrations/0001_create_schema_migrations.sql`：適用済みマイグレーションを記録する表 `schema_migrations` の作成
- `migrations/0002_create_deploys.sql`：デプロイの記録の表 `deploys`（列と主キー）の作成
- `migrations/0003_add_deploys_constraints.sql`：`deploys` の制約（CHECK・外部キー・UNIQUE）の追加
- `migrations/0004_grant_deploys.sql`：`deploys` に対する `portfolio_deploy`・`portfolio_api` への最小権限の付与
- `tests/test-deploys.sh`：`deploys` の制約と権限（16 項目）を 1 トランザクション内で検証し `ROLLBACK` するテストスクリプト（本番では動かさない）

## マイグレーションの決まり

- **番号とファイル名**：`0001` から抜けなく続く 4 桁の番号を使い、`4桁の番号_英語の小文字と数字とアンダースコア.sql` の形にします（例：`0001_create_schema_migrations.sql`）。
- **適用済みファイルは書き換えない**：一度適用した SQL ファイルは後から変更しません。修正や追加が必要なときは、新しい番号のファイルを追加します。
- **トランザクションとロールの切り替えを SQL に書かない**：各 SQL ファイルには `BEGIN`・`COMMIT`・`SET ROLE` を書きません。`migrate.sh` が 1 ファイルごとに `--single-transaction` と `SET ROLE portfolio_owner` で実行し、同じトランザクション内で `schema_migrations` に記録します。途中で失敗した番号は何も残りません。
- **後方互換な変更を先に流す**：表や列の追加など、前の版のプログラムでもそのまま動く変更だけを先に適用します。列や表の削除・名前変更は、それを参照しない版のプログラムが本番で落ち着いたあとに別の番号で適用します。

## `migrate.sh` の使い方

VM 上で `sudo` を付けて実行します。まず `hostname -s` が `portfolio-web` であること、ファイル名と連番の整合、および DB 側の `public.schema_migrations` との整合（適用済み番号が `0001` から抜けなく続いていること、対応するファイルが存在しファイル名が一致すること。DB `portfolio` や記録の表がまだない場合は適用済みなしとして扱う）を確認し、異常があれば `roles.sql` の適用も含めて何も変更せずに終了します。整合を確認したあと（`--status` 以外のとき）、`roles.sql` を流してから未適用のマイグレーションを順に適用します。

- 未適用の番号をすべて適用する：

```bash
sudo ~/db/migrate.sh
```

- 何も変更せず、適用済みと未適用の番号だけを確認する：

```bash
sudo ~/db/migrate.sh --status
```

- 1 つ適用するたびに、DB `portfolio` の表一覧（`\dt`）、`public` スキーマの各表の定義（`\d`）、権限一覧（`\dp`）、`schema_migrations` の中身を表示する：

```bash
sudo ~/db/migrate.sh --show
```

- `--show` の表示に加えて、次のファイルを適用する前に SQL の中身を表示し、Enter を押すまで待つ：

```bash
sudo ~/db/migrate.sh --step
```

## ロールを追加するときに直す 2 か所

新しい処理用の DB ロールを追加するときは、次の 2 か所を合わせて更新します（パスワードは付けません）。

1. `db/roles.sql`：`DO` ブロック内にロール作成を追加し、`GRANT CONNECT ON DATABASE portfolio` に対象ロールを足します。
2. `infra/server/postgres/pg_ident.conf`：map `portfolio` に「Linux ユーザー名 → DB ロール名」の対応行を 1 行足します。

変更後、VM で `sudo ~/server/postgres/apply-postgres.sh` と `sudo ~/db/migrate.sh` を順に実行して反映します。

## `deploys` 表の設計

### 列

| 列 | 型 | 既定値・NOT NULL | 内容 |
|---|---|---|---|
| `deploy_id` | `bigint` | `GENERATED ALWAYS AS IDENTITY PRIMARY KEY` | DB が採番する通し番号 |
| `event` | `text` | `NOT NULL` | 出来事の種類（`started`・`succeeded`・`failed`・`rolled_back`） |
| `occurred_at` | `timestamptz` | `NOT NULL DEFAULT now()` | 出来事が起きた時刻（DB が設定） |
| `started_deploy_id` | `bigint` | NULL 可 | 終わりの行が指す、同じ実行の始まりの行の `deploy_id` |
| `previous_version` | `text` | NULL 可 | 前の版（40 桁の小文字 16 進 SHA）。始まりの行のみ持ち、初回デプロイ時は NULL |
| `new_version` | `text` | NULL 可 | 新しい版（40 桁の小文字 16 進 SHA）。始まりの行のみ必須 |

### 制約

| 制約名 | 種類 | 内容 |
|---|---|---|
| `deploys_pkey` | PRIMARY KEY | `(deploy_id)` |
| `deploys_event_check` | CHECK | `event IN ('started', 'succeeded', 'failed', 'rolled_back')` |
| `deploys_started_deploy_id_fkey` | FOREIGN KEY | `FOREIGN KEY (started_deploy_id) REFERENCES deploys (deploy_id)` |
| `deploys_started_deploy_id_key` | UNIQUE | `(started_deploy_id)`（1 つの始まりの行に終わりの行は 1 つまで） |
| `deploys_started_link_check` | CHECK | `(event = 'started') = (started_deploy_id IS NULL)` |
| `deploys_new_version_presence_check` | CHECK | `(event = 'started') = (new_version IS NOT NULL)` |
| `deploys_previous_version_presence_check` | CHECK | `event = 'started' OR previous_version IS NULL` |
| `deploys_new_version_format_check` | CHECK | `new_version ~ '^[0-9a-f]{40}$'` |
| `deploys_previous_version_format_check` | CHECK | `previous_version ~ '^[0-9a-f]{40}$'` |

### 権限

| ロール | `deploys` への権限 | `schema_migrations` への権限 | 備考 |
|---|---|---|---|
| `portfolio_owner` | 表の持ち主（全権限） | 表の持ち主（全権限） | `NOLOGIN`。マイグレーション時に `SET ROLE` で使用 |
| `portfolio_deploy` | `SELECT`、`INSERT (event, started_deploy_id, previous_version, new_version)` | なし | `deploy_id`・`occurred_at` への INSERT、UPDATE・DELETE・TRUNCATE は不可 |
| `portfolio_api` | `SELECT` | なし | 読み取り専用 |

データベース `portfolio` からは `PUBLIC` の権限（`CONNECT`・`TEMPORARY` を含む）をすべて外しており、`portfolio_deploy` と `portfolio_api` には `CONNECT` のみを与えています。そのため、どちらのロールも通常表・一時表を作成できません。

## テストの動かし方

**注意：テストは手元の検証用 VM や CI で実行してください。本番 VM では動かさないでください。**

`migrate.sh` でロールと表を作成したあと、検証用 VM で `sudo` を付けて実行します。1 つのトランザクション内で 16 項目を検証し、最後に `ROLLBACK` するため行は残りません。

```bash
sudo ~/db/tests/test-deploys.sh
```

すべての項目が `[OK]` で `OK: 16 / NG: 0` となることを確認します。
