param([ValidateSet('Run','Status')][string]$Action='Run')
$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='Table 2 | Historical replay and fixed process objective'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
if ($Action -eq 'Status') {
    Get-Content -LiteralPath (Join-Path $paper 'results/table2_large_transfer_20261201/status.json') -Encoding UTF8
    exit
}
$python=Join-Path $paper '.solver_env/Scripts/python.exe'
& $python -B -u -X utf8 (Join-Path $PSScriptRoot 'historical_transfer.py')
exit $LASTEXITCODE
