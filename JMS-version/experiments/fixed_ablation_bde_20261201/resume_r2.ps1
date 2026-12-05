$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='Fixed budget | B6 D6 E6 | 45 trials'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$recordDir=Join-Path $paper 'results/fixed_ablation_bde_r2_20261201'
New-Item -ItemType Directory -Path $recordDir -Force | Out-Null
do {
    & (Join-Path $paper '.solver_env/Scripts/python.exe') -B -u -X utf8 (Join-Path $PSScriptRoot 'campaign_r2.py') @args
    $controllerExit=$LASTEXITCODE
    if ($controllerExit -ne 0) {
        Add-Content -LiteralPath (Join-Path $recordDir 'supervisor_restarts.log') -Encoding UTF8 -Value "$(Get-Date -Format o) controller exit $controllerExit"
        Start-Sleep -Seconds 8
    }
} while ($controllerExit -ne 0 -and $args.Count -eq 0)
exit $controllerExit
