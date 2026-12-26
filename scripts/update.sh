#!/usr/bin/env bash
set -euo pipefail

# Safe, idempotent updater for existing ai-memory-wiki installations (macOS & Linux).
# Defaults to upgrading to the latest compatible stable release tag (vX.Y.Z)
# without overwriting .env, personal vault notes, or unpushed local commits,
# verifies `_tools/.venv` directly against `uv.lock` (`uv sync --locked --check`)
# so missed or previously failed syncs are always repaired, refreshes agent
# connectors/hooks idempotently, and verifies the environment with `brain doctor`.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VAULT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TOOLS_DIR="${VAULT_ROOT}/_tools"
VENV_DIR="${TOOLS_DIR}/.venv"
RELEASES_BASE_URL="https://github.com/rio9098/ai-memory-wiki/releases/tag"

REF=""
FORCE_SYNC=0
SKIP_CONNECT=0
SKIP_DOCTOR=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: ./scripts/update.sh [options]

Options:
  --ref <ref>      Optional Git release tag or branch to update to (e.g. v1.1.0, v2.0.0, or main).
                   When omitted, upgrades to the latest stable release tag (vX.Y.Z) within your
                   current major version and warns if a newer major release is available.
                   Pass `--ref v2.0.0` explicitly to cross a major version boundary, `--ref v1.0.0`
                   to roll back, or `--ref main` to track the development branch.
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

# Pure bash 3.2-compatible SemVer + PEP 440 parser.
# Sets: SV_MAJOR, SV_MINOR, SV_PATCH, SV_IS_STABLE (1=stable, 0=pre), SV_PRE
parse_semver() {
    local raw="${1#v}"
    if [[ "${raw}" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
        SV_MAJOR=$((10#${BASH_REMATCH[1]}))
        SV_MINOR=$((10#${BASH_REMATCH[2]}))
        SV_PATCH=$((10#${BASH_REMATCH[3]}))
        SV_IS_STABLE=1
        SV_PRE=""
        return 0
    elif [[ "${raw}" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)-([0-9A-Za-z.-]+)$ ]]; then
        SV_MAJOR=$((10#${BASH_REMATCH[1]}))
        SV_MINOR=$((10#${BASH_REMATCH[2]}))
        SV_PATCH=$((10#${BASH_REMATCH[3]}))
        SV_IS_STABLE=0
        SV_PRE="${BASH_REMATCH[4]}"
        return 0
    elif [[ "${raw}" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)(a|b|rc)([0-9]+)$ ]]; then
        SV_MAJOR=$((10#${BASH_REMATCH[1]}))
        SV_MINOR=$((10#${BASH_REMATCH[2]}))
        SV_PATCH=$((10#${BASH_REMATCH[3]}))
        SV_IS_STABLE=0
        case "${BASH_REMATCH[4]}" in
            a) SV_PRE="alpha.${BASH_REMATCH[5]}" ;;
            b) SV_PRE="beta.${BASH_REMATCH[5]}" ;;
            rc) SV_PRE="rc.${BASH_REMATCH[5]}" ;;
        esac
        return 0
    fi
    return 1
}

# Compare two dot-separated SemVer prerelease strings (SemVer 2.0.0 section 11.4).
# Sets SV_CMP to -1, 0, or 1 using C-locale lexical comparison for non-numeric tokens.
compare_prerelease() {
    local a_pre="$1" b_pre="$2"
    if [[ "${a_pre}" == "${b_pre}" ]]; then
        SV_CMP=0
        return 0
    fi
    local IFS='.'
    local -a a_parts b_parts
    read -r -a a_parts <<< "${a_pre}"
    read -r -a b_parts <<< "${b_pre}"

    local a_len="${#a_parts[@]}" b_len="${#b_parts[@]}"
    local max_len="${a_len}"
    if (( b_len > max_len )); then
        max_len="${b_len}"
    fi

    local i=0
    while (( i < max_len )); do
        if (( i >= a_len )); then
            SV_CMP=-1
            return 0
        fi
        if (( i >= b_len )); then
            SV_CMP=1
            return 0
        fi
        local ap="${a_parts[i]}" bp="${b_parts[i]}"
        if [[ "${ap}" != "${bp}" ]]; then
            local a_num=0 b_num=0
            [[ "${ap}" =~ ^[0-9]+$ ]] && a_num=1
            [[ "${bp}" =~ ^[0-9]+$ ]] && b_num=1
            if (( a_num == 1 && b_num == 1 )); then
                local ai=$((10#${ap})) bi=$((10#${bp}))
                if (( ai != bi )); then
                    SV_CMP=$(( ai > bi ? 1 : -1 ))
                    return 0
                fi
            elif (( a_num == 1 && b_num == 0 )); then
                SV_CMP=-1
                return 0
            elif (( a_num == 0 && b_num == 1 )); then
                SV_CMP=1
                return 0
            else
                if LC_ALL=C bash -c '[[ "$1" > "$2" ]]' _ "${ap}" "${bp}"; then
                    SV_CMP=1
                else
                    SV_CMP=-1
                fi
                return 0
            fi
        fi
        i=$((i + 1))
    done
    SV_CMP=0
}

# Compare two SemVer strings; sets SV_CMP to -1, 0, or 1.
compare_semver() {
    parse_semver "$1" || return 1
    local a_maj="${SV_MAJOR}" a_min="${SV_MINOR}" a_pat="${SV_PATCH}" a_st="${SV_IS_STABLE}" a_pre="${SV_PRE}"
    parse_semver "$2" || return 1
    local b_maj="${SV_MAJOR}" b_min="${SV_MINOR}" b_pat="${SV_PATCH}" b_st="${SV_IS_STABLE}" b_pre="${SV_PRE}"

    if (( a_maj != b_maj )); then
        SV_CMP=$(( a_maj > b_maj ? 1 : -1 ))
        return 0
    fi
    if (( a_min != b_min )); then
        SV_CMP=$(( a_min > b_min ? 1 : -1 ))
        return 0
    fi
    if (( a_pat != b_pat )); then
        SV_CMP=$(( a_pat > b_pat ? 1 : -1 ))
        return 0
    fi
    if (( a_st != b_st )); then
        SV_CMP=$(( a_st > b_st ? 1 : -1 ))
        return 0
    fi
    compare_prerelease "${a_pre}" "${b_pre}"
}

check_unpushed_local_commits() {
    local err_file ahead_count err_msg rc=0
    err_file="$(mktemp)"
    ahead_count="$(git -C "${VAULT_ROOT}" rev-list --count HEAD --not --remotes=origin --tags 2>"${err_file}")" || rc=$?
    err_msg="$(cat "${err_file}" 2>/dev/null || true)"
    rm -f "${err_file}"

    if (( rc != 0 )); then
        echo "Error: Failed to verify unpushed local commits via 'git rev-list': ${err_msg}" >&2
        echo "Refusing to detach HEAD without confirming no local commits would be hidden." >&2
        exit 1
    fi
    ahead_count="${ahead_count//$'\r'/}"
    if [[ ! "${ahead_count}" =~ ^[0-9]+$ ]]; then
        echo "Error: Unexpected output from 'git rev-list': ${ahead_count}" >&2
        echo "Refusing to detach HEAD without confirming no local commits would be hidden." >&2
        exit 1
    fi
    if (( ahead_count > 0 )); then
        echo "Error: ${ahead_count} local commit(s) exist on HEAD that are not on origin or any release tag." >&2
        echo "Detaching to a release tag would hide those local commits (for example, Private Sync Mode 'brain snapshot' commits)." >&2
        echo "Push or branch your local commits first, or merge updates manually via git." >&2
        exit 1
    fi
}

get_installed_version() {
    INSTALLED_VERSION=""
    local tag best_tag=""
    while IFS= read -r tag; do
        [[ -z "${tag}" ]] && continue
        [[ "${tag}" == v* ]] || continue
        if parse_semver "${tag}"; then
            if [[ -z "${best_tag}" ]]; then
                best_tag="${tag}"
            else
                compare_semver "${tag}" "${best_tag}"
                if (( SV_CMP > 0 )); then
                    best_tag="${tag}"
                fi
            fi
        fi
    done <<< "$(git -C "${VAULT_ROOT}" tag --points-at HEAD 2>/dev/null || true)"

    if [[ -n "${best_tag}" ]]; then
        INSTALLED_VERSION="${best_tag}"
        return 0
    fi

    local pyproject="${TOOLS_DIR}/pyproject.toml"
    if [[ -f "${pyproject}" ]]; then
        local in_project=0 line
        while IFS= read -r line; do
            line="${line%$'\r'}"
            if [[ "${line}" =~ ^\[([A-Za-z0-9_.-]+)\] ]]; then
                if [[ "${BASH_REMATCH[1]}" == "project" ]]; then
                    in_project=1
                else
                    in_project=0
                fi
            elif (( in_project == 1 )) && [[ "${line}" =~ ^[[:space:]]*version[[:space:]]*=[[:space:]]*\"([^\"]+)\" ]]; then
                local matched_ver="${BASH_REMATCH[1]}"
                if parse_semver "${matched_ver}"; then
                    INSTALLED_VERSION="v${matched_ver}"
                    return 0
                fi
            fi
        done < "${pyproject}"
    fi

    INSTALLED_VERSION="v0.0.0"
}

# Resolves TARGET_TAG and NEWER_MAJOR_TAG for plain `./scripts/update.sh`.
# Pass `1` as $1 in dry-run mode to allow empty local tag sets without failing.
resolve_default_release_tag() {
    local allow_no_tags="${1:-0}"
    TARGET_TAG=""
    NEWER_MAJOR_TAG=""

    get_installed_version
    parse_semver "${INSTALLED_VERSION}"
    local inst_maj="${SV_MAJOR}"

    local overall_latest="" v1_latest="" same_major_latest="" tag
    while IFS= read -r tag; do
        [[ -z "${tag}" ]] && continue
        if [[ "${tag}" =~ ^v([0-9]+)\.([0-9]+)\.([0-9]+)$ ]]; then
            local t_maj=$((10#${BASH_REMATCH[1]}))

            if [[ -z "${overall_latest}" ]]; then
                overall_latest="${tag}"
            else
                compare_semver "${tag}" "${overall_latest}"
                if (( SV_CMP > 0 )); then
                    overall_latest="${tag}"
                fi
            fi

            if (( t_maj == 1 )); then
                if [[ -z "${v1_latest}" ]]; then
                    v1_latest="${tag}"
                else
                    compare_semver "${tag}" "${v1_latest}"
                    if (( SV_CMP > 0 )); then
                        v1_latest="${tag}"
                    fi
                fi
            fi

            if (( t_maj == inst_maj )); then
                if [[ -z "${same_major_latest}" ]]; then
                    same_major_latest="${tag}"
                else
                    compare_semver "${tag}" "${same_major_latest}"
                    if (( SV_CMP > 0 )); then
                        same_major_latest="${tag}"
                    fi
                fi
            fi
        fi
    done <<< "$(git -C "${VAULT_ROOT}" tag -l)"

    if [[ -z "${overall_latest}" ]]; then
        if (( allow_no_tags == 1 )); then
            return 0
        fi
        echo "Error: No stable release tags (vX.Y.Z) found on origin." >&2
        echo "Pass '--ref main' if you want to track the development branch instead." >&2
        exit 1
    fi

    if (( inst_maj == 0 )); then
        if [[ -n "${v1_latest}" ]]; then
            TARGET_TAG="${v1_latest}"
        else
            TARGET_TAG="${overall_latest}"
        fi
    elif [[ -n "${same_major_latest}" ]]; then
        TARGET_TAG="${same_major_latest}"
    else
        TARGET_TAG="${overall_latest}"
    fi

    compare_semver "${INSTALLED_VERSION}" "${TARGET_TAG}"
    if (( SV_CMP > 0 )); then
        echo "Error: Installed version (${INSTALLED_VERSION}) is newer than target stable release (${TARGET_TAG})." >&2
        echo "Refusing to downgrade automatically. Pass '--ref ${TARGET_TAG}' explicitly if you want to switch." >&2
        exit 1
    fi

    parse_semver "${TARGET_TAG}"
    local target_maj="${SV_MAJOR}"
    parse_semver "${overall_latest}"
    local overall_maj="${SV_MAJOR}"
    if (( overall_maj > target_maj )); then
        NEWER_MAJOR_TAG="${overall_latest}"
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
get_installed_version

if [[ -n "${CURRENT_BRANCH}" ]]; then
    echo "Current HEAD: ${OLD_HEAD:0:7} (${CURRENT_BRANCH}, version ${INSTALLED_VERSION})"
else
    echo "Current HEAD: ${OLD_HEAD:0:7} (detached, version ${INSTALLED_VERSION})"
fi

# Step 2: Fetch and update Git repository
log_step "Step 2/6: Fetching and applying Git updates"
NEW_HEAD="${OLD_HEAD}"
NEWER_MAJOR_TAG=""

if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] Would run: git -C \"${VAULT_ROOT}\" fetch --tags origin"
    if [[ -n "${REF}" ]]; then
        if git -C "${VAULT_ROOT}" show-ref --verify --quiet "refs/remotes/origin/${REF}"; then
            echo "[dry-run] Would switch/update to development branch: ${REF}"
        else
            check_unpushed_local_commits
            if git -C "${VAULT_ROOT}" rev-parse --verify --quiet "${REF}^{commit}" >/dev/null; then
                echo "[dry-run] Would check out version ref '${REF}' (detached HEAD)."
            else
                echo "[dry-run] Note: Ref '${REF}' is not cached locally yet (tags/refs may not have been fetched from origin); a live run will fetch before checking it out."
            fi
        fi
    else
        check_unpushed_local_commits
        resolve_default_release_tag 1
        if [[ -z "${TARGET_TAG}" ]]; then
            echo "[dry-run] Note: No stable release tags (vX.Y.Z) found locally (tags may not have been fetched from origin yet). A live run will fetch tags and check out the latest compatible release."
        else
            TARGET_COMMIT="$(git -C "${VAULT_ROOT}" rev-parse --verify "${TARGET_TAG}^{commit}")"
            if [[ "${OLD_HEAD}" == "${TARGET_COMMIT}" ]]; then
                echo "[dry-run] Already on latest local compatible release: ${TARGET_TAG} (${TARGET_COMMIT:0:7})."
            elif git -C "${VAULT_ROOT}" merge-base --is-ancestor "${TARGET_COMMIT}" "${OLD_HEAD}" 2>/dev/null; then
                echo "Error: Current HEAD (${OLD_HEAD:0:7}) is already ahead of release ${TARGET_TAG} (${TARGET_COMMIT:0:7})." >&2
                echo "Refusing to downgrade automatically. Pass '--ref ${TARGET_TAG}' to switch to the release explicitly, or '--ref main' to stay on main." >&2
                exit 1
            else
                echo "[dry-run] Would check out release ${TARGET_TAG} (${TARGET_COMMIT:0:7}, detached HEAD) based on local tags."
            fi
            if [[ -n "${NEWER_MAJOR_TAG}" ]]; then
                warn "A new major release (${NEWER_MAJOR_TAG}) is available and may include breaking changes."
                warn "Review release notes at ${RELEASES_BASE_URL}/${NEWER_MAJOR_TAG}, then upgrade explicitly with: ./scripts/update.sh --ref ${NEWER_MAJOR_TAG}"
            fi
        fi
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
            echo "Note: Tracking development branch '${REF}' rather than a pinned release tag."
        else
            check_unpushed_local_commits
            if ! git -C "${VAULT_ROOT}" rev-parse --verify --quiet "${REF}^{commit}" >/dev/null; then
                echo "Error: Git ref not found: '${REF}'." >&2
                exit 1
            fi
            git -C "${VAULT_ROOT}" switch --detach "${REF}"
            echo "Checked out version ref '${REF}' (detached HEAD)."
        fi
    else
        check_unpushed_local_commits
        resolve_default_release_tag
        TARGET_COMMIT="$(git -C "${VAULT_ROOT}" rev-parse --verify "${TARGET_TAG}^{commit}")"
        if [[ "${OLD_HEAD}" == "${TARGET_COMMIT}" ]]; then
            echo "Already on latest compatible release: ${TARGET_TAG} (${TARGET_COMMIT:0:7})."
        elif git -C "${VAULT_ROOT}" merge-base --is-ancestor "${TARGET_COMMIT}" "${OLD_HEAD}" 2>/dev/null; then
            echo "Error: Current HEAD (${OLD_HEAD:0:7}) is already ahead of release ${TARGET_TAG} (${TARGET_COMMIT:0:7})." >&2
            echo "Refusing to downgrade automatically. Pass '--ref ${TARGET_TAG}' to switch to the release explicitly, or '--ref main' to stay on main." >&2
            exit 1
        else
            git -C "${VAULT_ROOT}" switch --detach "${TARGET_TAG}"
            echo "Checked out release ${TARGET_TAG} (detached HEAD)."
        fi
    fi

    NEW_HEAD="$(git -C "${VAULT_ROOT}" rev-parse HEAD)"
    if [[ "${OLD_HEAD}" != "${NEW_HEAD}" ]]; then
        CHANGED_COUNT="$(git -C "${VAULT_ROOT}" diff --name-only "${OLD_HEAD}" "${NEW_HEAD}" | grep -c '.' || true)"
        echo "Updated: ${OLD_HEAD:0:7} -> ${NEW_HEAD:0:7} (${CHANGED_COUNT} file(s) changed)"
    else
        echo "Already up to date at ${NEW_HEAD:0:7}."
    fi

    if [[ -n "${NEWER_MAJOR_TAG}" ]]; then
        warn "A new major release (${NEWER_MAJOR_TAG}) is available and may include breaking changes."
        warn "Review release notes at ${RELEASES_BASE_URL}/${NEWER_MAJOR_TAG}, then upgrade explicitly with: ./scripts/update.sh --ref ${NEWER_MAJOR_TAG}"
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
