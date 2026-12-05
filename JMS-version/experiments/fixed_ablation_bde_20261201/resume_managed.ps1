$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='B6 / D6 / E6 | fixed-budget ablation'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$exe=Join-Path $paper '.solver_env/Scripts/python.exe'
& $exe -B -u -X utf8 (Join-Path $PSScriptRoot 'supervise_managed.py')
exit $LASTEXITCODE
