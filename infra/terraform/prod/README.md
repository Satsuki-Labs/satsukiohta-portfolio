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

Terraform の実行には手元の ADC を、`gcloud services enable`（API の有効化）や `gcloud compute`（シリアルコンソールへの接続やシリアル出力の読み取り）の命令には `gcloud auth login` の認証を使います。

```powershell
gcloud auth application-default login
gcloud auth login
```

R2 のアクセスキーと Cloudflare の API トークンは、ファイルに書かずに環境変数で渡します。

- `AWS_ACCESS_KEY_ID`（R2 のアクセスキー ID）
- `AWS_SECRET_ACCESS_KEY`（R2 のシークレットアクセスキー）
- `CLOUDFLARE_API_TOKEN`（Cloudflare の API トークン）

PowerShell での設定例（値を命令に直接書くと履歴に残るため、貼り付けて入れる形にする）：

```powershell
foreach ($n in 'AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','CLOUDFLARE_API_TOKEN') { $s = Read-Host "$n を貼り付け" -AsSecureString; Set-Item "env:$n" ([Net.NetworkCredential]::new('', $s).Password.Trim()) }
```

## 手元の設定ファイル（`backend.hcl` と `terraform.tfvars`）

同じフォルダにある `.example` ファイルをコピーして、手元用の設定ファイルを作ります。どちらも git には入れないでください。

1. `backend.hcl.example` をコピーして `backend.hcl` を作り、`<account_id>` を Cloudflare のアカウント ID に書き換える。
2. `terraform.tfvars.example` をコピーして `terraform.tfvars` を作り、`<...>` を手元の値に書き換える。

`terraform.tfvars` に入れる主な値の作り方：

- **シリアル用のパスワードのハッシュ（`serial_password_hash`）**：長い乱数のパスワードを作ってパスワード管理に保存し、Git Bash で `openssl passwd -6` を実行してハッシュを作ります（パスワードを命令の引数に書かず、聞かれたところに貼り付ける）。
- **Tailscale の鍵（`tailscale_auth_key`）**：先に非公開のリポジトリにある Tailscale の ACL を管理画面に貼っておきます。そのうえで、管理画面で「1回だけ使える・承認済み・タグ `tag:prod`・期限1日」の auth key を作ります。VM を作った後は、使い終わった鍵のまま残して構いません。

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

1. `terraform.tfvars` に `serial_port_enable = true` を足して `plan` と `apply` を実行する。
2. 次の命令で VM につなぎ、`admin_username` のユーザー名とシリアル用のパスワードでログインする。

```powershell
gcloud compute connect-to-serial-port <admin_username>@portfolio-web --zone=us-west1-b --project=<project_id> --ssh-key-file=<SSH の秘密鍵のパス>
```

ユーザー名と鍵を省くと、gcloud が手元の PC のユーザー名と既定の鍵（`~/.ssh/google_compute_engine`）を使います。

3. 使い終わったら `terraform.tfvars` の `serial_port_enable` を `false` に戻して（または行を消して）、再び `plan` と `apply` を実行する。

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
- CPU の割り当て（`google_cloud_quotas_quota_preference.cpus_all_regions`）は、Cloud Quotas API が `QuotaPreference` の削除に対応していないため、`terraform destroy` しても state から外れるだけで割り当ては自動では元に戻りません。割り当てを上げるとき（元に戻すとき）は、Cloud Quotas API が連絡先のメールアドレス（`contactEmail`）を必須とするため、公開リポジトリにメールアドレスを書かないよう、Terraform ではなく Google Cloud の画面から申請します。
