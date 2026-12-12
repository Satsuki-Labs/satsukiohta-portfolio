# 本番 VM（portfolio-web）のファイアウォール手順

本番の VM（`portfolio-web`）の中で、Google Cloud のファイアウォールに加えて `iptables`・`ip6tables`・`ipset` により入口を絞るためのファイルと手順です。IP アドレス、ユーザー名、プロジェクト ID などの値はこのファイルに書きません。

- 入る通信は既定で捨て（`INPUT`・`FORWARD` は `DROP`）、出る通信は絞りません（`OUTPUT` は `ACCEPT`）。
- TCP 443 番は、IPv6 で ipset `cloudflare-v6` に含まれる送り元からだけ受けます。
- TCP 22 番は、`tailscale0` からだけ受けます。
- 人が実行するスクリプト（`apply-firewall.sh`・`update-cloudflare-ipset.sh`）は、最初に `hostname -s` が `portfolio-web` であることを確認し、異なる場合は何もせずに終了します。起動時にネットワーク設定より前で動く `portfolio-firewall.sh` は、その時点のホスト名が `localhost` のためホスト名を確認しません（配置時に `apply-firewall.sh` が確認します）。

## ファイル一覧

- `rules.v4`：IPv4（内部向け）の `filter` テーブルのルール
- `rules.v6`：IPv6（外部向け）の `filter` テーブルのルール
- `portfolio-firewall.sh`：起動時に ipset → iptables/ip6tables の順でルールを復元するスクリプト（`/usr/local/sbin/` に配置）
- `portfolio-firewall.service`：ネットワーク起動前に `portfolio-firewall.sh start` を実行する systemd ユニット（`/etc/systemd/system/` に配置）
- `apply-firewall.sh`：自動ロールバック（10 分）を仕込んでからルールとユニットを適用し、アドレス受け取りと外への到達を確認するスクリプト
- `update-cloudflare-ipset.sh`：Cloudflare の公開 API から IPv6 の範囲を取得し、`cloudflare-v6` と比較・反映して保存するスクリプト

## 実行手順

### 1. 前提

初期設定（[`../base/README.md`](../base/README.md)）が完了していることを確認します。特に次の 4 点が前提です。

- 初回起動の確認で、イメージに既存のファイアウォールルールがなかったこと
- シリアルコンソールでログインできることを確認済みであること
- 自動ロールバックの仕組み（`../lib/rollback.sh`・`../lib/confirm-change.sh`）があること
- `tailscaled` が `--netfilter-mode=off` で動いており、iptables に独自の鎖を足していないこと

### 2. VM に写す

手元の PC から、リポジトリの `infra/server/` を Tailscale 経由の `scp` で VM のホームディレクトリ（`~/`）に写します（`scp` のつなぎ方は [`../base/README.md`](../base/README.md) の手順 1 を参照してください）。

Windows から写すと実行権限が付かないことがあるため、VM に SSH で入ったあとで実行権限を付けます。

```bash
chmod +x ~/server/lib/confirm-change.sh ~/server/base/*.sh ~/server/firewall/*.sh
```

### 3. ipset を入れる

`ipset` は Ubuntu の main リポジトリにあるパッケージです（常駐プロセスは増えません）。スクリプトの中では入れないため、先に手で入れます。

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends ipset
```

### 4. `apply-firewall.sh` を動かす

`sudo` で実行します。初回は未知のルールがないことを確かめたうえで、10 分後に自動ロールバックするタイマーを仕込んでからルールとユニットを適用します。

```bash
sudo ~/server/firewall/apply-firewall.sh
```

- 適用後、この時点では `cloudflare-v6` が空のため、TCP 443 番は閉じた状態です。
- 出力に `NG` があるとき、または `要確認` があるときは確定しません。中身を見て、わからなければ 10 分後に自動で戻るのを待ちます。
- `NG` も `要確認` もなければ、**今の SSH セッションを閉じずに**別の端末（または別ウィンドウ）から Tailscale 経由で新しく SSH ログインできることを確かめ、10 分以内に確定します。

```bash
sudo ~/server/lib/confirm-change.sh firewall
```

- 確定の後、1 時間以内に、IPv6 のアドレスの有効期限（`valid_lft`）が延びていることと、カーネルの破棄ログに DHCPv6 応答（`DPT=546`）が出ていないことを確かめます（DHCPv6 の更新は、自動ロールバックの 10 分より後に来ることがあるため）。

```bash
ip -6 addr show scope global
sudo journalctl -k --no-pager | grep 'portfolio-drop6 ' | grep 'DPT=546' || true
```

### 5. `update-cloudflare-ipset.sh` を動かす

まず引数なし（確認のみ）で動かし、表示された IPv6 の範囲が Google Cloud のファイアウォール規則 `allow-cloudflare-https` の範囲（Terraform の `plan` で見たもの）と一致することを見比べます。このとき、取得した一覧の SHA-256 と、その値を付けた反映用のコマンドが画面に出ます。

```bash
sudo ~/server/firewall/update-cloudflare-ipset.sh
```

一致していることを確かめてから、画面に出た `--apply` 付きのコマンド（SHA-256 が入ったもの）をそのまま実行し、ipset を入れ替えて再起動用に `/etc/portfolio/firewall/ipsets` へ保存します。反映時に取り直した一覧の SHA-256 が変わっていれば、何も変更せずに止まるので、引数なしで見直します。

### 6. VM を再起動して確かめる

手順 4 の確定と手順 5 の反映が済んでいることを確かめてから、VM を再起動します。

```bash
sudo reboot
```

再起動後はネットワークが立ち上がる前からファイアウォールが効いているため、アドレスの受け取りもここで確かめられます。Tailscale 経由で入り直し、ユニットが成功していること・ルールと ipset が戻っていることを確認します。

```bash
systemctl status portfolio-firewall.service --no-pager
sudo iptables -S
sudo ip6tables -S
sudo ipset list cloudflare-v6
```

- 5 分たっても Tailscale で入れない場合は、手順 8 に従ってシリアルコンソールから戻します。

### 7. Cloudflare の範囲が変わったとき

Terraform の `plan` に Cloudflare の範囲の差分が出たら、Terraform の `apply` とあわせて手順 5 をやり直し、ipset を入れ替えた後、`sudo ~/server/nginx/make-realip-conf.sh` を動かします。

### 8. 締め出されたとき

Tailscale で入れなくなった場合は、シリアルコンソールからログインして戻します。シリアルコンソールの開け方・つなぎ方・閉じ方は [`infra/terraform/prod/README.md`](../../terraform/prod/README.md) の「シリアルコンソールを開ける・閉める」を参照してください。

シリアルコンソールでログインしたら、自動ロールバック用に作成された戻すスクリプトを実行します。

```bash
sudo /var/lib/portfolio/rollback/firewall/rollback.sh
```

## ルールを直すときの決まり

- ルールを変更するときは、リポジトリの `rules.v4`・`rules.v6` を編集し、VM に写してから `apply-firewall.sh` を動かします。
- `iptables-save` や `ip6tables-save` の出力をリポジトリの `rules.v4`・`rules.v6` に書き戻さないでください（リポジトリのファイルを正にするため）。

## 起動時のユニットが失敗したとき

- 起動時に `portfolio-firewall.service` の読み込みが失敗した場合、VM の中のルールは空（すべて受ける状態）になりますが、Google Cloud のファイアウォールは閉じたままです。
- ユニットが失敗していないかは、毎朝の状態確認（[`../updates/README.md`](../updates/README.md)）で見張ります。

## 戻し方

- **確定前**：`confirm-change.sh firewall` を打たなければ、10 分後に自動で元に戻ります。
- **確定後**：ユニットを無効化してから、IPv4・IPv6 の `filter` テーブルの既定を `ACCEPT` にしてルールを空にします。Google Cloud のファイアウォールは閉じたままのため、外からは Cloudflare からの 443 番しか届きません。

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
