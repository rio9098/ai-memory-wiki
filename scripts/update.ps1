<#
.SYNOPSIS
    Safe, idempotent updater for existing ai-memory-wiki installations on Windows.

.DESCRIPTION
    Defaults to upgrading to the latest compatible stable release tag (vX.Y.Z)
    without overwriting .env, personal vault notes, or unpushed local commits,
    checks `_tools\.venv` directly against `uv.lock` (`uv sync --locked --check`)
    so missed or previously failed syncs are always repaired (stopping stale
    vault-scoped brain-mcp processes first to avoid Windows file locks),
    refreshes agent connectors/hooks idempotently, and verifies the installation
    with `brain doctor`.

.PARAMETER Ref
    Optional Git release tag or branch to update to (for example: v1.1.0, v2.0.0, or main).
    When omitted, upgrades to the latest stable release tag (vX.Y.Z) within your current
    major version and warns if a newer major release is available.
    Pass `-Ref v2.0.0` explicitly to cross a major version boundary, `-Ref v1.0.0` to roll
    back, or `-Ref main` to track the development branch.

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
    .\scripts\update.ps1 -Ref v1.1.0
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
$ReleasesBaseUrl = "https://github.com/rio9098/ai-memory-wiki/releases/tag"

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

function Parse-SemVer {
    param([string]$Raw)

    if (-not $Raw) { return $null }
    $s = $Raw.Trim()
    if ($s.StartsWith("v")) {
        $s = $s.Substring(1)
    }

    if ($s -match '^([0-9]+)\.([0-9]+)\.([0-9]+)$') {
        return [PSCustomObject]@{
            Raw          = "v$($Matches[1]).$($Matches[2]).$($Matches[3])"
            Major        = [int]$Matches[1]
            Minor        = [int]$Matches[2]
            Patch        = [int]$Matches[3]
            IsStable     = $true
            Prerelease   = ""
        }
    }
    if ($s -match '^([0-9]+)\.([0-9]+)\.([0-9]+)-([0-9A-Za-z.-]+)$') {
        return [PSCustomObject]@{
            Raw          = "v$($Matches[1]).$($Matches[2]).$($Matches[3])-$($Matches[4])"
            Major        = [int]$Matches[1]
            Minor        = [int]$Matches[2]
            Patch        = [int]$Matches[3]
            IsStable     = $false
            Prerelease   = $Matches[4]
        }
    }
    if ($s -match '^([0-9]+)\.([0-9]+)\.([0-9]+)(a|b|rc)([0-9]+)$') {
        $maj = [int]$Matches[1]
        $min = [int]$Matches[2]
        $pat = [int]$Matches[3]
        $kind = $Matches[4]
        $num = $Matches[5]
        $preLabel = switch ($kind) {
            "a" { "alpha.$num" }
            "b" { "beta.$num" }
            default { "rc.$num" }
        }
        return [PSCustomObject]@{
            Raw          = "v$maj.$min.$pat-$preLabel"
            Major        = $maj
            Minor        = $min
            Patch        = $pat
            IsStable     = $false
            Prerelease   = $preLabel
        }
    }
    return $null
}

function Compare-Prerelease {
    param(
        [string]$A,
        [string]$B
    )

    if ($A -eq $B) { return 0 }
    $aParts = @($A -split '\.')
    $bParts = @($B -split '\.')
    $maxLen = [Math]::Max($aParts.Count, $bParts.Count)

    for ($i = 0; $i -lt $maxLen; $i++) {
        if ($i -ge $aParts.Count) { return -1 }
        if ($i -ge $bParts.Count) { return 1 }
        $ap = $aParts[$i]
        $bp = $bParts[$i]
        if ($ap -eq $bp) { continue }

        $aNum = $ap -match '^[0-9]+$'
        $bNum = $bp -match '^[0-9]+$'
        if ($aNum -and $bNum) {
            $ai = [int64]$ap
            $bi = [int64]$bp
            if ($ai -ne $bi) { return $(if ($ai -gt $bi) { 1 } else { -1 }) }
        } elseif ($aNum) {
            return -1
        } elseif ($bNum) {
            return 1
        } else {
            return [System.StringComparer]::Ordinal.Compare($ap, $bp)
        }
    }
    return 0
}

function Compare-SemVer {
    param(
        [PSCustomObject]$A,
        [PSCustomObject]$B
    )

    if ($A.Major -ne $B.Major) { return $(if ($A.Major -gt $B.Major) { 1 } else { -1 }) }
    if ($A.Minor -ne $B.Minor) { return $(if ($A.Minor -gt $B.Minor) { 1 } else { -1 }) }
    if ($A.Patch -ne $B.Patch) { return $(if ($A.Patch -gt $B.Patch) { 1 } else { -1 }) }
    if ($A.IsStable -ne $B.IsStable) { return $(if ($A.IsStable) { 1 } else { -1 }) }
    return (Compare-Prerelease -A $A.Prerelease -B $B.Prerelease)
}

function Assert-NoUnpushedLocalCommits {
    param([string]$GitExe)

    $errFile = [System.IO.Path]::GetTempFileName()
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $stdoutLines = & $GitExe -C $VaultRoot rev-list --count HEAD --not --remotes=origin --tags 2>$errFile
        $exitCode = $LASTEXITCODE
        $stderrText = (Get-Content -LiteralPath $errFile -Raw -ErrorAction SilentlyContinue)
    } finally {
        $ErrorActionPreference = $prevEap
        Remove-Item -LiteralPath $errFile -Force -ErrorAction SilentlyContinue
    }

    $stdoutText = (@($stdoutLines) -join "`n").Trim()
    $stderrClean = if ($stderrText) { $stderrText.Trim() } else { "" }

    if ($exitCode -ne 0 -or (-not ($stdoutText -match '^[0-9]+$'))) {
        $detail = if ($stderrClean) { $stderrClean } else { $stdoutText }
        throw "Failed to verify unpushed local commits via 'git rev-list' (exit code $exitCode): $detail. Refusing to detach HEAD without confirming no local commits would be hidden."
    }
    $aheadCount = [int]$stdoutText
    if ($aheadCount -gt 0) {
        throw "$aheadCount local commit(s) exist on HEAD that are not on origin or any release tag. Detaching to a release tag would hide those local commits (for example, Private Sync Mode 'brain snapshot' commits). Push or branch your local commits first, or merge updates manually via git."
    }
}

function Get-InstalledSemVer {
    param([string]$GitExe)

    $best = $null
    $tagCheck = Invoke-QuietCheck -FilePath $GitExe -Arguments @("-C", $VaultRoot, "tag", "--points-at", "HEAD")
    if ($tagCheck.ExitCode -eq 0 -and $tagCheck.Output) {
        foreach ($line in ($tagCheck.Output -split "\r?\n")) {
            $tag = $line.Trim()
            if (-not $tag -or (-not $tag.StartsWith("v"))) { continue }
            $parsed = Parse-SemVer -Raw $tag
            if ($null -ne $parsed) {
                if (($null -eq $best) -or ((Compare-SemVer -A $parsed -B $best) -gt 0)) {
                    $best = $parsed
                }
            }
        }
    }
    if ($null -ne $best) {
        return $best
    }

    $pyprojectPath = Join-Path $ToolsDir "pyproject.toml"
    if (Test-Path -LiteralPath $pyprojectPath) {
        $inProject = $false
        foreach ($line in (Get-Content -LiteralPath $pyprojectPath -ErrorAction SilentlyContinue)) {
            if ($line -match '^\[([A-Za-z0-9_.-]+)\]') {
                $inProject = ($Matches[1] -eq "project")
            } elseif ($inProject -and ($line -match '^\s*version\s*=\s*"([^"]+)"')) {
                $matchedVer = $Matches[1]
                $parsed = Parse-SemVer -Raw $matchedVer
                if ($null -ne $parsed) {
                    return $parsed
                }
            }
        }
    }

    return (Parse-SemVer -Raw "0.0.0")
}

function Resolve-DefaultReleaseTag {
    param(
        [string]$GitExe,
        [PSCustomObject]$Installed,
        [switch]$AllowNoTags
    )

    $tagListCheck = Invoke-QuietCheck -FilePath $GitExe -Arguments @("-C", $VaultRoot, "tag", "-l")
    $overallLatest = $null
    $v1Latest = $null
    $sameMajorLatest = $null

    if ($tagListCheck.ExitCode -eq 0 -and $tagListCheck.Output) {
        foreach ($line in ($tagListCheck.Output -split "\r?\n")) {
            $tag = $line.Trim()
            if (-not $tag) { continue }
            if ($tag -match '^v([0-9]+)\.([0-9]+)\.([0-9]+)$') {
                $parsed = Parse-SemVer -Raw $tag
                if ($null -eq $parsed) { continue }

                if (($null -eq $overallLatest) -or ((Compare-SemVer -A $parsed -B $overallLatest) -gt 0)) {
                    $overallLatest = $parsed
                }
                if ($parsed.Major -eq 1) {
                    if (($null -eq $v1Latest) -or ((Compare-SemVer -A $parsed -B $v1Latest) -gt 0)) {
                        $v1Latest = $parsed
                    }
                }
                if ($parsed.Major -eq $Installed.Major) {
                    if (($null -eq $sameMajorLatest) -or ((Compare-SemVer -A $parsed -B $sameMajorLatest) -gt 0)) {
                        $sameMajorLatest = $parsed
                    }
                }
            }
        }
    }

    if ($null -eq $overallLatest) {
        if ($AllowNoTags) {
            return [PSCustomObject]@{
                TargetTag     = ""
                NewerMajorTag = ""
            }
        }
        throw "No stable release tags (vX.Y.Z) found on origin. Pass '-Ref main' if you want to track the development branch instead."
    }

    $target = $null
    if ($Installed.Major -eq 0) {
        if ($null -ne $v1Latest) {
            $target = $v1Latest
        } else {
            $target = $overallLatest
        }
    } elseif ($null -ne $sameMajorLatest) {
        $target = $sameMajorLatest
    } else {
        $target = $overallLatest
    }

    if ((Compare-SemVer -A $Installed -B $target) -gt 0) {
        throw "Installed version ($($Installed.Raw)) is newer than target stable release ($($target.Raw)). Refusing to downgrade automatically. Pass '-Ref $($target.Raw)' explicitly if you want to switch."
    }

    $newerMajorTag = ""
    if ($overallLatest.Major -gt $target.Major) {
        $newerMajorTag = $overallLatest.Raw
    }

    return [PSCustomObject]@{
        TargetTag     = $target.Raw
        NewerMajorTag = $newerMajorTag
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
$InstalledSemVer = Get-InstalledSemVer -GitExe $gitCmd.Source

Write-Host "Current HEAD: $($OldHead.Substring(0, [Math]::Min(7, $OldHead.Length)))$(if ($CurrentBranch) { " ($CurrentBranch, version $($InstalledSemVer.Raw))" } else { " (detached, version $($InstalledSemVer.Raw))" })"

# Step 2: Fetch and update Git repository
Write-Step "Step 2/6: Fetching and applying Git updates"
$NewHead = $OldHead
$ChangedFiles = @()
$NewerMajorTag = ""

if ($DryRun) {
    Write-Host "[dry-run] Would run: git -C `"$VaultRoot`" fetch --tags origin"
    if ($Ref) {
        $remoteBranchCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "show-ref", "--verify", "--quiet", "refs/remotes/origin/$Ref")
        if ($remoteBranchCheck.ExitCode -eq 0) {
            Write-Host "[dry-run] Would switch/update to development branch: $Ref"
        } else {
            Assert-NoUnpushedLocalCommits -GitExe $gitCmd.Source
            $commitCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "rev-parse", "--verify", "--quiet", "$Ref^{commit}")
            if ($commitCheck.ExitCode -eq 0) {
                Write-Host "[dry-run] Would check out version ref '$Ref' (detached HEAD)."
            } else {
                Write-Host "[dry-run] Note: Ref '$Ref' is not cached locally yet (tags/refs may not have been fetched from origin); a live run will fetch before checking it out."
            }
        }
    } else {
        Assert-NoUnpushedLocalCommits -GitExe $gitCmd.Source
        $resolved = Resolve-DefaultReleaseTag -GitExe $gitCmd.Source -Installed $InstalledSemVer -AllowNoTags
        $targetTag = $resolved.TargetTag
        $NewerMajorTag = $resolved.NewerMajorTag

        if (-not $targetTag) {
            Write-Host "[dry-run] Note: No stable release tags (vX.Y.Z) found locally (tags may not have been fetched from origin yet). A live run will fetch tags and check out the latest compatible release."
        } else {
            $targetCommitCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "rev-parse", "--verify", "$targetTag^{commit}")
            if ($targetCommitCheck.ExitCode -ne 0 -or (-not $targetCommitCheck.Output)) {
                throw "Could not resolve commit for release tag '$targetTag'."
            }
            $targetCommit = $targetCommitCheck.Output
            if ($OldHead -eq $targetCommit) {
                Write-Host "[dry-run] Already on latest local compatible release: $targetTag ($($targetCommit.Substring(0, [Math]::Min(7, $targetCommit.Length))))."
            } else {
                $aheadCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "merge-base", "--is-ancestor", $targetCommit, $OldHead)
                if ($aheadCheck.ExitCode -eq 0) {
                    throw "Current HEAD ($($OldHead.Substring(0, [Math]::Min(7, $OldHead.Length)))) is already ahead of release $targetTag ($($targetCommit.Substring(0, [Math]::Min(7, $targetCommit.Length)))). Refusing to downgrade automatically. Pass '-Ref $targetTag' to switch to the release explicitly, or '-Ref main' to stay on main."
                }
                Write-Host "[dry-run] Would check out release $targetTag ($($targetCommit.Substring(0, [Math]::Min(7, $targetCommit.Length))), detached HEAD) based on local tags."
            }
            if ($NewerMajorTag) {
                Write-WarnNote "A new major release ($NewerMajorTag) is available and may include breaking changes."
                Write-WarnNote "Review release notes at $ReleasesBaseUrl/$NewerMajorTag, then upgrade explicitly with: .\scripts\update.ps1 -Ref $NewerMajorTag"
            }
        }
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
            Write-Host "Note: Tracking development branch '$Ref' rather than a pinned release tag." -ForegroundColor Yellow
        } else {
            Assert-NoUnpushedLocalCommits -GitExe $gitCmd.Source
            $commitCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "rev-parse", "--verify", "--quiet", "$Ref^{commit}")
            if ($commitCheck.ExitCode -ne 0) {
                throw "Git ref not found: '$Ref'."
            }
            & git -C $VaultRoot switch --detach $Ref
            if ($LASTEXITCODE -ne 0) {
                throw "git switch --detach $Ref failed (exit code $LASTEXITCODE)."
            }
            Write-Host "Checked out version ref '$Ref' (detached HEAD)." -ForegroundColor Yellow
        }
    } else {
        Assert-NoUnpushedLocalCommits -GitExe $gitCmd.Source
        $resolved = Resolve-DefaultReleaseTag -GitExe $gitCmd.Source -Installed $InstalledSemVer
        $targetTag = $resolved.TargetTag
        $NewerMajorTag = $resolved.NewerMajorTag

        $targetCommitCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "rev-parse", "--verify", "$targetTag^{commit}")
        if ($targetCommitCheck.ExitCode -ne 0 -or (-not $targetCommitCheck.Output)) {
            throw "Could not resolve commit for release tag '$targetTag'."
        }
        $targetCommit = $targetCommitCheck.Output
        if ($OldHead -eq $targetCommit) {
            Write-Host "Already on latest compatible release: $targetTag ($($targetCommit.Substring(0, [Math]::Min(7, $targetCommit.Length))))."
        } else {
            $aheadCheck = Invoke-QuietCheck -FilePath $gitCmd.Source -Arguments @("-C", $VaultRoot, "merge-base", "--is-ancestor", $targetCommit, $OldHead)
            if ($aheadCheck.ExitCode -eq 0) {
                throw "Current HEAD ($($OldHead.Substring(0, [Math]::Min(7, $OldHead.Length)))) is already ahead of release $targetTag ($($targetCommit.Substring(0, [Math]::Min(7, $targetCommit.Length)))). Refusing to downgrade automatically. Pass '-Ref $targetTag' to switch to the release explicitly, or '-Ref main' to stay on main."
            }
            & git -C $VaultRoot switch --detach $targetTag
            if ($LASTEXITCODE -ne 0) {
                throw "git switch --detach $targetTag failed (exit code $LASTEXITCODE)."
            }
            Write-Host "Checked out release $targetTag (detached HEAD)." -ForegroundColor Green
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

    if ($NewerMajorTag) {
        Write-WarnNote "A new major release ($NewerMajorTag) is available and may include breaking changes."
        Write-WarnNote "Review release notes at $ReleasesBaseUrl/$NewerMajorTag, then upgrade explicitly with: .\scripts\update.ps1 -Ref $NewerMajorTag"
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
