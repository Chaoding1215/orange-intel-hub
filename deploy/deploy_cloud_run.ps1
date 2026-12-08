<#
.SYNOPSIS
  Windows PowerShell deployment helper for Google Cloud Run Service + Jobs + Secret Manager.
  Requires Google Cloud SDK (`gcloud`) authenticated via `gcloud auth login`.

.EXAMPLE
  .\deploy\deploy_cloud_run.ps1 -ProjectId "your-gcp-project-id" -Region "asia-east1" -UploadSecrets
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectId,
    [string]$Region = "europe-west1",
    [string]$TimeZone = "Asia/Shanghai",
    [string]$RepoName = "orange-intel",
    [string]$ImageName = "orange-intel-hub",
    [string]$ServiceName = "orange-intel-hub",
    [string]$DailyJobName = "orange-intel-daily-job",
    [string]$ClusterJobName = "orange-intel-monthly-cluster-job",
    [string]$GDriveRootFolderId = "1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF",
    [string]$GDriveRootFolderName = "orange-intel-hub-data",
    [string]$GeminiModelFast = "gemini-4-hydrogen",
    [string]$GeminiModelDeep = "gemini-4-neon",
    [string]$DashboardAuthUser = "",
    [string]$TokenJsonPath = "$env:USERPROFILE\.gemini\antigravity\plugin_data\gdrive\token.json",
    [string]$EnvFilePath = ".env",
    [switch]$UploadSecrets
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) {
    throw "gcloud CLI not found. Install Google Cloud SDK or run deploy/deploy_cloud_run.sh inside Google Cloud Shell."
}

function Upsert-GcpSecretFromString([string]$SecretName, [string]$Value) {
    if ([string]::IsNullOrWhiteSpace($Value)) { return }
    gcloud secrets describe $SecretName --project=$ProjectId *> $null
    if ($LASTEXITCODE -ne 0) {
        gcloud secrets create $SecretName --project=$ProjectId --replication-policy="automatic" | Out-Null
    }
    $tmp = [System.IO.Path]::GetTempFileName()
    try {
        [System.IO.File]::WriteAllText($tmp, $Value, (New-Object System.Text.UTF8Encoding($false)))
        gcloud secrets versions add $SecretName --project=$ProjectId --data-file=$tmp | Out-Null
        Write-Host "  [secret] synced $SecretName"
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
}

Write-Host "==> Setting project to $ProjectId ($Region)"
gcloud config set project $ProjectId | Out-Null

Write-Host "==> Enabling required GCP APIs..."
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com cloudscheduler.googleapis.com drive.googleapis.com

if ($UploadSecrets) {
    Write-Host "==> Uploading local .env keys and Drive OAuth token.json to Secret Manager..."
    if (Test-Path $EnvFilePath) {
        $envMap = @{}
        foreach ($line in Get-Content $EnvFilePath -Encoding UTF8) {
            if ($line -match '^\s*([A-Za-z0-9_]+)\s*=\s*(.*)\s*$') {
                $envMap[$matches[1]] = $matches[2].Trim()
            }
        }
        Upsert-GcpSecretFromString "GEMINI_API_KEY" $envMap["GEMINI_API_KEY"]
        Upsert-GcpSecretFromString "TAVILY_API_KEY" $envMap["TAVILY_API_KEY"]
        Upsert-GcpSecretFromString "BRAVE_SEARCH_API_KEY" $envMap["BRAVE_SEARCH_API_KEY"]
        if ($envMap["DASHBOARD_AUTH_PASS"]) {
            Upsert-GcpSecretFromString "DASHBOARD_AUTH_PASS" $envMap["DASHBOARD_AUTH_PASS"]
        }
    }
    if (Test-Path $TokenJsonPath) {
        $tokenText = Get-Content $TokenJsonPath -Raw -Encoding UTF8
        Upsert-GcpSecretFromString "GDRIVE_OAUTH_TOKEN_JSON" $tokenText
    } else {
        Write-Warning "Token file not found at $TokenJsonPath; please create GDRIVE_OAUTH_TOKEN_JSON secret manually."
    }
}

$projectNumber = (gcloud projects describe $ProjectId --format="value(projectNumber)").Trim()
$runtimeSa = "$projectNumber-compute@developer.gserviceaccount.com"

gcloud artifacts repositories describe $RepoName --location=$Region *> $null
if ($LASTEXITCODE -ne 0) {
    gcloud artifacts repositories create $RepoName --repository-format=docker --location=$Region --description="Orange Intel Hub"
}

$cleanupPolicyPath = Join-Path $PSScriptRoot "ar_cleanup_policy.json"
if (Test-Path $cleanupPolicyPath) {
    gcloud artifacts repositories set-cleanup-policies $RepoName --location=$Region --policy=$cleanupPolicyPath --no-dry-run | Out-Null
}

gcloud projects add-iam-policy-binding $ProjectId --member="serviceAccount:$runtimeSa" --role="roles/secretmanager.secretAccessor" --condition=None | Out-Null
gcloud projects add-iam-policy-binding $ProjectId --member="serviceAccount:$runtimeSa" --role="roles/run.invoker" --condition=None | Out-Null

$imageUri = "$Region-docker.pkg.dev/$ProjectId/$RepoName/${ImageName}:latest"
Write-Host "==> Building & testing container image via Cloud Build: $imageUri"
gcloud builds submit --config=cloudbuild.yaml --substitutions="_REGION=$Region,_REPO=$RepoName,_IMAGE=$ImageName,_TAG=latest,_DEPLOY=false"

$commonEnv = "STORAGE_BACKEND=gdrive,GDRIVE_TRANSPORT=sdk,GDRIVE_ROOT_FOLDER_NAME=$GDriveRootFolderName,GDRIVE_ROOT_FOLDER_ID=$GDriveRootFolderId,EMBEDDING_PROVIDER=gemini,GEMINI_MODEL_FAST=$GeminiModelFast,GEMINI_MODEL_DEEP=$GeminiModelDeep,AUTO_ARCHIVE_DAYS=7,WATCHLIST_EXPIRE_DAYS=7,ACTIVE_WINDOW_DAYS=30"
$commonSecrets = "GEMINI_API_KEY=GEMINI_API_KEY:latest,TAVILY_API_KEY=TAVILY_API_KEY:latest,BRAVE_SEARCH_API_KEY=BRAVE_SEARCH_API_KEY:latest,GDRIVE_OAUTH_TOKEN_JSON=GDRIVE_OAUTH_TOKEN_JSON:latest"
gcloud secrets describe SERPAPI_API_KEY --project=$ProjectId *> $null
if ($LASTEXITCODE -eq 0) {
    $commonSecrets = "$commonSecrets,SERPAPI_API_KEY=SERPAPI_API_KEY:latest"
}

$serviceEnv = $commonEnv
$serviceSecrets = $commonSecrets
if (-not [string]::IsNullOrWhiteSpace($DashboardAuthUser)) {
    $serviceEnv = "$serviceEnv,DASHBOARD_AUTH_USER=$DashboardAuthUser"
    $serviceSecrets = "$serviceSecrets,DASHBOARD_AUTH_PASS=DASHBOARD_AUTH_PASS:latest"
}

Write-Host "==> Deploying Cloud Run Service: $ServiceName"
gcloud run deploy $ServiceName `
    --image=$imageUri `
    --region=$Region `
    --platform=managed `
    --service-account=$runtimeSa `
    --allow-unauthenticated `
    --memory=2Gi `
    --cpu=1 `
    --timeout=300 `
    --min-instances=0 `
    --max-instances=2 `
    --concurrency=20 `
    --set-env-vars=$serviceEnv `
    --set-secrets=$serviceSecrets

Write-Host "==> Deploying Cloud Run Jobs: $DailyJobName & $ClusterJobName"
gcloud run jobs deploy $DailyJobName `
    --image=$imageUri `
    --region=$Region `
    --service-account=$runtimeSa `
    --memory=2Gi `
    --cpu=2 `
    --task-timeout=30m `
    --max-retries=1 `
    --command="python" `
    --args="-m,backend.cloud_job,--task,daily" `
    --set-env-vars=$commonEnv `
    --set-secrets=$commonSecrets

gcloud run jobs deploy $ClusterJobName `
    --image=$imageUri `
    --region=$Region `
    --service-account=$runtimeSa `
    --memory=2Gi `
    --cpu=2 `
    --task-timeout=20m `
    --max-retries=1 `
    --command="python" `
    --args="-m,backend.cloud_job,--task,monthly-cluster,--months,3" `
    --set-env-vars=$commonEnv `
    --set-secrets=$commonSecrets

$serviceUrl = (gcloud run services describe $ServiceName --region=$Region --format="value(status.url)").Trim()
Write-Host "`nDeployment finished! Dashboard URL: $serviceUrl"
