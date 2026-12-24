<#
.SYNOPSIS
    Safe, idempotent updater for existing ai-memory-wiki installations on Windows.

.DESCRIPTION
    Pulls updates from Git without overwriting .env or personal vault notes,
    checks `_tools\.venv` directly against `uv.lock` (`uv sync --locked --check`)
    so missed or previously failed syncs are always repaired (stopping stale
    vault-scoped brain-mcp processes first to avoid Windows file locks),
    refreshes agent connectors/hooks idempotently, and verifies the installation
    with `brain doctor`.

.PARAMETER Ref
    Optional Git branch or release tag to update to (for example: v0.2.0 or main).
    Checking out a tag enters detached HEAD; pass `-Ref main` later to return to main.
    When omitted, fast-forwards the current branch with `git pull --ff-only`.

.PARAMETER ForceSync
    Run `uv sync --locked` even if `uv sync --locked --check` reports the environment
    already matches `uv.lock`.

.PARAMETER SkipConnect
    Skip refreshing agent MCP configs, skills, and hooks.

.PARAMETER SkipDoctor
    Skip running `brain doctor` at the end of the update.

.PARAMETER DryRun
    Preview planned update steps with zero mutations to Git, processes, .venv, or configs.

.EXAMPLE
    .\scripts\update.ps1

.EXAMPLE
    .\scripts\update.ps1 -DryRun

.EXAMPLE
    .\scripts\update.ps1 -Ref v0.2.0
#>
[CmdletBinding()]
param(
    [string]$Ref = "",
    [switch]$ForceSync,
    [switch]$SkipConnect,
    [switch]$SkipDoctor,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($Ref -and $Ref.StartsWith("-")) {
    throw "Invalid -Ref value '$Ref': refs must not start with '-'."
}

$VaultRoot = Split-Path -Parent $PSScriptRoot
$ToolsDir = Join-Path $VaultRoot "_tools"
$VenvDir = Join-Path $ToolsDir ".venv"

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-WarnNote {
    param([string]$Message)
    Write-Host "WARNING: $Message" -ForegroundColor Yellow
}

function Invoke-QuietCheck {
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )

    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = & $FilePath @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
    }
    return [PSCustomObject]@{
        ExitCode = $exitCode
        Output   = (@($output) -join "`n").Trim()
    }
}

function Update-SessionPath {
    $candidates = @()

    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($machinePath) { $candidates += ($machinePath -split ";") }
    if ($userPath) { $candidates += ($userPath -split ";") }

    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links")
        $wingetPackages = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
        if (Test-Path -LiteralPath $wingetPackages) {
            $uvPkgDirs = Get-ChildItem -LiteralPath $wingetPackages -Directory -Filter "astral-sh.uv*" -ErrorAction SilentlyContinue
            foreach ($dir in $uvPkgDirs) {
                $candidates += $dir.FullName
            }
        }
    }
    if ($env:USERPROFILE) {
        $candidates += (Join-Path $env:USERPROFILE ".local\bin")
        $candidates += (Join-Path $env:USERPROFILE ".cargo\bin")
    }

    $existing = @()
    if ($env:Path) { $existing = $env:Path -split ";" }

    $seen = @{}
    $merged = New-Object System.Collections.Generic.List[string]
    foreach ($entry in ($existing + $candidates)) {
        if (-not $entry) { continue }
        $trimmed = $entry.Trim()
        if (-not $trimmed) { continue }
        $key = $trimmed.TrimEnd("\").ToLowerInvariant()
        if (-not $seen.ContainsKey($key)) {
            $seen[$key] = $true
            $merged.Add($trimmed)
        }
    }
    $env:Path = ($merged -join ";")
}

function Get-HostProcessChain {
    param(
        [hashtable]$ProcById,
        [uint32]$StartParentId
    )

    $chain = New-Object System.Collections.Generic.List[string]
    $visited = @{}
    $curr = $StartParentId
    for ($depth = 0; $depth -lt 4; $depth++) {
        if ((-not $curr) -or $visited.ContainsKey($curr) -or (-not $ProcById.ContainsKey($curr))) {
            break
        }
        $visited[$curr] = $true
        $p = $ProcById[$curr]
        $chain.Add("$($p.Name) (PID $($p.ProcessId))")
        if ($p.Name -notin @("uv.exe", "brain-mcp.exe", "python.exe")) {
            break
        }
        $curr = $p.ParentProcessId
    }
    return ($chain -join " -> ")
}

function Stop-VaultMcpProcesses {
    param([string]$TargetVenvDir)

    $venvNorm = $TargetVenvDir.TrimEnd("\", "/")
    if (-not $venvNorm) {
        return
    }

    try {
        $allProcs = @(Get-CimInstance Win32_Process -ErrorAction Stop)
    } catch {
        Write-WarnNote "Could not inspect running processes before uv sync: $($_.Exception.Message)"
        return
    }

    $procById = @{}
    foreach ($p in $allProcs) {
        $procById[$p.ProcessId] = $p
    }

    $targets = @($allProcs | Where-Object {
        ($_.ProcessId -ne $PID) -and
        ($_.Name -in @("brain-mcp.exe", "python.exe")) -and
        ($_.CommandLine) -and
        ($_.CommandLine.IndexOf($venvNorm, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and
        (
            ($_.Name -ieq "brain-mcp.exe") -or
            ($_.CommandLine.IndexOf("brain-mcp", [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -or
            ($_.CommandLine.IndexOf("brain_wiki.mcp_server", [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
        )
    })

    $affectedHosts = New-Object System.Collections.Generic.List[string]
    foreach ($proc in $targets) {
        if (-not $proc) { continue }
        $chain = Get-HostProcessChain -ProcById $procById -StartParentId $proc.ParentProcessId
        $hostLabel = if ($chain) { " [host: $chain]" } else { "" }
        Write-Host "Stopping running MCP process (PID $($proc.ProcessId), $($proc.Name))$hostLabel so uv sync can update _tools\.venv..."
        if ($chain -and (-not $affectedHosts.Contains($chain))) {
            $affectedHosts.Add($chain)
        }
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
    if ($targets.Count -gt 0) {
        if ($affectedHosts.Count -gt 0) {
            Write-WarnNote "Affected agent host(s) whose MCP connection was stopped: $($affectedHosts -join '; '). Reload or restart them after the update."
        }
        Start-Sleep -Milliseconds 500
    }
}

Write-Host "ai-memory-wiki updater (Windows)"
Write-Host "Vault root: $VaultRoot"
if ($DryRun) {
    Write-Host "Mode: DRY RUN (no Git, process, .venv, or agent config mutations will be made)" -ForegroundColor Yellow
}

# Step 1: Verify git, uv, and clean tracked working tree
Write-Step "Step 1/6: Checking prerequisites and repository state"
$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if (-not $gitCmd) {
    throw "git is not installed or not on PATH."
}
Write-Host "git found: $($gitCmd.Source)"

Update-SessionPath
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) {
    throw "uv is not installed or not on PATH. Run .\scripts\setup.ps1 first."
}
Write-Host "uv found: $($uvCmd.Source)"

$repoCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "rev-parse", "--is-inside-work-tree")
if (($repoCheck.ExitCode -ne 0) -or ($repoCheck.Output -ne "true")) {
    throw "Not a Git repository: $VaultRoot"
}

$dirtyLines = @(& git -C $VaultRoot status --porcelain --untracked-files=no)
if ($LASTEXITCODE -ne 0) {
    throw "git status failed (exit code $LASTEXITCODE)."
}
$dirtyLines = @($dirtyLines | Where-Object { $_ -and $_.Trim().Length -gt 0 })
if ($dirtyLines.Count -gt 0) {
    Write-Host "Uncommitted changes detected in tracked files:" -ForegroundColor Red
    foreach ($line in $dirtyLines) {
        Write-Host "  $line"
    }
    $onlyObsidian = $true
    foreach ($line in $dirtyLines) {
        $rel = if ($line.Length -ge 3) { $line.Substring(3).Trim().Trim('"') } else { "" }
        if (-not $rel.StartsWith(".obsidian/")) {
            $onlyObsidian = $false
            break
        }
    }
    if ($onlyObsidian) {
        Write-Host "Tip: Obsidian updated local UI files. Run 'git checkout -- .obsidian/app.json .obsidian/graph.json' (or 'git stash push -- .obsidian/') and re-run this script." -ForegroundColor Yellow
    } else {
        Write-Host "Commit or stash your changes (for example: 'git stash') before updating." -ForegroundColor Yellow
    }
    exit 1
}

$OldHead = ("$(& git -C $VaultRoot rev-parse HEAD)").Trim()
if ($LASTEXITCODE -ne 0 -or (-not $OldHead)) {
    throw "Could not resolve current HEAD commit."
}

$CurrentBranch = ""
$branchCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "symbolic-ref", "--short", "-q", "HEAD")
if (($branchCheck.ExitCode -eq 0) -and $branchCheck.Output) {
    $CurrentBranch = $branchCheck.Output
}

if ((-not $Ref) -and (-not $CurrentBranch)) {
    throw "Repository is in detached HEAD state. Run '.\scripts\update.ps1 -Ref main' (or 'git switch main') to return to a branch, or pass -Ref <branch-or-tag>."
}

Write-Host "Current HEAD: $($OldHead.Substring(0, [Math]::Min(7, $OldHead.Length)))$(if ($CurrentBranch) { " ($CurrentBranch)" } else { " (detached)" })"

# Step 2: Fetch and update Git repository
Write-Step "Step 2/6: Fetching and applying Git updates"
$NewHead = $OldHead
$ChangedFiles = @()

if ($DryRun) {
    Write-Host "[dry-run] Would run: git -C `"$VaultRoot`" fetch --tags origin"
    if ($Ref) {
        Write-Host "[dry-run] Would switch/update to ref: $Ref"
    } else {
        Write-Host "[dry-run] Would run: git -C `"$VaultRoot`" pull --ff-only"
    }
} else {
    & git -C $VaultRoot fetch --tags origin
    if ($LASTEXITCODE -ne 0) {
        throw "git fetch --tags origin failed (exit code $LASTEXITCODE)."
    }

    if ($Ref) {
        $remoteBranchCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "show-ref", "--verify", "--quiet", "refs/remotes/origin/$Ref")
        if ($remoteBranchCheck.ExitCode -eq 0) {
            $localBranchCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "show-ref", "--verify", "--quiet", "refs/heads/$Ref")
            if ($localBranchCheck.ExitCode -eq 0) {
                & git -C $VaultRoot switch $Ref
                if ($LASTEXITCODE -ne 0) {
                    throw "git switch $Ref failed (exit code $LASTEXITCODE)."
                }
                & git -C $VaultRoot merge --ff-only "origin/$Ref"
                if ($LASTEXITCODE -ne 0) {
                    throw "git merge --ff-only origin/$Ref failed (exit code $LASTEXITCODE)."
                }
            } else {
                & git -C $VaultRoot switch -c $Ref --track "origin/$Ref"
                if ($LASTEXITCODE -ne 0) {
                    throw "git switch -c $Ref --track origin/$Ref failed (exit code $LASTEXITCODE)."
                }
            }
        } else {
            $commitCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "rev-parse", "--verify", "--quiet", "$Ref^{commit}")
            if ($commitCheck.ExitCode -ne 0) {
                throw "Git ref not found: '$Ref'."
            }
            & git -C $VaultRoot switch --detach $Ref
            if ($LASTEXITCODE -ne 0) {
                throw "git switch --detach $Ref failed (exit code $LASTEXITCODE)."
            }
            Write-Host "Checked out detached ref '$Ref'. Run '.\scripts\update.ps1 -Ref main' later to return to main." -ForegroundColor Yellow
        }
    } else {
        & git -C $VaultRoot pull --ff-only
        if ($LASTEXITCODE -ne 0) {
            throw "git pull --ff-only failed (exit code $LASTEXITCODE). If you have local commits, rebase or resolve them manually."
        }
    }

    $NewHead = ("$(& git -C $VaultRoot rev-parse HEAD)").Trim()
    if ($LASTEXITCODE -ne 0 -or (-not $NewHead)) {
        throw "Could not resolve updated HEAD commit."
    }
    if ($OldHead -ne $NewHead) {
        $diffOut = @(& git -C $VaultRoot diff --name-only $OldHead $NewHead)
        if ($LASTEXITCODE -ne 0) {
            throw "git diff --name-only failed (exit code $LASTEXITCODE)."
        }
        $ChangedFiles = @($diffOut | Where-Object { $_ -and $_.Trim().Length -gt 0 } | ForEach-Object { $_.Trim() })
        Write-Host "Updated: $($OldHead.Substring(0, [Math]::Min(7, $OldHead.Length))) -> $($NewHead.Substring(0, [Math]::Min(7, $NewHead.Length))) ($($ChangedFiles.Count) file(s) changed)"
    } else {
        Write-Host "Already up to date at $($NewHead.Substring(0, [Math]::Min(7, $NewHead.Length)))."
    }
}

# Step 3: Verify _tools/.venv against uv.lock and sync when outdated (or forced / missing)
Write-Step "Step 3/6: Checking Python environment (_tools/.venv)"
$venvMissing = -not (Test-Path -LiteralPath $VenvDir)

if ($DryRun) {
    if ($ForceSync -or $venvMissing) {
        Write-Host "[dry-run] Would stop stale vault brain-mcp processes (if any) and run in ${ToolsDir}: uv sync --locked"
    } else {
        Write-Host "[dry-run] Would check _tools/.venv with 'uv sync --locked --check' and run 'uv sync --locked' if outdated."
    }
} else {
    $needsSync = $ForceSync -or $venvMissing
    if (-not $needsSync) {
        $syncCheck = Invoke-QuietCheck -FilePath $uvCmd.Source -Arguments @("sync", "--locked", "--check", "--directory", $ToolsDir)
        if ($syncCheck.ExitCode -ne 0) {
            $needsSync = $true
        }
    }

    if ($needsSync) {
        Stop-VaultMcpProcesses -TargetVenvDir $VenvDir
        Push-Location $ToolsDir
        try {
            & uv sync --locked
            if ($LASTEXITCODE -ne 0) {
                throw "uv sync --locked failed (exit code $LASTEXITCODE). Re-run .\scripts\update.ps1 (or pass -ForceSync) to retry."
            }
        } finally {
            Pop-Location
        }
    } else {
        Write-Host "Python environment (_tools/.venv) already matches uv.lock; skipping uv sync."
    }
}

# Step 4: Idempotently refresh agent connectors and hooks
Write-Step "Step 4/6: Refreshing agent connectors and hooks"
if ($SkipConnect) {
    Write-Host "Skipping agent connector refresh (-SkipConnect specified)."
} elseif ($DryRun) {
    Write-Host "[dry-run] Would run: uv run --no-sync --directory `"$ToolsDir`" brain connect --auto"
    Write-Host "[dry-run] Would run: uv run --no-sync --directory `"$ToolsDir`" brain connect hermes"
} else {
    & uv run --no-sync --directory $ToolsDir brain connect --auto
    if ($LASTEXITCODE -ne 0) {
        throw "brain connect --auto failed (exit code $LASTEXITCODE). Fix the reported error and re-run .\scripts\update.ps1."
    }
    Write-Host "[hermes]"
    & uv run --no-sync --directory $ToolsDir brain connect hermes
    if ($LASTEXITCODE -ne 0) {
        throw "brain connect hermes failed (exit code $LASTEXITCODE). Fix the reported error and re-run .\scripts\update.ps1."
    }
}

# Step 5: Run environment self-check (brain doctor)
Write-Step "Step 5/6: Running environment self-check (brain doctor)"
$doctorExit = 0
if ($SkipDoctor) {
    Write-Host "Skipping brain doctor (-SkipDoctor specified)."
} elseif ($DryRun) {
    Write-Host "[dry-run] Would run: uv run --no-sync --directory `"$ToolsDir`" brain doctor"
} else {
    & uv run --no-sync --directory $ToolsDir brain doctor
    $doctorExit = $LASTEXITCODE
}

# Step 6: Summary
Write-Step "Step 6/6: Update summary"
if (-not $DryRun) {
    $verCheck = Invoke-QuietCheck -FilePath $uvCmd.Source -Arguments @("run", "--no-sync", "--directory", $ToolsDir, "brain", "--version")
    if (($verCheck.ExitCode -eq 0) -and $verCheck.Output) {
        Write-Host "Installed version: $($verCheck.Output)"
    }
}
Write-Host "Next step: Restart or reload any open AI agents (Claude Code, Antigravity, Kilo Code) so they pick up the latest MCP server code." -ForegroundColor Green

if ($doctorExit -ne 0) {
    Write-WarnNote "brain doctor reported one or more FAIL items (exit code $doctorExit). Review the output above."
    exit $doctorExit
}
