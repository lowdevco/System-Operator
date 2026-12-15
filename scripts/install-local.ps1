<#
.SYNOPSIS
Install or update System Operator locally for Antigravity, Claude Code, Gemini CLI, Codex, Cursor, or any MCP client.

.DESCRIPTION
Copies the plugin/skill/server files into the target agent's local directory while
preserving any active server\.venv runtime environment so updates succeed smoothly.
Use -Agent mcp-json to print a ready-to-paste MCP config snippet for any client.
#>
param(
    [ValidateSet("antigravity", "claude", "gemini", "codex", "cursor", "mcp-json")]
    [string]$Agent = "antigravity",
    [switch]$SkipSync
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

function Sync-ServerEnv {
    param([string]$ServerDir)
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uvCmd) {
        Write-Warning "'uv' was not found on PATH. Install uv from https://docs.astral.sh/uv/ before running the MCP server."
        return
    }
    Write-Host "Syncing server environment in $ServerDir..."
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $uvCmd.Source sync --frozen --directory $ServerDir
    } finally {
        $ErrorActionPreference = $prevPref
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "uv sync exited with code $LASTEXITCODE (an active MCP client may hold open file locks in .venv). Restart/refresh the 'desktop' MCP server or re-run after closing the client."
    }
}

function Copy-ServerPayload {
    param([string]$ServerDst, [ref]$LockChanged)
    New-Item -ItemType Directory -Force -Path $ServerDst | Out-Null
    foreach ($sFile in @("pyproject.toml", "uv.lock", ".python-version", "README.md")) {
        $src = Join-Path $RepoRoot "server\$sFile"
        $dst = Join-Path $ServerDst $sFile
        if (Test-Path $src) {
            if ($sFile -in @("pyproject.toml", "uv.lock", ".python-version")) {
                if (-not (Test-Path $dst) -or ((Get-FileHash $src).Hash -ne (Get-FileHash $dst).Hash)) {
                    $LockChanged.Value = $true
                }
            }
            Copy-Item -Force $src $dst
        }
    }
    $srcCode = Join-Path $RepoRoot "server\src"
    $dstCode = Join-Path $ServerDst "src"
    if (Test-Path $dstCode) {
        Remove-Item -Recurse -Force $dstCode
    }
    Copy-Item -Recurse -Force $srcCode $dstCode
}

if ($Agent -eq "mcp-json") {
    $localServer = (Join-Path $RepoRoot "server") -replace "\\", "/"
    Write-Host @"
Universal MCP config (works in Claude Desktop, Cursor, Windsurf, Cline, VS Code, Codex, OpenCode, etc.):

Option A - Zero-clone via GitHub (uvx):
{
  "mcpServers": {
    "desktop": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/lowdevco/system-operator#subdirectory=server",
        "system-operator-mcp"
      ]
    }
  }
}

Option B - Local clone (JSON):
{
  "mcpServers": {
    "desktop": {
      "command": "uv",
      "args": ["run", "--frozen", "--directory", "$localServer", "system-operator-mcp"]
    }
  }
}

Option C - Codex CLI (~/.codex/config.toml):
[mcp_servers.desktop]
command = "uv"
args = ["run", "--frozen", "--directory", "$localServer", "system-operator-mcp"]
startup_timeout_sec = 30
"@
    exit 0
}

if ($Agent -in @("codex", "cursor")) {
    $skillsRoot = if ($Agent -eq "codex") {
        Join-Path $env:USERPROFILE ".agents\skills"
    } else {
        Join-Path $env:USERPROFILE ".cursor\skills"
    }
    $skillDst = Join-Path $skillsRoot "system-operator"
    New-Item -ItemType Directory -Force -Path $skillsRoot | Out-Null
    if (Test-Path $skillDst) {
        Remove-Item -Recurse -Force $skillDst
    }
    Copy-Item -Recurse -Force (Join-Path $RepoRoot "skills\system-operator") $skillDst
    Write-Host "Installed System Operator skill for $Agent at $skillDst"
    if ($Agent -eq "codex") {
        $localServer = (Join-Path $RepoRoot "server") -replace "\\", "/"
        Write-Host @"
Next: Add this to %USERPROFILE%\.codex\config.toml:
[mcp_servers.desktop]
command = "uv"
args = ["run", "--frozen", "--directory", "$localServer", "system-operator-mcp"]
startup_timeout_sec = 30
"@
    } else {
        Write-Host "Next: Run '.\scripts\install-local.ps1 -Agent mcp-json' and add the MCP block to your $Agent config."
    }
    exit 0
}

$Target = switch ($Agent) {
    "antigravity" { Join-Path $env:USERPROFILE ".gemini\config\plugins\system-operator" }
    "claude"      { Join-Path $env:USERPROFILE ".claude\plugins\system-operator" }
    "gemini"      { Join-Path $env:USERPROFILE ".gemini\extensions\system-operator" }
}
$ParentDir = Split-Path -Parent $Target
$RepoRootNorm = [IO.Path]::GetFullPath($RepoRoot).TrimEnd('\', '/')
$TargetNorm = [IO.Path]::GetFullPath($Target).TrimEnd('\', '/')
$IsSameDir = $RepoRootNorm.Equals($TargetNorm, [StringComparison]::OrdinalIgnoreCase)

New-Item -ItemType Directory -Force -Path $ParentDir | Out-Null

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

    $rootFiles = switch ($Agent) {
        "antigravity" { @("plugin.json", "mcp_config.json", "README.md", "LICENSE") }
        "claude"      { @(".mcp.json", "AGENTS.md", "README.md", "LICENSE") }
        "gemini"      { @("gemini-extension.json", "GEMINI.md", "README.md", "LICENSE") }
    }
    foreach ($file in $rootFiles) {
        $src = Join-Path $RepoRoot $file
        if (Test-Path $src) {
            Copy-Item -Force $src (Join-Path $Target $file)
        }
    }

    $dirsToCopy = switch ($Agent) {
        "antigravity" { @("assets", "rules", "skills", "scripts") }
        "claude"      { @(".claude-plugin", "skills", "scripts") }
        "gemini"      { @("skills", "scripts") }
    }
    foreach ($dir in $dirsToCopy) {
        $src = Join-Path $RepoRoot $dir
        $dst = Join-Path $Target $dir
        if (Test-Path $dst) {
            Remove-Item -Recurse -Force $dst
        }
        if (Test-Path $src) {
            Copy-Item -Recurse -Force $src $dst
        }
    }

    Copy-ServerPayload -ServerDst $serverDst -LockChanged ([ref]$lockFilesChanged)
}

$hadVenv = Test-Path $venvDst
if (-not $SkipSync -and (-not $hadVenv -or $lockFilesChanged)) {
    Sync-ServerEnv -ServerDir $serverDst
}

Write-Host "Installed/updated System Operator ($Agent) at $Target"
if ($Agent -eq "antigravity") {
    Write-Host "Next: Open Antigravity Customizations > Installed to inspect or toggle 'System Operator'."
} elseif ($Agent -eq "claude") {
    Write-Host "Next: Enable or load the local plugin directory in Claude Code (--plugin-dir `"$Target`")."
} elseif ($Agent -eq "gemini") {
    Write-Host "Next: Restart Gemini CLI to load the 'system-operator' extension."
}
