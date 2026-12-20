# Setup Upstream Collectors & Local Archive Workspace
# Fetches verified upstream dependencies into git-ignored local paths.
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\setup_upstreams.ps1
#   powershell -ExecutionPolicy Bypass -File .\setup_upstreams.ps1 -IncludeCursor

param(
    [switch]$IncludeCursor
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

function Ensure-UpstreamRepo {
    param(
        [string]$Name,
        [string]$Url,
        [string]$Commit,
        [string]$DestRelPath
    )
    $dest = Join-Path $RepoRoot $DestRelPath
    if (Test-Path $dest) {
        Write-Host "[SKIP] $Name already exists at $DestRelPath"
        return
    }
    Write-Host "[CLONE] $Name -> $DestRelPath"
    git clone $Url $dest
    if ($LASTEXITCODE -ne 0) { throw "Failed to clone $Name from $Url" }
    Push-Location $dest
    try {
        git checkout $Commit
        if ($LASTEXITCODE -ne 0) { throw "Failed to checkout $Commit for $Name" }
    } finally {
        Pop-Location
    }
}

# 1. Codex parser (Apache-2.0)
Ensure-UpstreamRepo `
    -Name "codex-session-export (Apache-2.0)" `
    -Url "https://github.com/MeXenon/codex-session-export.git" `
    -Commit "98200a7df23682807b0caea0f9bf8a4147961873" `
    -DestRelPath "01_collector\CodexSessionExport"

# 2. Optional Cursor parser (GNU AGPL-3.0)
if ($IncludeCursor) {
    Write-Host "[INFO] Fetching optional cursor-chronicle (licensed under GNU AGPL-3.0)..."
    Ensure-UpstreamRepo `
        -Name "cursor-chronicle (GNU AGPL-3.0)" `
        -Url "https://github.com/mikhailsal/cursor-chronicle.git" `
        -Commit "66f8f17f4241796a65003507837a5af43ca4fe75" `
        -DestRelPath "01_collector\Cursor"
} else {
    Write-Host "[INFO] Skipped cursor-chronicle (AGPL-3.0). Re-run with -IncludeCursor if you need Cursor collection."
}

# 3. Ensure local private storage directory exists
$storage = Join-Path $RepoRoot "02_storage"
if (-not (Test-Path $storage)) {
    New-Item -ItemType Directory -Force -Path (Join-Path $storage "sessions") | Out-Null
    Write-Host "[INIT] Created local archive directory at 02_storage/ (git-ignored; initialize your own private git repo inside it)."
} else {
    Write-Host "[SKIP] 02_storage already exists."
}

Write-Host ""
Write-Host "Setup complete. Next steps:"
Write-Host "  1. Install optional Python dependencies into temp/tools/ per 01_collector/README.md"
Write-Host "  2. Run a collector dry-run, e.g.: 01_collector\scripts\export_codex.bat --dry-run"
Write-Host "  3. Build local FTS5 index: python 03_retrieval/AIrecall/airecall.py build"
