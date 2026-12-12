param([switch]$CheckOnly, [switch]$Login)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
function Ensure-Tool([string]$Name, [string]$Package) {
    if (Get-Command $Name -ErrorAction SilentlyContinue) { return }
    if ($CheckOnly) { throw "Missing $Name. Run onboarding without -CheckOnly to install it." }
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { throw "Install $Name from its official vendor, then rerun onboarding. winget is unavailable." }
    & winget install --id $Package --exact --source winget
    if ($LASTEXITCODE -ne 0) { throw "The $Name installer did not finish. Complete its installer prompt, then rerun." }
    $env:Path = [Environment]::GetEnvironmentVariable('Path','Machine')+';'+[Environment]::GetEnvironmentVariable('Path','User')
}
Ensure-Tool git Git.Git
Ensure-Tool ffmpeg Gyan.FFmpeg
$pythonCandidates = @()
if (Get-Command py -ErrorAction SilentlyContinue) {
    foreach ($version in @('-3.11','-3.12','-3.13')) {
        try { $pythonCandidates += (& py $version -c 'import sys;print(sys.executable)' 2>$null) } catch { }
    }
}
if (Get-Command python -ErrorAction SilentlyContinue) {
    $pyCmd = (Get-Command python).Source
    if ($pyCmd -and $pyCmd -notlike '*\WindowsApps\*') { $pythonCandidates += $pyCmd }
}
$pythonPath = $null
foreach ($candidate in $pythonCandidates) {
    if (-not $candidate -or ($candidate -like '*\WindowsApps\*')) { continue }
    try {
        & $candidate -c 'import sys;sys.exit(0 if (3,11)<=sys.version_info[:2]<(3,14) else 1)' 2>$null
        if ($LASTEXITCODE -eq 0) { $pythonPath=$candidate; break }
    } catch { }
}
if (-not $pythonPath) {
    if ($CheckOnly) { throw 'Python 3.11-3.13 is required.' }
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { throw 'Install Python 3.11 from python.org, then rerun.' }
    & winget install --id Python.Python.3.11 --exact --source winget
    if ($LASTEXITCODE -ne 0) { throw 'Complete Python 3.11 installation, then rerun.' }
    $env:Path = [Environment]::GetEnvironmentVariable('Path','Machine')+';'+[Environment]::GetEnvironmentVariable('Path','User')
    if (Get-Command py -ErrorAction SilentlyContinue) {
        $pythonPath = & py -3.11 -c 'import sys;print(sys.executable)'
    } else {
        $pythonPath = Join-Path $env:LOCALAPPDATA 'Programs/Python/Python311/python.exe'
    }
    if ($LASTEXITCODE -ne 0) { throw 'Complete Python 3.11 installation, then rerun onboarding.' }
}
if (-not (Test-Path '.env') -and (Test-Path '.env.example')) {
    Copy-Item '.env.example' '.env'
}
if ($CheckOnly) {
    & $pythonPath (Join-Path $PSScriptRoot 'setup/onboard.py') check
} else {
    & $pythonPath (Join-Path $PSScriptRoot 'setup/onboard.py') install
    if ($LASTEXITCODE -eq 0 -and $Login) {
        $venvPython = Join-Path $PSScriptRoot '.local\runtime\hermes-agent\venv\Scripts\python.exe'
        & $venvPython (Join-Path $PSScriptRoot 'studio.py') login
    }
}
if ($LASTEXITCODE -ne 0) { throw 'Onboarding needs the action shown above; rerun it after completing that step.' }
