$ErrorActionPreference = 'Stop'
$jms = (Get-Item -LiteralPath (Join-Path $PSScriptRoot '../..')).FullName
$py = Join-Path $jms '.solver_env/Scripts/python.exe'
$folder = Join-Path $jms 'results/fixed_cut_b3_20261201'
New-Item -ItemType Directory -Force -Path $folder | Out-Null
$guard = $null
try {
    $guard = [IO.File]::Open((Join-Path $folder 'prepare.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
} catch [IO.IOException] {
    Write-Host 'B3 input preparation is already running.'
    return
}
$env:PYTHONHASHSEED = '0'
$env:OMP_NUM_THREADS = '1'
$env:MKL_NUM_THREADS = '1'
$env:OPENBLAS_NUM_THREADS = '1'
$env:CUDA_VISIBLE_DEVICES = ''
$start = Get-Date
try {
    $i = 0
    foreach ($seed in 1,2,3) {
        $elapsed = ((Get-Date) - $start).TotalSeconds
        $per = if ($i -gt 0) { $elapsed / $i } else { 32 }
        $remaining = ($per * (3 - $i))
        Write-Host ("B3 SPBS {0}/3, failed 0, elapsed {1:N0}s, total ~{2:N0}s, remaining ~{3:N0}s (archived B6 / current preparations)" -f $i,$elapsed,($elapsed+$remaining),$remaining)
        & $py -B -u (Join-Path $PSScriptRoot 'b3_inputs.py') --seed $seed --base $folder *> (Join-Path $folder "prepare_seed$seed.log")
        if ($LASTEXITCODE -ne 0) {
            throw "B3 input preparation failed. See prepare_seed$seed.log"
        }
        $i++
    }
    Write-Host "B3 SPBS 3/3, failed 0, elapsed $([int]((Get-Date)-$start).TotalSeconds)s, remaining 0s."
} finally {
    $guard.Dispose()
}
