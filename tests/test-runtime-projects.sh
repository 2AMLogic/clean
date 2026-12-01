#!/bin/bash
# test-runtime-projects.sh — runtime-project detection: MCP configs, linked
# CLIs, keepBuildArtifacts and CLEAN_KEEP_PROJECTS protect a project's
# artifacts; trusted-project lists and unrelated paths do not.
#
#   /bin/bash tests/test-runtime-projects.sh
#
# Run it with /bin/bash (3.2 on macOS), the shell cleanup.sh actually runs
# under: bash 5 accepts syntax 3.2 rejects.
#
# Hermetic: a throwaway HOME and project dir; only the detection functions are
# loaded from cleanup.sh, so nothing on this machine is scanned or removed.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"
FAILS=0
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

eval "$(sed -n '/^RUNTIME_PROJECTS=""/,/^# Remove or report removal/p' "$HERE/cleanup.sh")"

HOME="$TMP/home"
PROJECT_DIR="$TMP/GitHub"
mkdir -p "$HOME/.codex" "$HOME/.local/bin" "$PROJECT_DIR"
for p in squad loomish codexsrv desktopsrv linkedcli keeper envkeep plain trusted relsrv \
         casecli firmcli danglecli casemcp firmmcp casecodex relcli hopcli midcli; do
    mkdir -p "$PROJECT_DIR/$p/node_modules" "$PROJECT_DIR/$p/dist"
done
R="$(cd "$PROJECT_DIR" && pwd -P)"
PROJECT_DIR="$R"
# Spellings of the same directories in another case and through the data
# volume; MCP configs below name projects through them. On a filesystem that
# lacks the feature the paths simply do not exist and the tests are skipped.
UPPER_R="$(dirname "$R")/$(basename "$R" | tr '[:lower:]' '[:upper:]')"
case_mcp=false
if [ "$UPPER_R" != "$R" ] && [ "$UPPER_R/casemcp" -ef "$R/casemcp" ]; then case_mcp=true; fi
firm_mcp=false
if [ "/System/Volumes/Data$R/firmmcp" -ef "$R/firmmcp" ]; then firm_mcp=true; fi
# Not a selected project: a path to it in another case must protect nothing.
mkdir -p "$TMP/unselected/srv/dist"
UNSEL_UPPER="$TMP/UNSELECTED/srv/dist/index.js"

# ~/.claude.json: a user server (absolute path) and a per-project server; the
# "projects" keys themselves must NOT count.
cat > "$HOME/.claude.json" <<JSON
{"mcpServers": {"loom": {"command": "node", "args": ["$R/loomish/dist/index.js"]},
                "casemcp": {"command": "node", "args": ["$UPPER_R/casemcp/dist/index.js"]},
                "firmmcp": {"command": "node", "args": ["/System/Volumes/Data$R/firmmcp/dist/index.js"]},
                "unsel": {"command": "node", "args": ["$UNSEL_UPPER"]}},
 "projects": {"$R/trusted": {"allowedTools": []},
              "$UPPER_R/trusted": {"allowedTools": []},
              "$R/plain": {"mcpServers": {"x": {"command": "node", "args": ["../relsrv/dist/index.js"]}}}}}
JSON
# A project .mcp.json with the runtime in an env var, relative to the project.
mkdir -p "$PROJECT_DIR/loomui"
cat > "$PROJECT_DIR/loomui/.mcp.json" <<'JSON'
{"mcpServers": {"squad": {"command": "node", "args": [".claude/hooks/squad-mcp.mjs"],
                          "env": {"SQUAD_RUNTIME": "../squad/dist/index.js"}}}}
JSON
# Codex: an mcp_servers table plus a trusted-projects table that must not count.
cat > "$HOME/.codex/config.toml" <<TOML
[projects."$R/trusted"]
trust_level = "trusted"

[projects."$UPPER_R/trusted"]
trust_level = "trusted"

[mcp_servers.codexsrv]
command = "node"
args = ["$R/codexsrv/dist/index.js"]

[mcp_servers.casecodex]
command = "node"
args = ["$UPPER_R/casecodex/dist/index.js"]
TOML
mkdir -p "$HOME/Library/Application Support/Claude"
cat > "$HOME/Library/Application Support/Claude/claude_desktop_config.json" <<JSON
{"mcpServers": {"d": {"command": "$R/desktopsrv/dist/server"}}}
JSON
ln -s "$PROJECT_DIR/linkedcli/dist/cli.js" "$HOME/.local/bin/linkedcli"
# Links whose target spells the project directory differently: another case,
# and the /System/Volumes/Data spelling of the same volume. Neither can be
# built on a filesystem that lacks the feature, so each is skipped there.
: > "$PROJECT_DIR/casecli/dist/cli.js"
: > "$PROJECT_DIR/firmcli/dist/cli.js"
CASE_VARIANT="$(dirname "$R")/$(basename "$R" | tr '[:lower:]' '[:upper:]')/CASECLI"
case_link=false
if [ "$CASE_VARIANT" != "$R/casecli" ] && [ "$CASE_VARIANT" -ef "$R/casecli" ]; then
    case_link=true
    ln -s "$CASE_VARIANT/dist/cli.js" "$HOME/.local/bin/casecli"
fi
firm_link=false
if [ "/System/Volumes/Data$R/firmcli" -ef "$R/firmcli" ]; then
    firm_link=true
    ln -s "/System/Volumes/Data$R/firmcli/dist/cli.js" "$HOME/.local/bin/firmcli"
fi
# Nested projects, and one directory selected twice, each under two spellings.
SPELLED="$(dirname "$R")/$(basename "$R" | tr '[:lower:]' '[:upper:]')"
mkdir -p "$PROJECT_DIR/mono/packages/tool/bin" "$PROJECT_DIR/dup/bin"
: > "$PROJECT_DIR/mono/packages/tool/bin/cli.js"
: > "$PROJECT_DIR/dup/bin/cli.js"
spelled_twice=false
if [ "$SPELLED" != "$R" ] && [ "$SPELLED" -ef "$R" ]; then
    spelled_twice=true
    ln -s "$R/mono/packages/tool/bin/cli.js" "$HOME/.local/bin/monotool"
    ln -s "$R/DUP/bin/cli.js" "$HOME/.local/bin/dupcli"
fi
# A link whose target file is gone still names its project.
ln -s "$PROJECT_DIR/danglecli/dist/missing.js" "$HOME/.local/bin/danglecli"
# A relative target (resolved against the link's directory), and a chain of
# two links whose last hop is relative.
: > "$PROJECT_DIR/relcli/dist/cli.js"
: > "$PROJECT_DIR/hopcli/dist/cli.js"
ln -s "../../../GitHub/relcli/dist/cli.js" "$HOME/.local/bin/relcli"
mkdir -p "$TMP/hops"
ln -s "../GitHub/hopcli/dist/cli.js" "$TMP/hops/hopcli"
ln -s "$TMP/hops/hopcli" "$HOME/.local/bin/hopcli"
# A chain whose first hop is a link inside a project (node_modules/.bin) and
# whose last hop leaves it: the CLI still runs through the project.
mkdir -p "$PROJECT_DIR/midcli/node_modules/.bin" "$TMP/outside/pkg"
: > "$TMP/outside/pkg/cli.js"
ln -s "$TMP/outside/pkg/cli.js" "$PROJECT_DIR/midcli/node_modules/.bin/midcli"
ln -s "$PROJECT_DIR/midcli/node_modules/.bin/midcli" "$HOME/.local/bin/midcli"
# More chains through a project's middle hop: a relative middle hop; one hop in
# each of two projects; a cycle; a chain longer than the 40-hop bound whose
# first hop is in a project; a hop reached through a symlinked directory; and a
# middle hop whose final target is gone.
for p in relmid twoa twob loopcli longcli aliascli dangmid; do
    mkdir -p "$PROJECT_DIR/$p/bin"
done
ln -s "../../../outside/pkg/cli.js" "$PROJECT_DIR/relmid/bin/relmid"
ln -s "$PROJECT_DIR/relmid/bin/relmid" "$HOME/.local/bin/relmid"
ln -s "$TMP/outside/pkg/cli.js" "$PROJECT_DIR/twob/bin/twocli"
ln -s "$PROJECT_DIR/twob/bin/twocli" "$PROJECT_DIR/twoa/bin/twocli"
ln -s "$PROJECT_DIR/twoa/bin/twocli" "$HOME/.local/bin/twocli"
ln -s "b" "$PROJECT_DIR/loopcli/bin/a"
ln -s "a" "$PROJECT_DIR/loopcli/bin/b"
ln -s "$PROJECT_DIR/loopcli/bin/a" "$HOME/.local/bin/loopcli"
mkdir -p "$TMP/chain"
ln -s "$TMP/outside/pkg/cli.js" "$TMP/chain/l45"
i=44
while [ "$i" -ge 1 ]; do ln -s "l$((i + 1))" "$TMP/chain/l$i"; i=$((i - 1)); done
ln -s "$TMP/chain/l1" "$PROJECT_DIR/longcli/bin/longcli"
ln -s "$PROJECT_DIR/longcli/bin/longcli" "$HOME/.local/bin/longcli"
ln -s "$PROJECT_DIR/aliascli" "$TMP/alias"
ln -s "$TMP/outside/pkg/cli.js" "$PROJECT_DIR/aliascli/bin/aliascli"
ln -s "$TMP/alias/bin/aliascli" "$HOME/.local/bin/aliascli"
ln -s "$TMP/outside/missing.js" "$PROJECT_DIR/dangmid/bin/dangmid"
ln -s "$PROJECT_DIR/dangmid/bin/dangmid" "$HOME/.local/bin/dangmid"
mkdir -p "$PROJECT_DIR/keeper/.loom-local"
echo '{"clean": {"keepBuildArtifacts": true}}' > "$PROJECT_DIR/keeper/.loom-local/fleet-repo.json"
CLEAN_KEEP_PROJECTS="envkeep"

expect() {
    if [ "$2" = "$3" ]; then echo "ok    $1"; else echo "FAIL  $1 (got '$2', want '$3')"; FAILS=$((FAILS+1)); fi
}
why() { runtime_project_reason "$PROJECT_DIR/$1" || echo "-"; }

PROJECTS=("$PROJECT_DIR"/*)
discover_runtime_projects
expect "user MCP server in ~/.claude.json"          "$(why loomish)"    mcp
expect "env var path in a project .mcp.json"        "$(why squad)"      mcp
expect "per-project server resolves vs its project" "$(why relsrv)"     mcp
expect "Codex mcp_servers table"                    "$(why codexsrv)"   mcp
expect "Claude Desktop config"                      "$(why desktopsrv)" mcp
expect "CLI linked into ~/.local/bin"               "$(why linkedcli)"  linked
expect "dangling link into a project"               "$(why danglecli)"  linked
expect "project holding a middle hop of a link chain" "$(why midcli)"   linked
expect "middle hop with a relative target"          "$(why relmid)"     linked
expect "hops in two projects: first"                "$(why twoa)"       linked
expect "hops in two projects: second"               "$(why twob)"       linked
expect "link cycle inside a project"                "$(why loopcli)"    linked
expect "chain past the hop bound: first hop"        "$(why longcli)"    linked
expect "hop reached through a symlinked directory"  "$(why aliascli)"   linked
expect "middle hop with a dangling final target"    "$(why dangmid)"    linked
if [ "$case_link" = true ]; then
    expect "link target spelled in another case"    "$(why casecli)"    linked
else
    echo "skip  link target spelled in another case: case-sensitive filesystem"
fi
if [ "$firm_link" = true ]; then
    expect "link target spelled via the data volume" "$(why firmcli)"   linked
else
    echo "skip  link target spelled via the data volume: no firmlinked data volume"
fi
expect "relative link target"                       "$(why relcli)"     linked
expect "chain of links into a project"              "$(why hopcli)"     linked
if [ "$case_mcp" = true ]; then
    expect "MCP path spelled in another case"       "$(why casemcp)"    mcp
    expect "Codex MCP path spelled in another case" "$(why casecodex)"  mcp
else
    echo "skip  MCP paths spelled in another case: case-sensitive filesystem"
fi
if [ "$firm_mcp" = true ]; then
    expect "MCP path spelled via the data volume"   "$(why firmmcp)"    mcp
else
    echo "skip  MCP path spelled via the data volume: no firmlinked data volume"
fi
expect "unselected project in another case: none"   "$(runtime_project_reason "$TMP/unselected/srv" || echo -)" -
expect "Loom keepBuildArtifacts"                    "$(why keeper)"     keepBuildArtifacts
expect "CLEAN_KEEP_PROJECTS"                        "$(why envkeep)"    CLEAN_KEEP_PROJECTS
expect "a trusted/opened project is not a runtime"  "$(why trusted)"    -
expect "a project hosting a config is not one"      "$(why plain)"      -
expect "nested artifact maps to its project"        "$(runtime_project_reason "$PROJECT_DIR/codexsrv/sub/target" || echo -)" mcp

# Without python3 the JSON configs fall back to a string scan, except
# ~/.claude.json (it names every project ever opened).
RUNTIME_PROJECTS=""
python3() { return 127; }
discover_runtime_projects
expect "no python3: .mcp.json still scanned"        "$(why squad)"      mcp
expect "no python3: ~/.claude.json skipped"         "$(why loomish)"    -
expect "no python3: Codex still scanned"            "$(why codexsrv)"   mcp
expect "no python3: CLI linked into ~/.local/bin"   "$(why linkedcli)"  linked
expect "no python3: dangling link"                  "$(why danglecli)"  linked
expect "no python3: relative link target"           "$(why relcli)"     linked
expect "no python3: chain of links"                 "$(why hopcli)"     linked
expect "no python3: project holding a middle hop"   "$(why midcli)"     linked
expect "no python3: relative middle hop"            "$(why relmid)"     linked
expect "no python3: hops in two projects: first"    "$(why twoa)"       linked
expect "no python3: hops in two projects: second"   "$(why twob)"       linked
expect "no python3: link cycle inside a project"    "$(why loopcli)"    linked
expect "no python3: chain past the hop bound"       "$(why longcli)"    linked
expect "no python3: hop via a symlinked directory"  "$(why aliascli)"   linked
expect "no python3: middle hop, dangling target"    "$(why dangmid)"    linked
if [ "$case_link" = true ]; then
    expect "no python3: link target in another case" "$(why casecli)"   linked
else
    echo "skip  no python3: link target in another case: case-sensitive filesystem"
fi
if [ "$firm_link" = true ]; then
    expect "no python3: link via the data volume"   "$(why firmcli)"    linked
else
    echo "skip  no python3: link via the data volume: no firmlinked data volume"
fi
if [ "$case_mcp" = true ]; then
    expect "no python3: Codex path in another case" "$(why casecodex)"  mcp
else
    echo "skip  no python3: Codex path in another case: case-sensitive filesystem"
fi
expect "no python3: trusted project not a runtime"  "$(why trusted)"    -
unset -f python3

# Every selected project that contains a link target is protected, under each
# spelling it was selected by: the artifact passes visit each spelling.
if [ "$spelled_twice" = true ]; then
    RUNTIME_PROJECTS=""
    PROJECTS=("$R/mono" "$SPELLED/mono/packages/tool" "$R/dup" "$SPELLED/dup")
    discover_runtime_projects
    reason() { runtime_project_reason "$1" || echo "-"; }
    expect "nested projects, two spellings: outer"  "$(reason "$R/mono")" linked
    expect "nested projects, two spellings: inner"  "$(reason "$SPELLED/mono/packages/tool")" linked
    expect "one directory, two spellings: first"    "$(reason "$R/dup")" linked
    expect "one directory, two spellings: second"   "$(reason "$SPELLED/dup")" linked
else
    echo "skip  projects selected under two spellings: case-sensitive filesystem"
fi

# Under set -e, as in cleanup.sh, detection must never abort the run.
survives() { (set -e; "$@"; discover_runtime_projects; echo survived) 2>/dev/null | tail -1; }
failing_npm() { npm() { return 1; }; }
missing_dir() { PROJECT_DIR="$TMP/no-such-dir"; }
expect "set -e: failing 'npm root -g' does not abort" "$(survives failing_npm)" survived
expect "set -e: missing project dir does not abort"  "$(survives missing_dir)" survived
expect "set -e: no python3 does not abort" "$(survives eval 'python3() { return 127; }')" survived

echo
echo "$FAILS failure(s)"
[ "$FAILS" -eq 0 ]
