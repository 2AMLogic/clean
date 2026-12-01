"""System cache and scratch passes for cleanup.sh (Python 3.8+)."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time

from scratch import ProcessSnapshot, event, human, option, scratch_areas, sweep
from terminal import styled
from config import toml_reader
from scratch import repo_environment_keys
from system_report import footprint, query_toolchains


def allocated(path):
    if not path.exists():
        return 0
    return int(subprocess.check_output(["du", "-sk", str(path)]).split()[0]) * 1024


def tool_cache(path, command, preview, env=None):
    if not path.is_dir() or path.is_symlink():
        return
    before = allocated(path)
    print(f"  {path} ({human(before)} before)", flush=True)
    if preview:
        event("would_remove", path, " ".join(command), before)
    else:
        subprocess.run(command, cwd="/", check=True, env=env)
        after = allocated(path)
        freed = max(0, before - after)
        event("removed", path, " ".join(command), freed, quiet=True)
        print(f"  {styled('Freed', 'removed')} {human(freed)} ({human(after)} after)")


def npm_cache_root():
    # npm creates its effective cache even for 'npm config get cache'. Read
    # the path settings directly so previewing an empty machine is read-only.
    configured = os.environ.get("npm_config_cache") or os.environ.get("NPM_CONFIG_CACHE")
    if configured:
        return Path(configured).expanduser()
    prefix = os.environ.get("npm_config_prefix") or os.environ.get("NPM_CONFIG_PREFIX")
    prefix = Path(prefix) if prefix else Path(shutil.which("npm")).parent.parent
    root = Path.home() / ".npm"
    for name, default in (("globalconfig", prefix / "etc/npmrc"), ("userconfig", Path.home() / ".npmrc")):
        key = "npm_config_" + name
        config = Path(os.environ.get(key) or os.environ.get(key.upper()) or default)
        if config.is_file():
            for line in config.read_text().splitlines():
                key, sep, value = line.partition("=")
                if sep and key.strip().lower() == "cache":
                    root = Path(os.path.expandvars(value.strip().strip('"').strip("'"))).expanduser()
    return root


def npm_caches(preview, processes, days):
    if not shutil.which("npm"):
        return
    root = npm_cache_root()
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("npm reported an invalid cache root")
    tool_cache(root / "_cacache", ["npm", "cache", "clean", "--force", "--cache", str(root)], preview)
    npx = root / "_npx"
    if npx.is_dir() and not npx.is_symlink():
        print(f"  {npx}: {human(allocated(npx))} before")
        sweep(npx, "npx", days, preview, processes)
        if not preview:
            print(f"  {npx}: {human(allocated(npx))} after")


def go_cache(preview):
    if not shutil.which("go"):
        return
    # Even 'go env GOCACHE' writes telemetry in a pristine HOME. The macOS
    # default and the go env -w user file are sufficient for a read-only probe.
    configured = os.environ.get("GOCACHE")
    config = Path(os.environ.get("GOENV") or Path.home() / "Library/Application Support/go/env")
    if not configured and str(config) != "off" and config.is_file():
        for line in config.read_text().splitlines():
            if line.startswith("GOCACHE="):
                configured = line[len("GOCACHE="):]
    root = Path(configured or Path.home() / "Library/Caches/go-build")
    if root.is_absolute():
        tool_cache(root, ["go", "clean", "-cache"], preview, dict(os.environ, GOCACHE=str(root)))


def cache_objects(root, prefix=""):
    # sccache uses hex shards, followed by the full digest. The preprocessor
    # cache uses an additional shard on some versions. Preserve unrelated
    # entries even if SCCACHE_DIR was pointed at a shared directory.
    for path in root.iterdir():
        if path.is_symlink():
            continue
        if len(prefix) < 3 and re.fullmatch("[a-f0-9]", path.name) and path.is_dir():
            yield from cache_objects(path, prefix + path.name)
        elif len(prefix) >= 2 and path.name.startswith(prefix) and re.fullmatch("[0-9a-f]{16,128}", path.name):
            st = path.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                yield path, st


def compiler_cache(preview, aggressive, threshold):
    root = Path(os.environ.get("SCCACHE_DIR", Path.home() / "Library/Caches/Mozilla.sccache"))
    if not shutil.which("sccache") or not root.is_dir() or root.is_symlink():
        return
    if not root.is_absolute() or root == Path.home() or root in Path.home().parents:
        raise ValueError("invalid SCCACHE_DIR")
    root = root.resolve()
    entries = list(cache_objects(root))
    preprocessor = root / "preprocessor"
    if preprocessor.is_dir() and not preprocessor.is_symlink():
        entries.extend(cache_objects(preprocessor))
    size = sum(st.st_blocks * 512 for _, st in entries)
    print(f"  sccache: {root} ({human(size)} in cached objects)")
    if not entries or (not aggressive and size < threshold * 1024 * 1024):
        event("kept", root, f"sccache below {threshold} MiB or empty", size)
        return
    if preview:
        event("would_remove", root, "sccache objects", size)
        return
    stop = subprocess.run(["sccache", "--stop-server"], capture_output=True)
    if stop.returncode and b"connection refused" not in (stop.stderr + stop.stdout).lower():
        raise RuntimeError("sccache server stop failed: " + os.fsdecode(stop.stderr).strip())
    removed = 0
    for path, st in entries:
        # A server restarted or a shard was replaced during our scan.
        if path.resolve() != path or not path.exists():
            continue
        now = path.lstat()
        if os.path.samestat(st, now) and st.st_mtime_ns == now.st_mtime_ns:
            path.unlink()
            removed += st.st_blocks * 512
    event("removed", root, "sccache objects", removed)


# Toolchains (#30). Keep sets are computed here; removal goes only through the
# manager's own uninstall command, and only with --aggressive.
TOOLCHAIN_RECENT_DAYS = 14
PIN_DEPTH = 4
PIN_SKIP = {".git", "target", "node_modules"}
RUST_PINS = ("rust-toolchain", "rust-toolchain.toml")
RUST_CHANNEL = r"(stable|beta|nightly|\d+\.\d+(?:\.\d+)?(?:-beta(?:\.\d+)?)?)(?:-(\d{4}-\d{2}-\d{2}))?"
RUST_HOST = r"[a-z0-9_]+-[a-z0-9_]+-[a-z0-9_]+(?:-[a-z0-9_]+)?"
RUST_INSTALLED = re.compile(RUST_CHANNEL + "-" + RUST_HOST)
RUST_SPEC = re.compile(RUST_CHANNEL + "(?:-" + RUST_HOST + ")?")
LEAN_SPEC = re.compile(r"[\w./+-]+(?::[\w./+-]+)?")


def registered_worktrees(projects):
    """Every worktree git registers for a workspace repository, and the
    repositories whose list could not be read."""
    env = os.environ.copy()
    worktrees, unreadable = [], []
    try:
        for key in repo_environment_keys():
            env.pop(key, None)
    except (OSError, subprocess.SubprocessError):
        return [], ["git rev-parse --local-env-vars"]
    for project in projects:
        if not os.path.lexists(project / ".git"):
            continue
        try:
            out = subprocess.run(["git", "--no-optional-locks", "-C", str(project), "worktree", "list", "--porcelain"],
                                 capture_output=True, check=True, env=env, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            unreadable.append(f"git worktree list in {project}")
            continue
        worktrees.extend(Path(line[9:]) for line in os.fsdecode(out).splitlines() if line.startswith("worktree "))
    return worktrees, unreadable


def pin_files(roots, names, walk=True):
    """Pin files in each root and its ancestors, which the managers also
    consult, and with walk, below it to depth 4 (skipping .git, target and
    node_modules). Returns the files and the directories that could not be listed."""
    found, unreadable = {}, []
    for root in roots:
        for parent in (root, *root.parents):
            for name in names:
                if (parent / name).is_file():
                    found.setdefault(parent / name, None)
        if not walk or not root.is_dir() or root.is_symlink():
            continue
        todo = [(root, 1)]
        while todo:
            directory, depth = todo.pop()
            try:
                with os.scandir(directory) as entries:
                    children = list(entries)
            except OSError:
                unreadable.append(str(directory))
                continue
            for child in children:
                if child.name in names and child.is_file():
                    found.setdefault(Path(child.path), None)
                elif depth < PIN_DEPTH and child.name not in PIN_SKIP and child.is_dir(follow_symlinks=False):
                    todo.append((Path(child.path), depth + 1))
    return sorted(found), unreadable


def lean_pin(path):
    """The version a lean-toolchain file names; '' for a floating channel."""
    lines = [line.strip() for line in path.read_text().splitlines() if line.strip()]
    if len(lines) != 1 or not LEAN_SPEC.fullmatch(lines[0]):
        raise ValueError("not a toolchain name")
    version = lines[0].rpartition(":")[2].lstrip("v")
    return version if re.search(r"\d", version) else ""


def rust_pin(path):
    """The channel (or toolchain path) a rust-toolchain file selects, or None."""
    text = path.read_text()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if path.name == "rust-toolchain" and len(lines) == 1 and "=" not in lines[0] and not lines[0].startswith("["):
        return lines[0]
    table = toml_reader(path).loads(text).get("toolchain")
    if not isinstance(table, dict):
        raise ValueError("no [toolchain] table")
    for key in ("channel", "path"):
        value = table.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{key} is not a string")
    if table.get("path"):
        return str((path.parent / table["path"]).resolve())
    return table.get("channel")


def rust_matches(spec, entry):
    """A pin keeps an installed toolchain by prefix: '1.75' keeps 1.75 and
    1.75.*, a dated nightly keeps that date only, 'nightly' the undated one."""
    if spec == entry.name or (spec.startswith("/") and Path(spec).resolve() == entry.resolve()):
        return True
    pin, installed = RUST_SPEC.fullmatch(spec), RUST_INSTALLED.fullmatch(entry.name)
    if not pin or not installed:
        return False
    (channel, date), (have, have_date) = pin.groups(), installed.groups()
    if date or channel in ("stable", "beta", "nightly"):
        return channel == have and date == have_date
    return have == channel or have.startswith((channel + ".", channel + "-"))


def installed_recently(entry, now):
    st = entry.lstat()
    installed = max(getattr(st, "st_birthtime", st.st_ctime), st.st_mtime)
    return now - installed < TOOLCHAIN_RECENT_DAYS * 86400


def toolchain_dir(variable, default):
    home = Path(os.environ.get(variable) or default)
    if not home.is_absolute():
        raise ValueError(f"{variable} must be an absolute path")
    toolchains = home / "toolchains"
    if not toolchains.is_dir() or toolchains.is_symlink():
        return home, []
    return home, sorted(p for p in toolchains.iterdir() if p.is_symlink() or p.is_dir())


def elan_plan(roots, incomplete, now):
    """(entry, keep reason or None, uninstall name) for each elan toolchain."""
    home, entries = toolchain_dir("ELAN_HOME", Path.home() / ".elan")
    if not entries or not shutil.which("elan"):
        return []
    problems = list(incomplete)
    unused = {}
    # gc only ever runs against a disposable mirror of the metadata.
    try:
        names = json.loads(query_toolchains("elan", home, ["toolchain", "gc", "--json"]) or "")["unused_toolchains"]
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError
        unused = {name.replace("/", "--").replace(":", "---"): name for name in names if ".." not in name}
    except (KeyError, TypeError, ValueError):
        problems.append(f"elan toolchain gc --json (mirror of {home})")
    files, unreadable = pin_files(roots, ("lean-toolchain",))
    files += pin_files([Path.cwd()], ("lean-toolchain",), walk=False)[0]
    problems.extend(unreadable)
    pins = []
    for path in files:
        try:
            pins.append((lean_pin(path), path))
        except (OSError, ValueError, UnicodeDecodeError):
            problems.append(str(path))
    plan = []
    for entry in entries:
        name = unused.get(entry.name)
        version = (name or "").rpartition(":")[2].lstrip("v")
        pinned = [path for pin, path in pins if pin in ("", version)]
        if problems:
            keep = f"keep set incomplete: {problems[0]}"
        elif entry.is_symlink():
            keep = "custom (linked toolchain)"
        elif name is None:
            keep = "in use (elan toolchain gc)"
        elif pinned:
            keep = f"pinned by {pinned[0]}"
        elif installed_recently(entry, now):
            keep = "recently installed"
        else:
            keep = None
        plan.append((entry, keep, name))
    return plan


def rustup_plan(roots, incomplete, now):
    """(entry, keep reason or None, uninstall name) for each rustup toolchain."""
    home, entries = toolchain_dir("RUSTUP_HOME", Path.home() / ".rustup")
    if not entries or not shutil.which("rustup"):
        return []
    problems = list(incomplete)
    keeps = []
    settings = home / "settings.toml"
    try:
        data = toml_reader(settings).loads(settings.read_text())
        if data.get("default_toolchain") is not None:
            keeps.append((str(data["default_toolchain"]), "default"))
        for directory, name in data.get("overrides", {}).items():
            keeps.append((str(name), f"override for {directory}"))
    except (OSError, ValueError, TypeError, AttributeError, UnicodeDecodeError):
        problems.append(str(settings))
    if os.environ.get("RUSTUP_TOOLCHAIN"):
        keeps.append((os.environ["RUSTUP_TOOLCHAIN"], "RUSTUP_TOOLCHAIN"))
    files, unreadable = pin_files(roots, RUST_PINS)
    active, _ = pin_files([Path.cwd()], RUST_PINS, walk=False)
    problems.extend(unreadable)
    for path in active + files:
        try:
            channel = rust_pin(path)
        except (OSError, ValueError, UnicodeDecodeError):
            problems.append(str(path))
            continue
        if channel:
            keeps.append((channel, f"active (pinned by {path})" if path in active else f"pinned by {path}"))
    plan = []
    for entry in entries:
        reasons = [reason for spec, reason in keeps if rust_matches(spec, entry)]
        if problems:
            keep = f"keep set incomplete: {problems[0]}"
        elif entry.is_symlink() or not RUST_INSTALLED.fullmatch(entry.name):
            keep = "custom (linked or non-standard name)"
        elif reasons:
            keep = reasons[0]
        elif installed_recently(entry, now):
            keep = "recently installed"
        else:
            keep = None
        plan.append((entry, keep, entry.name))
    return plan


def uninstall_toolchains(manager, plan, preview, aggressive, processes, now):
    reclaimable = freed = 0
    command = [manager, "toolchain", "uninstall"]
    env = {k: v for k, v in os.environ.items() if k not in ("RUSTUP_TOOLCHAIN", "ELAN_TOOLCHAIN")}
    for entry, keep, name in plan:
        if keep:
            event("kept", entry, keep)
            continue
        size = footprint(entry, now)[0]
        if not aggressive:
            reclaimable += size
            event("kept", entry, "needs --aggressive", size)
            continue
        try:
            busy = processes.busy(entry)
        except OSError as exc:
            busy = f"open handles unknown: {exc}"
        if busy:
            event("kept", entry, busy, size)
        elif preview:
            reclaimable += size
            event("would_remove", entry, " ".join(command + [name]), size)
        else:
            try:
                result = subprocess.run(command + [name], cwd="/", env=env, capture_output=True, timeout=600)
                error = os.fsdecode(result.stderr).strip() if result.returncode else ""
            except (OSError, subprocess.SubprocessError) as exc:
                error = str(exc)
            if not error and os.path.lexists(entry):
                error = "directory still present after uninstall"
            if error:
                event("failed", entry, f"{' '.join(command + [name])}: {error}")
            else:
                freed += size
                event("removed", entry, " ".join(command + [name]), size)
    if plan:
        total = f"{human(freed)} freed" if not preview and aggressive else f"{human(reclaimable)} reclaimable"
        hint = "" if aggressive else " with --aggressive"
        print(f"  {manager}: {len(plan)} toolchains, {total}{hint}")


def toolchains(preview, aggressive, projects, processes):
    if not projects:
        event("skipped", "toolchains", "needs the whole workspace; scoped runs and runs without a workspace skip it")
        return
    now = time.time()
    worktrees, incomplete = registered_worktrees(projects)
    roots = list(dict.fromkeys(list(projects) + worktrees))
    for manager, plan in (("elan", elan_plan), ("rustup", rustup_plan)):
        uninstall_toolchains(manager, plan(roots, incomplete, now), preview, aggressive, processes, now)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["check", "clean"], required=True)
    parser.add_argument("--aggressive", action="store_true")
    parser.add_argument("projects", nargs="*", type=Path, help="workspace projects; omitted in scoped runs")
    args = parser.parse_args()
    preview = args.mode == "check"
    processes = ProcessSnapshot()
    try:
        tmp_days = option("CLEAN_TMP_AGE_DAYS", 7)
        session_days = option("CLEAN_SESSION_AGE_DAYS", 3)
        scratch_days = option("CLEAN_SCRATCH_AGE_DAYS", 7)
        npx_days = option("CLEAN_NPX_AGE_DAYS", 7)
        threshold = option("CLEAN_SCCACHE_MIN_MIB", 1024)
    except ValueError as exc:
        event("failed", "configuration", str(exc))
        return 1

    failures = 0
    for name, run, arguments in (
        ("npm caches", npm_caches, (preview, processes, npx_days)),
        ("Go build cache", go_cache, (preview,)),
        ("sccache", compiler_cache, (preview, args.aggressive, threshold)),
        ("Scratch directories", scratch_areas, (preview, processes, tmp_days, session_days, scratch_days)),
        ("Toolchains", toolchains, (preview, args.aggressive, args.projects, processes)),
    ):
        print(styled(name, "step"), flush=True)
        try:
            run(*arguments)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            event("failed", name, str(exc))
            failures += 1
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
