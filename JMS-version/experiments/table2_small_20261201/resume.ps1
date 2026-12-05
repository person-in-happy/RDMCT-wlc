param([string]$Out, [int]$StopAfter=0)
$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='Table 2 | small-batch threshold replays and solves'
$python=Join-Path (Resolve-Path (Join-Path $PSScriptRoot '../..')).Path '.solver_env/Scripts/python.exe'
$runner=Join-Path $PSScriptRoot 'campaign.py'
$opts=@('-B','-u','-X','utf8',$runner)
if ($Out) { $opts+=@('--out',$Out) }
if ($StopAfter) { $opts+=@('--stop-after',$StopAfter) }
& $python @opts
exit $LASTEXITCODE
