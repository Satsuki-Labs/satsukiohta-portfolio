# 管理用環境（admin）の Terraform 手順

Google Cloud の管理用プロジェクトに、ポートフォリオ（本番と管理用）と別用途プロジェクトの予算 2 つ、およびポートフォリオの月の費用が ¥1,500 に達したときに本番プロジェクトから請求先アカウントを外して自動停止する Cloud Run functions（第2世代）を構築するための Terraform 一式です。管理用プロジェクトは自動で止めません（見張り番として動かし続けるため）。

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
foreach ($n in 'AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY') { if (-not [Environment]::GetEnvironmentVariable($n)) { $s = Read-Host "$n を貼り付け" -AsSecureString; Set-Item "env:$n" ([Net.NetworkCredential]::new('', $s).Password.Trim()) }; "$n の長さ: $(([string][Environment]::GetEnvironmentVariable($n)).Length)" }
```

- すでに入っている変数は聞かれません。同じターミナルで続けて打つなら、値を貼るのは最初の1回だけです。新しい窓では、もう一度聞かれます。
- 実行すると、それぞれの値の長さが出ます。値そのものは出ません。貼り間違いに気づくために見ます（何も入っていなければ `0` と出ます）。
- 入れ直したいとき（貼り間違い、鍵を替えた）は、`Remove-Item env:<変数の名前>` で消してから、同じ行をもう一度打ちます。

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
   - ¥1,500 以上の通知で「停止テスト」の文面が Slack に届き、Healthchecks.io に合図が届くこと
   - `simulate = true` の間は、記録バケットの `month-state.json` を読み書きしません（本番の記録を汚しません）
3. 続けて、何も入れていない使い捨てプロジェクトを請求先アカウントに接続し、`terraform.tfvars` に `test_project_id = "<disposable_project_id>"` と `simulate = false` を設定して `plan` / `apply` します。`test_project_id` が空でないときは止める先が使い捨てプロジェクトだけになり、本番プロジェクトには触れません。偽の通知（¥1,500 以上）で実際に請求先が外れ、「テスト用プロジェクトを止めました」が Slack に届くことを確かめます（この間も `month-state.json` は読み書きしません）。
4. 確かめが終わったら、`test_project_id = ""` に戻し、`simulate = false` のまま `plan` / `apply` して本番プロジェクトだけを止める本番運用へ切り替え、使い捨てプロジェクトを削除します。

## 請求が止まった後に復旧する手順

> [!WARNING]
> 公式の注意：請求先アカウントを外すと、対象プロジェクト内のすべてのサービスが停止し、一部の資源は戻せない形で削除されることがあります。また、請求をつなぎ直してもサービスが元どおり動くまで最大 24 時間かかることや、手動で再起動が必要な資源があります。

1. **必ず原因を調べて直す**（乗っ取り・不正利用であれば先に防御手順を行い、消し忘れた資源があれば削除する）。
2. **同じ月のうちに戻すなら、「その月だけの止める額」（`monthly-limit.json`）を設定バケットに置く**。月の途中でそのままつなぎ直すと、累計が既定の ¥1,500 以上のままのため、次の予算通知で関数が再び本番プロジェクトの請求を外します。
   - 月が替わってから戻すなら、この段は要りません（月が替わると `monthly-limit.json` は使われず、既定の ¥1,500 に戻ります）。
   - 月は手元の時計から作らず、記録バケットの `month-state.json` にある `costIntervalStart` の年と月（UTC）から取ります（請求の月の区切りは日本時間とずれるため）。
   - その月に試しでない知らせが1つも届いておらず `month-state.json` がまだないときは、この命令では置けません。
   - `infra/terraform/admin/` で次の PowerShell 命令を実行します（`$stopAmount` に既定の `1500` より大きい整数を入れるだけで動きます）。置いた後に `gcloud storage cat` で中身を必ず確かめてください。

   ```powershell
   & {
     $ErrorActionPreference = "Stop"
     $stopAmount = 3000 # 既定の 1500 より大きい整数を入れる
     $stateBucket = (terraform output -raw state_bucket_name | Out-String).Trim()
     if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($stateBucket)) { throw "state_bucket_name の取得に失敗しました" }
     $configBucket = (terraform output -raw config_bucket_name | Out-String).Trim()
     if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($configBucket)) { throw "config_bucket_name の取得に失敗しました" }
     $rawState = gcloud storage cat "gs://$stateBucket/month-state.json" | Out-String
     if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($rawState)) { throw "month-state.json の取得に失敗しました" }
     $state = $rawState | ConvertFrom-Json
     if ([string]::IsNullOrWhiteSpace($state.costIntervalStart)) { throw "month-state.json に costIntervalStart がありません" }
     $month = ([DateTimeOffset]$state.costIntervalStart).ToUniversalTime().ToString("yyyy-MM")
     @{ month = $month; stop_amount_jpy = $stopAmount } | ConvertTo-Json -Compress | gcloud storage cp - "gs://$configBucket/monthly-limit.json"
     if ($LASTEXITCODE -ne 0) { throw "monthly-limit.json のアップロードに失敗しました" }
     gcloud storage cat "gs://$configBucket/monthly-limit.json"
     if ($LASTEXITCODE -ne 0) { throw "monthly-limit.json の確認に失敗しました" }
   }
   ```

3. **本番プロジェクトを請求先アカウントにつなぎ直し、停止している本番の VM を手動で起動する**（管理用プロジェクトは自動で止まっていないため、つなぎ直すのは本番だけです。実際の値は手元で確認して差し替えてください）。

   ```powershell
   gcloud billing projects link "<prod_project_id>" --billing-account="<billing_account_id>"
   gcloud compute instances start "<vm_instance_name>" --project="<prod_project_id>" --zone="<zone>"
   ```

   資源が失われていた場合は、Terraform とバックアップから作り直します。

4. **請求を止める仕組みが戻ったかを確かめる**。`infra/terraform/admin/` で `terraform plan` を打って差分がないこと、設定バケットに `notify.json` があることを確かめます。

   ```powershell
   terraform plan
   gcloud storage ls "gs://$(terraform output -raw config_bucket_name)/notify.json"
   ```

### 管理用プロジェクト（通知システム）の費用が増え続けたとき

- 管理用プロジェクトは自動では止まりません。
- Slack に「prod 停止後も費用が増え続けています」の知らせが来たら、Google Cloud の費用の内訳で管理用プロジェクト側の費用を確認し、必要であれば支払いアカウントの管理画面から管理用プロジェクトを手動で切り離してください。
- 手動で切り離した管理用プロジェクトを後からつなぎ直すときは、次の命令でつなぎ直したうえで、`infra/terraform/admin/` で `terraform plan` に差分がないことと、設定バケットに `notify.json` が残っていることを必ず確かめてください。

  ```powershell
  gcloud billing projects link "<admin_project_id>" --billing-account="<billing_account_id>"
  ```
