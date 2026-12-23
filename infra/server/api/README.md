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
| `PORTFOLIO_API_DSN` | `host=/var/run/postgresql dbname=portfolio` | PostgreSQL の接続文字列（peer 認証） |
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
