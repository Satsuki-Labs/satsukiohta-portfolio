# satsukiohta-portfolio

個人サイト（ポートフォリオや自己紹介を掲載するサイト）と、それを動かす Linux サーバーのインフラです。

サーバーレス中心の構成に若干飽きたことと、サーバーレスでは見えにくい裏側の仕組みを自分で作って確かめたいことが、作っている理由です。

開発中です。現在はインフラと API の土台まで実装済みで、サイト本体は未実装です。

## 技術スタック

- クラウド：Google Cloud（Compute Engine、Cloud Run functions）、Cloudflare（DNS、プロキシ、R2、Workers）
- サーバー：Linux（Ubuntu 24.04 LTS）、Nginx
- データベース：PostgreSQL 16
- アプリ：Go、Astro（予定）
- 運用・IaC：Terraform、Tailscale、GitHub Actions、Python（課金の自動停止）

## ディレクトリ構成

```
cmd/api/             # Go の API サーバーのエントリポイント
cmd/daily/           # 外部サービスとログの取り込み、日ごとの集計を行う日次ジョブと結合テスト
cmd/deploy/          # GitHub Pages から新しいバージョンを取得・適用するジョブと結合テスト
cmd/metrics/         # 使用率を 1 分ごとに DB に保存するプログラムと結合テスト
db/                  # PostgreSQL のロール・マイグレーション・権限と制約のテスト
infra/
├── terraform/
│   ├── prod/        # 本番環境（VPC、ファイアウォール、VM、CPU のクォータ、Cloudflare の DNS・mTLS・キャッシュ・Workers）
│   └── admin/       # 予算と、課金の自動停止（Cloud Run functions）
├── billing-guard/   # 課金を自動停止する関数（Python）とテスト
├── release/         # ビルドと GitHub Pages への公開（GitHub Actions から呼ぶ）
├── workers/         # Cloudflare Workers（Slack 中継用）
└── server/
    ├── api/         # API サーバーの systemd ユニットと反映スクリプト
    ├── backup/      # DB のバックアップ（暗号化して Oracle の Object Storage に送る）とリストア
    ├── base/        # VM の初期設定（sshd、zram、journald、メモリ不足時の tailscaled の保護）
    ├── daily/       # 日次ジョブの systemd ユニット、タイマー、適用スクリプト
    ├── deploy/      # デプロイジョブの配置、定期実行、手動ロールバック
    ├── file-watch/  # 重要なファイルの変更の監視（1 分ごとの走査と Slack への通知）
    ├── firewall/    # iptables / ip6tables / ipset
    ├── metrics/     # 使用率の取得の systemd ユニット、タイマー、適用スクリプト
    ├── nginx/       # Nginx（Origin CA の証明書、mTLS、証明書の有効期限の監視）
    ├── postgres/    # PostgreSQL 16（Unix ソケット・peer 認証・メモリ設定）
    ├── rebuild/     # 空の VM を決まった順番で構築するコマンドとバンドル作成スクリプト
    ├── updates/     # セキュリティ更新、再起動、日次ヘルスチェック
    ├── notify/      # Slack への通知と死活監視（Healthchecks.io）
    ├── measure/     # メモリ測定用のスクリプト
    └── lib/         # 設定変更の自動ロールバック
internal/api/        # API のハンドラー・ミドルウェア・結合テスト
internal/job/        # ジョブ共通の DB 接続とスクリプトの実行処理
web/                 # サイトのソース（Astro）
scripts/             # 秘密情報や IP アドレスの混入チェック（pre-commit と CI）
```

手順は `db/` と `infra/` 配下の README にあります。

## セットアップ

clone 後、pre-commit フックを有効にします。

```bash
git config core.hooksPath .githooks
```
