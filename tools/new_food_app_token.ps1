# 產生 Muse 版專用的美食通行碼：寫進 .env 的 FOOD_APP_TOKEN，並複製到剪貼簿（畫面上不顯示內容）。
# 接著貼到 Cloudflare Worker 的秘密 FOOD_APP_TOKEN。重跑一次會換新的，舊的就失效。
$ErrorActionPreference = "Stop"
$envFile = Join-Path (Split-Path -Parent $PSScriptRoot) ".env"
if (-not (Test-Path $envFile)) { Write-Host "找不到 .env：$envFile" -ForegroundColor Red; exit 1 }
$bytes = [byte[]]::new(32)
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$rng.GetBytes($bytes)
$rng.Dispose()
$token = -join ($bytes | ForEach-Object { $_.ToString("x2") })
$utf8 = New-Object System.Text.UTF8Encoding($false)
$text = [System.IO.File]::ReadAllText($envFile, $utf8)
if ($text -match '(?m)^FOOD_APP_TOKEN=') {
    $text = [regex]::Replace($text, '(?m)^FOOD_APP_TOKEN=[^\r\n]*', "FOOD_APP_TOKEN=$token")
} else {
    if ($text -and -not $text.EndsWith("`n")) { $text += "`r`n" }
    $text += "FOOD_APP_TOKEN=$token`r`n"
}
[System.IO.File]::WriteAllText($envFile, $text, $utf8)
Set-Clipboard -Value $token
Write-Host "完成：已寫入 .env，並複製到剪貼簿。請馬上貼到 Cloudflare 的秘密 FOOD_APP_TOKEN。" -ForegroundColor Green
