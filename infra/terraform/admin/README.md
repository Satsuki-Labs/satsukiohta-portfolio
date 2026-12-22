# 管理用環境（admin）の Terraform 手順

Google Cloud の管理用プロジェクトに、予算と、課金を自動停止する Cloud Run functions（第2世代）を構築する Terraform 構成です。本番と管理用の月の費用の合計が ¥1,500 に達すると、本番プロジェクトの請求先アカウントのリンクを解除します。監視を続けるため、管理用プロジェクトは自動停止の対象にしません。

請求先アカウント ID、プロジェクト ID、プロジェクト番号、予算 ID、Slack の Webhook URL、Healthchecks.io の Ping URL などの秘密情報や固有 ID はこのリポジトリに書かず、手元の設定ファイルや Cloud Storage の設定用バケットから渡します。

## 前提

- state を置く Cloudflare R2 のバケット `tfstate` が、Terraform の外で作成済みであること。
- 管理用プロジェクトが作成済みで、対象の請求先アカウントにリンク済みであること。
- 手元で `gcloud auth application-default login` を済ませていること（サービスアカウントの鍵ファイルは使わない）。
- 関数専用の Slack Webhook URL（本番とは別）と Healthchecks.io の Ping URL を用意していること。

## 必要なもの

- Terraform `1.17.2`（プロバイダーは `hashicorp/google` `8.12.0`、`hashicorp/archive` `2.8.1` に固定しているため、`terraform init -upgrade` は実行しないこと）
- Google Cloud CLI（`gcloud`）

## 手元の設定ファイル

同じディレクトリにある `.example` ファイルをコピーして、手元用の設定ファイルを作ります。どちらも git には含めないでください。

1. `backend.hcl.example` をコピーして `backend.hcl` を作り、`<account_id>` を Cloudflare のアカウント ID に書き換える。
2. `terraform.tfvars.example` をコピーして `terraform.tfvars` を作り、`<...>` を手元の値に書き換える。

## 環境変数

R2 のアクセスキーは、ファイルに書かずに環境変数で渡します。

- `AWS_ACCESS_KEY_ID`（R2 のアクセスキー ID）
- `AWS_SECRET_ACCESS_KEY`（R2 のシークレットアクセスキー）

PowerShell での設定例（値をコマンドに直接書くと履歴に残るため、プロンプトに貼り付ける）：

```powershell
foreach ($n in 'AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY') { if (-not [Environment]::GetEnvironmentVariable($n)) { $s = Read-Host "$n を貼り付け" -AsSecureString; Set-Item "env:$n" ([Net.NetworkCredential]::new('', $s).Password.Trim()) }; "$n の長さ: $(([string][Environment]::GetEnvironmentVariable($n)).Length)" }
```

表示される値の長さの見方と再入力の方法は、[`../prod/README.md`](../prod/README.md) の「認証」を参照してください。

## 最初の `plan` の前に API を有効にする

既存の予算の import とプロジェクト番号の読み取りは、`plan` の時点で行われます。provider は `user_project_override` で管理用プロジェクトの API を使うため、次の2つを先に有効にしておきます（作ったばかりのプロジェクトでは有効になっていません）。

```powershell
gcloud services enable cloudresourcemanager.googleapis.com billingbudgets.googleapis.com --project="<admin_project_id>"
```

## 実行手順（`init` → `plan` → `apply`）

`infra/terraform/admin/` に移動して、次の順番で実行します。

PowerShell では `-` で始まり `.` を含む引数が `.` の前で分割されるため、必ず引用符で囲んでください。また、生成される `*.tfplan` は git に含めないでください。

```powershell
terraform init "-backend-config=backend.hcl"
terraform plan "-out=admin.tfplan"
terraform apply "admin.tfplan"
```

- 既存の予算を import する最初の `plan` では、対象の予算が再作成（`must be replaced`）にならないことを必ず確認してから `apply` してください。
- API を有効にした直後は、Google 側のサービスエージェントの準備が間に合わず、最初の `apply` だけ関数の作成が権限のエラーで失敗することがあります。そのときは数分おいて、`plan` からやり直してください。

## apply の後に設定ファイル `notify.json` を配置する

Slack の Webhook URL と Healthchecks.io の Ping URL は state に残さないため、Terraform の変数ではなく、`apply` の後に設定用バケットへ手動で配置します。

1. 設定用バケットの名前を確認します。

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

3. `gcloud storage cp` で設定用バケットへアップロードし、手元の一時ファイルを削除します。

   ```powershell
   gcloud storage cp "<local_notify_json_path>" "gs://<config_bucket_name>/notify.json"
   ```

## 新しく構築するときの動作確認

現在は `simulate = false`、`test_project_id = ""` で運用しています。次の手順は、新しく構築するときに行います。手順 1〜3 の間は、本番プロジェクトの課金の自動停止は働きません。

1. 最初は `terraform.tfvars` の `simulate = true`（既定）のまま `apply` し、`notify.json` を配置します。
2. テスト用の予算通知を Pub/Sub トピックに送り、次の動作を確認します。
   - 対象外の通知や ¥1,500 未満の通知で、請求先アカウントのリンクを解除しないこと
   - ¥1,500 以上の通知で「停止テスト」の文面が Slack に届き、Healthchecks.io に ping が届くこと
3. リソースのないテスト用の一時プロジェクトを請求先アカウントにリンクし、`terraform.tfvars` に `test_project_id = "<disposable_project_id>"` と `simulate = false` を設定して `plan` / `apply` します。`test_project_id` が空でないときは、停止対象がこのプロジェクトだけになり、本番プロジェクトには影響しません。テスト用の通知（¥1,500 以上）でリンクが実際に解除され、「テスト用プロジェクトを止めました」が Slack に届くことを確認します。
4. 確認が終わったら、`test_project_id = ""` に戻し、`simulate = false` のまま `plan` / `apply` して、本番プロジェクトだけを停止対象とする運用に切り替えます。一時プロジェクトは削除します。

手順 2 と 3 の間、関数は状態用バケットの `month-state.json` を読み書きしないため、本番の状態ファイルは変わりません。

## 請求が止まった後に復旧する手順

> [!WARNING]
> Google Cloud の公式ドキュメントの注意：請求先アカウントのリンクを解除すると、対象プロジェクト内のすべてのサービスが停止し、一部のリソースは復元できない形で削除されることがあります。また、再リンクしてもサービスが元どおり動くまで最大 24 時間かかることや、手動で再起動が必要なリソースがあります。

1. **必ず原因を調べて直す**（乗っ取り・不正利用であれば先に防御手順を行い、消し忘れたリソースがあれば削除する）。
2. **同じ月のうちに復旧するなら、当月限りの停止しきい値（`monthly-limit.json`）を設定用バケットに置く**。置かずに再リンクすると、累計が既定の ¥1,500 以上のままのため、次の予算通知で関数が再び本番プロジェクトのリンクを解除します。
   - 月が替わってから復旧するなら、この手順は不要です（月が替わると `monthly-limit.json` は使われず、既定の ¥1,500 に戻ります）。
   - 月は手元の時計から作らず、状態用バケットの `month-state.json` にある `costIntervalStart` の年と月（UTC）から取ります（請求の月の区切りは日本時間とずれるため）。
   - その月の予算通知（テスト用を除く）がまだ届いておらず `month-state.json` がないときは、このコマンドは使えません。
   - `infra/terraform/admin/` で次の PowerShell のコマンドを実行します（変更するのは `$stopAmount` だけで、既定の `1500` より大きい整数を入れます）。最後の `gcloud storage cat` で表示される中身を必ず確認してください。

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

3. **本番プロジェクトを請求先アカウントに再リンクし、停止している本番の VM を手動で起動する**（管理用プロジェクトは自動停止の対象ではないため、再リンクするのは本番だけです。実際の値は手元で確認して差し替えてください）。

   ```powershell
   gcloud billing projects link "<prod_project_id>" --billing-account="<billing_account_id>"
   gcloud compute instances start "<vm_instance_name>" --project="<prod_project_id>" --zone="<zone>"
   ```

   リソースが失われていた場合は、Terraform とバックアップから再構築します。

4. **課金の自動停止が動く状態に戻ったことを確認する**。`infra/terraform/admin/` で `terraform plan` を実行して差分がないこと（未適用の変更があるときは、その差分だけであること）と、設定用バケットに `notify.json` があることを確認します。

   ```powershell
   terraform plan
   gcloud storage ls "gs://$(terraform output -raw config_bucket_name)/notify.json"
   ```

### 管理用プロジェクト（通知システム）の費用が増え続けたとき

- 管理用プロジェクトは自動では止まりません。
- Slack に「prod 停止後も費用が増え続けています」の通知が届いたら、Google Cloud の費用の内訳で管理用プロジェクト側の費用を確認し、必要であれば請求先アカウントの管理画面から管理用プロジェクトのリンクを手動で解除してください。
- 後から管理用プロジェクトを再リンクするときは、次のコマンドを実行したうえで、`infra/terraform/admin/` で `terraform plan` に差分がないこと（未適用の変更があるときは、その差分だけであること）と、設定用バケットに `notify.json` が残っていることを必ず確認してください。

  ```powershell
  gcloud billing projects link "<admin_project_id>" --billing-account="<billing_account_id>"
  ```
