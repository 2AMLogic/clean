#!/bin/bash

# clean — aggressive but safe disk cleanup for macOS dev machines
#
# Designed for developers who work with lots of git worktrees.
# Cleans system caches, Docker resources, per-project build artifacts,
# and stale worktrees/branches for closed GitHub issues.
#
# Safety nets:
#   1. Age thresholds — never delete files modified within N days
#      (recursive for git trees: activity anywhere in the tree counts)
#   2. Open-handle check (lsof) — never delete dirs with active processes
#   3. Active worktree check (symlink-safe) — never delete inside live worktrees
#   4. WIP check — never delete uncommitted or unpushed git work, including
#      commits on branches that have no upstream configured
#   5. GitHub issue check — only clean issue worktrees for CLOSED issues
#   6. Tool-native commands (cargo clean, uv cache prune) over rm -rf;
#      registered worktrees removed via `git worktree remove` (no --force,
#      no rm -rf fallback) so git can veto if state changed under us
#   7. Pattern matching — only known cache/temp patterns, never source
#   8. Runtime projects — a project an MCP config, a linked CLI or Loom's
#      clean.keepBuildArtifacts says is run in place keeps all its artifacts
#   9. Worktrees outside the managed roots — kept if any git-ignored path is
#      not a regenerable artifact (REGENERABLE_IGNORED_DIRS, strict rule in
#      ignored_path_regenerable, or an entry of a tool cache that ignores
#      itself, self_ignored_cache_entry); every worktree also keeps nested repos,
#      skip-worktree/assume-unchanged edits and in-progress operations
#  10. Unmounted volumes — a missing worktree's record is pruned only when its
#      directory is provably gone, not on a disk that is merely disconnected

set -e

VERSION="0.8.1"

# Auto-detect project directory: use CLEAN_PROJECT_DIR env var, or fall back
# to ~/GitHub, ~/Projects, ~/repos, ~/src (first that exists).
if [ -n "$CLEAN_PROJECT_DIR" ]; then
    PROJECT_DIR="$CLEAN_PROJECT_DIR"
else
    PROJECT_DIR=""
    for candidate in "$HOME/GitHub" "$HOME/Projects" "$HOME/repos" "$HOME/src"; do
        if [ -d "$candidate" ]; then
            PROJECT_DIR="$candidate"
            break
        fi
    done
fi

# Resolve install.sh's symlink before loading repository helpers.
script_path=${BASH_SOURCE[0]}
while [ -L "$script_path" ]; do
    link=$(readlink "$script_path")
    case "$link" in /*) script_path=$link ;; *) script_path="$(dirname "$script_path")/$link" ;; esac
done
SCRIPT_DIR="$(cd "$(dirname "$script_path")" && pwd -P)"

VENV_AGE_DAYS=${CLEAN_VENV_AGE_DAYS:-7}
TMP_AGE_HOURS=${CLEAN_TMP_AGE_HOURS:-1}
PYCACHE_AGE_DAYS=${CLEAN_PYCACHE_AGE_DAYS:-14}
TARGET_AGE_DAYS=${CLEAN_TARGET_AGE_DAYS:-7}
NODE_MODULES_AGE_DAYS=${CLEAN_NODE_MODULES_AGE_DAYS:-7}
WORKTREE_AGE_DAYS=${CLEAN_WORKTREE_AGE_DAYS:-14}
LAKE_AGE_DAYS=${CLEAN_LAKE_AGE_DAYS:-7}
# The only list that governs removing a linked worktree OUTSIDE the managed
# roots (.loom/worktrees, .claude/worktrees). `git worktree remove` without
# --force deletes git-ignored files, and the WIP check cannot see them, so such
# a worktree is kept unless every ignored path git reports (matching mode) is
# a directory an ignore pattern matched itself, with one of these exact names
# (see ignored_path_regenerable). A .venv ignored only by its own "*"
# .gitignore, or a __pycache__/ only by "*.pyc", therefore keeps its worktree.
# Generic names like build/ and dist/ are deliberately absent: a hand-made
# file inside an ignored directory is invisible to git status. So are
# .wrangler (it can hold local D1/KV data) and ignored files such as .coverage.
readonly REGENERABLE_IGNORED_DIRS=(node_modules target .venv venv __pycache__ .pytest_cache
    .ruff_cache .mypy_cache .next .lake .gradle .benchmarks)
# Tool caches that ignore themselves: the tool writes a .gitignore of "*" and
# a CACHEDIR.TAG into the directory, so git lists each entry in it rather than
# the directory. Only these names get that rule (self_ignored_cache_entry);
# a .venv with uv's own "*" .gitignore still keeps its worktree.
readonly SELF_IGNORED_CACHE_DIRS=(.mypy_cache .ruff_cache .pytest_cache)
SHARED_CARGO_SUMMARY=""
CHECK_MODE=false
AGGRESSIVE_MODE=false
JSON_MODE=false
RUN_SYSTEM=true
RUN_PROJECTS=true
RUN_WORKTREES=true
EXPLICIT_PROJECTS=false
PROJECTS=()
ACTIVE_WORKTREES=""
PHASE=""
CONFIG_FLAG=""

# The recorder forwards both streams and returns the cleanup command's status.
# A scheduled run keeps the same recorder around the scheduler and its cleanup.
with_run_log() {
    [ "${_CLEAN_RECORDING:-}" != 1 ] || return 0
    python3 -B -c 'pass' >/dev/null 2>&1 || { echo "clean: Python 3 is required for cleanup" >&2; exit 2; }
    exec python3 -B "$SCRIPT_DIR/scripts/run_log.py" "$SCRIPT_DIR/cleanup.sh" "$@"
}

# Parse arguments
if [ "${1:-}" = schedule ]; then
    if [ "${2:-}" = run ]; then with_run_log "$@"; fi
    shift
    exec python3 -B "$SCRIPT_DIR/scripts/schedule.py" "$@"
fi

if [ "$1" = "--version" ] || [ "$1" = "-V" ]; then
    echo "clean $VERSION"
    exit 0
fi

if [ "$1" = "--help" ] || [ "$1" = "-h" ]; then
    echo "clean $VERSION — aggressive but safe disk cleanup for macOS dev machines"
    echo ""
    echo "Usage: clean [options]"
    echo "       clean schedule install [--interval-hours N] | status | uninstall"
    echo ""
    echo "Designed for developers working with lots of git worktrees."
    echo "The five most recent cleanup logs are in ~/.clean/logs/"
    echo ""
    echo "System cleanup:"
    echo "  • Homebrew, npm, pnpm, pip, bun, uv caches"
    echo "  • HuggingFace cache (info only — interactive cleanup recommended)"
    echo "  • Docker (containers >24h old, dangling images, unused volumes, build cache)"
    echo "  • Stale /tmp clones (>$TMP_AGE_HOURS h idle, no open handles, no uncommitted/unpushed work;"
    echo "    a linked worktree there also needs every ignored path to be regenerable)"
    echo "  • Agent scratch directories in ~ and ~/.cache (~/loom-<issue>-<slug>[.XXXXXX],"
    echo "    ~/<workspace-project>-<slug>.XXXXXX, ~/.cache/loom-<issue>-worktrees.XXXXXX,"
    echo "    scratch.home_globs/cache_globs): idle >7 days (thresholds.home_scratch_days),"
    echo "    no open handles, every real git tree clean and backed up; worktrees removed via git"
    echo "  • VS Code extension caches"
    echo "  • System logs >30 days old"
    echo ""
    echo "Per-project cleanup:"
    echo "  • node_modules, .next (projects idle >$NODE_MODULES_AGE_DAYS days)"
    echo "  • Python caches (__pycache__, .pytest_cache, .ruff_cache) >$PYCACHE_AGE_DAYS days"
    echo "  • Python venvs (root + subdirs) >$VENV_AGE_DAYS days"
    echo "  • Rust target/ dirs (root + monorepo subdirs) >$TARGET_AGE_DAYS days"
    echo "  • In worktrees that are kept (.loom/worktrees, .claude/worktrees): idle"
    echo "    node_modules, Cargo targets, venvs and Terraform providers; source stays"
    echo "  • Java/Kotlin build/, .gradle/"
    echo "  • git gc --auto; records of worktrees whose directories are provably gone"
    echo "    (never one on an unmounted volume or behind a symlink)"
    echo ""
    echo "Worktree cleanup (closed-issue checks need the gh CLI):"
    echo "  • Every linked worktree git lists for a workspace repo, wherever it lives"
    echo "  • issue-N worktrees for closed GitHub issues"
    echo "  • Other stale worktrees — only if idle >$WORKTREE_AGE_DAYS days (recursive — activity"
    echo "    anywhere in the tree counts), clean, fully on a remote (unpushed commits"
    echo "    kept even with no upstream configured), and no live process"
    echo "  • Never with a nested repository (a Lake dependency checkout in"
    echo "    .lake/packages counts only when it holds local work), skip-worktree/"
    echo "    assume-unchanged files,"
    echo "    an in-progress rebase/merge/cherry-pick/bisect or per-worktree refs"
    echo "  • Outside .loom/worktrees and .claude/worktrees, also only if every ignored"
    echo "    path is a directory that an ignore pattern matches itself, named:"
    echo "${REGENERABLE_IGNORED_DIRS[*]}" | fold -s -w 66 | sed 's/ *$//; s/^/      /'
    echo "    or is in a tool cache that ignores itself, named:"
    echo "      ${SELF_IGNORED_CACHE_DIRS[*]}"
    echo "    (its .gitignore is only \"*\" and it has the tool's CACHEDIR.TAG);"
    echo "    dist, build, .wrangler and ignored files such as .coverage keep it."
    echo "    Then the parent directories that removal emptied (rmdir only)"
    echo "  • Feature branches for closed issues (feature/issue-*)"
    echo "  • Loom tmux sessions (loom-*)"
    echo ""
    echo "Safety nets:"
    echo "  • Age thresholds (recursive for git trees; configurable at top of script)"
    echo "  • Open-handle check via lsof (skips dirs with active processes)"
    echo "  • Active worktree check, symlink-safe (never touches files inside live worktrees)"
    echo "  • WIP check (never deletes uncommitted or unpushed git work)"
    echo "  • GitHub issue status check (only cleans issue worktrees for CLOSED issues)"
    echo "  • Tool-native commands when possible (cargo clean, uv cache prune);"
    echo "    registered worktrees removed via git worktree remove, never rm -rf"
    echo "  • Ignored-file check outside the managed worktree roots (an ignored .env"
    echo "    or data file keeps the worktree)"
    echo "  • Unmounted-volume check before pruning missing worktree records"
    echo "  • Runtime projects (MCP servers in Claude/Codex/Cursor configs, CLIs"
    echo "    linked onto PATH or npm-linked, Loom keepBuildArtifacts) keep their"
    echo "    node_modules, target/, venvs and build/ regardless of age"
    echo ""
    echo "Options:"
    echo "  -h, --help         Show this help message"
    echo "  -V, --version      Print version and exit"
    echo "  -c, --check        Check how much space would be freed (dry run)"
    echo "  -a, --aggressive   Also run 'docker system prune -af --volumes'"
    echo "  --system-only | --projects-only | --worktrees-only    Select one phase"
    echo "  --project DIR      Select a workspace (repeatable, or set CLEAN_PROJECTS)"
    echo "  --json             Write a JSON summary to stdout and progress to stderr"
    echo "  --config FILE      Read settings from FILE instead of the default config file"
    echo "  --show-config      Print every setting, its value and its source, then exit"
    echo ""
    echo "Config file (optional): \${XDG_CONFIG_HOME:-~/.config}/clean/config.toml"
    echo "  [workspace]   dirs = [\"~/code\"], keep_projects = [\"name\"]"
    echo "  [thresholds]  venv_days, pycache_days, target_days, node_modules_days,"
    echo "                worktree_days, lake_days, tmp_clone_hours, sccache_min_mib,"
    echo "                home_scratch_days"
    echo "  [scratch]     roots, pattern, tmp_days, session_days, scratch_days, npx_days,"
    echo "                home_globs, cache_globs"
    echo "  [retention]   codex_sessions_days (off unless set; at least 7)"
    echo "  Precedence: flag > environment > config file > built-in default."
    echo "  Unknown keys, wrong types and unsafe workspace dirs are errors."
    echo ""
    echo "Environment:"
    echo "  CLEAN_CONFIG       Config file path (same as --config)"
    echo "  CLEAN_PROJECT_DIR  Override project directory (default: workspace.dirs,"
    echo "                     else auto-detect ~/GitHub, ~/Projects, ~/repos, ~/src)"
    echo "  CLEAN_KEEP_PROJECTS  Colon-separated project names whose artifacts"
    echo "                     are never cleaned (e.g. squad:my-mcp-server)"
    echo ""
    echo "Examples:"
    echo "  clean                              # Run cleanup"
    echo "  clean --check                      # Preview what would be cleaned"
    echo "  clean --aggressive                 # Include destructive Docker prune"
    echo "  CLEAN_PROJECT_DIR=~/code clean     # Custom project directory"
    exit 0
fi

# --show-config only reads settings: no run log, no macOS check, no cleanup.
show_config=false
for arg in "$@"; do
    [ "$arg" != --show-config ] || show_config=true
done
if [ "$show_config" = true ]; then
    show_args=()
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --show-config) ;;
            --config)
                [ "$#" -ge 2 ] && [ -n "$2" ] || { echo "clean: --config requires a file" >&2; exit 2; }
                show_args=(--config "$2"); shift ;;
            *) echo "clean: --show-config accepts only --config FILE" >&2; exit 2 ;;
        esac
        shift
    done
    exec python3 -I -B "$SCRIPT_DIR/scripts/config.py" show ${show_args[@]+"${show_args[@]}"}
fi

with_run_log "$@"
unset _CLEAN_RECORDING
die() { echo "clean: $*" >&2; exit 2; }

[ "$(uname -s)" = Darwin ] || die "cleanup requires macOS; no cleanup phases were run"

add_project() {
    local path existing
    [ -n "$1" ] && path=$(cd -- "$1" && pwd -P) || die "invalid project directory '$1'"
    [ "$path" != / ] || die "the filesystem root cannot be a project"
    for existing in "${PROJECTS[@]}"; do
        [ "$path" != "$existing" ] || return 0
    done
    PROJECTS+=("$path")
}
if [ "${CLEAN_PROJECTS+x}" ]; then
    EXPLICIT_PROJECTS=true
    case ":$CLEAN_PROJECTS:" in *::*) die "CLEAN_PROJECTS contains an empty path" ;; esac
    IFS=: read -r -a paths <<< "$CLEAN_PROJECTS"
    for project in "${paths[@]}"; do add_project "$project"; done
fi
while [ "$#" -gt 0 ]; do
    case "$1" in
        --check|-c) CHECK_MODE=true ;;
        --aggressive|-a) AGGRESSIVE_MODE=true ;;
        --json) JSON_MODE=true ;;
        --project)
            [ "$#" -ge 2 ] || die "--project requires a directory"
            EXPLICIT_PROJECTS=true; add_project "$2"; shift ;;
        --config)
            [ "$#" -ge 2 ] && [ -n "$2" ] || die "--config requires a file"
            CONFIG_FLAG=$2; shift ;;
        --system-only|--projects-only|--worktrees-only)
            [ -z "$PHASE" ] || [ "$PHASE" = "$1" ] || die "select only one cleanup phase"
            PHASE=$1 ;;
        *) die "unknown option '$1'" ;;
    esac
    shift
done
# --project and CLEAN_PROJECTS name projects directly. Refuse the home
# directory, its ancestors and folders such as ~/Library, compared by identity
# so that another spelling of one is caught; refuse too if the check cannot run.
if [ "${#PROJECTS[@]}" -gt 0 ]; then
    python3 -I -B "$SCRIPT_DIR/scripts/config.py" projects "${PROJECTS[@]}" || exit 2
fi
case "$PHASE" in
    --system-only) RUN_PROJECTS=false; RUN_WORKTREES=false ;;
    --projects-only) RUN_SYSTEM=false; RUN_WORKTREES=false ;;
    --worktrees-only) RUN_SYSTEM=false; RUN_PROJECTS=false ;;
esac

# Optional config file. Without one (and without --config / CLEAN_CONFIG) the
# loader runs only to validate the workspace that CLEAN_PROJECT_DIR or
# auto-detection selected; otherwise the environment/defaults above apply.
# scripts/config.py resolves flag > env > file > default and validates the
# file; any error aborts here, before anything is cleaned.
PROJECT_DIRS=()
VALIDATED_DIRS=()
WORKSPACE_LABEL="workspace.dirs entry"
[ -z "$PROJECT_DIR" ] || PROJECT_DIRS=("$PROJECT_DIR")
KEEP_PROJECTS=${CLEAN_KEEP_PROJECTS:-}
KEEP_REASON=CLEAN_KEEP_PROJECTS
# Set only by [retention] in the config file. Start empty: bash imports
# environment variables as shell variables, so one of this name must not leak in.
RETENTION_CODEX_SESSIONS_DAYS=""
# Home scratch directories: set only by the config file, never the environment.
HOME_SCRATCH_DAYS=7
HOME_SCRATCH_GLOBS=()
CACHE_SCRATCH_GLOBS=()
if [ -n "$CONFIG_FLAG" ] || [ -n "${CLEAN_CONFIG:-}" ] \
    || [ -e "${XDG_CONFIG_HOME:-$HOME/.config}/clean/config.toml" ] \
    || [ -L "${XDG_CONFIG_HOME:-$HOME/.config}/clean/config.toml" ] \
    || { [ -n "$PROJECT_DIR" ] && [ "$EXPLICIT_PROJECTS" = false ]; }; then
    cfg=$(python3 -I -B "$SCRIPT_DIR/scripts/config.py" load ${CONFIG_FLAG:+--config "$CONFIG_FLAG"}) || exit 2
    PROJECT_DIRS=()
    KEEP_PROJECTS=""
    # Start empty: bash imports environment variables as shell variables, so
    # an inherited scratch_roots would otherwise seed the list unvalidated.
    scratch_roots=""
    while IFS=$'\t' read -r key source value; do
        case "$key" in
            "") ;;
            WORKSPACE_DIR)
                PROJECT_DIRS+=("$value")
                VALIDATED_DIRS+=("$value")
                case "$source" in
                    env) WORKSPACE_LABEL=CLEAN_PROJECT_DIR ;;
                    default) WORKSPACE_LABEL="auto-detected workspace" ;;
                    *) WORKSPACE_LABEL="workspace.dirs entry" ;;
                esac ;;
            KEEP_PROJECT)
                KEEP_PROJECTS="${KEEP_PROJECTS:+$KEEP_PROJECTS:}$value"
                [ "$source" = env ] || KEEP_REASON=workspace.keep_projects ;;
            VENV_AGE_DAYS) VENV_AGE_DAYS=$value ;;
            PYCACHE_AGE_DAYS) PYCACHE_AGE_DAYS=$value ;;
            TARGET_AGE_DAYS) TARGET_AGE_DAYS=$value ;;
            NODE_MODULES_AGE_DAYS) NODE_MODULES_AGE_DAYS=$value ;;
            WORKTREE_AGE_DAYS) WORKTREE_AGE_DAYS=$value ;;
            LAKE_AGE_DAYS) LAKE_AGE_DAYS=$value ;;
            TMP_AGE_HOURS) TMP_AGE_HOURS=$value ;;
            # Sweep settings, emitted only when the file sets them, reach
            # scripts/system_sweep.py as the variables it already reads.
            SCRATCH_ROOT) scratch_roots="${scratch_roots:+$scratch_roots:}$value" ;;
            SCRATCH_PATTERN) export CLEAN_SCRATCH_PATTERN=$value ;;
            SCRATCH_TMP_DAYS) export CLEAN_TMP_AGE_DAYS=$value ;;
            SCRATCH_SESSION_DAYS) export CLEAN_SESSION_AGE_DAYS=$value ;;
            SCRATCH_SCRATCH_DAYS) export CLEAN_SCRATCH_AGE_DAYS=$value ;;
            SCRATCH_NPX_DAYS) export CLEAN_NPX_AGE_DAYS=$value ;;
            SCCACHE_MIN_MIB) export CLEAN_SCCACHE_MIN_MIB=$value ;;
            RETENTION_CODEX_SESSIONS_DAYS) RETENTION_CODEX_SESSIONS_DAYS=$value ;;
            HOME_SCRATCH_DAYS) HOME_SCRATCH_DAYS=$value ;;
            HOME_SCRATCH_GLOB) HOME_SCRATCH_GLOBS+=("$value") ;;
            CACHE_SCRATCH_GLOB) CACHE_SCRATCH_GLOBS+=("$value") ;;
            *) die "internal error: unexpected config key '$key'" ;;
        esac
    done <<< "$cfg"
    [ -z "${scratch_roots:-}" ] || export CLEAN_SCRATCH_ROOTS=$scratch_roots
fi
for value in "$VENV_AGE_DAYS" "$TMP_AGE_HOURS" "$PYCACHE_AGE_DAYS" "$TARGET_AGE_DAYS" "$NODE_MODULES_AGE_DAYS" "$WORKTREE_AGE_DAYS" "$LAKE_AGE_DAYS"; do
    [[ "$value" =~ ^[1-9][0-9]{0,4}$ ]] || die "age thresholds must be positive decimal integers (1–99999)"
done
[[ "$HOME_SCRATCH_DAYS" =~ ^[1-9][0-9]{0,4}$ ]] || die "age thresholds must be positive decimal integers (1–99999)"

# scripts/config.py validated each workspace dir (workspace.dirs entry,
# CLEAN_PROJECT_DIR or auto-detected) and emitted its canonical physical
# path. Listing happens later, so confirm the path is still that directory: not a symlink, and still its own physical path. A directory
# swapped for a symlink (to the home directory, say) after validation would
# otherwise have its target's children listed as projects.
verify_workspace_dir() {
    local validated
    for validated in ${VALIDATED_DIRS[@]+"${VALIDATED_DIRS[@]}"}; do
        [ "$validated" = "$1" ] || continue
        [ ! -L "$1" ] && [ "$(cd -- "$1" 2>/dev/null && pwd -P)" = "$1" ] \
            || die "$WORKSPACE_LABEL '$1' changed after it was validated; refusing to treat its children as projects"
    done
}
if [ "$EXPLICIT_PROJECTS" = false ]; then
    if [ "${#PROJECT_DIRS[@]}" -gt 0 ]; then
        for PROJECT_DIR in "${PROJECT_DIRS[@]}"; do
            [ -d "$PROJECT_DIR" ] || die "invalid CLEAN_PROJECT_DIR '$PROJECT_DIR'"
            verify_workspace_dir "$PROJECT_DIR"
            for project in "$PROJECT_DIR"/*; do
                [ -d "$project" ] && [ ! -L "$project" ] || continue
                add_project "$project"
            done
            # Again after listing, in case it was swapped while being listed.
            verify_workspace_dir "$PROJECT_DIR"
        done
    elif [ -n "$PHASE" ] && [ "$RUN_SYSTEM" = false ]; then
        die "select a workspace with --project or CLEAN_PROJECT_DIR"
    fi
fi

# Git hooks export paths which would override every subsequent git -C.
if command -v git >/dev/null; then
    git_env=$(git rev-parse --local-env-vars) || die "cannot identify repository-local Git environment"
    for key in $git_env; do unset "$key"; done
    unset GIT_CEILING_DIRECTORIES GIT_DISCOVERY_ACROSS_FILESYSTEM
fi
# One private, ephemeral journal also captures events in piped shell loops.
run_dir=$(mktemp -d -t clean-events)
CLEAN_EVENT_FILE="$run_dir/events"
: > "$CLEAN_EVENT_FILE"
export CLEAN_EVENT_FILE
exec 3>&1
[ "$JSON_MODE" = false ] || exec 1>&2
finish() {
    local result=$?
    trap - EXIT
    python3 -B "$SCRIPT_DIR/scripts/summary.py" "$CLEAN_EVENT_FILE" "$JSON_MODE" "$CHECK_MODE" "$result" >&3 || result=$?
    rm -f "$CLEAN_EVENT_FILE" "$CLEAN_EVENT_FILE.candidates" "$run_dir/activity.json" "$run_dir/activity.json.dirs" \
        "$run_dir/worktrees" "$run_dir/ignored" "$run_dir/scratch-walk" "$run_dir/scratch-lock"
    rm -rf -- "$run_dir/npm"
    rmdir "$run_dir"
    exit "$result"
}
trap finish EXIT
source "$SCRIPT_DIR/scripts/terminal.sh"
record_item() { printf '%s\0' "$1" "$2" "$3" "${4:-0}" >> "$CLEAN_EVENT_FILE"; }
step_failed() { term_line failed "  Failed" "  $1 ($2)" >&2; record_item failed "$1" "$2"; }
keep_item() { term_line kept "  Kept" "  $1 ($2)"; record_item kept "$1" "$2"; }

# Every mode: read-only probes (git status) may otherwise refresh a worktree
# index, which bumps its mtime and makes an idle tree look recently active.
export GIT_OPTIONAL_LOCKS=0
if [ "$CHECK_MODE" = true ]; then
    run_mode="Dry run"
else
    run_mode="Disk cleanup"
fi
[ "$AGGRESSIVE_MODE" = false ] || run_mode="$run_mode (aggressive)"
term_line heading "clean $VERSION" "  ·  $run_mode"
echo ""

# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

if ! command -v timeout >/dev/null; then
    timeout() {
        python3 -B -c 'import subprocess, sys
try:
    sys.exit(subprocess.run(sys.argv[2:], timeout=int(sys.argv[1])).returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)' "$@"
    }
fi

get_size() {
    du -sh "$1" 2>/dev/null | cut -f1
}

get_size_kib() {
    local usage
    usage=$(du -sk "$1") || return 1
    echo "${usage%%[[:space:]]*}"
}

bytes_to_human() {
    local bytes=$1
    if [ $bytes -lt 1024 ]; then
        echo "${bytes}K"
    elif [ $bytes -lt 1048576 ]; then
        echo "$((bytes / 1024))M"
    else
        echo "$((bytes / 1024 / 1024))G"
    fi
}

# Check if directory is older than N days (precise to seconds via stat -f %m, macOS only)
is_older_than_days() {
    local dir="$1"
    local days="$2"
    local current_time=$(date +%s)
    local dir_time=$(stat -f %m "$dir" 2>/dev/null || echo "")
    # Unstatable ⇒ err on the side of "not old enough to delete"
    [ -n "$dir_time" ] || return 1
    local threshold_seconds=$(( days * 86400 ))
    local age_seconds=$(( current_time - dir_time ))
    [ $age_seconds -gt $threshold_seconds ]
}

# Hours-based variant for short-lived scratch dirs
is_older_than_hours() {
    local dir="$1"
    local hours="$2"
    local current_time=$(date +%s)
    local dir_time=$(stat -f %m "$dir" 2>/dev/null || echo "")
    [ -n "$dir_time" ] || return 1
    local threshold_seconds=$(( hours * 3600 ))
    local age_seconds=$(( current_time - dir_time ))
    [ $age_seconds -gt $threshold_seconds ]
}

# Recursive activity check. A directory's own mtime only changes when a DIRECT
# child is added/removed/renamed — editing files deeper in the tree does not
# bump it, so root-mtime-only staleness flags actively-used worktrees as
# "stale". These return 0 (true) if ANYTHING in the tree (including .git —
# commits and fetches count as activity) was modified within the window.
# Git bookkeeping that a read-only probe can rewrite (index, index.lock,
# FETCH_HEAD, worktrees/*/index) is pruned so earlier scans cannot keep a tree
# looking active; so is the mtime of the gitdir directories that hold them
# (.git, .git/worktrees/<name>), which an index rewrite (lock + rename) bumps.
# Commits, ref updates, logs, HEAD and work-tree files still count.
# -print -quit exits on the first recent path found, so live trees are cheap.
# A find error reports "recent activity" so the caller keeps the item.
has_recent_activity_find() {
    local dir="$1"
    shift
    local found
    found=$(/usr/bin/find "$dir" \( -path '*/.git/index' -o -path '*/.git/index.lock' \
        -o -path '*/.git/FETCH_HEAD' -o -path '*/.git/worktrees/*/index' \) -prune \
        -o "$@" ! \( -type d \( -name .git -o -path '*/.git/worktrees/*' ! -path '*/.git/worktrees/*/*' \) \) \
        -print -quit) || return 0
    [ -n "$found" ]
}

has_recent_activity_days() {
    has_recent_activity_find "$1" -mtime -"$2"
}

has_recent_activity_hours() {
    has_recent_activity_find "$1" -mmin -"$(( $2 * 60 ))"
}

source "$SCRIPT_DIR/scripts/build-artifacts.sh"

# Succeeds when relative path $1 is where Lake clones a dependency:
# .lake/packages/<dep>, at the top of the tree or below any directory.
# SwiftPM's .build/checkouts/<dep> is deliberately not one: its origin is a
# bare mirror inside the same .build, so "pushed" there proves nothing.
dependency_checkout() {
    local parent="${1%/*}"
    [ "$parent" != "$1" ] || return 1
    case "/$parent" in
        */.lake/packages) return 0 ;;
    esac
    return 1
}

# Prints why the git repo/worktree at $1 holds work that exists nowhere else,
# and succeeds; fails, printing nothing, when it holds none. Work is:
# uncommitted/untracked files, commits ahead of upstream, or — when no
# upstream is configured (the norm for agent scratch worktrees) — a HEAD that
# no remote ref contains; and also what `git status` never shows and
# `git worktree remove` does not refuse: a nested repository anywhere below
# (even in an ignored directory; a dependency checkout only when it holds
# such work itself), an index entry flagged skip-worktree or
# assume-unchanged (local edits to it are invisible; sparse checkouts are
# therefore always kept), an in-progress rebase, am, merge, cherry-pick,
# revert or bisect, and per-worktree refs. Any probe that fails counts as
# work. Non-git dirs count as work so callers preserve them. Runs in a
# subshell (pipefail stays local).
# With $2 = dependency ($1 is a dependency checkout), a commit that any tag
# contains also counts as being on the remote: Lake fetches every upstream
# tag, and many (nightly and release tags) sit on no remote branch. Nothing
# reachable from a tag is protected there, including a tag made by hand.
# In return the checkout must be a clone of its own with a remote elsewhere:
# its .git is a real directory that is git's git dir, common dir and the
# .git of its working tree (a .git file, a .git git does not recognise, a
# commondir or core.worktree redirection would have the probes below judge
# another repository or another directory, or skip the full-clone checks),
# and every remote URL is https, http, ssh or git, or user@host:path (a
# local path may lie inside the tree being removed).
unpushed_reason() (
    set -o pipefail
    wt="$1"
    generic="uncommitted/unpushed"
    also_on_remote=""
    [ "${2:-}" != dependency ] || also_on_remote="--tags"

    if ! git -C "$wt" rev-parse --git-dir >/dev/null 2>&1; then
        echo "$generic"; exit 0
    fi
    if [ -n "$also_on_remote" ]; then
        if [ ! -d "$wt/.git" ] || [ -L "$wt/.git" ] \
           || ! own=$(cd "$wt/.git" 2>/dev/null && pwd -P) \
           || ! resolved=$(cd "$(git -C "$wt" rev-parse --absolute-git-dir 2>/dev/null)" 2>/dev/null && pwd -P) \
           || [ "$resolved" != "$own" ] \
           || ! common=$(cd "$wt" 2>/dev/null && cd "$(git rev-parse --git-common-dir 2>/dev/null)" 2>/dev/null && pwd -P) \
           || [ "$common" != "$own" ] \
           || ! top=$(cd "$(git -C "$wt" rev-parse --show-toplevel 2>/dev/null)" 2>/dev/null && pwd -P) \
           || [ "$top/.git" != "$own" ]; then
            echo "not a clone of its own"; exit 0
        fi
        if ! names=$(git -C "$wt" remote) || [ -z "$names" ]; then
            echo "no remote"; exit 0
        fi
        while IFS= read -r name; do
            if ! urls=$(git -C "$wt" remote get-url --all "$name") || [ -z "$urls" ] \
               || ! pushurls=$(git -C "$wt" remote get-url --push --all "$name"); then
                echo "could not read remote $name"; exit 0
            fi
            while IFS= read -r url; do
                # Git reads anything with a "/" before its first ":" as a
                # local path, so only a slash-free user@host counts as scp form.
                case "$url" in
                    https://?*|http://?*|ssh://?*|git://?*) ;;
                    *://*|*::*|*/*:*|*' '*)
                        echo "remote $name is not a network URL"; exit 0 ;;
                    ?*@?*:?*)
                        case "${url%%:*}" in
                            */*) echo "remote $name is not a network URL"; exit 0 ;;
                        esac ;;
                    *)  echo "remote $name is not a network URL"; exit 0 ;;
                esac
            done <<< "$urls"$'\n'"$pushurls"
        done <<< "$names"
    fi

    if [ -d "$wt/.git" ]; then
        # Removing a full clone also removes refs and other worktrees' metadata.
        refs=$(git -C "$wt" rev-list -1 --all --not --remotes $also_on_remote) || { echo "$generic"; exit 0; }
        if [ -n "$refs" ] || git -C "$wt" rev-parse --verify -q refs/stash >/dev/null; then
            echo "$generic"; exit 0
        fi
        worktrees=$(git -C "$wt" worktree list --porcelain) || { echo "$generic"; exit 0; }
        [ "$(awk '/^worktree / {n++} END {print n+0}' <<< "$worktrees")" = 1 ] || { echo "$generic"; exit 0; }
    fi
    # A nested repository's commits live only in its own .git (a file or a
    # directory), which removal deletes with it. git status hides one inside
    # an ignored directory. The search skips our own .git, follows no
    # symlinks and visits every nested .git; a failed search keeps.
    # A dependency checkout a build tool cloned (dependency_checkout) keeps
    # its host only when it holds such work itself: this same function judges
    # it. Any other nested repository always keeps its host. Stopping at the
    # first reason ends find early, so a reason outranks the pipeline status.
    if ! nested_reason=$(cd "$wt" && /usr/bin/find . -mindepth 1 -path ./.git -prune -o -name .git -prune -print0 2>/dev/null \
            | while IFS= read -r -d '' nested; do
                  nested=${nested#./}
                  nested=${nested%/.git}
                  if ! dependency_checkout "$nested"; then
                      echo "nested repository: $nested"; break
                  fi
                  if reason=$(unpushed_reason "$PWD/$nested" dependency < /dev/null); then
                      echo "nested repository: $nested ($reason)"; break
                  fi
              done); then
        nested_reason=${nested_reason:-could not search for nested repositories}
    fi
    if [ -n "$nested_reason" ]; then
        echo "$nested_reason"; exit 0
    fi
    if ! changes=$(git -C "$wt" status --porcelain --untracked-files=all) || [ -n "$changes" ]; then
        echo "$generic"; exit 0
    fi
    # `git ls-files -v`: S = skip-worktree, a lowercase tag = assume-unchanged.
    if ! flagged=$(git -C "$wt" -c core.quotePath=false ls-files -v \
                   | awk 'f == "" && /^([a-z]|S) / { f = $0 } END { print f }'); then
        echo "could not read index flags"; exit 0
    fi
    case "$flagged" in
        "S "*) echo "skip-worktree file: ${flagged#S }"; exit 0 ;;
        ?" "*) echo "assume-unchanged file: ${flagged#? }"; exit 0 ;;
    esac
    if ! git_dir=$(git -C "$wt" rev-parse --absolute-git-dir 2>/dev/null); then
        echo "$generic"; exit 0
    fi
    for op in "rebase-merge:rebase" "rebase-apply:rebase or am" "MERGE_HEAD:merge" \
              "CHERRY_PICK_HEAD:cherry-pick" "REVERT_HEAD:revert" "sequencer:cherry-pick or revert" \
              "BISECT_START:bisect"; do
        if [ -e "$git_dir/${op%%:*}" ] || [ -L "$git_dir/${op%%:*}" ]; then
            echo "${op#*:} in progress: $git_dir/${op%%:*}"; exit 0
        fi
    done
    if ! ref=$(git -C "$wt" for-each-ref --count=1 --format='%(refname)' refs/worktree refs/bisect); then
        echo "$generic"; exit 0
    fi
    if [ -n "$ref" ]; then
        echo "per-worktree ref: $ref"; exit 0
    fi

    if git -C "$wt" rev-parse --verify --quiet '@{u}' >/dev/null 2>&1; then
        unpushed=$(git -C "$wt" rev-list --count '@{u}..HEAD' 2>/dev/null || echo 1)
        if [ "${unpushed:-1}" -gt 0 ]; then echo "$generic"; exit 0; fi
    else
        # No upstream (a detached HEAD has none): HEAD must be reachable from
        # SOME remote ref, else the commits only exist locally.
        on_remote=$(git -C "$wt" branch -r --contains HEAD 2>/dev/null | head -1) || true
        if [ -z "$on_remote" ] && [ -n "$also_on_remote" ]; then
            on_remote=$(git -C "$wt" tag --contains HEAD 2>/dev/null | head -1) || true
        fi
        if [ -z "$on_remote" ]; then
            echo "$generic: HEAD $(git -C "$wt" rev-parse --short HEAD 2>/dev/null) is on no remote"; exit 0
        fi
    fi

    exit 1
)

# A locked worktree is only safe to unlock when its lock names an owner process
# that no longer exists. Claude Code writes `... (pid N start <lstart>)`.
# Any other lock is the owner's explicit request to keep the worktree.
#
# Fail-safe rule for a PID that is still alive: `ps -o lstart=` output depends
# on the locale and timezone, and the lock may have been written under different
# ones, so a start time that merely looks different does not prove the PID was
# reused. We treat the PID as reused only when both timestamps have the C-locale
# shape `Www Mmm D HH:MM:SS YYYY` and their seconds differ (timezone offsets are
# whole minutes, so seconds are the same in every timezone). Anything else (no
# recorded start, an unparseable or localized timestamp, matching seconds) keeps
# the worktree. A reused PID can therefore keep a worktree locked forever; that
# is acceptable, unlocking a live owner's worktree is not.
#
# The owner counts as gone only when `ps` provably works in this run (it reports
# our own start time) and then reports nothing for the owner's PID. A failing
# `ps` (sandbox, permissions, missing binary) keeps the worktree, as an `lsof`
# failure does in has_open_handles.
release_stale_lock() {
    local project="$1" wt="$2" git_dir reason pid start now shape start_s now_s
    if ! git_dir=$(git -C "$wt" rev-parse --absolute-git-dir 2>/dev/null); then
        keep_item "$wt" "lock state unreadable"
        return 1
    fi
    [ -f "$git_dir/locked" ] || return 0
    reason=$(head -1 "$git_dir/locked")
    pid=$(sed -nE 's/.*\(pid ([0-9]+) start ([^)]*)\).*/\1/p' <<< "$reason")
    start=$(sed -nE 's/.*\(pid ([0-9]+) start ([^)]*)\).*/\2/p' <<< "$reason")
    if [ -z "$pid" ]; then
        keep_item "$wt" "locked: ${reason:-no reason given}"
        return 1
    fi
    if [ -z "$(LC_ALL=C ps -p $$ -o lstart= 2>/dev/null)" ]; then
        keep_item "$wt" "locked by process $pid; ps unavailable, owner status unknown"
        return 1
    fi
    # Gone means ps exits non-zero with no output; anything else is alive.
    if now=$(LC_ALL=C ps -p "$pid" -o lstart= 2>/dev/null) || [ -n "$now" ]; then
        # Collapse ps's padding without word-splitting (no glob expansion).
        now=$(printf '%s' "$now" | tr -s ' ' | sed 's/^ //; s/ $//')
        start=$(printf '%s' "$start" | tr -s ' ' | sed 's/^ //; s/ $//')
        shape='^[A-Z][a-z]{2} [A-Z][a-z]{2} [0-9]{1,2} [0-9]{2}:[0-9]{2}:[0-9]{2} [0-9]{4}$'
        start_s=$(grep -E "$shape" <<< "$start" | sed -E 's/.*:([0-9]{2}) [0-9]{4}$/\1/') || true
        now_s=$(grep -E "$shape" <<< "$now" | sed -E 's/.*:([0-9]{2}) [0-9]{4}$/\1/') || true
        if [ -z "$start_s" ] || [ -z "$now_s" ] || [ "$start_s" = "$now_s" ]; then
            keep_item "$wt" "locked by running process $pid"
            return 1
        fi
    fi
    [ "$CHECK_MODE" = true ] && return 0
    if ! (cd "$project" && git worktree unlock "$wt"); then
        step_failed "$wt" "unlock stale worktree lock"
        return 1
    fi
}

# Remove a registered worktree via git. No --force and no rm -rf fallback: if
# git refuses (e.g. files appeared between our checks and now), report git's
# reason and leave it for a future run.
remove_registered_worktree() {
    local project="$1" wt="$2" err
    if err=$(cd "$project" && git worktree remove "$wt" 2>&1); then
        return 0
    fi
    err=$(printf '%s\n' "$err" | grep -m1 -E '^(fatal|error):' || printf '%s\n' "$err" | head -1)
    step_failed "$wt" "git worktree remove refused: ${err#*: }"
    return 1
}

# Prints the paths of the linked worktrees (never the main checkout) that have
# branch $2 of repo $1 checked out, one per line, whether or not their
# directories still exist.
# Fails when git cannot list the worktrees, so callers never read an error as
# "not checked out anywhere".
branch_worktrees() {
    local list common admin wt
    list=$(git -C "$1" worktree list --porcelain 2>/dev/null) || return 1
    awk -v ref="refs/heads/$2" '
        /^worktree / { path = substr($0, 10); n++; next }
        $0 == "branch " ref && n > 1 { print path }' <<< "$list"
    # A worktree in the middle of a rebase or bisect lists a detached HEAD,
    # but the branch is still in use there (as git itself treats it).
    common=$(cd "$1" && cd "$(git rev-parse --git-common-dir 2>/dev/null)" && pwd -P) || return 1
    for admin in "$common"/worktrees/*/; do
        [ -f "$admin/gitdir" ] || continue
        if [ "$(cat "$admin/rebase-merge/head-name" 2>/dev/null)" = "refs/heads/$2" ] \
           || [ "$(cat "$admin/rebase-apply/head-name" 2>/dev/null)" = "refs/heads/$2" ] \
           || [ "$(cat "$admin/BISECT_START" 2>/dev/null)" = "$2" ]; then
            wt=$(cat "$admin/gitdir") || return 1
            echo "${wt%/.git}"
        fi
    done
}

# Succeeds when directory $1 exists and is reached without any symlink: its
# physical path (pwd -P) is exactly $1. Fails if it is missing or unresolvable.
is_physical_dir() {
    local real
    real=$(cd "$1" 2>/dev/null && pwd -P) && [ "$real" = "$1" ]
}

# Decides whether path $2 is a worktree this tool manages for project $1 (a
# physical path). It succeeds only when $2 sits at least one component below
# <project>/.loom/worktrees or <project>/.claude/worktrees, that root is a real
# directory (not a symlink, e.g. to another disk), and $2 itself resolves to
# the same physical path. On failure it prints the reason to keep the item.
managed_worktree_reason() {
    local project="$1" path="$2" root found=""
    for root in "$project/.loom/worktrees" "$project/.claude/worktrees"; do
        case "$path" in "$root"/?*) found=$root; break ;; esac
    done
    if [ -z "$found" ]; then
        echo "outside managed roots"; return 1
    fi
    if [ ! -e "$found" ] && [ ! -L "$found" ]; then
        echo "worktree root missing"; return 1
    fi
    if ! is_physical_dir "$found"; then
        echo "symlinked worktree root"; return 1
    fi
    if [ ! -e "$path" ] && [ ! -L "$path" ]; then
        echo "missing"; return 1
    fi
    if ! is_physical_dir "$path"; then
        echo "reached through a symlink or unresolvable"; return 1
    fi
}

# Worktree paths a --check run previews as removed (physical paths) or pruned
# (record paths); the closed-issue branch step treats them as gone.
WT_WOULD_REMOVE=""
REMOVED_WORKTREES=""   # physical paths removed in this run
PRUNE_DONE=""          # repos whose prunable records were already handled
TMP_PASS_PATHS=""      # physical paths the /tmp clone pass already evaluated

# Reads the worktrees of repo $1 from `git worktree list --porcelain -z`
# (NUL-safe) into parallel arrays. Index 0 is the main worktree. Fails when
# git cannot list them, so callers never read an error as "no worktrees".
load_worktrees() {
    local raw="$run_dir/worktrees" field i=-1
    WT_PATH=(); WT_HEAD=(); WT_BARE=(); WT_PRUNABLE=(); WT_COUNT=0
    if ! git -C "$1" worktree list --porcelain -z > "$raw" 2>/dev/null; then
        rm -f "$raw"
        return 1
    fi
    while IFS= read -r -d '' field; do
        case "$field" in
            "worktree "*)
                i=$((i + 1))
                WT_PATH[i]=${field#worktree }; WT_HEAD[i]=""
                WT_BARE[i]=false; WT_PRUNABLE[i]=false
                continue ;;
        esac
        [ "$i" -ge 0 ] || continue
        case "$field" in
            "HEAD "*) WT_HEAD[i]=${field#HEAD } ;;
            bare) WT_BARE[i]=true ;;
            prunable|"prunable "*) WT_PRUNABLE[i]=true ;;
        esac
    done < "$raw"
    rm -f "$raw"
    WT_COUNT=$((i + 1))
}

# Decides whether the directory of a worktree record git calls prunable is
# provably gone. git cannot tell a deleted directory from one on a volume that
# is not mounted right now, so this succeeds only when the deepest existing
# ancestor of $1 is a real directory reached without any symlink (a dangling
# symlink may point at an unmounted disk) and, for a path under a mount-style
# root (/Volumes/<x>, /mnt/<x>, /media/<user>/<x>), that volume is mounted: its
# mount point is a real directory on a different device from its parent. Any
# probe that fails counts as "not proven". On failure it prints the reason.
missing_worktree_reason() {
    local path="$1" mount="" rest dir dev parent_dev
    case "$path" in
        /*) ;;
        *) echo "relative path"; return 1 ;;
    esac
    if [ -e "$path" ] || [ -L "$path" ]; then
        echo "directory exists"; return 1
    fi
    case "$path" in
        /Volumes/?*) rest=${path#/Volumes/}; mount=/Volumes/${rest%%/*} ;;
        /mnt/?*) rest=${path#/mnt/}; mount=/mnt/${rest%%/*} ;;
        /media/?*/?*)
            rest=${path#/media/}; mount=/media/${rest%%/*}
            rest=${rest#*/}; mount=$mount/${rest%%/*} ;;
    esac
    if [ -n "$mount" ]; then
        if ! is_physical_dir "$mount" \
           || ! dev=$(/usr/bin/stat -f %d "$mount" 2>/dev/null) \
           || ! parent_dev=$(/usr/bin/stat -f %d "${mount%/*}" 2>/dev/null) \
           || [ -z "$dev" ] || [ "$dev" = "$parent_dev" ]; then
            echo "volume not mounted: $mount"; return 1
        fi
    fi
    dir=${path%/*}
    while [ -n "$dir" ] && [ ! -e "$dir" ] && [ ! -L "$dir" ]; do
        dir=${dir%/*}
    done
    if ! is_physical_dir "${dir:-/}"; then
        echo "${dir:-/} is a symlink or unreadable"; return 1
    fi
}

# Drops the records of linked worktrees of repo $1 whose directories are gone.
# `git worktree prune` has no per-path form, so the repo is pruned only when
# EVERY prunable record is proven gone (missing_worktree_reason) and has a HEAD
# commit some branch, remote or tag contains (else pruning would orphan it).
# Otherwise every record stays and each says why. Locked records are never
# prunable. Each repo is handled once per run, by whichever phase reaches it
# first; --check only previews.
prune_missing_worktrees() {
    local project="$1" i path reason contained blocker="" paths=()
    ! grep -qxF -- "$project" <<< "$PRUNE_DONE" || return 0
    PRUNE_DONE+="$project"$'\n'
    if ! load_worktrees "$project"; then
        keep_item "$project" "cannot list worktrees"
        return 0
    fi
    for ((i = 1; i < WT_COUNT; i++)); do
        [ "${WT_PRUNABLE[i]}" = true ] && [ "${WT_BARE[i]}" = false ] || continue
        path=${WT_PATH[i]}
        if ! reason=$(missing_worktree_reason "$path"); then
            :
        elif ! contained=$(git -C "$project" for-each-ref --count=1 --format=x --contains "${WT_HEAD[i]}" \
                           refs/heads refs/remotes refs/tags 2>/dev/null) || [ -z "$contained" ]; then
            reason="HEAD ${WT_HEAD[i]:-unknown} is on no branch, remote or tag"
        else
            paths+=("$path")
            continue
        fi
        keep_item "$path" "prunable worktree record kept: $reason"
        blocker=$path
    done
    [ "${#paths[@]}" -gt 0 ] || return 0
    if [ -n "$blocker" ]; then
        for path in "${paths[@]}"; do
            keep_item "$path" "prunable worktree record kept: repository has an unverified record $blocker"
        done
        return 0
    fi
    if [ "$CHECK_MODE" = true ]; then
        for path in "${paths[@]}"; do
            term_line would_remove "  Would remove" "  [prunable worktree record] $path"
            record_item would_remove "$path" "prunable worktree record"
            WT_WOULD_REMOVE+="$path"$'\n'
        done
        return 0
    fi
    if ! git -C "$project" worktree prune; then
        step_failed "$project" "git worktree prune"
        return 0
    fi
    if ! load_worktrees "$project"; then
        step_failed "$project" "list worktrees after prune"
        return 0
    fi
    for path in "${paths[@]}"; do
        for ((i = 1; i < WT_COUNT; i++)); do
            [ "${WT_PATH[i]}" != "$path" ] || break
        done
        if [ "$i" -lt "$WT_COUNT" ]; then
            keep_item "$path" "prunable worktree record kept by git"
        else
            term_line removed "  Removed" "  [prunable worktree record] $path"
            record_item removed "$path" "prunable worktree record"
        fi
    done
}

# Succeeds when $1 is exactly (case-sensitively) a REGENERABLE_IGNORED_DIRS name.
regenerable_name() {
    local name
    for name in "${REGENERABLE_IGNORED_DIRS[@]}"; do
        [ "$1" != "$name" ] || return 0
    done
    return 1
}

# Succeeds when ignored record $2 of worktree $1 (relative, exactly as
# `git status --ignored=matching` prints it) is a regenerable artifact: the
# record is itself a directory (ends in "/"), so an ignore pattern matched that
# directory, it is a real directory and not a symlink, and its own name is in
# REGENERABLE_IGNORED_DIRS. Any other record (an ignored file, a file inside
# venv/ ignored by .env or *.key, a directory with another name) fails.
# Git also prints a directory record that no pattern names when the directory
# sits inside an ignored directory holding a tracked file (config/ ignored,
# config/example.yml committed, config/venv/ hand-made), so a record whose
# parent is ignored fails too, as does one whose parent cannot be checked.
ignored_path_regenerable() {
    local wt="$1" rec="$2" path rc=0
    path=${rec%/}
    [ "$path" != "$rec" ] && [ -n "$path" ] || return 1
    regenerable_name "${path##*/}" || return 1
    [ -d "$wt/$path" ] && [ ! -L "$wt/$path" ] || return 1
    case "$path" in */*) ;; *) return 0 ;; esac
    git -C "$wt" check-ignore -q --no-index -- "./${path%/*}" 2>/dev/null || rc=$?
    [ "$rc" -eq 1 ]   # 0: parent ignored; above 1: git failed. Both keep.
}

# Succeeds when ignored record $2 of worktree $1 is the marker Loom writes
# into every worktree it creates so that cleanup tools know it made them: a
# small regular file named .loom-managed at the worktree root whose first
# line is Loom's. Loom rewrites it at will, so it is never the only copy of
# anything. A file of that name with other content is someone's own.
loom_marker() {
    local file="$1/.loom-managed" line="" size
    [ "$2" = .loom-managed ] || return 1
    [ -f "$file" ] && [ ! -L "$file" ] || return 1
    size=$(wc -c < "$file" 2>/dev/null) || return 1
    [ "$size" -le 1024 ] || return 1
    IFS= read -r line < "$file" 2>/dev/null || return 1
    [ "$line" = "# Loom-managed worktree marker" ]
}

# Succeeds when ignored record $2 of worktree $1 is a direct entry (.gitignore,
# CACHEDIR.TAG, README.md, a version directory) of a tool cache that ignores
# itself: a real directory, not a symlink, named exactly as in
# SELF_IGNORED_CACHE_DIRS, holding no tracked file and not inside an ignored
# directory, whose own .gitignore is a small regular file of nothing but "*",
# blank lines and comments, and whose CACHEDIR.TAG is a regular file starting
# with the cache-directory-tag signature (https://bford.info/cachedir/). mypy,
# ruff and pytest write both files. Any other .gitignore line, a negation in
# particular, keeps the worktree.
self_ignored_cache_entry() {
    local wt="$1" path dir name ok=false line star=false size tracked rc=0
    path=${2%/}
    case "$path" in */*) ;; *) return 1 ;; esac
    dir=${path%/*}
    [ -n "$dir" ] && [ -n "${path##*/}" ] || return 1
    for name in "${SELF_IGNORED_CACHE_DIRS[@]}"; do
        [ "${dir##*/}" != "$name" ] || ok=true
    done
    $ok || return 1
    [ -d "$wt/$dir" ] && [ ! -L "$wt/$dir" ] || return 1
    [ -f "$wt/$dir/.gitignore" ] && [ ! -L "$wt/$dir/.gitignore" ] || return 1
    size=$(wc -c < "$wt/$dir/.gitignore" 2>/dev/null) || return 1
    [ "$size" -le 1024 ] || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            '*') star=true ;;
            '' | '#'*) ;;
            *) return 1 ;;
        esac
    done < "$wt/$dir/.gitignore" || return 1
    $star || return 1
    [ -f "$wt/$dir/CACHEDIR.TAG" ] && [ ! -L "$wt/$dir/CACHEDIR.TAG" ] || return 1
    line=""
    IFS= read -r line < "$wt/$dir/CACHEDIR.TAG" 2>/dev/null || [ -n "$line" ] || return 1
    case "$line" in "Signature: 8a477f597d28d172789f06886806bc55"*) ;; *) return 1 ;; esac
    tracked=$(git --literal-pathspecs -C "$wt" ls-files -- "$dir" 2>/dev/null) || return 1
    [ -z "$tracked" ] || return 1
    case "$dir" in */*) ;; *) return 0 ;; esac
    git -C "$wt" check-ignore -q --no-index -- "./${dir%/*}" 2>/dev/null || rc=$?
    [ "$rc" -eq 1 ]   # 0: parent ignored; above 1: git failed. Both keep.
}

# Prints why worktree $1 holds git-ignored content that may be the only copy
# and succeeds; fails, printing nothing, when every ignored path is regenerable.
# Matching mode lists an ignored directory once only when a pattern matches the
# directory itself, and otherwise each ignored path. A failing git status keeps
# the worktree.
unrecoverable_ignored_reason() {
    local out="$run_dir/ignored" rec
    if ! git -C "$1" status --porcelain=v1 -z --ignored=matching --untracked-files=all > "$out" 2>/dev/null; then
        rm -f "$out"
        echo "could not read ignored files"
        return 0
    fi
    while IFS= read -r -d '' rec; do
        case "$rec" in
            '!! '*)
                ! ignored_path_regenerable "$1" "${rec#!! }" || continue
                ! loom_marker "$1" "${rec#!! }" || continue
                ! self_ignored_cache_entry "$1" "${rec#!! }" || continue
                rec="ignored file not regenerable: ${rec#!! }" ;;
            *) rec="uncommitted changes" ;;
        esac
        rm -f "$out"
        echo "$rec"
        return 0
    done < "$out"
    rm -f "$out"
    return 1
}

# After external worktree $1 (a physical path) was removed, removes the parent
# directories its removal left empty (mktemp-style holders): rmdir only, at
# most 5 levels. Stops at the first directory that is not empty or not a real
# directory, a filesystem, volume or temp root, a mount point, a system folder,
# $HOME or one of its direct children, or a directory that is or contains
# $HOME, a temp root, any workspace dir, any workspace project or another
# registered worktree. All are compared by physical path.
remove_empty_parents() {
    local dir="${1%/*}" level=0 p other rel slashes dev parent_dev protected=()
    for p in "$HOME" "${TMPDIR:-/tmp}" /tmp /var/tmp ${PROJECT_DIRS[@]+"${PROJECT_DIRS[@]}"} \
             ${PROJECT_DIR:+"$PROJECT_DIR"}; do
        protected+=("$(cd "$p" 2>/dev/null && pwd -P || echo "$p")")
    done
    while [ "$level" -lt 5 ] && [ -n "$dir" ]; do
        level=$((level + 1))
        is_physical_dir "$dir" || return 0
        case "${dir%/*}" in ""|/Volumes|/mnt|/media|/Users|/private|/private/var|"${protected[0]}") return 0 ;; esac
        if ! dev=$(/usr/bin/stat -f %d "$dir" 2>/dev/null) \
           || ! parent_dev=$(/usr/bin/stat -f %d "${dir%/*}/" 2>/dev/null) \
           || [ -z "$dev" ] || [ "$dev" != "$parent_dev" ]; then
            return 0
        fi
        case "$dir" in
            /private/var/folders/*)
                rel=${dir#/private/var/folders/}
                slashes=${rel//[!\/]/}
                [ "${#slashes}" -ge 3 ] || return 0 ;;
        esac
        for p in ${protected[@]+"${protected[@]}"} ${PROJECTS[@]+"${PROJECTS[@]}"}; do
            case "$p" in "$dir"|"$dir"/*) return 0 ;; esac
        done
        while IFS= read -r other; do
            [ -n "$other" ] && [ "$other" != "$1" ] || continue
            ! grep -qxF -- "$other" <<< "$REMOVED_WORKTREES" || continue
            case "$other" in "$dir"|"$dir"/*) return 0 ;; esac
        done <<< "$ACTIVE_WORKTREES"
        rmdir "$dir" 2>/dev/null || return 0
        term_line removed "    ✓ Removed" " empty parent $dir"
        record_item removed "$dir" "empty worktree parent"
        dir=${dir%/*}
    done
}

# Safety: check if any process has open file handles in this directory.
# Returns 0 (true) if there ARE open handles — caller should skip.
has_open_handles() {
    local dir="$1"
    local result rc
    # lsof exits 1 with no output for a successful search with no matches.
    # Warnings, permission errors and an unavailable lsof all preserve the item.
    if result=$(lsof -nP -Fp +D "$dir" 2>&1); then return 0; else rc=$?; fi
    [ "$rc" -ne 1 ] || [ -n "$result" ]
}

# Build a global list of all active git worktrees across all repos.
# Used as a safety guard so we never delete files inside a live worktree.
# Paths are normalized to physical form (pwd -P) so symlink aliases like
# /tmp vs /private/tmp can't defeat the guard.
discover_active_worktrees() {
    local repo_dir
    for repo_dir in "${PROJECTS[@]}"; do
        [ -e "$repo_dir/.git" ] || continue
        local wts=$(cd "$repo_dir" && git worktree list --porcelain 2>/dev/null \
                    | awk '/^worktree / {print substr($0,10)}')
        local wt
        while IFS= read -r wt; do
            [ -n "$wt" ] || continue
            wt="$(cd "$wt" 2>/dev/null && pwd -P || echo "$wt")"
            ACTIVE_WORKTREES+="$wt"$'\n'
        done <<< "$wts"
    done
}

# Returns 0 (true) if the supplied physical path is inside any active worktree.
# With a second arg "allow-self", an exact match with a worktree root does NOT
# count — used when evaluating a worktree itself for removal, where only
# containment in a DIFFERENT worktree should block.
is_in_active_worktree() {
    local path="$1"
    local allow_self="${2:-}"
    local wt
    [ -n "$ACTIVE_WORKTREES" ] || return 1
    while IFS= read -r wt; do
        [ -z "$wt" ] && continue
        case "$path" in
            "$wt") [ "$allow_self" = "allow-self" ] || return 0 ;;
            "$wt"/*) return 0 ;;
        esac
    done <<< "$ACTIVE_WORKTREES"
    return 1
}

# Projects whose build output another program RUNS IN PLACE: an MCP server an
# agent config launches by path, a CLI linked onto PATH or into the global
# node_modules (`npm link`), or a workspace that sets Loom's
# `clean.keepBuildArtifacts`. Their node_modules/, target/, venvs and build/
# are runtime, not cache, and neither the age test nor lsof can see that: an
# MCP server holds no open handle on a module it has already loaded, and the
# project it runs from may not be edited for weeks. Deleting them broke the
# squad MCP for every agent on the machine (2026-10-15 and 2026-10-19), so
# each per-project artifact pass skips these projects outright.
#
# One line per project: "<project-name><TAB><why>".
RUNTIME_PROJECTS=""

# Resolve a symlink one hop to an absolute physical path (macOS readlink has no
# portable -f before 12.3, so do it by hand).
resolve_link() {
    local link="$1" target
    target="$(readlink "$link" 2>/dev/null)" || return 1
    case "$target" in
        /*) ;;
        *) target="$(dirname "$link")/$target" ;;
    esac
    local dir
    dir="$(cd "$(dirname "$target")" 2>/dev/null && pwd -P)" || { echo "$target"; return 0; }
    echo "$dir/$(basename "$target")"
}

# Print the MCP server paths (command, args, env values) from every
# `mcpServers` object in a JSON file, one per line. Relative paths are resolved
# against $2 (the directory the config applies to); for ~/.claude.json a
# per-project server resolves against that project's key instead. Needs
# python3; without it the caller falls back to a plain string scan.
mcp_json_paths() {
    local file="$1" base="$2"
    python3 - "$file" "$base" <<'PY' 2>/dev/null
import json, os, sys
path, base = sys.argv[1], sys.argv[2]
try:
    data = json.load(open(path))
except Exception:
    sys.exit(1)
def strings(server):
    vals = [server.get("command")] + list(server.get("args") or [])
    vals += list((server.get("env") or {}).values())
    return [v for v in vals if isinstance(v, str)]
def walk(node, here):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "mcpServers" and isinstance(v, dict):
                for server in v.values():
                    if isinstance(server, dict):
                        for s in strings(server):
                            if s.startswith(("./", "../")):
                                print(os.path.normpath(os.path.join(here, s)))
                            elif s.startswith("/"):
                                print(s)
            else:
                walk(v, k if k.startswith("/") and isinstance(v, dict) else here)
    elif isinstance(node, list):
        for v in node:
            walk(v, here)
walk(data, base)
PY
}

# Make each stdin path absolute against $1 (relative paths are resolved
# physically, so "../squad/x" lands in squad, not in $1). A helper rather than
# an inline loop: bash 3.2 cannot parse an unbalanced case pattern inside $(...).
absolutize_paths() {
    local base="$1" p d
    while IFS= read -r p; do
        case "$p" in
            (/*) echo "$p" ;;
            (*) d="$(cd "$base/$(dirname "$p")" 2>/dev/null && pwd -P)" || continue
                echo "$d/$(basename "$p")" ;;
        esac
    done
    return 0
}

# Prefix each non-empty stdin line with "$1<TAB>" (BSD sed has no \t).
tag_lines() {
    local p
    while IFS= read -r p; do
        [ -n "$p" ] && printf '%s\t%s\n' "$1" "$p"
    done
    return 0
}

# Follow the symlink chain starting at path $2 (already absolute) without a
# subshell per link, and leave every path visited, $2 included, in LINK_PATHS
# as "$1<TAB>path" lines: a project holding any hop runs the CLI, not only the
# one holding the last. Relative targets resolve against the directory holding the
# link; a dangling target is kept as is, and the hop count is bounded so a
# link cycle ends.
follow_link_path() {
    local tag="$1" path="$2" next hops=0
    LINK_PATHS="$tag"$'\t'"$path"$'\n'
    while [ -L "$path" ] && [ "$hops" -lt 40 ]; do
        next="$(readlink "$path" 2>/dev/null)" || break
        case "$next" in
            (/*) path="$next" ;;
            (*) path="${path%/*}/$next" ;;
        esac
        LINK_PATHS+="$tag"$'\t'"$path"$'\n'
        hops=$((hops + 1))
    done
    return 0
}

# Record selected project $1 as a runtime project for reason $2 (first reason
# wins).
note_runtime_project() {
    case $'\n'"$RUNTIME_PROJECTS" in *$'\n'"$1"$'\t'*) return 0 ;; esac
    RUNTIME_PROJECTS+="$1"$'\t'"$2"$'\n'
    return 0
}

discover_runtime_projects() {
    [ "${#PROJECTS[@]}" -gt 0 ] || return 0
    local have_py=false
    # /usr/bin/python3 is a stub that pops the Command Line Tools installer
    # when they are missing; only probe it when they are present.
    if [ "$(command -v python3 2>/dev/null)" != /usr/bin/python3 ] \
        || xcode-select -p >/dev/null 2>&1; then
        python3 -c 'pass' >/dev/null 2>&1 && have_py=true
    fi

    local candidates=""
    local cfg proj
    # MCP configs: Claude Code (user + per-project), Claude Desktop, Cursor, and
    # every project's own .mcp.json.
    for cfg in "$HOME/.claude.json" \
               "$HOME/Library/Application Support/Claude/claude_desktop_config.json" \
               "$HOME/.cursor/mcp.json"; do
        [ -f "$cfg" ] || continue
        if [ "$have_py" = true ]; then
            candidates+="$(mcp_json_paths "$cfg" "$HOME" | tag_lines mcp)"$'\n'
        elif [ "$cfg" != "$HOME/.claude.json" ]; then
            # Whole-file scan is only safe where the file holds nothing but MCP
            # config; ~/.claude.json also lists every project ever opened.
            candidates+="$(grep -oE '"/[^"]+"' "$cfg" | tr -d '"' | tag_lines mcp)"$'\n'
        fi
    done
    local parents=() parent prior
    for proj in "${PROJECTS[@]}"; do
        parent=${proj%/*}
        [ -n "$parent" ] || parent=/
        for prior in ${parents[@]+"${parents[@]}"}; do [ "$prior" != "$parent" ] || continue 2; done
        parents+=("$parent")
    done
    # A sibling's MCP config may explicitly run one of the selected repos.
    for parent in "${parents[@]}"; do
      for cfg in "$parent"/*/.mcp.json; do
        [ -f "$cfg" ] || continue
        proj="$(cd "${cfg%/*}" && pwd -P)"
        if [ "$have_py" = true ]; then
            candidates+="$(mcp_json_paths "$cfg" "$proj" | tag_lines mcp)"$'\n'
        else
            candidates+="$(grep -oE '"(/|\.\.?/)[^"]+"' "$cfg" | tr -d '"' \
                | absolutize_paths "$proj" | tag_lines mcp)"$'\n'
        fi
      done
    done
    # Codex: only lines inside [mcp_servers.*] tables (the rest of config.toml
    # names trusted projects, which are not runtimes).
    if [ -f "$HOME/.codex/config.toml" ]; then
        candidates+="$(awk '/^\[/ { in_mcp = ($0 ~ /^\[mcp_servers[].]/) } in_mcp' "$HOME/.codex/config.toml" \
            | grep -oE '"/[^"]+"' | tr -d '"' | tag_lines mcp)"$'\n'
    fi
    # CLIs run in place: symlinks on PATH-like dirs and in the global
    # node_modules (`npm link`) that point into a project.
    local bindir link target npm_root=""
    if command -v npm >/dev/null 2>&1; then
        npm_root="$(npm_config_cache="${run_dir:-${TMPDIR:-/tmp}}/npm" npm_config_logs_max=0 npm_config_update_notifier=false npm root -g 2>/dev/null)" || npm_root=""
    fi
    for bindir in "$HOME/.local/bin" "$HOME/bin" /opt/homebrew/bin /usr/local/bin \
                  ${npm_root:+"$npm_root"} ${npm_root:+"$npm_root"/@*}; do
        [ -d "$bindir" ] || continue
        if [ "$have_py" = true ]; then
            candidates+="$(python3 -B - "$bindir" "${PROJECTS[@]}" <<'PYLINKS'
import os, sys
# A link target may spell its project differently from the selected path
# (another case, or through /System/Volumes/Data), so compare the directories
# themselves (device and inode) and report each project under every spelling
# it was selected by, which is what the caller matches. Same text still
# counts, and every containing project is reported, not only the innermost.
names = set(sys.argv[2:])
projects, seen = {}, {}
for name in sys.argv[2:]:
    try:
        st = os.stat(name)
    except OSError:
        continue
    projects.setdefault((st.st_dev, st.st_ino), []).append(name)
def matches(path):
    if path not in seen:
        try:
            st = os.stat(path)
            seen[path] = projects.get((st.st_dev, st.st_ino), [])
        except OSError:
            seen[path] = []
    return seen[path] if path not in names else [path] + seen[path]
def hops(link):
    # Every hop of the chain, as the no-python3 path follows it: a project
    # holding a link in the middle (node_modules/.bin) runs the CLI too.
    # Relative targets join the directory holding the link, unnormalised so a
    # ".." after a symlinked directory still means what the OS takes it to;
    # dangling targets are kept; at most 40 further hops, so a cycle ends.
    path, count = link, -1
    while count < 40:
        try:
            path = os.path.join(os.path.dirname(path), os.readlink(path))
        except OSError:
            break
        yield path
        count += 1
    # Resolved too, for ancestors reached through symlinked directories.
    yield os.path.realpath(link)
with os.scandir(sys.argv[1]) as entries:
    for link in entries:
        if link.is_symlink():
            for parent in hops(link.path):
                while parent != "/" and parent:
                    for found in matches(parent):
                        print("linked\t" + found)
                    parent = os.path.dirname(parent)
PYLINKS
)"$'\n'
        else
            # Relative targets resolve against the link's directory, and a chain
            # of links is followed to its end, every hop a candidate; the
            # candidate loop below then compares directories by identity, so
            # spelling does not matter.
            while IFS=$'\t' read -r link target; do
                [ -n "$target" ] || continue
                case "$target" in /*) ;; *) target="${link%/*}/$target" ;; esac
                follow_link_path linked "$target"
                candidates+="$LINK_PATHS"
            done < <(find "$bindir" -maxdepth 1 -type l -exec stat -f '%N%t%Y' {} + 2>/dev/null)
        fi
    done
    # Loom's per-workspace opt-out, honoured here too so both cleaners agree.
    for proj in "${PROJECTS[@]}"; do
        for cfg in "$proj/.loom/config.json" "$proj"/.loom-local/*.json; do
            [ -f "$cfg" ] || continue
            if grep -qE '"keepBuildArtifacts"[[:space:]]*:[[:space:]]*true' "$cfg"; then
                candidates+="keepBuildArtifacts"$'\t'"$proj"$'\n'
                break
            fi
        done
    done
    # Explicit keeps: CLEAN_KEEP_PROJECTS=name1:name2 or workspace.keep_projects.
    # Names match regardless of case, as macOS volumes do by default; a keep
    # that matches too much only protects more.
    local nocase=false
    ! shopt -q nocasematch || nocase=true
    shopt -s nocasematch
    for proj in "${PROJECTS[@]}"; do
        case ":${KEEP_PROJECTS-${CLEAN_KEEP_PROJECTS:-}}:" in
            *":${proj##*/}:"*) candidates+="${KEEP_REASON:-CLEAN_KEEP_PROJECTS}"$'\t'"$proj"$'\n' ;;
        esac
    done
    [ "$nocase" = true ] || shopt -u nocasematch
    # A candidate may spell its project differently from the selected path
    # (another case, or through /System/Volumes/Data). Same text counts first;
    # then each existing ancestor of the candidate is compared with every
    # selected project by device and inode ([ -ef ]), so every selected
    # spelling and every containing project is reported. Ancestors already
    # examined are skipped: their matches are recorded already. The examined
    # set is kept in one string per path length, so a lookup scans only paths
    # of the same length rather than every one seen.
    local why path dir len examined=()
    while IFS=$'\t' read -r why path; do
        [ -n "$path" ] || continue
        # The path itself, physically, for runtime_checkout_reason.
        if [ -d "$path" ]; then dir=$(cd "$path" 2>/dev/null && pwd -P) || dir=$path
        elif dir=$(cd "${path%/*}" 2>/dev/null && pwd -P); then dir="$dir/${path##*/}"
        else dir=$path; fi
        RUNTIME_PATHS+="$why"$'\t'"$dir"$'\n'
        for proj in "${PROJECTS[@]}"; do
            case "$path" in "$proj"|"$proj"/*) note_runtime_project "$proj" "$why" ;; esac
        done
        case "$path" in /*) ;; *) continue ;; esac
        dir="$path"
        while :; do
            len=${#dir}
            case $'\n'"${examined[$len]-}" in *$'\n'"$dir"$'\n'*) break ;; esac
            examined[$len]="${examined[$len]-}$dir"$'\n'
            if [ -d "$dir" ]; then
                for proj in "${PROJECTS[@]}"; do
                    if [ "$dir" -ef "$proj" ]; then note_runtime_project "$proj" "$why"; fi
                done
            fi
            [ "$dir" != / ] || break
            dir="${dir%/*}"
            [ -n "$dir" ] || dir=/
        done
    done <<< "$candidates"
    return 0
}

runtime_project_reason() {
    local proj why
    while IFS=$'\t' read -r proj why; do
        [ -n "$proj" ] || continue
        case "$1" in "$proj"|"$proj"/*) echo "$why"; return 0 ;; esac
    done <<< "$RUNTIME_PROJECTS"
    return 1
}

# The same question for one checkout $1 under a runtime project's managed
# worktree roots. A worktree is its own checkout: a program launched from the
# main checkout (an MCP server, a linked CLI) loads nothing from it, so only a
# launch path inside the worktree itself makes it runtime. A project kept by
# name (keepBuildArtifacts, keep_projects) keeps its worktrees too.
RUNTIME_PATHS=""
runtime_checkout_reason() {
    local why path
    while IFS=$'\t' read -r why path; do
        [ -n "$path" ] || continue
        case "$path" in "$1"|"$1"/*) echo "runtime: $why"; return 0 ;; esac
        case "$why" in
            mcp|linked) ;;
            *) case "$1" in "$path"/*) echo "runtime: $why"; return 0 ;; esac ;;
        esac
    done <<< "$RUNTIME_PATHS"
    return 1
}

# Remove or report removal of a file/directory
remove_item() {
    local item="$1"
    local reason="$2" parent before="" after

    [ -e "$item" ] || return 0
    local kib
    kib=$(du -sk "$item") || { step_failed "$item" "measure $reason"; return; }
    kib=${kib%%[[:space:]]*}
    # Optional eligibility check runs after the (possibly long) size scan.
    if [ "$#" -gt 2 ]; then
        shift 2
        "$@" || return 0
    fi
    local detail="  [$reason] $item ($(bytes_to_human "$kib"))"
    if [ "$CHECK_MODE" = true ]; then
        term_line would_remove "  Would remove" "$detail"
        record_item would_remove "$item" "$reason" "$((kib * 1024))"
        return 0
    fi
    printf '  Removing%s\n' "$detail"
    if [ -n "${CLEAN_ACTIVITY_SNAPSHOT:-}" ] && [ ! -e "$project/.git" ]; then
        parent=${item%/*}
        before=$(/usr/bin/stat -f '%d %i %.9Fm' "$parent") || before=""
    fi
    if rm -rf -- "$item"; then
        if [ -n "$before" ] && after=$(/usr/bin/stat -f '%d %i %.9Fm' "$parent") && [ "${before% *}" = "${after% *}" ]; then
            printf '%s %s\n' "$before" "${after##* }" >> "$CLEAN_ACTIVITY_SNAPSHOT.dirs"
        fi
        record_item removed "$item" "$reason" "$((kib * 1024))"
        term_line removed "    ✓ Removed"
    else
        step_failed "$item" "$reason"
    fi
}

# =============================================================================
# SYSTEM CLEANUP
# =============================================================================

unset CLEAN_ACTIVITY_SNAPSHOT
# A registered linked worktree of a workspace repository that sits directly in
# the workspace is not a project: the worktree pass evaluates it as a worktree
# of that repository. Any other directory whose .git is a file (a
# --separate-git-dir clone, a submodule-style checkout, a worktree of a repo
# outside the workspace) stays a project, as before, and the worktree pass
# reports it as kept. A directory selected with --project stays a project.
UNREGISTERED_LINKED=()
if [ "$EXPLICIT_PROJECTS" = false ] && [ "${#PROJECTS[@]}" -gt 0 ]; then
    registered=""
    for project in "${PROJECTS[@]}"; do
        [ -d "$project/.git" ] || continue
        while IFS= read -r wt; do
            [ -n "$wt" ] || continue
            registered+="$(cd "$wt" 2>/dev/null && pwd -P || echo "$wt")"$'\n'
        done < <(git -C "$project" worktree list --porcelain 2>/dev/null | awk '/^worktree / {print substr($0,10)}')
    done
    workspace_projects=()
    for project in "${PROJECTS[@]}"; do
        if [ -f "$project/.git" ] && grep -qxF -- "$project" <<< "$registered"; then
            continue
        fi
        [ ! -f "$project/.git" ] || UNREGISTERED_LINKED+=("$project")
        workspace_projects+=("$project")
    done
    PROJECTS=(${workspace_projects[@]+"${workspace_projects[@]}"})
fi
if [ "${#PROJECTS[@]}" -gt 0 ]; then
    term_line step "Checking active worktrees"
    discover_active_worktrees
fi
if [ "$RUN_SYSTEM" = true ]; then
term_line heading "System cleanup"
echo ""


# Measure tool-managed caches before and after a successful native prune.
clean_cache() {
    local path=$1 label=$2 before after
    shift 2
    [ -d "$path" ] || { record_item skipped "$path" "cache absent"; return; }
    if [ "$CHECK_MODE" = true ]; then
        echo "  Would run: $*"
        record_item would_remove "$path" "$label"
        return
    fi
    before=$(get_size_kib "$path") || { step_failed "$path" "measure cache"; return; }
    if "$@"; then
        after=0
        if [ -e "$path" ]; then after=$(get_size_kib "$path") || { step_failed "$path" "measure cache"; return; }; fi
        record_item removed "$path" "$label" "$(( before > after ? (before - after) * 1024 : 0 ))"
    else
        step_failed "$path" "$label"
    fi
}

if command -v brew >/dev/null; then
    term_line step "Homebrew cache"
    if cache=$(brew --cache); then
        clean_cache "$cache" "brew cleanup" timeout 60 brew cleanup --prune=all -s
    else
        step_failed brew "locate Homebrew cache"
    fi
fi

# Compiler caches, npm cache, and idle scratch directories
sweep_mode=clean
[ "$CHECK_MODE" = false ] || sweep_mode=check
sweep_args=(--mode "$sweep_mode")
[ "$AGGRESSIVE_MODE" = false ] || sweep_args+=(--aggressive)
# Session history pruning is opt-in, passed as an argument, and skipped in scoped runs.
if [ -n "$RETENTION_CODEX_SESSIONS_DAYS" ] && [ "$EXPLICIT_PROJECTS" = true ]; then
    term_line skipped "  Skipped" "  $HOME/.codex/sessions (session history omitted from scoped runs)"
    record_item skipped "$HOME/.codex/sessions" "session history omitted from scoped runs"
elif [ -n "$RETENTION_CODEX_SESSIONS_DAYS" ]; then
    sweep_args+=(--codex-sessions-days "$RETENTION_CODEX_SESSIONS_DAYS")
fi
# Versioned tool installs: workspace Loom configs join the reference scan; scoped runs skip the step.
[ "$EXPLICIT_PROJECTS" = false ] || sweep_args+=(--scoped)
for project in ${PROJECTS[@]+"${PROJECTS[@]}"}; do sweep_args+=(--project "$project"); done
python3 -B "$SCRIPT_DIR/scripts/system_sweep.py" "${sweep_args[@]}" || step_failed "system caches" "cache or scratch pass failed"
echo ""

if command -v pnpm >/dev/null; then
    term_line step "pnpm store"
    if [ "$CHECK_MODE" = true ]; then
        # Even 'pnpm store path' can create a new store. Prune itself knows
        # which objects are reclaimable only when it runs.
        echo "  Would run: pnpm store prune (reclaimable size unknown)"
        record_item would_remove pnpm "pnpm store prune; reclaimable size unknown"
    elif cache=$(pnpm store path); then clean_cache "$cache" "pnpm store prune" pnpm store prune
    else step_failed pnpm "locate store"; fi
fi
if command -v pip >/dev/null; then
    term_line step "pip cache"
    if cache=$(pip cache dir); then clean_cache "$cache" "pip cache purge" pip cache purge
    else step_failed pip "locate cache"; fi
fi
if command -v uv >/dev/null; then
    term_line step "uv cache"
    # uv waits up to 300s for its cache lock. A lock held by another uv
    # process means the cache is in use: skip rather than block or fail.
    # lsof exits 1 only when nobody holds the file; any other failure means
    # we cannot tell, so skip as well.
    if ! cache=$(uv cache dir); then step_failed uv "locate cache"
    elif [ "$CHECK_MODE" = false ] && [ -e "$cache/.lock" ] \
         && { lsof -t "$cache/.lock" >/dev/null 2>&1; [ $? -ne 1 ]; }; then
        record_item skipped "$cache" "uv cache in use by another uv process (or lsof unavailable)"
    else
        UV_LOCK_TIMEOUT=30 clean_cache "$cache" "uv cache prune" uv cache prune
    fi
fi

# HuggingFace cache (info-only — interactive cleanup recommended)
if [ -d ~/.cache/huggingface ]; then
    SIZE=$(get_size ~/.cache/huggingface)
    if [ "$SIZE" != "0B" ] && [ -n "$SIZE" ]; then
        echo "🤗 HuggingFace cache: $SIZE"
        if command -v huggingface-cli &> /dev/null; then
            echo "  ℹ️  Run 'huggingface-cli delete-cache' interactively to prune models"
        fi
        echo ""
    fi
fi

if command -v bun >/dev/null; then
    for item in "$HOME/Library/Caches/bun"/*; do remove_item "$item" "bun cache"; done
fi

clean_shared_target

# Docker cleanup
if command -v docker &> /dev/null; then
    term_line step "Docker resources"

    docker_prune() {
        local output allocated
        if output=$(timeout "$@"); then
            echo "$output"
            allocated=$(awk '/^Total reclaimed space:|^Total:/ {
                n=$NF+0; u=$NF; sub(/^[0-9.]+/,"",u)
                m=(u=="kB"?1e3:u=="MB"?1e6:u=="GB"?1e9:u=="TB"?1e12:1)
                total=n*m
            } END {printf "%.0f", total}' <<< "$output")
            record_item removed docker "$*" "$allocated"
        else
            step_failed docker "$*"
        fi
    }
    if ! timeout 5 docker info &>/dev/null; then
        record_item skipped docker "engine unavailable"
        term_line skipped "  Docker engine unreachable." " Check free space on its data volume below before restarting Docker."
        echo ""
    else
        if [ "$CHECK_MODE" = false ]; then
            echo "  Removing containers unused for >24h..."
            if ! containers=$(timeout 10 docker ps -a --filter status=exited --filter status=created --format '{{.ID}} {{.CreatedAt}}'); then
                step_failed docker "list old containers"
            else
                while read -r id; do
                    [ -n "$id" ] || continue
                    if timeout 30 docker rm "$id"; then record_item removed "$id" "Docker container"
                    else step_failed "$id" "remove Docker container"; fi
                done < <(awk -v cutoff="$(date -u -v-1d '+%Y-%m-%d')" '$2 < cutoff {print $1}' <<< "$containers")
            fi

            echo "  Removing dangling images..."
            docker_prune 30 docker image prune -f

            echo "  Removing unused volumes..."
            docker_prune 30 docker volume prune -f

            echo "  Removing build cache >24h old..."
            docker_prune 30 docker builder prune -f --filter "until=24h"

            if docker buildx version &>/dev/null; then
                echo "  Pruning buildx cache >24h old..."
                docker_prune 30 docker buildx prune -f --filter "until=24h"
            fi

            if [ "$AGGRESSIVE_MODE" = true ]; then
                echo "  💥 [aggressive] docker system prune -af --volumes"
                docker_prune 120 docker system prune -af --volumes
                echo "  ℹ️  Note: on macOS, Docker.raw does not auto-shrink. Use Docker"
                echo "     Desktop → Settings → Resources → 'Clean / Purge data' to reclaim."
            fi
        else
            record_item would_remove docker "Docker resource prune"
            echo "  Would remove: containers >24h, dangling images, unused volumes, build cache"
            [ "$AGGRESSIVE_MODE" = true ] && echo "  Would also run: docker system prune -af --volumes"
        fi

        echo ""
    fi
fi

# VS Code extension caches
term_line step "VS Code caches"
if [ -d ~/Library/Caches/vscode-cpptools ]; then
    SIZE=$(get_size ~/Library/Caches/vscode-cpptools)
    remove_item ~/Library/Caches/vscode-cpptools "vscode-cpptools ($SIZE)"
fi

if [ -d ~/Library/Caches/ms-playwright ]; then
    SIZE=$(get_size ~/Library/Caches/ms-playwright)
    remove_item ~/Library/Caches/ms-playwright "ms-playwright ($SIZE)"
fi
echo ""

if [ -d "$HOME/Library/Logs" ]; then
    if /usr/bin/find "$HOME/Library/Logs" -type f ! -path "$HOME/Library/Logs/clean.log" -mtime +30 -print0 > "$CLEAN_EVENT_FILE.candidates"; then
      while IFS= read -r -d '' item; do
        remove_item "$item" "log older than 30 days"
      done < "$CLEAN_EVENT_FILE.candidates"
    else
        step_failed "$HOME/Library/Logs" "enumerate logs"
    fi
fi

# Stale /tmp clones from dev tool sessions (PR reviews, issue work, etc.)
# Detected structurally: any /private/tmp/<dir>/ that is a git repo.
# `.git` may be a directory (regular clone) OR a file (`git worktree add` writes
# `.git` as a file containing `gitdir: <path>`), so check existence — not type.
# Safety: RECURSIVE idle check + lsof + worktree containment + never delete
# uncommitted or unpushed work (a 1-hour threshold on the root mtime alone
# deleted live agent worktrees whose deep files were being edited).
term_line step "Temporary Git clones (idle >$TMP_AGE_HOURS hours)"
for d in /private/tmp/*/; do
    d="${d%/}"
    [ -d "$d" ] && [ ! -L "$d" ] || continue
    [ -e "$d/.git" ] || continue
    # The worktree pass leaves what this pass already evaluated to it.
    if tmp_real=$(cd "$d" 2>/dev/null && pwd -P); then TMP_PASS_PATHS+="$tmp_real"$'\n'; fi
    if [ "$EXPLICIT_PROJECTS" = true ]; then
        keep_item "$d" "temporary clone outside workspace cleanup"
        continue
    fi
    git -C "$d" rev-parse --git-dir >/dev/null 2>&1 || continue

    if has_recent_activity_hours "$d" $TMP_AGE_HOURS; then
        keep_item "$d" "recent activity"
        continue
    fi

    # A dir nested inside a DIFFERENT live worktree is not ours to touch; an
    # exact match means $d is itself a registered worktree — handled below.
    if ! physical_d=$(cd "$d" && pwd -P); then
        keep_item "$d" "could not resolve worktree path"
        continue
    fi
    if is_in_active_worktree "$physical_d" allow-self; then
        keep_item "$d" "inside active worktree"
        continue
    fi

    if has_open_handles "$d"; then
        keep_item "$d" "open handles"
        continue
    fi

    # Never delete work that exists nowhere else.
    if reason=$(unpushed_reason "$d"); then
        keep_item "$d" "$reason"
        continue
    fi

    # Both `git worktree remove` and the rm -rf of a full clone delete
    # git-ignored files, and a clone here may be one a person made: the same
    # bar as any worktree outside the managed roots (unrecoverable_ignored_reason).
    if reason=$(unrecoverable_ignored_reason "$d"); then
        keep_item "$d" "$reason"
        continue
    fi

    if [ -f "$d/.git" ]; then
        # Linked worktree (`.git` is a gitdir pointer file): remove via git so
        # the parent repo's metadata stays consistent. No --force and no rm -rf
        # fallback — if git refuses (state changed since our checks), keep it.
        main_wt=$(git -C "$d" worktree list --porcelain 2>/dev/null \
                  | awk '/^worktree / {print substr($0,10); exit}')
        if [ -z "$main_wt" ]; then
            keep_item "$d" "parent repository not found"
            continue
        fi
        # Last, as in worktree_removable: a lock is released only on a worktree
        # that is otherwise removable, and only when its owner is provably gone
        # (--check unlocks nothing). A kept lock records the reason itself.
        release_stale_lock "$main_wt" "$physical_d" || continue
        size_kib=$(get_size_kib "$d") || { step_failed "$d" "measure worktree"; continue; }
        size=$(bytes_to_human "$size_kib")
        echo "  [stale tmp worktree] $d ($size)"
        if [ "$CHECK_MODE" = false ]; then
            if remove_registered_worktree "$main_wt" "$physical_d"; then
                record_item removed "$d" "stale tmp worktree" "$((size_kib * 1024))"
            fi
        else
            record_item would_remove "$d" "stale tmp worktree" "$((size_kib * 1024))"
            # The branch step previews a closed-issue branch this frees.
            WT_WOULD_REMOVE+="$physical_d"$'\n'
        fi
    else
        remove_item "$d" "stale tmp clone"
    fi
done
echo ""

# Agent scratch directories directly in the home and cache directories (#28):
# ~/loom-<issue>-<role>[.XXXXXX] and ~/.cache/loom-<issue>-worktrees.XXXXXX,
# often holding a clone or a worktree. Only direct children of $HOME and of
# ${XDG_CACHE_HOME:-~/.cache} are looked at, by name: a built-in shape (an
# anchored regular expression, ASCII only) or a scratch.home_globs /
# scratch.cache_globs pattern, matched against the name alone.
#
# Never a candidate: a symlink, a non-directory, another user's directory, one
# on another device than its parent, a workspace dir or project, clean's own
# checkout, a tool home (CARGO_HOME and the like), a directory that holds one
# of them or lies inside one, one inside another worktree, and the names below.
#
# Everything is decided before anything is removed. A candidate goes only if:
#   1. nothing inside changed for thresholds.home_scratch_days (recursively);
#   2. no process has anything inside it open;
#   3. every git tree inside is the top of its own work tree, not bare, and
#      passes unpushed_reason and unrecoverable_ignored_reason; a linked
#      worktree must have a reachable repository that lists it, and any lock
#      on it must name an owner process that is gone (release_stale_lock);
#   4. nothing else is inside: no file, symlink, mount point or bare
#      repository outside those trees (empty directories are fine).
# The first failure keeps the whole directory, reported as "<reason>: <path
# inside it>", and nothing inside is touched. --check runs the same decisions
# and emits one record per candidate; it unlocks and removes nothing.
# A live run re-checks the directory's identity and activity, removes linked
# worktrees through git on their repository (no --force; a refusal stops it),
# deletes the full clones, then removes the empty directories left (rmdir).
HOME_SCRATCH_DIGIT='[0123456789]'
HOME_SCRATCH_LOWER='[abcdefghijklmnopqrstuvwxyz]'
HOME_SCRATCH_SLUG_CHAR='[0123456789abcdefghijklmnopqrstuvwxyz]'
HOME_SCRATCH_ALNUM='[0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz]'
HOME_SCRATCH_SHAPE="^loom-$HOME_SCRATCH_DIGIT+-$HOME_SCRATCH_LOWER+(-$HOME_SCRATCH_SLUG_CHAR+)*(\\.$HOME_SCRATCH_ALNUM{6,16})?\$"
CACHE_SCRATCH_SHAPE="^loom-$HOME_SCRATCH_DIGIT+-worktrees\\.$HOME_SCRATCH_ALNUM{6,16}\$"
# config.py's HOME_DENIED and AUTO_WORKSPACES, compared without case.
HOME_SCRATCH_DENIED_NAMES=(library documents desktop downloads pictures movies music github projects repos src)
HOME_SCRATCH_SEEN=""
HOME_SCRATCH_PROJECT_NAMES=()
HOME_SCRATCH_WS_PATHS=()
HOME_SCRATCH_WS_KEYS=()

# Succeeds when basename $1 ends with a genuine mktemp suffix (.<6-16 ASCII
# alnum chars> that is neither all-lowercase, all-uppercase nor all-digits,
# matching scripts/scratch.py's mktemp_name check so plain extensions such as
# .backup or .archive never match).
home_scratch_is_mktemp() {
    local name="$1" suffix
    case "$name" in ?*.*) ;; *) return 1 ;; esac
    suffix=${name##*.}
    [[ "$suffix" =~ ^$HOME_SCRATCH_ALNUM{6,16}$ ]] || return 1
    [[ ! "$suffix" =~ ^$HOME_SCRATCH_LOWER+$ ]] || return 1
    [[ ! "$suffix" =~ ^[ABCDEFGHIJKLMNOPQRSTUVWXYZ]+$ ]] || return 1
    [[ ! "$suffix" =~ ^$HOME_SCRATCH_DIGIT+$ ]] || return 1
    return 0
}

# Succeeds when name $1 in root kind $2 (home or cache) is a scratch name.
home_scratch_name_matches() {
    local name="$1" shape=$HOME_SCRATCH_SHAPE pat stem proj rest
    [ "$2" = home ] || shape=$CACHE_SCRATCH_SHAPE
    [[ "$name" =~ $shape ]] && return 0
    if [ "$2" = home ] && home_scratch_is_mktemp "$name"; then
        stem=${name%.*}
        for proj in ${HOME_SCRATCH_PROJECT_NAMES[@]+"${HOME_SCRATCH_PROJECT_NAMES[@]}"}; do
            case "$stem" in "$proj"-?*) rest=${stem#"$proj"-} ;; *) continue ;; esac
            [[ "$rest" =~ ^$HOME_SCRATCH_SLUG_CHAR+(-$HOME_SCRATCH_SLUG_CHAR+)*$ ]] && return 0
        done
    fi
    if [ "$2" = home ]; then
        set -- ${HOME_SCRATCH_GLOBS[@]+"${HOME_SCRATCH_GLOBS[@]}"}
    else
        set -- ${CACHE_SCRATCH_GLOBS[@]+"${CACHE_SCRATCH_GLOBS[@]}"}
    fi
    for pat in "$@"; do
        # Unquoted on purpose: a glob match against the name only.
        [[ "$name" == $pat ]] && return 0
    done
    return 1
}

# Canonical comparison key for a git remote URL or local repository path ($1,
# resolved relative to $2 when local). Network URLs map host/owner/repo across
# ssh/https/git forms; local directories map to their physical path.
home_scratch_remote_key() {
    local raw="$1" base="${2:-/}" u host_path dir
    [ -n "$raw" ] || return 1
    case "$raw" in
        file:///*) raw=${raw#file://} ;;
    esac
    case "$raw" in
        https://?*|http://?*|ssh://?*|git://?*)
            u=${raw#*://}
            u=${u#*@}
            u=${u%/}
            u=${u%.git}
            host_path=$(printf '%s' "$u" | tr '[:upper:]' '[:lower:]')
            printf 'net:%s\n' "$host_path"
            return 0 ;;
        ?*@?*:?*)
            case "${raw%%:*}" in
                */*) ;;
                *)
                    u=${raw#*@}
                    u="${u%%:*}/${u#*:}"
                    u=${u%/}
                    u=${u%.git}
                    host_path=$(printf '%s' "$u" | tr '[:upper:]' '[:lower:]')
                    printf 'net:%s\n' "$host_path"
                    return 0 ;;
            esac ;;
    esac
    case "$raw" in
        /*) dir=$raw ;;
        *)  dir="$base/$raw" ;;
    esac
    if dir=$(cd "$dir" 2>/dev/null && pwd -P); then
        dir=${dir%/.git}
        printf 'dir:%s\n' "$dir"
        return 0
    fi
    printf 'raw:%s\n' "$raw"
}

# Succeeds when git tree $1 inside mktemp scratch directory $2 has no external
# backing: either a linked worktree whose parent repo lives inside $2 and itself
# has no external remote, or a standalone repo whose remotes (if any) all
# resolve to paths inside $2.
home_scratch_tree_is_local_fixture() {
    local tree="$1" cand="$2" common owner names r url key target
    if [ -f "$tree/.git" ] && [ ! -L "$tree/.git" ]; then
        common=$(git -C "$tree" rev-parse --git-common-dir 2>/dev/null) || return 1
        [ -n "$common" ] || return 1
        owner=$(cd "$tree" 2>/dev/null && cd "$common" 2>/dev/null && pwd -P) || return 1
        owner=${owner%/.git}
        case "$owner" in "$cand"|"$cand"/*) ;; *) return 1 ;; esac
        [ "$owner" != "$tree" ] || return 1
        home_scratch_tree_is_local_fixture "$owner" "$cand"
        return $?
    fi
    [ -d "$tree/.git" ] && [ ! -L "$tree/.git" ] || return 1
    names=$(git -C "$tree" remote 2>/dev/null) || return 1
    [ -n "$names" ] || return 0
    while IFS= read -r r; do
        [ -n "$r" ] || continue
        while IFS= read -r url; do
            [ -n "$url" ] || continue
            key=$(home_scratch_remote_key "$url" "$tree") || return 1
            case "$key" in
                dir:*)
                    target=${key#dir:}
                    case "$target" in "$cand"|"$cand"/*) ;; *) return 1 ;; esac ;;
                *) return 1 ;;
            esac
        done < <(git -C "$tree" remote get-url --all "$r" 2>/dev/null; git -C "$tree" remote get-url --push --all "$r" 2>/dev/null)
    done <<< "$names"
    return 0
}

# Prints a colon-separated list of matching workspace repositories' object
# directories for git tree $1 inside mktemp scratch directory $2 when $1 is a
# --shared checkout carrying objects/info/alternates. Used read-only so a
# --shared mktemp clone whose sibling mktemp alternate was already removed can
# still verify working-tree cleanliness and ref backup against its workspace.
home_scratch_workspace_alt_dirs() {
    local tree="$1" cand="$2" common names r url key clone_keys="" i ws ws_keys ws_common obj alt_dirs=""
    common=$(git -C "$tree" rev-parse --git-common-dir 2>/dev/null) || return 1
    [ -n "$common" ] || return 1
    common=$(cd "$tree" 2>/dev/null && cd "$common" 2>/dev/null && pwd -P) || return 1
    [ -s "$common/objects/info/alternates" ] || return 1
    names=$(git -C "$tree" remote 2>/dev/null) || return 1
    while IFS= read -r r; do
        [ -n "$r" ] || continue
        while IFS= read -r url; do
            [ -n "$url" ] || continue
            if key=$(home_scratch_remote_key "$url" "$tree"); then
                clone_keys+="$key"$'\n'
            fi
        done < <(git -C "$tree" remote get-url --all "$r" 2>/dev/null)
    done <<< "$names"
    [ -n "$clone_keys" ] || return 1
    for ((i = 0; i < ${#HOME_SCRATCH_WS_PATHS[@]}; i++)); do
        ws=${HOME_SCRATCH_WS_PATHS[i]}
        case "$ws" in "$cand"|"$cand"/*) continue ;; esac
        ws_keys=${HOME_SCRATCH_WS_KEYS[i]}
        while IFS= read -r key; do
            [ -n "$key" ] || continue
            if grep -qxF -- "$key" <<< "$ws_keys"; then
                if ws_common=$(git -C "$ws" rev-parse --git-common-dir 2>/dev/null) && [ -n "$ws_common" ] \
                   && ws_common=$(cd "$ws" 2>/dev/null && cd "$ws_common" 2>/dev/null && pwd -P); then
                    obj="$ws_common/objects"
                    case "$obj" in *:*) ;; *)
                        if [ -d "$obj" ]; then
                            alt_dirs="${alt_dirs:+$alt_dirs:}$obj"
                        fi ;;
                    esac
                fi
                break
            fi
        done <<< "$clone_keys"
    done
    [ -n "$alt_dirs" ] || return 1
    printf '%s\n' "$alt_dirs"
}

# Succeeds when every commit/tag SHA in "${@:3}" resolves to a commit reachable
# from a live ref (--all) of a workspace repository matching $1 and outside $2.
home_scratch_commits_in_workspace() {
    local clone="$1" cand="$2" names r url key clone_keys="" i ws ws_keys missing peeled=() s
    shift 2
    [ "$#" -gt 0 ] || return 0
    for s in "$@"; do
        peeled+=("$s^{commit}")
    done
    names=$(git -C "$clone" remote 2>/dev/null) || return 1
    while IFS= read -r r; do
        [ -n "$r" ] || continue
        while IFS= read -r url; do
            [ -n "$url" ] || continue
            if key=$(home_scratch_remote_key "$url" "$clone"); then
                clone_keys+="$key"$'\n'
            fi
        done < <(git -C "$clone" remote get-url --all "$r" 2>/dev/null)
    done <<< "$names"
    [ -n "$clone_keys" ] || return 1
    for ((i = 0; i < ${#HOME_SCRATCH_WS_PATHS[@]}; i++)); do
        ws=${HOME_SCRATCH_WS_PATHS[i]}
        case "$ws" in "$cand"|"$cand"/*) continue ;; esac
        ws_keys=${HOME_SCRATCH_WS_KEYS[i]}
        while IFS= read -r key; do
            [ -n "$key" ] || continue
            if grep -qxF -- "$key" <<< "$ws_keys"; then
                if missing=$(env -u GIT_ALTERNATE_OBJECT_DIRECTORIES git -C "$ws" rev-list -1 "${peeled[@]}" --not --all 2>/dev/null) \
                   && [ -z "$missing" ]; then
                    return 0
                fi
                break
            fi
        done <<< "$clone_keys"
    done
    return 1
}

# Working-tree-only WIP check for an internal linked worktree ($1) whose parent
# clone lives inside the same mktemp scratch directory. Its commits live in its
# parent clone's object store and are checked there.
home_scratch_worktree_wip_reason() {
    local wt="$1" generic="uncommitted/unpushed" nested_reason changes flagged git_dir op ref
    if ! git -C "$wt" rev-parse --git-dir >/dev/null 2>&1; then
        echo "$generic"; return 0
    fi
    if ! nested_reason=$(cd "$wt" && /usr/bin/find . -mindepth 1 -path ./.git -prune -o -name .git -prune -print0 2>/dev/null \
            | while IFS= read -r -d '' nested; do
                  nested=${nested#./}
                  nested=${nested%/.git}
                  if ! dependency_checkout "$nested"; then
                      echo "nested repository: $nested"; break
                  fi
                  if reason=$(unpushed_reason "$PWD/$nested" dependency < /dev/null); then
                      echo "nested repository: $nested ($reason)"; break
                  fi
              done); then
        nested_reason=${nested_reason:-could not search for nested repositories}
    fi
    if [ -n "$nested_reason" ]; then
        echo "$nested_reason"; return 0
    fi
    if ! changes=$(git -C "$wt" status --porcelain --untracked-files=all 2>/dev/null) || [ -n "$changes" ]; then
        echo "$generic"; return 0
    fi
    if ! flagged=$(git -C "$wt" -c core.quotePath=false ls-files -v 2>/dev/null \
                   | awk 'f == "" && /^([a-z]|S) / { f = $0 } END { print f }'); then
        echo "could not read index flags"; return 0
    fi
    case "$flagged" in
        "S "*) echo "skip-worktree file: ${flagged#S }"; return 0 ;;
        ?" "*) echo "assume-unchanged file: ${flagged#? }"; return 0 ;;
    esac
    if ! git_dir=$(git -C "$wt" rev-parse --absolute-git-dir 2>/dev/null); then
        echo "$generic"; return 0
    fi
    for op in "rebase-merge:rebase" "rebase-apply:rebase or am" "MERGE_HEAD:merge" \
              "CHERRY_PICK_HEAD:cherry-pick" "REVERT_HEAD:revert" "sequencer:cherry-pick or revert" \
              "BISECT_START:bisect"; do
        if [ -e "$git_dir/${op%%:*}" ] || [ -L "$git_dir/${op%%:*}" ]; then
            echo "${op#*:} in progress: $git_dir/${op%%:*}"; return 0
        fi
    done
    if ! ref=$(git -C "$wt" for-each-ref --count=1 --format='%(refname)' refs/worktree refs/bisect 2>/dev/null); then
        echo "$generic"; return 0
    fi
    if [ -n "$ref" ]; then
        echo "per-worktree ref: $ref"; return 0
    fi
    return 1
}

# Fallback for a --shared clone whose alternate object directory was removed:
# local rev-list cannot walk missing base objects, so collect every local ref
# tip (HEAD, worktree HEADs, refs/heads, refs/tags) and require all of them to
# resolve to commits reachable from --all in a matching workspace repository.
home_scratch_all_tips_in_workspace() {
    local wt="$1" cand="$2" worktrees="$3" head_sha refs tips=() sha
    head_sha=$(git -C "$wt" rev-parse --verify HEAD 2>/dev/null) || return 1
    [[ "$head_sha" =~ ^[0-9a-f]{40}$ ]] || return 1
    tips+=("$head_sha")
    refs=$(git -C "$wt" for-each-ref --format='%(objectname)' refs/heads refs/tags 2>/dev/null) || return 1
    while IFS= read -r sha; do
        [ -n "$sha" ] || continue
        [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 1
        tips+=("$sha")
    done <<< "$refs"
    while IFS= read -r sha; do
        [ -n "$sha" ] || continue
        [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 1
        tips+=("$sha")
    done < <(awk '/^HEAD / {print substr($0, 6)}' <<< "$worktrees")
    home_scratch_commits_in_workspace "$wt" "$cand" "${tips[@]}"
}

# WIP and commit-backup check for an external linked worktree ($1) inside home
# scratch directory ($2).
home_scratch_linked_worktree_reason() {
    local wt="$1" cand="$2" generic="uncommitted/unpushed" reason unpushed on_remote head_sha
    if reason=$(home_scratch_worktree_wip_reason "$wt"); then
        echo "$reason"; return 0
    fi
    if git -C "$wt" rev-parse --verify --quiet '@{u}' >/dev/null 2>&1; then
        unpushed=$(git -C "$wt" rev-list --count '@{u}..HEAD' 2>/dev/null || echo 1)
        if [ "${unpushed:-1}" -gt 0 ]; then
            head_sha=$(git -C "$wt" rev-parse HEAD 2>/dev/null) || { echo "$generic"; return 0; }
            if ! home_scratch_commits_in_workspace "$wt" "$cand" "$head_sha"; then
                echo "$generic"; return 0
            fi
        fi
    else
        on_remote=$(git -C "$wt" branch -r --contains HEAD 2>/dev/null | head -1) || true
        if [ -z "$on_remote" ]; then
            head_sha=$(git -C "$wt" rev-parse HEAD 2>/dev/null) || { echo "$generic"; return 0; }
            if ! home_scratch_commits_in_workspace "$wt" "$cand" "$head_sha"; then
                echo "$generic: HEAD $(git -C "$wt" rev-parse --short HEAD 2>/dev/null) is on no remote"; return 0
            fi
        fi
    fi
    return 1
}

# Full-clone WIP and commit-backup check for clone $1 inside home scratch
# directory $2 (mktemp mode $3 = true|false). Any commit not on the clone's own
# remote tracking refs must be reachable from live refs of a matching workspace
# repository outside $2.
home_scratch_clone_reason() {
    local wt="$1" cand="$2" is_mktemp="$3" generic="uncommitted/unpushed" reason worktrees wt_path wt_real
    local unbacked shas=() sha unpushed on_remote head_sha alt_dirs
    if [ "$is_mktemp" = true ] && alt_dirs=$(home_scratch_workspace_alt_dirs "$wt" "$cand"); then
        export GIT_ALTERNATE_OBJECT_DIRECTORIES="${GIT_ALTERNATE_OBJECT_DIRECTORIES:+$GIT_ALTERNATE_OBJECT_DIRECTORIES:}$alt_dirs"
    fi
    if reason=$(home_scratch_worktree_wip_reason "$wt"); then
        echo "$reason"; return 0
    fi
    if git -C "$wt" rev-parse --verify -q refs/stash >/dev/null 2>&1; then
        echo "$generic"; return 0
    fi
    if ! worktrees=$(git -C "$wt" worktree list --porcelain 2>/dev/null); then
        echo "$generic"; return 0
    fi
    if [ "$is_mktemp" = true ]; then
        while IFS= read -r wt_path; do
            [ -n "$wt_path" ] || continue
            if ! wt_real=$(cd "$wt_path" 2>/dev/null && pwd -P); then
                echo "$generic"; return 0
            fi
            case "$wt_real" in
                "$cand"|"$cand"/*) ;;
                *) echo "$generic"; return 0 ;;
            esac
        done < <(awk '/^worktree / {print substr($0, 10)}' <<< "$worktrees")
    else
        if [ "$(awk '/^worktree / {n++} END {print n+0}' <<< "$worktrees")" != 1 ]; then
            echo "$generic"; return 0
        fi
    fi
    if ! unbacked=$(git -C "$wt" rev-list HEAD --all --not --remotes 2>/dev/null); then
        if [ "$is_mktemp" = true ] && home_scratch_all_tips_in_workspace "$wt" "$cand" "$worktrees"; then
            return 1
        fi
        echo "$generic"; return 0
    fi
    if [ -n "$unbacked" ]; then
        while IFS= read -r sha; do
            [ -n "$sha" ] && shas+=("$sha")
        done <<< "$unbacked"
        if ! home_scratch_commits_in_workspace "$wt" "$cand" "${shas[@]}"; then
            echo "$generic"; return 0
        fi
    fi
    if git -C "$wt" rev-parse --verify --quiet '@{u}' >/dev/null 2>&1; then
        unpushed=$(git -C "$wt" rev-list --count '@{u}..HEAD' 2>/dev/null || echo 1)
        if [ "${unpushed:-1}" -gt 0 ]; then
            head_sha=$(git -C "$wt" rev-parse HEAD 2>/dev/null) || { echo "$generic"; return 0; }
            if ! home_scratch_commits_in_workspace "$wt" "$cand" "$head_sha"; then
                echo "$generic"; return 0
            fi
        fi
    else
        on_remote=$(git -C "$wt" branch -r --contains HEAD 2>/dev/null | head -1) || true
        if [ -z "$on_remote" ]; then
            head_sha=$(git -C "$wt" rev-parse HEAD 2>/dev/null) || { echo "$generic"; return 0; }
            if ! home_scratch_commits_in_workspace "$wt" "$cand" "$head_sha"; then
                echo "$generic: HEAD $(git -C "$wt" rev-parse --short HEAD 2>/dev/null) is on no remote"; return 0
            fi
        fi
    fi
    return 1
}

# Prints "device:inode:owner:type" of $1 itself (never a symlink's target).
home_scratch_identity() {
    /usr/bin/stat -f '%d:%i:%u:%HT' "$1" 2>/dev/null
}

# Prints the first path inside $1 changed within $2 days, relative to $1, for
# the kept reason only (the decision is has_recent_activity_days'); "." if none.
home_scratch_recent_path() {
    local found
    found=$(/usr/bin/find "$1" \( -path '*/.git/index' -o -path '*/.git/index.lock' \
        -o -path '*/.git/FETCH_HEAD' -o -path '*/.git/worktrees/*/index' \) -prune \
        -o -mtime -"$2" ! \( -type d \( -name .git -o -path '*/.git/worktrees/*' ! -path '*/.git/worktrees/*/*' \) \) \
        -print -quit 2>/dev/null) || found=""
    case "$found" in "$1"/?*) echo "${found#"$1"/}" ;; *) echo . ;; esac
}

# Prints a path inside $1 that a process has open, relative to $1, for the
# kept reason only (the decision is has_open_handles'); "." if none is named.
home_scratch_open_path() {
    local found
    found=$(lsof -nP -Fn +D "$1" 2>/dev/null | sed -n 's/^n//p' | head -1) || found=""
    case "$found" in "$1"/?*) echo "${found#"$1"/}" ;; *) echo . ;; esac
}

# Runs release_stale_lock for worktree $2 of repository $1 with CHECK_MODE=$3
# and its records captured: succeeds, printing why, when the lock keeps it.
home_scratch_lock_reason() {
    local events="$run_dir/scratch-lock" reason
    if ! : > "$events"; then
        echo "lock state unreadable"; return 0
    fi
    if (CHECK_MODE=$3; CLEAN_EVENT_FILE=$events; release_stale_lock "$1" "$2") >/dev/null 2>&1; then
        rm -f "$events"
        return 1
    fi
    reason=$(tr '\0' '\n' < "$events" | sed -n 3p)
    rm -f "$events"
    echo "${reason:-lock not released}"
}

# Decides candidate $1 (a physical path). Sets HS_REASON to the first failed
# condition ("<reason>: <path inside>") and fails, or succeeds with the linked
# worktrees in HS_LINKED (their repositories in HS_OWNERS) and the full clones
# in HS_CLONES. Every git tree found is added to TMP_PASS_PATHS, so the
# worktree pass never evaluates a worktree inside a scratch directory again.
home_scratch_decide() {
    local cand="$1" walk="$run_dir/scratch-walk" tag value tree rel trees=() loose="" \
          walked=true path top common i wt_real registered reason is_mktemp=false \
          walk_args=() external_trees=0 is_local_fixture
    HS_REASON="" HS_LINKED=() HS_OWNERS=() HS_CLONES=() HS_IS_MKTEMP=false
    if home_scratch_is_mktemp "${cand##*/}"; then
        is_mktemp=true
        HS_IS_MKTEMP=true
        walk_args=(--mktemp)
    fi
    if python3 -I -B "$SCRIPT_DIR/scripts/scratch-contents.py" ${walk_args[@]+"${walk_args[@]}"} "$cand" > "$walk" 2>/dev/null; then
        while IFS= read -r -d '' tag && IFS= read -r -d '' value; do
            case "$tag" in
                T)  trees+=("$value")
                    if [ "$value" = . ]; then path=$cand; else path=$cand/$value; fi
                    TMP_PASS_PATHS+="$path"$'\n' ;;
                L) loose=$value ;;
            esac
        done < "$walk"
    else
        walked=false
    fi
    rm -f "$walk"
    if has_recent_activity_days "$cand" "$HOME_SCRATCH_DAYS"; then
        HS_REASON="recent activity: $(home_scratch_recent_path "$cand" "$HOME_SCRATCH_DAYS")"
        return 1
    fi
    if has_open_handles "$cand"; then
        HS_REASON="open handles: $(home_scratch_open_path "$cand")"
        return 1
    fi
    if [ "$walked" = false ]; then
        HS_REASON="could not search for git trees: ."
        return 1
    fi
    if [ "$is_mktemp" = true ]; then
        for rel in ${trees[@]+"${trees[@]}"}; do
            path=$cand
            [ "$rel" = . ] || path=$cand/$rel
            if ! home_scratch_tree_is_local_fixture "$path" "$cand"; then
                external_trees=$((external_trees + 1))
            fi
        done
    fi
    for rel in ${trees[@]+"${trees[@]}"}; do
        path=$cand
        [ "$rel" = . ] || path=$cand/$rel
        if [ "$is_mktemp" = true ] && [ "$external_trees" -gt 0 ] \
           && home_scratch_tree_is_local_fixture "$path" "$cand"; then
            # Disposable synthetic test-fixture repo alongside a real external-backed checkout.
            continue
        fi
        # Each git answer is checked before use: cd "" would succeed in place.
        if [ -f "$path/.git" ] && [ ! -L "$path/.git" ]; then
            if ! common=$(git -C "$path" rev-parse --git-common-dir 2>/dev/null) || [ -z "$common" ]; then
                HS_REASON="worktree of a missing repository: $rel"
                return 1
            fi
        elif [ ! -d "$path/.git" ] || [ -L "$path/.git" ]; then
            HS_REASON="unrecognised .git: $rel"
            return 1
        fi
        if ! top=$(git -C "$path" rev-parse --show-toplevel 2>/dev/null) || [ -z "$top" ] \
           || ! top=$(cd "$top" 2>/dev/null && pwd -P) || [ "$top" != "$path" ]; then
            HS_REASON="not the top of its own git work tree: $rel"
            return 1
        fi
        if [ "$(git -C "$path" rev-parse --is-bare-repository 2>/dev/null)" != false ]; then
            HS_REASON="bare repository: $rel"
            return 1
        fi
        if [ -d "$path/.git" ]; then
            if reason=$(home_scratch_clone_reason "$path" "$cand" "$is_mktemp"); then
                HS_REASON="$reason: $rel"
                return 1
            fi
            if [ "$is_mktemp" = false ] && reason=$(unrecoverable_ignored_reason "$path"); then
                HS_REASON="$reason: $rel"
                return 1
            fi
            HS_CLONES+=("$path")
            continue
        fi
        # A linked worktree: its repository must exist and list it.
        if ! load_worktrees "$path" || [ "$WT_COUNT" -lt 2 ] || [ -z "${WT_PATH[0]}" ] \
           || ! top=$(cd "${WT_PATH[0]}" 2>/dev/null && pwd -P); then
            HS_REASON="worktree of a missing repository: $rel"
            return 1
        fi
        registered=false
        for ((i = 1; i < WT_COUNT; i++)); do
            [ -n "${WT_PATH[i]}" ] && wt_real=$(cd "${WT_PATH[i]}" 2>/dev/null && pwd -P) || continue
            if [ "$wt_real" = "$path" ] && [ "${WT_BARE[i]}" = false ]; then registered=true; break; fi
        done
        if [ "$registered" = false ]; then
            HS_REASON="not a linked worktree its repository lists: $rel"
            return 1
        fi
        case "$top" in
            "$cand"|"$cand"/*)
                if [ "$is_mktemp" = false ]; then
                    HS_REASON="worktree of a repository in the same directory: $rel"
                    return 1
                fi
                # Internal linked worktree of a clone inside the same mktemp dir:
                # verify its working tree has no WIP; commits are checked on $top.
                if reason=$(
                    if alt_dirs=$(home_scratch_workspace_alt_dirs "$top" "$cand"); then
                        export GIT_ALTERNATE_OBJECT_DIRECTORIES="${GIT_ALTERNATE_OBJECT_DIRECTORIES:+$GIT_ALTERNATE_OBJECT_DIRECTORIES:}$alt_dirs"
                    fi
                    home_scratch_worktree_wip_reason "$path"
                ); then
                    HS_REASON="$reason: $rel"
                    return 1
                fi
                continue ;;
        esac
        if reason=$(home_scratch_linked_worktree_reason "$path" "$cand"); then
            HS_REASON="$reason: $rel"
            return 1
        fi
        if [ "$is_mktemp" = false ] && reason=$(unrecoverable_ignored_reason "$path"); then
            HS_REASON="$reason: $rel"
            return 1
        fi
        if reason=$(home_scratch_lock_reason "$top" "$path" true); then
            HS_REASON="$reason: $rel"
            return 1
        fi
        HS_LINKED+=("$path")
        HS_OWNERS+=("$top")
    done
    if [ -n "$loose" ]; then
        HS_REASON=$loose
        return 1
    fi
    return 0
}

# Evaluates directory $1 directly under root $2 (a physical directory).
home_scratch_candidate() {
    local d="$1" root="$2" cand id root_dev name lower denied p kib i detail reason
    [ -d "$d" ] && [ ! -L "$d" ] || return 0
    id=$(home_scratch_identity "$d") || return 0
    root_dev=$(/usr/bin/stat -f %d "$root" 2>/dev/null) || return 0
    case "$id" in "$root_dev:"*":$(id -u):Directory") ;; *) return 0 ;; esac
    name=${d##*/}
    lower=$(printf '%s' "$name" | tr '[:upper:]' '[:lower:]')
    for denied in "${HOME_SCRATCH_DENIED_NAMES[@]}"; do
        [ "$lower" != "$denied" ] || return 0
    done
    cand=$(cd "$d" 2>/dev/null && pwd -P) && [ "$cand" = "$d" ] || return 0
    ! grep -qxF -- "$cand" <<< "$HOME_SCRATCH_SEEN" || return 0
    HOME_SCRATCH_SEEN+="$cand"$'\n'
    for p in ${HOME_SCRATCH_PROTECTED[@]+"${HOME_SCRATCH_PROTECTED[@]}"}; do
        case "$p" in "$cand"|"$cand"/*) return 0 ;; esac
        [ "$p" = "$HOME_SCRATCH_HOME" ] && continue
        case "$cand" in "$p"/*) return 0 ;; esac
    done
    ! is_in_active_worktree "$cand" allow-self || return 0

    if ! home_scratch_decide "$cand"; then
        keep_item "$cand" "$HS_REASON"
        return 0
    fi
    if ! kib=$(get_size_kib "$cand"); then
        step_failed "$cand" "measure home scratch directory"
        return 0
    fi
    # Re-check just before removal: still the same directory, still idle.
    if [ -L "$cand" ] || [ "$(home_scratch_identity "$cand")" != "$id" ]; then
        keep_item "$cand" "changed during evaluation: ."
        return 0
    fi
    if has_recent_activity_days "$cand" "$HOME_SCRATCH_DAYS"; then
        keep_item "$cand" "recent activity: $(home_scratch_recent_path "$cand" "$HOME_SCRATCH_DAYS")"
        return 0
    fi
    detail="  [home scratch directory] $cand ($(bytes_to_human "$kib"))"
    if [ "$CHECK_MODE" = true ]; then
        term_line would_remove "  Would remove" "$detail"
        record_item would_remove "$cand" "home scratch directory" "$((kib * 1024))"
        # The branch step previews a closed-issue branch this frees.
        for p in ${HS_LINKED[@]+"${HS_LINKED[@]}"}; do WT_WOULD_REMOVE+="$p"$'\n'; done
        return 0
    fi
    printf '  Removing%s\n' "$detail"
    for ((i = 0; i < ${#HS_LINKED[@]}; i++)); do
        if reason=$(home_scratch_lock_reason "${HS_OWNERS[i]}" "${HS_LINKED[i]}" false); then
            step_failed "$cand" "worktree lock not released: $reason: ${HS_LINKED[i]#"$cand"/}"
            return 0
        fi
        # No --force: if git refuses, it says why and the rest stays.
        remove_registered_worktree "${HS_OWNERS[i]}" "${HS_LINKED[i]}" || return 0
        REMOVED_WORKTREES+="${HS_LINKED[i]}"$'\n'
    done
    for p in ${HS_CLONES[@]+"${HS_CLONES[@]}"}; do
        # A full clone that passed every check above: plain delete is safe.
        if ! rm -rf -- "$p"; then
            step_failed "$cand" "remove clone ${p#"$cand"/}"
            return 0
        fi
    done
    if [ "$HS_IS_MKTEMP" = true ]; then
        if [ -e "$cand" ] || [ -L "$cand" ]; then
            if ! rm -rf -- "$cand"; then
                step_failed "$cand" "remove mktemp scratch directory"
                return 0
            fi
        fi
    else
        # What is left is empty directories only: rmdir, deepest first.
        if [ -e "$cand" ] || [ -L "$cand" ]; then
            /usr/bin/find "$cand" -xdev -depth -type d -empty -delete 2>/dev/null || true
        fi
        if [ -e "$cand" ] || [ -L "$cand" ]; then
            step_failed "$cand" "not empty after removing its git trees"
            return 0
        fi
    fi
    record_item removed "$cand" "home scratch directory" "$((kib * 1024))"
    term_line removed "    ✓ Removed"
}

home_scratch_pass() {
    local cache root kind root_real p var ws_real r url key keys seen_names="" pname
    term_line step "Home scratch directories (idle >$HOME_SCRATCH_DAYS days)"
    if [ "$EXPLICIT_PROJECTS" = true ]; then
        term_line skipped "  Skipped" "  home scratch directories (omitted from scoped runs)"
        record_item skipped "$HOME" "home scratch directories omitted from scoped runs"
        return 0
    fi
    case "$HOME" in /?*) ;; *) return 0 ;; esac
    HOME_SCRATCH_HOME=$(cd "$HOME" 2>/dev/null && pwd -P) || return 0
    HOME_SCRATCH_PROTECTED=("$HOME_SCRATCH_HOME")
    HOME_SCRATCH_PROJECT_NAMES=("loom")
    seen_names=$'loom\n'
    HOME_SCRATCH_WS_PATHS=()
    HOME_SCRATCH_WS_KEYS=()
    for p in "$SCRIPT_DIR" ${PROJECT_DIRS[@]+"${PROJECT_DIRS[@]}"} ${PROJECT_DIR:+"$PROJECT_DIR"} \
             ${PROJECTS[@]+"${PROJECTS[@]}"}; do
        HOME_SCRATCH_PROTECTED+=("$(cd "$p" 2>/dev/null && pwd -P || echo "$p")")
    done
    for p in ${PROJECTS[@]+"${PROJECTS[@]}"}; do
        [ -d "$p/.git" ] && ws_real=$(cd "$p" 2>/dev/null && pwd -P) || continue
        pname=${ws_real##*/}
        if [ -n "$pname" ] && ! grep -qxF -- "$pname" <<< "$seen_names"; then
            HOME_SCRATCH_PROJECT_NAMES+=("$pname")
            seen_names+="$pname"$'\n'
        fi
        keys="dir:$ws_real"$'\n'
        while IFS= read -r r; do
            [ -n "$r" ] || continue
            while IFS= read -r url; do
                [ -n "$url" ] || continue
                if key=$(home_scratch_remote_key "$url" "$ws_real"); then
                    keys+="$key"$'\n'
                fi
            done < <(git -C "$ws_real" remote get-url --all "$r" 2>/dev/null)
        done < <(git -C "$ws_real" remote 2>/dev/null || true)
        HOME_SCRATCH_WS_PATHS+=("$ws_real")
        HOME_SCRATCH_WS_KEYS+=("$keys")
    done
    for var in CARGO_HOME RUSTUP_HOME ELAN_HOME HOMEBREW_CELLAR HOMEBREW_REPOSITORY HOMEBREW_PREFIX; do
        p=${!var:-}
        case "$p" in /*) HOME_SCRATCH_PROTECTED+=("$(cd "$p" 2>/dev/null && pwd -P || echo "$p")") ;; esac
    done
    cache=${XDG_CACHE_HOME:-}
    case "$cache" in /*) ;; *) cache=$HOME/.cache ;; esac
    for kind in home cache; do
        root=$HOME
        [ "$kind" = home ] || root=$cache
        # A root must be a directory of this user's (not /, not /tmp).
        root_real=$(cd "$root" 2>/dev/null && pwd -P) || continue
        [ "$(/usr/bin/stat -f %u "$root_real" 2>/dev/null)" = "$(id -u)" ] || continue
        for p in "$root_real"/*; do
            home_scratch_name_matches "${p##*/}" "$kind" || continue
            home_scratch_candidate "$p" "$root_real"
        done
    done
    return 0
}

home_scratch_pass
echo ""

# =============================================================================
# PROJECT CLEANUP (skip if --system-only or no project dir)
# =============================================================================

fi  # system phase

if [ "$RUN_PROJECTS" = true ]; then
term_line heading "Project cleanup" "  (${#PROJECTS[@]} workspaces)"
echo ""

if [ "$CHECK_MODE" = false ]; then
    CLEAN_ACTIVITY_SNAPSHOT="$run_dir/activity.json"
    export CLEAN_ACTIVITY_SNAPSHOT
    python3 -B "$SCRIPT_DIR/scripts/build-artifacts.py" snapshot "${PROJECTS[@]}" > "$CLEAN_ACTIVITY_SNAPSHOT"
    : > "$CLEAN_ACTIVITY_SNAPSHOT.dirs"
fi

# Projects other programs run in place (MCP servers, linked CLIs): every
# artifact pass below leaves them alone.
# `|| true` also turns set -e off inside it: a detection failure means less
# protection reported, never an aborted cleanup.
discover_runtime_projects || true
term_line step "Protected runtime projects"
if [ -n "$RUNTIME_PROJECTS" ]; then
    printf '%s' "$RUNTIME_PROJECTS" | while IFS=$'\t' read -r name why; do
        keep_item "$name" "runtime: $why"
    done
else
    echo "  (none found)"
fi
echo ""

# Node.js caches — only for projects with no recent activity. Deleting these
# from a live project is not a data-loss bug (they regenerate) but it silently
# breaks the next build, which is how this was found: three repos lost their
# deps mid-session while agents were working in them.
term_line step "Node.js caches (projects idle >$NODE_MODULES_AGE_DAYS days)"
for project in "${PROJECTS[@]}"; do
    [ -d "$project" ] || continue
    [ -d "$project/node_modules" ] || [ -d "$project/.next" ] || continue

    pname="$(basename "$project")"

    if runtime_project_reason "$project" >/dev/null; then
        continue
    fi

    if has_recent_project_activity "$project" $NODE_MODULES_AGE_DAYS; then
        keep_item "$project" "recent activity: ${PROJECT_ACTIVITY_REASON:-$pname}"
        continue
    fi

    if has_open_handles "$project"; then
        keep_item "$project" "open handles or incomplete lsof check"
        continue
    fi

    if [ -d "$project/node_modules" ]; then
        remove_item "$project/node_modules" "node_modules"
    fi

    if [ -d "$project/.next" ]; then
        remove_item "$project/.next" "Next.js cache"
    fi
done
echo ""

# Enumerate first so a discovery error cannot silently truncate a project pass.
candidate_file="$CLEAN_EVENT_FILE.candidates"
for project in "${PROJECTS[@]}"; do
    runtime_project_reason "$project" >/dev/null && continue
    if ! python3 -B "$SCRIPT_DIR/scripts/project-candidates.py" "$project" > "$candidate_file"; then
        step_failed "$project" "enumerate project artifacts"
        continue
    fi
    [ -s "$candidate_file" ] || continue
    scan_time=$(date +%s)
    project_in_worktree=false
    if is_in_active_worktree "$project"; then project_in_worktree=true; fi
    while IFS= read -r -d '' kind && IFS= read -r -d '' item &&
          IFS= read -r -d '' expected && IFS= read -r -d '' modified; do
        case "$kind" in
            cache) reason="Python cache"; days=$PYCACHE_AGE_DAYS ;;
            bytecode) reason="stray .pyc"; days=$PYCACHE_AGE_DAYS ;;
            venv) reason="venv"; days=$VENV_AGE_DAYS ;;
            cargo) reason="Rust target"; days=$TARGET_AGE_DAYS ;;
        esac
        if [ -L "$item" ] || [ "$(cd "${item%/*}" && pwd -P)" != "${item%/*}" ]; then
            keep_item "$item" "symlinked artifact path"
        elif [[ "$kind" != cargo && "$kind" != venv ]] &&
             { [ "$project_in_worktree" = true ] || is_in_active_worktree "$item"; }; then
            keep_item "$item" "active worktree"
        # Discovery can tell us to keep a recent item. Re-stat older items
        # before considering removal in case they changed since discovery.
        elif (( scan_time - modified <= days * 86400 )) || ! is_older_than_days "$item" "$days"; then
            keep_item "$item" "recent $reason"
        elif [[ "$kind" = cargo || "$kind" = venv ]]; then
            if has_recent_project_activity "$project" "$days"; then
                keep_item "$item" "recent activity: $PROJECT_ACTIVITY_REASON"
            else
                remove_item "$item" "$reason" verify_build "$item" "$expected" "$project" "$kind" "$days"
            fi
        else
            remove_item "$item" "$reason"
        fi
    done < "$candidate_file"
done

clean_project_lake_builds

# Java/Kotlin build directories
term_line step "Gradle build caches"
has_gradle_build() {
    [ -d "$1/build" ] && { [ -f "$1/build.gradle" ] || [ -f "$1/build.gradle.kts" ]; }
}
for project in "${PROJECTS[@]}"; do
    [ -d "$project" ] || continue
    has_gradle_build "$project" || [ -d "$project/.gradle" ] || continue
    runtime_project_reason "$project" >/dev/null && continue

    if has_open_handles "$project"; then
        keep_item "$project" "open handles"
        continue
    fi
    if has_gradle_build "$project"; then
        remove_item "$project/build" "Gradle build"
    fi

    if [ -d "$project/.gradle" ]; then
        remove_item "$project/.gradle" "Gradle cache"
    fi
done
echo ""

# Per-repo git maintenance
term_line step "Git maintenance"
for project in "${PROJECTS[@]}"; do
    [ -d "$project/.git" ] || continue
    prune_missing_worktrees "$project"
    if [ "$CHECK_MODE" = false ]; then
        git -C "$project" gc --auto || step_failed "$project" "git gc --auto"
    fi
done
echo ""

# =============================================================================
# WORKTREE CLEANUP — clean worktrees and branches for closed GitHub issues,
# plus stale agent-workflow worktrees (audit-*, mechanic-*, researcher-*, …)
# under .loom/worktrees/ and .claude/worktrees/.
# =============================================================================

unset CLEAN_ACTIVITY_SNAPSHOT
fi  # project phase

if [ "$RUN_WORKTREES" = true ]; then
term_line heading "Worktree cleanup"
echo ""

# Only the closed-issue test needs GitHub. Age-based removal runs without it.
GH_OK=true
if ! command -v gh >/dev/null || ! GH_PROMPT_DISABLED=1 timeout 10 gh api user --silent </dev/null >/dev/null 2>&1; then
    GH_OK=false
    term_line skipped "  Skipped" "  closed-issue checks need GitHub (unavailable or unauthenticated)"
    record_item skipped worktrees "closed-issue checks need GitHub (unavailable or unauthenticated)"
    echo ""
fi

wt_cleaned=0
wt_skipped=0
br_cleaned=0
tmux_cleaned=0
WT_SEEN=""

# The removal bar for worktree $2 of repo $1, of class $3: "managed" (under
# <project>/.loom/worktrees or <project>/.claude/worktrees) or "external"
# (anywhere else). Keeps it, and says why, unless all of these hold:
#   - an issue-N worktree's issue is CLOSED (needs GitHub; unknown keeps);
#   - it has been idle >WORKTREE_AGE_DAYS, recursively (activity anywhere in
#     the tree counts); a closed-issue worktree under a managed root is exempt;
#   - no process has it open, and it holds no uncommitted or unpushed work;
#   - nothing git status hides either (unpushed_reason: nested repos,
#     skip-worktree/assume-unchanged entries, in-progress operations,
#     per-worktree refs);
#   - external only: every git-ignored path is an allowlisted directory that an
#     ignore pattern matches itself (ignored_path_regenerable), since
#     `git worktree remove` deletes it;
#   - any lock names an owner process that is gone (release_stale_lock).
worktree_removable() {
    local project="$1" wt="$2" class="$3" name="${2##*/}" state reason closed=false
    if [[ "$name" =~ ^issue-[0-9]+$ ]]; then
        if [ "$GH_OK" != true ]; then
            keep_item "$wt" "issue state unknown"
            return 1
        fi
        if ! state=$(cd "$project" && timeout 10 gh issue view "${name#issue-}" --json state --jq '.state' 2>/dev/null); then
            record_item skipped "$project#${name#issue-}" "issue lookup unavailable"
            return 1
        fi
        if [ "$state" != CLOSED ]; then
            keep_item "$wt" "issue $state"
            return 1
        fi
        closed=true
    fi
    if [ "$closed" = false ] || [ "$class" = external ]; then
        if has_recent_activity_days "$wt" "$WORKTREE_AGE_DAYS"; then
            keep_item "$wt" "recent activity"
            return 1
        fi
    fi
    if has_open_handles "$wt"; then
        keep_item "$wt" "open handles"
        return 1
    fi
    # Never delete work that exists nowhere else: uncommitted/untracked files,
    # or commits (with or without an upstream) that no remote ref contains.
    if reason=$(unpushed_reason "$wt"); then
        keep_item "$wt" "$reason"
        return 1
    fi
    if [ "$class" = external ] && reason=$(unrecoverable_ignored_reason "$wt"); then
        keep_item "$wt" "$reason"
        return 1
    fi
    if [ -f "$wt/.git" ] && ! release_stale_lock "$project" "$wt"; then
        return 1
    fi
    return 0
}

# Evaluates candidate $2 of repo $1, found as $3: "registered" (listed by
# `git worktree list`, wherever it lives) or "clone" (a full clone under a
# managed root). The only place this phase removes a worktree.
evaluate_worktree() {
    local project="$1" wt="$2" kind="$3" real class reason common size_kib p
    if [ ! -e "$wt" ] && [ ! -L "$wt" ]; then
        keep_item "$wt" "missing"
        wt_skipped=$((wt_skipped + 1))
        return 0
    fi
    if ! real=$(cd "$wt" 2>/dev/null && pwd -P) || [ "$real" != "$wt" ]; then
        keep_item "$wt" "reached through a symlink or unresolvable"
        wt_skipped=$((wt_skipped + 1))
        return 0
    fi
    # Evaluated once: another repository's list or the /tmp clone pass may
    # already have reached the same directory.
    if grep -qxF -- "$real" <<< "$WT_SEEN$TMP_PASS_PATHS"; then
        return 0
    fi
    WT_SEEN+="$real"$'\n'
    # Never a selected project or home, and never a directory holding one or
    # another registered worktree: removing it would take them along.
    for p in "$HOME" ${PROJECTS[@]+"${PROJECTS[@]}"}; do
        if [ "$p" = "$real" ]; then
            keep_item "$wt" "is a workspace project or home"
            wt_skipped=$((wt_skipped + 1))
            return 0
        fi
    done
    while IFS= read -r p; do
        case "$p" in
            "$real"/?*)
                keep_item "$wt" "contains another worktree, a project or home"
                wt_skipped=$((wt_skipped + 1))
                return 0 ;;
        esac
    done <<< "$HOME"$'\n'"$(printf '%s\n' ${PROJECTS[@]+"${PROJECTS[@]}"})"$'\n'"$ACTIVE_WORKTREES"
    if reason=$(managed_worktree_reason "$project" "$real"); then
        class=managed
    elif [ "$reason" = "outside managed roots" ]; then
        class=external
    else
        keep_item "$wt" "$reason"
        wt_skipped=$((wt_skipped + 1))
        return 0
    fi
    if [ "$kind" = registered ]; then
        # It must still be a linked worktree of this repository.
        if [ ! -f "$real/.git" ] \
           || ! common=$(cd "$real" && cd "$(git rev-parse --git-common-dir 2>/dev/null)" && pwd -P) \
           || [ "$common" != "$project/.git" ]; then
            keep_item "$wt" "not a linked worktree of $project"
            wt_skipped=$((wt_skipped + 1))
            return 0
        fi
    fi
    if ! worktree_removable "$project" "$real" "$class"; then
        wt_skipped=$((wt_skipped + 1))
        return 0
    fi
    reason="worktree"
    [ "$class" = managed ] || reason="external worktree"
    [ "$kind" = registered ] || reason="stray clone"
    size_kib=$(get_size_kib "$real") || { step_failed "$real" "measure worktree"; return 0; }
    echo "  [$reason] $real ($(bytes_to_human "$size_kib"))"
    if [ "$CHECK_MODE" = true ]; then
        record_item would_remove "$real" "$reason" "$((size_kib * 1024))"
        # The branch step uses this list to preview branches removals free.
        if [ "$kind" = registered ]; then WT_WOULD_REMOVE+="$real"$'\n'; fi
    elif [ "$kind" = clone ]; then
        # A full clone that passed the WIP checks above: plain delete is safe.
        remove_item "$real" "$reason"
    elif remove_registered_worktree "$project" "$real"; then
        # No --force and no rm -rf fallback: if git refuses (e.g. files
        # appeared since the checks), it is left for a future run.
        record_item removed "$real" "$reason" "$((size_kib * 1024))"
        REMOVED_WORKTREES+="$real"$'\n'
        if [ "$class" = external ]; then remove_empty_parents "$real"; fi
    else
        wt_skipped=$((wt_skipped + 1))
        return 0
    fi
    wt_cleaned=$((wt_cleaned + 1))
    return 0
}

for project in ${UNREGISTERED_LINKED[@]+"${UNREGISTERED_LINKED[@]}"}; do
    keep_item "$project" "not a registered worktree of a workspace repository"
    wt_skipped=$((wt_skipped + 1))
done

for project in "${PROJECTS[@]}"; do
    [ -d "$project/.git" ] || continue

    has_worktrees=false
    has_branches=false

    # git's list is the source of every registered linked worktree, wherever
    # it lives (managed roots, workspace siblings, other volumes, temp dirs).
    if load_worktrees "$project"; then
        listed=("${WT_PATH[@]}")
        listed_bare=("${WT_BARE[@]}")
        listed_prunable=("${WT_PRUNABLE[@]}")
    else
        keep_item "$project" "cannot list worktrees"
        listed=()
    fi

    # The managed roots are also walked for what git does not know about:
    # stray full clones, and residue of lost registrations (never deleted).
    for worktree_root in "$project/.loom/worktrees" "$project/.claude/worktrees"; do
        [ "${#listed[@]}" -gt 0 ] || break
        [ -d "$worktree_root" ] || continue
        if ! is_physical_dir "$worktree_root"; then
            keep_item "$worktree_root" "symlinked worktree root"
            continue
        fi
        for worktree_dir in "$worktree_root"/*; do
            [ -d "$worktree_dir" ] || continue
            if ! reason=$(managed_worktree_reason "$project" "$worktree_dir"); then
                keep_item "$worktree_dir" "$reason"
                continue
            fi
            has_worktrees=true
            # Registered worktrees, and directories that hold them, are
            # evaluated below from git's list.
            holds_registered=false
            for ((i = 1; i < ${#listed[@]}; i++)); do
                case "${listed[i]}" in
                    "$worktree_dir"|"$worktree_dir"/*) holds_registered=true; break ;;
                esac
            done
            [ "$holds_registered" = false ] || continue
            # A dir here that is not a git tree at all is likely the residue
            # of a lost worktree registration — its files may be the only copy
            # of someone's work. Report, never delete.
            if [ ! -e "$worktree_dir/.git" ] || ! git -C "$worktree_dir" rev-parse --git-dir >/dev/null 2>&1; then
                keep_item "$worktree_dir" "not a git tree"
                wt_skipped=$((wt_skipped + 1))
                continue
            fi
            if [ ! -d "$worktree_dir/.git" ]; then
                keep_item "$worktree_dir" "linked worktree not registered with this repository"
                wt_skipped=$((wt_skipped + 1))
                continue
            fi
            evaluate_worktree "$project" "$worktree_dir" clone
        done
    done

    # Index 0 is the main worktree: never a candidate. Neither are bare
    # entries. Prunable records (directory gone) are handled by
    # prune_missing_worktrees, which proves they are not on an unmounted volume.
    for ((i = 1; i < ${#listed[@]}; i++)); do
        [ "${listed_bare[i]}" = false ] && [ "${listed_prunable[i]}" = false ] || continue
        has_worktrees=true
        evaluate_worktree "$project" "${listed[i]}" registered
    done
    prune_missing_worktrees "$project"

    # Clean feature branches for closed issues (feature/issue-*)
    branches=$(cd "$project" && git branch 2>/dev/null | grep "feature/issue-" | sed 's/^[*+ ]*//' || true)
    if [ -n "$branches" ]; then
        has_branches=true
        for branch in $branches; do
            issue_num=$(echo "$branch" | sed 's/feature\/issue-//' | sed 's/-.*//' | sed 's/[^0-9].*//')

            if ! echo "$issue_num" | grep -q '^[0-9]\+$'; then
                continue
            fi

            if [ "$GH_OK" != true ]; then
                keep_item "$project:$branch" "issue state unknown"
                continue
            fi
            issue_state=$(cd "$project" && timeout 10 gh issue view "$issue_num" --json state --jq '.state' 2>/dev/null) || { record_item skipped "$project#$issue_num" "issue lookup unavailable"; continue; }

            if [ "$issue_state" = "CLOSED" ]; then
                if [ -z "$(git -C "$project" branch -r --contains "$branch")" ]; then
                    keep_item "$project:$branch" "commits unavailable on a remote"
                    continue
                fi
                # git refuses to delete a branch checked out in a worktree.
                # This step never removes, unlocks or prunes a worktree: the
                # worktree pass above is the only place that does, under its
                # own rules. A worktree it removed no longer holds its branch,
                # so that branch is deleted here in the same run. Any other
                # holder (managed or not, present or missing) keeps the branch.
                if ! holders=$(branch_worktrees "$project" "$branch"); then
                    keep_item "$project:$branch" "cannot list worktrees"
                    continue
                fi
                held=""
                while IFS= read -r holder; do
                    [ -n "$holder" ] || continue
                    # --check removed nothing. A holder previewed as removed
                    # (same physical path, as git matches it) or as a pruned
                    # record (its directory is gone, so its recorded path) is
                    # gone by now in a live run.
                    if [ "$CHECK_MODE" = true ]; then
                        holder_abs=$(cd "$holder" 2>/dev/null && pwd -P) || holder_abs=$holder
                        if grep -qxF -- "$holder_abs" <<< "$WT_WOULD_REMOVE"; then
                            continue
                        fi
                    fi
                    held=$holder
                    break
                done <<< "$holders"
                if [ -n "$held" ]; then
                    keep_item "$project:$branch" "checked out in worktree $held"
                    continue
                fi
                if [ "$CHECK_MODE" = true ]; then
                    record_item would_remove "$project:$branch" "closed issue"
                elif git -C "$project" branch -D "$branch"; then
                    record_item removed "$project:$branch" "closed issue"
                    br_cleaned=$((br_cleaned + 1))
                else
                    step_failed "$project:$branch" "delete closed-issue branch"
                fi
            else
                keep_item "$project:$branch" "issue $issue_state"
            fi
        done
    fi
done

echo ""

term_line step "Build output in kept worktrees (idle >$TARGET_AGE_DAYS days)"
# The project phase finds the projects other programs run in place; a
# --worktrees-only run has not looked yet.
[ "$RUN_PROJECTS" = true ] || discover_runtime_projects || true
clean_worktree_builds
echo ""

# Clean Loom tmux sessions (loom-*)
if [ "$GH_OK" = true ]; then
term_line step "Loom tmux sessions"
if [ "$EXPLICIT_PROJECTS" = true ] || [ "$PHASE" = "--worktrees-only" ] || [ ! -t 0 ]; then
    record_item skipped tmux "global sessions omitted from scoped or unattended runs"
elif command -v tmux >/dev/null; then
    while IFS= read -r session; do
        case "$session" in loom-*) ;; *) continue ;; esac
        if [ "$CHECK_MODE" = true ]; then record_item would_remove "$session" "Loom tmux session"
        elif tmux kill-session -t "$session"; then record_item removed "$session" "Loom tmux session"
        else step_failed "$session" "stop tmux session"; fi
    done < <(tmux list-sessions -F '#{session_name}' 2>/dev/null)
fi
fi  # tmux sessions need the same GitHub gate as before

echo "  Worktrees removed: $wt_cleaned  Branches deleted: $br_cleaned"
[ $wt_skipped -gt 0 ] && echo "  Worktrees kept (open/uncommitted): $wt_skipped"
echo ""

fi  # worktree phase

if [ "$RUN_SYSTEM" = true ]; then
    if command -v python3 >/dev/null; then
        python3 -B "$SCRIPT_DIR/scripts/system_report.py" ${RETENTION_CODEX_SESSIONS_DAYS:+--codex-sessions-days "$RETENTION_CODEX_SESSIONS_DAYS"} "${PROJECTS[@]}" || step_failed "system report" "diagnostics failed"
    else
        echo "  System diagnostics skipped: python3 unavailable"
        record_item skipped "system report" "python3 unavailable"
    fi
fi

# =============================================================================
# SUMMARY
# =============================================================================

[ -z "$SHARED_CARGO_SUMMARY" ] || echo "$SHARED_CARGO_SUMMARY"
term_line heading "Disk usage"
df -h / | tail -1 | awk '{print "  Available: " $4 " (" $5 " used)"}'
