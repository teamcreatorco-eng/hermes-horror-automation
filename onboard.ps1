param([switch]$CheckOnly, [switch]$Login, [switch]$OpenEnv)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$toolsRoot = Join-Path $PSScriptRoot '.local\tools'
$ffmpegLocalBin = Join-Path $toolsRoot 'ffmpeg\bin'
$gitLocalCmd = Join-Path $toolsRoot 'git\cmd'

function Refresh-ToolPath {
    $parts = @($ffmpegLocalBin, $gitLocalCmd)
    $wingetLinks = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links' } else { $null }
    if ($wingetLinks) { $parts += $wingetLinks }
    if ($env:LOCALAPPDATA) {
        $wgPkgs = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Packages'
        if (Test-Path -LiteralPath $wgPkgs) {
            Get-ChildItem -Path $wgPkgs -Directory -Filter 'Gyan.FFmpeg*' -ErrorAction SilentlyContinue | ForEach-Object {
                Get-ChildItem -Path $_.FullName -Recurse -Directory -Filter 'bin' -ErrorAction SilentlyContinue | ForEach-Object {
                    $parts += $_.FullName
                }
            }
        }
        $parts += (Join-Path $env:LOCALAPPDATA 'Programs\Git\cmd')
    }
    foreach ($pf in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if ($pf) { $parts += (Join-Path $pf 'Git\cmd') }
    }
    $rawPath = @(
        ($parts | Where-Object { $_ -and (Test-Path -LiteralPath $_) }),
        ([Environment]::GetEnvironmentVariable('Path', 'Machine')),
        ([Environment]::GetEnvironmentVariable('Path', 'User')),
        ($env:Path)
    ) -join ';'
    $seen = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $clean = @()
    foreach ($entry in ($rawPath -split ';')) {
        $trimmed = $entry.Trim()
        if ($trimmed -and $seen.Add($trimmed)) { $clean += $trimmed }
    }
    $env:Path = $clean -join ';'
}

function Invoke-WingetInstall([string]$PackageId) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { return $false }
    try {
        & winget install --id $PackageId --exact --source winget --accept-package-agreements --accept-source-agreements --disable-interactivity
        if ($LASTEXITCODE -eq 0) { return $true }
    } catch { }
    try {
        & winget install --id $PackageId --exact --accept-package-agreements --accept-source-agreements --disable-interactivity
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

function Test-WorkingGitBash {
    $candidates = @()
    if ($env:HERMES_GIT_BASH_PATH) { $candidates += $env:HERMES_GIT_BASH_PATH }
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd -and $gitCmd.Source) {
        try {
            $gitRoot = Split-Path -Parent (Split-Path -Parent $gitCmd.Source)
            $candidates += @(
                (Join-Path $gitRoot 'bin\bash.exe'),
                (Join-Path $gitRoot 'usr\bin\bash.exe')
            )
        } catch { }
    }
    $gitRoots = @((Join-Path $toolsRoot 'git'))
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if ($base) { $gitRoots += (Join-Path $base 'Git') }
    }
    if ($env:LOCALAPPDATA) { $gitRoots += (Join-Path $env:LOCALAPPDATA 'Programs\Git') }
    foreach ($rootDir in $gitRoots) {
        if ($rootDir) { $candidates += (Join-Path $rootDir 'bin\bash.exe') }
    }
    foreach ($cand in $candidates) {
        if (-not $cand -or -not (Test-Path -LiteralPath $cand)) { continue }
        $bashDir = Split-Path -Parent $cand
        $parentName = Split-Path -Leaf $bashDir
        $grandDir = Split-Path -Parent $bashDir
        $root = if ($parentName -ieq 'bin' -and (Split-Path -Leaf $grandDir) -ieq 'usr') { Split-Path -Parent $grandDir } else { $grandDir }
        if ((Test-Path -LiteralPath (Join-Path $root 'usr\bin\msys-2.0.dll')) -and (Test-Path -LiteralPath (Join-Path $root 'cmd\git.exe'))) {
            return $true
        }
    }
    return $false
}

function Install-PortableGit {
    $archPattern = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'PortableGit-.*-arm64\.7z\.exe$' } else { 'PortableGit-.*-64-bit\.7z\.exe$' }
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $headers = @{ 'User-Agent' = 'HermesHorrorAutomation-Onboard/1.0' }
    $release = Invoke-RestMethod -Uri 'https://api.github.com/repos/git-for-windows/git/releases/latest' -Headers $headers -TimeoutSec 30
    $asset = $release.assets | Where-Object { $_.name -match $archPattern } | Select-Object -First 1
    if (-not $asset) { throw 'Could not locate official PortableGit release archive.' }
    $cacheDir = Join-Path $PSScriptRoot '.local\cache'
    New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
    $installer = Join-Path $cacheDir $asset.name
    Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $installer -UseBasicParsing -TimeoutSec 180
    $dest = Join-Path $toolsRoot 'git'
    if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $dest | Out-Null
    $proc = Start-Process -FilePath $installer -ArgumentList @("-o`"$dest`"", '-y') -Wait -PassThru -NoNewWindow
    if ($proc.ExitCode -ne 0) { throw "PortableGit extraction failed with exit code $($proc.ExitCode)." }
}

function Ensure-GitWithBash {
    Refresh-ToolPath
    if ((Get-Command git -ErrorAction SilentlyContinue) -and (Test-WorkingGitBash)) { return }
    if ($CheckOnly) { throw 'Missing Git for Windows (with MSYS bash). Run onboarding without -CheckOnly to install it.' }
    Write-Host 'Installing Git for Windows (with Bash)...'
    [void](Invoke-WingetInstall 'Git.Git')
    Refresh-ToolPath
    if ((Get-Command git -ErrorAction SilentlyContinue) -and (Test-WorkingGitBash)) { return }
    Install-PortableGit
    Refresh-ToolPath
    if (-not ((Get-Command git -ErrorAction SilentlyContinue) -and (Test-WorkingGitBash))) {
        throw 'Git for Windows (with MSYS bash) did not become available after installation.'
    }
}

function Install-PortableFFmpeg {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $cacheDir = Join-Path $PSScriptRoot '.local\cache'
    New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
    $zipPath = Join-Path $cacheDir 'ffmpeg-release-essentials.zip'
    $extractRoot = Join-Path $cacheDir 'ffmpeg-extract'
    if (Test-Path -LiteralPath $extractRoot) { Remove-Item -LiteralPath $extractRoot -Recurse -Force }
    Invoke-WebRequest -Uri 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip' -OutFile $zipPath -UseBasicParsing -TimeoutSec 300
    Expand-Archive -LiteralPath $zipPath -DestinationPath $extractRoot -Force
    New-Item -ItemType Directory -Force -Path $ffmpegLocalBin | Out-Null
    foreach ($exeName in @('ffmpeg.exe', 'ffprobe.exe')) {
        $found = Get-ChildItem -Path $extractRoot -Recurse -Filter $exeName -File | Select-Object -First 1
        if (-not $found) { throw "Downloaded FFmpeg archive is missing $exeName." }
        Copy-Item -LiteralPath $found.FullName -Destination (Join-Path $ffmpegLocalBin $exeName) -Force
    }
    Remove-Item -LiteralPath $extractRoot -Recurse -Force -ErrorAction SilentlyContinue
}

function Ensure-FFmpegAndFFprobe {
    Refresh-ToolPath
    if ((Get-Command ffmpeg -ErrorAction SilentlyContinue) -and (Get-Command ffprobe -ErrorAction SilentlyContinue)) { return }
    if ($CheckOnly) { throw 'Missing ffmpeg/ffprobe. Run onboarding without -CheckOnly to install it.' }
    Write-Host 'Installing FFmpeg and FFprobe...'
    [void](Invoke-WingetInstall 'Gyan.FFmpeg')
    Refresh-ToolPath
    if ((Get-Command ffmpeg -ErrorAction SilentlyContinue) -and (Get-Command ffprobe -ErrorAction SilentlyContinue)) { return }
    Install-PortableFFmpeg
    Refresh-ToolPath
    if (-not ((Get-Command ffmpeg -ErrorAction SilentlyContinue) -and (Get-Command ffprobe -ErrorAction SilentlyContinue))) {
        throw 'FFmpeg and FFprobe could not be configured automatically.'
    }
}

function Find-SupportedPython {
    $pythonCandidates = @()
    if (Get-Command py -ErrorAction SilentlyContinue) {
        foreach ($version in @('-3.12', '-3.11', '-3.13')) {
            try { $pythonCandidates += (& py $version -c 'import sys;print(sys.executable)' 2>$null) } catch { }
        }
    }
    foreach ($cmdName in @('python', 'python3')) {
        if (Get-Command $cmdName -ErrorAction SilentlyContinue) {
            $pyCmd = (Get-Command $cmdName).Source
            if ($pyCmd -and $pyCmd -notlike '*\WindowsApps\*') { $pythonCandidates += $pyCmd }
        }
    }
    foreach ($verDir in @('Python312', 'Python311', 'Python313')) {
        if ($env:LOCALAPPDATA) { $pythonCandidates += (Join-Path $env:LOCALAPPDATA "Programs\Python\$verDir\python.exe") }
        if ($env:ProgramFiles) { $pythonCandidates += (Join-Path $env:ProgramFiles "$verDir\python.exe") }
    }
    foreach ($candidate in $pythonCandidates) {
        if (-not $candidate -or ($candidate -like '*\WindowsApps\*') -or -not (Test-Path -LiteralPath $candidate)) { continue }
        try {
            & $candidate -c 'import sys;sys.exit(0 if (3,11)<=sys.version_info[:2]<(3,14) else 1)' 2>$null
            if ($LASTEXITCODE -eq 0) { return $candidate }
        } catch { }
    }
    return $null
}

function Ensure-Python {
    Refresh-ToolPath
    $pyExe = Find-SupportedPython
    if ($pyExe) { return $pyExe }
    if ($CheckOnly) { throw 'Python 3.11-3.13 is required.' }
    Write-Host 'Installing Python 3.12...'
    $installed = Invoke-WingetInstall 'Python.Python.3.12'
    if (-not $installed) { $installed = Invoke-WingetInstall 'Python.Python.3.11' }
    Refresh-ToolPath
    $pyExe = Find-SupportedPython
    if ($pyExe) { return $pyExe }

    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $cacheDir = Join-Path $PSScriptRoot '.local\cache'
    New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
    $installerName = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'python-3.12.10-arm64.exe' } else { 'python-3.12.10-amd64.exe' }
    $installerPath = Join-Path $cacheDir $installerName
    Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.10/$installerName" -OutFile $installerPath -UseBasicParsing -TimeoutSec 240
    $proc = Start-Process -FilePath $installerPath -ArgumentList @('/quiet', 'InstallAllUsers=0', 'PrependPath=1', 'Include_launcher=1', 'Include_pip=1', 'Include_test=0') -Wait -PassThru -NoNewWindow
    if ($proc.ExitCode -ne 0) { throw "Python 3.12 installer failed with exit code $($proc.ExitCode)." }
    Refresh-ToolPath
    $pyExe = Find-SupportedPython
    if (-not $pyExe) { throw 'Complete Python 3.11-3.13 installation, then rerun onboarding.' }
    return $pyExe
}

function Ensure-Chrome {
    foreach ($rootDir in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
        if ($rootDir -and (Test-Path -LiteralPath (Join-Path $rootDir 'Google\Chrome\Application\chrome.exe'))) { return }
    }
    if ($CheckOnly) { return }
    Write-Host 'Installing Google Chrome for persistent browser login...'
    [void](Invoke-WingetInstall 'Google.Chrome')
}

Ensure-GitWithBash
Ensure-FFmpegAndFFprobe
$pythonPath = Ensure-Python
Ensure-Chrome

if (-not (Test-Path '.env') -and (Test-Path '.env.example')) {
    Copy-Item '.env.example' '.env'
}
$env:HERMES_ONBOARD_WRAPPED = '1'
$env:GIT_TERMINAL_PROMPT = '0'
if ($OpenEnv -and -not $CheckOnly) {
    & $pythonPath (Join-Path $PSScriptRoot 'setup/onboard.py') open-env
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
