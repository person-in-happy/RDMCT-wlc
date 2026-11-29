$ErrorActionPreference = 'Stop'
$jms = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$solver = Join-Path $jms '.solver_env\Scripts\python.exe'
$matchedOut = Join-Path $jms 'results\target_matched_20261127'

function Start-Table4Process([string]$scriptFile, [string[]]$options) {
    $absolute = (Resolve-Path -LiteralPath $scriptFile).Path
    $found = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object {
        $line = $_.CommandLine
        if (-not $line -or -not $line.Contains($absolute)) { return $false }
        foreach ($opt in $options) {
            if ($line -notmatch ('(?:^|\s)' + [regex]::Escape($opt) + '(?:\s|$)')) { return $false }
        }
        return $true
    }
    if ($found) {
        Write-Host "Running $absolute (PID $($found[0].ProcessId))"
        return
    }
    $arguments = @('-B','-u','-X','utf8',('"'+$absolute+'"')) + $options
    $p = Start-Process -FilePath $solver -ArgumentList $arguments -WorkingDirectory $jms -WindowStyle Normal -PassThru
    Write-Host "Started $absolute (PID $($p.Id))"
}

# Seed 1 for the retained 2/4/8-wafer series is already certified. Starting
# the old five-case runner would also restart the superseded 16-wafer work.
foreach ($key in @('n2_h3','n4_h3','n8_h3')) {
    $caseFile = Join-Path $jms ("results\lex_campaign_20261127\" + $key + "\case.json")
    if ((Get-Content -Raw -Encoding utf8 -LiteralPath $caseFile | ConvertFrom-Json).state -ne 'completed') {
        throw "Missing registered seed-1 endpoint for $key."
    }
}
Start-Table4Process (Join-Path $PSScriptRoot 'table4_dispatch.py') @()
$statusFile = Join-Path $matchedOut 'status.json'
$until = (Get-Date).AddSeconds(60)
do {
    $state = Get-Content -Raw -Encoding utf8 -LiteralPath $statusFile | ConvertFrom-Json
    if ($state.mode -in @('running','finished')) { break }
    Start-Sleep -Seconds 1
} while ((Get-Date) -lt $until)
if ($state.mode -notin @('running','finished')) { throw 'The Table 4 foreground dispatcher did not report a running or finished campaign.' }
Start-Table4Process (Join-Path $PSScriptRoot 'eta.py') @('--follow')
Start-Table4Process (Join-Path $PSScriptRoot 'table4_pooled.py') @('--follow')
$warmCode = Join-Path $jms 'experiments\table4_warm16_20261128'
$warmOut = Join-Path $jms 'results\table4_warm16_20261128'
foreach ($key in @('n16_h3','n16_h10')) {
    if (-not (Test-Path -LiteralPath (Join-Path $warmOut ("inputs\" + $key + "\certificate.json")))) {
        & $solver -B -X utf8 (Join-Path $warmCode 'warm_inputs.py') --case $key
        if ($LASTEXITCODE -ne 0) { throw "Unable to verify archived start for $key." }
    }
}
Start-Table4Process (Join-Path $warmCode 'queue16.py') @()
