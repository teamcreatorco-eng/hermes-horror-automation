$ErrorActionPreference = 'Stop'

$repoUrl = 'https://github.com/teamcreatorco-eng/hermes-horror-automation.git'
$zipUrl  = 'https://github.com/teamcreatorco-eng/hermes-horror-automation/archive/refs/heads/main.zip'
$repoName = 'hermes-horror-automation'

function Get-CloneTarget([string]$BaseDir) {
    $hereOnboard = Join-Path $BaseDir 'onboard.ps1'
    $hereStudio  = Join-Path $BaseDir 'studio.py'
    if ((Test-Path -LiteralPath $hereOnboard) -and (Test-Path -LiteralPath $hereStudio)) {
        return $BaseDir
    }
    $visible = @(Get-ChildItem -LiteralPath $BaseDir -Force -ErrorAction SilentlyContinue | Where-Object {
        $_.Name -notin @('.vscode', '.gemini', '.antigravity', '.idea', 'desktop.ini', '.DS_Store')
    })
    if ($visible.Count -eq 0) {
        return $BaseDir
    }
    return (Join-Path $BaseDir $repoName)
}

function Refresh-BootstrapPath([string]$ToolsRoot) {
    $parts = @()
    if ($ToolsRoot) { $parts += (Join-Path $ToolsRoot 'git\cmd') }
    foreach ($pf in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
        if ($pf) { $parts += (Join-Path $pf 'Git\cmd') }
    }
    if ($env:LOCALAPPDATA) {
        $parts += (Join-Path $env:LOCALAPPDATA 'Programs\Git\cmd')
        $parts += (Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links')
    }
    $raw = @(
        ($parts | Where-Object { $_ -and (Test-Path -LiteralPath $_) }),
        ([Environment]::GetEnvironmentVariable('Path', 'Machine')),
        ([Environment]::GetEnvironmentVariable('Path', 'User')),
        ($env:Path)
    ) -join ';'
    $seen = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $clean = @()
    foreach ($entry in ($raw -split ';')) {
        $trimmed = $entry.Trim()
        if ($trimmed -and $seen.Add($trimmed)) { $clean += $trimmed }
    }
    $env:Path = $clean -join ';'
}

function Ensure-BootstrapGit([string]$ToolsRoot) {
    Refresh-BootstrapPath $ToolsRoot
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd) { return $gitCmd.Source }

    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host 'Git not found. Installing Git for Windows via winget (no GitHub login required)...'
        try {
            & winget install --id Git.Git --exact --source winget --accept-package-agreements --accept-source-agreements --disable-interactivity
        } catch { }
        Refresh-BootstrapPath $ToolsRoot
        $gitCmd = Get-Command git -ErrorAction SilentlyContinue
        if ($gitCmd) { return $gitCmd.Source }
    }

    Write-Host 'Downloading official PortableGit archive directly...'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $archPattern = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'PortableGit-.*-arm64\.7z\.exe$' } else { 'PortableGit-.*-64-bit\.7z\.exe$' }
    $headers = @{ 'User-Agent' = 'HermesHorrorAutomation-Bootstrap/1.0' }
    $release = Invoke-RestMethod -Uri 'https://api.github.com/repos/git-for-windows/git/releases/latest' -Headers $headers -TimeoutSec 30
    $asset = $release.assets | Where-Object { $_.name -match $archPattern } | Select-Object -First 1
    if ($asset) {
        $cacheDir = Join-Path $ToolsRoot '..\cache'
        New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
        $installer = Join-Path $cacheDir $asset.name
        Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $installer -UseBasicParsing -TimeoutSec 180
        $dest = Join-Path $ToolsRoot 'git'
        New-Item -ItemType Directory -Force -Path $dest | Out-Null
        $proc = Start-Process -FilePath $installer -ArgumentList @("-o`"$dest`"", '-y') -Wait -PassThru -NoNewWindow
        if ($proc.ExitCode -eq 0) {
            Refresh-BootstrapPath $ToolsRoot
            $gitCmd = Get-Command git -ErrorAction SilentlyContinue
            if ($gitCmd) { return $gitCmd.Source }
        }
    }
    return $null
}

function Install-RepoZipFallback([string]$TargetDir) {
    Write-Host 'Cloning via HTTPS zip archive fallback (no Git or GitHub login required)...'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("hermes-zip-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null
    try {
        $zipFile = Join-Path $tmpRoot 'repo.zip'
        $extractDir = Join-Path $tmpRoot 'extracted'
        Invoke-WebRequest -Uri $zipUrl -OutFile $zipFile -UseBasicParsing -TimeoutSec 180
        Expand-Archive -LiteralPath $zipFile -DestinationPath $extractDir -Force
        $inner = Get-ChildItem -LiteralPath $extractDir -Directory | Select-Object -First 1
        if (-not $inner) { throw 'Downloaded repository archive was empty.' }
        New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null
        Get-ChildItem -LiteralPath $inner.FullName -Force | ForEach-Object {
            Copy-Item -LiteralPath $_.FullName -Destination $TargetDir -Recurse -Force
        }
    } finally {
        Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$baseDir = (Get-Location).ProviderPath
$targetDir = Get-CloneTarget $baseDir
$toolsRoot = Join-Path $targetDir '.local\tools'

if (-not ((Test-Path -LiteralPath (Join-Path $targetDir 'onboard.ps1')) -and (Test-Path -LiteralPath (Join-Path $targetDir 'studio.py')))) {
    $gitExe = Ensure-BootstrapGit $toolsRoot
    $cloned = $false
    if ($gitExe) {
        $env:GIT_TERMINAL_PROMPT = '0'
        if ($targetDir -eq $baseDir) {
            $tmpClone = Join-Path ([System.IO.Path]::GetTempPath()) ("hermes-clone-" + [guid]::NewGuid().ToString('N'))
            try {
                & $gitExe -c credential.interactive=never clone $repoUrl $tmpClone
                if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath (Join-Path $tmpClone 'onboard.ps1'))) {
                    Get-ChildItem -LiteralPath $tmpClone -Force | ForEach-Object {
                        Move-Item -LiteralPath $_.FullName -Destination $targetDir -Force
                    }
                    $cloned = $true
                }
            } finally {
                Remove-Item -LiteralPath $tmpClone -Recurse -Force -ErrorAction SilentlyContinue
            }
        } else {
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $targetDir) | Out-Null
            & $gitExe -c credential.interactive=never clone $repoUrl $targetDir
            if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath (Join-Path $targetDir 'onboard.ps1'))) {
                $cloned = $true
            }
        }
    }
    if (-not $cloned) {
        Install-RepoZipFallback $targetDir
    }
}

Set-Location -LiteralPath $targetDir
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $targetDir 'onboard.ps1') -OpenEnv
