#!/usr/bin/env bash
set -euo pipefail

# Safe, idempotent updater for existing ai-memory-wiki installations (macOS & Linux).
# Pulls updates from Git without overwriting .env or personal vault notes,
# verifies `_tools/.venv` directly against `uv.lock` (`uv sync --locked --check`)
# so missed or previously failed syncs are always repaired, refreshes agent
# connectors/hooks idempotently, and verifies the environment with `brain doctor`.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VAULT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TOOLS_DIR="${VAULT_ROOT}/_tools"
VENV_DIR="${TOOLS_DIR}/.venv"

REF=""
FORCE_SYNC=0
SKIP_CONNECT=0
SKIP_DOCTOR=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: ./scripts/update.sh [options]

Options:
  --ref <ref>      Optional Git branch or release tag to update to (e.g. v0.2.0 or main).
                   Checking out a tag enters detached HEAD; pass `--ref main` later to
                   return to main. When omitted, fast-forwards the current branch with
                   `git pull --ff-only`.
  --force-sync     Run `uv sync --locked` even if `uv sync --locked --check` reports the
                   environment already matches `uv.lock`.
  --skip-connect   Skip refreshing agent MCP configs, skills, and hooks.
  --skip-doctor    Skip running `brain doctor` at the end of the update.
  --dry-run        Preview planned actions with zero mutations to Git, .venv, or agent configs.
  -h, --help       Show this help message and exit.
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --ref)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Error: --ref requires a branch name or release tag." >&2
                exit 2
            fi
            REF="$2"
            shift 2
            ;;
        --ref=*)
            REF="${1#*=}"
            if [[ -z "${REF}" ]]; then
                echo "Error: --ref requires a branch name or release tag." >&2
                exit 2
            fi
            shift
            ;;
        --force-sync)
            FORCE_SYNC=1
            shift
            ;;
        --skip-connect)
            SKIP_CONNECT=1
            shift
            ;;
        --skip-doctor)
            SKIP_DOCTOR=1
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

if [[ -n "${REF}" && "${REF}" == -* ]]; then
    echo "Error: Invalid --ref value '${REF}': refs must not start with '-'." >&2
    exit 2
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

echo "ai-memory-wiki updater ($(uname -s))"
echo "Vault root: ${VAULT_ROOT}"
if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "Mode: DRY RUN (no Git, .venv, or agent config mutations will be made)"
fi

# Step 1: Verify git, uv, and clean tracked working tree
log_step "Step 1/6: Checking prerequisites and repository state"
if ! command -v git >/dev/null 2>&1; then
    echo "Error: git is not installed or not on PATH." >&2
    exit 1
fi
echo "git found: $(command -v git)"

refresh_path
if ! command -v uv >/dev/null 2>&1; then
    echo "Error: uv is not installed or not on PATH. Run ./scripts/setup.sh first." >&2
    exit 1
fi
echo "uv found: $(command -v uv)"

if [[ "$(git -C "${VAULT_ROOT}" rev-parse --is-inside-work-tree 2>/dev/null || true)" != "true" ]]; then
    echo "Error: Not a Git repository: ${VAULT_ROOT}" >&2
    exit 1
fi

DIRTY_TRACKED="$(git -C "${VAULT_ROOT}" status --porcelain --untracked-files=no)"
if [[ -n "${DIRTY_TRACKED}" ]]; then
    echo "Error: Uncommitted changes detected in tracked files:" >&2
    printf '%s\n' "${DIRTY_TRACKED}" | sed 's/^/  /' >&2
    ONLY_OBSIDIAN=1
    while IFS= read -r line; do
        [[ -z "${line}" ]] && continue
        rel="${line:3}"
        rel="${rel#\"}"
        rel="${rel%\"}"
        if [[ "${rel}" != .obsidian/* ]]; then
            ONLY_OBSIDIAN=0
            break
        fi
    done <<< "${DIRTY_TRACKED}"
    if [[ "${ONLY_OBSIDIAN}" -eq 1 ]]; then
        echo "Tip: Obsidian updated local UI files. Run 'git checkout -- .obsidian/app.json .obsidian/graph.json' (or 'git stash push -- .obsidian/') and re-run this script." >&2
    else
        echo "Commit or stash your changes (for example: 'git stash') before updating." >&2
    fi
    exit 1
fi

OLD_HEAD="$(git -C "${VAULT_ROOT}" rev-parse HEAD)"
CURRENT_BRANCH="$(git -C "${VAULT_ROOT}" symbolic-ref --short -q HEAD || true)"

if [[ -z "${REF}" && -z "${CURRENT_BRANCH}" ]]; then
    echo "Error: Repository is in detached HEAD state. Run './scripts/update.sh --ref main' (or 'git switch main') to return to a branch, or pass --ref <branch-or-tag>." >&2
    exit 1
fi

if [[ -n "${CURRENT_BRANCH}" ]]; then
    echo "Current HEAD: ${OLD_HEAD:0:7} (${CURRENT_BRANCH})"
else
    echo "Current HEAD: ${OLD_HEAD:0:7} (detached)"
fi

# Step 2: Fetch and update Git repository
log_step "Step 2/6: Fetching and applying Git updates"
NEW_HEAD="${OLD_HEAD}"

if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would run: git -C \"${VAULT_ROOT}\" fetch --tags origin"
    if [[ -n "${REF}" ]]; then
        echo "[dry-run] Would switch/update to ref: ${REF}"
    else
        echo "[dry-run] Would run: git -C \"${VAULT_ROOT}\" pull --ff-only"
    fi
else
    git -C "${VAULT_ROOT}" fetch --tags origin
    if [[ -n "${REF}" ]]; then
        if git -C "${VAULT_ROOT}" show-ref --verify --quiet "refs/remotes/origin/${REF}"; then
            if git -C "${VAULT_ROOT}" show-ref --verify --quiet "refs/heads/${REF}"; then
                git -C "${VAULT_ROOT}" switch "${REF}"
                git -C "${VAULT_ROOT}" merge --ff-only "origin/${REF}"
            else
                git -C "${VAULT_ROOT}" switch -c "${REF}" --track "origin/${REF}"
            fi
        else
            if ! git -C "${VAULT_ROOT}" rev-parse --verify --quiet "${REF}^{commit}" >/dev/null; then
                echo "Error: Git ref not found: '${REF}'." >&2
                exit 1
            fi
            git -C "${VAULT_ROOT}" switch --detach "${REF}"
            echo "Checked out detached ref '${REF}'. Run './scripts/update.sh --ref main' later to return to main."
        fi
    else
        if ! git -C "${VAULT_ROOT}" pull --ff-only; then
            echo "Error: git pull --ff-only failed. If you have local commits, rebase or resolve them manually." >&2
            exit 1
        fi
    fi

    NEW_HEAD="$(git -C "${VAULT_ROOT}" rev-parse HEAD)"
    if [[ "${OLD_HEAD}" != "${NEW_HEAD}" ]]; then
        CHANGED_COUNT="$(git -C "${VAULT_ROOT}" diff --name-only "${OLD_HEAD}" "${NEW_HEAD}" | grep -c '.' || true)"
        echo "Updated: ${OLD_HEAD:0:7} -> ${NEW_HEAD:0:7} (${CHANGED_COUNT} file(s) changed)"
    else
        echo "Already up to date at ${NEW_HEAD:0:7}."
    fi
fi

# Step 3: Verify _tools/.venv against uv.lock and sync when outdated (or forced / missing)
log_step "Step 3/6: Checking Python environment (_tools/.venv)"
VENV_MISSING=0
if [[ ! -d "${VENV_DIR}" ]]; then
    VENV_MISSING=1
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
    if [[ "${FORCE_SYNC}" -eq 1 || "${VENV_MISSING}" -eq 1 ]]; then
        echo "[dry-run] Would run in ${TOOLS_DIR}: uv sync --locked"
    else
        echo "[dry-run] Would check _tools/.venv with 'uv sync --locked --check' and run 'uv sync --locked' if outdated."
    fi
else
    NEEDS_SYNC=0
    if [[ "${FORCE_SYNC}" -eq 1 || "${VENV_MISSING}" -eq 1 ]]; then
        NEEDS_SYNC=1
    elif ! uv sync --locked --check --directory "${TOOLS_DIR}" >/dev/null 2>&1; then
        NEEDS_SYNC=1
    fi

    if [[ "${NEEDS_SYNC}" -eq 1 ]]; then
        if ! (cd "${TOOLS_DIR}" && uv sync --locked); then
            echo "Error: uv sync --locked failed. Re-run ./scripts/update.sh (or pass --force-sync) to retry." >&2
            exit 1
        fi
    else
        echo "Python environment (_tools/.venv) already matches uv.lock; skipping uv sync."
    fi
fi

# Step 4: Idempotently refresh agent connectors and hooks
log_step "Step 4/6: Refreshing agent connectors and hooks"
if [[ "${SKIP_CONNECT}" -eq 1 ]]; then
    echo "Skipping agent connector refresh (--skip-connect specified)."
elif [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would run: uv run --no-sync --directory \"${TOOLS_DIR}\" brain connect --auto"
    echo "[dry-run] Would run: uv run --no-sync --directory \"${TOOLS_DIR}\" brain connect hermes"
else
    if ! uv run --no-sync --directory "${TOOLS_DIR}" brain connect --auto; then
        echo "Error: brain connect --auto failed. Fix the reported error and re-run ./scripts/update.sh." >&2
        exit 1
    fi
    echo "[hermes]"
    if ! uv run --no-sync --directory "${TOOLS_DIR}" brain connect hermes; then
        echo "Error: brain connect hermes failed. Fix the reported error and re-run ./scripts/update.sh." >&2
        exit 1
    fi
fi

# Step 5: Run environment self-check (brain doctor)
log_step "Step 5/6: Running environment self-check (brain doctor)"
DOCTOR_EXIT=0
if [[ "${SKIP_DOCTOR}" -eq 1 ]]; then
    echo "Skipping brain doctor (--skip-doctor specified)."
elif [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would run: uv run --no-sync --directory \"${TOOLS_DIR}\" brain doctor"
else
    uv run --no-sync --directory "${TOOLS_DIR}" brain doctor || DOCTOR_EXIT=$?
fi

# Step 6: Summary
log_step "Step 6/6: Update summary"
if [[ "${DRY_RUN}" -eq 0 ]]; then
    if VERSION_OUT="$(uv run --no-sync --directory "${TOOLS_DIR}" brain --version 2>/dev/null)"; then
        echo "Installed version: ${VERSION_OUT}"
    fi
fi
echo "Next step: Restart or reload any open AI agents (Claude Code, Antigravity, Kilo Code) so they pick up the latest MCP server code."

if [[ "${DOCTOR_EXIT}" -ne 0 ]]; then
    warn "brain doctor reported one or more FAIL items (exit code ${DOCTOR_EXIT}). Review the output above."
    exit "${DOCTOR_EXIT}"
fi
