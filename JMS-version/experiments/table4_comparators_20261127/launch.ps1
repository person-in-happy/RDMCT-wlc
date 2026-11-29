$ErrorActionPreference = 'Stop'
$jms = (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path
$activePython = Join-Path $jms '.solver_env/Scripts/python.exe'
$resultDirectory = Join-Path $jms 'results/table4_comparators_20261127'
$paperDirectory = Join-Path $jms 'revisions/20261127_table4_comparators'
& $activePython -B -u -X utf8 (Join-Path $PSScriptRoot 'campaign.py') run
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$queueState = Get-Content -Encoding UTF8 -Raw -LiteralPath (Join-Path $resultDirectory 'status.json') | ConvertFrom-Json
if ($queueState.mode -ne 'completed') {
    Write-Host "Active foreground queue: $($queueState.counts.completed)/$($queueState.total) finished."
    exit 0
}
& $activePython -B -u -X utf8 (Join-Path $PSScriptRoot 'native_audit.py') --output $resultDirectory --require-complete
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $activePython -B -u -X utf8 (Join-Path $PSScriptRoot 'publish.py') --output $resultDirectory --paper-dir $paperDirectory
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $activePython -B -u -X utf8 (Join-Path $PSScriptRoot 'findings.py')
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $activePython -B -u -X utf8 (Join-Path $PSScriptRoot 'build_paper.py') --output $resultDirectory
exit $LASTEXITCODE
