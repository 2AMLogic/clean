# Sourced by cleanup.sh. Python discovery only reads configuration and files.
# Status 0 means keep. An inspection failure must never authorize deletion.
has_recent_project_activity() {
    local project="$1" days="$2"
    if ! PROJECT_ACTIVITY_REASON=$(python3 -B "$SCRIPT_DIR/scripts/build-artifacts.py" activity "$project" "$days"); then
        PROJECT_ACTIVITY_REASON="could not verify project activity"
    fi
    [ -n "$PROJECT_ACTIVITY_REASON" ]
}

verify_build() {
    local path="$1" expected="$2" handle_root="$3" kind="$4" evidence
    shift 4
    if ! evidence=$(python3 -B "$SCRIPT_DIR/scripts/build-artifacts.py" verify "$path" "$expected" "$kind" "$@"); then
        keep_item "$path" "could not verify build contents"
        return 1
    elif [ -n "$evidence" ]; then
        keep_item "$path" "$evidence"
        return 1
    elif has_open_handles "$handle_root"; then
        keep_item "$path" "open handles or incomplete lsof check"
        return 1
    elif { [ "$kind" = shared ] || [ "$kind" = cargo ]; } && cargo_may_be_running; then
        keep_item "$path" "cargo or rustc active, or process list unavailable"
        return 1
    elif [ "$(cd "$path" && pwd -P)" != "$path" ] || [ "$(/usr/bin/stat -f '%d:%i' "$path")" != "$expected" ]; then
        keep_item "$path" "build path changed during inspection"
        return 1
    fi
    return 0
}

clean_lake_builds() {
    local project="$1" builds="$2" build expected owner why
    if ! python3 -B "$SCRIPT_DIR/scripts/build-artifacts.py" lake "$project" "$EXPLICIT_PROJECTS" > "$builds"; then
        step_failed "$project" "could not enumerate Lake builds"
        return
    fi
    while IFS= read -r -d '' build && IFS= read -r -d '' expected && IFS= read -r -d '' owner; do
        if why=$(runtime_project_reason "$build"); then
            keep_item "$build" "$why"
        elif has_recent_project_activity "$owner" "$LAKE_AGE_DAYS"; then
            keep_item "$build" "recent project activity: $PROJECT_ACTIVITY_REASON"
        else
            remove_item "$build" "Lake build" verify_build "$build" "$expected" "$owner" lake
        fi
    done < "$builds"
}

clean_project_lake_builds() {
    local project builds="$CLEAN_EVENT_FILE.candidates"
    for project in "${PROJECTS[@]}"; do
        [ -d "$project" ] || continue
        clean_lake_builds "$project" "$builds"
    done
}

# Build output inside the worktrees this run keeps. A worktree is kept whole
# while its issue is open or it holds unpushed work, often for months, and
# the per-project passes never look under the managed worktree roots. What
# goes here is only what a tool regenerates from a committed manifest:
# node_modules beside a package.json, a Cargo-tagged target directory, a
# virtualenv, and Terraform's downloaded providers beside their lock file.
# Each must be git-ignored, hold no tracked file or repository, be untouched
# for its threshold at every level, and belong to a checkout with no authored
# activity in that time and no open handles. Source is never touched.
clean_worktree_builds() {
    local project root kind item expected checkout days reason why last="" recent=""
    local candidates="$CLEAN_EVENT_FILE.candidates"
    for project in "${PROJECTS[@]}"; do
        [ -d "$project/.git" ] || continue
        for root in "$project/.loom/worktrees" "$project/.claude/worktrees"; do
            [ -d "$root" ] && [ ! -L "$root" ] && [ "$(cd "$root" && pwd -P)" = "$root" ] || continue
            if ! python3 -B "$SCRIPT_DIR/scripts/build-artifacts.py" worktree-builds "$root" > "$candidates"; then
                step_failed "$root" "enumerate worktree build output"
                continue
            fi
            while IFS= read -r -d '' kind && IFS= read -r -d '' item &&
                  IFS= read -r -d '' expected && IFS= read -r -d '' checkout; do
                case "$kind" in
                    wt-node) reason="worktree node_modules"; days=$NODE_MODULES_AGE_DAYS ;;
                    wt-venv) reason="worktree venv"; days=$VENV_AGE_DAYS ;;
                    wt-cargo) reason="worktree Rust target"; days=$TARGET_AGE_DAYS ;;
                    wt-providers) reason="worktree Terraform providers"; days=$TARGET_AGE_DAYS ;;
                    *) continue ;;
                esac
                [ -d "$item" ] || continue
                if why=$(runtime_checkout_reason "$checkout"); then
                    keep_item "$item" "$why"
                    continue
                fi
                if [ "$checkout|$days" != "$last" ]; then
                    last="$checkout|$days"
                    if has_recent_project_activity "$checkout" "$days"; then recent=$PROJECT_ACTIVITY_REASON; else recent=""; fi
                fi
                if [ -n "$recent" ]; then
                    keep_item "$item" "recent worktree activity: $recent"
                else
                    remove_item "$item" "$reason" verify_build "$item" "$expected" "$checkout" "$kind" "$days"
                fi
            done < "$candidates"
        done
    done
}

# pgrep exits 1 for no matches, and >=2 for an unavailable inspection.
cargo_may_be_running() {
    local cmd status
    for cmd in cargo rustc; do
        if pgrep -x "$cmd" >/dev/null; then return 0; else status=$?; fi
        [ "$status" -eq 1 ] || return 0
    done
    return 1
}

clean_shared_target() {
    local target candidates profile expected before after size_delta
    local cargo_home="${CARGO_HOME:-$HOME/.cargo}"
    [ -n "${CARGO_TARGET_DIR:-}${CARGO_BUILD_TARGET_DIR:-}" ] || [ -f "$cargo_home/config" ] || [ -f "$cargo_home/config.toml" ] || return 0
    if ! target=$(python3 -B "$SCRIPT_DIR/scripts/build-artifacts.py" target); then
        step_failed "Cargo configuration" "could not resolve the shared target directory"
        return
    fi
    [ -n "$target" ] && [ -d "$target" ] || return 0
    target=$(cd "$target" && pwd -P) || return 0
    case "$(cd "$HOME" && pwd -P)/" in
        "$target"/|"$target"/*) keep_item "$target" "target contains the home directory"; return ;;
    esac
    if [ "$target" = / ]; then keep_item "$target" "target is the filesystem root"; return; fi
    before=$(get_size_kib "$target") || { step_failed "$target" "measure shared Cargo target"; return; }
    SHARED_CARGO_SUMMARY="Shared Cargo target: $target ($(bytes_to_human "${before:-0}"))"
    echo "$SHARED_CARGO_SUMMARY"
    if is_in_active_worktree "$target"; then
        keep_item "$target" "inside a registered worktree"
        return
    fi
    if cargo_may_be_running; then
        keep_item "$target" "cargo or rustc active, or process list unavailable"
        return
    fi
    candidates="$CLEAN_EVENT_FILE.candidates"
    if ! python3 -B "$SCRIPT_DIR/scripts/build-artifacts.py" profiles "$target" > "$candidates"; then
        step_failed "$target" "could not enumerate Cargo profiles"
        return
    fi
    if [ ! -s "$candidates" ]; then
        keep_item "$target" "no recognized Cargo profiles"
    fi
    while IFS= read -r -d '' profile && IFS= read -r -d '' expected; do
        remove_item "$profile" "stale shared Cargo profile" verify_build "$profile" "$expected" "$profile" shared "$TARGET_AGE_DAYS"
    done < "$candidates"
    if [ "$CHECK_MODE" = false ]; then
        after=$(get_size_kib "$target") || { step_failed "$target" "measure cleaned Cargo target"; return; }
        size_delta=$((before - after))
        [ "$size_delta" -ge 0 ] || size_delta=0
        SHARED_CARGO_SUMMARY="Shared Cargo target: $target ($(bytes_to_human "${after:-0}"), $((size_delta * 1024)) bytes freed)"
    fi
}
