# Changelog

All notable changes to `clean` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.8.1] - 2026-12-08

### Fixed

- `mktemp`-suffixed `--shared` clones in home scratch directories whose alternate source directory was already removed (including sibling `mktemp` scratch clones removed earlier in the same pass, before a pure review clone with no local commits of its own is inspected) now resolve backed base objects via matching workspace repositories during read-only working-tree and commit-backup inspection, keeping `--check` and live removal consistent while still keeping dirty working trees and unbacked local commits. (#96)

## [0.8.0] - 2026-12-08

### Added

- Idle build output is removed from worktrees that are kept. In every checkout under a workspace repository's `.loom/worktrees` and `.claude/worktrees`, `node_modules` beside a `package.json`, Cargo-tagged target directories (whatever their name), virtualenvs and `.terraform/providers` beside a provider lock file are removed once nothing in them, and no authored file or commit in their checkout, has changed for the usual thresholds. Each must be git-ignored and hold no tracked file or repository; a checkout with open handles, or one an MCP server or linked CLI is launched from, is skipped. Source, the worktree and its branch stay. See [Build output in kept worktrees](README.md#build-output-in-kept-worktrees). (#90)

### Fixed

- Home scratch discovery now matches hyphenated role/task slugs (`~/loom-<issue>-<slug>[.XXXXXX]`) and `mktemp`-suffixed scratch directories for any discovered workspace repository (`~/<project>-<slug>.XXXXXX`), while still ignoring plain extensions such as `.backup`. (#91)
- `mktemp`-suffixed home scratch directories (`*.XXXXXX`) are no longer kept forever by sibling agent log files, on-device symlinks, local bare/synthetic test-fixture repositories alongside a verified external-backed checkout, internal linked sub-worktrees, or tool-generated ignored directories inside full clones; non-`mktemp` home scratch directories keep the strict zero-loose-files and regenerable-ignored rules. (#92)
- Home scratch checkouts treat commits and tags already reachable from live refs (`--all`) of a matching workspace repository as backed up (including `mktemp` `--shared` clones whose alternate source directory was already removed, once their working tree is verified clean against `HEAD` and every local ref tip resolves in the workspace repository), so clones seeded from a local workspace checkout or holding merged commits not yet fetched into the stale clone's `refs/remotes/*` are no longer kept as unpushed while genuinely unbacked commits continue to keep the directory. (#93)

## [0.7.0] - 2026-12-01

### Added

- Agent scratch directories directly in the home and cache directories (`~/loom-<issue>-<role>[.XXXXXX]`, `~/.cache/loom-<issue>-worktrees.XXXXXX`, and names added with `scratch.home_globs` / `scratch.cache_globs`) are removed when idle for `thresholds.home_scratch_days` (7), not in use, and holding only clean, pushed git trees; linked worktrees inside go through `git worktree remove` on their repository. Any other content keeps the whole directory, with the reason and the path inside it. See [Home scratch directories](README.md#home-scratch-directories). (#28)
- With `--aggressive`, unused Lean (elan) and Rust (rustup) toolchains are removed with `elan toolchain uninstall` / `rustup toolchain uninstall`. Toolchains that are the default, active, an override, `RUSTUP_TOOLCHAIN`, pinned by a `lean-toolchain` or `rust-toolchain(.toml)` in a workspace project or registered worktree, linked or custom, or installed in the last 14 days are kept, and an incomplete keep set keeps every toolchain of that manager. A normal run and `--check` list each toolchain with its reason or size. Scoped runs skip the step, and a run with no workspace projects keeps every toolchain. (#30)
- Opt-in pruning of Codex session history: `[retention] codex_sessions_days = N` (7 or more) in the config file removes `rollout-*.jsonl` files older than N days from the dated directories under `~/.codex/sessions`, keeping open, hard-linked and recent files, and removes date directories it empties. Off by default; skipped in `--project` runs. The report suggests a setting for each large agent-history store. (#32)
- Old versioned tool installs under `~/.loom/opt/<tool>-<version>` are removed when they are unreferenced, lower than the referenced version, idle for 30 days and not in use. The rollback copy is kept unless `--aggressive`. Each version keeps its `xdg/data` and `xdg/state`. See [Versioned tool installs](README.md#versioned-tool-installs). (#31)
- The scratch and package-cache sweep reads its settings from the config file: `[scratch]` `roots`, `pattern`, `tmp_days`, `session_days`, `scratch_days` and `npx_days`, and `thresholds.sccache_min_mib`. A matching environment variable still takes precedence. (#34)

### Changed

- Package-manager and toolchain locations are refused as workspaces: `/usr/local`, `~/.local`, and anything inside `/opt/homebrew`, `/usr/local/Cellar`, `/usr/local/Caskroom`, `/usr/local/Homebrew`, `/Library/Developer`, `~/.config`, `~/.cache`, `~/.local/share`, `~/.local/lib`, `~/.local/state`, `~/.cargo`, `~/.rustup` and `~/.elan`, or the trees that `CARGO_HOME`, `RUSTUP_HOME`, `ELAN_HOME`, `HOMEBREW_CELLAR` and `HOMEBREW_REPOSITORY` name. A config file that lists one of them now stops with exit status 2. Volume roots stay refused; use a subdirectory of the volume. (#43)

### Fixed

- A project holding any link in a CLI's chain of links, such as a `node_modules/.bin` link that points outside the project, is now kept as a runtime project when python3 is available, as it already was without python3. (#65)
- A full clone directly under `/private/tmp` gets the same ignored-file check as a worktree there. A clone whose only ignored content is a build-output directory such as `node_modules/` or `target/` is still removed; one holding an ignored file such as `.env`, or an ignored directory with another name such as `dist/` or `build/`, is now kept, and the reason names the path. Some clones removed before are now kept. (#51)
- A locked worktree directly under `/private/tmp` is kept, with the lock reason, in `--check` as in a live run, and the closed-issue branch it holds is reported kept. Only a lock whose owner process is gone is released, in a live run. A worktree there whose parent repository cannot be found is kept instead of failing the run. (#51)
- A workspace directory under a folder you cannot read is reported as "cannot be examined (Permission denied)" instead of "does not exist". (#43)
- Runtime-project detection matches MCP config paths and linked CLIs by directory identity, so a project reached through a symlink or a differently spelled path is still kept. (#55)
- An auto-detected workspace, or one named by `CLEAN_PROJECT_DIR`, gets the same validation as a config-file workspace, and every workspace is re-checked before its projects are listed. (#56)
- An external worktree is no longer kept only because it holds a tool cache that ignores itself or a `.benchmarks` directory. (#59)

## [0.6.0] - 2026-11-30

### Added

- Stale linked worktrees are found wherever they live: every worktree git lists for a workspace repo is a candidate, including ones on another volume or under a temporary directory. They are removed with `git worktree remove`, and the parent directories that removal empties are removed too. (#29)
- Outside `.loom/worktrees` and `.claude/worktrees`, a worktree is kept if it holds a git-ignored file that may be the only copy, such as `.env`. Only ignored directories with a known build-output name (`node_modules`, `target`, `.venv`, and others listed in the README) and Loom's own `.loom-managed` marker are let through. The same check now applies to worktrees directly under `/private/tmp`. (#29, #44, #57)
- An optional config file, `~/.config/clean/config.toml`, sets workspace directories (more than one is allowed), projects to keep, and age thresholds. `--show-config` prints each setting and where it came from. (#34)
- Keep complete output from the five most recent cleanup runs in `~/.clean/logs/`, including previews and scheduled runs.

### Changed

- `CLEAN_PROJECT_DIR`, `--project` and `CLEAN_PROJECTS` are refused when they name `/`, the home directory, one of its parents, or a protected home folder such as `~/Library`. These selections now need `python3` and `scripts/config.py`; if the check cannot run, `clean` exits with status 2 before cleaning anything. (#40)
- A worktree is kept when it contains another git repository, a file marked skip-worktree or assume-unchanged, an unfinished rebase, merge, cherry-pick, revert or bisect, or per-worktree refs. A dependency that Lake cloned to `.lake/packages` is the exception: it keeps the worktree only when it holds local work itself. (#29, #46)
- A closed issue's branch that is still checked out in a worktree is kept and reported, instead of failing the run. A worktree lock is released only when the process named in it is gone. (#35)
- Worktree cleanup runs without the `gh` CLI. Only the closed-issue checks are skipped.

### Fixed

- Records of worktrees on an unmounted volume are no longer pruned. A repo's missing-worktree records are pruned only when every missing directory is proven deleted, and `--check` lists them first. (#37)
- `--check` previews a closed-issue branch as removed when the run would first remove or prune the worktree holding it. (#38)
- Git's own bookkeeping, and the safety checks themselves, no longer make an idle worktree look recently used. (#36)
- A config workspace directory replaced by a symlink after validation is refused instead of scanned. (#41)
- A command-line tool linked onto `PATH` protects its project's build output even when the link spells the project path differently, for example in another letter case. (#42)

## [0.5.0] - 2026-11-21

### Added

- Cleanup starts by showing the installed version and run mode. Interactive terminals use color for progress and outcomes. Set `NO_COLOR=1` for plain text.

### Changed

- Project cleanup reuses file metadata collected during discovery and rechecks older artifacts before removal. On a 24-workspace benchmark, removing 72 stale files took 5.42 seconds, down from 10.87 seconds.
- Gradle cleanup skips recursive open-file checks when a workspace has no Gradle build or cache to clean. Homebrew, pip, and uv previews skip measuring caches whose sizes do not contribute to the estimate.
- Scratch cleanup and disk usage reports scan large directory trees faster. On an 11,520-file benchmark, the scratch scan took 42 ms and the disk usage scan took 41 ms, down from 97 ms and 92 ms respectively.

## [0.4.0] - 2026-11-21

### Added

- Select workspaces with repeatable `--project` flags or `CLEAN_PROJECTS`, run individual cleanup phases, and use `--json` for per-item outcomes and byte counts. Age thresholds can be set through the environment.
- Schedule unattended cleanup on macOS with `clean schedule install`. The LaunchAgent logs available disk space and warns when it falls below the configured floor. Use `clean schedule status` to inspect the last run.
- Inspect memory pressure, swap usage, long-running temporary processes, and the size and age of developer tool homes. Docker Desktop storage reports show disk image sizes and volume headroom even when the engine is offline.
- Reclaim idle Lean `.lake/build` directories and individual profiles in shared Cargo target directories. Lean packages and active Cargo builds are preserved.
- Clean idle Claude scratchpads, macOS temporary entries, and scratch directories under `CLEAN_SCRATCH_ROOTS`. Preview groups candidates by name prefix. Cache cleanup now covers old npx entries, Go build caches, and sccache objects.

### Changed

- Cleanup requires macOS and Python 3.9 or later. Unattended or workspace-scoped runs skip global tmux cleanup, and worktree cleanup can skip GitHub when it is unavailable.

### Fixed

- `--check` preserves stray Python bytecode and includes it in potential savings. Preview and cleanup account for directory timestamps changed by earlier cleanup steps.
- Active projects retain their `node_modules` and `.next` directories. The activity check recognizes recent commits and authored files while ignoring background fetches and Loom bookkeeping.
- Projects used by MCP servers, linked CLIs, or Loom's `clean.keepBuildArtifacts` setting retain their runtime dependencies and build output. Use `CLEAN_KEEP_PROJECTS` to protect additional projects.
- Worktree and scratch cleanup preserve unpublished Git work, including additional local branches and stashes in full clones.

## [0.3.0] - 2026-07-08

Stops every known path by which `clean` could delete active work-in-progress
(observed repeatedly against lean-genius agent worktrees, which drove agents to
park worktrees under `$HOME` where no janitor manages them).

### Fixed

- **Staleness is now recursive activity, not root-dir mtime** — a directory's
  own mtime only changes when a direct child is added/removed/renamed, so a
  worktree being actively edited deep in its tree looked "stale" once the root
  dir passed the age threshold. Both the worktree pass (`WORKTREE_AGE_DAYS`)
  and the `/tmp` clone pass (`TMP_AGE_HOURS`) now use `find -mtime/-mmin
  -print -quit` over the whole tree (including `.git`, so commits/fetches count
  as activity).
- **`/tmp` clone cleanup now runs WIP checks** — previously a 1-hour-old
  scratch clone/worktree was `rm -rf`'d with **no** uncommitted/unpushed check
  at all. It now keeps anything with uncommitted/untracked files or commits not
  on a remote, and removes registered worktrees via `git worktree remove`
  (parent repo metadata stays consistent) instead of `rm -rf`.
- **Unpushed detection no longer requires an upstream** — a branch with
  local-only commits and no upstream configured (the standard agent-worktree
  state) previously skipped the unpushed check entirely and was deleted. With
  no upstream, HEAD must now be reachable from some remote ref, else the
  worktree is preserved.
- **No more `git worktree remove --force … || rm -rf` fallback** — if git
  refuses the removal (e.g. files appeared between our safety checks and the
  removal), the worktree is left in place for a future run instead of being
  force-deleted. Plain `rm -rf` is reserved for dirs that are not registered
  worktrees and have already passed the WIP checks; dirs that are not git
  trees at all (residue of a lost worktree registration) are always preserved
  and reported.
- **Active-worktree guard is symlink-safe** — worktree paths and candidate
  paths are normalized with `pwd -P`, so `/tmp` vs `/private/tmp` aliasing can
  no longer defeat the guard.
- **Unstatable dirs are kept, not deleted** — `is_older_than_days/hours`
  treated a failed `stat` as "infinitely old" (eligible for deletion); they now
  err on the side of keeping.
- **In-repo worktree cleanup was inert** — the `is_in_active_worktree` gate
  matched the main checkout's path prefix for every `.loom/worktrees/*` /
  `.claude/worktrees/*` candidate (they live inside the main checkout), so the
  pass never removed anything. The gate is replaced by the real protections
  (recursive activity + open handles + WIP), and the closed-issue path gains
  the same open-handle and unpushed guards.

## [0.2.0] - 2026-06-16

### Added

- **Broader worktree cleanup** (#1) — `.loom/worktrees/` and `.claude/worktrees/` are now both walked, every subdir (not just `issue-*`). Non-issue agent worktrees (`audit-*`, `mechanic-*`, `researcher-*`, `agent-*`, …) are removed once they're older than `WORKTREE_AGE_DAYS` (default 14) and have no uncommitted changes, no unpushed commits, no live process, and aren't inside an active worktree. Existing `issue-N` CLOSED-issue logic is preserved.
- **Structural `/tmp` clone detection** (#1) — replaces the fixed `pr-*`/`issue-*` name list with "any `/private/tmp/<dir>/` that is a git repo", so `<repo-name>-<number>` / `<repo-name>-<descriptor>` clones from `gh pr checkout`-style tooling are cleaned without enumerating naming schemes. Handles `.git` as either a directory (regular clone) or a file (`git worktree add`).

### Fixed

- **Worktree safety check now catches untracked files** (#4) — both worktree safety gates (`worktree_is_stale_and_safe` and the issue-`N` CLOSED-issue branch) replaced their `git diff --quiet` + `git diff --cached --quiet` pair with a single `git status --porcelain` empty check. The previous gate inspected only tracked-file changes, so an orphan worktree whose only contents were untracked files (e.g. an agent's `notes.md`, a scratch `.py`, an unstaged `.env`) silently passed safety and was removed. The new gate preserves any worktree with any reportable state (untracked, modified, staged, renamed). Default `--porcelain` excludes `.gitignore`-matched paths, so `node_modules`-style caches still flow through normal aging.

## [0.1.0] - 2026-06-05

Initial tagged release.

### Added

- **System cleanup** — Homebrew, npm, pnpm, pip, bun, uv caches; HuggingFace cache info; Docker (containers >24h, dangling images, unused volumes, build cache, optional full prune via `-a`); VS Code extension caches; system logs >30 days; stale `/tmp` clones >1h with `lsof` open-handle check.
- **Per-project cleanup** — recursive sweep of `node_modules`, `.next`, Python caches (`__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`) >14 days, stray `.pyc` files, Python venvs (`venv`, `.venv`, `.dev-venv`, `env`) >7 days, Rust `target/` dirs >7 days (via `cargo clean` where possible), Java/Kotlin `build/` and `.gradle/`, plus per-repo `git worktree prune` + `git gc --auto`.
- **Worktree cleanup** — removes worktrees and `feature/issue-*` branches for GitHub issues in `CLOSED` state, plus Loom tmux sessions (`loom-*`). Requires `gh` CLI.
- **Safety nets** — age thresholds, `lsof` open-handle check, active-worktree guard so files inside live worktrees are never touched, GitHub issue-state check before removing worktrees, tool-native cleanup commands preferred over `rm -rf`.
- **Flags** — `--check`/`-c` (dry run), `--aggressive`/`-a` (Docker full prune), `--system-only` (skip project sweep), `--version`/`-V`, `--help`/`-h`.
- **Project-dir auto-detection** — `CLEAN_PROJECT_DIR` env var, else first existing of `~/GitHub`, `~/Projects`, `~/repos`, `~/src`.
- **Installer** — `install.sh` symlinks `clean` into `/usr/local/bin` (or `~/.local/bin` fallback), idempotent, with `--uninstall` and `--force` modes.
- **Release tooling** — `scripts/version.sh` for `show`/`check`/`bump`/`set` with `--tag` mode that commits and creates an annotated git tag.

### Fixed

- Project `find` walks now prune `.loom/worktrees` and `.claude/worktrees` and use `-name`-based prune patterns (vs. `-path "*/.../*"`, which only fired after descending one level). Previously, running `clean` against `~/GitHub` containing a repo with hundreds of agent/loom worktrees would appear to hang at the Python stage as `find` traversed every worktree copy four times.
