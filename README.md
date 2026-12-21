# satsukiohta-portfolio

個人サイト（ポートフォリオや自己紹介を掲載するサイト）と、それを動かす Linux サーバーのインフラです。

サーバーレス中心の構成に若干飽きたこと、そしてサーバーレスでは見えにくい裏側の仕組みを自分で確かめ、実際に作ってみたいという目的で作っています。

開発中です（2026/12/20 現在）。現在はインフラと API の土台まで実装済みで、サイト本体は未実装です。

## 技術スタック

- クラウド：Google Cloud（Compute Engine、Cloud Run functions）、Cloudflare（DNS、プロキシ、R2）
- サーバー：Linux（Ubuntu 24.04 LTS）、Nginx
- データベース：PostgreSQL 16
- アプリ：Go、Astro（予定）
- 運用・IaC：Terraform、Tailscale、GitHub Actions

## ディレクトリ構成

```
cmd/api/             # Go の API サーバーのエントリポイント
db/                  # PostgreSQL のロール・マイグレーション・権限と制約のテスト
infra/
├── terraform/
│   ├── prod/        # 本番環境（VPC、ファイアウォール、VM、Cloudflare の DNS・mTLS・キャッシュ）
│   └── admin/       # 予算と、請求の自動停止（Cloud Run functions）
├── billing-guard/   # 請求を自動停止する関数（Python）とテスト
├── release/         # ビルドと署名、R2 への配布（GitHub Actions から呼ぶ）
└── server/
    ├── api/         # API サーバーの配置（systemd ユニット・配置スクリプト）
    ├── base/        # VM の初期設定（sshd、zram）
    ├── firewall/    # iptables / ip6tables / ipset
    ├── nginx/       # Nginx（Origin CA の証明書、mTLS、証明書の期限チェック）
    ├── postgres/    # PostgreSQL 16（Unix ソケット・peer 認証・メモリ設定）
    ├── updates/     # セキュリティ更新、再起動、ヘルスチェック
    ├── measure/     # メモリ計測用のスクリプト
    └── lib/         # 設定変更の自動ロールバック
internal/api/        # API のハンドラー・ミドルウェア・結合テスト
scripts/             # 秘密情報や IP アドレスの混入チェック（pre-commit と CI）
```

手順は `terraform/`、`release/`、`server/` 配下の README にあります。

## セットアップ

clone 後、pre-commit フックを有効にします。

```bash
git config core.hooksPath .githooks
```
