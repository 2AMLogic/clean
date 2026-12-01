"""Read clean's optional config file and resolve every setting it covers.

Usage: config.py load|show|check [--config FILE]
       config.py projects DIR...

Precedence per key: flag > environment > config file > built-in default.
An empty environment variable counts as unset. `load` prints one record per
line, KEY<TAB>SOURCE<TAB>VALUE, for cleanup.sh; list keys repeat the line once
per element; the cache and scratch sweep's settings, [retention] keys and the
home scratch settings appear only when the file sets them. Values never contain control characters, so lines are safe to
split on tab. `show` prints a human-readable table; `check` only validates. `projects`
checks the directories named by --project or CLEAN_PROJECTS and prints nothing.
Every error is printed as "clean: <file>: <message>" and exits with status 2,
before cleanup.sh has touched anything.
"""
import difflib
import os
import re
import stat
import sys
import unicodedata

# Keys this version understands. A key unknown here is an error even if a
# newer clean would accept it: an old clean must never ignore a setting.
THRESHOLDS = (
    # (key, environment variable, default, output name)
    ("venv_days", "CLEAN_VENV_AGE_DAYS", 7, "VENV_AGE_DAYS"),
    ("pycache_days", "CLEAN_PYCACHE_AGE_DAYS", 14, "PYCACHE_AGE_DAYS"),
    ("target_days", "CLEAN_TARGET_AGE_DAYS", 7, "TARGET_AGE_DAYS"),
    ("node_modules_days", "CLEAN_NODE_MODULES_AGE_DAYS", 7, "NODE_MODULES_AGE_DAYS"),
    ("worktree_days", "CLEAN_WORKTREE_AGE_DAYS", 14, "WORKTREE_AGE_DAYS"),
    ("lake_days", "CLEAN_LAKE_AGE_DAYS", 7, "LAKE_AGE_DAYS"),
    ("tmp_clone_hours", "CLEAN_TMP_AGE_HOURS", 1, "TMP_AGE_HOURS"),
)
# Settings of the cache and scratch sweep (scripts/system_sweep.py and
# scratch.py), which read only their environment variables. A value from the
# file is exported by cleanup.sh as that variable; an environment value or a
# default is left alone, so the helpers see exactly what they saw before.
SWEEP_LIMITS = (
    # (table, key, environment variable, default, output name)
    ("scratch", "tmp_days", "CLEAN_TMP_AGE_DAYS", 7, "SCRATCH_TMP_DAYS"),
    ("scratch", "session_days", "CLEAN_SESSION_AGE_DAYS", 3, "SCRATCH_SESSION_DAYS"),
    ("scratch", "scratch_days", "CLEAN_SCRATCH_AGE_DAYS", 7, "SCRATCH_SCRATCH_DAYS"),
    ("scratch", "npx_days", "CLEAN_NPX_AGE_DAYS", 7, "SCRATCH_NPX_DAYS"),
    ("thresholds", "sccache_min_mib", "CLEAN_SCCACHE_MIN_MIB", 1024, "SCCACHE_MIN_MIB"),
)
SWEEP_LIMIT_MAX = 1000000  # Same range as option() in scripts/scratch.py.
SCHEMA = {
    "workspace": ("dirs", "keep_projects"),
    "thresholds": tuple(key for key, _, _, _ in THRESHOLDS) + ("sccache_min_mib",
                                                               "home_scratch_days"),
    "scratch": ("roots", "pattern") + tuple(
        key for table, key, _, _, _ in SWEEP_LIMITS if table == "scratch")
        + ("home_globs", "cache_globs"),
    "retention": ("codex_sessions_days",),
}
THRESHOLD_MAX = 99999
# Same rule and message as the check in cleanup.sh.
ENV_THRESHOLD = re.compile(r"[1-9][0-9]{0,4}")
ENV_THRESHOLD_ERROR = "age thresholds must be positive decimal integers (1–99999)"
AUTO_WORKSPACES = ("GitHub", "Projects", "repos", "src")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
CHECKOUT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


class ConfigError(ValueError):
    pass


def fail(path, message):
    raise ConfigError(f"clean: {path}: {message}" if path else f"clean: {message}")


def toml_reader(path):
    """tomllib needs Python 3.11; older system Pythons ship tomli inside pip."""
    try:
        import tomllib
        return tomllib
    except ImportError:
        pass
    try:
        import tomli
        return tomli
    except ImportError:
        pass
    try:
        from pip._vendor import tomli
        return tomli
    except ImportError:
        pass
    fail(path, "no TOML reader is available (tried tomllib, tomli and pip's vendored "
               "tomli); use Python 3.11 or later, or remove the config file")


def config_path(environ, flag):
    """Return (path, source). Explicit paths must exist; the default may not."""
    if flag is not None:
        return flag, "flag"
    if environ.get("CLEAN_CONFIG"):
        return environ["CLEAN_CONFIG"], "env"
    base = environ.get("XDG_CONFIG_HOME") or os.path.join(environ.get("HOME", ""), ".config")
    return os.path.join(base, "clean", "config.toml"), "default"


def read_file(path, explicit):
    """Return the parsed document, or None when the default file is absent."""
    if not os.path.lexists(path):
        if explicit:
            fail(path, "config file does not exist")
        return None
    if not os.path.isfile(path):
        fail(path, "config file is not a regular file")
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as err:
        fail(path, f"cannot read config file: {err.strerror or err}")
    reader = toml_reader(path)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        fail(path, "config file is not valid UTF-8")
    try:
        return reader.loads(text)
    except reader.TOMLDecodeError as err:
        fail(path, f"invalid TOML: {err}")


def suggestion(name, choices):
    match = difflib.get_close_matches(name, choices, n=1)
    return f" (did you mean '{match[0]}'?)" if match else ""


def check_names(path, doc):
    for table, value in doc.items():
        if table not in SCHEMA:
            kind = "table" if isinstance(value, dict) else "key"
            fail(path, f"unknown {kind} '{table}'{suggestion(table, list(SCHEMA))}")
        if not isinstance(value, dict):
            fail(path, f"'{table}' must be a table ([{table}])")
        for key in value:
            if key in SCHEMA[table]:
                continue
            hint = suggestion(key, SCHEMA[table])
            if not hint:
                home = [t for t, keys in SCHEMA.items() if key in keys]
                hint = f" (it belongs in [{home[0]}])" if home else ""
            fail(path, f"unknown key '{table}.{key}'{hint}")


def string_list(path, name, value):
    if not isinstance(value, list):
        fail(path, f"{name} must be a list of strings")
    for item in value:
        if not isinstance(item, str):
            fail(path, f"{name} must contain only strings (got {item!r})")
        if not item:
            fail(path, f"{name} must not contain an empty string")
        if CONTROL.search(item):
            fail(path, f"{name} entry {item!r} contains a control character")
    return value


def threshold(path, name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        fail(path, f"{name} must be an integer from 1 to {THRESHOLD_MAX} (got {value!r})")
    if not 1 <= value <= THRESHOLD_MAX:
        fail(path, f"{name} must be from 1 to {THRESHOLD_MAX} (got {value})")
    return value


def home_dir(environ):
    return environ.get("HOME") or os.path.expanduser("~")


# Workspace roots that must never be scanned, and their ancestors. Every
# decision below compares file identity (device and inode), never path text:
# macOS volumes are case-insensitive by default and the data volume is also
# reachable through /System/Volumes/Data, so one directory has many spellings.
SYSTEM_DENIED = ("/Users", "/Users/Shared", "/Volumes", "/System", "/System/Volumes/Data",
                 "/Library", "/Applications", "/usr", "/bin", "/sbin", "/etc", "/var", "/opt",
                 "/private", "/private/var", "/private/var/folders", "/private/etc", "/tmp",
                 "/private/tmp")
HOME_DENIED = ("Library", "Documents", "Desktop", "Downloads", "Pictures", "Movies", "Music",
               ".ssh", ".gnupg")
# Package-manager and toolchain locations (workspaces only, not --project).
# *_TOOL_DENIED: the path itself and its ancestors are refused; folders inside it
# such as /usr/local/src or ~/.local/src stay usable. *_TOOL_TREES: the path and
# everything inside it, at any depth, are refused. The variables relocate
# them: an absolute value of a TOOL_HOME_VARS variable is refused as itself,
# its ancestors and its contents; a TOOL_PREFIX_VARS value (which may be
# /usr/local) as itself and its ancestors.
SYSTEM_TOOL_DENIED = ("/usr/local",)
SYSTEM_TOOL_TREES = ("/opt/homebrew", "/usr/local/Cellar", "/usr/local/Caskroom",
                     "/usr/local/Homebrew", "/Library/Developer")
HOME_TOOL_DENIED = (".local",)
HOME_TOOL_TREES = (".config", ".cache", ".local/share", ".local/lib", ".local/state",
                   ".cargo", ".rustup", ".elan")
TOOL_HOME_VARS = ("CARGO_HOME", "RUSTUP_HOME", "ELAN_HOME", "HOMEBREW_CELLAR",
                  "HOMEBREW_REPOSITORY")
TOOL_PREFIX_VARS = ("HOMEBREW_PREFIX",)
TOOL_TREE = "a package-manager or toolchain tree"
MAX_DEPTH = 4096


def tool_homes(environ, names):
    """(path, label) for each relocated tool location named in the environment."""
    homes = []
    for var in names:
        value = (environ or {}).get(var, "")
        if os.path.isabs(value) and not CONTROL.search(value):
            path = os.path.normpath(value)
            homes.append((path, f"{path} ({var})"))
    return homes


def deny_rules(home, checkout=CHECKOUT, environ=None):
    """The workspace deny set for this home. Tests substitute fixture paths.

    denied: (path, label) - the candidate must not be the path or an ancestor.
    below: (path, min, max, label) - the candidate must not lie min to max
    levels below the path (max None: any depth). Paths that do not exist are
    skipped; every other failure to examine one rejects the candidate."""
    denied = [("/", "the filesystem root"), (home, "your home directory")]
    denied += [(p, p) for p in SYSTEM_DENIED + SYSTEM_TOOL_DENIED]
    denied += [(os.path.join(home, name), os.path.join(home, name))
               for name in HOME_DENIED + HOME_TOOL_DENIED]
    below = [(p, 1, 1, "a volume root") for p in ("/Volumes", "/mnt", "/media")]
    below += [(os.path.join(home, "Library"), 1, 1, "a folder of ~/Library"),
              ("/private/var/folders", 0, 3, "a per-user temporary or cache folder"),
              (checkout, 0, None, "clean's own checkout")]
    trees = [(p, p) for p in SYSTEM_TOOL_TREES]
    trees += [(os.path.join(home, name), os.path.join(home, name)) for name in HOME_TOOL_TREES]
    trees += tool_homes(environ, TOOL_HOME_VARS)
    denied += tool_homes(environ, TOOL_HOME_VARS + TOOL_PREFIX_VARS)
    below += [(p, 0, None, f"{label} or a folder inside it ({TOOL_TREE})") for p, label in trees]
    return {"denied": denied, "below": below, "mounts": True}


def lineage(path):
    """os.stat of path and of each physical parent up to the root. Raises OSError.

    Parents come from the symlink-free path, so each is the directory that
    ".." would reach; only their identities are compared, never their text.
    Nothing below path is looked up, so a protected folder such as
    ~/Documents is never entered (which could raise a privacy prompt)."""
    chain = [os.stat(path)]
    path = os.path.realpath(path)
    for _ in range(MAX_DEPTH):
        parent = os.path.dirname(path)
        if parent == path:
            return chain
        path = parent
        chain.append(os.stat(path))
    raise OSError(0, "too many parent directories", path)


def reference(path):
    """lineage() of a deny-set path, or None when it does not exist."""
    try:
        return lineage(path)
    except (FileNotFoundError, NotADirectoryError):
        return None


def dangerous(path, home, rules=None):
    """Why a workspace root would expose a tree that must never be scanned.

    Returns None only when every check could be made and none matched."""
    rules = rules or deny_rules(home)
    try:
        chain = lineage(path)
    except OSError as err:
        return f"a directory that cannot be examined ({err.strerror or err})"
    me = chain[0]
    denied = []
    for root, label in rules["denied"]:
        try:
            ref = reference(root)
        except OSError as err:
            return f"not verifiably safe: {root} cannot be examined ({err.strerror or err})"
        if ref is not None:
            denied.append((ref, label))
    for ref, label in denied:
        if os.path.samestat(ref[0], me):
            return label
    for ref, label in denied:
        if any(os.path.samestat(st, me) for st in ref[1:]):
            return f"an ancestor of {label}"
    for root, low, high, label in rules["below"]:
        try:
            ref = reference(root)
        except OSError as err:
            return f"not verifiably safe: {root} cannot be examined ({err.strerror or err})"
        if ref is None:
            continue
        levels = chain[low:] if high is None else chain[low:high + 1]
        if any(os.path.samestat(st, ref[0]) for st in levels):
            return label
    if rules["mounts"] and len(chain) > 1 and chain[0].st_dev != chain[1].st_dev:
        return "a volume root (a mount point)"
    return None


def physical(path):
    """The canonical path of a directory: symlinks, case and firmlinks resolved.

    macOS F_GETPATH returns the name the filesystem stores, so the path the
    loader emits is exactly the directory it validated. Elsewhere, realpath."""
    try:
        import fcntl
        getpath = fcntl.F_GETPATH
    except (ImportError, AttributeError):
        return os.path.realpath(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        buf = fcntl.fcntl(fd, getpath, bytes(1024))
    finally:
        os.close(fd)
    return os.fsdecode(buf.split(b"\0", 1)[0])


def workspace_root(path, label, expanded, home, rules):
    """Validate one workspace root; return (canonical path, os.stat of it)."""
    # One stat, so a permission problem on a parent is not reported as a
    # missing directory (os.path.lexists is False on EACCES too).
    try:
        mode = os.stat(expanded).st_mode
    except (FileNotFoundError, NotADirectoryError):
        fail(path, f"{label} does not exist")
    except OSError as err:
        fail(path, f"{label} cannot be examined "
                   f"({err.strerror or err}); refusing to treat its children as projects")
    if not stat.S_ISDIR(mode):
        fail(path, f"{label} is not a directory")
    if not os.access(expanded, os.R_OK | os.X_OK):
        fail(path, f"{label} is not readable")
    try:
        real = physical(expanded)
        st = os.stat(expanded)
        same = os.path.samestat(os.stat(real), st)
    except OSError as err:
        fail(path, f"{label} cannot be examined "
                   f"({err.strerror or err}); refusing to treat its children as projects")
    if not same or not os.path.isabs(real):
        fail(path, f"{label} has no stable canonical path; refusing to "
                   "treat its children as projects")
    if CONTROL.search(real):
        fail(path, f"{label} resolves to {real!r}, which contains a "
                   "control character")
    why = dangerous(real, home, rules)
    if why:
        fail(path, f"{label} is {why}; refusing to treat its "
                   "children as projects")
    return real, st


def env_workspace_dir(environ):
    """CLEAN_PROJECT_DIR, held to the same rules as a workspace.dirs entry.

    The shell has already expanded ~ and variables; a relative path is taken
    against the current directory, as cleanup.sh always did."""
    value = environ["CLEAN_PROJECT_DIR"]
    home = home_dir(environ)
    real, _ = workspace_root(None, f"CLEAN_PROJECT_DIR {value!r}", os.path.abspath(value),
                             home, deny_rules(home, environ=environ))
    return real


def project_rules(home):
    """The deny set for a directory named as one project (--project, CLEAN_PROJECTS).

    Narrower than deny_rules: a project may live anywhere except at the
    filesystem root, the home directory, an ancestor of it, or a folder such
    as ~/Library, whose contents are not build artifacts."""
    denied = [("/", "the filesystem root"), (home, "your home directory")]
    denied += [(os.path.join(home, name), os.path.join(home, name)) for name in HOME_DENIED]
    return {"denied": denied, "below": [], "mounts": False}


def check_projects(paths, environ):
    home = home_dir(environ)
    rules = project_rules(home)
    for entry in paths:
        why = dangerous(entry, home, rules)
        if why:
            fail(None, f"project {entry!r} is {why}; refusing to clean it")


def workspace_dirs(path, value, environ):
    name = "workspace.dirs"
    string_list(path, name, value)
    if not value:
        fail(path, f"{name} must not be empty (remove the key to auto-detect)")
    home = home_dir(environ)
    rules = deny_rules(home, environ=environ)
    result, seen = [], set()
    for entry in value:
        if entry == "~" or entry.startswith("~/"):
            expanded = home_dir(environ) + entry[1:]
        elif entry.startswith("~"):
            fail(path, f"{name} entry {entry!r}: ~user paths are not supported")
        elif not os.path.isabs(entry):
            fail(path, f"{name} entry {entry!r} must be absolute or start with ~/")
        else:
            expanded = entry
        real, st = workspace_root(path, f"{name} entry {entry!r}", os.path.normpath(expanded),
                                  home, rules)
        # Emit the canonical path that was validated, once per directory.
        if (st.st_dev, st.st_ino) not in seen:
            seen.add((st.st_dev, st.st_ino))
            result.append(real)
    return result


def keep_projects(path, value):
    name = "workspace.keep_projects"
    for entry in string_list(path, name, value):
        if "/" in entry or ":" in entry or entry in (".", ".."):
            fail(path, f"{name} entry {entry!r} must be a bare project name")
    return list(value)


def sweep_limit(path, name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        fail(path, f"{name} must be an integer from 1 to {SWEEP_LIMIT_MAX} (got {value!r})")
    if not 1 <= value <= SWEEP_LIMIT_MAX:
        fail(path, f"{name} must be from 1 to {SWEEP_LIMIT_MAX} (got {value})")
    return value


def scratch_roots(path, value, environ):
    """Directories whose idle mktemp-style children the scratch sweep removes.

    Held to the workspace deny set: a root's children are deleted, so it must
    not be the home directory, a system or volume root, and so on."""
    name = "scratch.roots"
    string_list(path, name, value)
    home = home_dir(environ)
    rules = deny_rules(home, environ=environ)
    result, seen = [], set()
    for entry in value:
        label = f"{name} entry {entry!r}"
        if entry == "~" or entry.startswith("~/"):
            expanded = home + entry[1:]
        elif entry.startswith("~"):
            fail(path, f"{label}: ~user paths are not supported")
        elif not os.path.isabs(entry):
            fail(path, f"{label} must be absolute or start with ~/")
        else:
            expanded = entry
        expanded = os.path.normpath(expanded)
        if not os.path.lexists(expanded):
            fail(path, f"{label} does not exist")
        if not os.path.isdir(expanded):
            fail(path, f"{label} is not a directory")
        try:
            real = physical(expanded)
            st = os.stat(expanded)
            same = os.path.samestat(os.stat(real), st)
        except OSError as err:
            fail(path, f"{label} cannot be examined ({err.strerror or err}); "
                       "refusing to sweep it")
        if not same or not os.path.isabs(real):
            fail(path, f"{label} has no stable canonical path; refusing to sweep it")
        # The helper reads a colon-separated list.
        if os.pathsep in real or CONTROL.search(real):
            fail(path, f"{label} resolves to {real!r}, which contains "
                       f"'{os.pathsep}' or a control character")
        why = dangerous(real, home, rules)
        if why:
            fail(path, f"{label} is {why}; refusing to sweep it")
        if (st.st_dev, st.st_ino) not in seen:
            seen.add((st.st_dev, st.st_ino))
            result.append(real)
    return result


def scratch_pattern(path, value):
    name = "scratch.pattern"
    if not isinstance(value, str):
        fail(path, f"{name} must be a string (got {value!r})")
    if not value:
        fail(path, f"{name} must not be empty (remove the key for mktemp-style names)")
    if CONTROL.search(value):
        fail(path, f"{name} {value!r} contains a control character")
    if "/" in value:
        fail(path, f"{name} {value!r} must match a name, not a path (no '/')")
    return value


def sweep_settings(path, doc, environ, settings):
    """Resolve the sweep's settings. Environment values are passed through
    unvalidated, as before: the helpers check them at run time."""
    scratch = doc.get("scratch", {})
    file_roots = scratch_roots(path, scratch["roots"], environ) if "roots" in scratch else None
    file_pattern = scratch_pattern(path, scratch["pattern"]) if "pattern" in scratch else None
    if environ.get("CLEAN_SCRATCH_ROOTS"):
        settings["scratch.roots"] = (
            "env", [r for r in environ["CLEAN_SCRATCH_ROOTS"].split(os.pathsep) if r],
            "CLEAN_SCRATCH_ROOTS")
    elif file_roots is not None:
        settings["scratch.roots"] = ("file", file_roots, None)
    else:
        settings["scratch.roots"] = ("default", [], None)
    if environ.get("CLEAN_SCRATCH_PATTERN"):
        settings["scratch.pattern"] = ("env", environ["CLEAN_SCRATCH_PATTERN"],
                                       "CLEAN_SCRATCH_PATTERN")
    elif file_pattern is not None:
        settings["scratch.pattern"] = ("file", file_pattern, None)
    else:
        settings["scratch.pattern"] = ("default", None, "mktemp-style names")
    for table, key, var, default, _ in SWEEP_LIMITS:
        name = f"{table}.{key}"
        source = doc.get(table, {})
        file_value = sweep_limit(path, name, source[key]) if key in source else None
        if environ.get(var):
            settings[name] = ("env", environ[var], var)
        elif file_value is not None:
            settings[name] = ("file", file_value, None)
        else:
            settings[name] = ("default", default, None)


# [retention]: opt-in pruning of agent session history. Off unless the file
# sets a key; there is no environment variable. The floor keeps a typo such
# as 3 from deleting this week's sessions.
RETENTION_MIN = 7


def retention_days(path, name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        fail(path, f"{name} must be an integer from {RETENTION_MIN} to {THRESHOLD_MAX} "
                   f"(got {value!r})")
    if not RETENTION_MIN <= value <= THRESHOLD_MAX:
        fail(path, f"{name} must be from {RETENTION_MIN} to {THRESHOLD_MAX} (got {value}); "
                   "remove the key to turn pruning off")
    return value


def retention_settings(path, doc, settings):
    retention = doc.get("retention", {})
    name = "retention.codex_sessions_days"
    if "codex_sessions_days" in retention:
        value = retention_days(path, name, retention["codex_sessions_days"])
        settings[name] = ("file", value, None)
    else:
        settings[name] = ("default", "off", None)


# Home scratch directories (cleanup.sh): extra basename patterns for the direct
# children of the home and cache directories, and their idle threshold. File
# only; there are no environment variables. A pattern names directories
# directly under the home directory, so it must be a name (no "/"), must not
# reach dot folders, and must start with at least SCRATCH_GLOB_LITERAL literal
# characters, so that no pattern can match every name.
HOME_SCRATCH_DAYS = 7
SCRATCH_GLOB_KEYS = (("home_globs", "HOME_SCRATCH_GLOB"), ("cache_globs", "CACHE_SCRATCH_GLOB"))
SCRATCH_GLOB_LITERAL = 3
SCRATCH_GLOB_WILDCARD = re.compile(r"[*?\[]")


def scratch_globs(path, name, value):
    string_list(path, name, value)
    for entry in value:
        label = f"{name} entry {entry!r}"
        if "/" in entry:
            fail(path, f"{label} must match a name, not a path (no '/')")
        if entry.startswith("."):
            fail(path, f"{label} must not start with '.'")
        if "\\" in entry:
            fail(path, f"{label} must not contain '\\'")
        literal = SCRATCH_GLOB_WILDCARD.split(entry, 1)[0]
        if len(literal) < SCRATCH_GLOB_LITERAL:
            fail(path, f"{label} must start with at least {SCRATCH_GLOB_LITERAL} literal "
                       "characters before any wildcard (*, ? or [)")
    return list(dict.fromkeys(value))


def home_scratch_settings(path, doc, settings):
    limits = doc.get("thresholds", {})
    name = "thresholds.home_scratch_days"
    if "home_scratch_days" in limits:
        settings[name] = ("file", threshold(path, name, limits["home_scratch_days"]), None)
    else:
        settings[name] = ("default", HOME_SCRATCH_DAYS, None)
    scratch = doc.get("scratch", {})
    for key, _ in SCRATCH_GLOB_KEYS:
        name = "scratch." + key
        if key in scratch:
            settings[name] = ("file", scratch_globs(path, name, scratch[key]), None)
        else:
            settings[name] = ("default", [], "built-in loom-<issue>-... shapes only")


def env_value(environ, key):
    value = environ.get(key, "")
    if value and CONTROL.search(value):
        fail(None, f"{key} contains a control character")
    return value


def resolve(environ, flag=None):
    """Return (path, source, settings); path is None when no file was read.

    settings maps each key to (source, value, note)."""
    path, origin = config_path(environ, flag)
    doc = read_file(path, origin != "default")
    if doc is None:
        path, doc = None, {}
    check_names(path, doc)
    workspace = doc.get("workspace", {})
    limits = doc.get("thresholds", {})
    settings = {}

    # Validate every file value, including those the environment overrides.
    file_dirs = workspace_dirs(path, workspace["dirs"], environ) if "dirs" in workspace else None
    file_keep = keep_projects(path, workspace["keep_projects"]) \
        if "keep_projects" in workspace else None

    if "CLEAN_PROJECTS" in environ:
        settings["workspace.dirs"] = ("env", [], "unused: CLEAN_PROJECTS selects the projects")
    elif env_value(environ, "CLEAN_PROJECT_DIR"):
        settings["workspace.dirs"] = ("env", [env_workspace_dir(environ)], "CLEAN_PROJECT_DIR")
    elif file_dirs is not None:
        settings["workspace.dirs"] = ("file", file_dirs, None)
    else:
        # The first candidate that exists is the workspace. It is held to the
        # same deny set; a refused one is an error, not a reason to try the next.
        home = home_dir(environ)
        found = [home + "/" + d for d in AUTO_WORKSPACES if os.path.isdir(home + "/" + d)]
        if found:
            real, _ = workspace_root(None, f"auto-detected workspace {found[0]!r}", found[0],
                                     home, deny_rules(home, environ=environ))
            found = [real]
        settings["workspace.dirs"] = ("default", found, "auto-detected" if found else
                                      "none found")

    keep = env_value(environ, "CLEAN_KEEP_PROJECTS")
    if keep:
        settings["workspace.keep_projects"] = (
            "env", [k for k in keep.split(":") if k], "CLEAN_KEEP_PROJECTS")
    elif file_keep is not None:
        settings["workspace.keep_projects"] = ("file", file_keep, None)
    else:
        settings["workspace.keep_projects"] = ("default", [], None)

    for key, var, default, _ in THRESHOLDS:
        name = "thresholds." + key
        value = env_value(environ, var)
        file_value = threshold(path, name, limits[key]) if key in limits else None
        if value:
            if not ENV_THRESHOLD.fullmatch(value):
                fail(None, ENV_THRESHOLD_ERROR)
            settings[name] = ("env", int(value), var)
        elif file_value is not None:
            settings[name] = ("file", file_value, None)
        else:
            settings[name] = ("default", default, None)
    sweep_settings(path, doc, environ, settings)
    retention_settings(path, doc, settings)
    home_scratch_settings(path, doc, settings)
    return path, origin, settings


def load_lines(settings):
    lines = []
    source, dirs, _ = settings["workspace.dirs"]
    lines += [f"WORKSPACE_DIR\t{source}\t{d}" for d in dirs]
    source, names, _ = settings["workspace.keep_projects"]
    # APFS ignores Unicode normalization, so a name typed in NFC must also
    # keep a folder stored in NFD (and the reverse). cleanup.sh ignores case.
    forms = [v for n in names for v in (n, unicodedata.normalize("NFC", n),
                                         unicodedata.normalize("NFD", n))]
    lines += [f"KEEP_PROJECT\t{source}\t{n}" for n in dict.fromkeys(forms)]
    for key, _, _, out in THRESHOLDS:
        source, value, _ = settings["thresholds." + key]
        lines.append(f"{out}\t{source}\t{value}")
    # Sweep settings only when the file sets them: cleanup.sh exports these,
    # and an environment value or default must reach the helpers untouched.
    source, roots, _ = settings["scratch.roots"]
    if source == "file":
        lines += [f"SCRATCH_ROOT\tfile\t{r}" for r in roots]
    source, pattern, _ = settings["scratch.pattern"]
    if source == "file":
        lines.append(f"SCRATCH_PATTERN\tfile\t{pattern}")
    for table, key, _, _, out in SWEEP_LIMITS:
        source, value, _ = settings[f"{table}.{key}"]
        if source == "file":
            lines.append(f"{out}\tfile\t{value}")
    source, value, _ = settings["retention.codex_sessions_days"]
    if source == "file":
        lines.append(f"RETENTION_CODEX_SESSIONS_DAYS\tfile\t{value}")
    source, value, _ = settings["thresholds.home_scratch_days"]
    if source == "file":
        lines.append(f"HOME_SCRATCH_DAYS\tfile\t{value}")
    for key, out in SCRATCH_GLOB_KEYS:
        source, patterns, _ = settings["scratch." + key]
        if source == "file":
            lines += [f"{out}\tfile\t{p}" for p in patterns]
    return lines


def show_lines(path, origin, settings):
    lines = [f"config file = {path}  ({origin})" if path else "config file = none  (default)"]
    for name, (source, value, note) in settings.items():
        if isinstance(value, list):
            value = "[" + ", ".join(f'"{v}"' for v in value) + "]"
        elif value is None:
            value = "none"
        elif name == "scratch.pattern":
            value = f'"{value}"'
        lines.append(f"{name} = {value}  ({source}{': ' + note if note else ''})")
    return lines


def main(argv, environ):
    """Run one command. Any unexpected failure is one line and exit 2, so
    cleanup.sh still aborts before anything is cleaned."""
    try:
        return command(argv, environ)
    except Exception as err:
        print(f"clean: internal error in config.py: {type(err).__name__}: {err}",
              file=sys.stderr)
        return 2


def command(argv, environ):
    usage = "usage: config.py load|show|check [--config FILE] | projects DIR..."
    if argv and argv[0] == "projects":
        try:
            check_projects(argv[1:], environ)
        except ConfigError as err:
            print(err, file=sys.stderr)
            return 2
        return 0
    if not argv or argv[0] not in ("load", "show", "check"):
        print(usage, file=sys.stderr)
        return 2
    command, rest, flag = argv[0], argv[1:], None
    if rest:
        if len(rest) != 2 or rest[0] != "--config" or not rest[1]:
            print(usage, file=sys.stderr)
            return 2
        flag = rest[1]
    try:
        path, origin, settings = resolve(environ, flag)
    except ConfigError as err:
        print(err, file=sys.stderr)
        return 2
    if command == "load":
        out = load_lines(settings)
    elif command == "show":
        out = show_lines(path, origin, settings)
    else:
        out = []
    for line in out:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
