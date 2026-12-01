"""Read-only diagnostics for the macOS system phase."""
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections import defaultdict

from terminal import styled

GIB = 1024 ** 3
DAY = 86400


def human(size):
    if size >= GIB:
        return f"{size / GIB:.1f} GiB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.1f} MiB"
    return f"{size / 1024:.1f} KiB"


def disk_floor():
    value = os.environ.get("CLEAN_LOW_DISK_GIB", "30")
    if not value.isascii() or not value.isdigit() or len(value) > 9:
        raise ValueError("CLEAN_LOW_DISK_GIB must be a nonnegative integer")
    return int(value) * GIB


def query(argv, timeout=10, env=None):
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=timeout, check=True, env=env)
        return os.fsdecode(result.stdout).rstrip("\n")
    except (OSError, subprocess.SubprocessError):
        return None


def elapsed(value):
    days, _, clock = value.rpartition("-")
    seconds = 0
    for part in clock.split(":"):
        seconds = seconds * 60 + int(part)
    return int(days or 0) * DAY + seconds


def memory_report():
    print("\n" + styled("Memory", "heading"), flush=True)
    swap = query(["sysctl", "-n", "vm.swapusage"])
    print(f"  Swap: {swap or 'unavailable'}")
    pressure = query(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
    levels = {"1": "normal", "2": "warning", "4": "critical"}
    print(f"  Memory pressure: {levels.get(pressure, pressure or 'unavailable')}")
    snapshot = query(["ps", "-axww", "-o", "pid=,etime=,rss=,comm="])
    if snapshot is None:
        print("  Process snapshot unavailable")
        return
    processes = []
    groups = defaultdict(list)
    for line in snapshot.splitlines():
        try:
            pid, age, rss, exe = line.strip().split(None, 3)
            proc = (int(rss) * 1024, elapsed(age), age, pid, exe)
        except ValueError:
            continue
        groups[exe].append(proc)
        processes.append(proc)
    print("  Executables with more than 50 processes (combined RSS and oldest elapsed time)")
    for exe, group in sorted(groups.items(), key=lambda entry: -len(entry[1])):
        if len(group) > 50:
            oldest = max(group, key=lambda proc: proc[1])[2]
            print(f"    {len(group)} × {exe}  {human(sum(p[0] for p in group))}  {oldest}")
    print("  Processes running temporary executables for over 6h (PID, RSS, elapsed, executable)")
    for rss, seconds, age, pid, exe in processes:
        if seconds > 6 * 3600 and exe.startswith(("/tmp/", "/private/tmp/")):
            print(f"    {pid}  {human(rss)}  {age}  {exe}")
    print("  Top five processes by RSS (PID, RSS, executable)")
    for rss, _, _, pid, exe in sorted(processes, reverse=True)[:5]:
        print(f"    {pid}  {human(rss)}  {exe}")


def footprint(path, now):
    """Count allocated bytes once per inode, and age regular files by mtime."""
    size = old30 = old90 = 0
    newest = None
    incomplete = False
    hardlinks = set()
    todo = [os.fspath(path)]
    while todo:
        entry = todo.pop()
        try:
            st = os.lstat(entry)
            newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                key = (st.st_dev, st.st_ino)
                if key in hardlinks:
                    continue
                hardlinks.add(key)
            size += st.st_blocks * 512
            if stat.S_ISDIR(st.st_mode):
                with os.scandir(entry) as children:
                    todo.extend(child.path for child in children)
            elif stat.S_ISREG(st.st_mode):
                age = now - st.st_mtime
                old30 += age > 30 * DAY
                old90 += age > 90 * DAY
        except OSError:
            incomplete = True
    return size, newest, old30, old90, incomplete


def references(home, projects, strict=False):
    """Only inspect configuration, binary symlinks and runtime overrides.
    With strict, a config that exists but cannot be read raises OSError."""
    configs = [home / ".loom/config.json", home / ".loom/fleet.json",
               home / ".config/loom/config.json"]
    defaults = os.environ.get("LOOM_CONFIG_DEFAULTS_FILE", home / ".local/share/loom/config/defaults.json")
    if defaults:
        configs.append(Path(defaults))
    for project in projects:
        configs.extend(project / name for name in (
            ".loom/config.json", ".loom-project/project.json", ".loom-local/local.json",
            ".loom-local/fleet-repo.json",
            "loom.toml", ".loom.toml"))
    parts = []
    for p in configs:
        if strict:
            text = read_config_strict(p)
            if text is not None:
                parts.append(text)
            continue
        if p.is_file():
            try:
                parts.append(p.read_text(errors="replace"))
            except OSError:
                pass
    parts.extend(f"{key}={value}" for key, value in os.environ.items()
                 if key.startswith("LOOM_") and key.endswith(("_BIN", "_VERSION")))
    return "\n".join(parts)


def read_config_strict(path):
    """Return the text of a config, or None only when it has no directory
    entry at all. Anything else that cannot be read as a UTF-8 regular file (a
    dangling symlink, a directory, a FIFO, socket or device, an unreadable
    parent, a read error or undecodable content) raises OSError."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path}: not a regular file")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        return b"".join(chunks).decode()
    except UnicodeDecodeError as exc:
        raise OSError(f"{path}: not UTF-8 ({exc.reason})") from None


def runtime_referenced(directory, configs):
    tool, _, version = directory.name.rpartition("-")
    binary = shutil.which(tool)
    if binary and directory in Path(binary).resolve().parents:
        return True
    # Require a full version to avoid opencode-1.2 matching opencode-1.20,
    # and a whole name or key so that opencode-* or opencode_version never
    # counts for code. LOOM_<TOOL>_VERSION is the one prefixed key form.
    if re.search(r"(?<![\w.+-])" + re.escape(directory.name) + r"(?![\w.+-])", configs):
        return True
    return bool(re.search(r'(?i)["\']?(?:(?<![\w.+-])|(?<=LOOM_))' + re.escape(tool) +
                          r'[_-]?version["\']?\s*[:=]\s*["\']?' +
                          re.escape(version) + r'(?![\w.+-])', configs))


# Versioned tool installs: roots holding <tool>-<version> directories, the
# idle period before an unreferenced version may go, and the per-version user
# state that removal keeps (everything in xdg/ except these two).
VERSIONED_ROOTS = (".loom/opt",)
INSTALL_IDLE_DAYS = 30
INSTALL_XDG_REMOVED = ("bin", "cache")
INSTALL_VERSION = re.compile(r"(\d+(?:\.\d+)+)([0-9A-Za-z.+_]*)")


def install_name(name):
    """Split <tool>-<version>; the version must start with digits.digits."""
    tool, sep, version = name.rpartition("-")
    if sep and tool and INSTALL_VERSION.fullmatch(version):
        return tool, version
    return None


def version_order(a, b):
    """Compare numerically per component (1.10 > 1.9). Return -1, 0 or 1, or
    None when the order is unknown (a suffix, or 1.2 against 1.2.0)."""
    ma, mb = INSTALL_VERSION.fullmatch(a), INSTALL_VERSION.fullmatch(b)
    if not ma or not mb:
        return None
    x = [int(n) for n in ma[1].split(".")]
    y = [int(n) for n in mb[1].split(".")]
    width = max(len(x), len(y))
    x += [0] * (width - len(x))
    y += [0] * (width - len(y))
    if x != y:
        return -1 if x < y else 1
    return 0 if a == b else None


def install_parts(path):
    """Split a version directory into the parts removal deletes (the install
    and xdg/bin, xdg/cache) and the parts it keeps (the rest of xdg/, which
    holds the tool's data and state). Return (removed, kept, reason)."""
    removed, kept = [], []
    with os.scandir(path) as children:
        entries = sorted(children, key=lambda entry: entry.name)
    for child in entries:
        if child.name != "xdg":
            removed.append(Path(child.path))
        elif not child.is_dir(follow_symlinks=False):
            return [], [], "xdg is not a real directory"
        else:
            with os.scandir(child.path) as xdg:
                for entry in sorted(xdg, key=lambda entry: entry.name):
                    (removed if entry.name in INSTALL_XDG_REMOVED else kept).append(Path(entry.path))
    return removed, kept, ""


def install_measure(paths, device, uid):
    """Allocated bytes (once per inode) and newest mtime under paths, without
    following links. Raise OSError on a partial scan; return a reason for an
    entry with another owner or on another filesystem."""
    size = 0
    newest = None
    hardlinks = set()
    todo = [os.fspath(p) for p in paths]
    while todo:
        entry = todo.pop()
        st = os.lstat(entry)
        newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
        if st.st_uid != uid or st.st_dev != device:
            return size, newest, "other owner or mounted filesystem inside"
        if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
            if (st.st_dev, st.st_ino) in hardlinks:
                continue
            hardlinks.add((st.st_dev, st.st_ino))
        size += st.st_blocks * 512
        if stat.S_ISDIR(st.st_mode):
            with os.scandir(entry) as children:
                todo.extend(child.path for child in children)
    return size, newest, ""


def install_inspect(path, device, busy, now):
    """Rules 7 and 8 plus the owner/device walk, shared by the plan and the
    live re-check. Return (reason, removed parts, removed bytes, kept bytes)."""
    uid = os.getuid()
    try:
        removed, kept, reason = install_parts(path)
        if reason:
            return reason, [], 0, 0
        size, newest, reason = install_measure(removed, device, uid)
        kept_size, kept_newest, kept_reason = install_measure(kept, device, uid)
        if not reason:
            reason = kept_reason
        # The version directory and xdg/ themselves count as activity.
        for entry in (path, path / "xdg"):
            if entry.is_dir() and not entry.is_symlink():
                newest = max(n for n in (newest, kept_newest, entry.lstat().st_mtime) if n is not None)
    except OSError as exc:
        return f"partial scan: {exc}", [], 0, 0
    if reason:
        return reason, [], size, kept_size
    if not removed:
        return "", [], 0, kept_size
    if newest is None or newest >= now - INSTALL_IDLE_DAYS * DAY:
        return f"activity in the last {INSTALL_IDLE_DAYS} days", [], size, kept_size
    if busy:
        try:
            # lsof reports real paths and a command line may name either
            # spelling, so check the path as given and fully resolved.
            for spelling in dict.fromkeys((Path(path), Path(os.path.realpath(path)))):
                reason = busy(spelling)
                if reason:
                    break
        except OSError as exc:
            reason = f"process inspection unavailable: {exc}"
    return reason, removed, size, kept_size


def plan_versioned_installs(home, projects, aggressive, busy=None, now=None):
    """Classify every child of the versioned-install roots. Return a list of
    (path, identity, status, reason, bytes) with status "kept" or "remove".
    Without busy (the report), open handles are not checked."""
    now = time.time() if now is None else now
    uid = os.getuid()
    plan = []
    for relative in VERSIONED_ROOTS:
        root = home / relative
        try:
            root_st = root.lstat()
            if not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid != uid:
                plan.append((root, None, "kept", "root is not a real directory owned by you", 0))
                continue
            children = sorted(root.iterdir())
        except FileNotFoundError:
            continue
        except OSError as exc:
            plan.append((root, None, "kept", f"root unreadable: {exc}", 0))
            continue
        try:
            configs = references(home, projects, strict=True)
        except OSError as exc:
            plan.extend((child, None, "kept", f"Loom config unreadable, nothing removed: {exc}", 0)
                        for child in children)
            continue
        resolved = root.resolve()
        # A referenced version-shaped symlink (tool-1.2 -> tool-1.2.5) keeps
        # its target in this root. That is its only effect: it never counts as
        # a referenced version, so it cannot make another version removable.
        aliases = defaultdict(list)
        for child in children:
            if child.is_symlink() and install_name(child.name) and \
                    runtime_referenced(resolved / child.name, configs):
                target = Path(os.path.realpath(child))
                if target.parent == resolved:
                    aliases[target.name].append(child.name)
        tools = defaultdict(list)
        for child in children:
            try:
                identity = child.lstat()
            except OSError as exc:
                plan.append((child, None, "kept", f"inspection unavailable: {exc}", 0))
                continue
            parsed = install_name(child.name)
            if not stat.S_ISDIR(identity.st_mode):
                reason = "not a real directory"
            elif identity.st_uid != uid:
                reason = "different owner"
            elif identity.st_dev != root_st.st_dev:
                reason = "mounted filesystem"
            elif not parsed:
                reason = "name is not <tool>-<version>"
            else:
                referenced = runtime_referenced(resolved / child.name, configs)
                tools[parsed[0]].append((child, identity, parsed[1], referenced))
                continue
            plan.append((child, identity, "kept", reason, 0))
        for tool, versions in sorted(tools.items()):
            current = [version for _, _, version, referenced in versions if referenced]
            lower = []
            for child, identity, version, referenced in versions:
                orders = [version_order(version, ref) for ref in current]
                if referenced:
                    reason = "referenced version"
                elif child.name in aliases:
                    reason = f"referenced through {', '.join(aliases[child.name])}"
                elif not current:
                    reason = f"no referenced version of {tool} found"
                elif None in orders:
                    reason = f"cannot order {version} against referenced {', '.join(current)}"
                elif any(order != -1 for order in orders):
                    reason = f"newer than referenced {', '.join(current)} (may be a staged upgrade)"
                else:
                    try:
                        removed, kept, reason = install_parts(child)
                    except OSError as exc:
                        removed, reason = [None], f"partial scan: {exc}"
                    if not reason and not removed:
                        # Left by an earlier removal: only the kept user state
                        # remains. Report it as kept; it is never a candidate.
                        try:
                            size = install_measure(kept, identity.st_dev, uid)[0]
                        except OSError:
                            size = 0
                        plan.append((child, identity, "kept",
                                     "install already removed; xdg data and state kept", size))
                        continue
                    if not reason:
                        lower.append((child, identity, version))
                        continue
                plan.append((child, identity, "kept", reason, 0))
            for child, identity, version in lower:
                if not aggressive and not any(version_order(version, other) == -1 for _, _, other in lower):
                    plan.append((child, identity, "kept", "rollback copy (removed only with --aggressive)", 0))
                    continue
                reason, removed, size, kept_size = install_inspect(child, root_st.st_dev, busy, now)
                if reason:
                    plan.append((child, identity, "kept", reason, size))
                else:
                    plan.append((child, identity, "remove",
                                 f"unreferenced {tool} {version}, idle; keeps xdg data and state ({human(kept_size)})",
                                 size))
    return plan


def install_notes(home, projects):
    """What the system sweep does with each version directory, by name."""
    notes = {}
    for path, _, status, reason, _ in plan_versioned_installs(home, projects, False):
        notes[path.name] = ("system sweep removes the install unless it is in use" if status == "remove"
                            else "system sweep keeps it: " + reason)
    return notes


def date_text(timestamp):
    if timestamp is None:
        return "unknown"
    return datetime.datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def query_toolchains(manager, home, command):
    """Query a disposable copy of manager metadata. Both CLIs write settings
    on first use, even for inventory commands. Binaries are unnecessary."""
    if not shutil.which(manager):
        return None
    try:
        with tempfile.TemporaryDirectory() as tmp:
            mirror = Path(tmp) / manager
            inventory = mirror / "toolchains"
            inventory.mkdir(parents=True)
            for entry in (home / "toolchains").iterdir():
                if entry.is_dir() and not entry.is_symlink():
                    (inventory / entry.name).mkdir()
            for name in ("settings.toml", "known-projects"):
                if (home / name).is_file():
                    shutil.copyfile(home / name, mirror / name)
            env = dict(os.environ, HOME=tmp, CARGO_HOME=str(Path(tmp) / "cargo"))
            env[manager.upper() + "_HOME"] = str(mirror)
            return query([manager, *command], env=env)
    except OSError:
        return None


# Retention hints: one line under a large agent-history store saying how it
# can be pruned. Only ~/.codex/sessions has a clean setting ([retention]).
HINT_MIN = GIB


def retention_hint(home, path, size, codex_days=None):
    if size < HINT_MIN:
        return None
    if path == home / ".codex/sessions":
        if codex_days:
            return None
        return ("Opt in to pruning old rollout files with [retention] "
                "codex_sessions_days in clean's config file (off by default)")
    if path == home / ".claude/projects":
        return ("Claude Code prunes its own transcripts: set cleanupPeriodDays in "
                "~/.claude/settings.json (clean does not prune this store)")
    if path.parent == home / ".codex" and path.name.startswith("thread_history_"):
        return "Report only: clean never modifies another application's SQLite database"
    if path.parent == home / ".local/state":
        return "Report only: clean has no retention setting for application state"
    return None


def tool_homes(home, projects, codex_days=None):
    now = time.time()
    elan = Path(os.environ.get("ELAN_HOME", home / ".elan"))
    rust = Path(os.environ.get("RUSTUP_HOME", home / ".rustup")) / "toolchains"
    paths = [home / ".codex/sessions", home / ".claude/projects", elan, rust]
    paths.extend((home / ".codex").glob("thread_history_*.sqlite"))
    paths.extend((home / ".local/state").glob("*"))
    runtimes = list((home / ".loom/opt").glob("*-*/xdg"))
    paths.extend(runtimes)
    configs = references(home, projects) if runtimes else ""
    notes = install_notes(home, projects) if runtimes else {}
    print("\n" + styled("Large tool homes", "heading") + " (allocated size, newest mtime, files older than 30 / 90 days)", flush=True)
    rows = [(footprint(p, now), p) for p in paths if p.exists()]
    for (size, newest, old30, old90, incomplete), path in sorted(
            rows, key=lambda row: row[0][0], reverse=True):
        suffix = " (partial scan)" if incomplete else ""
        if path in runtimes and not runtime_referenced(path.parent, configs):
            note = notes.get(path.parent.name) if path.parent.parent == home / ".loom/opt" else None
            if note and note.startswith("system sweep keeps it: referenced through "):
                suffix += f" ({note})"
            else:
                suffix += " (no reference found in scanned Loom configs or active binary path" + (f"; {note})" if note else ")")
        print(f"  {human(size):>11}  {date_text(newest)}  {old30}/{old90}  {path}{suffix}")
        hint = retention_hint(home, path, size, codex_days)
        if hint:
            print(f"    {hint}")
        if path == elan or path == rust:
            if path == elan:
                cmd = "elan toolchain gc"
                result = query_toolchains("elan", elan, ["toolchain", "gc", "--json"])
                try:
                    names = json.loads(result or "{}")["unused_toolchains"]
                    candidates = [elan / "toolchains" / name.replace("/", "--").replace(":", "---")
                                  for name in names if isinstance(name, str) and ".." not in name]
                except (KeyError, TypeError, ValueError):
                    candidates = None
                label = "estimated reclaimable"
            else:
                cmd = "rustup toolchain list -v"
                result = query_toolchains("rustup", rust.parent, ["toolchain", "list", "-v"])
                # Local overrides outside this workspace may still use these.
                candidates = None if result is None else [
                    rust / line.split()[0] for line in result.splitlines()
                    if line.strip() and "(active" not in line and "(default" not in line
                    and "/" not in line.split()[0] and line.split()[0] not in (".", "..")]
                label = "outside the active/default toolchains; verify project pins"
            estimate = "estimate unavailable" if candidates is None else (
                f"{human(sum(footprint(p, now)[0] for p in candidates))} {label}")
            print(f"    Review with `{cmd}` ({estimate})")
    if not rows:
        print("  No known tool homes found")


def known_images(folder):
    for pattern in ("Docker.raw", "data/Docker.raw", "*/data/Docker.raw", "vms/*/data/Docker.raw"):
        yield from folder.glob(pattern)


def docker_report(home, floor):
    default = home / "Library/Containers/com.docker.docker/Data/vms"
    settings = home / "Library/Group Containers/group.com.docker/settings-store.json"
    if not default.exists() and not settings.exists() and not shutil.which("docker"):
        return
    print("\n" + styled("Docker Desktop storage", "heading"), flush=True)
    folder = default
    certain = True
    if settings.exists():
        try:
            config = json.loads(settings.read_text())
            value = config.get("DataFolder") or config.get("dataFolder")
            if value:
                folder = Path(value).expanduser()
                if not folder.is_absolute():
                    raise ValueError("relative DataFolder")
        except (OSError, ValueError, AttributeError, TypeError):
            print("  Docker Desktop settings unreadable; configured data folder unknown")
            folder = default
            certain = False
    folder = folder.resolve()
    current = set(path.resolve() for path in known_images(folder) if path.is_file())
    found = {path.resolve() for path in known_images(default) if path.is_file()}
    indexed = query(["mdfind", "-0", 'kMDItemFSName == "Docker.raw"'])
    if indexed:
        found.update(Path(name).resolve() for name in indexed.split("\0") if name)
    for root in os.environ.get("CLEAN_DOCKER_SEARCH_ROOTS", "").split(os.pathsep):
        if root and Path(root).is_absolute():
            found.update(p.resolve() for p in Path(root).rglob("Docker.raw"))
    print(f"  Data folder: {folder}")
    if not shutil.which("docker"):
        print("  Docker CLI unavailable. Check free space here before starting Docker Desktop.")
    for path in sorted(current | found):
        try:
            st = path.stat()
        except OSError:
            continue
        if path.name != "Docker.raw" or not stat.S_ISREG(st.st_mode):
            continue
        inside = path in current or folder in path.parents
        kind = "Current" if inside and certain else "Outside current data folder" if certain else "Found"
        print(f"  {kind}: {path}  {human(st.st_blocks * 512)} allocated  modified {date_text(st.st_mtime)}")
    if not current:
        print("  No disk image found in the usual Docker Desktop layouts in the data folder")
    # If a custom volume disappeared, measuring the nearest existing ancestor
    # could instead report free space on the boot volume.
    try:
        free = shutil.disk_usage(folder).free
        print(f"  Data volume free: {human(free)}")
        if free < floor:
            print(f"  {styled('LOW DISK', 'skipped')}: below {human(floor)} on {folder}")
    except OSError:
        print(f"  Volume free space unavailable for {folder}")


if __name__ == "__main__":
    home = Path.home()
    try:
        floor = disk_floor()
    except ValueError as err:
        sys.exit(str(err))
    args = sys.argv[1:]
    codex_days = None
    if args[:1] == ["--codex-sessions-days"]:
        codex_days, args = args[1], args[2:]
    memory_report()
    tool_homes(home, [Path(p) for p in args], codex_days)
    docker_report(home, floor)
