# 管理用環境（admin）の Terraform 手順

Google Cloud の管理用プロジェクトに、予算と 4 つの Cloud Run functions（第2世代）を構築します（`ops_watch`・`ops_button` が既定の `"off"` のときは 2 つ）。監視を続けるため、管理用プロジェクトは自動停止の対象にしません。

- `billing-guard` は本番と管理用の月の費用の合計が ¥3,000（`billing_stop_amount_jpy`）に達すると、本番プロジェクトの請求先アカウントのリンクを解除します。予算 ¥1,000 の 80%・100%・150%・300% で予算通知を設定し、150% を超えて初めて通知が届いた場合も、停止しきい値未満なら未送信の 100% の通知を Slack に送ります。
- `egress-guard` は Cloud Scheduler から 5 分ごとに呼び出され、Cloud Monitoring で本番 VM の送信量を集計します。直近 24 時間で 5GiB、または 1 か月（毎月 1 日 17:00 JST から）で 100GiB を超えると VM だけを停止します。1 か月の合計には、本番プロジェクトのすべての VM の送信を含めます。ディスクと請求先アカウントのリンクは残ります。計測と停止には時間がかかるため、実際の送信量は上限を超えることがあります。再開後、24 時間の合計は前回の停止より後の送信だけを数えます。1 か月の合計は数え直さず、その月の上限だけを引き上げます（最大 120GiB）。
- `egress-guard` は、設定するとハニーポットの異常も確認し、異常があればハニーポットをインターネットから遮断します。動作は `honeypot_guard` で `off`（何もしない。既定）、`simulate`（遮断せず通知だけ）、`on` から選びます。設定用バケットの `honeypot-guard.json` と、状態用バケットの `honeypot-state.json` を使います。Oracle 側の設定と、遮断した後の再開の手順は、非公開の手順書にあります。
- `ops-watch` は Cloud Scheduler から 5 分ごとに呼び出され、外からヘルスチェック URL を確認します。連続で失敗したときに本番 VM が `RUNNING` なら 1 回だけリセットし（24 時間に 1 回まで）、直らないときだけ Slack に通知します（1 つの障害につき 1 回）。`egress-guard` や `billing-guard` による停止やログの途絶も含めて、監視用リポジトリの GitHub Issue に記録します。また、`ops_button` が有効なときは見覚えのない変更・ログインの通知と返事待ちを管理し、`ops_prod_detect = true` のときは Cloud Logging と GitHub Actions の記録から本番 VM の見覚えのないログイン・ファイル変更・未承認デプロイとログの欠落を検知します。`ops_account_detect` で有効にしたサービスについては、アカウントの権限や重要な設定の変更、検知の欠落、停止用サービスアカウント・カスタムロールの権限の削除も検知します。`ops_auto_stop = true` かつ返事がない場合は本番 VM を自動停止します。`ops_weekly_report = true` のときは、毎週月曜の朝に前の 1 週間の件数と対応が必要な項目を Slack に送ります。動作は `ops_watch` で `off`（リソースを作らない。既定）、`simulate`（リセット・自動停止せずテスト通知とテスト Issue）、`record`（リセット・自動停止・Slack への通知をせず、履歴と Issue に記録する）、`on`（自動リセットと、`ops_auto_stop = true` 時の自動停止を行う）から選びます。設定用バケットの `ops-notify.json` と、状態用バケットの `ops-state.json` を使います。
- `ops-button` は Slack のボタン操作（Interactivity）を受け取る HTTPS 関数です。Slack の署名・タイムスタンプ・許可されたユーザー ID を検証し、本番 VM の停止要求または「自分の操作」の記録を行います。動作は `ops_button` で `off`（リソースを作らない。既定）、`simulate`（検証・記録・テスト返信のみ）、`on`（本番 VM を停止）から選びます。設定用バケットの `ops-button.json` と、状態用バケットの `ops-button-state.json` を使います。

請求先アカウント ID、プロジェクト ID、プロジェクト番号、予算 ID、Slack の Webhook URL・Signing Secret・ユーザー ID、Healthchecks.io の Ping URL、GitHub のトークンなどの秘密情報や固有 ID はこのリポジトリに書かず、手元の設定ファイルや Cloud Storage の設定用バケットから渡します。

## 前提

- state を置く Cloudflare R2 のバケット `tfstate` が、Terraform の外で作成済みであること。
- 管理用プロジェクトが作成済みで、対象の請求先アカウントにリンク済みであること。
- 手元で `gcloud auth application-default login` を済ませていること（サービスアカウントの鍵ファイルは使わない）。
- `billing-guard` と `egress-guard` で共用する Slack Webhook URL、`ops-watch` 用の別の Slack Webhook URL と、関数ごとに別の Healthchecks.io の Ping URL を用意していること。`egress-guard` と `ops-watch` のチェックはどちらも Period 5 分、Grace 30 分にします。
- `ops-watch` を使う場合、監視用リポジトリの Issues の読み書き権限のみを持つ GitHub の fine-grained personal access token（期限 366 日）を用意していること。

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

## apply の後に設定ファイル `egress-notify.json` を配置する

`infra/terraform/admin/` で次の PowerShell コマンドを実行します。`notify.json` と同じ形式で、Slack には同じ Webhook URL、Healthchecks.io には `egress-guard` 専用の Ping URL を入力します。値は履歴やローカルファイルに残しません。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $bucket = terraform output -raw config_bucket_name
  if ($LASTEXITCODE -ne 0 -or !$bucket) { throw "設定用バケット名を取得できません" }
  $config = @{}
  foreach ($key in "slack_webhook_url", "healthcheck_url") {
    $value = Read-Host "egress-guard の $key" -AsSecureString
    $config[$key] = [Net.NetworkCredential]::new("", $value).Password.Trim()
    if ($config[$key] -notmatch '^https://[^/]+/') { throw "$key が不正です" }
  }
  $config | ConvertTo-Json -Compress | gcloud storage cp - "gs://$bucket/egress-notify.json"
  if ($LASTEXITCODE -ne 0) { throw "egress-notify.json を配置できません" }
}
```

## `ops-watch` をデプロイする手順

`ops-watch` は既定で `ops_watch = "off"`（リソースを作らない）になっています。有効にするときは次の順番で進めます。

1. `infra/terraform/admin/` にまだ適用していない変更があるか事前に確認します（未適用の変更がある場合は、次の `apply` で一緒に反映されます）。
2. Healthchecks.io にチェック `ops-watch`（Period 5 分、Grace 30 分）、GitHub に fine-grained personal access token（対象は監視用リポジトリのみ、権限は Issues の読み書きのみ、期限 366 日）、Slack に `ops-watch` 用の Webhook URL を作成します。
3. `terraform.tfvars` に `ops_watch = "simulate"` を足し、`terraform plan` で意図しない変更がないこと（`billing-guard` や既存の `egress-guard` に不要な差分がないこと）を確認してから `terraform apply` を実行します。
4. `infra/terraform/admin/` で次の PowerShell コマンドを実行し、設定用バケットに `ops-notify.json` を配置します。同じコマンドの中で、状態用バケットに `ops-state.json` がなければ `{}` を置きます。値は履歴やローカルファイルに残しません。
   - このコマンドは `ops-notify.json` を `slack_webhook_url`・`healthcheck_url`・`github_token` の 3 項目だけで上書きします。すでに `github_settings_token`、`cloudflare_api_token`、`healthchecks_api_key` を追加している状態で再実行すると、それらの項目が消えます。既存の `ops-notify.json` のトークンだけを追加・更新するときは、「[`ops-notify.json` のトークンを追加・更新するコマンド](#ops-notifyjson-のトークンを追加更新するコマンド)」を使ってください。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $configBucket = (terraform output -raw config_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($configBucket)) { throw "設定用バケット名を取得できません" }
  $stateBucket = (terraform output -raw state_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($stateBucket)) { throw "状態用バケット名を取得できません" }
  $config = @{}
  foreach ($key in "slack_webhook_url", "healthcheck_url") {
    $value = Read-Host "ops-watch の $key" -AsSecureString
    $config[$key] = [Net.NetworkCredential]::new("", $value).Password.Trim()
    if ($config[$key] -notmatch '^https://[^/]+/') { throw "$key が不正です" }
  }
  $token = Read-Host "ops-watch の github_token" -AsSecureString
  $config["github_token"] = [Net.NetworkCredential]::new("", $token).Password.Trim()
  if ([string]::IsNullOrWhiteSpace($config["github_token"])) { throw "github_token が空です" }
  $config | ConvertTo-Json -Compress | gcloud storage cp - "gs://$configBucket/ops-notify.json"
  if ($LASTEXITCODE -ne 0) { throw "ops-notify.json を配置できません" }

  $stateFile = "gs://$stateBucket/ops-state.json"
  # Windows PowerShell 5.1 では、2>&1 と Stop の組み合わせで、ファイルがないだけでも中断するため
  $lsOutput = & { $ErrorActionPreference = "Continue"; gcloud storage ls $stateFile 2>&1 } | Out-String
  if ($LASTEXITCODE -eq 0) {
    "ops-state.json は既に存在するため変更しません"
  } elseif ($lsOutput -match "matched no objects") {
    "{}" | gcloud storage cp - $stateFile
    if ($LASTEXITCODE -ne 0) { throw "ops-state.json を初期化できません" }
    "ops-state.json を {} で作成しました"
  } else {
    throw "ops-state.json の存在確認に失敗しました: $lsOutput"
  }
}
```

5. 次の定期実行（最大 5 分後）の後に、関数のログと Healthchecks.io で、サイトの確認が成功してハートビートが届いていることを確認します。あわせて、状態用バケットのファイル名の一覧に `egress-state.json` と `month-state.json` があることを確認します。どちらかがなければ、先に進まずに原因を調べます。
6. `terraform.tfvars` の `ops_site_url` を存在しないパスに変えて `plan` / `apply` し、10〜15 分後にテスト通知とテスト Issue が届くことを確認します。確認したら `ops_site_url` を元に戻して `plan` / `apply` します。
7. 手順 6 の結果で、必要なデータを読めていることを確認します。読めていなければ `on` にしません。
   - 監査ログと計測値：Issue の本文に「取得できず」がないこと。
   - `egress-guard` と `billing-guard` の状態：関数のログに `ERROR: read_egress_state` と `ERROR: read_month_state` がなく、通知に「テスト設定のためリセットは実行せず」と書かれていること。
8. `terraform.tfvars` を `ops_watch = "on"` にして `plan` / `apply` します。

- **費用**：Cloud Scheduler のジョブが 1 つ増えます。請求先アカウント全体でジョブが 3 つを超えている場合、超過分 1 つにつき月 $0.10（約 ¥16）かかります。
- **戻し方**：`ops_watch = "off"` にして `plan` / `apply` します。急ぐときは、下の「本番の VM で作業する前と後」の手順で Cloud Scheduler のジョブ `ops-watch` を一時停止します。

## `ops-button` をデプロイする手順

`ops-button` は既定で `ops_button = "off"`（リソースを作らない）になっています。`ops-watch` のデプロイが終わった後に、次の順番で進めます。

普段の費用は無料枠内の見込みです。外部に公開する URL なので、リクエスト数が急増すると、`ops-watch` が検知して Slack に通知します。

1. Slack のアカウントで二要素認証（2FA）が有効になっていることを確認します（無効であれば先に有効にします）。
2. 本番 VM の通知に使う Slack アプリの Basic Information 画面で Signing Secret を表示してパスワードマネージャーに保存し、Slack のプロフィールメニューから自分のユーザー ID をコピーします。
3. `terraform.tfvars` に `ops_button = "simulate"` と `ops_button_user_id` を足し、`terraform plan` で `billing-guard` や `egress-guard` に意図しない変更がないことを確認してから `terraform apply` を実行します。`allUsers` への IAM 割り当てが組織のポリシーで拒否された場合は、先に進まずに原因を確認します。適用した後は、手順 4 のファイルを置くまで `ops-watch` のハートビートが止まります。30 分を過ぎると Healthchecks.io から通知が届くので、続けて手順 4 まで進めてください。
4. `infra/terraform/admin/` で次の PowerShell コマンドを実行し、設定用バケットに `ops-button.json` を配置します。同じコマンドの中で、状態用バケットに `ops-button-state.json` がなければ `{}` を作成します。値は履歴やローカルファイルに残しません。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $configBucket = (terraform output -raw config_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($configBucket)) { throw "設定用バケット名を取得できません" }
  $stateBucket = (terraform output -raw state_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($stateBucket)) { throw "状態用バケット名を取得できません" }
  $secretInput = Read-Host "ops-button の signing_secret" -AsSecureString
  $signingSecret = [Net.NetworkCredential]::new("", $secretInput).Password.Trim()
  if ($signingSecret -notmatch '^[A-Za-z0-9]{32,}$') { throw "signing_secret は英数字 32 文字以上である必要があります" }
  @{ signing_secret = $signingSecret } | ConvertTo-Json -Compress | gcloud storage cp - "gs://$configBucket/ops-button.json"
  if ($LASTEXITCODE -ne 0) { throw "ops-button.json を配置できません" }

  $stateFile = "gs://$stateBucket/ops-button-state.json"
  # Windows PowerShell 5.1 では、2>&1 と Stop の組み合わせで、ファイルがないだけでも中断するため
  $lsOutput = & { $ErrorActionPreference = "Continue"; gcloud storage ls $stateFile 2>&1 } | Out-String
  if ($LASTEXITCODE -eq 0) {
    "ops-button-state.json は既に存在するため変更しません"
  } elseif ($lsOutput -match "matched no objects") {
    "{}" | gcloud storage cp - $stateFile
    if ($LASTEXITCODE -ne 0) { throw "ops-button-state.json を初期化できません" }
    "ops-button-state.json を {} で作成しました"
  } else {
    throw "ops-button-state.json の存在確認に失敗しました: $lsOutput"
  }
}
```

5. `infra/terraform/admin/` で次の PowerShell コマンドを実行し、`ops-button` の Request URL を画面に表示せずクリップボードへコピーします。その後、Slack アプリの Interactivity & Shortcuts 画面で Interactivity を有効にし、Request URL 欄に貼り付けて保存します。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $url = (terraform output -raw ops_button_url | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or $url -notmatch '^https://') { throw "ops_button_url を取得できません" }
  Set-Clipboard -Value $url
  "Request URL をクリップボードにコピーしました"
}
```

6. `infra/terraform/admin/` で次の PowerShell コマンドを実行し、緊急停止ボタンのみのメッセージを Slack チャンネルへ投稿します（設定用バケットの `ops-notify.json` から Webhook URL を読み取り、値を画面に表示せず `../../ops-button/pinned-message.json` を UTF-8 で送信します）。投稿されたメッセージを Slack 上でピン留めし、ボタンを押して「テスト」と付いた返信が届くことを確認します。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $configBucket = (terraform output -raw config_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($configBucket)) { throw "設定用バケット名を取得できません" }
  $rawConfig = gcloud storage cat "gs://$configBucket/ops-notify.json" | Out-String
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($rawConfig)) { throw "ops-notify.json を取得できません" }
  $webhookUrl = ($rawConfig | ConvertFrom-Json).slack_webhook_url
  if ($webhookUrl -notmatch '^https://[^/]+/') { throw "slack_webhook_url が不正です" }
  $payloadPath = Resolve-Path "../../ops-button/pinned-message.json"
  $bodyBytes = [System.IO.File]::ReadAllBytes($payloadPath)
  $resp = Invoke-WebRequest -Method Post -Uri $webhookUrl -ContentType "application/json; charset=utf-8" -Body $bodyBytes -MaximumRedirection 0 -TimeoutSec 15 -UseBasicParsing
  if ($resp.StatusCode -ne 200) { throw "投稿に失敗しました: HTTP $($resp.StatusCode)" }
  "ピン留め用のメッセージを投稿しました"
}
```

7. ボタンへの応答時間が 3 秒以内であることを確認します。Cloud Run のリクエストログで、手順 3 の適用後の最初のリクエスト（`ops-watch` の `GET`。コンテナの起動時間を含みます）の `httpRequest.latency` を調べ、ボタンを押したときの関数のログの `elapsed_ms` を足します。合計が、コールドスタートのときの応答時間の目安です。3 秒を超える場合は vCPU の増量を検討します。`ops-watch` のハートビートが継続していることも確認します。
8. `terraform.tfvars` の `ops_test_alert` に、英数字とハイフンの 32 文字以内の値（例：`"test-1"`）を入れて `plan` / `apply` します。次の定期実行（最大約 5 分後）で 1 通目の通知が届いたら「自分の操作」を押し、その次の定期実行で対象の Issue が閉じることを確認します。続けて `ops_test_alert` を別の値に変えて `plan` / `apply` し、今度はボタンを押さずに、1 通目の約 5 分後に 2 通目が届くことと、約 10 分後に、自動停止が有効であれば停止していたことが Issue に記録されることを確認します。終わったら `ops_test_alert = ""` に戻して `plan` / `apply` します。
9. `terraform.tfvars` を `ops_button = "on"` にして `plan` / `apply` します。サイトを止めてよい時間帯に、ピン留めしたボタンから本番 VM を実際に停止し、約 5 分以内に停止確認の投稿が届くことを確認します。その後 Google Cloud コンソールから VM を起動し、サイトが HTTP 200 を返すことを確認します。

- **自動停止（`ops_auto_stop`）**：最初は `false` のままにします。検知処理の実装後に誤検知がないことを確認してから `true` に切り替え、`ops_test_alert` で実際に停止することを 1 回確認します。
- **戻し方**：`ops_auto_stop = false` にしてから `ops_button = "off"` にして `plan` / `apply` します。`ops_button = "off"` にするとカスタムロールも削除され、削除から 7 日を過ぎると最大で約 44 日間は同じ ID で作り直せなくなるため注意してください。ボタンの操作だけを急いで止めるときは、Slack アプリの Interactivity & Shortcuts 画面で Interactivity を無効にします。公開 URL へのリクエストの急増は、これでは止まらないので、`ops_button = "off"` にします。

## `ops-button` の Signing Secret を更新する手順

Signing Secret を再生成して切り替えるときは、次の順番で行います。

1. Slack アプリの Basic Information 画面で Signing Secret を再生成し、新しい値をコピーします。
2. 上の「`ops-button` をデプロイする手順」の手順 4 の PowerShell コマンドを再実行し、`ops-button.json` を新しい Signing Secret で置き換えます（既存の `ops-button-state.json` は変更されません）。
3. 関数は Signing Secret をメモリに 1 時間キャッシュするため、置き換えた後も最大 1 時間は、ボタンが失敗し、古い値の署名が受け付けられます。すぐに反映するには、`ops_button` を `"simulate"` にして `plan` / `apply` し、`"on"` に戻してもう一度 `plan` / `apply` します（環境変数が変わり、新しいリビジョンに切り替わります。`ops_auto_stop` が `true` なら、その間は `false` にします）。

## 本番 VM の見覚えのない操作の検知（`ops_prod_detect`）を有効にする手順

`ops_prod_detect` は既定で `false` になっており、無効の間は Cloud Logging のイベントも GitHub Actions の記録も読みません。有効にしても IAM の権限やリソースは増えません（`ops-watch` の環境変数だけが変わります）。

### 有効にする手順

1. `ops-watch` と `ops-button` のデプロイ、および本番 VM からのログ送信（`portfolio-file-watch`・`portfolio-log-ship`）が完了しており、`ops_log_heartbeat_filter` が設定済みであることを確認します。`ops-watch` の最新のコードは、`ops_prod_detect = false` のまま先に `apply` して反映しておきます（未反映の変更があると、次の `plan` に環境変数以外の差分としてソースコードの zip オブジェクトも表示されます）。これから新しくデプロイするリリース（VM の再構築を含む）は、GitHub Actions に `release-sha256-` で始まる成果物が残っているものにします。成果物がないリリース（保存期間の 90 日を過ぎたものなど）は承認の記録と照合できず、未承認のデプロイとして通知されるため、先に新しいリリースを公開します。
2. 手元の公開鍵のフィンガープリント（`ssh-keygen -lf <公開鍵>`）、PC の Tailscale アドレス（`tailscale ip` の IPv4・IPv6）、承認者の GitHub ユーザー ID（`gh api users/<ユーザー名> --jq .id`）を確認します。
3. `terraform.tfvars.example` の書式を参考に、手元の `terraform.tfvars` に `ops_known_logins`、`ops_deploy_approver_id`、`ops_prod_detect = true` を設定します（`ops_auto_stop` は誤検知がないことを確認するまで `false` のままにします）。`ops_known_logins` は `sensitive` 変数なので `plan` の出力には表示されません。
4. `terraform plan` で変更されるのが `ops-watch` の関数（環境変数）だけであることを確認してから `terraform apply` を実行します（`ops-watch` のコードを先に反映していない場合は、ソースコードの zip オブジェクトの差分も表示されます）。
5. 2 回の定期実行の後、`ops-watch` のハートビートが続いており、エラーや意図しない通知が出ていないことを確認します。初回の実行では過去 24 時間から継続中のセッションだけを読み取り、通知は送りません。

### SSH 鍵や PC を変更するときの順番

誤検知による通知や自動停止を防ぐため、次の順番で入れ替えます。

1. 新しい鍵のフィンガープリント（`ssh-keygen -lf <公開鍵>`）と PC のアドレス（`tailscale ip`）を `terraform.tfvars` の `ops_known_logins` に追加して `plan` / `apply` します。
2. 新しい公開鍵を本番 VM の `authorized_keys` に追加します（権限のファイルの変更なので通知が 1 通届きます。自分の操作であることを確認して「自分の操作」を押します）。
3. 新しい鍵と PC で SSH ログインし、10 分ほど待って通知が届かないことを確認します。
4. 古い公開鍵を本番 VM の `authorized_keys` から削除し（このときも通知が 1 通届くので「自分の操作」を押します）、`ops_known_logins` からも削除して `plan` / `apply` します。

一覧を更新する前に新しい鍵や PC でログインしてしまった場合は、届いた Slack 通知の「自分の操作」を押せば自動停止されません。

### 戻し方

- `terraform.tfvars` で `ops_prod_detect = false` に戻して `plan` / `apply` します。`ops-watch` の外からの監視、ログの途絶の検知、`ops-button` などのほかの機能はそのまま動作を続けます。

## 各サービスのアカウントでの変更の検知（`ops_account_detect`）を有効にする手順

`ops_account_detect` は既定ですべて `false` になっており、無効の間は各サービスの API を呼ばず、IAM 権限も追加されません。有効にできるのは `ops_button` が `"off"` 以外のときだけです。また、サービスごとに個別に有効・無効を切り替えられます（Oracle の設定は非公開リポジトリの Terraform で管理します）。

最初に `ops-watch` と `ops-button` のデプロイが完了していることを確認し、`ops_account_detect` は空（既定）のまま最新の `ops-watch` のコードを先に `plan` / `apply` で反映しておきます（管理用プロジェクトのカスタムロール `opsWatchReadAdminLogs` もこの時点で作成されます。コードを先に反映しておかないと、各サービスを有効にする `plan` にソースコードの zip オブジェクトの差分も表示されます）。

### `ops-notify.json` のトークンを追加・更新するコマンド

既存の `ops-notify.json` から指定した 1 項目だけを追加・更新・削除する PowerShell コマンドです。設定用バケットの現在の内容を変数に読み込み、指定した項目だけを書き換えてアップロードするため、ほかの項目（`slack_webhook_url` や `healthcheck_url`、別のトークン）はそのまま残ります。値は画面、コマンド履歴、ローカルファイルに出力しません。

受け付ける項目名は `github_token`、`github_settings_token`、`cloudflare_api_token`、`healthchecks_api_key` の 4 つだけです。値の入力を空にして Enter を押すと、その項目を削除します（`github_token` は `ops-watch` の動作に必須のため、通常は削除しません）。`infra/terraform/admin/` で実行します。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $configBucket = (terraform output -raw config_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($configBucket)) { throw "設定用バケット名を取得できません" }
  $allowedKeys = @("github_token", "github_settings_token", "cloudflare_api_token", "healthchecks_api_key")
  $key = (Read-Host "更新する項目名（github_token / github_settings_token / cloudflare_api_token / healthchecks_api_key）").Trim()
  if ($allowedKeys -cnotcontains $key) {
    throw "項目名は github_token、github_settings_token、cloudflare_api_token、healthchecks_api_key のいずれかを指定してください"
  }
  $secretInput = Read-Host "$key の値（空で Enter を押すと項目を削除）" -AsSecureString
  $value = [Net.NetworkCredential]::new("", $secretInput).Password.Trim()
  $notifyFile = "gs://$configBucket/ops-notify.json"
  $rawConfig = gcloud storage cat $notifyFile | Out-String
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($rawConfig)) { throw "ops-notify.json を取得できません" }
  $config = $rawConfig | ConvertFrom-Json
  if ($null -eq $config -or -not ($config -is [psobject])) { throw "ops-notify.json の形式が不正です" }
  if ([string]::IsNullOrEmpty($value)) {
    $config.PSObject.Properties.Remove($key)
    $action = "削除しました"
  } else {
    $config | Add-Member -NotePropertyName $key -NotePropertyValue $value -Force
    $action = "更新しました"
  }
  $config | ConvertTo-Json -Compress -Depth 10 | gcloud storage cp - $notifyFile
  if ($LASTEXITCODE -ne 0) { throw "ops-notify.json を更新できません" }
  "ops-notify.json の $key を$action"
}
```

### Google Cloud（`gcp`）

- **作るもの**：なし（既存の `ops-watch` のサービスアカウントを使います。管理用プロジェクトのカスタムロール `opsWatchReadAdminLogs` は `ops_button != "off"` の適用時に作成済みで、`gcp = true` でその割り当てだけが追加されます。本番プロジェクト側のログ読み取り権限は付与済みです）。
- **渡す変数**：手元の `terraform.tfvars` に `ops_known_principals`（通常の実行者として登録する自身のメールアドレス一覧。サービスアカウントは Terraform が自動で追加するため、`gserviceaccount.com` で終わるアドレスは指定しません）と `ops_account_detect = { gcp = true }` を設定します。`ops_known_principals` は `sensitive` 変数なので `plan` の出力には表示されません。
- **確かめ方**：
  1. `terraform plan` で追加されるのが管理用プロジェクトの IAM 割り当て（`google_project_iam_member.ops_watch_read_admin_logs`）1 件、変更されるのが `ops-watch` の関数だけであることを確認してから `terraform apply` を実行します。
  2. 定期実行の後、`ops-watch` のログにエラーがなく、ハートビートが続いていることを確認します（初回は基準時刻を記録するだけで通知しません）。
  3. 管理用プロジェクトに使い捨てのサービスアカウントを 1 つ作成し、`roles/browser` を付与して外してから、そのサービスアカウントを削除します。権限の付与の通知が 1 通だけ届くことを確認します。
- **無効に戻す方法**：`terraform.tfvars` で `ops_account_detect` の `gcp` を `false`（`gcp_billing` が `true` の場合はそちらも `false`）にして `plan` / `apply` します。管理用プロジェクトへの IAM 割り当てだけ外れ、カスタムロール `opsWatchReadAdminLogs` は再作成の制約を避けるため残ります。ほかの監視は継続します。

### Google Cloud の請求先アカウント（`gcp_billing`）

- **作るもの**：なし（`gcp = true` が前提です。`gcp_billing = true` にすると、請求先アカウントに `roles/logging.viewer` の割り当てが追加されます）。
- **渡す変数**：`terraform.tfvars` の `ops_account_detect` に `gcp_billing = true` を追加します（`billing_account_id` は既存の変数を使います）。
- **確かめ方**：
  1. `terraform plan` で追加されるのが請求先アカウントの IAM 割り当て（`google_billing_account_iam_member.ops_watch_read_billing_logs`）1 件、変更されるのが `ops-watch` の関数だけであることを確認してから `terraform apply` を実行します。請求先アカウントに `roles/logging.viewer` を付与できない場合は `gcp_billing = false` に戻します。
  2. 定期実行の後、`ops-watch` のログにエラーがなく、ハートビートが続いていることを確認します（請求先アカウントの権限自体は試験のために変更しません）。
- **無効に戻す方法**：`terraform.tfvars` で `ops_account_detect` の `gcp_billing` を `false` にして `plan` / `apply` します。ほかの監視は継続します。

### GitHub（`github`）

- **作るもの**：設定読み取り用の fine-grained personal access token（期限 366 日）。既存の Issue 用トークンとは別に作成し、対象リポジトリは公開リポジトリと監視対象の非公開リポジトリ、権限は **Administration** の読み取り（Read-only。**Metadata** の読み取りは自動で付きます）だけにします。トークンはパスワードマネージャーに保存し、上の「[`ops-notify.json` のトークンを追加・更新するコマンド](#ops-notifyjson-のトークンを追加更新するコマンド)」で `github_settings_token` に登録します。
- **渡す変数**：手元の `terraform.tfvars` に `ops_private_repos`（監視する非公開リポジトリの `<owner>/<repo>` 一覧）と `ops_account_detect` の `github = true` を設定します（公開リポジトリには既存の `ops_release_repo` を使います）。
- **確かめ方**：
  1. `terraform plan` で変更されるのが `ops-watch` の関数だけであることを確認してから `terraform apply` を実行します。
  2. 初回の実行では設定の基準を記録するだけで通知しません。定期実行の後、ログにエラーがなくハートビートが続いていることを確認します。
  3. 監視対象の非公開リポジトリの 1 つに使い捨てのデプロイキーを追加し、定期実行の後に 1 通目の通知が届いたことを確認してから削除して、2 通目の通知が届くことを確認します（5 分ごとの確認の間に追加と削除をすると、設定が元に戻った状態しか見ないため検知できません。デプロイ承認者や `main` の保護設定は試験のために変更しません）。
- **無効に戻す方法**：`terraform.tfvars` で `ops_account_detect` の `github` を `false` にして `plan` / `apply` します。続けて上のコマンドで `github_settings_token` を空入力で削除し、GitHub 側で作成したトークンを削除します。

### Cloudflare（`cloudflare`）

- **作るもの**：監査ログ読み取り用の API トークン（期限 366 日）。権限は **Audit Logs** の読み取り（トークン作成画面にない場合は **Account Settings** の読み取り）だけにします。パスワードマネージャーに保存します。
- **有効にする前の秘密情報の確認**：Cloudflare の監査ログに秘密情報が残っていないことを、有効にする前に確認します。
  1. 使い捨ての API トークンを 1 つ作成して削除し、使い捨ての Worker に意味のない文字列のシークレットを登録して削除し、`TXT` レコードを 1 つ追加して削除します（試験に使った API トークンの値と Worker のシークレットの値を一時的に控えます）。
  2. 次の PowerShell コマンドを実行し、過去 1 時間の監査ログを読み取って、4 種類ごとの件数と試験に使った値が含まれるか（はい・いいえ）を確認します。記録の中身と入力した値は画面にも履歴にも出力しません。いずれかが「はい」になった場合は、`cloudflare = true` にせず中止します。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $readSecret = {
    param([string]$prompt)
    $s = Read-Host $prompt -AsSecureString
    return [Net.NetworkCredential]::new("", $s).Password.Trim()
  }
  $apiToken = & $readSecret "Cloudflare の監査ログ読み取り用 API トークン"
  $accountId = & $readSecret "Cloudflare のアカウント ID（32 桁の 16 進数）"
  $testTokenValue = & $readSecret "試験に使った API トークンの値"
  $testWorkerSecret = & $readSecret "試験に使った Worker のシークレットの値"
  if ([string]::IsNullOrWhiteSpace($apiToken)) { throw "監査ログ読み取り用 API トークンが空です" }
  if ($accountId -notmatch '^[0-9a-fA-F]{32}$') { throw "アカウント ID は 32 桁の 16 進数で指定してください" }
  if ([string]::IsNullOrWhiteSpace($testTokenValue) -or [string]::IsNullOrWhiteSpace($testWorkerSecret)) {
    throw "試験に使った値を入力してください"
  }

  $hasNeedle = {
    param($obj, [string]$needle)
    if ($null -eq $obj) { return $false }
    if ($obj -is [string]) { return $obj.IndexOf($needle, [StringComparison]::Ordinal) -ge 0 }
    if ($obj -is [System.Collections.IEnumerable]) {
      foreach ($item in $obj) { if (& $hasNeedle $item $needle) { return $true } }
      return $false
    }
    if ($obj -is [psobject]) {
      foreach ($prop in $obj.PSObject.Properties) { if (& $hasNeedle $prop.Value $needle) { return $true } }
    }
    return $false
  }

  $nowUtc = [DateTime]::UtcNow
  $before = [Uri]::EscapeDataString($nowUtc.ToString("yyyy-MM-ddTHH:mm:ssZ"))
  $since = [Uri]::EscapeDataString($nowUtc.AddHours(-1).ToString("yyyy-MM-ddTHH:mm:ssZ"))
  $headers = @{ Authorization = "Bearer $apiToken" }
  $counts = [ordered]@{
    "API トークン" = 0
    "メンバー"     = 0
    "DNS"          = 0
    "Worker"       = 0
  }
  $foundToken = $false
  $foundSecret = $false
  $cursor = ""
  $maxPages = 20

  for ($page = 0; $page -lt $maxPages; $page++) {
    $url = "https://api.cloudflare.com/client/v4/accounts/$accountId/logs/audit?since=$since&before=$before&limit=1000&direction=asc&action_type.not=view"
    if (-not [string]::IsNullOrEmpty($cursor)) {
      $url += "&cursor=$([Uri]::EscapeDataString($cursor))"
    }
    try {
      $resp = Invoke-WebRequest -Method Get -Uri $url -Headers $headers -MaximumRedirection 0 -TimeoutSec 15 -UseBasicParsing
    } catch {
      $status = ""
      if ($_.Exception.Response -and $_.Exception.Response.StatusCode) {
        $status = "（HTTP $([int]$_.Exception.Response.StatusCode)）"
      }
      throw "Cloudflare の監査ログを取得できませんでした$status"
    }
    $content = if ($resp.Content -is [byte[]]) { [System.Text.Encoding]::UTF8.GetString($resp.Content) } else { [string]$resp.Content }
    $data = $content | ConvertFrom-Json
    if (-not $data.success) { throw "Cloudflare API がエラーを返しました" }

    if ($content.IndexOf($testTokenValue, [StringComparison]::Ordinal) -ge 0 -or (& $hasNeedle $data.result $testTokenValue)) {
      $foundToken = $true
    }
    if ($content.IndexOf($testWorkerSecret, [StringComparison]::Ordinal) -ge 0 -or (& $hasNeedle $data.result $testWorkerSecret)) {
      $foundSecret = $true
    }

    if ($null -ne $data.result) {
      foreach ($entry in $data.result) {
        $actionType = if ($entry.action -and $entry.action.type) { ([string]$entry.action.type).ToLowerInvariant() } else { "" }
        $actionResult = if ($entry.action -and $entry.action.result) { ([string]$entry.action.result).ToLowerInvariant() } else { "" }
        $method = if ($entry.raw -and $entry.raw.method) { ([string]$entry.raw.method).ToUpperInvariant() } else { "" }
        $statusCode = if ($entry.raw -and $null -ne $entry.raw.status_code) { [int]$entry.raw.status_code } else { 0 }
        if ($actionType -eq "view" -or $method -eq "GET" -or $actionResult -ne "success" -or $statusCode -ge 400) {
          continue
        }
        $uri = ""
        if ($entry.raw -and $entry.raw.uri) {
          $uri = ([string]$entry.raw.uri).Split("?")[0]
          if ($uri.StartsWith("/client/v4/")) { $uri = $uri.Substring(10) }
          elseif ($uri -eq "/client/v4") { $uri = "" }
        }
        $product = if ($entry.resource -and $entry.resource.product) { ([string]$entry.resource.product).ToLowerInvariant() } else { "" }
        if ($uri -match '^(/user/tokens|/accounts/[^/]+/tokens)(/|$)') { $counts["API トークン"]++ }
        elseif ($uri -match '^/accounts/[^/]+/members(/|$)') { $counts["メンバー"]++ }
        elseif ($uri -match '^/zones/[^/]+/dns_records(/|$)') { $counts["DNS"]++ }
        elseif ($uri -match '^/(accounts|zones)/[^/]+/workers(/|$)') { $counts["Worker"]++ }
        elseif ($product.Contains("tokens")) { $counts["API トークン"]++ }
        elseif ($product.Contains("members")) { $counts["メンバー"]++ }
        elseif ($product.Contains("dns_records")) { $counts["DNS"]++ }
        elseif ($product.Contains("workers")) { $counts["Worker"]++ }
      }
    }

    if ($data.result_info -and -not [string]::IsNullOrWhiteSpace([string]$data.result_info.cursor)) {
      $cursor = [string]$data.result_info.cursor
    } else {
      $cursor = ""
      break
    }
  }
  if (-not [string]::IsNullOrEmpty($cursor)) {
    throw "監査ログが $maxPages ページを超えたため、読み残しがあります"
  }

  foreach ($k in $counts.Keys) {
    "${k}: $($counts[$k]) 件"
  }
  "試験に使った API トークンの値が含まれるか: $(if ($foundToken) { 'はい' } else { 'いいえ' })"
  "試験に使った Worker のシークレットの値が含まれるか: $(if ($foundSecret) { 'はい' } else { 'いいえ' })"
}
```

- **渡す変数**：上の確認でどちらも「いいえ」であることを確認したら、上の「[`ops-notify.json` のトークンを追加・更新するコマンド](#ops-notifyjson-のトークンを追加更新するコマンド)」で `cloudflare_api_token` を登録します。手元の `terraform.tfvars` に `ops_cloudflare_account_id`（32 桁の 16 進数）と `ops_account_detect` の `cloudflare = true` を設定します。
- **確かめ方**：
  1. `terraform plan` で変更されるのが `ops-watch` の関数だけであることを確認してから `terraform apply` を実行します。
  2. 定期実行の後、`ops-watch` のログにエラーがなく、ハートビートが続いていることを確認します。必要に応じて使い捨ての `TXT` レコードを追加・削除し、通知が届くことを確認します。
- **無効に戻す方法**：`terraform.tfvars` で `ops_account_detect` の `cloudflare` を `false` にして `plan` / `apply` します。続けて上のコマンドで `cloudflare_api_token` を空入力で削除し、Cloudflare 側で作成した API トークンを削除します。

### Tailscale（`tailscale`）

- **作るもの**：Tailscale 管理画面の Trust credentials で OpenID Connect の資格情報（workload identity federation）を作成します。発行元（Issuer）は `https://accounts.google.com`、`sub` は `ops-watch` サービスアカウントの一意の ID（`uniqueId`）、スコープは `logs:configuration:read` のみにします。保存するシークレットや期限の更新は不要です。`ops-watch` サービスアカウントの一意の ID は、次のコマンドで調べます。

  ```powershell
  gcloud iam service-accounts describe "ops-watch@<管理用プロジェクトの ID>.iam.gserviceaccount.com" --project="<管理用プロジェクトの ID>" --format="value(uniqueId)"
  ```

- **渡す変数**：作成後に画面に表示されるクライアント ID と Audience を、手元の `terraform.tfvars` の `ops_tailscale_client_id` と `ops_tailscale_audience` に設定し、`ops_account_detect` に `tailscale = true` を追加します。
- **確かめ方**：
  1. `terraform plan` で変更されるのが `ops-watch` の関数だけであることを確認してから `terraform apply` を実行します。
  2. 定期実行の後、`ops-watch` のログにエラーがなく、ハートビートが続いていることを確認します。
  3. Tailscale の ACL のコメントを 1 行変更し、1 通目の通知が届いたことを確認してから元に戻し、2 通目の通知が届くことを確認します。
- **無効に戻す方法**：`terraform.tfvars` で `ops_account_detect` の `tailscale` を `false` にして `plan` / `apply` し、Tailscale 管理画面で作成した資格情報を削除します。

### `ops_known_principals` を変更する手順

通常の実行者として登録するメールアドレスを追加・変更・削除するときは、手元の `terraform.tfvars` の `ops_known_principals` を書き換えて `plan` / `apply` します。`ops_known_principals` の変更自体は `ops-watch` 関数の更新として管理アクティビティ監査ログに記録されます。

使用するアカウントを入れ替える場合は、未登録の実行者として通知されるのを防ぐため、次の順番で行います。

1. 新しいメールアドレスを `terraform.tfvars` の `ops_known_principals` に追加して `plan` / `apply` します。
2. 新しいアカウントで通常の操作を行い、意図しない通知が届かないことを確認します。
3. 古いメールアドレスを `ops_known_principals` から削除して `plan` / `apply` します。

### まとめて無効に戻す方法

- `terraform.tfvars` で `ops_account_detect = {}`（または該当サービスを `false`）にして `plan` / `apply` します。`ops-watch` の外からの監視、ログの途絶や本番 VM の操作の検知、`ops-button` などのほかの機能はそのまま動作を続けます。

## 週 1 回のレポート（`ops_weekly_report`）を有効にする手順

`ops_weekly_report` は既定で `false` になっており、無効の間は `ops-weekly.json` の読み書きやレポートの送信を行いません。有効にできるのは `ops_button` が `"off"` 以外のときだけです。有効にすると、状態用バケットの `ops-weekly.json` への読み書き権限（`roles/storage.objectUser`）が追加されます（`ops_account_detect.gcp` が `false` の場合は、管理用プロジェクトのログ読み取りの割り当ても追加されます）。

### 有効にする手順

1. `ops-watch`、`ops-button`、本番 VM からのログ送信、`ops_prod_detect` と、使用する `ops_account_detect` のデプロイと確認が完了していることを確認します（有効にしていない項目は、レポートに「無効な項目」として載ります）。`ops-watch` の最新のコードは、`ops_weekly_report = false` のまま先に `apply` して反映しておきます（未反映の変更があると、次の `plan` に環境変数と IAM 割り当て以外の差分としてソースコードの zip オブジェクトも表示されます）。
2. Healthchecks.io の、チェックがあるプロジェクトの設定画面で読み取り専用の API キーを作成し、パスワードマネージャーに保存します（作成できない場合は、手順 3 のキー登録を行わずに進みます）。
3. `infra/terraform/admin/` で次の PowerShell コマンドを実行し、状態用バケットに `ops-weekly.json` がなければ `{}` で作成します（すでにある場合は変更しません）。`ops-watch` にはバケットの一覧権限がないため、`ops_weekly_report = true` を適用する前にファイルがないと読み取りが 403 になり、ハートビートが止まります。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $stateBucket = (terraform output -raw state_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($stateBucket)) { throw "状態用バケット名を取得できません" }
  $stateFile = "gs://$stateBucket/ops-weekly.json"
  # Windows PowerShell 5.1 では、2>&1 と Stop の組み合わせで、ファイルがないだけでも中断するため
  $lsOutput = & { $ErrorActionPreference = "Continue"; gcloud storage ls $stateFile 2>&1 } | Out-String
  if ($LASTEXITCODE -eq 0) {
    "ops-weekly.json は既に存在するため変更しません"
  } elseif ($lsOutput -match "matched no objects") {
    "{}" | gcloud storage cp - $stateFile
    if ($LASTEXITCODE -ne 0) { throw "ops-weekly.json を初期化できません" }
    "ops-weekly.json を {} で作成しました"
  } else {
    throw "ops-weekly.json の存在確認に失敗しました: $lsOutput"
  }
}
```

   手順 2 で API キーを作成した場合は、上の「[`ops-notify.json` のトークンを追加・更新するコマンド](#ops-notifyjson-のトークンを追加更新するコマンド)」を実行し、項目名に `healthchecks_api_key` を指定して登録します。関数は設定ファイルをメモリに 1 時間キャッシュするため、反映まで最大 1 時間かかります。
4. 自動では読み取れない期限を確認し、`terraform.tfvars.example` の書式を参考に `terraform.tfvars` の `ops_manual_expiries` に設定します（対象はハニーポットの受け渡し用バケットの書き込み URL、Terraform の Cloudflare の API トークンと R2 のアクセスキー、本番 VM の Cloudflare の API トークン、ドメイン。トークン類は管理画面で確認し期限がなければ書かず、ドメインは自動更新が有効なら書きません）。秘密の値は書きません。
5. `terraform.tfvars` に `ops_weekly_report = true` を追加します（`ops_watch` は変更しません）。`terraform plan` で、追加されるのが `google_storage_bucket_iam_member.ops_watch_weekly_state` 1 件（`ops_account_detect.gcp` が `false` の場合は `google_project_iam_member.ops_watch_read_admin_logs` も 1 件）、変更されるのが `ops-watch` の関数だけであることを確認してから `terraform apply` を実行します。
6. 最初の 14 日分の集計に数時間かかるため、有効化は日曜までに済ませ、次を確認します。
   - 関数のログにエラーがなく、ハートビートが続いていること。
   - 最初の 14 日分を集計している間、実行時間が 130 秒、メモリが 256MB に収まっていること。
   - 次の月曜の 7:30〜9:30 にレポートが 1 通届き（`ops_watch = "simulate"` のときは先頭に【テスト】が付きます）、件数がログの件数と一致すること。

### `ops_manual_expiries` を変更する手順

- 期限を追加・更新・削除するときは、手元の `terraform.tfvars` の `ops_manual_expiries` を書き換えて `plan` / `apply` します。日付を過ぎた項目は更新するまで「期限切れ」としてレポートに載り続けます。
- 登録をすべてやめる場合は、`ops_manual_expiries = []` に戻して `plan` / `apply` します。

### 戻し方

- `terraform.tfvars` で `ops_weekly_report = false` に戻して `plan` / `apply` します。ほかの監視はそのまま動作を続けます。
- `ops-weekly.json` と `healthchecks_api_key` を削除するのは、必ず `ops_weekly_report = false` を `apply` した後にします（先に `ops-weekly.json` を消すと `ops-watch` のハートビートが止まります）。不要であれば状態用バケットの `ops-weekly.json` を削除し、上の「[`ops-notify.json` のトークンを追加・更新するコマンド](#ops-notifyjson-のトークンを追加更新するコマンド)」で `healthchecks_api_key` を空入力で削除してから、Healthchecks.io 側のキーを削除します。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $stateBucket = (terraform output -raw state_bucket_name | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($stateBucket)) { throw "状態用バケット名を取得できません" }
  gcloud storage rm "gs://$stateBucket/ops-weekly.json"
  if ($LASTEXITCODE -ne 0) { throw "ops-weekly.json を削除できません" }
  "ops-weekly.json を削除しました"
}
```

## 記録だけの状態（`ops_watch = "record"`）を使う手順

`ops_watch = "record"` は、Slack への通知を送らずに履歴に記録だけを行うモードです。Issue は題名に `[ops-watch / 記録だけ]` を付けて作成され、本番 VM のリセットと自動停止は行いません（`ops_auto_stop` は `ops_watch = "on"` のときだけ `true` にできます）。週 1 回のレポートとハートビートは `"on"` と同じく動作します。

- `"record"` の間はサイトが止まっても自動リセットせず、Slack にも通知しません。外部の監視サービスなど、別の通知でサイトの停止に気づける状態で使います。

### 記録を開始する手順

1. `ops_weekly_report`、`ops_prod_detect` と、`ops_account_detect` の `gcp`・`github`・`cloudflare`・`tailscale` がすべて有効であることを確認します（1 つでも無効だと、14 日間の記録を数えられません）。
2. `terraform.tfvars` で `ops_watch = "record"` に変更し、`plan` / `apply` します。ここから 2 週間の記録が始まります。
3. 最初の月曜のレポートで、数えられた日が 7 日あることを確認します。欠けた日があれば原因を調べます。
4. 14 日分たまったら、記録された通知の一覧から自分の操作だったものを分け、通知の回数が多すぎないかを確認して、「記録だけ」の Issue を閉じます。
5. 問題がなければ、`terraform.tfvars` で `ops_watch = "on"` に変更して `plan` / `apply` します。

- `ops_watch` の値を変えると、続いている問題の Issue は新しく作り直されます（見覚えのない変更・ログインは作り直しません）。Slack への通知は、`"on"` に変えたときに 1 回届き、`"record"` に変えたときは届きません。変更前の Issue のうち、自動で閉じられずに残ったものは手動で閉じます。

### 戻し方

- `"record"` をやめるときは、`terraform.tfvars` で `ops_watch = "simulate"` に戻して `plan` / `apply` します（`"on"` に切り替えた後に戻す場合は、`ops_auto_stop = false` と `ops_watch = "record"` にします）。

## 本番の VM で作業する前と後（ops-watch の一時停止と再開）

本番のサイトを 5 分以上止める作業の前に、`ops-watch` の定期実行を一時停止します。再開を忘れるとサイトの停止に気づけず自動復旧も働かないため、作業が終わったら必ず再開し、`state` が `ENABLED` になったことを確認してください（一時停止が 30 分を超えると Healthchecks.io から通知が届きます）。

1. 作業前に、管理用プロジェクト ID を入力してジョブを一時停止します。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $adminProjectId = (Read-Host "管理用の Google Cloud プロジェクト ID").Trim()
  if ([string]::IsNullOrWhiteSpace($adminProjectId)) { throw "管理用のプロジェクト ID を入力してください" }
  gcloud scheduler jobs pause ops-watch --location=us-west1 --project=$adminProjectId
  if ($LASTEXITCODE -ne 0) { throw "ops-watch の一時停止に失敗しました" }
  $state = (gcloud scheduler jobs describe ops-watch --location=us-west1 --project=$adminProjectId --format="value(state)" | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or $state -ne "PAUSED") { throw "ops-watch が PAUSED になっていません: $state" }
  "ops-watch の状態: $state"
}
```

2. 作業が終わったら、サイトが HTTP 200 を返すことを確認してからジョブを再開し、`state` が `ENABLED` であることを確認します。

```powershell
& {
  $ErrorActionPreference = "Stop"
  $adminProjectId = (Read-Host "管理用の Google Cloud プロジェクト ID").Trim()
  if ([string]::IsNullOrWhiteSpace($adminProjectId)) { throw "管理用のプロジェクト ID を入力してください" }
  $siteUrl = (Read-Host "ヘルスチェック URL（既定は https://check.satsukiohta.dev/api/health）").Trim()
  if ([string]::IsNullOrWhiteSpace($siteUrl)) { $siteUrl = "https://check.satsukiohta.dev/api/health" }
  if ($siteUrl -notmatch '^https://[^/]+/') { throw "ヘルスチェック URL が不正です" }
  $resp = Invoke-WebRequest -Uri $siteUrl -MaximumRedirection 0 -TimeoutSec 15 -UseBasicParsing
  if ($resp.StatusCode -ne 200) { throw "ヘルスチェックが HTTP 200 ではありません: $($resp.StatusCode)" }
  "ヘルスチェック確認: HTTP $($resp.StatusCode)"
  gcloud scheduler jobs resume ops-watch --location=us-west1 --project=$adminProjectId
  if ($LASTEXITCODE -ne 0) { throw "ops-watch の再開に失敗しました" }
  $state = (gcloud scheduler jobs describe ops-watch --location=us-west1 --project=$adminProjectId --format="value(state)" | Out-String).Trim()
  if ($LASTEXITCODE -ne 0 -or $state -ne "ENABLED") { throw "ops-watch が ENABLED になっていません: $state" }
  "ops-watch の状態: $state"
}
```

## `ops-watch` の GitHub トークンを更新する手順

有効期限が切れる前（期限まで 7 日を切ったときに Slack に通知が届きます）に、次の順番で更新します。期限が切れたトークンは元に戻せないため、新しく作り直してください。`github_settings_token` や `cloudflare_api_token` の有効期限が近づいたときも、同じ手順で対象の項目名を切り替えて更新します。

1. 対象のサービスで新しいトークンを作成します（`github_token` の場合は、対象は監視用リポジトリのみ、権限は Issues の読み書きのみ、期限 366 日）。
2. 上の「[`ops-notify.json` のトークンを追加・更新するコマンド](#ops-notifyjson-のトークンを追加更新するコマンド)」を実行し、更新する項目名（`github_token`・`github_settings_token`・`cloudflare_api_token` のいずれか）と新しいトークンを入力します（ほかの項目と既存の `ops-state.json` は変更されません）。
3. 関数は設定ファイルをメモリに 1 時間キャッシュするため、**更新してから 1 時間以上たってから**、古いトークンを削除します。

## 新しく構築するときの動作確認

### billing-guard

`billing-guard` は現在 `simulate = false`、`test_project_id = ""` で運用しています。次の手順は、新しく構築するときに行います。手順 1〜3 の間は、本番プロジェクトの課金の自動停止は働きません。

1. 最初は `terraform.tfvars` の `simulate = true`（既定）のまま `apply` し、`notify.json` を配置します。
2. テスト用の予算通知を Pub/Sub トピックに送り、次の動作を確認します。
   - 対象外の通知や ¥3,000 未満の通知で、請求先アカウントのリンクを解除しないこと
   - ¥3,000 以上の通知で「停止テスト」の文面が Slack に届き、Healthchecks.io に ping が届くこと
3. リソースのないテスト用の一時プロジェクトを請求先アカウントにリンクし、`terraform.tfvars` に `test_project_id = "<disposable_project_id>"` と `simulate = false` を設定して `plan` / `apply` します。`test_project_id` が空でないときは、停止対象がこのプロジェクトだけになり、本番プロジェクトには影響しません。テスト用の通知（¥3,000 以上）でリンクが実際に解除され、「テスト用プロジェクトを止めました」が Slack に届くことを確認します。
4. 確認が終わったら、`test_project_id = ""` に戻し、`simulate = false` のまま `plan` / `apply` して、本番プロジェクトだけを停止対象とする運用に切り替えます。一時プロジェクトは削除します。

手順 2 と 3 の間、関数は状態用バケットの `month-state.json` を読み書きしないため、本番の状態ファイルは変わりません。

### egress-guard

`egress_simulate` は `simulate` と独立しています。`test_project_id` の設定にかかわらず、送信量の監視対象は常に本番の VM です。

1. `egress_simulate = true`（既定）で `apply` し、`egress-notify.json` を配置します。関数のログで直近 24 時間の送信量（`bytes`）、1 か月の送信量（`monthBytes`）、集計開始時刻（`countFrom`）を、Healthchecks.io でハートビートを確認します。
2. `egress_stop_bytes` を実測値より小さい正の整数に変更して `plan` / `apply` します。Slack にテスト通知が届き、VM が稼働したままであることを確認します。テスト通知は 6 時間に 1 回までです。
3. **ここからは実際に本番の VM が停止します。事前に承認を得てください。** 先に、状態ファイルに `pendingStop` がないことを、[再開する手順](#送信量で-vm-が止まった後に再開する手順) の 2 と 3 の表示コマンドで確認します（ファイルがなければ問題ありません）。残っていると、手動で停止しても「送信量が上限を超えたため」と通知されるので、同じ手順 3 の `countFrom` を書くコマンドで状態ファイルを書き直し、手順 5 で定期実行を再開します。確認できたら、`egress_simulate = false` に変更して `plan` / `apply` します。停止と Slack の通知を確認し、下の手順で再開します。再開直後には停止せず、再び上限を超えると停止することを確認します。
4. `egress_stop_bytes` の指定を外して既定の 5GiB に戻し、`plan` / `apply` します。再度 VM を手動で起動し、`terraform plan` で差分がないことを確認します。

## 送信量で VM が止まった後に再開する手順

Slack に「送信量が上限を超えたため、prod の VM を止めました」の通知が届いたときの手順です。コマンドは手元の PowerShell で、上から順に実行します。認証が切れていれば、先に `gcloud auth login` を実行します。

1. **必ず原因を調べて直す**。Cloudflare の管理画面で、同じ期間（24 時間か 1 か月）にキャッシュを使わずに返した通信量を見て、通知にある送信量と比べます。訪問者のアクセスはすべて Cloudflare を通るので、VM の送信量だけが大きければ、VM が自分で送信しています。

   | 原因 | 見分け方 | 再開する前にすること |
   |---|---|---|
   | 普通のアクセスの集中 | 両方が増え、アクセス元や URL に偏りがない | キャッシュされていないページがあれば直す |
   | 大量のリクエストによる攻撃 | 両方が増え、アクセス元、国、URL のどれかに偏りがある | Cloudflare の WAF のカスタムルールでブロックする |
   | VM の乗っ取り | VM の送信量だけが大きい | **再開しない**。VM を止めたまま、侵入への対応を先に行う |
   | 設定やプログラムの誤り | VM の送信量だけが大きく、直前にデプロイや設定の変更をしている | 乗っ取りでないことを確かめてから直す |

   見分けられないときは、乗っ取りとして扱います。

2. プロジェクト ID を設定します。

   ```powershell
   $prodProjectId = Read-Host "本番の Google Cloud プロジェクト ID"
   ```

   ```powershell
   $adminProjectId = Read-Host "管理用の Google Cloud プロジェクト ID"
   ```

3. 状態ファイルの `countFrom` と `monthLimit` を確認します。`countFrom` は UTC、Slack の通知の日時は日本時間なので、通知の日時から 9 時間引いた時刻と比べます。

   ```powershell
   & {
     $ErrorActionPreference = "Stop"
     if (!$adminProjectId) { throw "手順 2 で管理用のプロジェクト ID を設定してください" }
     $stateFile = "gs://$adminProjectId-billing-guard-state/egress-state.json"
     $raw = gcloud storage cat $stateFile | Out-String
     if ($LASTEXITCODE -ne 0) { throw "egress-state.json を読み取れません" }
     $raw
     $state = $raw | ConvertFrom-Json
     if ($state.monthLimit) {
       $gib = [math]::Floor(($state.monthLimit.bytes * 10) / 1073741824) / 10
       "monthLimit: $($state.monthLimit.month) / $($state.monthLimit.bytes) bytes（$($gib)GiB）"
     } else {
       "monthLimit: なし（既定の 100GiB）"
     }
   }
   ```

   1 か月の上限で停止し、合計が 120GiB を超えている場合は、そのまま再開すると 5 分以内にもう一度停止します（`billing-guard` のしきい値 ¥3,000 まで約 20GiB しか残らないため）。それでも再開すると決めたときは、次のコマンドで定期実行を一時停止し、ほかの項目を残したまま `monthLimit` を書き換えます。

   ```powershell
   & {
     $ErrorActionPreference = "Stop"
     if (!$adminProjectId) { throw "手順 2 で管理用のプロジェクト ID を設定してください" }
     $inputGib = (Read-Host "新しい 1 か月の上限（GiB、120 より大きい整数）").Trim()
     [long]$limitGib = 0
     if (-not [long]::TryParse($inputGib, [ref]$limitGib) -or $limitGib -le 120) {
       throw "120 より大きい整数を入力してください"
     }
     $limitBytes = $limitGib * 1073741824L
     $nowUtc = [DateTime]::UtcNow
     $periodStart = [DateTime]::new($nowUtc.Year, $nowUtc.Month, 1, 8, 0, 0, [DateTimeKind]::Utc)
     if ($nowUtc -lt $periodStart) { $periodStart = $periodStart.AddMonths(-1) }
     $month = $periodStart.ToString("yyyy-MM")
     $stateFile = "gs://$adminProjectId-billing-guard-state/egress-state.json"
     gcloud scheduler jobs pause egress-guard --location=us-west1 --project=$adminProjectId
     if ($LASTEXITCODE -ne 0) { throw "定期実行を一時停止できません" }
     # Windows PowerShell 5.1 では、2>&1 と Stop の組み合わせで、ファイルがないだけでも中断するため
     $lsOutput = & { $ErrorActionPreference = "Continue"; gcloud storage ls $stateFile 2>&1 } | Out-String
     if ($LASTEXITCODE -eq 0) {
       $raw = gcloud storage cat $stateFile | Out-String
       if ($LASTEXITCODE -ne 0) { throw "egress-state.json を読み取れません" }
       $state = $raw | ConvertFrom-Json
     } elseif ($lsOutput -match "matched no objects") {
       $state = [pscustomobject]@{}
     } else {
       throw "egress-state.json の存在確認に失敗しました: $lsOutput"
     }
     $newMonthLimit = [pscustomobject]@{ month = $month; bytes = $limitBytes }
     $state | Add-Member -NotePropertyName monthLimit -NotePropertyValue $newMonthLimit -Force
     $state | ConvertTo-Json -Compress -Depth 10 | gcloud storage cp - $stateFile
     if ($LASTEXITCODE -ne 0) { throw "egress-state.json を書き込めません" }
     gcloud storage cat $stateFile
   }
   ```

   `countFrom` がない、または停止した時刻より古いときは、再開しても停止前の送信量を数えて再び停止します。次のコマンドで、関数の定期実行を一時停止し、`countFrom` に現在の時刻を書いて、停止の途中の記録（`pendingStop`）を消します。ほかの項目は残します。

   ```powershell
   & {
     $ErrorActionPreference = "Stop"
     if (!$adminProjectId) { throw "手順 2 で管理用のプロジェクト ID を設定してください" }
     $stateFile = "gs://$adminProjectId-billing-guard-state/egress-state.json"
     gcloud scheduler jobs pause egress-guard --location=us-west1 --project=$adminProjectId
     if ($LASTEXITCODE -ne 0) { throw "定期実行を一時停止できません" }
     # Windows PowerShell 5.1 では、2>&1 と Stop の組み合わせで、ファイルがないだけでも中断するため
     $lsOutput = & { $ErrorActionPreference = "Continue"; gcloud storage ls $stateFile 2>&1 } | Out-String
     if ($LASTEXITCODE -eq 0) {
       $raw = gcloud storage cat $stateFile | Out-String
       if ($LASTEXITCODE -ne 0) { throw "egress-state.json を読み取れません" }
       $state = $raw | ConvertFrom-Json
     } elseif ($lsOutput -match "matched no objects") {
       $state = [pscustomobject]@{}
     } else {
       throw "egress-state.json の存在確認に失敗しました: $lsOutput"
     }
     $now = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
     $state | Add-Member -NotePropertyName countFrom -NotePropertyValue $now -Force
     $state.PSObject.Properties.Remove("pendingStop")
     $state | ConvertTo-Json -Compress -Depth 10 | gcloud storage cp - $stateFile
     if ($LASTEXITCODE -ne 0) { throw "egress-state.json を書き込めません" }
     gcloud storage cat $stateFile
   }
   ```

4. VM を起動します。

   ```powershell
   gcloud compute instances start portfolio-web --zone=us-west1-b --project=$prodProjectId
   ```

5. 手順 3 で定期実行を一時停止したときは、再開します。

   ```powershell
   gcloud scheduler jobs resume egress-guard --location=us-west1 --project=$adminProjectId
   ```

6. 10 分ほど待ち、サイトが表示されること、VM が稼働したままであること、Healthchecks.io にハートビートが届いていることを確認します。

## 請求が止まった後に復旧する手順

> [!WARNING]
> Google Cloud の公式ドキュメントの注意：請求先アカウントのリンクを解除すると、対象プロジェクト内のすべてのサービスが停止し、一部のリソースは復元できない形で削除されることがあります。また、再リンクしてもサービスが元どおり動くまで最大 24 時間かかることや、手動で再起動が必要なリソースがあります。

1. **必ず原因を調べて直す**（乗っ取り・不正利用であれば先に防御手順を行い、消し忘れたリソースがあれば削除する）。
2. **同じ月のうちに復旧するなら、当月限りの停止しきい値（`monthly-limit.json`）を設定用バケットに置く**。置かずに再リンクすると、累計が既定の ¥3,000 以上のままのため、次の予算通知で関数が再び本番プロジェクトのリンクを解除します。
   - 月が替わってから復旧するなら、この手順は不要です（月が替わると `monthly-limit.json` は使われず、既定の ¥3,000 に戻ります）。
   - 月は手元の時計から作らず、状態用バケットの `month-state.json` にある `costIntervalStart` の年と月（UTC）から取ります（請求の月の区切りは日本時間とずれるため）。
   - その月の予算通知（テスト用を除く）がまだ届いておらず `month-state.json` がないときは、このコマンドは使えません。
   - `infra/terraform/admin/` で次の PowerShell のコマンドを実行します（変更するのは `$stopAmount` だけで、既定の `3000` より大きい整数を入れます）。最後の `gcloud storage cat` で表示される中身を必ず確認してください。

   ```powershell
   & {
     $ErrorActionPreference = "Stop"
     $stopAmount = 5000 # 既定の 3000 より大きい整数を入れる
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
