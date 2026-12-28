# データベース（PostgreSQL 16）のロールとマイグレーション

本番の PostgreSQL 16（DB `portfolio`）のロール作成、マイグレーション、および制約・権限の検証テストを管理するディレクトリです。PostgreSQL 本体のインストールと設定手順は [`../infra/server/postgres/README.md`](../infra/server/postgres/README.md) を参照してください。

## ファイル一覧

- `roles.sql`：下記のロールと DB `portfolio` を作成し、DB 接続権限を設定する SQL（何度実行しても同じ結果になる）
- `migrate.sh`：`roles.sql` の適用と、未適用のマイグレーションを `portfolio_migrate` ロールで 1 つずつ単一トランザクションで適用するスクリプト
- `migrations/0001_create_schema_migrations.sql`：適用履歴テーブル `schema_migrations` の作成
- `migrations/0002_create_deploys.sql`：デプロイ履歴テーブル `deploys`（カラムと主キー）の作成
- `migrations/0003_add_deploys_constraints.sql`：`deploys` の制約（CHECK・外部キー・UNIQUE）の追加
- `migrations/0004_grant_deploys.sql`：`deploys` に対する `portfolio_deploy`・`portfolio_api` への最小権限の付与
- `migrations/0005_grant_schema_migrations.sql`：適用済みの番号を確認するため、`portfolio_deploy` に `schema_migrations` の SELECT だけを付与
- `migrations/0006_create_resource_usage_samples.sql`：分ごとの使用率とロードアベレージを保存する `resource_usage_samples` の作成と権限の付与
- `migrations/0007_create_visitor_counts.sql`：日ごとの表示数と訪問者数を保存する `visitor_counts` の作成と権限の付与
- `migrations/0008_create_daily_job_runs.sql`：日次ジョブの実行履歴を保存する `daily_job_runs` の作成と権限の付与
- `migrations/0009_create_daily_resource_usage.sql`：日ごとの使用率とロードアベレージの確定値を保存する `daily_resource_usage` の作成と権限の付与
- `migrations/0010_create_nginx_request_duration_counts.sql`：Nginx の処理時間ごとのリクエスト数を保存する `nginx_request_duration_counts` の作成と権限の付与
- `migrations/0011_create_server_block_counts.sql`：本番のサーバーでのブロック数を保存する `server_block_counts` と、参照テーブルの `defense_layers`・`destination_port_groups` の作成、初期値の追加、権限の付与
- `migrations/0012_add_uptimerobot_task.sql`：日次ジョブの履歴に処理名 `uptimerobot` を追加
- `migrations/0013_create_outage_events.sql`：ダウンと復旧のイベントを保存する `outage_events` の作成と権限の付与
- `migrations/0014_create_response_time_samples.sql`：応答時間の生データを保存する `response_time_samples` の作成と権限の付与
- `migrations/0015_create_daily_availability.sql`：日ごとの停止秒数と応答時間の統計を保存する `daily_availability` の作成と権限の付与
- `migrations/0016_add_response_time_samples_sampled_at_check.sql`：`response_time_samples` の計測時刻を 5 分刻みに制限する CHECK 制約の追加
- `migrations/0017_add_cloudflare_tasks.sql`：日次ジョブの履歴に処理名 `cloudflare_http_requests`・`cloudflare_firewall_events` を追加
- `migrations/0018_create_cloudflare_block_counts.sql`：Cloudflare でのブロック数を保存する `cloudflare_block_counts` と、参照テーブルの `countries`・`cloudflare_actions`・`cloudflare_sources` の作成、初期値の追加、権限の付与
- `migrations/0019_create_cloudflare_status_counts.sql`：Cloudflare のステータスコード別の件数を保存する `cloudflare_status_counts` の作成と権限の付与
- `migrations/0020_create_defense_layer_availability.sql`：防御レイヤーごとに、ブロック数を取得できるかどうかを開始日とともに保存する `defense_layer_availability` の作成、初期値の追加、権限の付与
- `migrations/0021_add_honeypot_task.sql`：日次ジョブの履歴に処理名 `honeypot` を追加
- `migrations/0022_create_honeypot_references.sql`：分類名と表示名を管理する `honeypot_network_types`、`honeypot_bot_families`、`honeypot_ssh_clients`、`honeypot_attack_types`、`honeypot_command_names`、`honeypot_days_seen_ranges`、`honeypot_session_count_ranges` と、変更日・変更した分類・変更内容を管理する `honeypot_ruleset_versions` を作成。国は `countries` を共用
- `migrations/0023_create_honeypot_counts.sql`：分類別・時間別・攻撃の種類別・種類の組別のセッション数（`honeypot_session_counts`、`honeypot_hourly_session_counts`、`honeypot_attack_type_counts`、`honeypot_attack_type_pair_counts`）、コマンドの実行回数（`honeypot_command_counts`）、送信元数（`honeypot_source_counts`）、受付秒数・ログイン失敗回数・分類バージョン（`honeypot_daily_summaries`）を日別に保存
- `migrations/0024_grant_daily_job_runs_health.sql`：日次ヘルスチェックから前日の実行結果と未取り込み日を確認するため、`portfolio_health` に `daily_job_runs` の 5 カラム（`task`・`target_date`・`event`・`occurred_at`・`failure_reason`）の SELECT だけを付与
- `tests/test-deploys.sh`：`deploys` の制約と権限（16 項目）を 1 トランザクション内で検証し `ROLLBACK` するテストスクリプト（本番では実行しない）
- `tests/test-visitors-usage.sh`：使用率と訪問者数の制約と権限を検証するテスト（15 項目、本番では実行しない）
- `tests/test-daily-job.sh`：日次ジョブの履歴と日次の集計のテーブルの制約と権限を検証するテスト（18 項目、本番では実行しない）
- `tests/test-availability.sh`：死活監視の 3 テーブルの制約と権限を検証するテスト（12 項目、本番では実行しない）
- `tests/test-cloudflare.sh`：Cloudflare の統計のテーブルの制約と権限を検証するテスト（6 項目、本番では実行しない）
- `tests/test-defense-availability.sh`：防御レイヤーの取得可否期間のテーブルの制約と権限を検証するテスト（3 項目、本番では実行しない）
- `tests/test-honeypot.sh`：ハニーポットの確定値と参照テーブルの制約と権限を検証するテスト（6 項目、本番では実行しない）
- `tests/test-migrate.sh`：`migrate.sh` の適用、危険な SQL の拒否、ロック待ちタイムアウトと再開、`portfolio_deploy` による `--dir` 実行を検証するテスト（6 項目、本番では実行しない）

## ロール

| ロール | 用途 |
|---|---|
| `portfolio_owner` | DB とテーブルの所有者（ログイン不可） |
| `portfolio_deploy` | デプロイ履歴の参照・追加とマイグレーションの適用履歴の参照 |
| `portfolio_api` | デプロイ履歴・使用率・日次ジョブの履歴・日次の集計・ダウンと復旧・死活監視の確定値・Cloudflare の統計・ハニーポットの確定値・防御レイヤーの取得可否期間・参照テーブルの参照と、訪問者数の参照・追加 |
| `portfolio_metrics` | 使用率とロードアベレージの追加。計測時刻は DB が設定 |
| `portfolio_daily` | 日次集計のための使用率の参照と保存期間を過ぎた行の削除、応答時間の参照・追加・削除、日次ジョブの履歴・ダウンと復旧・使用率と死活監視の確定値の参照・追加、処理時間ごとのリクエスト数、本番のサーバーと Cloudflare でのブロック数、Cloudflare のステータスコード別の件数、ハニーポットの確定値の追加 |
| `portfolio_health` | root で動く日次ヘルスチェックからの訪問者数と、日次ジョブの履歴の 5 カラムの参照 |
| `portfolio_backup` | [毎日のバックアップ](../infra/server/backup/README.md)での全テーブルの参照 |
| `portfolio_migrate` | マイグレーションの適用専用。通常時はテーブルの権限を持たず（`INHERIT FALSE`）、`SET ROLE portfolio_owner`（`SET TRUE`）で適用する。Linux ユーザー `portfolio_deploy`（デプロイジョブ）と `postgres`（手動適用と CI）から接続できる |

DB `portfolio` では `PUBLIC` の権限をすべて外し、処理用ロールには `CONNECT` だけを付与します。例外は `portfolio_backup`（テーブルを増やしたときの付与漏れを防ぐため定義済みロール `pg_read_all_data` を付与）と `portfolio_migrate`（`portfolio_owner` への `SET ROLE` のみ許可）です。処理用ロールは通常のテーブルも一時テーブルも作成できません。

## マイグレーションのルール

- **番号とファイル名**：`0001` から抜けなく続く 4 桁の番号を使い、`4桁の番号_英語の小文字と数字とアンダースコア.sql` の形にします（例：`0001_create_schema_migrations.sql`）。
- **適用済みファイルは書き換えない**：一度本番環境に適用した SQL ファイルは後から変更しません。修正や追加が必要なときは、新しい番号のファイルを追加します。
- **適用に失敗したファイルの直し方**：適用に失敗したファイルはロールバックされ本番環境に適用されていないので、書き換えて新しいリリースにします。
- **新しいロールが要るとき**：新しいロールや認証の設定は自動では反映されません。新しいロールを使うマイグレーションは、GitHub Pages への公開を承認する前に、VM で `sudo ~/server/postgres/apply-postgres.sh` と `sudo ~/db/migrate.sh --roles` を実行します。忘れると `role "…" does not exist` で適用に失敗し、DB は何も変わりません。
- **トランザクションとロールの切り替えを SQL に書かない**：各 SQL ファイルには `BEGIN`・`COMMIT`・`ROLLBACK`・`SET ROLE`・`RESET ROLE` や `psql` のメタコマンド（`\!` など）を書きません。`migrate.sh` が `portfolio_migrate` で接続し、`SET LOCAL ROLE portfolio_owner` のもとで PL/pgSQL の `EXECUTE` により 1 ファイル 1 トランザクションで実行して `schema_migrations` に記録します。途中で失敗した番号は何も残りません。
- **ロック待ちは 5 秒まで、実行時間は 60 秒まで**：マイグレーションがロックを待つ間、同じテーブルを使う API も待たされます。5 秒以内にロックを取得できない場合（`lock_timeout = '5s'`）や、実行時間が 60 秒を超えた場合（`statement_timeout = '60s'`）は、その番号をロールバックして停止します。再実行するとその番号から再開します。
- **後方互換な変更を先に適用する**：テーブルやカラムの追加など、前のバージョンのプログラムでもそのまま動く変更だけを先に適用します。カラムやテーブルの削除・名前変更は、それを参照しないバージョンのプログラムが本番で安定して動いていることを確認してから、別の番号で適用します。

## `migrate.sh` の使い方

`--dir` なしの呼び出しは VM 上で `sudo`（root）で実行します。`--dir` を指定した呼び出しは root または `portfolio_deploy` で実行できます。どの呼び出しでも最初に `hostname -s` が `portfolio-web` であることを確認します。`--roles` 以外では、ファイル名の形式（シンボリックリンク不可）・番号の連続性・DB 側の `public.schema_migrations` との整合も確認し、異常があれば何も変更せずに終了します。

- 未適用の番号をすべて適用する（`roles.sql` を適用してから、隣の `migrations/` の未適用分を適用）：

```bash
sudo ~/db/migrate.sh
```

- `roles.sql` だけを適用する（`migrations/` と適用履歴は確かめない）：

```bash
sudo ~/db/migrate.sh --roles
```

- 指定したディレクトリの未適用分だけを適用する（`roles.sql` は適用しない。`--status`・`--show`・`--step` と組み合わせ可能）：

```bash
sudo /usr/local/sbin/portfolio-migrate.sh --dir /opt/portfolio/current/db/migrations
```

- 何も変更せず、適用済みと未適用の番号だけを確認する：

```bash
sudo ~/db/migrate.sh --status
```

- 1 つ適用するたびに、DB `portfolio` のテーブル一覧（`\dt`）、`public` スキーマの各テーブルの定義（`\d`）、権限一覧（`\dp`）、`schema_migrations` の中身を表示する：

```bash
sudo ~/db/migrate.sh --show
```

- `--show` の表示に加えて、次のファイルを適用する前に SQL の中身を表示し、Enter を押すまで待つ：

```bash
sudo ~/db/migrate.sh --step
```

## ロールを追加するときに変更する 2 か所

新しい処理用の DB ロールを追加するときは、次の 2 か所を合わせて更新します（パスワードは付けません）。

1. `db/roles.sql`：`DO` ブロック内にロール作成を追加し、`GRANT CONNECT ON DATABASE portfolio` に対象ロールを追加します。
2. `infra/server/postgres/pg_ident.conf`：map `portfolio` に「Linux ユーザー名 → DB ロール名」の対応行を 1 行追加します。

変更後、VM で `sudo ~/server/postgres/apply-postgres.sh` と `sudo ~/db/migrate.sh --roles` を順に実行して反映します。

## `deploys` テーブルの設計

カラム、制約、権限の定義は `migrations/0002`〜`0004` の SQL にあります。

- 1 回のデプロイを、開始（`started`）と終了（`succeeded`・`failed`・`rolled_back`）の別々の行として追加します。終了の行は、対応する開始の行の `deploy_id` を `started_deploy_id` に持ちます。1 つの開始の行に対する終了の行は 1 つまでです。
- バージョン（40 桁の小文字 16 進 SHA）は開始の行だけが持ちます。`new_version` は必須で、`previous_version` は、初回デプロイのときと、前のバージョンが `manual-` で始まる（以前の `apply-api.sh` で配置した）ときに NULL になります。
- `deploy_id` と `occurred_at` は DB が設定します。`portfolio_deploy` は行の参照と追加だけ、`portfolio_api` は参照だけができます。

## テストの実行方法

**注意：テストは手元の検証用 VM や CI で実行してください。本番 VM では実行しないでください。**

`migrate.sh` でロールとテーブルを作成したあと、検証用 VM で `sudo` を付けて実行します。各スクリプトはそれぞれ 1 つのトランザクション内で検証し、最後に `ROLLBACK` するため行は残りません。

```bash
sudo bash ~/db/tests/test-deploys.sh
sudo bash ~/db/tests/test-visitors-usage.sh
sudo bash ~/db/tests/test-daily-job.sh
sudo bash ~/db/tests/test-availability.sh
sudo bash ~/db/tests/test-cloudflare.sh
sudo bash ~/db/tests/test-defense-availability.sh
sudo bash ~/db/tests/test-honeypot.sh
sudo bash ~/db/tests/test-migrate.sh
```

すべての項目が `[OK]` で、順に `OK: 16 / NG: 0`、`OK: 15 / NG: 0`、`OK: 18 / NG: 0`、`OK: 12 / NG: 0`、`OK: 6 / NG: 0`、`OK: 3 / NG: 0`、`OK: 6 / NG: 0`、`OK: 6 / NG: 0` となることを確認します。`test-migrate.sh` はテスト用のクラスターを作成し、終わったら削除します。
