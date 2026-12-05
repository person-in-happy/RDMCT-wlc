$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='Table 2 | Original model row replay for historical schedules'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
& (Join-Path $paper '.solver_env/Scripts/python.exe') -B -u -X utf8 (Join-Path $PSScriptRoot 'verify_transferred_rows.py')
exit $LASTEXITCODE
