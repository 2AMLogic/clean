"""Read clean's optional config file and resolve every setting it covers.

Usage: config.py load|show|check [--config FILE]

Precedence per key: flag > environment > config file > built-in default.
An empty environment variable counts as unset. `load` prints one record per
line, KEY<TAB>SOURCE<TAB>VALUE, for cleanup.sh; list keys repeat the line once
per element. Values never contain control characters, so lines are safe to
split on tab. `show` prints a human-readable table; `check` only validates.
Every error is printed as "clean: <file>: <message>" and exits with status 2,
before cleanup.sh has touched anything.
"""
import difflib
import os
import re
import sys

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
SCHEMA = {
    "workspace": ("dirs", "keep_projects"),
    "thresholds": tuple(key for key, _, _, _ in THRESHOLDS),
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


def inside(path, root):
    return path == root or path.startswith(root.rstrip("/") + "/")


def dangerous(real, home):
    """Why a workspace root would expose a tree that must never be scanned."""
    denied = {"/", home, "/Volumes", "/System", "/Library", "/Applications", "/usr", "/bin",
              "/sbin", "/etc", "/var", "/opt", "/private", "/private/var", "/private/etc",
              "/tmp", "/private/tmp", os.path.join(home, "Library")}
    denied.update(os.path.join(home, name) for name in (
        "Documents", "Desktop", "Downloads", "Pictures", "Movies", "Music", ".ssh", ".gnupg"))
    denied = {os.path.realpath(p) for p in denied} | denied
    for root in sorted(denied):
        if inside(root, real):
            if real == "/":
                return "the filesystem root"
            label = "your home directory" if root == home else root
            return label if root == real else f"an ancestor of {label}"
    parent = os.path.dirname(real)
    if parent in ("/Volumes", "/mnt", "/media"):
        return "a volume root"
    if parent in {os.path.join(home, "Library"), os.path.realpath(os.path.join(home, "Library"))}:
        return "a folder of ~/Library"
    if inside(real, CHECKOUT):
        return "clean's own checkout"
    return None


def workspace_dirs(path, value, environ):
    name = "workspace.dirs"
    string_list(path, name, value)
    if not value:
        fail(path, f"{name} must not be empty (remove the key to auto-detect)")
    home = os.path.realpath(home_dir(environ))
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
        expanded = os.path.normpath(expanded)
        if not os.path.lexists(expanded):
            fail(path, f"{name} entry {entry!r} does not exist")
        if not os.path.isdir(expanded):
            fail(path, f"{name} entry {entry!r} is not a directory")
        if not os.access(expanded, os.R_OK | os.X_OK):
            fail(path, f"{name} entry {entry!r} is not readable")
        real = os.path.realpath(expanded)
        why = dangerous(real, home)
        if why:
            fail(path, f"{name} entry {entry!r} is {why}; refusing to treat its "
                       "children as projects")
        if real not in seen:
            seen.add(real)
            result.append(expanded)
    return result


def keep_projects(path, value):
    name = "workspace.keep_projects"
    for entry in string_list(path, name, value):
        if "/" in entry or ":" in entry or entry in (".", ".."):
            fail(path, f"{name} entry {entry!r} must be a bare project name")
    return list(value)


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
        settings["workspace.dirs"] = ("env", [environ["CLEAN_PROJECT_DIR"]], "CLEAN_PROJECT_DIR")
    elif file_dirs is not None:
        settings["workspace.dirs"] = ("file", file_dirs, None)
    else:
        home = home_dir(environ)
        found = [home + "/" + d for d in AUTO_WORKSPACES if os.path.isdir(home + "/" + d)]
        settings["workspace.dirs"] = ("default", found[:1], "auto-detected" if found else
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
    return path, origin, settings


def load_lines(settings):
    lines = []
    source, dirs, _ = settings["workspace.dirs"]
    lines += [f"WORKSPACE_DIR\t{source}\t{d}" for d in dirs]
    source, names, _ = settings["workspace.keep_projects"]
    lines += [f"KEEP_PROJECT\t{source}\t{n}" for n in names]
    for key, _, _, out in THRESHOLDS:
        source, value, _ = settings["thresholds." + key]
        lines.append(f"{out}\t{source}\t{value}")
    return lines


def show_lines(path, origin, settings):
    lines = [f"config file = {path}  ({origin})" if path else "config file = none  (default)"]
    for name, (source, value, note) in settings.items():
        if isinstance(value, list):
            value = "[" + ", ".join(f'"{v}"' for v in value) + "]"
        lines.append(f"{name} = {value}  ({source}{': ' + note if note else ''})")
    return lines


def main(argv, environ):
    usage = "usage: config.py load|show|check [--config FILE]"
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
