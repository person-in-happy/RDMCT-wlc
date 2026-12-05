$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'JMS | matched-time ablations'
$paper = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$python = Join-Path $paper '.solver_env/Scripts/python.exe'
& $python -B -u -X utf8 (Join-Path $PSScriptRoot 'run.py') @args
exit $LASTEXITCODE
