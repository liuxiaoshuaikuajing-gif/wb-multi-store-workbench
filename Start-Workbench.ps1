param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:18765'
function Test-Workbench {
    try { return (Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 3).app -eq 'wb-desk-local' }
    catch { return $false }
}
if (-not (Test-Workbench)) {
    $runtime = (Get-Command python.exe -ErrorAction Stop).Source
    $dataDir = Join-Path $PSScriptRoot '.workbench-data'
    [void](New-Item -ItemType Directory -Force -Path $dataDir)
    $service = Start-Process -FilePath $runtime -ArgumentList @('-B', 'app.py') -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $dataDir 'server.out') -RedirectStandardError (Join-Path $dataDir 'server.err')
    $until = (Get-Date).AddSeconds(25)
    while ((Get-Date) -lt $until -and -not $service.HasExited -and -not (Test-Workbench)) { Start-Sleep -Milliseconds 400 }
    if (-not (Test-Workbench)) { throw "WB Desk startup failed. See $dataDir\server.err" }
}
if (-not $NoBrowser) { Start-Process $url }
Write-Output $url
