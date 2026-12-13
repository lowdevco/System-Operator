<#
.SYNOPSIS
Install or update the System Operator Antigravity plugin locally.

.DESCRIPTION
Copies the plugin files into %USERPROFILE%\.gemini\config\plugins\system-operator
while preserving any active server\.venv runtime environment so updates succeed
even while Antigravity is running the MCP server.
#>
param(
    [switch]$SkipSync
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PluginsRoot = Join-Path $env:USERPROFILE ".gemini\config\plugins"
$Target = Join-Path $PluginsRoot "system-operator"

$RepoRootNorm = [IO.Path]::GetFullPath($RepoRoot).TrimEnd('\', '/')
$TargetNorm = [IO.Path]::GetFullPath($Target).TrimEnd('\', '/')
$IsSameDir = $RepoRootNorm.Equals($TargetNorm, [StringComparison]::OrdinalIgnoreCase)

New-Item -ItemType Directory -Force -Path $PluginsRoot | Out-Null

$serverDst = Join-Path $Target "server"
$venvDst = Join-Path $serverDst ".venv"
$lockFilesChanged = $false

if ($IsSameDir) {
    Write-Host "Source repository is already located at $Target; skipping file copy to avoid self-overwrite."
} else {
    if (Test-Path $Target) {
        $item = Get-Item $Target -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            cmd /c rmdir "`"$Target`""
            if ($LASTEXITCODE -ne 0) {
                throw "Failed to remove reparse point at '$Target' (exit code $LASTEXITCODE)."
            }
        }
    }

    New-Item -ItemType Directory -Force -Path $Target | Out-Null

    foreach ($file in @("plugin.json", "mcp_config.json", "README.md", "LICENSE")) {
        $src = Join-Path $RepoRoot $file
        if (Test-Path $src) {
            Copy-Item -Force $src (Join-Path $Target $file)
        }
    }

    foreach ($dir in @("assets", "rules", "skills", "scripts")) {
        $src = Join-Path $RepoRoot $dir
        $dst = Join-Path $Target $dir
        if (Test-Path $dst) {
            Remove-Item -Recurse -Force $dst
        }
        if (Test-Path $src) {
            Copy-Item -Recurse -Force $src $dst
        }
    }

    New-Item -ItemType Directory -Force -Path $serverDst | Out-Null
    foreach ($sFile in @("pyproject.toml", "uv.lock", "README.md")) {
        $src = Join-Path $RepoRoot "server\$sFile"
        $dst = Join-Path $serverDst $sFile
        if (Test-Path $src) {
            if ($sFile -in @("pyproject.toml", "uv.lock")) {
                if (-not (Test-Path $dst) -or ((Get-FileHash $src).Hash -ne (Get-FileHash $dst).Hash)) {
                    $lockFilesChanged = $true
                }
            }
            Copy-Item -Force $src $dst
        }
    }

    $srcCode = Join-Path $RepoRoot "server\src"
    $dstCode = Join-Path $serverDst "src"
    if (Test-Path $dstCode) {
        Remove-Item -Recurse -Force $dstCode
    }
    Copy-Item -Recurse -Force $srcCode $dstCode
}

$hadVenv = Test-Path $venvDst

if (-not $SkipSync) {
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uvCmd) {
        Write-Warning "'uv' was not found on PATH. Install uv from https://docs.astral.sh/uv/ before running the MCP server."
    } elseif (-not $hadVenv -or $lockFilesChanged) {
        Write-Host "Syncing server environment in $serverDst..."
        & $uvCmd.Source sync --directory $serverDst
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "uv sync exited with code $LASTEXITCODE (Antigravity may hold open file locks in .venv). Restart/refresh the 'desktop' MCP server or re-run install-local.ps1 after closing Antigravity."
        }
    }
}

Write-Host "Installed/updated System Operator at $Target"
Write-Host "Next: Open Antigravity Customizations > Installed to inspect or toggle 'System Operator'."
