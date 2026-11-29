$ErrorActionPreference = 'Stop'
$project = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$solver = Join-Path $project '.solver_env/Scripts/python.exe'
$output = Join-Path $project 'results/table4_archive_ref_20261128b'
& $solver -B -u -X utf8 (Join-Path $PSScriptRoot 'campaign.py')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$status = Get-Content -LiteralPath (Join-Path $output 'status.json') -Raw | ConvertFrom-Json
if ($status.mode -eq 'finished') {
    & $solver -B -u -X utf8 (Join-Path $PSScriptRoot 'paper.py')
    exit $LASTEXITCODE
}
