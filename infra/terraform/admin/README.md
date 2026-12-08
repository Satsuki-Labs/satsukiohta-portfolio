# 管理用環境（admin）の Terraform 手順

Google Cloud の管理用プロジェクトに、ポートフォリオ（本番と管理用）と別用途プロジェクトの予算 2 つ、およびポートフォリオの月の費用が ¥1,500 に達したときに請求先アカウントを外して自動停止する Cloud Run functions（第2世代）を構築するための Terraform 一式です。

請求先アカウント ID、プロジェクト ID、プロジェクト番号、予算 ID、Slack の Webhook URL、Healthchecks.io の合図 URL などの秘密情報や固有 ID はこのリポジトリに書かず、手元の設定ファイルや Cloud Storage の設定バケットから渡します。

## 前提

- state を置く Cloudflare R2 のバケット `tfstate` が、Terraform の外で作成済みであること。
- 管理用プロジェクトが作成済みで、対象の請求先アカウントに接続済みであること。
- 手元で `gcloud auth application-default login` を済ませていること（サービスアカウントの鍵ファイルは使わない）。
- 関数専用の Slack Webhook URL（本番とは別）と Healthchecks.io の監視 URL を用意していること。

## 必要なもの

- Terraform `1.17.2`（プロバイダーは `hashicorp/google` `8.12.0`、`hashicorp/archive` `2.8.1` に固定しているため、`terraform init -upgrade` は実行しないこと）
- Google Cloud CLI（`gcloud`）

## 手元の設定ファイル

同じフォルダにある `.example` ファイルをコピーして、手元用の設定ファイルを作ります。どちらも git には入れないでください。

1. `backend.hcl.example` をコピーして `backend.hcl` を作り、`<account_id>` を Cloudflare のアカウント ID に書き換える。
2. `terraform.tfvars.example` をコピーして `terraform.tfvars` を作り、`<...>` を手元の値に書き換える。

## 環境変数

R2 のアクセスキーは、ファイルに書かずに環境変数で渡します。

- `AWS_ACCESS_KEY_ID`（R2 のアクセスキー ID）
- `AWS_SECRET_ACCESS_KEY`（R2 のシークレットアクセスキー）

PowerShell での設定例（値を命令に直接書くと履歴に残るため、貼り付けて入れる形にする）：

```powershell
foreach ($n in 'AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY') { $s = Read-Host "$n を貼り付け" -AsSecureString; Set-Item "env:$n" ([Net.NetworkCredential]::new('', $s).Password.Trim()) }
```

## 最初の `plan` の前に API を有効にする

既存の予算の取り込み（`import`）とプロジェクト番号の読み取りは、`plan` の時点で行われます。provider は `user_project_override` で管理用プロジェクトの API を使うため、次の2つを先に有効にしておきます（作ったばかりのプロジェクトでは有効になっていません）。

```powershell
gcloud services enable cloudresourcemanager.googleapis.com billingbudgets.googleapis.com --project="<admin_project_id>"
```

## 実行手順（`init` → `plan` → `apply`）

`infra/terraform/admin/` に移動して、次の順番で実行します。

PowerShell では `-` で始まり `.` を含む引数（`-backend-config=backend.hcl` や `-out=admin.tfplan`）が `.` の前で分割されるため、必ず引用符で囲んでください。また、生成される `*.tfplan` は git に入れないでください。

```powershell
terraform init "-backend-config=backend.hcl"
terraform plan "-out=admin.tfplan"
terraform apply "admin.tfplan"
```

- 既存の予算を取り込む最初の `plan` では、取り込み対象の予算が作り直し（`must be replaced`）にならないことを必ず確認してから `apply` してください。
- API を有効にした直後は、Google 側のサービスエージェントの準備が間に合わず、最初の `apply` だけ関数の作成が権限のエラーで失敗することがあります。そのときは数分おいて、`plan` からやり直してください。

## apply の後に設定ファイル `notify.json` を配置する

Slack の Webhook URL と Healthchecks.io の合図 URL は state に残さないため、Terraform の変数ではなく、`apply` の後に設定バケットへ手動で配置します。

1. 設定バケットの名前を確認します。

   ```powershell
   terraform output -raw config_bucket_name
   ```

2. リポジトリ外の安全な場所に次の形の `notify.json` を作ります（`<...>` は手元の値に置き換える）。

   ```json
   {
     "slack_webhook_url": "<slack_webhook_url>",
     "healthcheck_url": "<healthcheck_url>"
   }
   ```

3. `gcloud storage cp` で設定バケットへアップロードし、手元の一時ファイルは消します。

   ```powershell
   gcloud storage cp "<local_notify_json_path>" "gs://<config_bucket_name>/notify.json"
   ```

## `simulate` を `false` に切り替える時期

1. 最初は `terraform.tfvars` の `simulate = true`（既定）のまま `apply` し、`notify.json` を配置します。
2. 偽の予算通知を Pub/Sub トピックに送り、次の動作を確かめます。
   - 対象外の通知や ¥1,500 未満の通知で請求を外さないこと
   - ¥1,500 以上の通知で「外すはずだった」とログに出て Slack と Healthchecks.io に届くこと
   - 確かめが終わったら、記録バケット（`terraform output -raw state_bucket_name`）の `sent.json` を消すこと（偽の通知の段が残ると、その月の本物の通知が Slack に届かなくなるため）
3. 続けて、何も入れていない使い捨てプロジェクトを請求先アカウントに接続し、`terraform.tfvars` に `test_project_id = "<disposable_project_id>"` と `simulate = false` を設定して `plan` / `apply` し、偽の通知（¥1,500 以上）で実際に請求先が外れることを確かめます。終わったら、2 と同じく記録バケットの `sent.json` を消します。
4. 確かめが終わったら、`test_project_id = ""` に戻し、`simulate = false` のまま `plan` / `apply` して本番運用へ切り替え、使い捨てプロジェクトを削除します。

## 請求が止まった後に復旧する手順

> [!WARNING]
> 公式の注意：請求先アカウントを外すと、対象プロジェクト内のすべてのサービスが停止し、一部の資源は戻せない形で削除されることがあります。また、請求をつなぎ直してもサービスが元どおり動くまで最大 24 時間かかることや、手動で再起動が必要な資源があります。

1. **必ず原因を確かめて対処する**（不正利用であれば先に防御手順を行い、消し忘れた資源があれば削除する）。
2. **月が替わるまで待ってから請求をつなぎ直す**。月の途中でつなぎ直すと、その月の累計費用が ¥1,500 以上のままなので、次の予算通知で関数が再び請求を外します。
3. 請求をつなぎ直す順番は、**管理用プロジェクト → 本番プロジェクト**の順で行います（実際の値は手元で確認して差し替えて実行してください）。

   ```powershell
   gcloud billing projects link "<admin_project_id>" --billing-account="<billing_account_id>"
   gcloud billing projects link "<prod_project_id>" --billing-account="<billing_account_id>"
   ```

4. 請求をつなぎ直した後、停止している本番の VM を手動で起動します。

   ```powershell
   gcloud compute instances start "<vm_instance_name>" --project="<prod_project_id>" --zone="<zone>"
   ```

5. 資源が失われていた場合は、Terraform とバックアップから作り直します。
6. 請求を止める仕組みそのものが戻ったかを確かめます。`infra/terraform/admin/` で `terraform plan` を打って差分がないこと、設定バケットに `notify.json` が残っていることを見ます。
