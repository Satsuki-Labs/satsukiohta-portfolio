# 本番環境（prod）の Terraform 手順

手元で本番環境の Terraform を動かすための手順です。値そのもの、ID、IP アドレスなどの秘密情報はこのファイルに書かず、手元のファイルや環境変数から渡します。

## 必要なもの

- Terraform 1.17.2（版を上げないこと。理由は `terraform.tf` のコメントを参照）
- gcloud（Google Cloud CLI）

## 前提

- state を置く Cloudflare R2 のバケット `tfstate` は、Terraform の外で先に手動で作成してあること。
- 本番の Google Cloud プロジェクトは、画面から手動で作成し、請求先アカウントにつないであること。
- 本番のプロジェクトで、Cloud Resource Manager の API（`cloudresourcemanager.googleapis.com`）と Compute Engine の API（`compute.googleapis.com`）を先に有効にしてあること（プロジェクトを作り直したときも要る）。`google_project_service` を動かすときに、Cloud Resource Manager の API も使われ、`user_project_override = true` なので本番のプロジェクトでその API が有効であることを求めるため、この API を `google_project_service` 自身で有効にすることはできない。Compute Engine の API は、`plan` の時点でイメージを読むので、Terraform で有効にする前に要る。
  下の命令は、下の「認証」にある `gcloud auth login` の後に実行する。

```powershell
gcloud services enable cloudresourcemanager.googleapis.com compute.googleapis.com --project=<project_id>
```

## 認証

Terraform の実行には手元の ADC を、`gcloud services enable`（API の有効化）や `gcloud compute`（シリアル出力の読み取り）の命令には `gcloud auth login` の認証を使います。

```powershell
gcloud auth application-default login
gcloud auth login
```

R2 のアクセスキーと Cloudflare の API トークンは、ファイルに書かずに環境変数で渡します。

- `AWS_ACCESS_KEY_ID`（R2 のアクセスキー ID）
- `AWS_SECRET_ACCESS_KEY`（R2 のシークレットアクセスキー）
- `CLOUDFLARE_API_TOKEN`（Cloudflare の API トークン。次の 2 つのポリシーが必要）
  - 対象の Zone に対して：「DNS」の Edit、「Zone Settings」の Edit、「SSL and Certificates」の Edit、「Cache Rules」の Edit 権限
  - 対象の Account に対して：「Workers Scripts」の Edit 権限（Worker のデプロイに必要）、「Workers R2 Storage」の Edit 権限（R2 バケットの作成に必要）
    - Account スコープの権限は Zone のポリシーと混在できないため、トークン編集画面の「Add new policy」から別のポリシーとして追加し、対象のアカウントを Include に指定します（2026-12 時点）。
    - 「Workers Scripts」の権限がない場合、初回作成時は `plan` が通るものの、`apply` で `cloudflare_workers_script` の作成が `403 Forbidden`（code 10000、Authentication error）で失敗します。

PowerShell での設定例（値を命令に直接書くと履歴に残るため、貼り付けて入れる形にする）：

```powershell
foreach ($n in 'AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','CLOUDFLARE_API_TOKEN') { if (-not [Environment]::GetEnvironmentVariable($n)) { $s = Read-Host "$n を貼り付け" -AsSecureString; Set-Item "env:$n" ([Net.NetworkCredential]::new('', $s).Password.Trim()) }; "$n の長さ: $(([string][Environment]::GetEnvironmentVariable($n)).Length)" }
```

- すでに入っている変数は聞かれません。同じターミナルで続けて打つなら、値を貼るのは最初の1回だけです。新しい窓では、もう一度聞かれます。
- 実行すると、それぞれの値の長さが出ます。値そのものは出ません。貼り間違いに気づくために見ます（何も入っていなければ `0` と出ます）。
- 入れ直したいとき（貼り間違い、鍵を替えた）は、`Remove-Item env:<変数の名前>` で消してから、同じ行をもう一度打ちます。

## 手元の設定ファイル（`backend.hcl` と `terraform.tfvars`）

同じフォルダにある `.example` ファイルをコピーして、手元用の設定ファイルを作ります。どちらも git には入れないでください。

1. `backend.hcl.example` をコピーして `backend.hcl` を作り、`<account_id>` を Cloudflare のアカウント ID に書き換える。
2. `terraform.tfvars.example` をコピーして `terraform.tfvars` を作り、`<...>` を手元の値に書き換える。

`terraform.tfvars` に入れる主な値の作り方：

- **シリアル用のパスワードのハッシュ（`serial_password_hash`）**：長い乱数のパスワードを作ってパスワード管理に保存し、Git Bash で `openssl passwd -6` を実行してハッシュを作ります（パスワードを命令の引数に書かず、聞かれたところに貼り付ける）。
- **Tailscale の鍵（`tailscale_auth_key`）**：先に Tailscale の管理画面で、`tag:prod` を含む ACL を設定しておきます。そのうえで、管理画面で「1回だけ使える・承認済み・タグ `tag:prod`・期限1日」の auth key を作ります。VM を作った後は、使い終わった鍵のまま残して構いません。

## 実行手順

`infra/terraform/prod/` に移動して、次の順番で実行します。

PowerShell では `-` で始まり `.` を含む引数（`-backend-config=backend.hcl` や `-out=prod.tfplan`）を `.` の前で分割してしまうため、必ず引用符で囲んでください。また、生成される `*.tfplan` は git に入れないでください。

```powershell
terraform init "-backend-config=backend.hcl"
terraform plan "-out=prod.tfplan"
terraform apply "prod.tfplan"
```

## シリアルコンソールを開ける・閉める

普段はシリアルコンソールを閉じておき（既定の `serial_port_enable = false`）、Tailscale で入れない緊急時だけ開けます。

前提：

- 手元から TCP 9600 に出られること。
- 接続に `gcloud auth login` は要らない。
- つなぐ鍵は、`serial_port_enable = true` を apply したときにメタデータの `ssh-keys` に入る鍵（`ssh_public_key_path` で指した公開鍵の相手の秘密鍵）であること。

1. `terraform.tfvars` に `serial_port_enable = true` を足して `plan` と `apply` を実行する。
2. （初めの 1 回と、ホストの鍵が替わって断られたとき）Google が公開している接続先のホストの鍵を取り、各行の頭に `[us-west1-ssh-serialport.googleapis.com]:9600 ` を付けて、専用の `known_hosts` に書く。

   ```powershell
   (Invoke-WebRequest -UseBasicParsing "https://www.gstatic.com/vm_serial_port_public_keys/us-west1/us-west1.pub").Content -split "`n" | Where-Object { $_.Trim() } | ForEach-Object { "[us-west1-ssh-serialport.googleapis.com]:9600 $($_.Trim())" } | Set-Content -Encoding ascii "$env:USERPROFILE\.ssh\known_hosts_gcp_serial"
   ```

3. 次の命令で VM につなぎ、ログインする。

   ```powershell
   ssh -p 9600 -o StrictHostKeyChecking=yes -o "UserKnownHostsFile=$env:USERPROFILE\.ssh\known_hosts_gcp_serial" -o GlobalKnownHostsFile=NUL <project_id>.us-west1-b.portfolio-web.<admin_username>@us-west1-ssh-serialport.googleapis.com
   ```

   - 鍵は `ssh-agent` に入れておく。`ssh-agent` を使わないときは `-i <秘密鍵のパス>` を足す（この形は試していない）。
   - 「Host key verification failed.」で断られたら、手順 2 の命令をもう一度実行してホストの鍵を取り直す。確かめを切る（`StrictHostKeyChecking=no`）ことはしない。
   - つないだ後に Enter を 1 回押すと `portfolio-web login:` が出る。`admin_username` のユーザー名と、シリアル用のパスワードでログインする。
   - 抜け方：`exit` でログアウトし、Enter の後に `~.` を打つ（`exit` だけでは接続は切れない）。
   - Windows では `gcloud compute connect-to-serial-port` は使わない（Windows の gcloud は PuTTY と、パスフレーズなしの `.ppk` の鍵が要るため）。

4. 使い終わったら `terraform.tfvars` の `serial_port_enable` を `false` に戻して（または行を消して）、再び `plan` と `apply` を実行する。

## VM を作り直すとき

1. 新しい Tailscale の auth key を発行し、`terraform.tfvars` の `tailscale_auth_key` を書き換える。
2. `compute.tf` の `deletion_protection` を `false` にして `plan` と `apply` を実行する。
3. VM を作り直す：

```powershell
terraform apply "-replace=google_compute_instance.web"
```

4. `compute.tf` の `deletion_protection` を `true` に戻して `plan` と `apply` を実行する。
5. Tailscale の管理画面で、古い端末を外す。

## 補足

- `satsukiohta.dev` の A レコードは、本番を公開するまで Oracle の VM を指しています。IP アドレスは `terraform.tfvars` の `oracle_vm_ipv4` から渡しています。
- `cloudflare.tf` には、上の A レコードと SSL モード（`cloudflare_zone_setting.ssl`）に加えて、次の 3 つの資源があります。
  - `cloudflare_dns_record.check_aaaa`：公開前の疎通確認用サブドメイン `check.satsukiohta.dev` の AAAA レコード（本番の固定 IPv6 を指す。サイト公開時に削除する）。
  - `cloudflare_authenticated_origin_pulls_settings.zone`：Zone 単位の Authenticated Origin Pulls（mTLS）を有効にする設定（証明書と秘密鍵は state に入れないため、管理画面から手動でアップロードする）。
  - `cloudflare_ruleset.cache`：Cloudflare のキャッシュの決まり（全体で本番の `Cache-Control` に従わせてクエリ文字列を無視し、`/api/health`・`/api/visit`・`/api/rollups/` はキャッシュしない）。
- `r2.tf` には、配布用の R2 バケット `portfolio-dist`（`cloudflare_r2_bucket.dist`）があります。GitHub Actions が署名付きのアーカイブを置き、本番 VM が R2 中継用 Worker（未実装）を通して読み取るためのバケットです。`latest` を上書きするため、バケットロックは付けていません。
- CPU の割り当て（`google_cloud_quotas_quota_preference.cpus_all_regions`）は、Cloud Quotas API が `QuotaPreference` の削除に対応していないため、`terraform destroy` しても state から外れるだけで割り当ては自動では元に戻りません。割り当てを上げるとき（元に戻すとき）は、Cloud Quotas API が連絡先のメールアドレス（`contactEmail`）を必須とするため、公開リポジトリにメールアドレスを書かないよう、Terraform ではなく Google Cloud の画面から申請します。
