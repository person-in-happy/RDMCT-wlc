$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'Table 4 | shared starting schedules'
$project=(Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
& (Join-Path $project '.solver_env/Scripts/python.exe') -B -u -X utf8 (Join-Path $PSScriptRoot 'run.py')
exit $LASTEXITCODE
