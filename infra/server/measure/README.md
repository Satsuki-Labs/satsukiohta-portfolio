# メモリ測定スクリプト

本番の VM（`portfolio-web`、メモリ 1GB）で、読み取りだけでメモリ使用量とメモリ上限の設定値を確認するためのスクリプト群です。IP アドレス、ホスト名、コマンドライン引数は表示しません。

## ファイル一覧

- `measure-memory.sh`：その時点のシステム情報、`/proc/meminfo`、`free -m`、systemd サービス別の `memory.current`（上位 15 件）、プロセス別の PSS（上位 15 件）を表示する。`sudo` が必要。
- `watch-memory.py`：指定した秒数（引数 1 つ。1〜86400。省略時は 600）、1 秒ごとに `/proc/meminfo` と `system.slice` 配下（`system-*.slice` 配下を含む）の `*.service` の `anon`・`oom_kill` を読み、最後に結果を表示する。Python 3.12 の標準ライブラリだけを使い、`root` でなくても動く。ファイルは書かず、外部のコマンドも実行しない。Ctrl+C で止めても、そこまでの結果を表示する。

## 本番の VM で測る手順

すべてのジョブを手動で同時に開始する試験は、本番の VM では行いません。

### 1. ふだんの状態を測る

```bash
sudo bash ~/server/measure/measure-memory.sh
```

### 2. 定期実行のジョブが動く間の最小を測る

```bash
python3 -I ~/server/measure/watch-memory.py 600
```

600 秒の間に、使用率の取得、重要なファイルの監視、デプロイジョブなどが動きます。次の時間帯に測るときは、その時間を含む秒数を指定してください（どれも日本時間）。

- 日次ジョブ：7:00〜10:00
- バックアップ：10:30
- 自動更新：2:00〜3:30

SSH が切れると計測も止まるため、長い時間は分けて測ってください。また、1 秒より短い時間で終わるプロセスのピークは、読み取れないことがあります。

強制終了の回数は、実際より少なく出ることがあります。強制終了でユニットが停止すると、次に読む前にカウンターが消えるためです。正確な記録は、カーネルのログで確認します。

```bash
sudo journalctl -k --since "-1 hour" --no-pager | grep "Killed process"
```

### 3. 上限が効いているか確認する

8 つのユニット（`portfolio-daily@auto` と Nginx を含む）の `MemoryMax`、`MemorySwapMax`、`MemoryHigh` を表示します。

```bash
systemctl show -p Id,LoadState,MemoryMax,MemorySwapMax,MemoryHigh \
  nginx.service \
  portfolio-api.service \
  portfolio-backup.service \
  portfolio-daily@auto.service \
  portfolio-deploy.service \
  portfolio-metrics.service \
  portfolio-file-watch.service \
  portfolio-log-ship.service
```

期待する値は次のとおりです。

| ユニット | `MemoryMax` | `MemorySwapMax` | `MemoryHigh` |
|---|---|---|---|
| `portfolio-api.service` | `67108864`（64M） | `0` | `infinity` |
| `portfolio-file-watch.service` | `67108864`（64M） | `0` | `infinity` |
| `portfolio-log-ship.service` | `67108864`（64M） | `0` | `infinity` |
| `nginx.service` | `100663296`（96M） | `0` | `infinity` |
| `portfolio-backup.service` | `100663296`（96M） | `0` | `infinity` |
| `portfolio-daily@auto.service` | `100663296`（96M） | `0` | `infinity` |
| `portfolio-deploy.service` | `100663296`（96M） | `0` | `infinity` |
| `portfolio-metrics.service` | `100663296`（96M） | `0` | `infinity` |

まだ配置していないユニットは、`LoadState=not-found` と表示され、上限は `infinity` になります。

## 判断の基準

空きの最小（`MemAvailable`）が 300MB 以上なら、構成を変えません。

### 参考（検証用の VM での計測値）

検証用の VM（`MemTotal` が 895MB）での参考値は次のとおりです。本番の VM では測っていません。

- ふだんの状態：474〜508MB
- すべてのジョブと負荷を重ねた状態：395MB
- さらに `apt` によるパッケージの再インストールを重ねた状態：327MB
