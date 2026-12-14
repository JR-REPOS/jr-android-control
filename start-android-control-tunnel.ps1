# JR Android Control - one-command backend + HTTPS tunnel (Windows).
# Put this file in the jr-android-control folder (next to index.html),
# then run:  powershell -ExecutionPolicy Bypass -File .\start-android-control-tunnel.ps1
# It generates a fresh token, starts backend\server.py, health-checks it,
# then opens a Pinggy HTTPS tunnel in the foreground. Ctrl+C stops both.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$Port = if ($env:ANDROID_CONTROL_PORT) { $env:ANDROID_CONTROL_PORT } else { "8765" }

if (-not (Test-Path "backend\server.py")) {
    Write-Host "backend\server.py not found - put this script in the jr-android-control folder."
    exit 1
}

$bytes = New-Object byte[] 24
[System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$Token = -join ($bytes | ForEach-Object { $_.ToString("x2") })
$env:ANDROID_CONTROL_TOKEN = $Token
$env:ANDROID_CONTROL_PORT = $Port

$python = if (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "py" }
$backend = Start-Process $python -ArgumentList "backend\server.py" -PassThru -NoNewWindow

try {
    $headers = @{ Authorization = "Bearer $Token" }
    $up = $false
    foreach ($i in 1..30) {
        try {
            Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -Headers $headers | Out-Null
            $up = $true; break
        } catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $up) {
        Write-Host "Backend did not come up on port $Port - is it already running?"
        exit 1
    }

    Write-Host ""
    Write-Host "Backend is up. In https://jr-android-control.puter.site set:"
    Write-Host "  Backend URL : the https://....pinggy-free.link address printed below"
    Write-Host "  Token       : $Token"
    Write-Host ""
    Write-Host "Then paste the phone's tcp:// address (from Termux) and connect."
    Write-Host "Free Pinggy tunnel lasts ~60 minutes. Ctrl+C here stops tunnel + backend."
    Write-Host ""

    ssh -p 443 -o StrictHostKeyChecking=accept-new -o ServerAliveInterval=30 "-R0:localhost:$Port" free.pinggy.io
}
finally {
    if ($backend -and -not $backend.HasExited) { Stop-Process -Id $backend.Id -Force }
}
