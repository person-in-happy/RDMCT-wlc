param(
    [ValidateSet('B6','D6','E6')][string[]]$Cases,
    [ValidateSet('B6','D6','E6')][string[]]$Enable
)
$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'B6 / D6 / E6 | fixed-budget ablation'
$paper = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$python = Join-Path $paper '.solver_env/Scripts/python.exe'
$arguments = @('-B','-u','-X','utf8',(Join-Path $PSScriptRoot 'campaign.py'))
if ($Cases) { $arguments += '--cases'; $arguments += $Cases }
if ($Enable) { $arguments += '--enable'; $arguments += $Enable }
& $python @arguments
exit $LASTEXITCODE
