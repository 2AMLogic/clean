#!/bin/bash
# test-config.sh — end-to-end checks of the optional config file.
#
#   /bin/bash tests/test-config.sh
#
# Hermetic: every run gets a throwaway HOME, TMPDIR and workspace, an empty
# environment (env -i) and a PATH whose brew always fails, so the user's real
# config, Docker, npm and gh are never consulted. Only --check runs, except the
# invalid-config, refused-workspace and swapped-workspace cases, which must
# abort before anything is touched.
set -u
root="$(cd "$(dirname "$0")/.." && pwd -P)"
script="$root/cleanup.sh"
golden="$root/tests/golden"
FAILS=0
F=$(mktemp -d)
F=$(cd "$F" && pwd -P)
trap 'rm -rf "$F"' EXIT

ok() { echo "ok    $1"; }
bad() { echo "FAIL  $1"; FAILS=$((FAILS + 1)); }
check() { if eval "$2"; then ok "$1"; else bad "$1"; fi; }

mkdir -p "$F/home" "$F/tmp" "$F/bin" "$F/projects/example" "$F/with space/spaced" \
    "$F/home/code/tilde" "$F/aged/app" "$F/notadir"
printf '#!/bin/sh\nexit 1\n' > "$F/bin/brew"
chmod +x "$F/bin/brew"
pyc="$F/projects/example/stale file.pyc"
dd if=/dev/zero of="$pyc" bs=1024 count=16 2>/dev/null
touch -t 200001010000 "$pyc"
for p in "$F/with space/spaced" "$F/home/code/tilde"; do
    : > "$p/old.pyc"; touch -t 200001010000 "$p/old.pyc"
done
# A .pyc two days old: kept by the 14-day default, removable at 1 day.
young="$F/aged/app/young.pyc"
: > "$young"
touch -t "$(date -v-2d +%Y%m%d%H%M)" "$young"
cp -Rp "$F/projects" "$F/before"
: > "$F/empty.toml"
: > "$F/notafile"

# run [VAR=value ...] -- ARGS: cleanup.sh in an empty environment.
run() {
    local vars=()
    while [ "$1" != -- ]; do vars+=("$1"); shift; done
    shift
    env -i HOME="$F/home" TMPDIR="$F/tmp/" PATH="$F/bin:/usr/bin:/bin" \
        ${vars[@]+"${vars[@]}"} /bin/bash "${RUN_SCRIPT:-$script}" "$@"
}
normalize() {
    LC_ALL=C sed -e "s|$F|<FIXTURE>|g" -e 's|^clean [0-9][0-9.]*  |clean <VERSION>  |' \
        -e 's|Available: .*|Available: <DISK>|'
}
config() { printf '%b' "$2" > "$F/$1.toml"; }
WS="CLEAN_PROJECT_DIR=$F/projects"

# 6. Golden: no config and an empty config. A tree without config.py cannot
# validate CLEAN_PROJECT_DIR, --project or an auto-detected workspace, so it
# refuses each of them.
run "$WS" -- --projects-only --check --aggressive 2>&1 | normalize > "$F/text"
run "$WS" -- --projects-only --check --aggressive --json 2>/dev/null | normalize > "$F/json"
check "no config: text output matches golden" 'diff "$golden/check-projects-only.txt" "$F/text"'
check "no config: --json output matches golden" 'diff "$golden/check-projects-only.json" "$F/json"'
run "$WS" "CLEAN_CONFIG=$F/empty.toml" -- --projects-only --check --aggressive 2>&1 | normalize > "$F/text"
check "empty CLEAN_CONFIG file: same text output" 'diff "$golden/check-projects-only.txt" "$F/text"'
run "$WS" -- --projects-only --check --aggressive --config "$F/empty.toml" --json 2>/dev/null | normalize > "$F/json"
check "empty --config file: same --json output" 'diff "$golden/check-projects-only.json" "$F/json"'
mkdir -p "$F/home/.config/clean"
: > "$F/home/.config/clean/config.toml"
run "$WS" -- --projects-only --check --aggressive 2>&1 | normalize > "$F/text"
check "empty default config file: same text output" 'diff "$golden/check-projects-only.txt" "$F/text"'
rm -r "$F/home/.config"
mkdir "$F/copy"
cp -Rp "$root/cleanup.sh" "$root/scripts" "$F/copy/"
rm "$F/copy/scripts/config.py"
out=$(RUN_SCRIPT="$F/copy/cleanup.sh" run "$WS" -- --projects-only --check --aggressive 2>&1); status=$?
check "no config.py: CLEAN_PROJECT_DIR cannot be validated and is refused" \
    '[ "$status" = 2 ] && [[ "$out" != *"Would remove"* ]]'
out=$(RUN_SCRIPT="$F/copy/cleanup.sh" run -- --project "$F/projects/example" --projects-only --check 2>&1); status=$?
check "no config.py: --project cannot be validated and is refused" \
    '[ "$status" = 2 ] && [[ "$out" != *"Would remove"* ]]'
mkdir -p "$F/autohome/GitHub/auto"
: > "$F/autohome/GitHub/auto/old.pyc"; touch -t 200001010000 "$F/autohome/GitHub/auto/old.pyc"
out=$(RUN_SCRIPT="$F/copy/cleanup.sh" run "HOME=$F/autohome" -- --projects-only --check 2>&1); status=$?
check "no config and no config.py: an auto-detected workspace cannot be validated and is refused" \
    '[ "$status" = 2 ] && [[ "$out" != *"Would remove"* ]] && [ -f "$F/autohome/GitHub/auto/old.pyc" ]'
check "fixture untouched" 'diff -r "$F/before" "$F/projects"'

# 7. Several workspace dirs, including one with a space and a ~/ entry.
config multi "[workspace]\ndirs = [\"$F/with space\", \"~/code\"]\n"
out=$(run "CLEAN_CONFIG=$F/multi.toml" -- --projects-only --check 2>&1)
check "workspace.dirs scans a dir with a space" '[[ "$out" == *"$F/with space/spaced/old.pyc"* ]]'
check "workspace.dirs scans a ~/ dir" '[[ "$out" == *"$F/home/code/tilde/old.pyc"* ]]'
check "workspace.dirs: two workspaces" '[[ "$out" == *"(2 workspaces)"* ]]'
out=$(run "CLEAN_CONFIG=$F/multi.toml" "$WS" -- --projects-only --check 2>&1)
check "CLEAN_PROJECT_DIR beats workspace.dirs" \
    '[[ "$out" == *"$pyc"* && "$out" != *"spaced"* && "$out" != *"tilde"* ]]'
out=$(run "CLEAN_CONFIG=$F/multi.toml" "$WS" -- --show-config 2>&1)
check "--show-config reports env for CLEAN_PROJECT_DIR" \
    '[[ "$out" == *"workspace.dirs = [\"$F/projects\"]  (env: CLEAN_PROJECT_DIR)"* ]]'
out=$(run "CLEAN_CONFIG=$F/multi.toml" -- --project "$F/projects" --projects-only --check 2>&1)
check "--project beats workspace.dirs" '[[ "$out" == *"$pyc"* && "$out" != *"spaced"* ]]'
out=$(run "CLEAN_CONFIG=$F/multi.toml" "CLEAN_PROJECTS=$F/projects" -- --projects-only --check 2>&1)
check "CLEAN_PROJECTS beats workspace.dirs" '[[ "$out" == *"$pyc"* && "$out" != *"spaced"* ]]'
out=$(run "CLEAN_CONFIG=$F/multi.toml" "CLEAN_PROJECT_DIR=" -- --projects-only --check 2>&1)
check "empty CLEAN_PROJECT_DIR falls through to the file" '[[ "$out" == *"spaced"* ]]'

# 8. A threshold from the file, overridden by its environment variable.
AGED="CLEAN_PROJECT_DIR=$F/aged"
gone="[stray .pyc] $young"
out=$(run "$AGED" -- --projects-only --check 2>&1)
check "default pycache threshold keeps a 2-day-old .pyc" '[[ "$out" != *"$gone"* && "$out" == *"$young"* ]]'
config pycache "[thresholds]\npycache_days = 1\n"
out=$(run "$AGED" "CLEAN_CONFIG=$F/pycache.toml" -- --projects-only --check 2>&1)
check "thresholds.pycache_days = 1 makes it removable" '[[ "$out" == *"$gone"* ]]'
out=$(run "$AGED" "CLEAN_CONFIG=$F/pycache.toml" CLEAN_PYCACHE_AGE_DAYS=30 -- --projects-only --check 2>&1)
check "CLEAN_PYCACHE_AGE_DAYS beats the file" '[[ "$out" != *"$gone"* && "$out" == *"$young"* ]]'
out=$(run "$AGED" "CLEAN_CONFIG=$F/pycache.toml" CLEAN_PYCACHE_AGE_DAYS= -- --projects-only --check 2>&1)
check "empty CLEAN_PYCACHE_AGE_DAYS falls through to the file" '[[ "$out" == *"$gone"* ]]'
out=$(run "$AGED" -- --projects-only --check --config "$F/pycache.toml" 2>&1)
check "--config FILE is read" '[[ "$out" == *"$gone"* ]]'
out=$(run "$AGED" "CLEAN_CONFIG=$F/pycache.toml" CLEAN_PYCACHE_AGE_DAYS=abc -- --projects-only --check 2>&1)
check "invalid env threshold keeps the existing message" \
    '[[ "$out" == *"clean: age thresholds must be positive decimal integers (1–99999)"* ]]'

# keep_projects: file names a project; CLEAN_KEEP_PROJECTS replaces the list.
config keep "[workspace]\nkeep_projects = [\"example\"]\n"
out=$(run "$WS" "CLEAN_CONFIG=$F/keep.toml" -- --projects-only --check 2>&1)
check "workspace.keep_projects protects the project" \
    '[[ "$out" == *"$F/projects/example"*"workspace.keep_projects"* ]]'
out=$(run "$WS" "CLEAN_CONFIG=$F/keep.toml" CLEAN_KEEP_PROJECTS=other -- --projects-only --check 2>&1)
check "CLEAN_KEEP_PROJECTS replaces workspace.keep_projects" \
    '[[ "$out" != *"workspace.keep_projects"* && "$out" == *"(none found)"* ]]'

# 9. Invalid configs abort before any cleanup, even outside --check.
invalid() {  # invalid NAME CONTENT EXPECTED [extra args]
    local name=$1 content=$2 want=$3 status
    shift 3
    config "$name" "$content"
    rm -rf "$F/tmp" "$F/home/.clean"
    mkdir -p "$F/tmp"
    out=$(run "$WS" "CLEAN_CONFIG=$F/$name.toml" -- --projects-only "$@" 2>&1)
    status=$?
    if [ "$status" = 2 ] && [[ "$out" == *"clean: $F/$name.toml: "*"$want"* ]] \
        && [[ "$out" != *"Would remove"* && "$out" != *"Removing"* ]] \
        && [ -z "$(ls -A "$F/tmp")" ] && diff -r "$F/before" "$F/projects" >/dev/null; then
        ok "invalid config aborts: $name"
    else
        bad "invalid config aborts: $name (exit $status) $out"
    fi
}
invalid unknown_key "[thresholds]\nvenv_day = 3\n" "unknown key 'thresholds.venv_day' (did you mean 'venv_days'?)"
invalid unknown_key_run "[thresholds]\nvenv_day = 3\n" "unknown key 'thresholds.venv_day'"
invalid unknown_key_check "[thresholds]\nvenv_day = 3\n" "unknown key" --check
invalid unknown_table "[protect]\npaths = []\n" "unknown table 'protect'"
invalid wrong_table "[workspace]\nvenv_days = 3\n" "(it belongs in [thresholds])"
invalid string_int "[thresholds]\nvenv_days = \"7\"\n" "thresholds.venv_days must be an integer"
invalid bool_int "[thresholds]\nvenv_days = true\n" "thresholds.venv_days must be an integer"
invalid float_int "[thresholds]\nvenv_days = 7.0\n" "thresholds.venv_days must be an integer"
invalid range_int "[thresholds]\ntmp_clone_hours = 100000\n" "thresholds.tmp_clone_hours must be from 1 to 99999"
invalid zero_int "[thresholds]\nlake_days = 0\n" "thresholds.lake_days must be from 1 to 99999"
invalid syntax "[thresholds\n" "invalid TOML"
invalid not_list "[workspace]\ndirs = \"$F/projects\"\n" "workspace.dirs must be a list"
invalid not_string "[workspace]\nkeep_projects = [1]\n" "workspace.keep_projects must contain only strings"
invalid relative "[workspace]\ndirs = [\"projects\"]\n" "must be absolute or start with ~/"
invalid missing_dir "[workspace]\ndirs = [\"$F/nope\"]\n" "does not exist"
invalid file_dir "[workspace]\ndirs = [\"$F/notafile\"]\n" "is not a directory"
invalid tilde_user "[workspace]\ndirs = [\"~root/x\"]\n" "~user paths are not supported"
invalid control "[workspace]\ndirs = [\"$F/a\\\\tb\"]\n" "contains a control character"
invalid keep_slash "[workspace]\nkeep_projects = [\"a/b\"]\n" "must be a bare project name"
invalid fs_root "[workspace]\ndirs = [\"/\"]\n" "the filesystem root"
invalid home "[workspace]\ndirs = [\"~\"]\n" "your home directory"
invalid home_ancestor "[workspace]\ndirs = [\"$F\"]\n" "an ancestor of your home directory"
invalid volumes "[workspace]\ndirs = [\"/Volumes\"]\n" "/Volumes"
invalid checkout "[workspace]\ndirs = [\"$root\"]\n" "clean's own checkout"
# CLEAN_PROJECT_DIR, --project and CLEAN_PROJECTS are held to the deny set too,
# with or without a config file, and abort before any cleanup. Every path here
# is inside the fixture: if a check regressed, the run would scan what it was
# given, so "/" and other real directories are left to tests/test-config.py.
refused() {  # refused NAME EXPECTED [VAR=value ...] -- ARGS
    local name=$1 want=$2 status mode
    shift 2
    for mode in --check ""; do
        rm -rf "$F/tmp" "$F/home/.clean"
        mkdir -p "$F/tmp"
        out=$(run "$@" --projects-only $mode 2>&1)
        status=$?
        if [ "$status" = 2 ] && [[ "$out" == *"clean: "*"$want"* ]] \
            && [[ "$out" != *"Would remove"* && "$out" != *"Removing"* ]] \
            && [ -z "$(ls -A "$F/tmp")" ] && [ -f "$F/home/Library/app/old.pyc" ] \
            && [ -f "$F/home/code/tilde/old.pyc" ]; then
            ok "refused: $name (${mode:-clean})"
        else
            bad "refused: $name (${mode:-clean}) (exit $status) $out"
        fi
    done
}
mkdir -p "$F/home/Library/app" "$F/home/Documents/code/proj"
: > "$F/home/Library/app/old.pyc"; touch -t 200001010000 "$F/home/Library/app/old.pyc"
ln -s "$F/home" "$F/homelink"
refused "CLEAN_PROJECT_DIR is the home directory" "CLEAN_PROJECT_DIR '$F/home' is your home directory" \
    "CLEAN_PROJECT_DIR=$F/home" --
refused "CLEAN_PROJECT_DIR is a symlink to the home directory" "is your home directory" \
    "CLEAN_PROJECT_DIR=$F/homelink" --
refused "CLEAN_PROJECT_DIR is an ancestor of the home directory" "an ancestor of your home directory" \
    "CLEAN_PROJECT_DIR=$F" --
refused "CLEAN_PROJECT_DIR is ~/Library" "is $F/home/Library" "CLEAN_PROJECT_DIR=$F/home/Library" --
refused "CLEAN_PROJECT_DIR does not exist" "CLEAN_PROJECT_DIR '$F/nope' does not exist" \
    "CLEAN_PROJECT_DIR=$F/nope" --
refused "CLEAN_PROJECT_DIR is checked when a config file is present" "is your home directory" \
    "CLEAN_PROJECT_DIR=$F/home" "CLEAN_CONFIG=$F/empty.toml" --
refused "--project ~/Library" "project '$F/home/Library' is $F/home/Library" -- --project "$F/home/Library"
refused "--project is the home directory" "is your home directory" -- --project "$F/home"
refused "--project is a symlink to the home directory" "is your home directory" -- --project "$F/homelink"
refused "--project is an ancestor of the home directory" "an ancestor of your home directory" \
    -- --project "$F"
refused "one bad --project among good ones" "is your home directory" \
    -- --project "$F/projects/example" --project "$F/home"
refused "CLEAN_PROJECTS names the home directory" "is your home directory" \
    "CLEAN_PROJECTS=$F/projects/example:$F/home" --
refused "CLEAN_PROJECTS names ~/Library" "is $F/home/Library" "CLEAN_PROJECTS=$F/home/Library" --
upper=$(printf '%s' "$F" | tr '[:lower:]' '[:upper:]')
if [ -d "$upper/HOME" ] && [ "$upper/HOME" -ef "$F/home" ]; then
    refused "CLEAN_PROJECT_DIR is a case variant of the home directory" "is your home directory" \
        "CLEAN_PROJECT_DIR=$upper/HOME" --
    refused "--project is a case variant of ~/Library" "is $F/home/Library" -- --project "$F/home/LIBRARY"
    refused "CLEAN_PROJECTS is a case variant of the home directory" "is your home directory" \
        "CLEAN_PROJECTS=$upper/HOME" --
    out=$(run "CLEAN_PROJECT_DIR=$F/WITH SPACE" -- --projects-only --check 2>&1)
    check "a case variant of CLEAN_PROJECT_DIR is scanned under its canonical path" \
        '[[ "$out" == *"$F/with space/spaced/old.pyc"* && "$out" != *"WITH SPACE"* ]]'
else
    echo "skip  case-variant checks of the environment and flags: $F is on a case-sensitive filesystem"
fi
if [ -d /System/Volumes/Data ] && [ "/System/Volumes/Data$F" -ef "$F" ]; then
    refused "CLEAN_PROJECT_DIR is a data-volume spelling of the home directory" "is your home directory" \
        "CLEAN_PROJECT_DIR=/System/Volumes/Data$F/home" --
    refused "--project is a data-volume spelling of ~/Library" "is $F/home/Library" \
        -- --project "/System/Volumes/Data$F/home/Library"
else
    echo "skip  data-volume checks of the environment and flags: no firmlinked data volume"
fi
out=$(run -- --project "$F/home/Documents/code/proj" --project "$F/projects/example" --projects-only --check 2>&1); status=$?
check "--project accepts projects, including one inside ~/Documents" \
    '[ "$status" = 0 ] && [[ "$out" == *"$pyc"* && "$out" == *"(2 workspaces)"* ]]'
out=$(run "CLEAN_PROJECT_DIR=$F/nope" "CLEAN_PROJECTS=$F/projects/example" -- --projects-only --check 2>&1); status=$?
check "an unused CLEAN_PROJECT_DIR is not validated when CLEAN_PROJECTS selects the projects" \
    '[ "$status" = 0 ] && [[ "$out" == *"$pyc"* ]]'
out=$(run "CLEAN_PROJECT_DIR=$F/nope" -- --project "$F/projects/example" --projects-only --check 2>&1); status=$?
check "an unused CLEAN_PROJECT_DIR is not validated when --project selects the projects" \
    '[ "$status" = 0 ] && [[ "$out" == *"$pyc"* ]]'
rm -rf "$F/home/Library" "$F/home/Documents"
invalid home_symlink "[workspace]\ndirs = [\"$F/homelink\"]\n" "your home directory"
invalid home_dot "[workspace]\ndirs = [\"$F/home/./code/..\"]\n" "your home directory"
upper=$(printf '%s' "$F" | tr '[:lower:]' '[:upper:]')
if [ -d "$upper/HOME" ] && [ "$upper/HOME" -ef "$F/home" ]; then
    invalid home_upper "[workspace]\ndirs = [\"$upper/HOME\"]\n" "your home directory"
    invalid home_upper_slash "[workspace]\ndirs = [\"$F/HOME/\"]\n" "your home directory"
    invalid home_ancestor_upper "[workspace]\ndirs = [\"$upper\"]\n" "an ancestor of your home directory"
    mkdir -p "$F/home/Library"
    invalid home_library_lower "[workspace]\ndirs = [\"$F/home/library\"]\n" "Library"
    rm -rf "$F/home/Library"
    # A case variant of a workspace is scanned under its canonical name.
    config upper_ws "[workspace]\ndirs = [\"$F/WITH SPACE\", \"$F/with space/\"]\n"
    out=$(run "CLEAN_CONFIG=$F/upper_ws.toml" -- --projects-only --check 2>&1)
    check "case variant of a workspace is scanned under its canonical path" \
        '[[ "$out" == *"$F/with space/spaced/old.pyc"* && "$out" != *"WITH SPACE"* && "$out" == *"(1 workspaces)"* ]]'
    config keep_case "[workspace]\nkeep_projects = [\"EXAMPLE\"]\n"
    out=$(run "$WS" "CLEAN_CONFIG=$F/keep_case.toml" -- --projects-only --check 2>&1)
    check "workspace.keep_projects matches project names without regard to case" \
        '[[ "$out" == *"$F/projects/example"*"workspace.keep_projects"* ]]'
else
    echo "skip  case-variant checks: $F is on a case-sensitive filesystem"
fi
if [ -d /USR ] && [ /USR -ef /usr ]; then
    invalid usr_upper "[workspace]\ndirs = [\"/USR\"]\n" "/usr"
    invalid volumes_lower "[workspace]\ndirs = [\"/volumes\"]\n" "/Volumes"
else
    echo "skip  system case-variant checks: the root filesystem is case-sensitive"
fi
if [ -d /System/Volumes/Data ] && [ "/System/Volumes/Data$F" -ef "$F" ]; then
    invalid data_volume "[workspace]\ndirs = [\"/System/Volumes/Data\"]\n" "/System/Volumes/Data"
    invalid data_volume_home "[workspace]\ndirs = [\"/System/Volumes/Data$F/home\"]\n" "your home directory"
else
    echo "skip  data-volume checks: no firmlinked data volume"
fi

# A workspace dir that passed validation is checked again before its children
# are listed. The python3 shim swaps it for a symlink to the (fixture) home
# directory as soon as the loader has returned.
mkdir -p "$F/swap/ws/proj" "$F/swap/home/Library/app" "$F/swap/home/.config/clean" "$F/swap/bin"
for p in "$F/swap/ws/proj" "$F/swap/home/Library/app"; do
    : > "$p/old.pyc"; touch -t 200001010000 "$p/old.pyc"
done
ln -s "$F/swap/ws" "$F/swap/wslink"
printf '[workspace]\ndirs = ["%s"]\n' "$F/swap/wslink" > "$F/swap/home/.config/clean/config.toml"
cat > "$F/swap/bin/python3" <<'SHIM'
#!/bin/sh
/usr/bin/python3 "$@"
status=$?
case "$*" in
    *"/config.py load"*)
        [ -z "${SWAP_DIR:-}" ] || { mv "$SWAP_DIR" "$SWAP_DIR.real" && ln -s "$HOME" "$SWAP_DIR"; } ;;
esac
exit "$status"
SHIM
chmod +x "$F/swap/bin/python3"
SWAP=("HOME=$F/swap/home" "PATH=$F/swap/bin:$F/bin:/usr/bin:/bin")
out=$(run "${SWAP[@]}" -- --projects-only --check 2>&1); status=$?
check "unchanged workspace dir (named through a symlink) is scanned" \
    '[ "$status" = 0 ] && [[ "$out" == *"$F/swap/ws/proj/old.pyc"* && "$out" == *"(1 workspaces)"* ]]'
for mode in --check ""; do
    out=$(run "${SWAP[@]}" "SWAP_DIR=$F/swap/ws" -- --projects-only $mode 2>&1); status=$?
    check "workspace dir swapped for a symlink after validation is refused (${mode:-clean})" \
        '[ "$status" = 2 ] && [ -L "$F/swap/ws" ] && [[ "$out" == *"clean: workspace.dirs entry '"'"'$F/swap/ws'"'"' changed after it was validated"* ]] \
            && [[ "$out" != *"Would remove"* && "$out" != *"Removing"* && "$out" != *"$F/swap/home/Library"* ]] \
            && [ -f "$F/swap/home/Library/app/old.pyc" ] && [ -f "$F/swap/ws.real/proj/old.pyc" ]'
    rm "$F/swap/ws"
    mv "$F/swap/ws.real" "$F/swap/ws"
done

out=$(run "$WS" "CLEAN_CONFIG=$F/missing.toml" -- --projects-only --check 2>&1); status=$?
check "missing CLEAN_CONFIG file is an error" \
    '[ "$status" = 2 ] && [[ "$out" == *"clean: $F/missing.toml: config file does not exist"* ]]'
out=$(run "$WS" -- --projects-only --check --config "$F/missing.toml" 2>&1); status=$?
check "missing --config file is an error" \
    '[ "$status" = 2 ] && [[ "$out" == *"clean: $F/missing.toml: config file does not exist"* ]]'
out=$(run "$WS" "XDG_CONFIG_HOME=$F/xdg" -- --projects-only --check 2>&1); status=$?
check "missing default config file is not an error" '[ "$status" = 0 ]'
mkdir -p "$F/xdg/clean"
printf '[thresholds]\nvenv_day = 3\n' > "$F/xdg/clean/config.toml"
out=$(run "$WS" "XDG_CONFIG_HOME=$F/xdg" -- --projects-only --check 2>&1); status=$?
check "invalid default config file (XDG_CONFIG_HOME) is an error" \
    '[ "$status" = 2 ] && [[ "$out" == *"$F/xdg/clean/config.toml: unknown key"* ]]'
check "fixture untouched after the invalid configs" 'diff -r "$F/before" "$F/projects"'

# 10. --show-config needs no project, gh or cleanup, and validates the file.
mkdir "$F/bare"
out=$(env -i HOME="$F/bare" PATH=/usr/bin:/bin /bin/bash "$script" --show-config 2>&1); status=$?
check "--show-config without config or projects exits 0" \
    '[ "$status" = 0 ] && [[ "$out" == *"config file = none  (default)"* ]] && [[ "$out" == *"thresholds.venv_days = 7  (default)"* ]]'
out=$(run -- --show-config --config "$F/pycache.toml" 2>&1); status=$?
check "--show-config reports file and flag sources" \
    '[ "$status" = 0 ] && [[ "$out" == *"thresholds.pycache_days = 1  (file)"* ]] && [[ "$out" == *"$F/pycache.toml  (flag)"* ]]'
out=$(run "CLEAN_CONFIG=$F/unknown_key.toml" -- --show-config 2>&1); status=$?
check "--show-config exits 2 on an invalid file" '[ "$status" = 2 ] && [[ "$out" == *"unknown key"* ]]'
out=$(run -- --show-config --check 2>&1); status=$?
check "--show-config rejects cleanup options" '[ "$status" = 2 ]'
out=$(run -- schedule status --config "$F/pycache.toml" 2>&1); status=$?
check "clean schedule rejects --config" '[ "$status" != 0 ]'
check "--help documents the config file" \
    '/bin/bash "$script" --help | grep -q "clean/config.toml"'

# 11. An auto-detected workspace (no config, flag or variable) is held to the
# same deny set: ~/GitHub as a symlink to the home directory is refused, not
# skipped in favour of the next candidate, and nothing is listed or removed.
mkdir -p "$F/ahome/Library/app" "$F/ahome/Projects/fallback"
for p in "$F/ahome/Library/app" "$F/ahome/Projects/fallback"; do
    : > "$p/old.pyc"; touch -t 200001010000 "$p/old.pyc"
done
ln -s "$F/ahome" "$F/ahome/GitHub"
for mode in --check ""; do
    rm -rf "$F/tmp"; mkdir -p "$F/tmp"
    out=$(run "HOME=$F/ahome" -- --projects-only $mode 2>&1); status=$?
    check "auto-detected ~/GitHub linked to the home directory is refused (${mode:-clean})" \
        '[ "$status" = 2 ] && [[ "$out" == *"clean: auto-detected workspace '"'"'$F/ahome/GitHub'"'"' is your home directory"* ]] \
            && [[ "$out" != *"Would remove"* && "$out" != *"Removing"* && "$out" != *"old.pyc"* ]] \
            && [ -z "$(ls -A "$F/tmp")" ] && [ -f "$F/ahome/Library/app/old.pyc" ] \
            && [ -f "$F/ahome/Projects/fallback/old.pyc" ]'
done
rm "$F/ahome/GitHub"
out=$(run "HOME=$F/ahome" -- --projects-only --check 2>&1); status=$?
check "a safe auto-detected workspace is scanned under its canonical path" \
    '[ "$status" = 0 ] && [[ "$out" == *"[stray .pyc] $F/ahome/Projects/fallback/old.pyc"* ]] \
        && [[ "$out" != *"Library"* ]]'

# 12. CLEAN_PROJECT_DIR and an auto-detected workspace are re-checked before
# listing too, like a workspace.dirs entry (the python3 shim above swaps the
# directory for a symlink to the fixture home once the loader has returned).
mkdir -p "$F/swap/auto/GitHub/proj"
: > "$F/swap/auto/GitHub/proj/old.pyc"; touch -t 200001010000 "$F/swap/auto/GitHub/proj/old.pyc"
swapped() {  # swapped NAME HOME DIR MESSAGE [VAR=value ...]
    local name=$1 home=$2 dir=$3 want=$4 mode
    shift 4
    for mode in --check ""; do
        out=$(run "HOME=$home" "PATH=$F/swap/bin:$F/bin:/usr/bin:/bin" "SWAP_DIR=$dir" "$@" -- --projects-only $mode 2>&1)
        status=$?
        check "$name swapped for a symlink after validation is refused (${mode:-clean})" \
            '[ "$status" = 2 ] && [ -L "$dir" ] && [[ "$out" == *"clean: $want '"'"'$dir'"'"' changed after it was validated"* ]] \
                && [[ "$out" != *"Would remove"* && "$out" != *"Removing"* && "$out" != *"Library"* ]] \
                && [ -f "$home/Library/app/old.pyc" ] && [ -f "$dir.real/proj/old.pyc" ]'
        rm "$dir"
        mv "$dir.real" "$dir"
    done
}
swapped "CLEAN_PROJECT_DIR" "$F/swap/home" "$F/swap/ws" "CLEAN_PROJECT_DIR" \
    "CLEAN_PROJECT_DIR=$F/swap/ws"
mkdir -p "$F/swap/auto/Library/app"
: > "$F/swap/auto/Library/app/old.pyc"; touch -t 200001010000 "$F/swap/auto/Library/app/old.pyc"
swapped "auto-detected workspace" "$F/swap/auto" "$F/swap/auto/GitHub" "auto-detected workspace"

# 13. [scratch] and thresholds.sccache_min_mib reach the cache and scratch
# sweep as the variables it reads. A python3 shim records the environment
# system_sweep.py would get and skips it and the report; a git shim keeps the
# temporary-clone pass out of the real /private/tmp.
mkdir -p "$F/sweep/bin" "$F/sweep/home/scratch"
cat > "$F/sweep/bin/python3" <<EOF
#!/bin/sh
case "\$*" in
    *system_sweep.py*) env | LC_ALL=C grep -E '^CLEAN_(SCRATCH_ROOTS|SCRATCH_PATTERN|TMP_AGE_DAYS|SESSION_AGE_DAYS|SCRATCH_AGE_DAYS|NPX_AGE_DAYS|SCCACHE_MIN_MIB)=' | LC_ALL=C sort > "$F/sweep/env"; exit 0 ;;
    *system_report.py*) exit 0 ;;
esac
exec /usr/bin/python3 "\$@"
EOF
printf '#!/bin/sh\ncase "$*" in *"/private/tmp/"*) exit 1;; esac\nexec /usr/bin/git "$@"\n' > "$F/sweep/bin/git"
chmod +x "$F/sweep/bin/python3" "$F/sweep/bin/git"
sweep_env() {  # sweep_env [VAR=value ...]: the sweep's CLEAN_* variables
    rm -f "$F/sweep/env"
    out=$(run "HOME=$F/sweep/home" "PATH=$F/sweep/bin:/usr/bin:/bin" "$@" -- --system-only --check 2>&1)
    status=$?
    got=$(cat "$F/sweep/env" 2>/dev/null)
}
config sweep "[scratch]\nroots = [\"~/scratch\", \"$F/with space\"]\npattern = \"review-*.tmp\"\ntmp_days = 11\nsession_days = 12\nscratch_days = 13\nnpx_days = 14\n[thresholds]\nsccache_min_mib = 15\n"
sweep_env
check "no config: the sweep sees no CLEAN_* settings" '[ "$status" = 0 ] && [ -z "$got" ]'
sweep_env CLEAN_NPX_AGE_DAYS=2 CLEAN_SCRATCH_PATTERN='x*'
check "no config: environment values reach the sweep unchanged" \
    '[ "$got" = "CLEAN_NPX_AGE_DAYS=2"$'"'"'\n'"'"'"CLEAN_SCRATCH_PATTERN=x*" ]'
want="CLEAN_NPX_AGE_DAYS=14
CLEAN_SCCACHE_MIN_MIB=15
CLEAN_SCRATCH_AGE_DAYS=13
CLEAN_SCRATCH_PATTERN=review-*.tmp
CLEAN_SCRATCH_ROOTS=$F/sweep/home/scratch:$F/with space
CLEAN_SESSION_AGE_DAYS=12
CLEAN_TMP_AGE_DAYS=11"
sweep_env "CLEAN_CONFIG=$F/sweep.toml"
check "[scratch] and sccache_min_mib reach the sweep" '[ "$status" = 0 ] && [ "$got" = "$want" ]'
sweep_env "CLEAN_CONFIG=$F/sweep.toml" CLEAN_NPX_AGE_DAYS=2 "CLEAN_SCRATCH_ROOTS=$F/tmp" CLEAN_SCCACHE_MIN_MIB=
check "environment beats [scratch]; an empty variable falls through to the file" \
    '[[ "$got" == *"CLEAN_NPX_AGE_DAYS=2"* && "$got" == *"CLEAN_SCRATCH_ROOTS=$F/tmp"$'"'"'\n'"'"'* \
        && "$got" == *"CLEAN_SCCACHE_MIN_MIB=15"* && "$got" == *"CLEAN_TMP_AGE_DAYS=11"* ]]'
# Bash imports every environment variable as a shell variable, so a stray
# lowercase scratch_roots must not seed the roots the loader accumulates.
mkdir -p "$F/sweep/ws"
sweep_env "CLEAN_PROJECT_DIR=$F/sweep/ws" scratch_roots=/etc
check "no config: an inherited scratch_roots does not reach the sweep" \
    '[ "$status" = 0 ] && [ -z "$got" ]'
config noroots "[scratch]\ntmp_days = 3\n"
sweep_env "CLEAN_CONFIG=$F/noroots.toml" scratch_roots=/etc
check "a file without roots: an inherited scratch_roots does not reach the sweep" \
    '[ "$status" = 0 ] && [ "$got" = "CLEAN_TMP_AGE_DAYS=3" ]'
sweep_env "CLEAN_CONFIG=$F/sweep.toml" scratch_roots=/
check "a file with roots: an inherited scratch_roots is not prepended" \
    '[ "$status" = 0 ] && [ "$got" = "$want" ]'
config badroot "[scratch]\nroots = [\"~\"]\n"
sweep_env "CLEAN_CONFIG=$F/badroot.toml"
check "a refused scratch root aborts before the sweep runs" \
    '[ "$status" = 2 ] && [ ! -e "$F/sweep/env" ] && [[ "$out" == *"clean: $F/badroot.toml: scratch.roots entry '"'"'~'"'"' is your home directory; refusing to sweep it"* ]]'
out=$(run "HOME=$F/sweep/home" "CLEAN_CONFIG=$F/sweep.toml" -- --show-config 2>&1)
check "--show-config reports [scratch] values from the file" \
    '[[ "$out" == *"scratch.npx_days = 14  (file)"* && "$out" == *"thresholds.sccache_min_mib = 15  (file)"* ]]'

# 14. Package-manager and toolchain trees are refused as workspaces, and an
# entry under an unreadable parent is reported as such, not as missing.
mkdir -p "$F/home/.cargo/registry" "$F/home/.local/src/proj" "$F/locked/inner"
invalid tool_tree "[workspace]\ndirs = [\"~/.cargo/registry\"]\n" \
    "is $F/home/.cargo or a folder inside it (a package-manager or toolchain tree); refusing"
invalid tool_local "[workspace]\ndirs = [\"~/.local\"]\n" "is $F/home/.local; refusing"
config tool_ok "[workspace]\ndirs = [\"~/.local/src\"]\n"
out=$(run "CLEAN_CONFIG=$F/tool_ok.toml" -- --projects-only --check 2>&1); status=$?
check "~/.local/src is still a usable workspace" '[ "$status" = 0 ]'
chmod 0 "$F/locked"
if [ -x "$F/locked" ]; then
    ok "unreadable parent (skipped: running as root)"
else
    invalid locked_parent "[workspace]\ndirs = [\"$F/locked/inner\"]\n" \
        "cannot be examined (Permission denied); refusing"
    check "unreadable parent is not reported as missing" '[[ "$out" != *"does not exist"* ]]'
fi
chmod 755 "$F/locked"

# 15. [retention] codex_sessions_days reaches system_sweep.py and the report as
# an argument, never through the environment, and only from the config file.
# A python3 shim records the arguments and skips both helpers.
mkdir -p "$F/ret/bin" "$F/ret/home" "$F/ret/proj"
cat > "$F/ret/bin/python3" <<EOF
#!/bin/sh
case "\$*" in
    *system_sweep.py*) echo "\$*" > "$F/ret/sweep"; env > "$F/ret/env"; exit 0 ;;
    *system_report.py*) echo "\$*" > "$F/ret/report"; exit 0 ;;
esac
exec /usr/bin/python3 "\$@"
EOF
printf '#!/bin/sh\ncase "$*" in *"/private/tmp/"*) exit 1;; esac\nexec /usr/bin/git "$@"\n' > "$F/ret/bin/git"
chmod +x "$F/ret/bin/python3" "$F/ret/bin/git"
ret_run() {  # ret_run [VAR=value ...] -- ARGS
    rm -f "$F/ret/sweep" "$F/ret/report" "$F/ret/env"
    local vars=()
    while [ "$1" != -- ]; do vars+=("$1"); shift; done
    shift
    out=$(run "HOME=$F/ret/home" "PATH=$F/ret/bin:/usr/bin:/bin" ${vars[@]+"${vars[@]}"} -- "$@" 2>&1)
    status=$?
    sweep=$(cat "$F/ret/sweep" 2>/dev/null)
    report=$(cat "$F/ret/report" 2>/dev/null)
}
ret_run -- --system-only --check
check "no config: the sweep gets no retention argument" \
    '[ "$status" = 0 ] && [ -n "$sweep" ] && [[ "$sweep" != *codex-sessions-days* && "$report" != *codex-sessions-days* ]]'
ret_run RETENTION_CODEX_SESSIONS_DAYS=7 -- --system-only --check
check "no config: an inherited RETENTION_CODEX_SESSIONS_DAYS does not reach the sweep" \
    '[ "$status" = 0 ] && [[ "$sweep" != *codex-sessions-days* && "$report" != *codex-sessions-days* ]]'
config ret30 "[retention]\ncodex_sessions_days = 30\n"
config retother "[thresholds]\nlake_days = 3\n"
ret_run "CLEAN_CONFIG=$F/retother.toml" RETENTION_CODEX_SESSIONS_DAYS=7 -- --system-only --check
check "a file without [retention]: an inherited variable does not reach the sweep" \
    '[ "$status" = 0 ] && [[ "$sweep" != *codex-sessions-days* ]]'
ret_run "CLEAN_CONFIG=$F/ret30.toml" -- --system-only --check
check "codex_sessions_days reaches the sweep and the report as an argument" \
    '[ "$status" = 0 ] && [[ "$sweep" == *"--mode check --codex-sessions-days 30"* \
        && "$report" == *"system_report.py --codex-sessions-days 30"* ]] \
        && ! grep -q "=30$" "$F/ret/env"'
ret_run "CLEAN_CONFIG=$F/ret30.toml" -- --project "$F/ret/proj" --check
check "a scoped run skips session history and says so" \
    '[ "$status" = 0 ] && [ -n "$sweep" ] && [[ "$sweep" != *codex-sessions-days* ]] \
        && [[ "$out" == *"session history omitted from scoped runs"* ]]'
for bad_value in 3 '"30"' 30.5 true; do
    config retbad "[retention]\ncodex_sessions_days = $bad_value\n"
    ret_run "CLEAN_CONFIG=$F/retbad.toml" -- --system-only
    check "codex_sessions_days = $bad_value aborts with exit 2 before any cleanup" \
        '[ "$status" = 2 ] && [ -z "$sweep" ] && [[ "$out" == *"retention.codex_sessions_days must be"* ]]'
done
out=$(run "HOME=$F/ret/home" -- --show-config 2>&1)
check "--show-config shows retention off by default" \
    '[[ "$out" == *"retention.codex_sessions_days = off  (default)"* ]]'
out=$(run "HOME=$F/ret/home" "CLEAN_CONFIG=$F/ret30.toml" -- --show-config 2>&1)
check "--show-config shows the file value" \
    '[[ "$out" == *"retention.codex_sessions_days = 30  (file)"* ]]'

# 16. Home scratch directories: scratch.home_globs, scratch.cache_globs and
# thresholds.home_scratch_days come only from the config file. Inherited shell
# variables of the loader's names change nothing, and an invalid pattern stops
# the run before anything is cleaned. Section 15's shims, and an lsof that
# reports no open handles.
mkdir -p "$F/hs/home/agent-old" "$F/hs/home/loom-9-builder" "$F/hs/bin"
cp "$F/ret/bin/python3" "$F/ret/bin/git" "$F/hs/bin/"
printf '#!/bin/sh\nexit 1\n' > "$F/hs/bin/lsof"
chmod +x "$F/hs/bin/lsof"
touch -t 200001010000 "$F/hs/home/agent-old" "$F/hs/home/loom-9-builder"
hs_run() {  # hs_run [VAR=value ...] -- ARGS
    local vars=()
    while [ "$1" != -- ]; do vars+=("$1"); shift; done
    shift
    out=$(run "HOME=$F/hs/home" "PATH=$F/hs/bin:/usr/bin:/bin" ${vars[@]+"${vars[@]}"} -- "$@" 2>&1)
    status=$?
}
hs_run -- --system-only --check
check "no config: the built-in shape is previewed, nothing else" \
    '[ "$status" = 0 ] && [[ "$out" == *"Would remove  [home scratch directory] $F/hs/home/loom-9-builder"* \
        && "$out" != *agent-old* ]]'
hs_run HOME_SCRATCH_GLOBS='agent-*' CACHE_SCRATCH_GLOBS='agent-*' HOME_SCRATCH_DAYS=99999 -- --system-only --check
check "no config: inherited HOME_SCRATCH_* variables change nothing" \
    '[ "$status" = 0 ] && [[ "$out" == *"idle >7 days"* && "$out" == *"Would remove  [home scratch directory] $F/hs/home/loom-9-builder"* \
        && "$out" != *agent-old* ]]'
config hsother "[thresholds]\nlake_days = 3\n"
hs_run "CLEAN_CONFIG=$F/hsother.toml" HOME_SCRATCH_GLOBS='agent-*' HOME_SCRATCH_DAYS=99999 -- --system-only --check
check "a file without the keys: inherited variables change nothing" \
    '[ "$status" = 0 ] && [[ "$out" == *"idle >7 days"* && "$out" != *agent-old* ]]'
config hsglobs "[scratch]\nhome_globs = [\"agent-*\"]\n[thresholds]\nhome_scratch_days = 30\n"
hs_run "CLEAN_CONFIG=$F/hsglobs.toml" -- --system-only --check
check "home_globs and home_scratch_days from the file apply" \
    '[ "$status" = 0 ] && [[ "$out" == *"idle >30 days"* && "$out" == *"Would remove  [home scratch directory] $F/hs/home/agent-old"* ]]'
for bad_value in '"*"' '"ag*"' '"a/b*"' '".cache*"'; do
    config hsbad "[scratch]\nhome_globs = [$bad_value]\n"
    hs_run "CLEAN_CONFIG=$F/hsbad.toml" -- --system-only
    check "home_globs = [$bad_value] aborts with exit 2 before any cleanup" \
        '[ "$status" = 2 ] && [[ "$out" == *"scratch.home_globs entry"* ]] && [ -d "$F/hs/home/loom-9-builder" ]'
done

if [ "$FAILS" -gt 0 ]; then echo "$FAILS failure(s)"; exit 1; fi
echo "all config tests passed"
