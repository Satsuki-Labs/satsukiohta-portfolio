# 本番 VM（portfolio-web）の Portfolio API 配置手順

本番の VM（`portfolio-web`、メモリ 1GB）で、Go で実装した API サーバー（`portfolio-api`）を専用の OS ユーザーと systemd のサンドボックスの下で稼働させるためのファイルと手順です。IP アドレス、管理用ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- TCP では待ち受けず、Unix ドメインソケット（`/run/portfolio-api/api.sock`）のみで待ち受けます。
- 専用のシステムユーザー（`portfolio_api`）と `PrivateNetwork=yes` を含む systemd サンドボックスの下で動かします。
- PostgreSQL には Unix ドメインソケットと peer 認証で接続し、パスワードやトークンなどのシークレットを使いません。
- `apply-api.sh` は、最初に `hostname -s` が `portfolio-web` であることと root であることを確認し、前提を満たさない場合は何も変更せずに終了します。ユニットの検証や起動確認に失敗した場合、または途中で中断された場合は、ユニットファイルと `current` のリンク先を動かす直前の状態へ自動で戻します（作成した OS ユーザーと `/opt/portfolio/releases/` の下のディレクトリは残します）。

## ファイル一覧

- `portfolio-api.service`：API 用の systemd ユニット（`/etc/systemd/system/portfolio-api.service` に配置）
- `apply-api.sh`：前提確認・ユーザー作成・バイナリとユニットの配置・切り替え・起動確認・検証を行うスクリプト

API のソースコードはリポジトリの `cmd/api/` と `internal/api/` にあります。

## 環境変数

未設定の場合は既定値を使用します。

| 変数名 | 既定値 | 内容 |
|---|---|---|
| `PORTFOLIO_API_SOCKET` | `/run/portfolio-api/api.sock` | 待ち受ける Unix ドメインソケットのパス |
| `PORTFOLIO_API_DSN` | `host=/var/run/postgresql dbname=portfolio` | PostgreSQL の接続文字列（peer 認証） |

## `/api/health` の応答

いずれの応答も `Content-Type: application/json`、`Cache-Control: no-store` で返します。

| ステータス | 応答元 | 本文 | 意味 |
|---|---|---|---|
| `200` | API | `{"status":"ok"}` | API と DB がともに正常 |
| `503` | API | `{"status":"unavailable","failed":["database"]}` | DB に接続できない |
| `429` | Nginx | `{"status":"rate_limited"}` | レート制限を超過（`Retry-After: 1` を付与） |
| `502` | Nginx | `{"status":"unavailable","failed":["api"]}` | API の停止などで API のソケットに接続できない |
| `504` | Nginx | `{"status":"unavailable","failed":["api"]}` | API からの応答がタイムアウトした |

## 実行手順

### 1. 実行ファイルをビルドする（手元の PC）

リポジトリのルートで、PowerShell から Linux x86-64 向けの静的バイナリをビルドします。出力先の `infra/server/api/portfolio-api` は `.gitignore` で除外されています。

```powershell
$env:GOOS='linux'; $env:GOARCH='amd64'; $env:CGO_ENABLED='0'; go build -trimpath -ldflags='-s -w' -o infra/server/api/portfolio-api ./cmd/api
```

### 2. VM にコピーする（手元の PC → VM）

[`../base/README.md`](../base/README.md) の手順 1 と同じ方法で、`infra/server/` を VM の `~/` にコピーします。

Windows からコピーすると実行権限が付かないことがあるため、VM に SSH で入ったあと実行権限を付けます。

```bash
chmod +x ~/server/api/*.sh ~/server/api/portfolio-api
```

### 3. API を配置して起動する（VM）

`sudo` で `apply-api.sh` を実行します。何度動かしても同じ結果になります。

```bash
sudo ~/server/api/apply-api.sh
```

出力のすべての確認項目が `[OK]` で、`NG: 0` であることを確認します。末尾のメモリ使用量と `systemd-analyze security` のスコア、`free -m` は参考値であり、`OK / NG` の件数には含まれません。

### 4. Nginx の設定を反映する（VM）

`/api/` のプロキシ設定とレート制限を Nginx に反映します（引数の意味は [`../nginx/README.md`](../nginx/README.md) を参照してください）。

```bash
sudo ~/server/nginx/apply-nginx.sh --verify-client on
```

### 5. ログを確認する（VM）

```bash
journalctl -u portfolio-api.service -n 50 --no-pager
```

### 6. 古いバージョンを削除する（VM）

`apply-api.sh` は古いバージョンのディレクトリを自動では削除しません。次のコマンドで現在のバージョンと `/opt/portfolio/releases/` の一覧を確認し、現在使われていないバージョンのディレクトリだけを `sudo rm -rf` で削除します。

```bash
readlink /opt/portfolio/current
ls -la /opt/portfolio/releases/
```

## 戻し方

API のサービス、配置したバイナリとディレクトリ、専用ユーザーを削除する場合は、VM で次を実行します。

```bash
sudo systemctl disable --now portfolio-api.service
sudo rm -f /etc/systemd/system/portfolio-api.service
sudo systemctl daemon-reload
sudo rm -rf /opt/portfolio/current /opt/portfolio/releases
sudo deluser --system portfolio_api
```

Nginx の設定を残したまま API を停止・削除しても、`/api/` が 502 を返すだけで、ほかのページには影響しません。
