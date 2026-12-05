param([ValidateSet('Run','Status','Audit')][string]$Action='Run')
$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='Table 2 | H=3 | 50 / 75 / 100 wafers'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
if ($Action -eq 'Status') {
    Get-Content -LiteralPath (Join-Path $paper 'results/table2_h3_large_20261201/status.json') -Encoding UTF8
    exit
}
$python=Join-Path $paper '.solver_env/Scripts/python.exe'
$runner=Join-Path $PSScriptRoot 'run.py'
if ($Action -eq 'Audit') {
    & $python -B -u -X utf8 $runner --audit
} else {
    & $python -B -u -X utf8 $runner
}
exit $LASTEXITCODE
