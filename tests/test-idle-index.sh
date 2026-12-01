#!/bin/bash
# Git bookkeeping (index, FETCH_HEAD) must not make an idle worktree look
# active, and safety checks must not rewrite a worktree index (#33).
# Everything here runs against a disposable fixture.
set -eu
script="$(cd "$(dirname "$0")/.." && pwd -P)/cleanup.sh"
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
fixture=$(cd "$fixture" && pwd -P)
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_AUTHOR_NAME=test GIT_COMMITTER_NAME=test
export GIT_AUTHOR_EMAIL=test@example.invalid GIT_COMMITTER_EMAIL=test@example.invalid
unset GIT_OPTIONAL_LOCKS

# Load the idle helpers straight from cleanup.sh without running it.
eval "$(sed -n '/^has_recent_activity_find() {$/,/^}$/p;/^has_recent_activity_days() {$/,/^}$/p;/^has_recent_activity_hours() {$/,/^}$/p' "$script")"
declare -F has_recent_activity_find has_recent_activity_days has_recent_activity_hours >/dev/null

project="$fixture/ws/main"
wt="$project/.loom/worktrees/audit-idle"
mkdir -p "$project"
git init -q "$project"
echo 'tracked' > "$project/tracked.txt"
git -C "$project" add tracked.txt
git -C "$project" commit -qm 'initial'
git -C "$project" worktree add -q "$wt" -b audit-idle
wt_gitdir="$project/.git/worktrees/audit-idle"

age_everything() { /usr/bin/find "$project" -exec touch -h -t 200101010000 {} +; }
expect_idle() {
    if has_recent_activity_days "$1" 7; then echo "expected idle (days): $1 [$2]"; exit 1; fi
    if has_recent_activity_hours "$1" 1; then echo "expected idle (hours): $1 [$2]"; exit 1; fi
}
expect_active() {
    has_recent_activity_days "$1" 7 || { echo "expected active (days): $1 [$2]"; exit 1; }
    has_recent_activity_hours "$1" 1 || { echo "expected active (hours): $1 [$2]"; exit 1; }
}

age_everything
expect_idle "$project" "all old"
expect_idle "$wt" "all old"

# Bookkeeping alone reads as idle, for the full clone and the linked worktree.
touch "$project/.git/index" "$project/.git/index.lock" "$project/.git/FETCH_HEAD" "$wt_gitdir/index"
expect_idle "$project" "only bookkeeping recent"
expect_idle "$wt" "only linked index recent"
rm -f "$project/.git/index.lock"

# Real activity still counts: a ref update, a commit, a work-tree change.
age_everything
touch "$project/.git/refs/heads/$(git -C "$project" symbolic-ref --short HEAD)"
expect_active "$project" "ref update"
age_everything
git -C "$wt" commit -q --allow-empty -m 'fresh commit'
expect_active "$project" "commit in linked worktree (main gitdir)"
age_everything
touch "$wt/tracked.txt"
expect_active "$wt" "work-tree file"

# A find error keeps the item (fail safe).
has_recent_activity_days "$fixture/missing" 7 2>/dev/null
has_recent_activity_hours "$fixture/missing" 1 2>/dev/null

# Full runs must leave a dirty-stat index alone, in --check and real mode.
# Same content, different (still old) mtime: git status would normally
# refresh the index, yet the tree itself stays idle.
age_everything
touch -t 200201010000 "$wt/tracked.txt"
index_mtime() { stat -f %m "$wt_gitdir/index"; }
mkdir -p "$fixture/home" "$fixture/bin"
cat > "$fixture/bin/gh" <<'EOF'
#!/bin/sh
[ "$1 $2" = "api user" ] && exit 0
exit 1
EOF
printf '#!/bin/sh\nexit 1\n' > "$fixture/bin/brew"
# No open handles: an unrelated process holding the temp dir open must not
# decide a test about index mtimes (#47).
printf '#!/bin/sh\nexit 1\n' > "$fixture/bin/lsof"
chmod +x "$fixture/bin/gh" "$fixture/bin/brew" "$fixture/bin/lsof"
run_clean() {
    env HOME="$fixture/home" PATH="$fixture/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
        /bin/bash "$script" --worktrees-only --project "$project" "$@" \
        < /dev/null > "$fixture/result" 2>&1 || { cat "$fixture/result"; exit 1; }
    grep -F "$wt" "$fixture/result" | grep -q 'uncommitted/unpushed' || { cat "$fixture/result"; exit 1; }
}
before=$(index_mtime)
sleep 1
run_clean --check
run_clean --check
[ "$(index_mtime)" = "$before" ] || { echo "--check rewrote the worktree index"; exit 1; }
run_clean
[ "$(index_mtime)" = "$before" ] || { echo "real run rewrote the worktree index"; exit 1; }
[ -d "$wt" ]

# Sanity: the fixture really is dirty-stat, so the checks above mean something.
sleep 1
git -C "$wt" status --porcelain > /dev/null
[ "$(index_mtime)" != "$before" ] || { echo "fixture index was not dirty-stat"; exit 1; }
echo "idle index tests passed"
