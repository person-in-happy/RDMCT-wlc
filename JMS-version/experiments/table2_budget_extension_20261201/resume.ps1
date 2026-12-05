param([switch]$Smoke, [switch]$Interrupt)
$ErrorActionPreference='Stop'
$Host.UI.RawUI.WindowTitle='Table 2 | matched search budget extension'
$paper=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$exe=Join-Path $paper '.solver_env/Scripts/python.exe'
$argsList=@('-B','-u','-X','utf8',(Join-Path $PSScriptRoot 'extend.py'))
if($Smoke) { $argsList+='--smoke' }
if($Interrupt) { $argsList+=@('--worker','50','--interrupt') }
& $exe @argsList
exit $LASTEXITCODE
