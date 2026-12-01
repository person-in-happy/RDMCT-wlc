$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'Table 4 | SPBS | gap and stagnation'
$project = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$interpreter = Join-Path $project '.solver_env/Scripts/python.exe'
$inputs = Join-Path $project 'results/table4_spbs_stall_20261129/inputs'
$published = @(Get-ChildItem -LiteralPath $inputs -Directory -ErrorAction SilentlyContinue |
    Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName 'spec.json') })
if ($published.Count -lt 15) {
    & $interpreter -B -u -X utf8 (Join-Path $PSScriptRoot 'prepare.py')
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
& $interpreter -B -u -X utf8 (Join-Path $PSScriptRoot 'campaign.py')
exit $LASTEXITCODE
