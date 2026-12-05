$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'B3 | fixed-budget matched cut selectors'
$jms = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$py = Join-Path $jms '.solver_env/Scripts/python.exe'
& (Join-Path $PSScriptRoot 'prepare_b3.ps1')
& $py -B -u -X utf8 (Join-Path $PSScriptRoot 'run_b3.py')
exit $LASTEXITCODE
