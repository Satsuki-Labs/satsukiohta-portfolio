# 本番環境（prod）の Terraform 手順

手元で本番環境の Terraform を動かすための手順です。値そのもの、ID、IP アドレスなどの秘密情報はこのファイルに書かず、手元のファイルや環境変数から渡します。

## 前提

- state を置く Cloudflare R2 のバケット `tfstate` は、Terraform の外で先に手動で作成してあること。

## 必要なもの

- Terraform 1.10 以上

## 手元の設定ファイル

同じフォルダにある `.example` ファイルをコピーして、手元用の設定ファイルを作ります。どちらも git には入れないでください。

1. `backend.hcl.example` をコピーして `backend.hcl` を作り、`<account_id>` を Cloudflare のアカウント ID に書き換える。
2. `terraform.tfvars.example` をコピーして `terraform.tfvars` を作り、`<...>` を手元の値に書き換える。

## 環境変数

R2 のアクセスキーと Cloudflare の API トークンは、ファイルに書かずに環境変数で渡します。

- `AWS_ACCESS_KEY_ID`（R2 のアクセスキー ID）
- `AWS_SECRET_ACCESS_KEY`（R2 のシークレットアクセスキー）
- `CLOUDFLARE_API_TOKEN`（Cloudflare の API トークン）

PowerShell での設定例（値を命令に直接書くと履歴に残るため、貼り付けて入れる形にする）：

```powershell
foreach ($n in 'AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','CLOUDFLARE_API_TOKEN') { $s = Read-Host "$n を貼り付け" -AsSecureString; Set-Item "env:$n" ([Net.NetworkCredential]::new('', $s).Password.Trim()) }
```

## 実行手順

`infra/terraform/prod/` に移動して、次の順番で実行します。

PowerShell では `-` で始まり `.` を含む引数（`-backend-config=backend.hcl` や `-out=prod.tfplan`）を `.` の前で分割してしまうため、必ず引用符で囲んでください。また、生成される `*.tfplan` は git に入れないでください。

```powershell
terraform init "-backend-config=backend.hcl"
terraform plan "-out=prod.tfplan"
terraform apply "prod.tfplan"
```

## 最初の SSH

VM の公開 IP アドレスは sensitive 設定になっているため、次のコマンドで取り出して SSH 接続します。

```powershell
terraform output -raw prod_public_ip
```

## 家の IP アドレスの 22 番を閉じる手順

Tailscale を入れて、Tailscale から SSH で入れることを確かめた後に、22 番を閉じます。先に閉じると、VM に入る道がなくなります。

1. `terraform.tfvars` の `home_ipv4` を `""` に変更する。
2. 再度 `plan` と `apply` を実行する。

```powershell
terraform plan "-out=prod.tfplan"
terraform apply "prod.tfplan"
```
