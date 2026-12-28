# 本番 VM（portfolio-web）の Portfolio API ユニットの配置手順

Go で実装した API サーバー（`portfolio-api`）を、本番の VM（`portfolio-web`、メモリ 1GB）で動かすためのファイルと手順です。IP アドレス、管理用ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- TCP では待ち受けず、Unix ドメインソケット（`/run/portfolio-api/api.sock`）のみで待ち受けます。
- 専用のシステムユーザー（`portfolio_api`）と `PrivateNetwork=yes` を含む systemd のハードニング設定の下で動かします。
- PostgreSQL には Unix ドメインソケットと peer 認証で接続し、パスワードやトークンなどのシークレットを使いません。
- `apply-api.sh` は、最初に `hostname -s` が `portfolio-web` であることと root であることを確認し、前提を満たさない場合は何も変更せずに終了します。ユニットの検証や起動確認に失敗した場合、または途中で中断された場合は、ユニットファイルを元に戻します。実行ファイルの配置と `current` の切り替えは[デプロイジョブ](../deploy/README.md)が行います。

## ファイル一覧

- `portfolio-api.service`：API 用の systemd ユニット（`/etc/systemd/system/portfolio-api.service` に配置）
- `apply-api.sh`：前提確認・ユーザー作成・ユニットの配置と有効化・起動確認・検証を行うスクリプト

API のソースコードはリポジトリの `cmd/api/`、`internal/api/`、`internal/visits/` にあります。

## 環境変数

未設定の場合は既定値を使用します。

| 変数名 | 既定値 | 内容 |
|---|---|---|
| `PORTFOLIO_API_SOCKET` | `/run/portfolio-api/api.sock` | 待ち受ける Unix ドメインソケットのパス |
| `PORTFOLIO_API_DSN` | `host=/var/run/postgresql dbname=portfolio statement_timeout=5000` | PostgreSQL の接続文字列（peer 認証） |
| `PORTFOLIO_API_VISITS_DIR` | `/run/portfolio-visits` | 訪問者数の保存先。API が読み書きできる tmpfs のディレクトリを使います。 |

## `/api/health` の応答

いずれの応答も `Content-Type: application/json`、`Cache-Control: no-store` で返します。

| ステータス | 応答元 | 本文 | 意味 |
|---|---|---|---|
| `200` | API | `{"status":"ok"}` | API と DB がともに正常 |
| `503` | API | `{"status":"unavailable","failed":["database"]}` | DB に接続できない |
| `429` | Nginx | `{"status":"rate_limited"}` | レート制限を超過（`Retry-After: 1` を付与） |
| `502` | Nginx | `{"status":"unavailable","failed":["api"]}` | API の停止などでソケットに接続できない |
| `504` | Nginx | `{"status":"unavailable","failed":["api"]}` | API からの応答がタイムアウトした |

## `/api/visit` の応答

本文のない POST を受け付けます。応答には `Cache-Control: no-store` を付け、下の表のエラーの本文は JSON で返します。

| ステータス | 応答元 | 本文 | 意味 |
|---|---|---|---|
| `204` | API | なし | 表示を記録した。訪問者数の上限を超えても表示数は加算する |
| `400` | API | `{"status":"bad_request"}` | Nginx が設定する `X-Real-IP` がないか不正 |
| `429` | Nginx | `{"status":"rate_limited"}` | レート制限を超過（`Retry-After: 1` を付与） |
| `502` | Nginx | `{"status":"unavailable","failed":["api"]}` | API の停止などでソケットに接続できない |
| `504` | Nginx | `{"status":"unavailable","failed":["api"]}` | API からの応答がタイムアウトした |

## 読み取り専用のエンドポイント

成功時は `200` と JSON を返します。`generated_at` は応答の生成時刻です。時刻は秒単位の RFC 3339（例 `2027-01-20T12:03:20+09:00`）、日付は日本時間の `YYYY-MM-DD`、割合は百分率です。

| GET | 本文の主な項目 | Cloudflare のキャッシュ時間 |
|---|---|---|
| `/api/status` | `health_check`、`server_uptime_seconds`、`resource_usage`、`current_month`、`last_deploy`、`outage` | 60 秒 |
| `/api/metrics/{range}` | `range` と、区間ごとの `buckets` または日ごとの `days` | `1d`・`7d` は 60 秒、`30d`・`1y` は 1 時間 |
| `/api/deploys` | `deploys`（新しい順に最大 50 件。履歴がなければ `[]`） | 300 秒 |
| `/api/slo` | `target_percent`、月ごとの `months`、日ごとの `days` | 1 時間 |
| `/api/incidents` | `last_imported_date`、`incidents`（新しい順に最大 100 件。記録がなければ `[]`） | 1 時間 |
| `/api/visitors/{range}` | `launch_date` と、日ごとの `days` | 1 時間 |
| `/api/requests/{range}` | 成功率の `success` と、処理時間の分布の `duration` | 1 時間 |
| `/api/defense/{range}` | 本番環境のサーバーでのブロック数の `server` と、Cloudflare でのブロック数の `cloudflare` | 1 時間 |
| `/api/honeypot/{range}` | ハニーポットの日ごとの `days` と、時間帯・国・攻撃の種類などで分けた期間の合計 | 1 時間 |

期間 `{range}` は、`/api/metrics` では `1d`・`7d`・`30d`・`1y`、`/api/visitors`・`/api/requests`・`/api/defense`・`/api/honeypot` では `7d`・`30d`・`1y` を受け付けます。

成功時は `Cache-Control: public, max-age=0, s-maxage=<秒数>` を付け、ブラウザには毎回再検証させます。エラー時は `Cache-Control: no-store` を付けます。Nginx のエラーは `/api/health` と同じです。

| ステータス | 本文 | 意味 |
|---|---|---|
| `404` | `{"status":"not_found"}` | 期間が対象外 |
| `503` | `{"status":"unavailable","failed":["database"]}` | DB から読み取れないか、時間内に完了しなかった |
| `500` | `{"status":"error"}` | JSON への変換失敗などの内部エラー |

### `/api/status`

- `health_check` は DB に接続できたことを示す `status`（`ok`）と確認時刻 `checked_at` を返します。`server_uptime_seconds` はサーバーの稼働秒数で、取得できない場合は `null` です。
- `resource_usage` は直近 5 分以内の最新の `sampled_at` と、CPU・メモリ・ディスクの使用率（`cpu_percent`、`memory_percent`、`disk_percent`）、1 分のロードアベレージ（`load_average`）です。計測がなければ `null` です。
- `current_month` は当月 `month`（`YYYY-MM`）、目標 `target_percent`（99.5）、確定日だけで計算した稼働率 `uptime_percent`（小数第 3 位までで切り捨て）、前日までの確定・確定待ち・欠損の日数（`measured_days`、`pending_days`、`missing_days`）です。計測開始前は `current_month` が、当月の確定日がなければ `uptime_percent` が `null` です。
- `last_deploy` は `/api/deploys` の最新の 1 件です。履歴がなければ `null` です。
- `outage` は最後に取り込みに成功した対象日 `last_imported_date` と、最後のイベント `last_event`（`event` は `down` か `recovered`、`occurred_at` は発生時刻）です。記録がない項目は `null` です。

### `/api/metrics/{range}`

期間はパスで指定します。区間も日付も古い順です。指標名は `resource_usage` と同じで、末尾に平均は `_avg`、最大は `_max`、95 パーセンタイルは `_p95` が付きます。`sample_count` は実際の計測件数、`expected_sample_count` は欠損がない場合の件数です。

- `1d` は 5 分ごとに 288 区間、`7d` は 1 時間ごとに 168 区間です。本文に区間の秒数 `bucket_seconds` と `expected_sample_count`、`buckets` の各要素に開始時刻 `bucket_at`、`sample_count`、4 指標の平均と最大が入ります。最後は現在を含む区間です。未計測の区間は 0 件で、平均と最大は `null` です。
- `30d` と `1y` は前日までの 30 日分と 365 日分です。本文に `from_date` と `to_date`、`days` の各要素に `target_date` と `status` が入ります。`ok` は件数の 2 項目と 4 指標の平均・最大・95 パーセンタイルを返します。計測開始前は `not_started`、直近 7 日間の確定待ちは `pending`、それ以前の欠損は `missing` で、件数と指標を省きます。0 件で確定した日は `missing` で件数の 2 項目だけを加えます。

### `/api/deploys`

各要素は 1 回分の開始時刻 `started_at`、終了時刻 `finished_at`、結果 `result`（`succeeded`、`failed`、`rolled_back`）、変更前後のコミット SHA（`previous_version`、`new_version`）です。終了記録がなければ `finished_at` と `result` は `null`、初回の `previous_version` は `null` です。

### 日ごとの値

`/api/slo`・`/api/visitors`・`/api/requests`・`/api/defense`・`/api/honeypot` の `days` は、前日までの期間の日を古い順にすべて返します。各要素に `target_date` と `status` が入り、`status` が `ok` と `partial` のどちらでもない日は値の項目を省きます。期間のあるエンドポイントは、本文に `range`、`from_date`、`to_date` も返します。

| `status` | 意味 |
|---|---|
| `ok` | 値がある。0 件を含む |
| `partial` | 値はあるが、Cowrie が合計 1 時間以上停止していた日（`/api/honeypot` だけ） |
| `not_started` | 計測開始前 |
| `pending` | 直近 7 日間の確定待ち |
| `missing` | それ以前の欠損 |
| `unavailable` | ブロック数を取得できない防御レイヤー（`/api/defense` だけ） |

### `/api/slo`

- `target_percent` は稼働率の目標（99.5）です。
- `months` は計測を始めた月から当月までの最大 12 か月分で、古い順です。計測開始前は `[]` です。`month`、`uptime_percent`、日数の 3 項目は `/api/status` の `current_month` と同じ計算です。`downtime_seconds` は確定日の停止秒数の合計、`error_budget_seconds` は月の日数 × 432 秒（1 日の 0.5%）、`error_budget_remaining_seconds` はその差で、使い切った後は負の値になります。計測を始めた月のエラーバジェットは、計測を始めた日から月末までの日数で計算します。確定値がない日の停止は含まないため、`missing_days` と合わせて見てください。
- `days` は前日までの 365 日分です。停止秒数 `downtime_seconds`、応答時間の平均と 95 パーセンタイル（`response_time_ms_avg`、`response_time_ms_p95`）、計測の件数（`sample_count`、`expected_sample_count`）を返します。応答時間の計測がない日は、平均と 95 パーセンタイルが `null` です。

### `/api/incidents`

`last_imported_date` は `/api/status` の `outage` と同じです。`incidents` の各要素はダウンの時刻 `down_at` と復旧の時刻 `recovered_at` で、復旧の記録がなければ `recovered_at` は `null` です。

### `/api/visitors/{range}`

`launch_date` はサイトを公開した日で、公開前は `null` です。値は `internal/api/visitors.go` の `launchDate` に書きます。`days` の各要素は、表示数 `page_view_count`、訪問者数 `visitor_count`、訪問者数が上限に達したか `visitor_limit_exceeded`、集計を始めた時刻 `counting_started_at` です。公開した日より前は、集計値があっても `not_started` です。確定待ちの `pending` は前日だけで、それより前の欠損は `missing` です。

### `/api/requests/{range}`

- `success` は Cloudflare の統計から計算した、訪問者のリクエストの成功率です。`success_percent` は期間の合計から計算した 5xx 以外の割合（小数第 3 位までで切り捨て）で、リクエストが 0 件なら `null` です。`days` の各要素はリクエスト数 `request_count` と 5xx の件数 `server_error_count` です。
- `duration` は本番環境の Nginx の処理時間の分布です。`duration_from_ms` は 12 区間の下限（ミリ秒）、`days` の `request_counts` は同じ順のリクエスト数で、リクエストのない区間は 0 です。

2 つは取り込む処理が違うため、同じ日でも `status` が異なることがあります。

### `/api/defense/{range}`

- `server.layers` は防御レイヤーごとのブロック数です。`defense_layer` と表示名 `display_name`、日ごとの件数 `days`（`block_count`）、期間の合計を宛先ポート区分ごとに分けた `ports`（`destination_port_group`、`display_name`、`block_count`）を返します。`defense_layer_availability` で取得できない期間の日は `unavailable`、当てはまる行がない日は `not_started` です。`unavailable_reason` は `to_date` の時点で取得できない理由で、それ以外は `null` です。
- `cloudflare` は、ブロックするアクションだけを数えた件数です。日ごとの `days`（`block_count`）と、期間の合計を検知元ごとに分けた `sources`（`cloudflare_source`、`display_name`、`block_count`）、国ごとに分けた `countries`（`country`、`display_name`、`block_count`）を返します。サンプリングを補正した推定値で、検証用のサブドメインを含むゾーン全体の件数です。

期間の合計の一覧は件数の多い順で、0 件のものは返しません。参照テーブルで `display_as` を設定した値は、集約先の値に足して返します。

### `/api/honeypot/{range}`

`days` だけが日ごとの値で、ほかは期間の合計です。`partial` の日の値も合計に含めます。

- `days` の各要素は、セッション数 `session_count`、ログインに成功したセッション数 `login_succeeded_session_count`、ログインの失敗回数 `login_failure_count`、送信元数 `source_count`、分類ルールのバージョン `ruleset_version` です。
- `hours` は日本時間の 0〜23 時（`hour`）の `session_count` です。24 個を時刻の順に返し、セッションがない時間帯は 0 です。
- `countries`（`country`）、`network_types`（`network_type`）、`bot_families`（`bot_family`）、`ssh_clients`（`ssh_client`）、`attack_types`（`attack_type`）は、括弧の中の値ごとの `session_count` で、`display_name` が付きます。国とネットワークの種類は [DB-IP Lite](https://db-ip.com) で判定しています。1 つのセッションが複数の攻撃の種類に当てはまることがあるため、`attack_types` の合計はセッション数より多くなることがあります。
- `attack_type_counts` は、当てはまった攻撃の種類の数 `attack_type_count` ごとの `session_count` で、種類の数の昇順です。
- `attack_type_pairs` は、同じセッションに当てはまった 2 つの攻撃の種類の組（`attack_type_a`、`display_name_a`、`attack_type_b`、`display_name_b`）ごとの `session_count` です。
- `commands` は、コマンド（`command_name`、`display_name`）ごとの実行回数 `command_count` です。
- `sources` は、送信元が来た日数の範囲（`days_seen_range`、`days_seen_display_name`）と、その日のセッション数の範囲（`session_count_range`、`session_count_display_name`）の組み合わせごとの送信元数 `source_day_count` で、範囲の値の昇順です。日ごとの送信元数を足した延べ数で、同じ送信元が 3 日来れば 3 と数えます。
- `ruleset_versions` は、期間の中の日に使った分類ルールのバージョン（`ruleset_version`、変更日 `changed_date`、変更した分類 `changed_categories`、変更内容 `description`）で、バージョンの昇順です。

順番を書いていない一覧は件数の多い順です。期間の合計の一覧は、`hours` を除いて 0 件のものを返しません。`display_as` の扱いは `/api/defense` と同じで、集約して同じ種類どうしになった `attack_type_pairs` の組は返しません。

### DB への負荷の上限

DB 接続は最大 5 本です。上記の読み取り専用のエンドポイントは、合計で同時に 3 リクエストまでとし、`/api/health` と訪問者数の保存に 2 本を残します。リクエストごとに読み取り専用の `REPEATABLE READ` トランザクションを使い、順番待ちと SQL を合わせて 3 秒で打ち切ります。キャンセルが DB に届かなかった場合に備え、既定の DSN では SQL ごとの上限も 5 秒に設定します。

## 訪問者数の保存と API の停止

API は IP アドレスと User-Agent を保存せず、日替わりの鍵で計算したハッシュで訪問者を区別します。集計値と当日の鍵・ハッシュは `/run/portfolio-visits/YYYY-MM-DD.json`（JST、権限 `0600`）に起動時、変更があれば 10 秒ごと、終了時に保存します。バックアップやログには含めません。保存に失敗した場合もメモリ上で集計を続けますが、異常終了すると未保存の分は失われます。

日付が変わると前日のファイルから鍵とハッシュを除き、集計値を PostgreSQL の `visitor_counts` に 1 日 1 行で保存してからファイルを削除します。DB への書き込みに失敗すると 60 秒ごとに再試行します。ファイルを置き換えられないときは鍵を残さないために削除するので、DB への保存前に API が停止するとその分は失われます。

API を停止しても systemd が両方のランタイムディレクトリを残すため、次の起動時に集計を再開できます。**VM を再起動すると tmpfs 上の当日分と DB への書き込み待ちの分は消えます。** 長期間停止する場合は、停止中に日付が変わると前日のファイルが残り、[自動再起動が持ち越される](../updates/README.md#再起動が持ち越される-4-つの場合)点にも注意してください。VM を再起動する前に API を起動し、前日までの行が DB に保存されたことを確認してください。

## 実行手順

### 1. API のユニットを反映する（VM）

[デプロイジョブの準備](../deploy/README.md#準備)を済ませてから、VM で次を実行します。何度実行しても同じ結果になります。

```bash
sudo bash ~/server/api/apply-api.sh
```

`/opt/portfolio/current/bin/portfolio-api` がない場合は、ユニットの配置と有効化まで行い、「最初のデプロイで起動します」と表示して終了します。[デプロイジョブを反映](../deploy/README.md#反映)してから、もう一度 `apply-api.sh` を実行し、次のとおり確認してください。

実行ファイルがある場合は API を再起動します。出力のすべての確認項目が `[OK]` で、`NG: 0` であることを確認します。末尾のメモリ使用量と `systemd-analyze security` のスコア、`free -m` は参考値であり、`OK / NG` の件数には含まれません。

### 2. Nginx の設定を反映する（VM）

`/api/` のプロキシ設定とレート制限を Nginx に反映します（引数の意味は [`../nginx/README.md`](../nginx/README.md) を参照してください）。

```bash
sudo ~/server/nginx/apply-nginx.sh --verify-client on
```

### 3. ログと稼働状態を確認する（VM）

再起動の待ち時間は 2 秒から始まり、4 段階で最長 30 秒まで延びます。再起動の回数は制限していないため、起動できない状態が続いても `failed` になりません。異常が続くときは、状態とログを次のコマンドで確認します。

```bash
systemctl status portfolio-api.service
journalctl -u portfolio-api.service -n 50 --no-pager
```

## 戻し方

前のユニットに戻すときは、以前の `portfolio-api.service` を VM の `~/server/api/` にコピーして `apply-api.sh` を実行します。実行ファイルを戻す手順は[手動のロールバック](../deploy/README.md#手動のロールバック)を参照してください。

API を停止・削除するときは、先に[自動デプロイを止めます](../deploy/README.md#止め方と戻し方)。次の操作では `/opt/portfolio/`（各バージョン、`current`、`deploy-state.json`）は残ります。

```bash
sudo systemctl disable --now portfolio-api.service
sudo rm -f /etc/systemd/system/portfolio-api.service
sudo systemctl daemon-reload
sudo deluser --system portfolio_api
```

Nginx の設定を残したまま API を停止・削除すると、`/api/` は 502 を返します。
