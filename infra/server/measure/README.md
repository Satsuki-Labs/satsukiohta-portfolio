# メモリ測定スクリプト

メモリ 1GB の VM に、OS と出来合いの部品（PostgreSQL 16、Nginx、Tailscale）を入れた状態で、アプリに使えるメモリがどれだけ残るかを測るためのスクリプト群です。

## ファイル一覧

- `setup-measure-vm.sh`
  - **測定用 VM（`mem-test`）専用です。本番の VM では絶対に動かさないでください。**
  - PostgreSQL 16、Nginx、Tailscale を導入し、測定用の仮設定を適用します（スワップは作りません。Tailscale にはログインしません）。
  - `/etc/hostname` が `mem-test` でない場合はエラーで終了します。
- `warm-up.sh`
  - **測定用 VM（`mem-test`）専用です。本番の VM では絶対に動かさないでください。**
  - Nginx（`http://127.0.0.1/`）への 50 回のリクエストと、PostgreSQL への `SELECT 1;` を 1 回実行し、軽く動かした状態を作ります。
  - `/etc/hostname` が `mem-test` でない場合はエラーで終了します。
- `measure-memory.sh`
  - **本番の VM でも動かせます。** 読み取り専用で、ファイルの作成や設定の変更は一切行いません。
  - 測定日時（UTC）、カーネル・CPU 数・稼働時間、`/proc/meminfo` の主要項目、`free -m`、systemd サービス別メモリ使用量（上位 15 件）、プロセス別 PSS（上位 15 件）を標準出力に表示します。
  - 出力には IP アドレス、ホスト名、コマンドライン引数を含めません。

## 使い方

### 1. 測定用 VM（`mem-test`）での測定

```bash
chmod +x setup-measure-vm.sh warm-up.sh measure-memory.sh

# 状態 A（何も入れていない状態）を測る（起動から 5 分待機後）
sudo ./measure-memory.sh > state-a.txt

# 部品を導入・設定する
sudo ./setup-measure-vm.sh

# 状態 B（部品を入れて何もしていない状態）を測る（5 分待機後）
sudo ./measure-memory.sh > state-b.txt

# 軽く動かす
sudo ./warm-up.sh

# 状態 C（軽く動かした後の状態）を測る（5 分待機後）
sudo ./measure-memory.sh > state-c.txt
```

### 2. 本番の VM での測定（状態 A のみ）

本番の VM では `measure-memory.sh` だけを実行してください。

```bash
chmod +x measure-memory.sh
sudo ./measure-memory.sh > prod-state-a.txt
```
