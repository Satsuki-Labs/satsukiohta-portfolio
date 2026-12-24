# 本番 VM（portfolio-web）の Nginx 設定手順（Origin CA 証明書、mTLS）

本番の VM（`portfolio-web`）の Nginx の設定ファイルと適用スクリプトです。Cloudflare の Origin CA 証明書と Authenticated Origin Pulls（mTLS）を使い、自分の Cloudflare ゾーンを経由した通信だけを受け付けます。デプロイジョブが配置したサイトを配信します。サイトの公開前のため、現在は確認用サブドメイン `check.satsukiohta.dev` で確認します。IP アドレス、ユーザー名、プロジェクト ID、ゾーン ID などの値はこのファイルに書きません。

- IPv6 の TCP 443 のみで待ち受け、IPv4 および TCP 80 では待ち受けません。
- 名前の合わない SNI は `ssl_reject_handshake on;` で拒否します。
- TLS は 1.2 と 1.3 のみに限定し、セッションチケット・セッションキャッシュ・早期データ（0-RTT）を使いません。
- アクセスログには訪問者の丸めた IP アドレス（IPv4 は最後のオクテットを 0、IPv6 は先頭 48 ビット）、応答時間、mTLS 検証結果、接続元の Cloudflare アドレスを記録します。
- VM 上で人が実行するスクリプト（`apply-nginx.sh`・`apply-nginx-hardening.sh`・`make-realip-conf.sh`・`make-origin-csr.sh`）は、最初に `hostname -s` が `portfolio-web` であることと root であることを確認し、異なる場合は何もせずに終了します。

## ファイル一覧

- `nginx.conf`：Nginx メイン設定（`/etc/nginx/nginx.conf` に配置）
- `conf.d/portfolio.conf`：サイト設定（`/etc/nginx/conf.d/portfolio.conf` に配置）
- `portfolio/site-index.conf`：トップページ（`/`）の配信設定（`/etc/nginx/portfolio/site-index.conf` に配置）。公開用と確認用の `server` で共用
- `portfolio/security-headers.conf`：セキュリティヘッダー 5 種の共通定義（`/etc/nginx/portfolio/security-headers.conf` に配置）
- `placeholder/index.html`：使用中のバージョンに `site/` がない間だけ `/` で返す仮のページ（`/var/www/portfolio-placeholder/index.html` に配置）
- `logrotate-nginx`：Nginx のログローテーション設定（`/etc/logrotate.d/nginx` に配置。28 世代かつ 28 日・最大 100M。IP アドレスを 30 日を超えて残さないための値で、空のログもローテーションする）
- `make-realip-conf.sh`：VM の ipset（`cloudflare-v6`）から `/etc/nginx/portfolio/cloudflare-realip.conf` を生成するスクリプト
- `make-origin-csr.sh`：VM 内で Origin CA 用の秘密鍵（`/etc/ssl/portfolio/origin.key`）と CSR を生成するスクリプト
- `make-aop-cert.sh`：手元の PC（Git for Windows の bash 等）で mTLS 用の独自 CA とクライアント証明書を作成するスクリプト
- `portfolio-cert-check.sh`：3 つの証明書ファイルの有効期限と、`/etc/portfolio/expires.d/` に書いた URL の期限を読み取り専用で確認するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-cert-check.service`：`portfolio-cert-check.sh` を実行する oneshot ユニット（`/etc/systemd/system/` に配置）
- `portfolio-cert-check.timer`：毎日 JST 07:25 に `portfolio-cert-check.service` を動かすタイマー（`/etc/systemd/system/` に配置）
- `apply-nginx.sh`：前提確認・バックアップ・Nginx 設定と証明書の有効期限の監視の配置・検証・反映を行うスクリプト
- `portfolio-hardening.conf`：`nginx.service` の systemd ハードニング drop-in（`/etc/systemd/system/nginx.service.d/portfolio-hardening.conf` に配置）
- `apply-nginx-hardening.sh`：drop-in を適用して `restart` と `reload` を確認し、失敗時は自動で外して元に戻すスクリプト

## 実行手順

### 1. Cloudflare トークンの権限追加と mTLS 証明書の作成（手元の PC）

1. Cloudflare の管理画面で、Terraform 用の API トークンに対象 Zone の「SSL and Certificates」Edit と「Cache Rules」Edit の権限を追加します（詳細は [`../../terraform/prod/README.md`](../../terraform/prod/README.md) を参照してください）。
2. 手元の PC（Windows の Git for Windows の bash）でリポジトリのルートから次を実行し、リポジトリ外のディレクトリに mTLS 用の CA（RSA 4096・3650 日）とクライアント証明書（RSA 4096・730 日）を作成します。

```bash
bash infra/server/nginx/make-aop-cert.sh "$HOME/portfolio-aop"
```

3. 画面の案内に従って、次の順に作業します。
   - Cloudflare の管理画面（SSL/TLS → Origin Server → Authenticated Origin Pulls）で、ゾーン単位（Zone-level）の欄に `aop-client.crt`（証明書）と `aop-client.key`（秘密鍵）をアップロードします（有効にするのは手順 6 の Terraform で行います）。
   - `aop-ca.key` と `aop-ca.crt` を Bitwarden に保管します。
   - 保管と登録が済んだら、手元の PC から秘密鍵（`aop-ca.key` と `aop-client.key`）を削除します。

### 2. VM にコピーする（手元の PC → VM）

手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）にコピーします（`scp` の接続方法は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。あわせて、手順 1 で作成した公開部分の証明書 2 つ（`"$HOME/portfolio-aop/aop-ca.crt"` と `"$HOME/portfolio-aop/aop-client.crt"`）も VM のホームディレクトリ（`~/`）にコピーします。

リポジトリのスクリプトは実行権限なしで管理しているため、VM に SSH でログインして実行権限を付けます。

```bash
chmod +x ~/server/nginx/*.sh
```

### 3. Nginx をインストールし、mTLS の公開証明書を配置する（VM）

`nginx` をインストールします（インストール直後は既定の設定で TCP 80 を待ち受けますが、ファイアウォールが TCP 443 しか通しません）。続けて、mTLS 用の CA 証明書とクライアント証明書を `/etc/nginx/portfolio/` にコピーします。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends nginx
sudo install -d -m 0755 /etc/nginx/portfolio
sudo install -m 0644 ~/aop-ca.crt ~/aop-client.crt /etc/nginx/portfolio/
```

### 4. Origin CA の鍵と CSR を作り、証明書を配置する（VM）

VM で次を実行し、`/etc/ssl/portfolio/origin.key`（ECDSA P-256、root のみ読める 0600）と CSR を作ります。

```bash
sudo ~/server/nginx/make-origin-csr.sh
```

画面に出た CSR を Cloudflare の Origin Server 証明書作成画面に貼り、ホスト名 `satsukiohta.dev` と `*.satsukiohta.dev`、有効期限 730 日（2 年）で発行します（もし画面が ECDSA P-256 を受け付けない場合は `sudo ~/server/nginx/make-origin-csr.sh --rsa --force` で RSA 2048 の鍵と CSR を作り直します）。

受け取った証明書（PEM）を VM に保存します（証明書は秘密ではありませんが、ディレクトリは root のみアクセス可能なため、`scp` で直接配置せず `tee` で保存します）。2 行をまとめて貼ると 2 行目も証明書に混ざるため、必ず 1 行ずつ順に実行します。まず次のコマンドを実行し、証明書を貼り付けて Enter を押し、Ctrl+D で入力を終えます。

```bash
sudo tee /etc/ssl/portfolio/origin.crt > /dev/null
```

Ctrl+D で保存を終えたあと、次のコマンドを実行して権限を変更します。

```bash
sudo chmod 0644 /etc/ssl/portfolio/origin.crt
```

### 5. `apply-nginx.sh` を `optional` で実行する（VM）

まず mTLS 検証を `optional` にして設定を反映し、すべての確認項目が `[OK]` であることを確認します。

```bash
sudo ~/server/nginx/apply-nginx.sh --verify-client optional
```

### 6. Terraform を適用する（手元の PC）

[`../../terraform/prod/README.md`](../../terraform/prod/README.md) の手順に従って `terraform plan` と `terraform apply` を実行し、確認用サブドメイン（`check.satsukiohta.dev`）、mTLS の有効化、Cache Rules を反映します。

### 7. `https://check.satsukiohta.dev/` で疎通とログを確認する（手元の PC・VM）

手元の PC から `https://check.satsukiohta.dev/` を開き、ページが 200 で返ることを確認します（デプロイの前は仮のページです）。VM でアクセスログを読み、次の 3 点を確認します。

```bash
sudo tail -n 20 /var/log/nginx/access.log
```

- `client_verify="SUCCESS"` であること（`$ssl_client_verify`）
- `peer=` のアドレス（`$realip_remote_addr`）が ipset `cloudflare-v6` の IP レンジに含まれる IPv6 であること
- 行頭のアドレス（`$remote_addr` を丸めた値）が訪問者側の丸めたアドレスに替わっていること

### 8. mTLS を必須（`on`）に切り替えて確認する（VM・手元の PC）

`optional` のままにするのは手順 7 の確認の間だけです。すぐに `on` へ切り替えます。

```bash
sudo ~/server/nginx/apply-nginx.sh --verify-client on
```

Cloudflare がページを 300 秒キャッシュするため、5 分待ってからもう一度手元の PC から `https://check.satsukiohta.dev/` を開き、200 が返ることと、VM の `/var/log/nginx/access.log` に新しい行（200、`client_verify="SUCCESS"`）が出たことを確認します。

### 9. systemd のハードニング設定を適用して確認する（VM・手元の PC）

VM で systemd のハードニング drop-in を適用します。

```bash
sudo ~/server/nginx/apply-nginx-hardening.sh
```

`nginx restart`・`nginx reload`・`nginx の設定値` がすべて `[OK]` であることを確認し、同じく 5 分待ってから `https://check.satsukiohta.dev/` を開き、200 が返ることと `/var/log/nginx/access.log` に新しい行が出たことを確認します。

### 10. 証明書の有効期限の監視を手動で実行して確認する（VM）

監視を 1 回手動で実行し、3 つの証明書がすべて `[OK]` で出ることを確認します。監視結果の通知は [`../notify/README.md`](../notify/README.md) で設定します。

```bash
sudo systemctl start portfolio-cert-check.service
sudo journalctl -u portfolio-cert-check.service -n 20 --no-pager
```

### 11. 接続できなかったとき

手順 7〜9 で接続できない場合は、先に進まず原因を調べます。

## URL の期限の監視

証明書のほかに期限を監視するものは、`/etc/portfolio/expires.d/` に 1 件 1 ファイルで置きます。中身は期限の日付 1 行（`YYYY-MM-DD`、UTC）で、URL などの値は書きません。`portfolio-cert-check.sh` がファイル名の順に読み、その日の 0:00（UTC）に切れるものとして、証明書と同じ基準で判定します。

- 残り 60 日以下は `[要確認]`、期限切れと形式の誤りは `[NG]` です。
- ディレクトリがないか空で、下の 2 つのタイマーも配置されていないときは、証明書だけを確認します。
- `portfolio-backup.timer` が配置されているのに [DB のバックアップ](../backup/README.md)の書き込み用 URL の期限ファイル `backup-write-url` がなければ、`[NG]` です。
- `portfolio-daily.timer` が配置されているのに、[日次ジョブ](../daily/README.md)の読み取り用 URL の期限ファイル `honeypot-read-url` がなければ、取り込みを無効にしていても `[NG]` です。

## `/api/` のプロキシとレート制限

- `/api/` へのリクエストは、`upstream portfolio_api` 経由で API の Unix ドメインソケット（`/run/portfolio-api/api.sock`、`keepalive 4`）へプロキシします。
- 両方の API 用 location でセキュリティヘッダーを `server` ブロックから継承し、`Cache-Control` は API の応答ヘッダーを使います。
- `CF-Connecting-IP`、`CF-Connecting-IPv6`、`X-Forwarded-For` は API に渡しません。`/api/visit` に限り、Nginx が判定した `$remote_addr` で `X-Real-IP` を上書きし、それ以外では削除します。`/api/visit` のリクエスト本文は上限を 1 KiB とし、本文と `Content-Length` は API に転送しません。
- `/api/visit` は毎分 10 回、ほかの `/api/` は毎秒 10 回に制限します。どちらも `burst=20 nodelay` です。`/api/visit` は `limit_req_log_level info` を指定し、拒否時に元の IP アドレスがエラーログに残るのを防ぎます。拒否件数はアクセスログの 429 で確認します。
- 制限のキー（`$limit_key`）には IPv6 を先頭 64 ビット（先頭 4 グループ）にまとめた値を使い、IPv4 と IPv4 射影アドレス（`::ffff:a.b.c.d`）は `$remote_addr` をそのまま使います。`::` による省略は展開してからまとめます（例：`2001:db8:1::5` のキーは `2001:db8:1:0`）。変換規則は `nginx.conf` の `map $remote_addr $limit_key` にあります。

レート制限の超過や上流 API の異常時に Nginx が直接返すエラー応答（`429`・`502`・`504`）は、`Content-Type: application/json`、`Cache-Control: no-store`、セキュリティヘッダー付きの JSON です（API が返す 503 などはそのまま通します）。`/api/` 全体に適用されます。本文と意味は [`../api/README.md`](../api/README.md) の「`/api/health` の応答」を参照してください。

## サイトの配信

| パス | 配信元 | `Cache-Control`（成功時） |
|---|---|---|
| `/_astro/` | `/opt/portfolio/assets/_astro/` | `public, max-age=31536000, immutable` |
| それ以外（`/api/` を除く） | `/opt/portfolio/current/site/` | `public, max-age=0, s-maxage=300` |

- `/_astro/` のファイルは、デプロイジョブが直近のバージョンの分をまとめて配置します（[`../deploy/README.md`](../deploy/README.md)）。
- 使用中のバージョンに `site/` がなければ、`/` は仮のページ、ほかのパスは 404 を返します。`site/` があって `index.html` がない場合は、`/` も 404 です。

デプロイジョブと `apply-nginx.sh` は、VM の中だけで使う `/run/portfolio-nginx-check.sock` で配信を確認します。このソケットは、公開用と同じ設定の `/` と、常に 204 を返す `/nginx-status` だけを返し、アクセスログには記録しません。

```bash
curl -i --unix-socket /run/portfolio-nginx-check.sock http://localhost/
```

Nginx が強制終了するとソケットのファイルが残り、次の起動が失敗します。そのため、`portfolio-hardening.conf` の `ExecStartPre=` で起動の前に消します。

## 未実装の項目

- Astro の出力に合わせた CSP の詳細調整（フロントエンドの導入時）
- `nginx.service` のメモリ上限（`MemoryHigh`・`MemoryMax`）（アプリ導入後のメモリ測定後）
- `satsukiohta.dev` 本番ドメインの DNS 切り替えと `check.satsukiohta.dev` の削除（サイト公開時）

## 戻し方

Nginx と証明書の有効期限の監視のタイマーを止める場合：

```bash
sudo systemctl disable --now nginx
sudo systemctl disable --now portfolio-cert-check.timer
```

systemd のハードニング設定（drop-in）だけを外す場合（強制終了の後に残ったソケットのファイルも、自動では消えなくなります）：

```bash
sudo rm -f /etc/systemd/system/nginx.service.d/portfolio-hardening.conf
sudo systemctl daemon-reload
sudo systemctl restart nginx
```

設定を以前の commit に戻す場合は、デプロイジョブも戻す必要があるかを [`../deploy/README.md`](../deploy/README.md#止め方と戻し方) で確認します。

Google Cloud のファイアウォールと VM 内のファイアウォールは変更しないため、Nginx を止めれば TCP 443 は応答しなくなります。設定を初回適用前の状態に戻す場合は、`/var/lib/portfolio/nginx-backup/` からコピーして戻します。Cloudflare 側のリソースを戻す場合は、手元の PC で Terraform を編集して `terraform apply` を実行します。
