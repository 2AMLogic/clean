#!/bin/bash
# Build output inside kept worktrees: only regenerable, git-ignored, idle
# output goes, and only from an idle checkout under a managed worktree root.
set -eu
SCRIPT_DIR=$(cd "$(dirname "$0")/.." && pwd -P)
source "$SCRIPT_DIR/scripts/build-artifacts.sh"
source "$SCRIPT_DIR/scripts/terminal.sh"
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
fixture=$(cd "$fixture" && pwd -P)
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_AUTHOR_NAME=test GIT_COMMITTER_NAME=test
export GIT_AUTHOR_EMAIL=test@example.invalid GIT_COMMITTER_EMAIL=test@example.invalid
export GIT_AUTHOR_DATE=2001-01-01T00:00:00Z GIT_COMMITTER_DATE=2001-01-01T00:00:00Z
TAG='Signature: 8a477f597d28d172789f06886806bc55
# This file is a cache directory tag created by cargo.'

has_open_handles() { [ "${busy_dir:-}" = "$1" ]; }
eval "$(sed -n '/^runtime_checkout_reason() {/,/^}/p' "$SCRIPT_DIR/cleanup.sh")"
RUNTIME_PATHS=""
record_item() { :; }
keep_item() { echo "KEEP $1 ($2)"; }
step_failed() { echo "unexpected error: $*" >&2; exit 1; }
bytes_to_human() { echo "${1}K"; }
eval "$(sed -n '/^remove_item() {/,/^}/p' "$SCRIPT_DIR/cleanup.sh")"
age() { find "$@" -exec touch -h -t 200101010000 {} +; }
fail() { echo "FAIL: $*" >&2; exit 1; }

project="$fixture/ws/main"
git init -q "$project"
printf 'node_modules/\ntarget/\n.venv/\n.terraform/\ncustom-target/\n.loom/\n' > "$project/.gitignore"
mkdir -p "$project/web" "$project/infra" "$project/crate"
echo '{}' > "$project/web/package.json"
echo '[package]' > "$project/crate/Cargo.toml"
echo 'lock' > "$project/infra/.terraform.lock.hcl"
echo 'source' > "$project/main.py"
git -C "$project" add -A
git -C "$project" commit -qm base

# One worktree's worth of build output, every piece old.
populate() {
    local wt="$1"
    mkdir -p "$wt/web/node_modules/pkg" "$wt/crate/target/debug" "$wt/.venv/lib" \
             "$wt/infra/.terraform/providers/registry" "$wt/custom-target/debug"
    echo code > "$wt/web/node_modules/pkg/index.js"
    echo "$TAG" > "$wt/crate/target/CACHEDIR.TAG"; echo obj > "$wt/crate/target/debug/a.o"
    echo "$TAG" > "$wt/custom-target/CACHEDIR.TAG"; echo obj > "$wt/custom-target/debug/a.o"
    echo 'home = /usr/bin' > "$wt/.venv/pyvenv.cfg"; echo lib > "$wt/.venv/lib/site.py"
    echo provider > "$wt/infra/.terraform/providers/registry/bin"
    echo '{"backend":{}}' > "$wt/infra/.terraform/terraform.tfstate"
    age "$wt"
}
add_worktree() { git -C "$project" worktree add -q --detach "$1" HEAD; populate "$1"; }
PROJECTS=("$project")
CLEAN_EVENT_FILE="$fixture/events"
NODE_MODULES_AGE_DAYS=7 VENV_AGE_DAYS=7 TARGET_AGE_DAYS=7
outputs() { echo "$1/web/node_modules" "$1/crate/target" "$1/custom-target" "$1/.venv" "$1/infra/.terraform/providers"; }
all_present() { local p; for p in $(outputs "$1"); do [ -d "$p" ] || fail "$2: $p is gone"; done; }
all_gone() { local p; for p in $(outputs "$1"); do [ ! -e "$p" ] || fail "$2: $p remains"; done; }

wt="$project/.loom/worktrees/issue-1"
add_worktree "$wt"
# The main checkout is not this pass's business.
mkdir -p "$project/web/node_modules/pkg"; age "$project/web/node_modules"

CHECK_MODE=true
clean_worktree_builds > "$fixture/out"
all_present "$wt" "--check"
[ "$(grep -c 'Would remove' "$fixture/out")" = 5 ] || fail "--check lists five items: $(cat "$fixture/out")"

CHECK_MODE=false
busy_dir="$wt"; clean_worktree_builds > "$fixture/out"; busy_dir=""
all_present "$wt" "open handles in the worktree"
# A server launched from inside this worktree makes it runtime; one launched
# from the main checkout does not; a project kept by name keeps its worktrees.
RUNTIME_PATHS="mcp"$'\t'"$wt/web/server.js"$'\n'
clean_worktree_builds > "$fixture/out"
all_present "$wt" "MCP server inside the worktree"
grep -q 'runtime: mcp' "$fixture/out" || fail "names the runtime reason"
RUNTIME_PATHS="keepBuildArtifacts"$'\t'"$project"$'\n'
clean_worktree_builds > "$fixture/out"
all_present "$wt" "project kept by name"
RUNTIME_PATHS="mcp"$'\t'"$project/web/server.js"$'\n'"linked"$'\t'"$project"$'\n'
touch "$wt/main.py"; clean_worktree_builds > "$fixture/out"
all_present "$wt" "recent source edit"
grep -q 'recent worktree activity: file main.py' "$fixture/out" || fail "names the recent file"
age "$wt/main.py"
touch "$wt/crate/target/debug/a.o"; clean_worktree_builds > "$fixture/out"
[ -d "$wt/crate/target" ] || fail "a recent file inside an artifact keeps it"
age "$wt/crate/target"

clean_worktree_builds > "$fixture/out"
all_gone "$wt" "idle worktree"
[ -f "$wt/infra/.terraform/terraform.tfstate" ] || fail "the Terraform backend record stays"
[ -f "$wt/main.py" ] && [ -f "$wt/web/package.json" ] || fail "source stays"
[ -z "$(git -C "$wt" status --porcelain)" ] || fail "the worktree stays clean"
[ -d "$project/web/node_modules" ] || fail "the main checkout is untouched"

# What is not provably regenerable output is kept.
wt="$project/.loom/worktrees/issue-2"
add_worktree "$wt"
rm "$wt/crate/target/CACHEDIR.TAG"                      # an authored directory named target
git -C "$wt" rm -q --cached web/package.json; rm "$wt/web/package.json"   # node_modules with no manifest
rm "$wt/.venv/pyvenv.cfg"                               # a folder named .venv
git -C "$wt" rm -q --cached infra/.terraform.lock.hcl; rm "$wt/infra/.terraform.lock.hcl"
sed -i '' '/custom-target/d' "$wt/.gitignore"           # tagged, but not ignored here
git -C "$wt" commit -qam 'drop manifests'
age "$wt"
clean_worktree_builds > "$fixture/out"
all_present "$wt" "unproven output"

wt="$project/.loom/worktrees/issue-3"
add_worktree "$wt"
echo keep > "$wt/web/node_modules/pkg/tracked.js"
git -C "$wt" add -f web/node_modules/pkg/tracked.js; git -C "$wt" commit -qm 'tracked file in output'
git init -q "$wt/crate/target/debug/clone"              # a repository inside the output
mv "$wt/.venv" "$fixture/real-venv"; ln -s "$fixture/real-venv" "$wt/.venv"
age "$wt" "$fixture/real-venv"
clean_worktree_builds > "$fixture/out"
[ -f "$wt/web/node_modules/pkg/tracked.js" ] || fail "tracked file inside node_modules"
[ -d "$wt/crate/target/debug/clone/.git" ] || fail "repository inside target"
[ -f "$fixture/real-venv/pyvenv.cfg" ] || fail "symlinked venv target"
[ ! -e "$wt/custom-target" ] || fail "the rest of that worktree is still cleaned"

# A clone an agent made under the managed root, and that clone's worktree.
clone="$project/.loom/worktrees/doctor-9/main"
mkdir -p "${clone%/*}"
git clone -q "$project" "$clone"
populate "$clone"
git -C "$clone" worktree add -q --detach "$clone/.loom/worktrees/issue-4" HEAD
populate "$clone/.loom/worktrees/issue-4"
clean_worktree_builds > "$fixture/out"
all_gone "$clone" "nested clone"
all_gone "$clone/.loom/worktrees/issue-4" "worktree of the nested clone"

# A symlinked managed root is not followed.
other="$fixture/ws/other"
git clone -q "$project" "$other"
mkdir -p "$fixture/elsewhere/wt"
git -C "$other" worktree add -q --detach "$fixture/elsewhere/wt/issue-5" HEAD
populate "$fixture/elsewhere/wt/issue-5"
mkdir -p "$other/.loom"; ln -s "$fixture/elsewhere/wt" "$other/.loom/worktrees"
PROJECTS=("$other")
clean_worktree_builds > "$fixture/out"
all_present "$fixture/elsewhere/wt/issue-5" "symlinked worktree root"
echo 'Worktree build output fixtures passed.'
