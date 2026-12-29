# 本番環境（prod）の Terraform 手順

本番環境の Terraform をローカルで実行する手順です。値そのもの、ID、IP アドレスなどの秘密情報はこのファイルに書かず、手元のファイルや環境変数から渡します。

## 必要なもの

- Terraform 1.17.2（バージョンを上げないこと。理由は `terraform.tf` のコメントを参照）
- gcloud（Google Cloud CLI）

## 認証

Terraform の実行には手元の ADC を、`gcloud services enable`（API の有効化）や `gcloud compute`（シリアル出力の読み取り）には `gcloud auth login` の認証を使います。

```powershell
gcloud auth application-default login
gcloud auth login
```

R2 のアクセスキーと Cloudflare の API トークンは、ファイルに書かずに環境変数で渡します。

- `AWS_ACCESS_KEY_ID`（R2 のアクセスキー ID）
- `AWS_SECRET_ACCESS_KEY`（R2 のシークレットアクセスキー）
- `CLOUDFLARE_API_TOKEN`（Cloudflare の API トークン。次の 2 つのポリシーが必要）
  - 対象の Zone に対して：「DNS」の Edit、「Zone Settings」の Edit、「SSL and Certificates」の Edit、「Cache Rules」の Edit 権限
  - 対象の Account に対して：「Workers Scripts」の Edit 権限（Worker のデプロイに必要）
    - Account スコープの権限は Zone のポリシーと混在できないため、トークン編集画面の「Add new policy」から別のポリシーとして追加し、対象のアカウントを Include に指定します（2026-12 時点）。
    - 「Workers Scripts」の権限がない場合、初回作成時は `plan` が通るものの、`apply` で `cloudflare_workers_script` の作成が `403 Forbidden`（code 10000、Authentication error）で失敗します。

PowerShell での設定例（値をコマンドに直接書くと履歴に残るため、プロンプトに貼り付ける）：

```powershell
foreach ($n in 'AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','CLOUDFLARE_API_TOKEN') { if (-not [Environment]::GetEnvironmentVariable($n)) { $s = Read-Host "$n を貼り付け" -AsSecureString; Set-Item "env:$n" ([Net.NetworkCredential]::new('', $s).Password.Trim()) }; "$n の長さ: $(([string][Environment]::GetEnvironmentVariable($n)).Length)" }
```

- 設定済みの環境変数はスキップします。環境変数は、現在のターミナルでだけ有効です。
- 値は表示せず、貼り間違いを確認できるように長さだけを表示します（未設定なら `0`）。
- 再入力するとき（貼り間違い、キーの変更）は、`Remove-Item env:<変数名>` で削除してから、もう一度実行します。
- `CLOUDFLARE_API_TOKEN` に、state 用の R2 のアクセスキーと一緒に発行された API トークンを貼り付けると、認証は通りますが、Zone のリソースの `plan` がすべて `403`（code 9109 と 10000）で失敗します。長さが同じで見分けられないため、次のコマンドで確認します。対象の Zone の名前が表示されれば、正しいトークンです。エラーが出ずに何も表示されなければ、貼り間違いです。エラーが出た場合は、トークンの期限切れや無効化も確認します。

  ```powershell
  (Invoke-RestMethod https://api.cloudflare.com/client/v4/zones -Headers @{ Authorization = "Bearer $env:CLOUDFLARE_API_TOKEN" }).result.name
  ```

## 前提

- state を置く Cloudflare R2 のバケット `tfstate` は、Terraform の外で先に手動で作成してあること。
- 本番の Google Cloud プロジェクトは、Google Cloud コンソールから手動で作成し、請求先アカウントにリンクしてあること。
- 本番のプロジェクトで、次の 2 つの API を Terraform の実行前に有効にしてあること（プロジェクトを再作成したときも必要）。
  - Cloud Resource Manager API（`cloudresourcemanager.googleapis.com`）：`google_project_service` がこの API を使い、`user_project_override = true` のため本番のプロジェクトで有効になっている必要がある。
  - Compute Engine API（`compute.googleapis.com`）：`plan` の時点でイメージの情報を読み取る。

```powershell
gcloud services enable cloudresourcemanager.googleapis.com compute.googleapis.com --project=<project_id>
```

## 手元の設定ファイル（`backend.hcl` と `terraform.tfvars`）

同じディレクトリにある `.example` ファイルをコピーして、手元用の設定ファイルを作ります。どちらも git には含めないでください。

1. `backend.hcl.example` をコピーして `backend.hcl` を作り、`<account_id>` を Cloudflare のアカウント ID に書き換える。
2. `terraform.tfvars.example` をコピーして `terraform.tfvars` を作り、`<...>` を手元の値に書き換える。

`terraform.tfvars` に入れる主な値の作り方：

- **シリアルコンソール用のパスワードのハッシュ（`serial_password_hash`）**：長いランダムなパスワードを作ってパスワードマネージャーに保存し、Git Bash で `openssl passwd -6` を実行してハッシュを作ります（パスワードはコマンドの引数に書かず、プロンプトに貼り付ける）。
- **Tailscale の認証キー（`tailscale_auth_key`）**：先に Tailscale の管理画面で、`tag:prod` を含む ACL を設定しておきます。そのうえで、管理画面で one-off（Reusable はオフ）、pre-approved（デバイスの承認を使っている tailnet の場合）、タグ `tag:prod`、有効期限 1 日の認証キー（auth key）を作ります。VM の作成後は、使用済みのキーを残しておいて構いません。

## 実行手順

`infra/terraform/prod/` に移動して、次の順番で実行します。

PowerShell では `-` で始まり `.` を含む引数（`-backend-config=backend.hcl` や `-out=prod.tfplan`）が `.` の前で分割されるため、必ず引用符で囲んでください。また、生成される `*.tfplan` は git に含めないでください。

```powershell
terraform init "-backend-config=backend.hcl"
terraform plan "-out=prod.tfplan"
terraform apply "prod.tfplan"
```

## VM から外部への通信を制限する

本番 VPC のすべての VM に、[firewall.tf](firewall.tf) の送信ルールを適用します。外部への新規接続は IPv6 の TCP 80・443、UDP 3478・41641・547 と ICMPv6 だけを許可し、ほかは IPv4・IPv6 ともに拒否します。接続先を追加するときは、事前に IP バージョン、プロトコル、宛先ポートを確認してください。

### 適用前の準備

1. 手元の PowerShell で、本番のルール一覧を取得できることを確認します。SSH 接続を 1 つ開いたままにし、下の復旧手順とシリアルコンソールの接続手順も確認しておきます。

   ```powershell
   $projectId = Read-Host "本番の Google Cloud プロジェクト ID"
   ```

   ```powershell
   gcloud compute firewall-rules list --project=$projectId
   ```

2. VM で、DNS over TLS に対応した外部の公開 DNS サーバーを指定し、UDP 53 と TCP 853 の両方で応答があることを確認します。

   ```bash
   read -r -p '公開 DNS サーバーの IPv6 アドレス: ' dns6
   ```

   ```bash
   dig -6 "@$dns6" example.com AAAA +notcp +ignore +tries=1
   dig -6 "@$dns6" example.com AAAA +tls +tries=1
   ```

3. 下の「適用後の確認」の手順 1 を適用前にも実行し、すべて成功することを確認します（適用後に失敗したとき、ルールが原因かを見分けるため）。
4. 初回の `plan` では、送信ルール 6 件の作成だけで、変更・削除がないことを確認してから `apply` します。

### 適用後の確認

1. 適用直後に、VM で次のコマンドを実行します。[check-ipv6-reach.sh](../../server/base/check-ipv6-reach.sh) がすべて `[OK]` になり、パッケージ一覧の更新とヘルスチェックが成功し、Slack にテスト通知が届くことを確認します。

   ```bash
   ~/server/base/check-ipv6-reach.sh
   sudo apt-get update
   sudo systemctl start portfolio-health.service
   sudo systemctl start portfolio-notify-test.service
   ```

2. 適用前と同じ SSH セッションで 2 つの `dig` コマンドを再実行し、同じ宛先への UDP 53 と TCP 853 がどちらもタイムアウトすることを確認します。
3. `ip -6 addr show scope global` で、外部 IPv6 アドレスの `valid_lft`（残りの有効期間）を何度か表示し、残りが 1800 秒前後まで減ってから、3600 秒前後に戻ることを確認します（適用の直前に更新されていると、最初から 3600 秒に近い値が表示されます）。**1500 秒を下回っても戻らなければ、更新に失敗したと判断し、VM を再起動せずに、すぐに下の復旧手順 1 と 2 を実行します。**
4. 既存の接続には新しいルールが適用されないため、`valid_lft` の更新を確認し、管理者の承認を得てから、VM で `sudo reboot` を実行します。新しく SSH で接続して手順 1 を繰り返し、`tailscale ping <手元の PC の名前>` で、手元の PC との接続が直接接続か中継かを記録します。

### SSH で接続できなくなったときの復旧手順

手元の PowerShell で実行します。新しいターミナルを開いたときは、先に次のコマンドでプロジェクト ID を設定します。認証が切れていれば、`gcloud auth login` を実行します。

```powershell
$projectId = Read-Host "本番の Google Cloud プロジェクト ID"
```

1. IPv6 の拒否ルールを無効にします。

   ```powershell
   gcloud compute firewall-rules update deny-egress-ipv6 --disabled --project=$projectId
   ```

2. `terraform.tfvars` に `egress_deny_enabled = false` を追加します。追加しないと、次の `apply` で拒否ルールが有効に戻ります。
3. 数分待っても SSH で接続できなければ、VM を強制再起動します。

   ```powershell
   gcloud compute instances reset portfolio-web --zone=us-west1-b --project=$projectId
   ```

4. それでも接続できなければ、[シリアルコンソールを開ける・閉める](#シリアルコンソールを開ける閉める) の手順で接続します。

原因を解消したら、`terraform.tfvars` から `egress_deny_enabled` の行を削除します。`plan` で差分を確認してから `apply` し、拒否ルールを有効に戻して、適用後の確認を繰り返します。

## シリアルコンソールを開ける・閉める

普段はシリアルコンソールを閉じておき（既定の `serial_port_enable = false`）、Tailscale で接続できない緊急時だけ開けます。

前提：

- 手元の PC から TCP 9600 への通信ができること。
- 接続には、`ssh_public_key_path` で指定した公開鍵と対になる秘密鍵を使うこと（公開鍵は、`serial_port_enable = true` の `apply` でメタデータの `ssh-keys` に登録される）。
- 接続に `gcloud auth login` は不要。

1. `terraform.tfvars` に `serial_port_enable = true` を追加して `plan` と `apply` を実行する。
2. （初回と、ホスト鍵が変わって接続を拒否されたとき）Google が公開している接続先のホスト鍵を取得し、各行の先頭に `[us-west1-ssh-serialport.googleapis.com]:9600 ` を付けて、専用の `known_hosts` に書く。

   ```powershell
   (Invoke-WebRequest -UseBasicParsing "https://www.gstatic.com/vm_serial_port_public_keys/us-west1/us-west1.pub").Content -split "`n" | Where-Object { $_.Trim() } | ForEach-Object { "[us-west1-ssh-serialport.googleapis.com]:9600 $($_.Trim())" } | Set-Content -Encoding ascii "$env:USERPROFILE\.ssh\known_hosts_gcp_serial"
   ```

3. 次のコマンドで VM に接続し、ログインする。

   ```powershell
   ssh -p 9600 -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$env:USERPROFILE\.ssh\known_hosts_gcp_serial" -o GlobalKnownHostsFile=NUL <project_id>.us-west1-b.portfolio-web.<admin_username>@us-west1-ssh-serialport.googleapis.com
   ```

   - 秘密鍵は `ssh-agent` に登録しておく。`ssh-agent` を使わないときは `-i <秘密鍵のパス>` を追加する（未検証）。
   - 「Host key verification failed.」で拒否されたら、手順 2 のコマンドをもう一度実行してホスト鍵を再取得する。ホスト鍵の検証は無効にしない（`StrictHostKeyChecking=no` を使わない）。
   - 接続後に Enter を 1 回押すと `portfolio-web login:` が表示される。`admin_username` のユーザー名と、シリアルコンソール用のパスワードでログインする。
   - 切断方法：`exit` でログアウトし、Enter の後に `~.` を入力する（`exit` だけでは接続は切れない）。
   - Windows では `gcloud compute connect-to-serial-port` は使わない（Windows の gcloud は PuTTY と、パスフレーズなしの `.ppk` の鍵を必要とするため）。

4. 使い終わったら `terraform.tfvars` の `serial_port_enable` を `false` に戻して（または行を削除して）、再び `plan` と `apply` を実行する。

## VM を再作成するとき

1. 新しい Tailscale の認証キーを発行し、`terraform.tfvars` の `tailscale_auth_key` を書き換える。
2. `compute.tf` の `deletion_protection` を `false` にして `plan` と `apply` を実行する。
3. VM を再作成する：

```powershell
terraform apply "-replace=google_compute_instance.web"
```

4. `compute.tf` の `deletion_protection` を `true` に戻して `plan` と `apply` を実行する。
5. Tailscale の管理画面で、古いデバイスを削除する。

空の VM の構築は [`infra/server/rebuild/README.md`](../../server/rebuild/README.md) のとおりに行います。

## 補足

- `satsukiohta.dev` の A レコードは、本番を公開するまで Oracle の VM を指しています。IP アドレスは `terraform.tfvars` の `oracle_vm_ipv4` から渡しています。
- `cloudflare.tf` には、上の A レコードと SSL モード（`cloudflare_zone_setting.ssl`）に加えて、次の 3 つのリソースがあります。
  - `cloudflare_dns_record.check_aaaa`：公開前の疎通確認用サブドメイン `check.satsukiohta.dev` の AAAA レコード（本番の固定 IPv6 を指す。サイト公開時に削除する）。
  - `cloudflare_authenticated_origin_pulls_settings.zone`：Zone 単位の Authenticated Origin Pulls（mTLS）を有効にする設定（証明書と秘密鍵は state に入れないため、管理画面から手動でアップロードする）。
  - `cloudflare_ruleset.cache`：Cache Rules（全体で本番の `Cache-Control` に従わせてクエリ文字列を無視し、`/api/health`・`/api/visit` はキャッシュしない）。
- CPU のクォータ（`google_cloud_quotas_quota_preference.cpus_all_regions`）と Cloud Logging の書き込みクォータ（`google_cloud_quotas_quota_preference.logging_write_bytes_per_minute`）は、`terraform destroy` や変数の削除で state から外しても値は元に戻りません（Cloud Quotas API が `QuotaPreference` の削除に対応していないため）。クォータを引き上げるとき（元に戻すとき）は、Terraform ではなく Google Cloud コンソールから申請します（Cloud Quotas API では連絡先のメールアドレス `contactEmail` が必須で、公開リポジトリに書かないため）。申請が通ったら、`quota.tf` の `preferred_value` や `terraform.tfvars` の `log_write_bytes_per_minute` を新しい値に合わせ、`plan` に引き下げの差分が出ないことを確認します（合わせないと、次の `apply` で元の値に下がるおそれがあります）。
- `log_shipping_enabled = true` で初めてサービスアカウントを割り当てるときは、VM が一度停止して再起動します。無効（`false`）に戻すときは、`allow_stopping_for_update` も `null` に戻るため、先に Google Cloud コンソールで VM を停止してから `apply` し、完了後に起動します。
