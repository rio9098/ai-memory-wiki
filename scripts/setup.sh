#!/usr/bin/env bash
set -euo pipefail

# Idempotent cross-platform bootstrap script for ai-memory-wiki (macOS & Linux).
# Resolves the vault root strictly relative to this script's location and never
# overwrites an existing .env file.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VAULT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TOOLS_DIR="${VAULT_ROOT}/_tools"
ENV_EXAMPLE="${VAULT_ROOT}/.env.example"
ENV_FILE="${VAULT_ROOT}/.env"
VENV_DIR="${TOOLS_DIR}/.venv"

SKIP_OLLAMA=0
SKIP_CONNECT=0
DRY_RUN=0
PROVIDER="ollama"
BASE_URL=""
MODEL=""

usage() {
    cat <<'EOF'
Usage: ./scripts/setup.sh [options]

Options:
  --provider <name>  LLM provider: ollama | openai | anthropic | gemini | none (default: ollama).
  --base-url <url>   Optional custom API base URL written to BRAIN_LLM_BASE_URL when creating .env.
  --skip-ollama      Skip installing Ollama and pulling the target model.
  --skip-connect     Skip running `brain connect --auto` and `brain connect hermes`.
  --model <name>     Model to configure in .env (when creating .env) and pull for Ollama
                     (defaults to qwen3:8b for ollama; for non-ollama providers, omitting
                     --model leaves BRAIN_LLM_MODEL blank so config.py defaults apply:
                     openai=gpt-5.4-mini, anthropic=claude-haiku-5-5,
                     gemini=gemini-3.8-flash, none="").
  --dry-run          Preview planned actions with zero mutations to the system or .env.
  -h, --help         Show this help message and exit.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --provider)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Error: --provider requires a value (ollama|openai|anthropic|gemini|none)." >&2
                exit 2
            fi
            PROVIDER="$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')"
            shift 2
            ;;
        --provider=*)
            PROVIDER="$(printf '%s' "${1#*=}" | tr '[:upper:]' '[:lower:]')"
            if [[ -z "${PROVIDER}" ]]; then
                echo "Error: --provider requires a value (ollama|openai|anthropic|gemini|none)." >&2
                exit 2
            fi
            shift
            ;;
        --base-url)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Error: --base-url requires a non-empty URL." >&2
                exit 2
            fi
            BASE_URL="$2"
            shift 2
            ;;
        --base-url=*)
            BASE_URL="${1#*=}"
            if [[ -z "${BASE_URL}" ]]; then
                echo "Error: --base-url requires a non-empty URL." >&2
                exit 2
            fi
            shift
            ;;
        --skip-ollama)
            SKIP_OLLAMA=1
            shift
            ;;
        --skip-connect)
            SKIP_CONNECT=1
            shift
            ;;
        --model)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Error: --model requires a non-empty model name." >&2
                exit 2
            fi
            MODEL="$2"
            shift 2
            ;;
        --model=*)
            MODEL="${1#*=}"
            if [[ -z "${MODEL}" ]]; then
                echo "Error: --model requires a non-empty model name." >&2
                exit 2
            fi
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Error: Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

case "${PROVIDER}" in
    ollama|openai|anthropic|gemini|none)
        ;;
    *)
        echo "Error: Unknown --provider '${PROVIDER}'. Expected one of: ollama, openai, anthropic, gemini, none." >&2
        exit 2
        ;;
esac

if [[ -z "${MODEL}" && "${PROVIDER}" == "ollama" ]]; then
    MODEL="qwen3:8b"
fi

log_step() {
    printf '\n==> %s\n' "$1"
}

warn() {
    printf 'WARNING: %s\n' "$1" >&2
}

refresh_path() {
    local extra=""
    for dir in "$HOME/.local/bin" "$HOME/.cargo/bin" "/opt/homebrew/bin" "/usr/local/bin"; do
        if [[ -d "${dir}" && ":${PATH}:" != *":${dir}:"* ]]; then
            extra="${extra:+${extra}:}${dir}"
        fi
    done
    if [[ -n "${extra}" ]]; then
        export PATH="${extra}:${PATH}"
    fi
}

generate_hex_token() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 32
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import secrets; print(secrets.token_hex(32))'
    else
        uv run --directory "${TOOLS_DIR}" python -c 'import secrets; print(secrets.token_hex(32))'
    fi
}

write_env_file() {
    local token
    token="$(generate_hex_token)"
    local py_bin
    if command -v python3 >/dev/null 2>&1; then
        py_bin="$(command -v python3)"
    else
        py_bin="${VENV_DIR}/bin/python"
    fi

    (
        umask 077
        BRAIN_SETUP_EXAMPLE="${ENV_EXAMPLE}" \
        BRAIN_SETUP_TARGET="${ENV_FILE}" \
        BRAIN_SETUP_TOKEN="${token}" \
        BRAIN_SETUP_PROVIDER="${PROVIDER}" \
        BRAIN_SETUP_BASE_URL="${BASE_URL}" \
        BRAIN_SETUP_MODEL="${MODEL}" \
        "${py_bin}" - <<'PY'
import os
import re
from pathlib import Path

example_path = Path(os.environ["BRAIN_SETUP_EXAMPLE"])
target_path = Path(os.environ["BRAIN_SETUP_TARGET"])
token = os.environ["BRAIN_SETUP_TOKEN"].strip()
provider = os.environ["BRAIN_SETUP_PROVIDER"].strip().lower()
base_url = os.environ["BRAIN_SETUP_BASE_URL"].strip()
model = os.environ["BRAIN_SETUP_MODEL"].strip()

lines = example_path.read_text(encoding="utf-8-sig").splitlines()
out = []
token_set = False
provider_set = False
ollama_model_set = False
llm_model_set = False
llm_base_set = False

for line in lines:
    if line.startswith("BRAIN_HTTP_TOKEN="):
        out.append(f"BRAIN_HTTP_TOKEN={token}")
        token_set = True
    elif line.startswith("BRAIN_LLM_PROVIDER="):
        out.append(f"BRAIN_LLM_PROVIDER={provider}")
        provider_set = True
    elif provider == "ollama" and line.startswith("BRAIN_OLLAMA_MODEL="):
        out.append(f"BRAIN_OLLAMA_MODEL={model}")
        ollama_model_set = True
    elif provider != "ollama" and not llm_model_set and model and re.match(r"^(?:# )?BRAIN_LLM_MODEL=$", line):
        out.append(f"BRAIN_LLM_MODEL={model}")
        llm_model_set = True
    elif provider != "ollama" and not llm_base_set and base_url and re.match(r"^(?:# )?BRAIN_LLM_BASE_URL=$", line):
        out.append(f"BRAIN_LLM_BASE_URL={base_url}")
        llm_base_set = True
    else:
        out.append(line)

if not provider_set:
    out.append(f"BRAIN_LLM_PROVIDER={provider}")
if provider == "ollama" and not ollama_model_set:
    out.append(f"BRAIN_OLLAMA_MODEL={model}")
if provider != "ollama" and model and not llm_model_set:
    out.append(f"BRAIN_LLM_MODEL={model}")
if provider != "ollama" and base_url and not llm_base_set:
    out.append(f"BRAIN_LLM_BASE_URL={base_url}")
if not token_set:
    out.append(f"BRAIN_HTTP_TOKEN={token}")

target_path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")
PY
    )
    chmod 600 "${ENV_FILE}" 2>/dev/null || true
}

echo "ai-memory-wiki bootstrap ($(uname -s))"
echo "Vault root: ${VAULT_ROOT}"
if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "Mode: DRY RUN (no system or .env mutations will be made)"
fi

# Step 1: Verify git and install uv if missing
log_step "Step 1/7: Checking git and uv"
if ! command -v git >/dev/null 2>&1; then
    echo "Error: git is not installed or not on PATH. Install git and re-run this script." >&2
    exit 1
fi
echo "git found: $(command -v git)"

refresh_path
if ! command -v uv >/dev/null 2>&1; then
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        echo "[dry-run] Would run: curl -LsSf https://astral.sh/uv/install.sh | sh"
    else
        echo "Installing uv..."
        curl -LsSf https://astral.sh/uv/install.sh | sh
        refresh_path
        if ! command -v uv >/dev/null 2>&1; then
            echo "Error: uv was installed, but is still not on PATH. Add \$HOME/.local/bin to PATH and re-run." >&2
            exit 1
        fi
    fi
fi
if command -v uv >/dev/null 2>&1; then
    echo "uv found: $(command -v uv)"
fi

# Step 2: Install Python 3.12 and sync dependencies in _tools
log_step "Step 2/7: Installing Python 3.12 and syncing _tools environment"
if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would run in ${TOOLS_DIR}: uv python install 3.12"
    echo "[dry-run] Would run in ${TOOLS_DIR}: uv sync"
else
    (
        cd "${TOOLS_DIR}"
        uv python install 3.12
        uv sync
    )
fi

# Step 3: Initialize .env if absent (never overwrite existing .env)
log_step "Step 3/7: Checking .env configuration"
if [[ -f "${ENV_FILE}" ]]; then
    echo ".env already exists at ${ENV_FILE} (leaving untouched)."
elif [[ "${DRY_RUN}" -eq 1 ]]; then
    model_note=""
    if [[ "${PROVIDER}" == "ollama" ]]; then
        model_note=", set BRAIN_OLLAMA_MODEL=${MODEL}"
    elif [[ -n "${MODEL}" ]]; then
        model_note=", set BRAIN_LLM_MODEL=${MODEL}"
    fi
    base_note=""
    if [[ "${PROVIDER}" != "ollama" && -n "${BASE_URL}" ]]; then
        base_note=", set BRAIN_LLM_BASE_URL=${BASE_URL}"
    fi
    echo "[dry-run] Would copy ${ENV_EXAMPLE} to ${ENV_FILE}, generate a 32-byte hex BRAIN_HTTP_TOKEN, set BRAIN_LLM_PROVIDER=${PROVIDER}${model_note}${base_note}, and write UTF-8 without BOM."
    if [[ "${PROVIDER}" == "openai" || "${PROVIDER}" == "anthropic" || "${PROVIDER}" == "gemini" ]]; then
        echo "[dry-run] Reminder: add BRAIN_LLM_API_KEY to ${ENV_FILE} (or export the provider API key env var) after setup."
    fi
else
    if [[ ! -f "${ENV_EXAMPLE}" ]]; then
        echo "Error: Template file not found: ${ENV_EXAMPLE}" >&2
        exit 1
    fi
    write_env_file
    echo "Created ${ENV_FILE} (UTF-8 without BOM, BRAIN_HTTP_TOKEN generated, BRAIN_LLM_PROVIDER=${PROVIDER})."
    if [[ "${PROVIDER}" == "openai" || "${PROVIDER}" == "anthropic" || "${PROVIDER}" == "gemini" ]]; then
        echo "Reminder: add BRAIN_LLM_API_KEY to ${ENV_FILE} (or export the provider's API key env var) for cloud LLM calls."
    fi
fi

# Step 4: Install Ollama and pull model (only for provider=ollama unless skipped)
log_step "Step 4/7: Configuring LLM provider (${PROVIDER})"
if [[ "${PROVIDER}" != "ollama" ]]; then
    echo "Skipping Ollama setup (provider is '${PROVIDER}')."
    if [[ "${PROVIDER}" == "none" ]]; then
        echo "Zero-LLM mode enabled: Tier 1 SQLite FTS5 & raw rescue fallback active."
    fi
elif [[ "${SKIP_OLLAMA}" -eq 1 ]]; then
    echo "Skipping Ollama setup (--skip-ollama specified). Tier 1 FTS5 fallback remains active."
else
    os_name="$(uname -s)"
    if ! command -v ollama >/dev/null 2>&1; then
        if [[ "${os_name}" == "Darwin" ]]; then
            if command -v brew >/dev/null 2>&1; then
                if [[ "${DRY_RUN}" -eq 1 ]]; then
                    echo "[dry-run] Would run: brew install ollama"
                else
                    brew install ollama || warn "brew install ollama failed. Install manually from https://ollama.com/download/mac"
                fi
            else
                if [[ "${DRY_RUN}" -eq 1 ]]; then
                    echo "[dry-run] Homebrew not found; would prompt to install Ollama from https://ollama.com/download/mac"
                else
                    warn "Homebrew not found. Install Ollama from https://ollama.com/download/mac (or install Homebrew and run 'brew install ollama')."
                fi
            fi
        elif [[ "${os_name}" == "Linux" ]]; then
            if [[ "${DRY_RUN}" -eq 1 ]]; then
                echo "[dry-run] Would run: curl -fsSL https://ollama.com/install.sh | sh"
            else
                curl -fsSL https://ollama.com/install.sh | sh || warn "Ollama installer failed. Continuing in Tier 1 fallback mode."
            fi
        else
            warn "Unsupported OS '${os_name}' for automatic Ollama install. Install Ollama manually from https://ollama.com/download"
        fi
        refresh_path
    fi

    if [[ "${DRY_RUN}" -eq 1 ]]; then
        echo "[dry-run] Would run: ollama pull ${MODEL}"
    elif command -v ollama >/dev/null 2>&1; then
        echo "Pulling Ollama model '${MODEL}'..."
        if ! ollama pull "${MODEL}"; then
            warn "Could not pull '${MODEL}'. Start the Ollama service ('ollama serve' or the Ollama desktop app), then run: ollama pull ${MODEL}"
        fi
    else
        warn "ollama command not found on PATH yet. Install/start Ollama and run: ollama pull ${MODEL}"
    fi
fi

# Step 5: Rebuild Tier 1 and Tier 2 indexes
log_step "Step 5/7: Rebuilding wiki indexes (brain reindex)"
if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would run: uv run --directory \"${TOOLS_DIR}\" brain reindex"
else
    if ! uv run --directory "${TOOLS_DIR}" brain reindex; then
        warn "brain reindex returned a non-zero status. If Ollama is offline or skipped, Tier 1 FTS5 search remains available."
    fi
fi

# Step 6: Connect installed agents and refresh local Hermes snippets
log_step "Step 6/7: Connecting AI agents and refreshing Hermes snippets"
if [[ "${SKIP_CONNECT}" -eq 1 ]]; then
    echo "Skipping agent connection (--skip-connect specified)."
elif [[ "${DRY_RUN}" -eq 1 ]]; then
    if command -v uv >/dev/null 2>&1 && [[ -d "${VENV_DIR}" ]]; then
        echo "[dry-run] Previewing agent connections:"
        uv run --no-sync --directory "${TOOLS_DIR}" brain connect --auto --dry-run
        echo "[hermes]"
        uv run --no-sync --directory "${TOOLS_DIR}" brain connect hermes --dry-run
    else
        echo "[dry-run] Would run: uv run --directory \"${TOOLS_DIR}\" brain connect --auto --dry-run"
        echo "[dry-run] Would run: uv run --directory \"${TOOLS_DIR}\" brain connect hermes --dry-run"
    fi
else
    if ! uv run --directory "${TOOLS_DIR}" brain connect --auto; then
        warn "brain connect --auto returned a non-zero status."
    fi
    echo "[hermes]"
    if ! uv run --directory "${TOOLS_DIR}" brain connect hermes; then
        warn "brain connect hermes returned a non-zero status."
    fi
fi

# Step 7: Run brain doctor and remind user to open Obsidian
log_step "Step 7/7: Running environment self-check (brain doctor)"
DOCTOR_EXIT=0
if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would run: uv run --directory \"${TOOLS_DIR}\" brain doctor"
else
    uv run --directory "${TOOLS_DIR}" brain doctor || DOCTOR_EXIT=$?
fi

printf '\nNext step: Open Obsidian -> "Open folder as vault" -> select:\n  %s\n' "${VAULT_ROOT}"

if [[ "${DOCTOR_EXIT}" -ne 0 ]]; then
    warn "brain doctor reported one or more FAIL items (exit code ${DOCTOR_EXIT}). Review the output above."
    exit "${DOCTOR_EXIT}"
fi
