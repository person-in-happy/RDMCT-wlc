$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'JMS | Table 3(b) results and manuscript'
$python = (Get-Command python.exe -ErrorAction Stop).Source
& $python -B -u -X utf8 (Join-Path $PSScriptRoot 'finish.py') @args
exit $LASTEXITCODE
