# 本番 VM（portfolio-web）の Nginx と Cloudflare からの入口手順

本番の VM（`portfolio-web`）に Nginx を入れ、Cloudflare の Origin CA 証明書と Authenticated Origin Pulls（mTLS）によって自分の Cloudflare からの通信だけを IPv6 の 443 番で受け、確認用サブドメイン `check.satsukiohta.dev` で仮のページを返すための設定ファイルとスクリプトです。IP アドレス、ユーザー名、プロジェクト ID、ゾーン ID などの値はこのファイルに書きません。

- IPv6 の 443 番のみで待ち受け、IPv4 および 80 番では待ち受けません。
- 名前の合わない SNI は `ssl_reject_handshake on;` で断ります。
- TLS は 1.2 と 1.3 のみに限定し、セッションチケット・セッションキャッシュ・早期データ（0-RTT）を使いません。
- アクセスログには訪問者の丸めた IP アドレス（IPv4 は最後のオクテットを 0、IPv6 は先頭 48 ビット）、応答時間、mTLS 検証結果、接続元の Cloudflare アドレスを記録します。
- VM 上で人が実行するスクリプト（`apply-nginx.sh`・`apply-nginx-hardening.sh`・`make-realip-conf.sh`・`make-origin-csr.sh`）は、最初に `hostname -s` が `portfolio-web` であることと root であることを確認し、異なる場合は何もせずに終了します。

## ファイル一覧

- `nginx.conf`：Nginx メイン設定（`/etc/nginx/nginx.conf` に配置）
- `conf.d/portfolio.conf`：サイト設定（`/etc/nginx/conf.d/portfolio.conf` に配置）
- `portfolio/security-headers.conf`：セキュリティヘッダー 5 種の共通定義（`/etc/nginx/portfolio/security-headers.conf` に配置）
- `placeholder/index.html`：疎通確認用の仮ページ（`/var/www/portfolio-placeholder/index.html` に配置）
- `logrotate-nginx`：Nginx のログローテーション設定（`/etc/logrotate.d/nginx` に配置。30 日・最大 100M）
- `make-realip-conf.sh`：VM の ipset（`cloudflare-v6`）から `/etc/nginx/portfolio/cloudflare-realip.conf` を生成するスクリプト
- `make-origin-csr.sh`：VM 内で Origin CA 用の秘密鍵（`/etc/ssl/portfolio/origin.key`）と CSR を生成するスクリプト
- `make-aop-cert.sh`：手元の PC（Git for Windows の bash 等）で mTLS 用の独自 CA とクライアント証明書を作成するスクリプト
- `portfolio-cert-check.sh`：3 つの証明書ファイルの有効期限を読み取り専用で確認するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-cert-check.service`：`portfolio-cert-check.sh` を実行する oneshot ユニット（`/etc/systemd/system/` に配置）
- `portfolio-cert-check.timer`：毎日 JST 07:25 に `portfolio-cert-check.service` を動かすタイマー（`/etc/systemd/system/` に配置）
- `apply-nginx.sh`：前提確認・バックアップ・Nginx 設定と証明書見張りの配置・検証・反映を行うスクリプト
- `portfolio-hardening.conf`：`nginx.service` の systemd ハードニング drop-in（`/etc/systemd/system/nginx.service.d/portfolio-hardening.conf` に配置）
- `apply-nginx-hardening.sh`：drop-in を適用して `restart` と `reload` を確かめ、失敗時は自動で外して元に戻すスクリプト

## 実行手順

### 1. Cloudflare トークンの権限追加と mTLS 証明書の作成（手元の PC）

1. Cloudflare の管理画面で、Terraform 用の API トークンに対象 Zone の「SSL and Certificates」Edit と「Cache Rules」Edit の権限を足します（詳細は [`../../terraform/prod/README.md`](../../terraform/prod/README.md) を参照してください）。
2. 手元の PC（Windows の Git for Windows の bash）でリポジトリのルートから次を実行し、リポジトリ外のフォルダに mTLS 用の CA（RSA 4096・3650 日）とクライアント証明書（RSA 4096・730 日）を作成します。

```bash
bash infra/server/nginx/make-aop-cert.sh "$HOME/portfolio-aop"
```

3. 画面の案内に従って、次の順に作業します。
   - Cloudflare の管理画面（SSL/TLS → Origin Server → Authenticated Origin Pulls）で、ゾーン単位（Zone-level）の欄に `aop-client.crt`（証明書）と `aop-client.key`（秘密鍵）を上げます（有効にするのは手順 6 の Terraform で行います）。
   - `aop-ca.key` と `aop-ca.crt` を Bitwarden に保管します。
   - 保管と登録が済んだら、手元の PC から秘密鍵（`aop-ca.key` と `aop-client.key`）を削除します。

### 2. VM に写す（手元の PC → VM）

手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）に写します（`scp` のつなぎ方は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。あわせて、手順 1 で作成した公開部分の証明書 2 つ（`"$HOME/portfolio-aop/aop-ca.crt"` と `"$HOME/portfolio-aop/aop-client.crt"`）も VM のホームディレクトリ（`~/`）に写します。

Windows から写すと実行権限が付かないことがあるため、VM に SSH で入ったあとで実行権限を付けます。

```bash
chmod +x ~/server/nginx/*.sh
```

### 3. Nginx を入れ、mTLS の公開証明書を置く（VM）

`nginx` をインストールします（入れた直後は既定の設定で 80 番を待ち受けますが、ファイアウォールが 443 番しか通しません）。続けて、mTLS 用の CA 証明書とクライアント証明書の写しを `/etc/nginx/portfolio/` に置きます。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends nginx
sudo install -d -m 0755 /etc/nginx/portfolio
sudo install -m 0644 ~/aop-ca.crt ~/aop-client.crt /etc/nginx/portfolio/
```

### 4. Origin CA の鍵と CSR を作り、証明書を置く（VM）

VM で次を実行し、`/etc/ssl/portfolio/origin.key`（ECDSA P-256、root のみ読める 0600）と CSR を作ります。

```bash
sudo ~/server/nginx/make-origin-csr.sh
```

画面に出た CSR を Cloudflare の Origin Server 証明書作成画面に貼り、ホスト名 `satsukiohta.dev` と `*.satsukiohta.dev`、有効期限 730 日（2 年）で発行します（もし画面が ECDSA P-256 を受け付けない場合は `sudo ~/server/nginx/make-origin-csr.sh --rsa --force` で RSA 2048 の鍵と CSR を作り直します）。

受け取った証明書（PEM）を VM に置きます（証明書は秘密ではありませんが、フォルダは root のみアクセス可能なため `scp` で直接置かず `tee` で保存します）。2 行をまとめて貼ると 2 行目も証明書に混ざるため、必ず 1 行ずつ順に実行します。まず次の命令を実行し、証明書を貼り付けて Enter を押し、Ctrl+D で入力を終えます。

```bash
sudo tee /etc/ssl/portfolio/origin.crt > /dev/null
```

Ctrl+D で保存を終えたあと、次の命令を実行して権限を変更します。

```bash
sudo chmod 0644 /etc/ssl/portfolio/origin.crt
```

### 5. `apply-nginx.sh` を `optional` で動かす（VM）

まず mTLS 検証を `optional` にして設定を反映し、すべての確認項目が `[OK]` であることを確かめます。

```bash
sudo ~/server/nginx/apply-nginx.sh --verify-client optional
```

### 6. Terraform を適用する（手元の PC）

[`../../terraform/prod/README.md`](../../terraform/prod/README.md) の手順に従って `terraform plan` と `terraform apply` を実行し、確認用サブドメイン（`check.satsukiohta.dev`）、mTLS の有効化、キャッシュの決まりを反映します。

### 7. `https://check.satsukiohta.dev/` で疎通とログを確かめる（手元の PC・VM）

手元の PC から `https://check.satsukiohta.dev/` を開き、仮のページ（「準備中」）が 200 で返ることを確認します。VM でアクセスログを読み、次の 3 点を確認します。

```bash
sudo tail -n 20 /var/log/nginx/access.log
```

- `client_verify="SUCCESS"` であること（`$ssl_client_verify`）
- `peer=` のアドレス（`$realip_remote_addr`）が ipset `cloudflare-v6` の範囲に含まれる IPv6 であること
- 行頭のアドレス（`$remote_addr` を丸めた値）が訪問者側の丸めたアドレスに替わっていること

### 8. mTLS を必須（`on`）に切り替えて確かめる（VM・手元の PC）

`optional` のままにするのは手順 7 の確認の間だけです。すぐに `on` へ切り替えます。

```bash
sudo ~/server/nginx/apply-nginx.sh --verify-client on
```

Cloudflare が仮のページを 300 秒キャッシュするため、5 分待ってからもう一度手元の PC から `https://check.satsukiohta.dev/` を開き、200 が返ることと、VM の `/var/log/nginx/access.log` に新しい行（200、`client_verify="SUCCESS"`）が出たことを確かめます。

### 9. systemd の守りを適用して確かめる（VM・手元の PC）

VM で systemd のハードニング drop-in を適用します。

```bash
sudo ~/server/nginx/apply-nginx-hardening.sh
```

`nginx restart` と `nginx reload` の両方が `[OK]` であることを確認し、同じく 5 分待ってから `https://check.satsukiohta.dev/` を開き、200 が返ることと `/var/log/nginx/access.log` に新しい行が出たことを確かめます。

### 10. 証明書の見張りを手で動かして確かめる（VM）

証明書期限の見張りを 1 回手動実行し、3 つの証明書がすべて `[OK]` で出ることを確認します。

```bash
sudo systemctl start portfolio-cert-check.service
sudo journalctl -u portfolio-cert-check.service -n 20 --no-pager
```

### 11. つながらなかったとき

手順 7〜9 でつながらない場合は、先に進まず原因を調べます（Cloudflare から IPv6 のみの本番へ到達できない場合は、外部 IPv4 の追加を検討します）。

## `/api/` のプロキシとレート制限

- `/api/` へのリクエストは、`upstream portfolio_api` 経由で API の Unix ドメインソケット（`/run/portfolio-api/api.sock`、`keepalive 4`）へプロキシします。
- `location /api/` には `add_header` を書かず、セキュリティヘッダーは `server` ブロックから継承し、`Cache-Control` は API 側の応答ヘッダーを使います。
- レート制限は `10r/s`、`burst=20`（`nodelay`）で設定しています。キー（`$limit_key`）には IPv6 を先頭 64 ビット（先頭 4 グループ）にまとめた値を使い、IPv4 と、`::ffff:` で始まる IPv4 射影アドレスは `$remote_addr` をそのまま使います。

| `$remote_addr` | キー |
|---|---|
| `2001:db8:1:2:3:4:5:6` | `2001:db8:1:2` |
| `2001:db8:1:2::5` | `2001:db8:1:2` |
| `2001:db8:1::5` | `2001:db8:1:0` |
| `2001:db8::5` | `2001:db8:0:0` |
| `2001:db8::4:5:6:7:8` | `2001:db8:0:4` |
| `2001::3:4:5:6:7:8` | `2001:0:3:4` |
| `2001::4:5:6:7:8` | `2001:0:0:4` |
| `2001::5` | `2001:0:0:0` |
| `::1` | `0:0:0:0` |
| `::2:3:4:5:6:7:8` | `0:2:3:4` |

レート制限の超過や上流 API の異常時に Nginx が直接返すエラー応答は、`Content-Type: application/json`、`Cache-Control: no-store`、セキュリティヘッダー付きで次の JSON を返します（API が返す 503 などはそのまま通します）。

| ステータス | 追加ヘッダー | 本文 | 意味 |
|---|---|---|---|
| `429` | `Retry-After: 1` | `{"status":"rate_limited"}` | レート制限を超過 |
| `502` | なし | `{"status":"unavailable","failed":["api"]}` | 上流の API に接続できない |
| `504` | なし | `{"status":"unavailable","failed":["api"]}` | API からの応答がタイムアウト |

## まだ入っていないもの

以下の項目は後の工程で追加するため、この段階では入れていません。

- リリース版フォルダと `/_astro/` の共通置き場からの配信設定（デプロイとフロントエンドの導入時）
- Astro の出力に合わせた CSP の詳細調整（フロントエンドの導入時）
- 証明書期限見張りからの Slack 通知と Healthchecks.io への合図（追加予定）
- `nginx.service` のメモリ上限（`MemoryHigh`・`MemoryMax`）（アプリ導入後のメモリ測定後）
- `satsukiohta.dev` 本番ドメインの DNS 切り替えと `check.satsukiohta.dev` の削除（サイト公開時）

## 戻し方

Nginx と証明書見張りのタイマーを止める場合：

```bash
sudo systemctl disable --now nginx
sudo systemctl disable --now portfolio-cert-check.timer
```

systemd の守り（drop-in）だけを外す場合：

```bash
sudo rm -f /etc/systemd/system/nginx.service.d/portfolio-hardening.conf
sudo systemctl daemon-reload
sudo systemctl restart nginx
```

Google Cloud のファイアウォールと VM 内のファイアウォールは変更しないため、Nginx を止めれば 443 番は応答しなくなります。設定を初回適用前の状態に戻す場合は、`/var/lib/portfolio/nginx-backup/` から写し戻します。Cloudflare 側の資源を戻す場合は、手元で Terraform を編集して `terraform apply` を実行します。
