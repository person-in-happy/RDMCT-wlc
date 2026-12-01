$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'Table 4 | 300 s without improvement'
$project = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$interpreter = Join-Path $project '.solver_env/Scripts/python.exe'
& $interpreter -B -u -X utf8 (Join-Path $PSScriptRoot 'prepare.py')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $interpreter -B -u -X utf8 (Join-Path $PSScriptRoot 'campaign.py')
exit $LASTEXITCODE
