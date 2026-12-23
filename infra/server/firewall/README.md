# 本番 VM（portfolio-web）のファイアウォール手順

本番の VM（`portfolio-web`）の中で、Google Cloud のファイアウォールに加えて `iptables`・`ip6tables`・`ipset` によりインバウンド通信を制限するためのファイルと手順です。IP アドレス、ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- インバウンドは既定で破棄し（`INPUT`・`FORWARD` は `DROP`）、アウトバウンドはここでは制限しません（`OUTPUT` は `ACCEPT`）。本番のアウトバウンドは、VPC のファイアウォールルールで制限しています（[infra/terraform/prod](../../terraform/prod/README.md)）。
- TCP 443 は、IPv6 で ipset `cloudflare-v6` に含まれる送信元からだけ受け付けます。
- TCP 22 は、`tailscale0` からだけ受け付けます。
- 人が実行するスクリプト（`apply-firewall.sh`・`update-cloudflare-ipset.sh`）は、最初に `hostname -s` が `portfolio-web` であることを確認し、異なる場合は何もせずに終了します。起動時にネットワーク設定より前で動く `portfolio-firewall.sh` は、その時点のホスト名が `localhost` のためホスト名を確認しません（配置時に `apply-firewall.sh` が確認します）。

## ファイル一覧

- `rules.v4`：IPv4（内部向け）の `filter` テーブルのルール
- `rules.v6`：IPv6（外部向け）の `filter` テーブルのルール
- `portfolio-firewall.sh`：起動時に ipset → iptables/ip6tables の順でルールを復元するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-firewall.service`：ネットワーク起動前に `portfolio-firewall.sh start` を実行する systemd ユニット（`/etc/systemd/system/` に配置）
- `apply-firewall.sh`：自動ロールバック（10 分）を設定してからルールとユニットを適用し、DHCP・DHCPv6 によるアドレスの取得と外部への疎通を確認するスクリプト
- `update-cloudflare-ipset.sh`：Cloudflare の公開 API から IPv6 の IP レンジを取得し、`cloudflare-v6` と比較・反映して保存するスクリプト

## 実行手順

### 1. 前提

初期設定（[`../base/README.md`](../base/README.md)）が完了していることを確認します。特に次の 4 点が前提です。

- 初回起動の確認で、イメージに既存のファイアウォールルールがなかったこと
- シリアルコンソールでログインできることを確認済みであること
- 自動ロールバックの仕組み（`../lib/rollback.sh`・`../lib/confirm-change.sh`）があること
- `tailscaled` が `--netfilter-mode=off` で動いており、iptables に独自のチェインを追加していないこと

### 2. VM にコピーする

手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）にコピーします（`scp` の接続方法は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。

リポジトリのスクリプトは実行権限なしで管理しているため、VM に SSH でログインして実行権限を付けます。

```bash
chmod +x ~/server/lib/confirm-change.sh ~/server/base/*.sh ~/server/firewall/*.sh
```

### 3. ipset を入れる

`ipset` は Ubuntu の main リポジトリにあるパッケージです（常駐プロセスは増えません）。スクリプトの中ではインストールしないため、先に手動でインストールします。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends ipset
```

### 4. `apply-firewall.sh` を実行する

`sudo` で実行します。初回は未知のルールがないことを確認したうえで、10 分後に自動ロールバックするタイマーを設定してからルールとユニットを適用します。

```bash
sudo ~/server/firewall/apply-firewall.sh
```

- 初回の適用後は `cloudflare-v6` が空のため、TCP 443 は閉じた状態です。
- `NG` が 1 つでもあれば、確定せずに 10 分後の自動ロールバックを待ちます。
- `要確認` は、カーネルログを取得できず、DHCP・DHCPv6 の応答の破棄ログを確認できなかったときに出ます。取得できなかった原因がわかり、`sudo journalctl -k --no-pager` か `sudo dmesg` で、`portfolio-drop4`（`DPT=68`）と `portfolio-drop6`（`DPT=546`）の破棄ログがないことを確認できたときだけ、確定に進みます。確認できなければ、確定せずに 10 分後の自動ロールバックを待ちます。
- `NG` がなく、`要確認` も出ていないか、上の確認ができたときは、**今の SSH セッションを閉じずに**別の端末（または別ウィンドウ）から Tailscale 経由で新しく SSH ログインできることを確認し、10 分以内に確定します。ログインできなければ、確定せずに 10 分後の自動ロールバックを待ちます。

```bash
sudo ~/server/lib/confirm-change.sh firewall
```

- 確定の後、1 時間以内に、IPv6 のアドレスの有効期限（`valid_lft`）が延びていることと、カーネルの破棄ログに DHCPv6 応答（`DPT=546`）が出ていないことを確認します（DHCPv6 の更新は、自動ロールバックの 10 分より後に来ることがあるため）。

```bash
ip -6 addr show scope global
sudo journalctl -k --no-pager | grep 'portfolio-drop6 ' | grep 'DPT=546' || true
```

### 5. `update-cloudflare-ipset.sh` を実行する

まず引数なし（確認のみ）で実行し、表示された IPv6 の IP レンジが、Google Cloud のファイアウォールルール `allow-cloudflare-https` の IP レンジ（Terraform の `plan` に表示されたもの）と一致することを確認します。このとき、取得した一覧の SHA-256 と、その値を付けた反映用のコマンドが画面に出ます。

```bash
sudo ~/server/firewall/update-cloudflare-ipset.sh
```

一致していることを確認してから、画面に出た `--apply` 付きのコマンド（SHA-256 が入ったもの）をそのまま実行し、ipset を入れ替えて再起動用に `/etc/portfolio/firewall/ipsets` へ保存します。反映時に取り直した一覧の SHA-256 が変わっていれば、何も変更せずに終了するので、引数なしの実行からやり直します。

### 6. VM を再起動して確認する

手順 4 の確定と手順 5 の反映が済んでいることを確認してから、VM を再起動します。

```bash
sudo reboot
```

再起動後はネットワークが立ち上がる前からファイアウォールが効いているため、アドレスを取得できることもここで確認できます。Tailscale 経由で再度ログインし、ユニットが成功していること・ルールと ipset が戻っていることを確認します。

```bash
systemctl status portfolio-firewall.service --no-pager
sudo iptables -S
sudo ip6tables -S
sudo ipset list cloudflare-v6
```

- 5 分たっても Tailscale 経由でログインできない場合は、手順 8 に従ってシリアルコンソールから戻します。

### 7. Cloudflare の IP レンジが変わったとき

Terraform の `plan` に Cloudflare の IP レンジの差分が出たら、Terraform の `apply` とあわせて手順 5 をやり直し、ipset を入れ替えた後、`sudo ~/server/nginx/make-realip-conf.sh` を実行します。

### 8. SSH で接続できなくなったとき

Tailscale 経由でログインできなくなった場合は、シリアルコンソールからログインして戻します。シリアルコンソールの開け方・接続方法・閉じ方は [`infra/terraform/prod/README.md`](../../terraform/prod/README.md) の「シリアルコンソールを開ける・閉める」を参照してください。

シリアルコンソールでログインしたら、自動ロールバック用に作成されたロールバックスクリプトを実行します。

```bash
sudo /var/lib/portfolio/rollback/firewall/rollback.sh
```

## ルールを変更するとき

- リポジトリの `rules.v4`・`rules.v6` を編集し、VM にコピーしてから `apply-firewall.sh` を実行します。
- `iptables-save` や `ip6tables-save` の出力をリポジトリの `rules.v4`・`rules.v6` に書き戻さないでください（リポジトリのファイルを唯一の変更元にするため）。

## 起動時のユニットが失敗したとき

- 起動時に `portfolio-firewall.service` の読み込みが失敗した場合、VM 内のルールは空（すべて受け付ける状態）になりますが、Google Cloud のファイアウォールは閉じたままです。
- ユニットが失敗していないかは、日次ヘルスチェック（[`../updates/README.md`](../updates/README.md)）で確認します。

## 戻し方

- **確定前**：`confirm-change.sh firewall` を実行しなければ、10 分後に自動で元に戻ります。
- **確定後**：ユニットを無効化してから、IPv4・IPv6 の `filter` テーブルの既定を `ACCEPT` にしてルールを空にします。Google Cloud のファイアウォールは閉じたままのため、外部から到達できるのは Cloudflare からの TCP 443 だけです。

```bash
sudo systemctl disable portfolio-firewall.service
sudo iptables -P INPUT ACCEPT
sudo iptables -P FORWARD ACCEPT
sudo iptables -P OUTPUT ACCEPT
sudo iptables -F
sudo ip6tables -P INPUT ACCEPT
sudo ip6tables -P FORWARD ACCEPT
sudo ip6tables -P OUTPUT ACCEPT
sudo ip6tables -F
```
