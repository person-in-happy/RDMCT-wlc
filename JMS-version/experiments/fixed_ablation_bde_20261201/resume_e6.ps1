$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='E6 fixed budget | retained cells (15)'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
& (Join-Path $paper '.solver_env/Scripts/python.exe') -B -u -X utf8 (Join-Path $PSScriptRoot 'resume_e6.py')
exit $LASTEXITCODE
