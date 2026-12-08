# clean

Aggressive but safe disk cleanup for macOS developer machines. Designed for developers who work with lots of git worktrees.

Cleans system caches, Docker resources, per-project build artifacts, and stale worktrees/branches for closed GitHub issues — with multiple safety nets to prevent data loss.

## What it cleans

**System-level:**
- Homebrew, npm, pnpm, pip, bun, uv caches
- HuggingFace cache (info only — interactive cleanup recommended)
- Docker (containers >24h, dangling images, unused volumes, build cache)
- VS Code extension caches
- System logs >30 days old
- Stale `/tmp` clones from dev tools (PR reviews, issue work) — only when idle,
  with no open handles and no uncommitted/unpushed work; full clones and
  linked worktrees there also pass the ignored-file check below (safety net 9),
  and a locked worktree is kept unless its lock names a process that is gone
- Agent scratch directories directly in `~` and `~/.cache`
  (`~/loom-<issue>-<role>[.XXXXXX]`, `~/.cache/loom-<issue>-worktrees.XXXXXX`)
  that are idle, unused and hold nothing but clean, pushed git trees — see
  [Home scratch directories](#home-scratch-directories)

**Per-project (auto-detected):**
- `node_modules`, `.next` — only when the project itself has been idle >7 days
- Python caches (`__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`) >14 days
- Python virtualenvs (`venv`, `.venv`) >7 days
- Rust `target/` directories >7 days
- Java/Kotlin `build/`, `.gradle/`
- Git maintenance (`gc --auto`; drops worktree records whose directories are
  provably gone, never those on an unmounted volume)

**Worktree cleanup (closed-issue checks need [gh CLI](https://cli.github.com)):**
- In worktrees that are *kept* (open issue, unpushed work) under
  `.loom/worktrees` / `.claude/worktrees`, idle build output is removed and
  the source left alone — see
  [Build output in kept worktrees](#build-output-in-kept-worktrees)
- Every linked worktree `git worktree list` reports for a workspace repo is
  evaluated once, wherever it lives: under `.loom/worktrees` / `.claude/worktrees`
  (managed), in the workspace beside the repo, on another volume, or nested in a
  `mktemp`-style directory (external)
- Removes worktrees for closed GitHub issues (`issue-N`)
- Removes other stale worktrees once idle >14 days with no WIP; external ones
  also need every git-ignored path to be a regenerable artifact (see below)
- Removes the parent directories an external removal left empty
- Deletes local feature branches for closed issues (`feature/issue-*`)
- Kills stale Loom tmux sessions (`loom-*`)

## Safety nets

1. **Age thresholds** — never deletes trees with recent activity. Recursive for
   git trees: an edit *anywhere* in the tree counts, not just the root dir's mtime. For
   `node_modules`/`.next` the age test is applied to the **project**, not to the
   artifact: a `node_modules` installed months ago and built against hourly is
   in use, and its own mtime cannot tell you that
2. **Open-handle check** (`lsof`) — skips directories with active processes
3. **Active worktree check** — never touches files inside live git worktrees
   (symlink-safe, so `/tmp` vs `/private/tmp` aliasing can't defeat it)
4. **WIP check** — never deletes uncommitted/untracked files or commits that no
   remote ref contains, including on branches with no upstream configured. It
   also keeps what `git status` never shows: a nested repository anywhere in
   the tree (even inside an ignored `node_modules`), files flagged
   `skip-worktree` or `assume-unchanged` (so sparse checkouts are always
   kept), an in-progress rebase, `am`, merge, cherry-pick, revert or bisect,
   and per-worktree refs (`refs/worktree/*`, `refs/bisect/*`)
5. **GitHub issue check** — only cleans issue worktrees/branches for CLOSED issues
6. **Tool-native commands** — uses `cargo clean`, `uv cache prune`, etc. over `rm -rf`;
   registered worktrees are removed via `git worktree remove` (no `--force`, no
   `rm -rf` fallback), so git can veto if state changed since the safety checks
7. **Pattern matching** — only known cache/temp patterns, never source code
8. **Runtime projects** — a project that another program runs in place keeps
   its `node_modules`, `target/`, venvs and `build/` whatever their age. That
   covers MCP servers named in `~/.claude.json` (user and per-project),
   every project's `.mcp.json`, Claude Desktop, Cursor and Codex
   `[mcp_servers.*]`; CLIs symlinked into `~/.local/bin`, `~/bin`,
   Homebrew's `bin` or the global `node_modules` (`npm link`); and workspaces
   that set Loom's `clean.keepBuildArtifacts`. Neither the age test nor `lsof`
   can see this dependency: a running MCP server holds no open handle on
   modules it has already loaded. Add others with `CLEAN_KEEP_PROJECTS`
9. **Ignored files outside the managed roots** — `git worktree remove` deletes
   git-ignored files, which the WIP check cannot see. A worktree outside
   `.loom/worktrees` and `.claude/worktrees` may be one a person made, whose
   ignored `.env` or data file is the only copy, so it is kept unless every
   path that `git status --ignored=matching` reports as ignored is a
   directory that an ignore pattern matched *itself* (from any `.gitignore`,
   `.git/info/exclude` or `core.excludesFile`), is a real directory and not a
   symlink, and is named exactly `node_modules`, `target`, `.venv`, `venv`,
   `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.next`,
   `.lake`, `.gradle` or `.benchmarks`, and does not sit inside another
   ignored directory (inside an ignored `config/` that holds a committed file,
   git reports a hand-made `config/venv/` as its own record although no
   pattern names it). The marker file Loom writes into its own worktrees
   (`.loom-managed` at the worktree root, starting with Loom's header line)
   is also let through. So are the entries of a `.mypy_cache`, `.ruff_cache`
   or `.pytest_cache` that ignores itself, as these tools make it: no pattern
   names the directory, so git reports each entry in it (`.gitignore`,
   `CACHEDIR.TAG`, a version directory). Such a cache counts only when it is
   a real directory holding no committed file and not inside an ignored
   directory, its own `.gitignore` holds nothing but `*`, blank lines and
   comments (a negation such as `!keep.txt` keeps the worktree), and its
   `CACHEDIR.TAG` starts with the
   [cache directory tag](https://bford.info/cachedir/) signature.
   Any other ignored path keeps the worktree, and the
   `Kept` line names the first one: an ignored file, including one inside a
   `venv/` (`venv/.env` under `.env`, or under a whitelist-style `*` / `!*/`
   `.gitignore`), and a directory with any other name. Two cases keep more
   than strictly needed: any other directory ignored only from inside itself
   (a `.venv` whose only rule is its own `.gitignore` containing `*`), and a
   `__pycache__/` matched only by a `*.pyc` pattern. By design, a hand-made
   file inside a directory that a pattern does match (a root `node_modules/`
   or `/target`, or a broad `*` that also matches `venv` itself) goes with the
   worktree, which is why `build` and `dist` are not on the list. `.wrangler`
   is not either, because it can hold local D1/KV data, and ignored files
   such as `.coverage` or `bundle-stats.json` keep the worktree like any
   other ignored file. A full clone or linked worktree directly under
   `/private/tmp` gets the same check
10. **Unmounted volumes** — git calls a worktree "prunable" when its directory
    is missing, and cannot tell a deleted directory from a disconnected disk.
    A repo's records are pruned only when every missing path is proven gone:
    its deepest existing parent is a real directory reached without symlinks,
    a path under `/Volumes/<name>` (or `/mnt`, `/media`) has that volume mounted,
    and its last commit is on a branch, remote or tag. Otherwise every record
    is kept and the reason is reported. `--check` lists the records a run
    would prune
11. **Empty parents** — after removing an external worktree, only parents its
    removal emptied are removed, with `rmdir` (never `rm -r`), at most five
    levels, stopping at `$HOME` and its direct children, volume and temp roots,
    and any directory holding a workspace project or another registered worktree

## Install

```bash
git clone https://github.com/rjwalters/clean.git ~/GitHub/clean
cd ~/GitHub/clean
./install.sh
```

The installer symlinks `clean` into `/usr/local/bin` (or `~/.local/bin` if that's not writable). Re-run `./install.sh` anytime to repair or move the install — it's idempotent.

To update, just `git pull` in the repo. The symlink keeps pointing at the live script, so no reinstall is needed.

To uninstall: `./install.sh --uninstall`.

## Usage

```bash
clean              # Run cleanup
clean --check      # Preview what would be cleaned (dry run); short form -c (-a for --aggressive)
clean --aggressive # Also run 'docker system prune -af --volumes'
clean --system-only # Skip per-project cleanup
clean --help       # Show detailed help
```

Runs start with the installed version and cleanup mode. Interactive terminals use color for sections and outcomes. Set `NO_COLOR=1` for plain text. Redirected output and the `--json` summary are plain by default.

### Run logs

Each cleanup run saves its full stdout and stderr in a private file under
`~/.clean/logs/`. This includes previews, failed runs, and scheduled runs.
You can read a log while the run is in progress. Once a run finishes, `clean`
keeps the five newest completed logs, ordered by their UTC start times.

List the logs from newest to oldest with `ls -1r ~/.clean/logs/run-*.log`.

## Project directory

The script auto-detects your project directory by checking (in order):

1. `CLEAN_PROJECT_DIR` environment variable
2. `workspace.dirs` in the [config file](#config-file) (every listed directory)
3. `~/GitHub`
4. `~/Projects`
5. `~/repos`
6. `~/src`

Auto-detection uses only the first of the last four that exists. Override with:
```bash
CLEAN_PROJECT_DIR=~/code clean
```

`CLEAN_PROJECT_DIR` and the auto-detected directory must pass the same checks
as a `workspace.dirs` entry (see [Validation](#config-file)): neither can be
`/`, your home directory or one of its ancestors, `~/Library`, `~/Documents`
and similar folders, a system directory or a volume root, under any spelling.
Otherwise the run stops with exit status 2 before anything is cleaned; a
refused `~/GitHub` is not skipped in favour of `~/Projects`. This applies
whether or not a config file exists. Each is checked again just before its
projects are listed, so one replaced by a symlink in between also stops the
run.

## Scheduled fleet runs

Select exact workspaces with repeatable `--project DIR` flags or a colon-separated
`CLEAN_PROJECTS` list. Both forms can be combined. A directory named this way
is one project, so it may be anywhere except `/`, your home directory or one of
its ancestors, and `~/Library`, `~/Documents`, `~/Desktop`, `~/Downloads`,
`~/Pictures`, `~/Movies`, `~/Music`, `~/.ssh` and `~/.gnupg` themselves. These
are compared as directories, not as text, so a symlink or a different case is
caught too, and the run stops with exit status 2 before anything is cleaned.
Select a single phase with
`--projects-only`, `--worktrees-only` or `--system-only`. The default runs all
three phases. The system phase operates on host caches. Global tmux sessions
are skipped in scoped or unattended runs. When GitHub authentication or the
network is unavailable, worktree cleanup keeps `issue-N` worktrees and
`feature/issue-*` branches ("issue state unknown") and still removes other
stale worktrees.

```sh
clean --projects-only --project /work/app --project '/work/tool kit' --check --json
CLEAN_PROJECTS=/work/app:/work/tool CLEAN_TARGET_AGE_DAYS=14 clean --projects-only --json
```

With `--json`, progress goes to stderr and stdout contains one JSON object
with `exit_code`, `check`, `bytes_freed`, `bytes_reclaimable` and `items`.
Each item has a path, reason, byte count and status (`removed`, `would_remove`,
`kept`, `skipped` or `failed`). Totals use measured allocated sizes and tool
reports. A native prune with no available estimate contributes zero bytes.
Failed cleanup steps return nonzero. Invalid options, unsupported platforms,
and unavailable prerequisites exit before cleanup. Rust targets in active
projects remain protected regardless of size.

## Configuration

Override thresholds through the environment. Use positive integers from 1 to 99999.

| Variable | Default | Description |
|---|---|---|
| `CLEAN_VENV_AGE_DAYS` | `7` | Min age before cleaning virtualenvs |
| `CLEAN_NODE_MODULES_AGE_DAYS` | `7` | Min idle time (recursive, of the **project**) before cleaning `node_modules`/`.next` |
| `CLEAN_TMP_AGE_HOURS` | `1` | Min idle time (recursive) before cleaning /tmp clones |
| `CLEAN_WORKTREE_AGE_DAYS` | `14` | Min idle time (recursive) before cleaning agent worktrees |
| `CLEAN_PYCACHE_AGE_DAYS` | `14` | Min age before cleaning Python caches |
| `CLEAN_TARGET_AGE_DAYS` | `7` | Min age before cleaning Rust target dirs |

To keep a project's artifacts that detection misses, set
`CLEAN_KEEP_PROJECTS=name1:name2` (top-level names under the project
directory; matched without regard to case). Each run lists the runtime projects it found and why, under
"Runtime projects".

Tests: `/bin/bash tests/test-runtime-projects.sh` (hermetic: throwaway `HOME` and
project dir).

### Config file

The same settings, and several workspace directories, can live in an optional
TOML file, read on every run:

```toml
# ${XDG_CONFIG_HOME:-~/.config}/clean/config.toml
[workspace]
dirs = ["~/code", "/Volumes/Work/code"]   # each directory's children are projects
keep_projects = ["notes"]                 # never clean these projects' artifacts

[thresholds]
venv_days = 7
pycache_days = 14
target_days = 7
node_modules_days = 7
worktree_days = 14
lake_days = 7
tmp_clone_hours = 1
sccache_min_mib = 1024
home_scratch_days = 7

[scratch]
roots = ["/Volumes/Build/scratch"]        # extra scratch roots (none by default)
pattern = "review-*.tmp"                  # default: mktemp-style names
tmp_days = 7
session_days = 3
scratch_days = 7
npx_days = 7
home_globs = ["agent-scratch-*"]          # added to the built-in ~/loom-<issue>-<role> shape
cache_globs = []                          # added to ~/.cache/loom-<issue>-worktrees.XXXXXX

[retention]
codex_sessions_days = 30                  # off unless set; at least 7
```

| Key | Environment variable | Default |
|---|---|---|
| `workspace.dirs` | `CLEAN_PROJECT_DIR` (one directory) | first of `~/GitHub`, `~/Projects`, `~/repos`, `~/src` |
| `workspace.keep_projects` | `CLEAN_KEEP_PROJECTS` | none |
| `thresholds.venv_days` | `CLEAN_VENV_AGE_DAYS` | `7` |
| `thresholds.pycache_days` | `CLEAN_PYCACHE_AGE_DAYS` | `14` |
| `thresholds.target_days` | `CLEAN_TARGET_AGE_DAYS` | `7` |
| `thresholds.node_modules_days` | `CLEAN_NODE_MODULES_AGE_DAYS` | `7` |
| `thresholds.worktree_days` | `CLEAN_WORKTREE_AGE_DAYS` | `14` |
| `thresholds.lake_days` | `CLEAN_LAKE_AGE_DAYS` | `7` |
| `thresholds.tmp_clone_hours` | `CLEAN_TMP_AGE_HOURS` | `1` |
| `thresholds.sccache_min_mib` | `CLEAN_SCCACHE_MIN_MIB` | `1024` |
| `scratch.roots` | `CLEAN_SCRATCH_ROOTS` (colon-separated) | none |
| `scratch.pattern` | `CLEAN_SCRATCH_PATTERN` | mktemp-style names |
| `scratch.tmp_days` | `CLEAN_TMP_AGE_DAYS` | `7` |
| `scratch.session_days` | `CLEAN_SESSION_AGE_DAYS` | `3` |
| `scratch.scratch_days` | `CLEAN_SCRATCH_AGE_DAYS` | `7` |
| `scratch.npx_days` | `CLEAN_NPX_AGE_DAYS` | `7` |
| `retention.codex_sessions_days` | none | off |
| `thresholds.home_scratch_days` | none | `7` |
| `scratch.home_globs` | none | none (built-in shape only) |
| `scratch.cache_globs` | none | none (built-in shape only) |

The `[scratch]` keys and `sccache_min_mib` configure the
[scratch and package-cache sweep](#scratch-directories-and-package-caches).
`[retention]` turns on [session history pruning](#session-history); it can
only be set in the file. `home_scratch_days`, `home_globs` and `cache_globs`
configure [home scratch directories](#home-scratch-directories) and can only be
set in the file too.

- **Location**: `--config FILE` beats `CLEAN_CONFIG=FILE`, which beats
  `${XDG_CONFIG_HOME:-~/.config}/clean/config.toml`. A missing default file is
  fine; a missing `--config` or `CLEAN_CONFIG` file is an error.
- **Precedence** per setting: flag > environment > config file > default.
  `--project` and `CLEAN_PROJECTS` beat `CLEAN_PROJECT_DIR`, which beats
  `workspace.dirs`. `CLEAN_KEEP_PROJECTS` replaces `keep_projects` rather than
  adding to it. An empty environment variable counts as unset.
- **Validation**: unknown tables or keys, wrong types (`venv_days = "7"`),
  thresholds outside 1–99999, and TOML syntax errors stop the run before
  anything is cleaned, naming the file and key. A key that only a newer version
  of `clean` knows is an error too, never silently ignored. `workspace.dirs`
  entries must be absolute or start with `~/`, must exist, and must not be `/`,
  your home directory or one of its ancestors, a volume root or mount point, a
  system directory (including `/System/Volumes/Data`, `/Users`, `/Users/Shared`
  and the per-user temporary folders under `/private/var/folders`), `~/Library`,
  `~/Documents` and similar folders, or inside this checkout. Package-manager
  and toolchain locations are refused too: `/usr/local` and `~/.local` (the
  directory or an ancestor; `/usr/local/src` and `~/.local/src` stay usable),
  and `/opt/homebrew`, `/usr/local/Cellar`, `/usr/local/Caskroom`,
  `/usr/local/Homebrew`, `/Library/Developer`, `~/.config`, `~/.cache`,
  `~/.local/share`, `~/.local/lib`, `~/.local/state`, `~/.cargo`, `~/.rustup`
  and `~/.elan` (the directory, an ancestor, or anything inside it). When
  `CARGO_HOME`, `RUSTUP_HOME`, `ELAN_HOME`, `HOMEBREW_CELLAR` or
  `HOMEBREW_REPOSITORY` is set to an absolute path, that tree is refused the
  same way; `HOMEBREW_PREFIX` is refused as the directory or an ancestor. These
  checks compare the directories themselves, not their spelling, so a different
  case, a symlink or a `/System/Volumes/Data/...` path is caught too; a path
  that cannot be examined, including one under a folder you cannot read, is
  refused with "cannot be examined". A volume root is always refused, even a
  volume dedicated to code, and there is no setting to allow it: put the
  projects one level down (`/Volumes/Code/src`) and list that directory.
  Each directory is scanned under its canonical
  name, once. Just before its projects are listed, each directory is checked
  again; if it has since been replaced (by a symlink, for example), the run
  stops before anything is cleaned.
  Paths are taken literally: `$VAR` and `~user` are not expanded.
  `scratch.roots` entries follow the same rules, because their idle children
  are deleted: absolute or `~/`, existing directories, and nothing the
  workspace rules refuse (a volume root or mount point included; use a folder
  inside it). `scratch.pattern` must be a non-empty name pattern without `/`.
  `sccache_min_mib` and the `[scratch]` day counts range from 1 to 1000000.
- **TOML reader**: Python 3.11's `tomllib`, else `tomli`, else the copy inside
  pip that ships with the macOS developer tools' Python 3.9. If a config file
  exists and none of them is available, the run stops with an error.
- `clean --show-config` prints every setting, its effective value and where it
  came from (`default`, `file`, `env` or `flag`), then exits.

Without a config file the file reader is never run and nothing changes.

Tests: `/bin/bash tests/test-config.sh` and `python3 -B tests/test-config.py`.

## Project activity, Lean, and shared Cargo builds

For git checkouts, the project idle window includes the latest commit and
recently edited tracked or non-ignored files. The age check skips background
fetches, Loom runtime metadata, and generated build trees. A preview prints the path
or commit that kept a project active. Other directories retain a recursive
mtime check.

The project pass finds nested Lean packages and reclaims their `.lake/build`
once the owning checkout is idle for `CLEAN_LAKE_AGE_DAYS` (default 7) and
has no open handles. It preserves `.lake/packages`. With an explicit workspace
list, select a nested worktree separately to clean its artifacts.

The system pass reports the allocated size of a shared Cargo target configured
by `CARGO_TARGET_DIR`, `CARGO_BUILD_TARGET_DIR`, or `build.target-dir` in
the Cargo home configuration. It recognizes Cargo-tagged target trees and
prunes each idle profile independently, including named profiles, target
triples, and task-specific target trees. The age threshold is
`CLEAN_TARGET_AGE_DAYS`. An active Cargo or rustc process, recent activity
anywhere in the profile, a nested checkout, or open handles keep the profile.
In a primary git checkout, the project pass also recognizes idle local Cargo targets
and Python virtual environments by their Cargo cache tag or `pyvenv.cfg`. Linked
checkouts keep their local Cargo and venv output. These build passes check for
tracked or non-ignored work, nested repositories and mounted filesystems.

One kind of nested repository does not keep its worktree: a dependency that
Lake cloned to `.lake/packages/<dep>`, when the same WIP check finds nothing
in it. Otherwise no worktree of a Lean project could ever be cleaned. The
checkout must be a clone of its own (a real `.git` directory, with no
`core.worktree` or shared-repository redirection) whose remote URLs are all
`https`, `http`, `ssh`, `git` or `user@host:path`, and the `Kept` line names
it when it fails, for
example `nested repository: .lake/packages/mathlib (uncommitted/unpushed)`.
In such a checkout a commit that any tag contains counts as being on the
remote, because Lake fetches upstream tags that sit on no branch; a tag you
made there by hand therefore protects nothing. SwiftPM's
`.build/checkouts/<dep>` always keeps its worktree, because its `origin` is
a mirror inside the same `.build` directory.

Config-file discovery uses Python’s TOML reader or `tomli`, including the copy
shipped with the macOS developer tools’ Python 3.9.

## Worktree workflow

This tool is built for workflows that use git worktrees for issue-based development (e.g., [Loom](https://github.com/rjwalters/loom)). The worktree cleanup section:

- Takes every linked worktree from each repo's `git worktree list`, wherever it
  lives. The main checkout and bare entries are never candidates. A linked
  worktree directly in the workspace is treated as a worktree of its repo, not
  as a separate project
- Also walks `.loom/worktrees/` and `.claude/worktrees/` for what git does not
  know about: stray full clones (same rules) and residue
- For `issue-N` worktrees: checks the GitHub issue via `gh issue view` and only
  removes worktrees where the issue is **CLOSED**
- For everything else (agent scratch worktrees, detached HEADs): only removes
  after `WORKTREE_AGE_DAYS` of no activity anywhere in the tree. Worktrees
  outside the managed roots need that idle time even for a closed issue
- Always keeps worktrees with uncommitted changes or commits not on any remote
  (even when the branch has no upstream), with a live process inside, or locked
  by a process that is still running or by hand
- Outside the managed roots, also keeps worktrees holding ignored files that
  are not regenerable artifacts (safety net 9)
- Keeps worktrees reached through a symlink, and missing ones that are locked
- Directories that aren't git trees at all are reported and never deleted
  (they may be residue of a lost worktree registration)
- Cleans up orphaned `feature/issue-*` branches for closed issues once no
  worktree holds them

## System diagnostics

The system phase reports swap and memory pressure, executables with more than
50 processes, temporary executables running longer than six hours, and the
five processes with the highest RSS. It reports the combined RSS and oldest
process age for each large group. Process inspection uses executable names
and paths, without printing process arguments.

The summary lists allocated disk space, newest modification time, and counts
of files older than 30 and 90 days in known tool homes, including Codex
sessions and history databases, Claude projects, Loom vendored runtime state,
Elan, Rustup and individual directories under `~/.local/state`. It points to
the [toolchain step](#toolchains-elan-and-rustup) for unused toolchains and
flags vendored versions with no detected configuration or active executable
reference. All these reports are read-only.

For Docker Desktop, the summary reads `DataFolder` from `settings-store.json`,
shows allocated image sizes and the free space on that volume even when the
engine is down. It looks for other `Docker.raw` images in the default directory
and Spotlight's index. For unindexed former locations, set
`CLEAN_DOCKER_SEARCH_ROOTS` to a colon-separated list of directories to scan.
Images outside the configured data directory include their modification date
for manual review.

## Scheduled cleanup on macOS

```sh
clean schedule install --interval-hours 24
clean schedule status
clean schedule uninstall
```

Installation loads a per-user LaunchAgent. The default interval is 24 hours.
The agent runs ordinary cleanup with stdin closed and writes to
`~/Library/Logs/clean.log`. Each scheduled run also gets its own transcript in
`~/.clean/logs/`, including the free space before and after cleanup.
`clean schedule status` shows the last completed run, exit code, and free space.
Set `CLEAN_LOW_DISK_GIB` (default 30) before installation to change the warning
threshold shared by the schedule and Docker report. Reinstall to update the
interval or captured cleanup settings. Scheduling and system diagnostics
require Python 3.

Scheduled runs read the same [config file](#config-file) as interactive runs,
at run time, so edits apply without reinstalling. `CLEAN_CONFIG` and
`XDG_CONFIG_HOME` are captured at installation (as absolute paths), and an
invalid config file, a refused workspace or a refused `CLEAN_PROJECTS` entry
fails the installation before the job is written or loaded. Threshold variables set at
installation are baked into the job and override the file, and
`clean --show-config` in a terminal does not see them; prefer the config
file for scheduled settings.

## Build output in kept worktrees

A worktree is kept whole while its issue is open or it holds unpushed work,
often for months, and the per-project passes never look under the managed
worktree roots. After the worktree pass, `clean` goes through every checkout
that remains under a workspace repository's `.loom/worktrees` and
`.claude/worktrees` (including a clone an agent made there, and that clone's
own worktrees) and removes only what a tool regenerates from a committed
manifest:

| Removed | Recognised by | Regenerate with | Threshold |
|---|---|---|---|
| `node_modules` | a `package.json` beside it | `npm ci` / `pnpm install` | `node_modules_days` |
| Cargo target (any name) | Cargo's `CACHEDIR.TAG` | `cargo build` | `target_days` |
| `.venv`, `venv`, `.dev-venv` | `pyvenv.cfg` inside | `uv sync` / `pip install` | `venv_days` |
| `.terraform/providers` | `.terraform.lock.hcl` beside `.terraform` | `terraform init` / `tofu init` | `target_days` |

Each directory must be git-ignored, hold no tracked file and no repository,
be on one filesystem, and have nothing inside modified within its threshold.
Its checkout must have no commit or authored file change in that time, no
open handles, and not be run in place: an MCP server or linked CLI launched
from inside that worktree keeps it, as does a project kept by name
(`keep_projects`, Loom's `clean.keepBuildArtifacts`). A server launched from
the main checkout does not protect the worktrees beside it, which it never
loads. Anything else is kept, with the reason. Source files, the worktree itself and its branch are
never touched; of `.terraform` only the downloaded providers go, so the
backend an `init` was given and the selected workspace stay. Symlinked
worktree roots are not followed, and worktrees outside the managed roots are
left alone. `--check` lists each directory with its size.

## Scratch directories and package caches

System cleanup inspects Claude session directories under `/private/tmp/claude-<uid>`,
the macOS user temporary directory, and any roots listed in `CLEAN_SCRATCH_ROOTS`
(colon-separated absolute paths). Use `--check` to see individual session sizes
and candidate counts and sizes grouped by prefix. The default idle thresholds
are 3 days for Claude sessions and 7 days for temporary directories, additional
scratch roots, and npx entries. Set `CLEAN_SESSION_AGE_DAYS`,
`CLEAN_TMP_AGE_DAYS`, `CLEAN_SCRATCH_AGE_DAYS`, or `CLEAN_NPX_AGE_DAYS`
to override them, or set the `[scratch]` keys in the
[config file](#config-file).

Additional roots and custom temporary directories consider directories with a
dot followed by a 6–16 character alphanumeric suffix containing mixed case or
both letters and digits. For a different naming convention, set
`CLEAN_SCRATCH_PATTERN` to a shell-style name pattern such as `review-*.tmp`.
Only the OS-designated user temp directory receives the broader sweep. Scratch
entries must be user-owned, recursively idle, clear of open handles and process
command lines, and free of local Git work. Mount points, sockets, linked
worktrees, and entries that cannot be inspected are kept.

The system pass reports npm's content cache and npx cache separately. It prunes
idle npx hash directories and runs `go clean -cache` when Go is installed.
For sccache, it stops the cache server and reclaims recognized cache objects
when they total at least 1 GiB, or at any size with `--aggressive`.
`CLEAN_SCCACHE_MIN_MIB` sets the threshold in MiB. Preview mode reports sizes
without stopping the server.

## Home scratch directories

Agent orchestrators such as Loom create scratch directories directly in the
home directory and the cache directory, often holding a clone or a worktree,
and do not remove them. The system phase looks at the direct children of
`$HOME` and of `${XDG_CACHE_HOME:-~/.cache}` (never deeper) whose name has one
of these shapes, on by default:

- `~/loom-<issue>-<slug>` or `~/loom-<issue>-<slug>.XXXXXX`
  (`^loom-[0-9]+-[a-z]+(-[a-z0-9]+)*(\.[A-Za-z0-9]{6,16})?$`)
- `~/<workspace-project>-<slug>.XXXXXX`, where `<workspace-project>` is the
  name of a discovered workspace repository and `.XXXXXX` is a genuine `mktemp`
  suffix (6–16 ASCII alphanumeric characters that are not all-lowercase,
  all-uppercase or all-digits, so plain extensions such as `.backup` do not match)
- `~/.cache/loom-<issue>-worktrees.XXXXXX`
  (`^loom-[0-9]+-worktrees\.[A-Za-z0-9]{6,16}$`)

The shapes are anchored and ASCII-only. `scratch.home_globs` and
`scratch.cache_globs` in the [config file](#config-file) add shell-style name
patterns (`*`, `?`, `[...]`) matched against the name alone. A pattern must not
contain `/` or `\`, must not start with `.`, and must start with at least three
literal characters before its first wildcard, so no pattern can match every
name; an invalid pattern stops the run with exit status 2 before anything is
cleaned. There are no environment variables for these settings.

Never a candidate, whatever its name: a symlink, anything that is not a
directory, another user's directory, one on a different device from its
parent, a workspace directory or project, `clean`'s own checkout, a tool home
named by `CARGO_HOME`, `RUSTUP_HOME`, `ELAN_HOME`, `HOMEBREW_CELLAR`,
`HOMEBREW_REPOSITORY` or `HOMEBREW_PREFIX`, a directory that holds or lies
inside any of those, one inside another registered worktree, and the names
`Library`, `Documents`, `Desktop`, `Downloads`, `Pictures`, `Movies`, `Music`,
`GitHub`, `Projects`, `repos` and `src` (in any case). These are skipped
without a record.

Everything is decided before anything is removed. A directory is removed only
if all of these hold, checked in this order; the first that fails keeps the
whole directory, nothing inside it is touched, and the reason names the path
inside it, as `<reason>: <path>`:

1. Nothing inside changed for `thresholds.home_scratch_days` (7 by default),
   anywhere in the tree.
2. No process has anything inside it open (`lsof`; a failing `lsof` keeps).
3. Every external-backed git tree inside (found without following symlinks or
   leaving the device) is the top of its own work tree and not bare, holds no
   uncommitted, unpushed or stashed work, nested repository, skip-worktree file
   or operation in progress, and has no commit missing from both its own remote
   refs and the live refs (`--all`) of a matching workspace repository outside
   the scratch directory. In non-`mktemp` scratch directories, every
   git-ignored path in a clone must also be a regenerable directory such as
   `node_modules/` (the same checks as [external worktrees](#safety-nets)), and
   a clone with linked worktrees is kept. In `mktemp`-suffixed (`*.XXXXXX`)
   scratch directories, internal linked worktrees whose parent clone lives in
   the same `mktemp` directory (and passes WIP checks) and local synthetic
   fixture repositories alongside a verified external-backed checkout are
   allowed, as are tool-generated ignored outputs on full clones. A linked
   worktree of an external repository must always belong to a repository that
   still exists and lists it, outside this directory, pass the ignored-file
   check, and carry no active lock (`release_stale_lock`).
4. In non-`mktemp` scratch directories, nothing else is inside: a file,
   symlink, mount point or bare repository outside those git trees keeps the
   directory (`loose file: notes.log`; empty directories are fine). In
   `mktemp`-suffixed (`*.XXXXXX`) scratch directories, disposable scratch files,
   on-device symlinks and local bare fixture repositories are removed with the
   `mktemp` directory once every external-backed git tree passes step 3; mount
   points, symlinked `.git` entries and special files still keep the directory.

`--check` runs the same decisions and prints one line per directory, `Would
remove` with its size or `Kept` with the reason; it unlocks and removes
nothing. A live run checks again that the directory is the same one and still
idle, then removes each linked worktree with `git worktree remove` on its own
repository (no `--force`; if git refuses, the rest is left for a later run and
the step fails), releasing a stale lock first, deletes the full clones, and
removes the empty directories that remain with `rmdir`. Worktrees inside these
directories are left out of the worktree pass, so a kept directory stays whole.
Runs scoped with `--project` or `CLEAN_PROJECTS` skip the step with one line.

## Toolchains (elan and rustup)

The system phase lists every installed Lean (`elan`) and Rust (`rustup`)
toolchain with the reason it is kept, or its size if it could go. Toolchains
are removed **only with `--aggressive`**; a normal run reports them as
`kept (needs --aggressive)` with their size, and `--check --aggressive` shows
them as `would remove`. Removal always goes through the manager's own command,
`elan toolchain uninstall <name>` or `rustup toolchain uninstall <name>` (run
from `/`, with `RUSTUP_TOOLCHAIN` unset), one toolchain at a time; a toolchain
directory is never deleted directly, and `~/.cargo`, `~/.elan/bin` and
everything outside `toolchains/` are left alone. A toolchain is reported
removed only if its directory is gone afterwards; a failed command is reported
as failed and the step moves on. Preview runs no `elan` or `rustup` command
against the real `ELAN_HOME` or `RUSTUP_HOME`.

The step needs the whole workspace: every workspace project (including those
on the keep list and runtime-protected ones) and every worktree `git worktree
list` registers for them. Scoped runs (`--project`, `CLEAN_PROJECTS`) skip it
with one line. A run with no workspace projects reports every toolchain as
`keep set incomplete: no workspace projects` and removes nothing.

- **elan:** candidates are the toolchains `elan toolchain gc --json` reports
  unused, queried against a disposable copy of elan's metadata (never `gc` on
  the real `ELAN_HOME`). A toolchain named by a `lean-toolchain` file in a
  workspace project or worktree, in one of their parent directories or in a
  parent of the current directory is kept even if elan has never run there.
  A floating channel such as `stable` keeps every candidate.
- **rustup:** kept are the default toolchain and every `[overrides]` entry in
  `settings.toml`, `RUSTUP_TOOLCHAIN`, the toolchain a `rust-toolchain` /
  `rust-toolchain.toml` in the current directory's parents selects (active),
  and every channel in such a file in a workspace project or worktree (to
  depth 4, skipping `.git`, `target` and `node_modules`, plus their parent
  directories). Channels match by prefix: `1.75` keeps `1.75` and `1.75.*`,
  `nightly-2026-06-09` keeps that date only, `nightly` the undated nightly.
  A symlinked (linked) toolchain or one whose name is not
  `<channel>[-<date>]-<host triple>` is kept, since rustup cannot download it
  again.
- **Both:** a toolchain installed or modified in the last 14 days, or one with
  open handles, is kept.

A keep set that cannot be computed completely keeps every toolchain of that
manager, with the reason `keep set incomplete: <path>`: an unparseable pin
file, an unreadable `settings.toml`, a directory that cannot be listed, a
failed `elan` metadata query, or a failed `git worktree list`.

The rustup keep set is a heuristic: a `cargo +nightly` in a script or CI file
cannot be seen. A removed toolchain is downloaded again on first use, which
costs time and fails offline; that is why removal needs `--aggressive`.

## Session history

Agent CLIs keep every session on disk. `clean` reports these stores under
"Large tool homes" and, by default, deletes none of them. Pruning Codex
session history is opt-in:

```toml
[retention]
codex_sessions_days = 30
```

With the key set, the "Session history" step removes Codex rollout files whose
modification time is more than that many days old. The value must be an
integer from 7 to 99999; anything else (`3`, `"30"`, `30.5`, `true`) stops the
run with exit status 2 before anything is cleaned. There is no environment
variable for it. Without the key the step does not run and no file is
examined.

What is eligible, and nothing else:

- Regular files named `rollout-*.jsonl` (or `.jsonl.gz`, `.jsonl.zst`) in the
  `YYYY/MM/DD` directories under `~/.codex/sessions`.
- `~/.codex` and `~/.codex/sessions` must be real directories you own, not
  symlinks; otherwise the step is skipped. Directories are opened without
  following symlinks, so nothing is reached through a link, and files on
  another filesystem or owned by someone else are kept.
- Files with more than one hard link are kept.
- Files any process has open, or whose path appears in a running command,
  are kept. The step takes one `lsof` snapshot; if it cannot, it keeps every
  file and says why.
- Each file is checked again just before it is unlinked, and kept if it
  changed.
- `auth.json`, `config.toml`, `history.jsonl`, `session_index.jsonl` and any
  `*.sqlite*` file are never touched.

Day, month and year directories that the run emptied are removed afterwards;
`~/.codex/sessions` itself never is. `--check` reports the count and bytes it
would remove and the files it keeps by reason (recent, open, hard-linked) and
changes nothing. Runs scoped with `--project` or `CLEAN_PROJECTS` skip the
step.

`~/.codex/session_index.jsonl` is not edited, so it keeps entries for deleted
rollout files. Whether `codex resume` tolerates such entries has **not been
verified**; expect pruned sessions to be missing from, or fail to open in,
the resume list.

The report adds one line under each store of 1 GiB or more:

- `~/.codex/sessions`, when `codex_sessions_days` is unset: the key to set.
- `~/.claude/projects`: Claude Code prunes its own transcripts with the
  `cleanupPeriodDays` setting in `~/.claude/settings.json`; `clean` does not
  prune this store.
- `~/.codex/thread_history_*.sqlite`: report only; `clean` never modifies
  another application's database.
- `~/.local/state/*`: report only.

## Versioned tool installs

Some tools keep one directory per installed version and leave old ones behind,
for example `~/.loom/opt/opencode-<version>/`. System cleanup removes an old
version only when all of these hold:

- It is a real directory (not a symlink) directly under `~/.loom/opt`, owned
  by you, on the same filesystem, named `<tool>-<version>` with a version that
  starts with `digits.digits`.
- Every Loom config that exists could be read: `~/.loom/config.json`,
  `~/.loom/fleet.json`, `~/.config/loom/config.json`, the Loom defaults file,
  and the Loom configs of every workspace project. One unreadable config keeps
  every version. Only a path with nothing at it counts as absent; a dangling
  symlink, a directory or any other non-file there counts as unreadable.
- It is not referenced (by its full directory name in a config, a
  `<tool>_version` setting, a `LOOM_*_BIN` / `LOOM_*_VERSION` variable, or the
  tool's binary on `PATH`), and another version of the same tool is. When no
  version of a tool is referenced, all of them are kept. A referenced symlink
  in the same directory, such as `tool-1.2 -> tool-1.2.5`, only keeps its
  target; it does not count as a referenced version.
- Its version is lower than every referenced version, comparing each
  numeric component (`1.10` is higher than `1.9`). A higher version may be a
  staged upgrade and is kept, as is any version whose order is unclear.
- It is not the rollback copy, the highest version below the referenced one.
  `--aggressive` removes the rollback copy too.
- Nothing inside changed in the last 30 days, and no process has a file open
  in it or names it on its command line, under either its `~/.loom` path or
  its resolved real path. These checks and the directory's
  identity are repeated immediately before deletion.

Removal deletes the install itself (`node_modules/`, `package.json` and the
rest) and `xdg/bin` and `xdg/cache`. It keeps the rest of `xdg/`, including
`xdg/data` and `xdg/state`, which hold that version's session history and
possibly credentials, and reports their size. A version directory left holding
only that state is reported as kept ("install already removed") on later runs
and is never a removal candidate again; delete it yourself once you no longer
need its history. If a removal fails part-way, the run reports the version as
failed with the bytes freed so far and exits nonzero; the next run tries again.

`--check` prints one line per version directory: kept with the reason, or
would remove with the bytes the install occupies. Runs scoped with `--project`
or `CLEAN_PROJECTS` skip this step, since they do not scan every workspace
project's config. The system report adds the same reason to each unreferenced
version it lists.

## Requirements

- **Python 3.9+** for workspace discovery and summaries
- **macOS** (uses `stat -f`, `~/Library` paths, macOS `date` flags)
- **gh CLI** (optional, for worktree/branch cleanup)

## License

MIT
