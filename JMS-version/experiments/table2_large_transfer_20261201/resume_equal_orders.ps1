$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='Table 2 | Equal-makespan historical front-first orders'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
& (Join-Path $paper '.solver_env/Scripts/python.exe') -B -u -X utf8 (Join-Path $PSScriptRoot 'equal_makespan_orders.py')
exit $LASTEXITCODE
