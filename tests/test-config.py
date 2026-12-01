#!/usr/bin/env python3
"""Unit tests for scripts/config.py and the schedule's config pass-through.

Fixtures only: a temporary HOME and workspace; the user's real config, launchd
and every cleanup phase are never touched. Runs on any host:

    python3 -B tests/test-config.py
"""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import config
import schedule


def values(records, key):
    return [(source, value) for k, source, value in records if k == key]


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.home = self.temp / "home"
        self.home.mkdir()
        self.ws = self.temp / "work space"
        (self.ws / "proj").mkdir(parents=True)
        self.file = self.temp / "config.toml"
        self.env = {"HOME": str(self.home)}

    def write(self, text):
        self.file.write_text(text, encoding="utf-8")
        return str(self.file)

    def run_main(self, *argv, env=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = config.main(list(argv), self.env if env is None else env)
        return status, out.getvalue(), err.getvalue()

    def load(self, text=None, env=None):
        env = dict(self.env, **(env or {}))
        if text is not None:
            env["CLEAN_CONFIG"] = self.write(text)
        status, out, err = self.run_main("load", env=env)
        self.assertEqual(status, 0, err)
        return [line.split("\t") for line in out.splitlines()]

    def fails(self, text, message, env=None):
        env = dict(self.env, CLEAN_CONFIG=self.write(text), **(env or {}))
        status, out, err = self.run_main("check", env=env)
        self.assertEqual(status, 2, f"{text!r} was accepted")
        self.assertEqual(out, "")
        self.assertIn(f"clean: {self.file}: ", err)
        self.assertIn(message, err)

    def test_validation_errors(self):
        ws = str(self.ws)
        afile = self.temp / "afile"
        afile.write_text("")
        cases = [
            ("[nope]\n", "unknown table 'nope'"),
            ("[thresholds]\nvenv_day = 3\n", "unknown key 'thresholds.venv_day' (did you mean 'venv_days'?)"),
            ("[workspace]\nvenv_days = 3\n", "unknown key 'workspace.venv_days' (it belongs in [thresholds])"),
            ("[protect]\npaths = []\n", "unknown table 'protect'"),
            ("[worktrees]\nmanaged_roots = []\n", "unknown table 'worktrees'"),
            ("venv_days = 3\n", "unknown key 'venv_days'"),
            ("workspace = 3\n", "'workspace' must be a table"),
            ('[thresholds]\nvenv_days = "7"\n', "thresholds.venv_days must be an integer"),
            ("[thresholds]\nvenv_days = true\n", "thresholds.venv_days must be an integer"),
            ("[thresholds]\nvenv_days = 7.0\n", "thresholds.venv_days must be an integer"),
            ("[thresholds]\nvenv_days = 0\n", "thresholds.venv_days must be from 1 to 99999"),
            ("[thresholds]\nvenv_days = -1\n", "thresholds.venv_days must be from 1 to 99999"),
            ("[thresholds]\nworktree_days = 100000\n", "must be from 1 to 99999"),
            ("[thresholds\n", "invalid TOML"),
            ("[thresholds]\nvenv_days = 1\nvenv_days = 2\n", "invalid TOML"),
            (f'[workspace]\ndirs = "{ws}"\n', "workspace.dirs must be a list"),
            ("[workspace]\ndirs = [1]\n", "workspace.dirs must contain only strings"),
            ("[workspace]\ndirs = []\n", "workspace.dirs must not be empty"),
            ('[workspace]\ndirs = [""]\n', "must not contain an empty string"),
            ('[workspace]\ndirs = ["work space"]\n', "must be absolute or start with ~/"),
            ('[workspace]\ndirs = ["$HOME/x"]\n', "must be absolute or start with ~/"),
            ('[workspace]\ndirs = ["~root/x"]\n', "~user paths are not supported"),
            (f'[workspace]\ndirs = ["{ws}/missing"]\n', "does not exist"),
            (f'[workspace]\ndirs = ["{afile}"]\n', "is not a directory"),
            (f'[workspace]\ndirs = ["{ws}\\n"]\n', "contains a control character"),
            (f'[workspace]\ndirs = ["{ws}\\u007f"]\n', "contains a control character"),
            ('[workspace]\nkeep_projects = "a"\n', "workspace.keep_projects must be a list"),
            ('[workspace]\nkeep_projects = [true]\n', "must contain only strings"),
            ('[workspace]\nkeep_projects = ["a/b"]\n', "must be a bare project name"),
            ('[workspace]\nkeep_projects = ["a:b"]\n', "must be a bare project name"),
            ('[workspace]\nkeep_projects = [".."]\n', "must be a bare project name"),
            ('[workspace]\nkeep_projects = ["a\\tb"]\n', "contains a control character"),
            ('[workspace]\ndirs = ["/"]\n', "the filesystem root"),
            ('[workspace]\ndirs = ["~"]\n', "your home directory"),
            ('[workspace]\ndirs = ["~/"]\n', "your home directory"),
            (f'[workspace]\ndirs = ["{self.temp}"]\n', "an ancestor of your home directory"),
            ('[workspace]\ndirs = ["/Volumes"]\n' if os.path.isdir("/Volumes") else
             '[workspace]\ndirs = ["/usr"]\n', "refusing to treat its children as projects"),
            ('[workspace]\ndirs = ["/usr"]\n', "/usr"),
            ('[workspace]\ndirs = ["/tmp"]\n', "refusing"),
            (f'[workspace]\ndirs = ["{config.CHECKOUT}"]\n', "clean's own checkout"),
            (f'[workspace]\ndirs = ["{config.CHECKOUT}/scripts"]\n', "clean's own checkout"),
        ]
        for text, message in cases:
            with self.subTest(text=text):
                self.fails(text, message)

    def test_overridden_file_values_are_still_validated(self):
        self.fails("[thresholds]\nvenv_days = 0\n", "venv_days", env={"CLEAN_VENV_AGE_DAYS": "7"})
        self.fails('[workspace]\ndirs = ["/"]\n', "filesystem root",
                   env={"CLEAN_PROJECT_DIR": str(self.ws)})

    def case_insensitive(self, path):
        """True when an upper-case spelling of path names the same directory."""
        variant = Path(str(path).upper())
        return variant != Path(path) and variant.exists() and os.path.samefile(variant, path)

    def test_deny_set(self):
        """The real deny set, on the paths that exist on this host."""
        home = str(self.home)
        for name in ("Library", "Library/Caches", "Documents", "Desktop", "Downloads",
                     "Pictures", "Movies", "Music", ".ssh", ".gnupg", "code",
                     "Documents/code"):
            (self.home / name).mkdir(parents=True, exist_ok=True)
        denied = ["/", home, home + "/", home + "/.", home + "/code/..", str(self.temp),
                  home + "/Library", home + "/Library/Caches", home + "/Documents",
                  home + "/Desktop", home + "/Downloads", home + "/Pictures",
                  home + "/Movies", home + "/Music", home + "/.ssh", home + "/.gnupg"]
        denied += [p for p in (
            "/Users", "/Users/Shared", "/Volumes", "/System", "/System/Volumes/Data",
            "/Library", "/Applications", "/usr", "/bin", "/sbin", "/etc", "/var", "/opt",
            "/private", "/private/var", "/private/var/folders", "/private/etc", "/tmp",
            "/private/tmp", "/var/folders") if os.path.isdir(p)]
        if os.path.isdir("/Volumes"):
            denied += [os.path.join("/Volumes", n) for n in os.listdir("/Volumes")
                       if os.path.isdir(os.path.join("/Volumes", n))]
        for path in denied:
            with self.subTest(path=path):
                self.assertIsNotNone(config.dangerous(path, home))
        for path in (home + "/code", home + "/Documents/code", str(self.ws),
                     os.path.dirname(config.CHECKOUT)):
            with self.subTest(path=path):
                self.assertIsNone(config.dangerous(path, home))

    def test_per_user_temp_roots_are_denied(self):
        temp = os.path.realpath(tempfile.gettempdir())
        if not temp.startswith("/private/var/folders/"):
            self.skipTest(f"TMPDIR {temp} is not under /private/var/folders")
        parts = temp[len("/private/var/folders/"):].split("/")
        for depth in range(1, min(len(parts), 3) + 1):
            path = "/private/var/folders/" + "/".join(parts[:depth])
            with self.subTest(path=path):
                self.assertIsNotNone(config.dangerous(path, str(self.home)))

    def fixture_rules(self):
        """A deny set made of fixture dirs, so identity checks need no system paths."""
        root = self.temp / "sys"
        for name in ("Volumes/External/code", "Library", "data/Users", "checkout/scripts",
                     "folders/a/b/T/fixture", "locked/inner"):
            (root / name).mkdir(parents=True)
        # The fixture "home" is also reachable through a firmlink-like alias.
        (root / "data" / "Users" / "home").symlink_to(self.home)
        rules = config.deny_rules(str(self.home), checkout=str(root / "checkout"))
        rules["denied"] = [(str(root), "the fixture root"), (str(self.home), "your home directory"),
                           (str(root / "Library"), str(root / "Library")),
                           (str(root / "Volumes"), str(root / "Volumes")),
                           (str(root / "data"), str(root / "data"))]
        rules["below"] = [(str(root / "Volumes"), 1, 1, "a volume root"),
                          (str(root / "folders"), 0, 3, "a per-user temporary folder"),
                          (str(root / "checkout"), 0, None, "clean's own checkout")]
        return root, rules

    def test_identity_rules_with_fixture_deny_set(self):
        root, rules = self.fixture_rules()
        home = str(self.home)
        def why(path):
            return config.dangerous(str(path), home, rules)
        self.assertEqual(why(root / "Library"), str(root / "Library"))
        self.assertEqual(why(root / "Library/."), str(root / "Library"))
        self.assertEqual(why(root / "Library/../Library"), str(root / "Library"))
        self.assertEqual(why(root / "data/Users/home"), "your home directory")
        self.assertEqual(why(root / "data/Users/home/."), "your home directory")
        self.assertEqual(why(root / "Volumes/External"), "a volume root")
        self.assertIsNone(why(root / "Volumes/External/code"))
        for depth in ("folders", "folders/a", "folders/a/b", "folders/a/b/T"):
            self.assertEqual(why(root / depth), "a per-user temporary folder", depth)
        self.assertIsNone(why(root / "folders/a/b/T/fixture"))
        self.assertEqual(why(root / "checkout"), "clean's own checkout")
        self.assertEqual(why(root / "checkout/scripts"), "clean's own checkout")
        link = self.temp / "to-checkout"
        link.symlink_to(root / "checkout" / "scripts")
        self.assertEqual(why(link), "clean's own checkout")
        # A dir that contains the checkout is a legitimate workspace.
        rules = config.deny_rules(home, checkout=str(self.ws / "proj"))
        self.assertIsNone(config.dangerous(str(self.ws), home, rules))
        self.assertEqual(config.dangerous(str(self.ws / "proj"), home, rules),
                         "clean's own checkout")

    def test_identity_rules_case_variants(self):
        root, rules = self.fixture_rules()
        if not self.case_insensitive(root):
            self.skipTest(f"{self.temp} is on a case-sensitive filesystem; "
                          "case variants cannot be simulated")
        home = str(self.home)
        def why(path):
            return config.dangerous(path, home, rules)
        self.assertEqual(why(str(root / "LIBRARY")), str(root / "Library"))
        self.assertEqual(why(str(root / "volumes")), str(root / "Volumes"))
        self.assertEqual(why(str(root / "VOLUMES" / "external")), "a volume root")
        self.assertEqual(why(home.upper()), "your home directory")
        self.assertEqual(why(str(root / "CHECKOUT" / "Scripts")), "clean's own checkout")
        self.assertEqual(why(str(root / "FOLDERS" / "A")), "a per-user temporary folder")

    def test_unexaminable_denied_path_fails_safe(self):
        root, rules = self.fixture_rules()
        locked = root / "locked"
        rules["denied"].append((str(locked / "inner"), str(locked / "inner")))
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        if os.access(locked, os.X_OK):
            self.skipTest("running as root; permissions are not enforced")
        why = config.dangerous(str(self.ws), str(self.home), rules)
        self.assertIsNotNone(why)
        self.assertIn(str(locked / "inner"), why)
        self.assertIsNotNone(config.dangerous(str(self.temp / "missing"), str(self.home)))

    def test_case_variant_of_home_is_rejected(self):
        if not self.case_insensitive(self.home):
            self.skipTest(f"{self.temp} is on a case-sensitive filesystem; "
                          "a case variant of HOME cannot be simulated")
        self.fails(f'[workspace]\ndirs = ["{str(self.home).upper()}"]\n', "your home directory")
        self.fails(f'[workspace]\ndirs = ["{self.temp}/HOME/"]\n', "your home directory")
        (self.home / "Library").mkdir()
        self.fails(f'[workspace]\ndirs = ["{self.home}/library"]\n', "Library")
        self.fails(f'[workspace]\ndirs = ["{str(self.temp).upper()}"]\n',
                   "an ancestor of your home directory")

    def test_case_variants_of_system_dirs_are_rejected(self):
        tried = 0
        for path in ("/USR", "/volumes", "/LIBRARY", "/system/volumes/data", "/USERS",
                     "/Private/Var/Folders"):
            if not (os.path.isdir(path) and self.case_insensitive(path.lower())):
                continue
            tried += 1
            with self.subTest(path=path):
                self.fails(f'[workspace]\ndirs = ["{path}"]\n', "refusing")
        if not tried:
            self.skipTest("the root filesystem is case-sensitive")

    def test_data_volume_alias_of_home_is_rejected(self):
        alias = "/System/Volumes/Data" + str(self.home)
        if not (os.path.isdir(alias) and os.path.samefile(alias, self.home)):
            self.skipTest("no firmlinked data volume on this host")
        self.fails(f'[workspace]\ndirs = ["{alias}"]\n', "your home directory")
        self.assertEqual(self.load(f'[workspace]\ndirs = ["/System/Volumes/Data{self.ws}"]\n'),
                         self.load(f'[workspace]\ndirs = ["{self.ws}"]\n'))

    def test_loader_emits_the_canonical_path_it_validated(self):
        alias = self.temp / "alias"
        alias.symlink_to(self.ws)
        spellings = [str(alias), f"{self.ws}/./proj/.."]
        if self.case_insensitive(self.ws):
            spellings += [str(self.ws).upper(), str(self.temp / "WORK SPACE")]
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                records = self.load(f'[workspace]\ndirs = ["{spelling}"]\n')
                self.assertEqual(values(records, "WORKSPACE_DIR"), [("file", str(self.ws))])
        # All the spellings name one directory, so one record survives.
        quoted = ", ".join(f'"{s}"' for s in spellings + [str(self.ws)])
        self.assertEqual(values(self.load(f"[workspace]\ndirs = [{quoted}]\n"), "WORKSPACE_DIR"),
                         [("file", str(self.ws))])

    def test_control_character_in_resolved_path_is_rejected(self):
        target = self.temp / "bad\nname"
        target.mkdir()
        link = self.temp / "fine"
        link.symlink_to(target)
        self.fails(f'[workspace]\ndirs = ["{link}"]\n', "control character")

    def test_keep_projects_cover_both_unicode_forms(self):
        records = self.load('[workspace]\nkeep_projects = ["café", "plain"]\n')
        self.assertEqual(values(records, "KEEP_PROJECT"),
                         [("file", "café"), ("file", "café"), ("file", "plain")])

    def test_symlink_to_home_is_rejected(self):
        link = self.temp / "link"
        link.symlink_to(self.home)
        self.fails(f'[workspace]\ndirs = ["{link}"]\n', "your home directory")

    def test_dirs_expansion_spaces_and_dedup(self):
        (self.home / "code").mkdir()
        trailing = self.temp / "trailing "
        trailing.mkdir()
        alias = self.temp / "alias"
        alias.symlink_to(self.ws)
        records = self.load(f'[workspace]\ndirs = ["~/code", "{self.ws}/", "{trailing}", '
                            f'"{alias}", "{self.ws}/proj/.."]\n')
        dirs = [value for key, source, value in records if key == "WORKSPACE_DIR"]
        self.assertEqual(dirs, [f"{self.home}/code", str(self.ws), str(trailing)])
        self.assertTrue(all(source == "file" for key, source, _ in records
                            if key == "WORKSPACE_DIR"))

    def test_output_contract(self):
        records = self.load('[workspace]\nkeep_projects = ["a", "b c"]\n'
                            '[thresholds]\nlake_days = 3\n')
        self.assertTrue(all(len(r) == 3 and r[1] and r[2] for r in records), records)
        self.assertIn(["KEEP_PROJECT", "file", "a"], records)
        self.assertIn(["KEEP_PROJECT", "file", "b c"], records)
        self.assertIn(["LAKE_AGE_DAYS", "file", "3"], records)
        self.assertIn(["VENV_AGE_DAYS", "default", "7"], records)
        self.assertIn(["TMP_AGE_HOURS", "default", "1"], records)
        keys = [r[0] for r in records]
        self.assertEqual(len(keys), 2 + len(config.THRESHOLDS))

    def test_threshold_precedence(self):
        for key, var, default, out in config.THRESHOLDS:
            with self.subTest(key=key):
                text = f"[thresholds]\n{key} = 42\n"
                self.assertIn([out, "default", str(default)], self.load(""))
                self.assertIn([out, "file", "42"], self.load(text))
                self.assertIn([out, "env", "9"], self.load(text, {var: "9"}))
                self.assertIn([out, "file", "42"], self.load(text, {var: ""}))
                self.assertIn([out, "env", "9"], self.load("", {var: "9"}))

    def test_invalid_env_threshold_uses_the_bash_message(self):
        self.write("")
        status, _, err = self.run_main("load", env=dict(self.env, CLEAN_CONFIG=str(self.file),
                                                        CLEAN_LAKE_AGE_DAYS="07"))
        self.assertEqual(status, 2)
        self.assertEqual(err, "clean: age thresholds must be positive decimal integers "
                              "(1–99999)\n")

    def test_workspace_precedence(self):
        other = self.temp / "other"
        other.mkdir()
        text = f'[workspace]\ndirs = ["{self.ws}"]\n'
        def dirs(records):
            return values(records, "WORKSPACE_DIR")
        self.assertEqual(dirs(self.load(text)), [("file", str(self.ws))])
        self.assertEqual(dirs(self.load(text, {"CLEAN_PROJECT_DIR": str(other)})),
                         [("env", str(other))])
        self.assertEqual(dirs(self.load(text, {"CLEAN_PROJECT_DIR": ""})), [("file", str(self.ws))])
        self.assertEqual(dirs(self.load(text, {"CLEAN_PROJECTS": str(other)})), [])
        # Without the key, auto-detect still picks only the first candidate.
        (self.home / "Projects").mkdir()
        (self.home / "src").mkdir()
        self.assertEqual(dirs(self.load("")), [("default", f"{self.home}/Projects")])

    def env_fails(self, value, message, **env):
        env = dict(self.env, CLEAN_PROJECT_DIR=value, **env)
        for command in ("load", "show", "check"):
            with self.subTest(value=value, command=command):
                status, out, err = self.run_main(command, env=env)
                self.assertEqual(status, 2, f"{value!r} was accepted")
                self.assertEqual(out, "")
                self.assertIn(f"clean: CLEAN_PROJECT_DIR {value!r} ", err)
                self.assertIn(message, err)

    def test_clean_project_dir_is_held_to_the_deny_set(self):
        """No config file is involved: the environment variable alone is refused."""
        (self.home / "Library").mkdir()
        afile = self.temp / "afile"
        afile.write_text("")
        link = self.temp / "link"
        link.symlink_to(self.home)
        self.env_fails(str(self.home), "is your home directory; refusing")
        self.env_fails(f"{self.home}/", "is your home directory")
        self.env_fails(str(link), "is your home directory")
        self.env_fails(str(self.temp), "an ancestor of your home directory")
        self.env_fails(f"{self.home}/Library", f"is {self.home}/Library")
        self.env_fails("/", "the filesystem root")
        self.env_fails(config.CHECKOUT, "clean's own checkout")
        self.env_fails(str(self.temp / "nope"), "does not exist")
        self.env_fails(str(afile), "is not a directory")
        # An empty config file changes nothing.
        self.env_fails(str(self.home), "is your home directory", CLEAN_CONFIG=self.write(""))
        if self.case_insensitive(self.home):
            self.env_fails(str(self.home).upper(), "is your home directory")
            self.env_fails(f"{self.home}/library", f"is {self.home}/Library")
        alias = "/System/Volumes/Data" + str(self.home)
        if os.path.isdir(alias) and os.path.samefile(alias, self.home):
            self.env_fails(alias, "is your home directory")

    def test_clean_project_dir_is_emitted_in_canonical_form(self):
        alias = self.temp / "alias"
        alias.symlink_to(self.ws)
        spellings = [str(self.ws), str(alias), f"{self.ws}/", f"{self.ws}/./proj/.."]
        if self.case_insensitive(self.ws):
            spellings.append(str(self.ws).upper())
        for spelling in spellings:
            with self.subTest(spelling=spelling):
                records = self.load(env={"CLEAN_PROJECT_DIR": spelling})
                self.assertEqual(values(records, "WORKSPACE_DIR"), [("env", str(self.ws))])
        # A relative path is taken against the current directory, as before.
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.temp)
        records = self.load(env={"CLEAN_PROJECT_DIR": "work space"})
        self.assertEqual(values(records, "WORKSPACE_DIR"), [("env", str(self.ws))])

    def test_unused_clean_project_dir_is_not_validated(self):
        records = self.load(env={"CLEAN_PROJECT_DIR": str(self.home), "CLEAN_PROJECTS": "x"})
        self.assertEqual(values(records, "WORKSPACE_DIR"), [])
        self.assertEqual(values(self.load(env={"CLEAN_PROJECT_DIR": ""}), "WORKSPACE_DIR"), [])

    def test_projects_command(self):
        for name in ("Library/Caches", "Documents/code/proj", ".ssh", "code/proj"):
            (self.home / name).mkdir(parents=True)
        link = self.temp / "link"
        link.symlink_to(self.home / "Library")
        home = str(self.home)
        refused = [("/", "the filesystem root"), (home, "your home directory"),
                   (home + "/", "your home directory"),
                   (str(self.temp), "an ancestor of your home directory"),
                   (os.path.dirname(str(self.temp)), "an ancestor of your home directory"),
                   (home + "/Library", home + "/Library"), (str(link), home + "/Library"),
                   (home + "/Documents", home + "/Documents"), (home + "/.ssh", home + "/.ssh"),
                   (str(self.temp / "nope"),
                    "a directory that cannot be examined (No such file or directory)")]
        if self.case_insensitive(self.home):
            refused += [(home.upper(), "your home directory"),
                        (home + "/library", home + "/Library")]
        alias = "/System/Volumes/Data" + home
        if os.path.isdir(alias) and os.path.samefile(alias, home):
            refused += [(alias, "your home directory"), (alias + "/Library", home + "/Library")]
        good = [str(self.ws / "proj"), home + "/code/proj", home + "/Documents/code/proj",
                home + "/Library/Caches"]
        for path, why in refused:
            with self.subTest(path=path):
                status, out, err = self.run_main("projects", *good, path)
                self.assertEqual((status, out), (2, ""))
                self.assertEqual(err, f"clean: project {path!r} is {why}; refusing to clean it\n")
        self.assertEqual(self.run_main("projects", *good), (0, "", ""))
        self.assertEqual(self.run_main("projects"), (0, "", ""))

    def test_projects_command_fails_safe_when_home_cannot_be_examined(self):
        def stat(path, *args, **kwargs):
            if str(path) == str(self.home):
                raise PermissionError(13, "Permission denied", str(path))
            return real_stat(path, *args, **kwargs)
        real_stat = os.stat
        with mock.patch.object(config.os, "stat", stat):
            status, _, err = self.run_main("projects", str(self.ws / "proj"))
        self.assertEqual(status, 2)
        self.assertIn("not verifiably safe", err)

    def test_keep_projects_replace_not_merge(self):
        text = '[workspace]\nkeep_projects = ["a", "b"]\n'
        def keep(records):
            return values(records, "KEEP_PROJECT")
        self.assertEqual(keep(self.load(text)), [("file", "a"), ("file", "b")])
        self.assertEqual(keep(self.load(text, {"CLEAN_KEEP_PROJECTS": "c::d"})),
                         [("env", "c"), ("env", "d")])
        self.assertEqual(keep(self.load(text, {"CLEAN_KEEP_PROJECTS": ""})),
                         [("file", "a"), ("file", "b")])

    def test_file_location(self):
        xdg = self.temp / "xdg"
        (xdg / "clean").mkdir(parents=True)
        (xdg / "clean" / "config.toml").write_text("[thresholds]\nvenv_days = 2\n")
        (self.home / ".config" / "clean").mkdir(parents=True)
        (self.home / ".config" / "clean" / "config.toml").write_text(
            "[thresholds]\nvenv_days = 3\n")
        self.write("[thresholds]\nvenv_days = 4\n")
        flag = self.temp / "flag.toml"
        flag.write_text("[thresholds]\nvenv_days = 5\n")
        def venv(result):
            return [r for r in result[1].splitlines() if r.startswith("VENV_AGE_DAYS")]
        base = dict(self.env)
        self.assertEqual(venv(self.run_main("load", env=base)), ["VENV_AGE_DAYS\tfile\t3"])
        base["XDG_CONFIG_HOME"] = str(xdg)
        self.assertEqual(venv(self.run_main("load", env=base)), ["VENV_AGE_DAYS\tfile\t2"])
        base["CLEAN_CONFIG"] = str(self.file)
        self.assertEqual(venv(self.run_main("load", env=base)), ["VENV_AGE_DAYS\tfile\t4"])
        self.assertEqual(venv(self.run_main("load", "--config", str(flag), env=base)),
                         ["VENV_AGE_DAYS\tfile\t5"])
        base["CLEAN_CONFIG"] = ""
        self.assertEqual(venv(self.run_main("load", env=base)), ["VENV_AGE_DAYS\tfile\t2"])

    def test_missing_files(self):
        missing = str(self.temp / "missing.toml")
        status, out, _ = self.run_main("load", env=self.env)
        self.assertEqual(status, 0)
        self.assertIn("VENV_AGE_DAYS\tdefault\t7", out)
        for env, argv in ((dict(self.env, CLEAN_CONFIG=missing), ()),
                          (self.env, ("--config", missing))):
            status, _, err = self.run_main("check", *argv, env=env)
            self.assertEqual(status, 2)
            self.assertEqual(err, f"clean: {missing}: config file does not exist\n")
        (self.home / ".config" / "clean" / "config.toml").mkdir(parents=True)
        status, _, err = self.run_main("check", env=self.env)
        self.assertEqual(status, 2)
        self.assertIn("is not a regular file", err)
        dangling = self.temp / "dangling.toml"
        dangling.symlink_to(self.temp / "nowhere")
        status, _, err = self.run_main("check", "--config", str(dangling), env=self.env)
        self.assertEqual(status, 2)

    def test_no_toml_reader_is_an_error(self):
        self.write("[thresholds]\nvenv_days = 3\n")
        hidden = {"tomllib": None, "tomli": None, "pip": None, "pip._vendor": None,
                  "pip._vendor.tomli": None}
        with mock.patch.dict(sys.modules, hidden):
            status, out, err = self.run_main("load", env=dict(self.env, CLEAN_CONFIG=str(self.file)))
        self.assertEqual(status, 2)
        self.assertEqual(out, "")
        self.assertIn(f"clean: {self.file}: no TOML reader is available", err)
        # Without a file no reader is needed.
        with mock.patch.dict(sys.modules, hidden):
            status, _, _ = self.run_main("load", env=self.env)
        self.assertEqual(status, 0)

    def test_show(self):
        status, out, _ = self.run_main("show", "--config", self.write(
            f'[workspace]\ndirs = ["{self.ws}"]\n'), env=dict(self.env, CLEAN_TMP_AGE_HOURS="5"))
        self.assertEqual(status, 0)
        self.assertIn(f"config file = {self.file}  (flag)", out)
        self.assertIn(f'workspace.dirs = ["{self.ws}"]  (file)', out)
        self.assertIn("workspace.keep_projects = []  (default)", out)
        self.assertIn("thresholds.tmp_clone_hours = 5  (env: CLEAN_TMP_AGE_HOURS)", out)
        self.assertIn("thresholds.pycache_days = 14  (default)", out)
        self.assertEqual(len(out.splitlines()),
                         3 + len(config.THRESHOLDS) + 2 + len(config.SWEEP_LIMITS) + 1 + 3)

    def test_usage(self):
        for argv in ((), ("nope",), ("load", "--config"), ("load", "--config", ""),
                     ("load", "--bogus", "x")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(*argv)[0], 2)

    def test_auto_detected_workspace_is_held_to_the_deny_set(self):
        """A refused first candidate is an error; the next one is not tried."""
        (self.home / "GitHub").symlink_to(self.home)
        (self.home / "Projects").mkdir()
        for command in ("load", "show", "check"):
            with self.subTest(command=command):
                status, out, err = self.run_main(command)
                self.assertEqual(status, 2, out)
                self.assertEqual(out, "")
                self.assertEqual(err, f"clean: auto-detected workspace '{self.home}/GitHub' is "
                                      "your home directory; refusing to treat its children "
                                      "as projects\n")
        (self.home / "GitHub").unlink()
        (self.home / "GitHub").symlink_to(self.home / "Library")
        (self.home / "Library").mkdir()
        status, _, err = self.run_main("load")
        self.assertEqual(status, 2)
        self.assertIn(f"is {self.home}/Library; refusing", err)

    def test_auto_detected_workspace_is_emitted_in_canonical_form(self):
        (self.home / "Projects").symlink_to(self.ws)
        self.assertEqual(values(self.load(), "WORKSPACE_DIR"), [("default", str(self.ws))])
        self.assertEqual(values(self.load(env={"CLEAN_PROJECT_DIR": ""}), "WORKSPACE_DIR"),
                         [("default", str(self.ws))])
        # Not consulted when something else selects the workspace.
        (self.home / "Projects").unlink()
        (self.home / "GitHub").symlink_to(self.home)
        self.assertEqual(values(self.load(env={"CLEAN_PROJECT_DIR": str(self.ws)}),
                                "WORKSPACE_DIR"), [("env", str(self.ws))])
        self.assertEqual(values(self.load(env={"CLEAN_PROJECTS": str(self.ws)}),
                                "WORKSPACE_DIR"), [])

    def test_unexpected_error_is_one_line(self):
        with mock.patch.object(config, "resolve", side_effect=RuntimeError("boom")):
            status, out, err = self.run_main("load")
        self.assertEqual((status, out), (2, ""))
        self.assertEqual(err, "clean: internal error in config.py: RuntimeError: boom\n")

    def test_tool_trees_in_home_are_denied(self):
        """~/.config, ~/.cache, ~/.cargo, ~/.rustup, ~/.elan and their contents;
        ~/.local itself and its share/lib/state trees, but not ~/.local/src."""
        home = str(self.home)
        for name in (".config/clean", ".cache/uv", ".cargo/registry", ".rustup/toolchains",
                     ".elan/toolchains", ".local/share/uv", ".local/lib/python3",
                     ".local/state/x", ".local/src/proj", "code"):
            (self.home / name).mkdir(parents=True)
        tree = "or a folder inside it (a package-manager or toolchain tree)"
        for name in (".config", ".cache", ".cargo", ".rustup", ".elan",
                     ".local/share", ".local/lib", ".local/state"):
            for path in (f"{home}/{name}", str(Path(home, name, os.listdir(Path(home, name))[0]))):
                with self.subTest(path=path):
                    self.assertEqual(config.dangerous(path, home, config.deny_rules(home)),
                                     f"{home}/{name} {tree}")
        self.assertEqual(config.dangerous(f"{home}/.local", home), f"{home}/.local")
        link = self.temp / "to-registry"
        link.symlink_to(self.home / ".cargo" / "registry")
        self.fails(f'[workspace]\ndirs = ["{link}"]\n', f"is {home}/.cargo {tree}; refusing")
        self.fails('[workspace]\ndirs = ["~/.config"]\n', f"is {home}/.config {tree}")
        self.fails('[workspace]\ndirs = ["~/.cache/uv"]\n', f"is {home}/.cache {tree}")
        self.fails('[workspace]\ndirs = ["~/.local"]\n', f"is {home}/.local; refusing")
        self.env_fails(f"{home}/.rustup/toolchains", f"is {home}/.rustup {tree}")
        for ok in ("~/.local/src", "~/code"):
            with self.subTest(path=ok):
                self.assertEqual(values(self.load(f'[workspace]\ndirs = ["{ok}"]\n'),
                                        "WORKSPACE_DIR"), [("file", home + ok[1:])])
        # The default auto-detected workspace is unaffected.
        (self.home / "GitHub").mkdir()
        self.assertEqual(values(self.load(), "WORKSPACE_DIR"), [("default", f"{home}/GitHub")])

    def test_system_tool_trees_with_fixture_paths(self):
        """/usr/local, /opt/homebrew, /Library/Developer and the Homebrew trees,
        substituted by fixture paths so nothing outside the fixture is touched."""
        root = self.temp / "sys"
        for name in ("usr/local/src/proj", "usr/local/Cellar/python", "usr/local/Caskroom/x",
                     "usr/local/Homebrew/Library", "opt/homebrew/lib",
                     "Library/Developer/CommandLineTools"):
            (root / name).mkdir(parents=True)
        trees = tuple(str(root / p) for p in ("opt/homebrew", "usr/local/Cellar",
                                               "usr/local/Caskroom", "usr/local/Homebrew",
                                               "Library/Developer"))
        patch = mock.patch.multiple(config, SYSTEM_TOOL_DENIED=(str(root / "usr/local"),),
                                    SYSTEM_TOOL_TREES=trees)
        patch.start()
        self.addCleanup(patch.stop)
        tree = "or a folder inside it (a package-manager or toolchain tree)"
        local = str(root / "usr/local")
        self.fails(f'[workspace]\ndirs = ["{local}"]\n', f"is {local}; refusing")
        self.fails(f'[workspace]\ndirs = ["{root / "usr"}"]\n', f"is an ancestor of {local}")
        for top, child in (("opt/homebrew", "opt/homebrew/lib"),
                           ("usr/local/Cellar", "usr/local/Cellar/python"),
                           ("usr/local/Caskroom", "usr/local/Caskroom/x"),
                           ("usr/local/Homebrew", "usr/local/Homebrew/Library"),
                           ("Library/Developer", "Library/Developer/CommandLineTools")):
            for path in (root / top, root / child):
                with self.subTest(path=path):
                    self.fails(f'[workspace]\ndirs = ["{path}"]\n', f"is {root / top} {tree}")
        link = self.temp / "to-homebrew"
        link.symlink_to(root / "opt/homebrew/lib")
        self.fails(f'[workspace]\ndirs = ["{link}"]\n', f"is {root / 'opt/homebrew'} {tree}")
        self.env_fails(str(root / "Library/Developer"), f"is {root / 'Library/Developer'} {tree}")
        self.assertEqual(values(self.load(f'[workspace]\ndirs = ["{local}/src"]\n'),
                                "WORKSPACE_DIR"), [("file", f"{local}/src")])

    def test_real_system_tool_paths_are_denied(self):
        """Read-only checks of the real paths that exist on this host."""
        home = str(self.home)
        paths = [p for p in ("/usr/local", "/opt/homebrew", "/usr/local/Cellar",
                             "/usr/local/Caskroom", "/usr/local/Homebrew", "/Library/Developer")
                 if os.path.isdir(p)]
        for top in paths[1:]:
            children = sorted(os.path.join(top, n) for n in os.listdir(top)
                              if os.path.isdir(os.path.join(top, n)))
            paths += children[:1]
        if not paths:
            self.skipTest("none of the tool paths exist on this host")
        for path in paths:
            with self.subTest(path=path):
                self.assertIsNotNone(config.dangerous(path, home, config.deny_rules(home)))

    def test_relocated_tool_homes_are_denied(self):
        tools = self.temp / "tools"
        names = {"CARGO_HOME": "cargo", "RUSTUP_HOME": "rustup", "ELAN_HOME": "elan",
                 "HOMEBREW_CELLAR": "Cellar", "HOMEBREW_REPOSITORY": "Homebrew"}
        for name in names.values():
            (tools / name / "inner").mkdir(parents=True)
        (tools / "prefix" / "src").mkdir(parents=True)
        env = {var: str(tools / name) for var, name in names.items()}
        env["HOMEBREW_PREFIX"] = str(tools / "prefix")
        tree = "or a folder inside it (a package-manager or toolchain tree)"
        for var, name in names.items():
            for path in (tools / name, tools / name / "inner"):
                with self.subTest(var=var, path=path):
                    self.fails(f'[workspace]\ndirs = ["{path}"]\n',
                               f"is {tools / name} ({var})", env=env)
            self.fails(f'[workspace]\ndirs = ["{tools / name / "inner"}"]\n',
                       f"is {tools / name} ({var}) {tree}", env=env)
        self.fails(f'[workspace]\ndirs = ["{tools}"]\n', "is an ancestor of", env=env)
        self.fails(f'[workspace]\ndirs = ["{tools / "prefix"}"]\n',
                   f"is {tools / 'prefix'} (HOMEBREW_PREFIX); refusing", env=env)
        self.env_fails(str(tools / "cargo" / "inner"), f"is {tools / 'cargo'} (CARGO_HOME)",
                       CARGO_HOME=str(tools / "cargo"))
        # Inside the Homebrew prefix stays usable; unset or relative values add nothing.
        self.assertEqual(values(self.load(f'[workspace]\ndirs = ["{tools / "prefix/src"}"]\n',
                                          env=env), "WORKSPACE_DIR"),
                         [("file", str(tools / "prefix/src"))])
        self.load(f'[workspace]\ndirs = ["{tools / "cargo"}"]\n')
        self.load(f'[workspace]\ndirs = ["{tools / "cargo"}"]\n', env={"CARGO_HOME": "cargo"})

    def test_unreadable_parent_is_reported_as_unexaminable(self):
        locked = self.temp / "locked"
        (locked / "inner").mkdir(parents=True)
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o755)
        if os.access(locked, os.X_OK):
            self.skipTest("running as root; permissions are not enforced")
        inner = str(locked / "inner")
        self.fails(f'[workspace]\ndirs = ["{inner}"]\n',
                   f"entry {inner!r} cannot be examined (Permission denied); refusing")
        self.env_fails(inner, "cannot be examined (Permission denied)")
        status, _, err = self.run_main("check", env=dict(
            self.env, CLEAN_CONFIG=self.write(f'[workspace]\ndirs = ["{inner}"]\n')))
        self.assertNotIn("does not exist", err)
        self.fails(f'[workspace]\ndirs = ["{self.temp}/missing"]\n', "does not exist")


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()

    def test_job_environment_passes_config_location(self):
        cwd = os.getcwd()
        os.chdir(self.temp)
        self.addCleanup(os.chdir, cwd)
        env = schedule.job_environment({
            "PATH": "/usr/bin", "HOME": "/nowhere", "CLEAN_CONFIG": "rel/config.toml",
            "XDG_CONFIG_HOME": "xdg", "CLEAN_VENV_AGE_DAYS": "3", "CLEAN_UNRELATED": "x"})
        self.assertEqual(env["CLEAN_CONFIG"], str(self.temp / "rel/config.toml"))
        self.assertEqual(env["XDG_CONFIG_HOME"], str(self.temp / "xdg"))
        self.assertEqual(env["CLEAN_VENV_AGE_DAYS"], "3")
        self.assertNotIn("CLEAN_UNRELATED", env)
        self.assertNotIn("HOME", env)

    def test_file_values_are_not_copied_into_the_job(self):
        cfg = self.temp / "config.toml"
        cfg.write_text("[thresholds]\nvenv_days = 3\npycache_days = 4\n")
        env = schedule.job_environment({"PATH": "/usr/bin", "CLEAN_CONFIG": str(cfg)})
        self.assertEqual({k for k in env if k.startswith("CLEAN_")}, {"CLEAN_CONFIG"})

    def test_only_clean_config_is_new_in_the_allowlist(self):
        names = ("CLEAN_LOW_DISK_GIB", "CLEAN_PROJECT_DIR", "CLEAN_PROJECTS",
                 "CLEAN_KEEP_PROJECTS", "CLEAN_SCRATCH_ROOTS", "CLEAN_SCRATCH_PATTERN",
                 "CLEAN_DOCKER_SEARCH_ROOTS", "CLEAN_SCCACHE_MIN_MIB", "CLEAN_CONFIG",
                 "CLEAN_FOO", "CLEAN_EVENT_FILE", "CLEAN_ACTIVITY_SNAPSHOT")
        env = schedule.job_environment({"PATH": "/usr/bin", **{n: "1" for n in names}})
        self.assertEqual({k for k in env if k.startswith("CLEAN_")},
                         set(names) - {"CLEAN_FOO", "CLEAN_EVENT_FILE", "CLEAN_ACTIVITY_SNAPSHOT"})

    def test_install_rejects_an_invalid_config_before_launchctl(self):
        cfg = self.temp / "config.toml"
        cfg.write_text("[thresholds]\nvenv_day = 3\n")
        plist = self.temp / "job.plist"
        with mock.patch.dict(os.environ, {"CLEAN_CONFIG": str(cfg), "HOME": str(self.temp)}), \
                mock.patch.object(schedule, "launchctl") as launchctl, \
                mock.patch.object(schedule, "disk_floor"):
            with self.assertRaises(ValueError) as caught:
                schedule.install(plist, self.temp / "log", "gui/0", 24)
        self.assertIn(f"{cfg}: unknown key 'thresholds.venv_day'", str(caught.exception))
        launchctl.assert_not_called()
        self.assertFalse(plist.exists())

    def install(self, **environ):
        """install() with launchctl stubbed, a fixture HOME and no other environment."""
        home = self.temp / "home"
        home.mkdir(exist_ok=True)
        plist = home / "job.plist"
        with mock.patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin:/bin",
                                          **environ}, clear=True), \
                mock.patch.object(schedule, "launchctl") as launchctl, \
                mock.patch.object(schedule, "disk_floor"), \
                contextlib.redirect_stdout(io.StringIO()):
            schedule.install(plist, home / "logs/clean.log", "gui/0", 24)
        return launchctl, plist

    def test_install_rejects_a_refused_clean_projects_entry(self):
        home = self.temp / "home"
        (home / "Library").mkdir(parents=True)
        (self.temp / "proj").mkdir()
        for value, message in ((str(home), "is your home directory"),
                               (f"{self.temp}/proj:{home}/Library", f"is {home}/Library"),
                               ("/", "the filesystem root"),
                               (f"{self.temp}/proj:", "CLEAN_PROJECTS contains an empty path"),
                               (str(self.temp / "nope"), "cannot be examined")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as caught:
                    self.install(CLEAN_PROJECTS=value)
                self.assertIn(message, str(caught.exception))
                self.assertFalse((home / "job.plist").exists())
                self.assertFalse((home / "logs").exists())
        launchctl, plist = self.install(CLEAN_PROJECTS=str(self.temp / "proj"))
        self.assertTrue(plist.exists())
        self.assertIn(mock.call("bootstrap", "gui/0", str(plist)), launchctl.call_args_list)

    def test_install_rejects_a_refused_auto_detected_workspace(self):
        home = self.temp / "home"
        home.mkdir()
        (home / "GitHub").symlink_to(home)
        with self.assertRaises(ValueError) as caught:
            self.install()
        self.assertIn("auto-detected workspace", str(caught.exception))
        self.assertFalse((home / "job.plist").exists())


class SweepConfigTests(unittest.TestCase):
    """[scratch] and thresholds.sccache_min_mib: the cache and scratch sweep."""
    setUp = ConfigTests.setUp
    write = ConfigTests.write
    run_main = ConfigTests.run_main
    load = ConfigTests.load
    fails = ConfigTests.fails

    SWEEP_KEYS = {"SCRATCH_ROOT", "SCRATCH_PATTERN"} | {o for *_, o in config.SWEEP_LIMITS}

    def sweep(self, records):
        return [r for r in records if r[0] in self.SWEEP_KEYS]

    def test_validation_errors(self):
        afile = self.temp / "afile"
        afile.write_text("")
        colon = self.temp / "a:b"
        colon.mkdir()
        cases = [
            ("[scratch]\nroot = []\n", "unknown key 'scratch.root' (did you mean 'roots'?)"),
            ("[scratch]\nsccache_min_mib = 5\n",
             "unknown key 'scratch.sccache_min_mib' (it belongs in [thresholds])"),
            ("[thresholds]\nnpx_days = 5\n", "unknown key 'thresholds.npx_days'"),
            ("scratch = 1\n", "'scratch' must be a table"),
            ('[scratch]\nroots = "/x"\n', "scratch.roots must be a list"),
            ("[scratch]\nroots = [1]\n", "scratch.roots must contain only strings"),
            ('[scratch]\nroots = [""]\n', "must not contain an empty string"),
            ('[scratch]\nroots = ["rel"]\n', "must be absolute or start with ~/"),
            ('[scratch]\nroots = ["~root/x"]\n', "~user paths are not supported"),
            (f'[scratch]\nroots = ["{self.temp}/missing"]\n', "does not exist"),
            (f'[scratch]\nroots = ["{afile}"]\n', "is not a directory"),
            (f'[scratch]\nroots = ["{colon}"]\n', "contains ':'"),
            (f'[scratch]\nroots = ["{self.ws}\\n"]\n', "contains a control character"),
            ('[scratch]\nroots = ["/"]\n', "the filesystem root; refusing to sweep it"),
            ('[scratch]\nroots = ["~"]\n', "your home directory; refusing to sweep it"),
            (f'[scratch]\nroots = ["{self.temp}"]\n', "an ancestor of your home directory"),
            ('[scratch]\nroots = ["/usr"]\n', "refusing to sweep it"),
            ('[scratch]\nroots = ["/tmp"]\n', "refusing to sweep it"),
            (f'[scratch]\nroots = ["{config.CHECKOUT}"]\n', "clean's own checkout"),
            ("[scratch]\npattern = 1\n", "scratch.pattern must be a string"),
            ('[scratch]\npattern = ""\n', "scratch.pattern must not be empty"),
            ('[scratch]\npattern = "a/*"\n', "must match a name, not a path"),
            ('[scratch]\npattern = "a\\t*"\n', "contains a control character"),
        ]
        for table, key, *_ in config.SWEEP_LIMITS:
            name = f"{table}.{key}"
            cases += [
                (f'[{table}]\n{key} = "7"\n', f"{name} must be an integer from 1 to 1000000"),
                (f"[{table}]\n{key} = true\n", f"{name} must be an integer"),
                (f"[{table}]\n{key} = 7.0\n", f"{name} must be an integer"),
                (f"[{table}]\n{key} = 0\n", f"{name} must be from 1 to 1000000"),
                (f"[{table}]\n{key} = 1000001\n", f"{name} must be from 1 to 1000000"),
            ]
        for text, message in cases:
            with self.subTest(text=text):
                self.fails(text, message)

    def test_relocated_tool_homes_are_refused_as_scratch_roots(self):
        cargo = self.temp / "tools" / "cargo"
        (cargo / "inner").mkdir(parents=True)
        for root in (cargo, cargo / "inner"):
            with self.subTest(root=root):
                self.fails(f'[scratch]\nroots = ["{root}"]\n',
                           f"is {cargo} (CARGO_HOME)", env={"CARGO_HOME": str(cargo)})
        # Without the variable the same directory is an ordinary root.
        self.load(f'[scratch]\nroots = ["{cargo}"]\n')

    def test_symlink_to_home_is_refused_as_a_scratch_root(self):
        alias = self.temp / "alias"
        alias.symlink_to(self.home)
        self.fails(f'[scratch]\nroots = ["{alias}"]\n', "your home directory")

    def test_overridden_file_values_are_still_validated(self):
        self.fails("[scratch]\nnpx_days = 0\n", "scratch.npx_days",
                   env={"CLEAN_NPX_AGE_DAYS": "7"})
        self.fails('[scratch]\nroots = ["/"]\n', "filesystem root",
                   env={"CLEAN_SCRATCH_ROOTS": str(self.ws)})
        self.fails('[scratch]\npattern = "a/b"\n', "scratch.pattern",
                   env={"CLEAN_SCRATCH_PATTERN": "x*"})

    def test_nothing_is_emitted_without_file_values(self):
        """Defaults and environment values are the helpers' own business."""
        env = {var: "5" for _, _, var, _, _ in config.SWEEP_LIMITS}
        env.update(CLEAN_SCRATCH_ROOTS=str(self.ws), CLEAN_SCRATCH_PATTERN="x*")
        self.assertEqual(self.sweep(self.load()), [])
        self.assertEqual(self.sweep(self.load("")), [])
        self.assertEqual(self.sweep(self.load("", env)), [])
        # Environment values are not validated here; the helper reports them.
        self.assertEqual(self.sweep(self.load("", {"CLEAN_NPX_AGE_DAYS": "abc"})), [])

    def test_limit_precedence(self):
        for table, key, var, default, out in config.SWEEP_LIMITS:
            with self.subTest(key=key):
                text = f"[{table}]\n{key} = 42\n"
                self.assertEqual(self.sweep(self.load(text)), [[out, "file", "42"]])
                self.assertEqual(self.sweep(self.load(text, {var: "9"})), [])
                self.assertEqual(self.sweep(self.load(text, {var: ""})), [[out, "file", "42"]])
                status, shown, _ = self.run_main("show", "--config", self.write(text),
                                                 env=dict(self.env, **{var: "9"}))
                self.assertEqual(status, 0)
                self.assertIn(f"{table}.{key} = 9  (env: {var})", shown)
                status, shown, _ = self.run_main("show", env=self.env)
                self.assertIn(f"{table}.{key} = {default}  (default)", shown)

    def test_roots_and_pattern(self):
        (self.home / "scratch").mkdir()
        alias = self.temp / "alias"
        alias.symlink_to(self.ws)
        text = (f'[scratch]\nroots = ["~/scratch", "{self.ws}", "{alias}"]\n'
                'pattern = "review-*.tmp"\n')
        self.assertEqual(self.sweep(self.load(text)), [
            ["SCRATCH_ROOT", "file", f"{self.home}/scratch"],
            ["SCRATCH_ROOT", "file", str(self.ws)],
            ["SCRATCH_PATTERN", "file", "review-*.tmp"]])
        env = {"CLEAN_SCRATCH_ROOTS": "/elsewhere", "CLEAN_SCRATCH_PATTERN": "x*"}
        self.assertEqual(self.sweep(self.load(text, env)), [])
        empty = {"CLEAN_SCRATCH_ROOTS": "", "CLEAN_SCRATCH_PATTERN": ""}
        self.assertEqual(len(self.sweep(self.load(text, empty))), 3)
        self.assertEqual(self.sweep(self.load("[scratch]\nroots = []\n")), [])
        status, shown, _ = self.run_main("show", "--config", self.write(text),
                                         env=dict(self.env, **env))
        self.assertIn('scratch.roots = ["/elsewhere"]  (env: CLEAN_SCRATCH_ROOTS)', shown)
        self.assertIn('scratch.pattern = "x*"  (env: CLEAN_SCRATCH_PATTERN)', shown)
        status, shown, _ = self.run_main("show", "--config", self.write(text), env=self.env)
        self.assertIn(f'scratch.roots = ["{self.home}/scratch", "{self.ws}"]  (file)', shown)
        status, shown, _ = self.run_main("show", env=self.env)
        self.assertIn("scratch.roots = []  (default)", shown)
        self.assertIn("scratch.pattern = none  (default: mktemp-style names)", shown)



class RetentionConfigTests(unittest.TestCase):
    """[retention] codex_sessions_days: opt-in, file only, a floor of 7."""
    setUp = ConfigTests.setUp
    write = ConfigTests.write
    run_main = ConfigTests.run_main
    load = ConfigTests.load
    fails = ConfigTests.fails
    NAME = "retention.codex_sessions_days"

    def retention(self, records):
        return [r for r in records if r[0].startswith("RETENTION_")]

    def test_validation_errors(self):
        cases = [
            ("[retention]\ncodex_sessions_days = 3\n", f"{self.NAME} must be from 7 to 99999 (got 3)"),
            ("[retention]\ncodex_sessions_days = 6\n", f"{self.NAME} must be from 7 to 99999"),
            ("[retention]\ncodex_sessions_days = 0\n", f"{self.NAME} must be from 7 to 99999"),
            ("[retention]\ncodex_sessions_days = -30\n", f"{self.NAME} must be from 7 to 99999"),
            ("[retention]\ncodex_sessions_days = 100000\n", f"{self.NAME} must be from 7 to 99999"),
            ('[retention]\ncodex_sessions_days = "30"\n', f"{self.NAME} must be an integer from 7"),
            ("[retention]\ncodex_sessions_days = 30.0\n", f"{self.NAME} must be an integer"),
            ("[retention]\ncodex_sessions_days = true\n", f"{self.NAME} must be an integer"),
            ("[retention]\ncodex_session_days = 30\n",
             "unknown key 'retention.codex_session_days' (did you mean 'codex_sessions_days'?)"),
            ("[retention]\nclaude_projects_days = 30\n", "unknown key 'retention.claude_projects_days'"),
            ("[thresholds]\ncodex_sessions_days = 30\n",
             "unknown key 'thresholds.codex_sessions_days'"),
            ("retention = 30\n", "'retention' must be a table"),
        ]
        for text, message in cases:
            with self.subTest(text=text):
                self.fails(text, message)

    def test_off_unless_the_file_sets_it(self):
        self.assertEqual(self.retention(self.load()), [])
        self.assertEqual(self.retention(self.load("")), [])
        self.assertEqual(self.retention(self.load("[retention]\n")), [])
        # No environment variable selects it.
        env = {"RETENTION_CODEX_SESSIONS_DAYS": "7", "CLEAN_CODEX_SESSIONS_DAYS": "7"}
        self.assertEqual(self.retention(self.load("", env)), [])
        status, shown, _ = self.run_main("show", env=self.env)
        self.assertIn(f"{self.NAME} = off  (default)", shown)

    def test_file_value_is_emitted_and_shown(self):
        for days in (7, 30, 99999):
            with self.subTest(days=days):
                text = f"[retention]\ncodex_sessions_days = {days}\n"
                self.assertEqual(self.retention(self.load(text)),
                                 [["RETENTION_CODEX_SESSIONS_DAYS", "file", str(days)]])
                status, shown, _ = self.run_main("show", "--config", self.write(text), env=self.env)
                self.assertEqual(status, 0)
                self.assertIn(f"{self.NAME} = {days}  (file)", shown)


class HomeScratchConfigTests(unittest.TestCase):
    """scratch.home_globs, scratch.cache_globs and thresholds.home_scratch_days:
    file only, emitted only when the file sets them."""
    setUp = ConfigTests.setUp
    write = ConfigTests.write
    run_main = ConfigTests.run_main
    load = ConfigTests.load
    fails = ConfigTests.fails
    KEYS = ("HOME_SCRATCH_DAYS", "HOME_SCRATCH_GLOB", "CACHE_SCRATCH_GLOB")

    def scratch(self, records):
        return [r for r in records if r[0] in self.KEYS]

    def test_pattern_validation(self):
        bad = [
            ('"*"', "must start with at least 3 literal characters before any wildcard"),
            ('"lo*"', "must start with at least 3 literal characters"),
            ('"?oom-*"', "must start with at least 3 literal characters"),
            ('"ab[c]-*"', "must start with at least 3 literal characters"),
            ('"[l]oom-*"', "must start with at least 3 literal characters"),
            ('""', "must not contain an empty string"),
            ('"loom/x*"', "must match a name, not a path (no '/')"),
            ('"/tmp/loom-*"', "must match a name, not a path"),
            ('".cache*"', "must not start with '.'"),
            ('"..."', "must not start with '.'"),
            ('"loom\\\\-*"', "must not contain '\\'"),
            ('"loom-\\t*"', "contains a control character"),
            ('"loom-\\u007f*"', "contains a control character"),
            ("3", "must contain only strings"),
        ]
        for key in ("home_globs", "cache_globs"):
            for value, message in bad:
                with self.subTest(key=key, value=value):
                    self.fails(f"[scratch]\n{key} = [{value}]\n", f"scratch.{key}")
                    self.fails(f"[scratch]\n{key} = [{value}]\n", message)
            with self.subTest(key=key, value="not a list"):
                self.fails(f'[scratch]\n{key} = "loom-*"\n', f"scratch.{key} must be a list of strings")

    def test_threshold_validation(self):
        name = "thresholds.home_scratch_days"
        for value, message in (("0", "must be from 1 to 99999"), ("100000", "must be from 1 to 99999"),
                               ('"7"', "must be an integer"), ("true", "must be an integer"),
                               ("7.0", "must be an integer")):
            with self.subTest(value=value):
                self.fails(f"[thresholds]\nhome_scratch_days = {value}\n", f"{name} {message}")
        self.fails("[scratch]\nhome_scratch_days = 7\n",
                   "unknown key 'scratch.home_scratch_days'")
        self.fails("[thresholds]\nhome_globs = []\n",
                   "unknown key 'thresholds.home_globs' (it belongs in [scratch])")

    def test_accepted_values_are_emitted(self):
        text = ('[scratch]\nhome_globs = ["agent-*", "tmp?x", "abc", "agent-*"]\n'
                'cache_globs = ["wt-[a-z]*"]\n[thresholds]\nhome_scratch_days = 3\n')
        self.assertEqual(self.scratch(self.load(text)), [
            ["HOME_SCRATCH_DAYS", "file", "3"],
            ["HOME_SCRATCH_GLOB", "file", "agent-*"],
            ["HOME_SCRATCH_GLOB", "file", "tmp?x"],
            ["HOME_SCRATCH_GLOB", "file", "abc"],
            ["CACHE_SCRATCH_GLOB", "file", "wt-[a-z]*"]])

    def test_nothing_is_emitted_without_file_values(self):
        env = {"HOME_SCRATCH_DAYS": "1", "HOME_SCRATCH_GLOB": "x*", "CLEAN_HOME_SCRATCH_DAYS": "1",
               "CLEAN_SCRATCH_GLOBS": "loom-*"}
        self.assertEqual(self.scratch(self.load()), [])
        self.assertEqual(self.scratch(self.load("")), [])
        self.assertEqual(self.scratch(self.load("", env)), [])
        self.assertEqual(self.scratch(self.load("[scratch]\nhome_globs = []\n")), [])

    def test_show(self):
        status, shown, _ = self.run_main("show", env=self.env)
        self.assertEqual(status, 0)
        self.assertIn("thresholds.home_scratch_days = 7  (default)", shown)
        self.assertIn("scratch.home_globs = []  (default: built-in loom-<issue>-... shapes only)", shown)
        self.assertIn("scratch.cache_globs = []  (default: built-in loom-<issue>-... shapes only)", shown)
        text = '[scratch]\nhome_globs = ["agent-*"]\n[thresholds]\nhome_scratch_days = 10\n'
        status, shown, _ = self.run_main("show", "--config", self.write(text), env=self.env)
        self.assertIn('scratch.home_globs = ["agent-*"]  (file)', shown)
        self.assertIn("thresholds.home_scratch_days = 10  (file)", shown)


if __name__ == "__main__":
    unittest.main()
