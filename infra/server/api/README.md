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

## 状況・使用率・デプロイ履歴の読み取り

成功時は `200` と JSON を返します。`generated_at` は応答の生成時刻です。時刻は秒単位の RFC 3339（例 `2027-01-20T12:03:20+09:00`）、日付は日本時間の `YYYY-MM-DD`、割合は百分率です。

| GET | 本文の主な項目 | Cloudflare のキャッシュ時間 |
|---|---|---|
| `/api/status` | `health_check`、`server_uptime_seconds`、`resource_usage`、`current_month`、`last_deploy`、`outage` | 60 秒 |
| `/api/metrics/{range}` | `range` と、区間ごとの `buckets` または日ごとの `days` | `1d`・`7d` は 60 秒、`30d`・`1y` は 1 時間 |
| `/api/deploys` | `deploys`（新しい順に最大 50 件。履歴がなければ `[]`） | 300 秒 |

成功時は `Cache-Control: public, max-age=0, s-maxage=<秒数>` を付け、ブラウザには毎回再検証させます。エラー時は `Cache-Control: no-store` を付けます。Nginx のエラーは `/api/health` と同じです。

| ステータス | 本文 | 意味 |
|---|---|---|
| `404` | `{"status":"not_found"}` | 使用率の期間が対象外 |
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

### DB への負荷の上限

DB 接続は最大 5 本です。上記 3 つの API の読み取りは合計で同時に 3 件までとし、`/api/health` と訪問者数の保存に 2 本を残します。リクエストごとに読み取り専用の `REPEATABLE READ` トランザクションを使い、順番待ちと SQL を合わせて 3 秒で打ち切ります。キャンセルが DB に届かなかった場合に備え、既定の DSN では SQL ごとの上限も 5 秒に設定します。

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

### 3. ログを確認する（VM）

```bash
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
