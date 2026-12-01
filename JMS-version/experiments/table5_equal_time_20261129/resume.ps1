$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'Table 5 | matched-time component comparison'
$project = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$python = Join-Path $project '.solver_env/Scripts/python.exe'
& $python -B -u -X utf8 (Join-Path $PSScriptRoot 'run.py')
if ($LASTEXITCODE -ne 0) { Write-Host "Table 5 stopped (exit $LASTEXITCODE). See the worker logs."; exit $LASTEXITCODE }
Write-Host "Table 5 complete. The per-seed results are in results/table5_equal_time_20261129/by_seed.csv."
