# 台灣通：一鍵部署到雲端（Cloud Run 後端＋Firebase Hosting 前端）
#
# 用法（建議直接點兩下專案根目錄的 deploy_cloud.bat）：
#   deploy_cloud.bat            檢查 → 跑測試 → 確認 → 部署後端與前端 → 驗證版本
#   deploy_cloud.bat -Check     只做檢查（登入狀態、設定、測試），不部署
#   deploy_cloud.bat -SkipTests 不跑測試
#   deploy_cloud.bat -BackendOnly / -FrontendOnly
#   deploy_cloud.bat -SyncEnv   把 .env 裡的金鑰同步到雲端（換金鑰時用；只列出有變動的名稱，不顯示值）
#   deploy_cloud.bat -Setup     第一次安裝到「自己的」GCP 專案（啟用 API、建 Firestore、權限、首次部署）
#
# 不綁死任何專案：專案 ID 讀 .firebaserc，Cloud Run 服務名稱與區域讀 firebase.json 的 /api/** 轉址。
# 一般部署沿用 Cloud Run 上現有的環境變數（金鑰）；只有 -SyncEnv / -Setup 會讀 .env，且從不顯示金鑰的值。
param(
    [switch]$Check,
    [switch]$SkipTests,
    [switch]$BackendOnly,
    [switch]$FrontendOnly,
    [switch]$SyncEnv,
    [switch]$Setup
)

# Continue: in Windows PowerShell 5.1, native stderr (gcloud progress) would otherwise abort the script;
# every step checks $LASTEXITCODE / its result explicitly instead.
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# .env keys that the cloud copy needs (home-only settings such as PORT or limits are not copied)
$CloudEnvKeys = @(
    "TDX_CLIENT_ID", "TDX_CLIENT_SECRET", "GOOGLE_PLACES_API_KEY", "GEMINI_API_KEY", "GEMINI_MODEL",
    "GEMINI_FALLBACK_MODEL", "APP_ACCESS_PIN", "GUEST_ACCESS_PINS", "EXA_API_KEY", "TAVILY_API_KEY",
    "EXTERNAL_USAGE_TOKEN", "FOOD_APP_TOKEN", "AUTH_SESSION_SECRET", "GOOGLE_OAUTH_CLIENT_ID", "ALLOWED_LOGIN_EMAILS",
    "CORS_ALLOWED_ORIGINS", "ALLOW_TAILSCALE_CORS", "TAILSCALE_CORS_SUFFIX", "HOME_PUBLIC_URL", "FREE_TRIAL_ENDS"
)
# Fixed values for the cloud copy on first install
$CloudFixed = [ordered]@{ "USE_FIRESTORE" = "true"; "REQUIRE_PIN_FOR_PAID_API" = "true" }

function Write-Step($text) { Write-Host ""; Write-Host "== $text ==" -ForegroundColor Cyan }
function Stop-Deploy($text) { Write-Host ""; Write-Host "停止：$text" -ForegroundColor Red; exit 1 }
function Confirm-Step($question) {
    Write-Host ""
    $answer = Read-Host "$question 輸入 Y 繼續"
    return ($answer -in @("Y", "y"))
}

function Read-DotEnv {
    $values = [ordered]@{}
    if (-not (Test-Path ".env")) { return $values }
    foreach ($line in Get-Content ".env" -Encoding UTF8) {
        if ($line -match '^\s*#' -or $line -notmatch '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') { continue }
        $value = $Matches[2].Trim()
        if ($value.Length -ge 2 -and (($value[0] -eq '"' -and $value[-1] -eq '"') -or ($value[0] -eq "'" -and $value[-1] -eq "'"))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        $values[$Matches[1]] = $value
    }
    return $values
}

function Set-DotEnvValue($key, $value) {
    # Update KEY=... in place, or append it; the rest of .env is left untouched
    $lines = @()
    if (Test-Path ".env") { $lines = @(Get-Content ".env" -Encoding UTF8) }
    $found = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match "^\s*$key\s*=") { $lines[$i] = "$key=$value"; $found = $true }
    }
    if (-not $found) { $lines += "$key=$value" }
    [IO.File]::WriteAllLines((Join-Path $root ".env"), [string[]]$lines, (New-Object Text.UTF8Encoding $false))
}

function Write-EnvVarsFile($vars) {
    # gcloud --env-vars-file (YAML). JSON strings are valid YAML double-quoted scalars, so values
    # never pass through cmd.exe command-line parsing (gcloud.cmd would mangle ^ | & % in keys).
    $path = Join-Path ([IO.Path]::GetTempPath()) ("twtf-env-" + [guid]::NewGuid().ToString("N") + ".yaml")
    $text = ($vars.Keys | ForEach-Object { "${_}: " + (ConvertTo-Json ([string]$vars[$_]) -Compress) }) -join "`n"
    [IO.File]::WriteAllText($path, $text + "`n", (New-Object Text.UTF8Encoding $false))
    return $path
}

function Get-CloudService {
    # The Cloud Run service as an object, or $null when it doesn't exist yet
    $json = (& $gcloud run services describe $service --project $project --region $region --format=json 2>$null) -join "`n"
    if ($LASTEXITCODE -ne 0 -or -not $json) { return $null }
    return ($json | ConvertFrom-Json)
}

# ---- 設定 ----
Write-Step "讀取設定"
if ($Setup -and -not (Test-Path ".firebaserc")) {
    $newProject = (Read-Host "你的 GCP 專案 ID（Cloud Console 首頁看得到，例如 my-transit-123456）").Trim()
    if ($newProject -notmatch '^[a-z][a-z0-9-]{4,28}[a-z0-9]$') { Stop-Deploy "專案 ID 格式不對" }
    $rc = "{`n  `"projects`": {`n    `"default`": `"$newProject`"`n  }`n}`n"
    [IO.File]::WriteAllText((Join-Path $root ".firebaserc"), $rc, (New-Object Text.UTF8Encoding $false))
    Write-Host "已建立 .firebaserc"
}
if (-not (Test-Path ".firebaserc")) { Stop-Deploy "找不到 .firebaserc（第一次安裝請用 deploy_cloud.bat -Setup）" }
$project = (Get-Content ".firebaserc" -Raw -Encoding UTF8 | ConvertFrom-Json).projects.default
if (-not $project -or $project -like "YOUR_*") { Stop-Deploy ".firebaserc 的專案 ID 還沒填" }
$rewrite = (Get-Content "firebase.json" -Raw -Encoding UTF8 | ConvertFrom-Json).hosting.rewrites |
    Where-Object { $_.source -eq "/api/**" } | Select-Object -First 1
if (-not $rewrite) { Stop-Deploy "firebase.json 沒有 /api/** 轉址設定" }
$service = $rewrite.run.serviceId
$region = $rewrite.run.region
$swText = Get-Content "frontend\sw.js" -Raw -Encoding UTF8
if ($swText -notmatch 'CACHE_NAME = "([^"]+)"') { Stop-Deploy "frontend\sw.js 找不到 CACHE_NAME" }
$version = $Matches[1]
Write-Host "專案：$project"
Write-Host "後端：Cloud Run $service（$region）"
Write-Host "前端版本：$version"

$doBackend = -not $FrontendOnly
$doFrontend = -not $BackendOnly -and -not $SyncEnv

# ---- 工具與登入 ----
Write-Step "檢查登入狀態"
$gcloud = (Get-Command "gcloud.cmd" -ErrorAction SilentlyContinue).Source
if (-not $gcloud) { Stop-Deploy "找不到 gcloud（請安裝 Google Cloud SDK）" }
$account = & $gcloud auth list --filter="status:ACTIVE" --format="value(account)" 2>$null
if (-not $account) {
    Stop-Deploy "gcloud 還沒登入。請在 PowerShell 執行一次：gcloud.cmd auth login"
}
Write-Host "gcloud：已登入"

if ($doFrontend) {
    if (-not (Get-Command "npx.cmd" -ErrorAction SilentlyContinue)) { Stop-Deploy "找不到 npx（請安裝 Node.js）" }
    $fbList = (& npx.cmd --yes firebase-tools login:list 2>$null) -join "`n"
    if ($LASTEXITCODE -ne 0 -or $fbList -notmatch "Logged in as") {
        Stop-Deploy "Firebase 還沒登入。請在 PowerShell 執行一次：npx.cmd firebase-tools login"
    }
    Write-Host "Firebase：已登入"
}

# ---- 換金鑰：.env → 雲端 ----
if ($SyncEnv) {
    Write-Step "比對 .env 與雲端的環境變數（只顯示名稱）"
    $svc = Get-CloudService
    if (-not $svc) { Stop-Deploy "雲端還沒有 $service 服務（第一次安裝請用 -Setup）" }
    $current = [ordered]@{}
    foreach ($e in @($svc.spec.template.spec.containers[0].env)) {
        if (-not $e) { continue }
        if ($e.valueFrom) { Stop-Deploy "雲端的 $($e.name) 是用 Secret Manager 設定的，這個腳本不處理，請手動更新" }
        $current[$e.name] = [string]$e.value
    }
    $local = Read-DotEnv
    $changed = @()
    foreach ($k in $CloudEnvKeys) {
        if (-not $local.Contains($k) -or $local[$k] -eq "") { continue }
        if (-not $current.Contains($k)) { $changed += "$k（新增）" }
        elseif ($current[$k] -ne $local[$k]) { $changed += "$k（不同）" }
    }
    if (-not $changed) { Write-Host "雲端的金鑰和 .env 一致，不用更新。" -ForegroundColor Green; exit 0 }
    Write-Host "要更新到雲端的項目："
    $changed | ForEach-Object { Write-Host "  $_" }
    if (-not (Confirm-Step "要用 .env 的值更新雲端這 $($changed.Count) 項嗎？其他雲端設定保持不變。")) { Write-Host "已取消。"; exit 0 }
    foreach ($k in $CloudEnvKeys) {
        if ($local.Contains($k) -and $local[$k] -ne "") { $current[$k] = $local[$k] }
    }
    $envFile = Write-EnvVarsFile $current
    try {
        & $gcloud run services update $service --project $project --region $region --env-vars-file $envFile --quiet
        $code = $LASTEXITCODE
    } finally {
        Remove-Item $envFile -Force -ErrorAction SilentlyContinue
    }
    if ($code -ne 0) { Stop-Deploy "更新雲端環境變數失敗" }
    Write-Host ""
    Write-Host "雲端金鑰已更新（Cloud Run 已換成新版本，程式碼沒變）。" -ForegroundColor Green
    exit 0
}

# ---- 測試 ----
if (-not $SkipTests) {
    if ($doBackend) {
        Write-Step "執行後端測試"
        $python = Join-Path $root ".venv\Scripts\python.exe"
        if (-not (Test-Path $python)) { $python = "py" }
        & $python -m unittest discover -s tests -p "test_*.py"
        if ($LASTEXITCODE -ne 0) { Stop-Deploy "後端測試沒過，不部署" }
    }
    if ($doFrontend) {
        $nodeExe = (Get-Command "node" -ErrorAction SilentlyContinue).Source
        if (-not $nodeExe -and (Test-Path "C:\Program Files\nodejs\node.exe")) { $nodeExe = "C:\Program Files\nodejs\node.exe" }
        if ($nodeExe -and (Test-Path (Join-Path $root "tests\frontend_unit.test.mjs"))) {
            Write-Step "執行前端測試"
            & $nodeExe --test (Join-Path $root "tests\frontend_unit.test.mjs")
            if ($LASTEXITCODE -ne 0) { Stop-Deploy "前端單元測試沒過，不部署" }
        }
    }
}

if ($Check) {
    Write-Host ""
    Write-Host "檢查完成（-Check 模式不部署）。" -ForegroundColor Green
    exit 0
}

# ---- 第一次安裝 ----
if ($Setup) {
    Write-Step "第一次安裝：檢查"
    if (Get-CloudService) { Stop-Deploy "雲端已經有 $service 服務。之後更新請直接執行 deploy_cloud.bat（換金鑰用 -SyncEnv）" }
    $local = Read-DotEnv
    # The PIN keeps strangers from spending this project's free quota; every API key is optional
    if (-not $local.Contains("APP_ACCESS_PIN") -or $local["APP_ACCESS_PIN"] -eq "") { Stop-Deploy ".env 的 APP_ACCESS_PIN 還沒填（說明見 README.md 第 2 節）" }
    $vars = [ordered]@{}
    foreach ($k in $CloudEnvKeys) { if ($local.Contains($k) -and $local[$k] -ne "") { $vars[$k] = $local[$k] } }
    foreach ($k in $CloudFixed.Keys) { $vars[$k] = $CloudFixed[$k] }
    $vars["GCP_PROJECT_ID"] = $project
    Write-Host "會帶到雲端的設定：$($vars.Keys -join ', ')"
    Write-Host "會做的事：啟用 Cloud Run／Cloud Build／Artifact Registry／Firestore／Monitoring／Places API、"
    Write-Host "  建立 Firestore 資料庫（$region）、給 Cloud Run 讀用量與寫 Firestore 的權限、加入 Firebase、"
    Write-Host "  部署後端（最多 2 個執行個體）與前端。專案必須已綁帳單帳戶（Google 規定），本程式會守住免費額度。"
    if (-not (Confirm-Step "要在 $project 進行第一次安裝嗎？")) { Write-Host "已取消。"; exit 0 }

    Write-Step "啟用 API（第一次約 1～2 分鐘）"
    & $gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com `
        firestore.googleapis.com monitoring.googleapis.com places.googleapis.com --project $project
    if ($LASTEXITCODE -ne 0) { Stop-Deploy "啟用 API 失敗（專案是否已綁帳單帳戶？）" }

    Write-Step "Firestore 資料庫"
    $dbs = & $gcloud firestore databases list --project $project --format="value(name)" 2>$null
    if (-not $dbs) {
        & $gcloud firestore databases create --project $project --location=$region --type=firestore-native
        if ($LASTEXITCODE -ne 0) { Stop-Deploy "建立 Firestore 失敗" }
    } else { Write-Host "已有資料庫，略過" }
    & $gcloud firestore fields ttls update expire_at --collection-group=tw_transit_cache --enable-ttl --project=$project --quiet 2>$null | Out-Null

    Write-Step "Cloud Run 權限"
    $number = & $gcloud projects describe $project --format="value(projectNumber)"
    $sa = "serviceAccount:$number-compute@developer.gserviceaccount.com"
    foreach ($role in @("roles/monitoring.viewer", "roles/datastore.user")) {
        & $gcloud projects add-iam-policy-binding $project --member=$sa --role=$role --condition=None --quiet | Out-Null
        if ($LASTEXITCODE -ne 0) { Stop-Deploy "設定權限 $role 失敗" }
        Write-Host "$role ✔"
    }

    Write-Step "加入 Firebase"
    $fbProjects = (& npx.cmd --yes firebase-tools projects:list 2>$null) -join "`n"
    if ($fbProjects -notmatch [regex]::Escape($project)) {
        & npx.cmd --yes firebase-tools projects:addfirebase $project
        if ($LASTEXITCODE -ne 0) { Stop-Deploy "加入 Firebase 失敗" }
    } else { Write-Host "已加入，略過" }

    Write-Step "部署後端（Cloud Build 建置約 3～5 分鐘）"
    $envFile = Write-EnvVarsFile $vars
    try {
        & $gcloud run deploy $service --source . --project $project --region $region --quiet `
            --allow-unauthenticated --min-instances 0 --max-instances 2 --memory 512Mi --cpu 1 `
            --concurrency 16 --timeout 60 `
            --env-vars-file $envFile
        $code = $LASTEXITCODE
    } finally {
        Remove-Item $envFile -Force -ErrorAction SilentlyContinue
    }
    if ($code -ne 0) { Stop-Deploy "Cloud Run 部署失敗" }
    $url = & $gcloud run services describe $service --project $project --region $region --format="value(status.url)"
    Set-DotEnvValue "GCP_PROJECT_ID" $project
    if ($url) { Set-DotEnvValue "CLOUD_RUN_URL" $url }
    Write-Host "已把 GCP_PROJECT_ID、CLOUD_RUN_URL 寫進 .env"
    $doBackend = $false  # already deployed; continue with the frontend and the checks below
    $setupDone = $true
} else {
    $what = @()
    if ($doBackend) { $what += "後端 Cloud Run" }
    if ($doFrontend) { $what += "前端 Firebase Hosting" }
    if (-not (Confirm-Step "要把 $version 部署到 $project 的 $($what -join '、') 嗎？")) { Write-Host "已取消。"; exit 0 }
}

# ---- 部署 ----
if ($doBackend) {
    Write-Step "部署後端（Cloud Build 建置約 3～5 分鐘）"
    # Existing environment variables (keys) stay as they are; only the project ID is (re)stated
    & $gcloud run deploy $service --source . --project $project --region $region --quiet `
        --concurrency 16 --timeout 60 `
        --update-env-vars "GCP_PROJECT_ID=$project"
    if ($LASTEXITCODE -ne 0) { Stop-Deploy "Cloud Run 部署失敗（看上面的錯誤或 Cloud Build 紀錄）" }
}
if ($doFrontend) {
    Write-Step "部署前端"
    & npx.cmd --yes firebase-tools deploy --only hosting --project $project --non-interactive
    if ($LASTEXITCODE -ne 0) { Stop-Deploy "Firebase Hosting 部署失敗" }
}

# ---- 驗證 ----
Write-Step "驗證雲端版本"
function Test-Version($label, $base) {
    try {
        $sw = Invoke-WebRequest "$base/sw.js?t=$([DateTimeOffset]::Now.ToUnixTimeSeconds())" -UseBasicParsing -TimeoutSec 30
        if ($sw.Content -match [regex]::Escape("`"$version`"")) {
            Write-Host "$label：$version ✔" -ForegroundColor Green
            return $true
        }
        Write-Host "$label：版本不是 $version" -ForegroundColor Yellow
    } catch {
        Write-Host "$label：連不上（$($_.Exception.Message)）" -ForegroundColor Yellow
    }
    return $false
}
$ok = $true
if (-not $FrontendOnly) {
    $url = & $gcloud run services describe $service --project $project --region $region --format="value(status.url)"
    $ok = (Test-Version "Cloud Run" $url) -and $ok
    try {
        $health = Invoke-WebRequest "$url/api/health" -UseBasicParsing -TimeoutSec 30
        Write-Host "Cloud Run /api/health：$($health.StatusCode)"
    } catch {
        Write-Host "Cloud Run /api/health 失敗：$($_.Exception.Message)" -ForegroundColor Yellow
        $ok = $false
    }
}
if ($doFrontend) { $ok = (Test-Version "Firebase" "https://$project.web.app") -and $ok }

Write-Host ""
if ($setupDone) {
    Write-Host "第一次安裝完成。手機打開 https://$project.web.app 即可使用；之後更新只要點兩下 deploy_cloud.bat。" -ForegroundColor Green
    Write-Host "（要用 Google 登入同步，請把這兩個網址加進 OAuth 用戶端的「已授權的 JavaScript 來源」：https://$project.web.app 、$url ）"
}
if ($ok) { Write-Host "部署完成。" -ForegroundColor Green } else { Write-Host "部署指令跑完了，但驗證有問題，請看上面的訊息。" -ForegroundColor Yellow; exit 1 }
