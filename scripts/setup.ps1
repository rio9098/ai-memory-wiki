<#
.SYNOPSIS
    Idempotent cross-platform bootstrap script for ai-memory-wiki on Windows.

.DESCRIPTION
    Performs 7 idempotent setup steps strictly relative to this script's parent
    directory (the vault root). Compatible with Windows PowerShell 5.1 and
    PowerShell 7+. Never overwrites an existing .env file.

.PARAMETER Provider
    LLM provider to configure in .env (only when creating .env).
    One of: ollama, openai, anthropic, gemini, none. Defaults to "ollama".

.PARAMETER BaseUrl
    Optional custom API base URL (e.g. OpenRouter, NVIDIA NIM, Groq, DeepSeek,
    LM Studio, or vLLM) written to BRAIN_LLM_BASE_URL when creating .env.

.PARAMETER SkipOllama
    Skip installing Ollama and pulling the target model.

.PARAMETER SkipConnect
    Skip running `brain connect --auto` and `brain connect hermes`.

.PARAMETER Model
    Model name to configure in .env (only when creating .env) and pull when
    using Ollama. Defaults per provider (ollama: "qwen3:8b", openai:
    "gpt-4o-mini", anthropic: "claude-3-5-haiku-latest", gemini:
    "gemini-2.5-flash", none: "").

.PARAMETER DryRun
    Preview planned actions with zero mutations to the system or .env.

.EXAMPLE
    .\scripts\setup.ps1

.EXAMPLE
    .\scripts\setup.ps1 -DryRun

.EXAMPLE
    .\scripts\setup.ps1 -Provider openai -BaseUrl https://openrouter.ai/api/v1 -Model openai/gpt-4o-mini

.EXAMPLE
    .\scripts\setup.ps1 -Provider none -SkipConnect

.EXAMPLE
    .\scripts\setup.ps1 -SkipOllama -SkipConnect -Model qwen3:4b
#>
[CmdletBinding()]
param(
    [ValidateSet("ollama", "openai", "anthropic", "gemini", "none")]
    [string]$Provider = "ollama",
    [string]$BaseUrl = "",
    [switch]$SkipOllama,
    [switch]$SkipConnect,
    [string]$Model = "",
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$EffectiveModel = $Model
if (-not $EffectiveModel) {
    switch ($Provider) {
        "ollama"    { $EffectiveModel = "qwen3:8b" }
        "openai"    { $EffectiveModel = "gpt-4o-mini" }
        "anthropic" { $EffectiveModel = "claude-3-5-haiku-latest" }
        "gemini"    { $EffectiveModel = "gemini-2.5-flash" }
        "none"      { $EffectiveModel = "" }
    }
}

$VaultRoot = Split-Path -Parent $PSScriptRoot
$ToolsDir = Join-Path $VaultRoot "_tools"
$EnvExample = Join-Path $VaultRoot ".env.example"
$EnvFile = Join-Path $VaultRoot ".env"
$VenvDir = Join-Path $ToolsDir ".venv"
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Write-WarnNote {
    param([string]$Message)
    Write-Host "WARNING: $Message" -ForegroundColor Yellow
}

function Update-SessionPath {
    $candidates = @()

    $machinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if ($machinePath) { $candidates += ($machinePath -split ";") }
    if ($userPath) { $candidates += ($userPath -split ";") }

    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links")
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Ollama")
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

function New-HexSecret {
    param([int]$ByteLength = 32)
    $bytes = New-Object byte[] $ByteLength
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    return [System.BitConverter]::ToString($bytes).Replace("-", "").ToLowerInvariant()
}

Write-Host "ai-memory-wiki bootstrap (Windows)"
Write-Host "Vault root: $VaultRoot"
if ($DryRun) {
    Write-Host "Mode: DRY RUN (no system or .env mutations will be made)" -ForegroundColor Yellow
}

# Step 1: Verify git and install uv if missing
Write-Step "Step 1/7: Checking git and uv"
if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "git is not installed or not on PATH. Install Git first (e.g. winget install --id=Git.Git -e --source winget --accept-source-agreements --accept-package-agreements) and re-run this script."
}
Write-Host "git found: $((Get-Command git).Source)"

Update-SessionPath
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uvCmd) {
    if ($DryRun) {
        Write-Host "[dry-run] Would run: winget install --id=astral-sh.uv -e --source winget --accept-source-agreements --accept-package-agreements"
    } else {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw "uv is not installed and winget is unavailable. Install uv manually from https://docs.astral.sh/uv/getting-started/installation/ and re-run this script."
        }
        Write-Host "Installing uv via winget (--source winget)..."
        & winget install --id=astral-sh.uv -e --source winget --accept-source-agreements --accept-package-agreements
        if ($LASTEXITCODE -ne 0) {
            throw "winget failed to install uv (exit code $LASTEXITCODE)."
        }
        Update-SessionPath
        $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
        if (-not $uvCmd) {
            throw "uv was installed, but is still not visible on PATH. Open a new terminal and re-run this script."
        }
    }
}
if ($uvCmd) {
    Write-Host "uv found: $($uvCmd.Source)"
}

# Step 2: Install Python 3.12 and sync dependencies in _tools
Write-Step "Step 2/7: Installing Python 3.12 and syncing _tools environment"
if ($DryRun) {
    Write-Host "[dry-run] Would run in ${ToolsDir}: uv python install 3.12"
    Write-Host "[dry-run] Would run in ${ToolsDir}: uv sync"
} else {
    Push-Location $ToolsDir
    try {
        & uv python install 3.12
        if ($LASTEXITCODE -ne 0) {
            throw "uv python install 3.12 failed (exit code $LASTEXITCODE)."
        }
        & uv sync
        if ($LASTEXITCODE -ne 0) {
            throw "uv sync failed (exit code $LASTEXITCODE)."
        }
    } finally {
        Pop-Location
    }
}

# Step 3: Initialize .env if absent (never overwrite existing .env)
Write-Step "Step 3/7: Checking .env configuration"
if (Test-Path -LiteralPath $EnvFile) {
    Write-Host ".env already exists at $EnvFile (leaving untouched)."
} elseif ($DryRun) {
    $modelNote = ""
    if ($Provider -eq "ollama") {
        $modelNote = ", set BRAIN_OLLAMA_MODEL=$EffectiveModel"
    } elseif ($EffectiveModel) {
        $modelNote = ", set BRAIN_LLM_MODEL=$EffectiveModel"
    }
    $baseNote = ""
    if (($Provider -ne "ollama") -and $BaseUrl) {
        $baseNote = ", set BRAIN_LLM_BASE_URL=$BaseUrl"
    }
    Write-Host "[dry-run] Would copy $EnvExample to $EnvFile, generate a 32-byte hex BRAIN_HTTP_TOKEN, set BRAIN_LLM_PROVIDER=$Provider$modelNote$baseNote, and write UTF-8 without BOM."
    if ($Provider -in @("openai", "anthropic", "gemini")) {
        Write-Host "[dry-run] Reminder: add BRAIN_LLM_API_KEY to $EnvFile (or export the provider API key env var) after setup."
    }
} else {
    if (-not (Test-Path -LiteralPath $EnvExample)) {
        throw "Template file not found: $EnvExample"
    }
    $rawLines = [System.IO.File]::ReadAllText($EnvExample, $Utf8NoBom) -split "\r?\n"
    $token = New-HexSecret -ByteLength 32
    $tokenSet = $false
    $providerSet = $false
    $ollamaModelSet = $false
    $llmModelSet = $false
    $llmBaseSet = $false
    $outLines = New-Object System.Collections.Generic.List[string]

    foreach ($line in $rawLines) {
        if ($line -match "^BRAIN_HTTP_TOKEN=") {
            $outLines.Add("BRAIN_HTTP_TOKEN=$token")
            $tokenSet = $true
        } elseif ($line -match "^BRAIN_LLM_PROVIDER=") {
            $outLines.Add("BRAIN_LLM_PROVIDER=$Provider")
            $providerSet = $true
        } elseif (($Provider -eq "ollama") -and ($line -match "^BRAIN_OLLAMA_MODEL=")) {
            $outLines.Add("BRAIN_OLLAMA_MODEL=$EffectiveModel")
            $ollamaModelSet = $true
        } elseif (($Provider -ne "ollama") -and (-not $llmModelSet) -and $EffectiveModel -and ($line -match "^(?:# )?BRAIN_LLM_MODEL=$")) {
            $outLines.Add("BRAIN_LLM_MODEL=$EffectiveModel")
            $llmModelSet = $true
        } elseif (($Provider -ne "ollama") -and (-not $llmBaseSet) -and $BaseUrl -and ($line -match "^(?:# )?BRAIN_LLM_BASE_URL=$")) {
            $outLines.Add("BRAIN_LLM_BASE_URL=$BaseUrl")
            $llmBaseSet = $true
        } else {
            $outLines.Add($line)
        }
    }
    if (-not $providerSet) {
        $outLines.Add("BRAIN_LLM_PROVIDER=$Provider")
    }
    if (($Provider -eq "ollama") -and (-not $ollamaModelSet)) {
        $outLines.Add("BRAIN_OLLAMA_MODEL=$EffectiveModel")
    }
    if (($Provider -ne "ollama") -and $EffectiveModel -and (-not $llmModelSet)) {
        $outLines.Add("BRAIN_LLM_MODEL=$EffectiveModel")
    }
    if (($Provider -ne "ollama") -and $BaseUrl -and (-not $llmBaseSet)) {
        $outLines.Add("BRAIN_LLM_BASE_URL=$BaseUrl")
    }
    if (-not $tokenSet) {
        $outLines.Add("BRAIN_HTTP_TOKEN=$token")
    }

    $content = ($outLines -join "`n").TrimEnd("`n") + "`n"
    [System.IO.File]::WriteAllText($EnvFile, $content, $Utf8NoBom)
    Write-Host "Created $EnvFile (UTF-8 without BOM, BRAIN_HTTP_TOKEN generated, BRAIN_LLM_PROVIDER=$Provider)."
    if ($Provider -in @("openai", "anthropic", "gemini")) {
        Write-Host "Reminder: add BRAIN_LLM_API_KEY to $EnvFile (or export the provider's API key env var) for cloud LLM calls." -ForegroundColor Yellow
    }
}

# Step 4: Install Ollama and pull model (only for provider=ollama unless skipped)
Write-Step "Step 4/7: Configuring LLM provider ($Provider)"
if ($Provider -ne "ollama") {
    Write-Host "Skipping Ollama setup (provider is '$Provider')."
    if ($Provider -eq "none") {
        Write-Host "Zero-LLM mode enabled: Tier 1 SQLite FTS5 & raw rescue fallback active."
    }
} elseif ($SkipOllama) {
    Write-Host "Skipping Ollama setup (-SkipOllama specified). Tier 1 FTS5 fallback remains active."
} else {
    $ollamaCmd = Get-Command ollama -ErrorAction SilentlyContinue
    if (-not $ollamaCmd) {
        if ($DryRun) {
            Write-Host "[dry-run] Would run: winget install --id=Ollama.Ollama -e --source winget --accept-source-agreements --accept-package-agreements"
        } elseif (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Write-WarnNote "ollama is not installed and winget is unavailable. Install Ollama from https://ollama.com/download/windows and run: ollama pull $EffectiveModel"
        } else {
            Write-Host "Installing Ollama via winget (--source winget)..."
            & winget install --id=Ollama.Ollama -e --source winget --accept-source-agreements --accept-package-agreements
            if ($LASTEXITCODE -ne 0) {
                Write-WarnNote "winget could not install Ollama (exit code $LASTEXITCODE). Continuing in Tier 1 fallback mode."
            } else {
                Update-SessionPath
                $ollamaCmd = Get-Command ollama -ErrorAction SilentlyContinue
            }
        }
    }

    if ($DryRun) {
        Write-Host "[dry-run] Would run: ollama pull $EffectiveModel"
    } elseif ($ollamaCmd) {
        Write-Host "Pulling Ollama model '$EffectiveModel'..."
        & ollama pull $EffectiveModel
        if ($LASTEXITCODE -ne 0) {
            Write-WarnNote "Could not pull '$EffectiveModel' (exit code $LASTEXITCODE). Make sure the Ollama app or 'ollama serve' is running, then run: ollama pull $EffectiveModel"
        }
    } else {
        Write-WarnNote "Ollama command not found on PATH yet. Start Ollama after restarting your terminal and run: ollama pull $EffectiveModel"
    }
}

# Step 5: Rebuild Tier 1 and Tier 2 indexes
Write-Step "Step 5/7: Rebuilding wiki indexes (brain reindex)"
if ($DryRun) {
    Write-Host "[dry-run] Would run: uv run --directory `"$ToolsDir`" brain reindex"
} else {
    & uv run --directory $ToolsDir brain reindex
    if ($LASTEXITCODE -ne 0) {
        Write-WarnNote "brain reindex exited with code $LASTEXITCODE. If Ollama is offline or skipped, Tier 1 FTS5 search remains available."
    }
}

# Step 6: Connect installed agents and refresh local Hermes snippets
Write-Step "Step 6/7: Connecting AI agents and refreshing Hermes snippets"
if ($SkipConnect) {
    Write-Host "Skipping agent connection (-SkipConnect specified)."
} elseif ($DryRun) {
    if ($uvCmd -and (Test-Path -LiteralPath $VenvDir)) {
        Write-Host "[dry-run] Previewing agent connections:"
        & uv run --no-sync --directory $ToolsDir brain connect --auto --dry-run
        Write-Host "[hermes]"
        & uv run --no-sync --directory $ToolsDir brain connect hermes --dry-run
    } else {
        Write-Host "[dry-run] Would run: uv run --directory `"$ToolsDir`" brain connect --auto --dry-run"
        Write-Host "[dry-run] Would run: uv run --directory `"$ToolsDir`" brain connect hermes --dry-run"
    }
} else {
    & uv run --directory $ToolsDir brain connect --auto
    if ($LASTEXITCODE -ne 0) {
        Write-WarnNote "brain connect --auto exited with code $LASTEXITCODE."
    }
    Write-Host "[hermes]"
    & uv run --directory $ToolsDir brain connect hermes
    if ($LASTEXITCODE -ne 0) {
        Write-WarnNote "brain connect hermes exited with code $LASTEXITCODE."
    }
}

# Step 7: Run brain doctor and remind user to open Obsidian
Write-Step "Step 7/7: Running environment self-check (brain doctor)"
$doctorExit = 0
if ($DryRun) {
    Write-Host "[dry-run] Would run: uv run --directory `"$ToolsDir`" brain doctor"
} else {
    & uv run --directory $ToolsDir brain doctor
    $doctorExit = $LASTEXITCODE
}

Write-Host ""
Write-Host "Next step: Open Obsidian -> 'Open folder as vault' -> select:" -ForegroundColor Green
Write-Host "  $VaultRoot" -ForegroundColor Green

if ($doctorExit -ne 0) {
    Write-WarnNote "brain doctor reported one or more FAIL items (exit code $doctorExit). Review the output above."
    exit $doctorExit
}
