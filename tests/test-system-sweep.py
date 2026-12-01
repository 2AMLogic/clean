#!/usr/bin/env python3
"""Run the system scratch and package cache passes on disposable fixtures."""
import contextlib
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import scratch
import shutil
import system_report
import system_sweep


class SweepTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.root = self.temp / "scratch volume"
        self.root.mkdir()
        self.processes = mock.Mock()
        self.processes.busy.return_value = ""
        self.events = self.temp / "events"
        env = mock.patch.dict(os.environ, {"CLEAN_EVENT_FILE": str(self.events),
                                           "HOME": str(self.temp / "home")})
        env.start()
        self.addCleanup(env.stop)
        self.capture = io.StringIO()
        output = contextlib.redirect_stdout(self.capture)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def age(self, path):
        for root, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                try:
                    os.utime(Path(root) / name, (1, 1), follow_symlinks=False)
                except FileNotFoundError:
                    pass  # git's background maintenance removes its lock file mid-walk
        os.utime(path, (1, 1))

    def folder(self, name):
        path = self.root / name
        path.mkdir()
        (path / "data").write_text("fixture")
        self.age(path)
        return path

    def sweep(self, kind="scratch", preview=False):
        scratch.sweep(self.root, kind, 7, preview, self.processes)

    def test_scratch_preview_groups_and_clean_preserves_boundaries(self):
        old = self.folder("loom-ui.aB3dE6")
        old2 = self.folder("loom-ui.abc123")
        durable = self.folder("archive.backup")
        recent = self.folder("scratch.AbC123")
        open_path = self.folder("busy.AbC123")
        socket_path = self.folder("socket.AbC123")
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(socket_path / "s"))
        self.age(socket_path)
        live_link = old / "symlink"
        live_link.symlink_to(durable, target_is_directory=True)
        self.age(old)
        (recent / "data").touch()
        self.processes.busy.side_effect = lambda path: "open handles" if path == open_path else ""
        self.sweep(preview=True)
        self.assertTrue(old.exists())
        self.assertTrue(old2.exists())
        self.assertIn("2 × loom-ui.*", self.capture.getvalue())
        self.sweep()
        self.assertFalse(old.exists())
        self.assertFalse(old2.exists())
        for path in (durable, recent, open_path, socket_path):
            self.assertTrue((path / "data").exists())
        self.assertIn(b"open handles", self.events.read_bytes())
        self.assertIn(b"recent activity", self.events.read_bytes())

    def test_nested_unpushed_repo_and_stash_are_kept(self):
        stale = self.folder("repo.aB3dE6")
        nested = stale / "subproject"
        def git(*args):
            subprocess.run(["git", "-C", str(nested), *args], check=True, capture_output=True)
        nested.mkdir()
        git("init", "-q")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Fixture")
        git("commit", "-q", "--allow-empty", "-m", "initial")
        self.age(stale)
        self.sweep()
        self.assertTrue(nested.exists())
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        (nested / "untracked").write_text("keep")
        self.age(stale)
        self.sweep()
        self.assertTrue(nested.exists())
        git("stash", "push", "-u", "-m", "local stash")
        self.age(stale)
        self.sweep()
        self.assertTrue(nested.exists())
        git("stash", "clear")
        self.age(stale)
        self.sweep()
        self.assertFalse(stale.exists())

    def test_git_environment_cannot_redirect_wip_inspection(self):
        other = self.temp / "pushed"
        dirty = self.folder("repo.aB3dE6")
        for repo in (other, dirty):
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                            "commit", "-qm", "baseline", "--allow-empty"], check=True)
            subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
        self.age(dirty)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other),
                                          "GIT_INDEX_FILE": str(other / ".git/index")}):
            self.sweep()
        self.assertTrue((dirty / "data").exists())

    def test_launchd_temp_fallback(self):
        process = subprocess.CompletedProcess([], 0, os.fsencode(self.root), b"")
        with mock.patch.dict(os.environ, {"TMPDIR": "", "CLEAN_SCRATCH_ROOTS": ""}), \
             mock.patch("scratch.subprocess.run", return_value=process), mock.patch("scratch.sweep") as sweep:
            scratch.scratch_areas(True, self.processes, 7, 3, 7)
            sweep.assert_any_call(self.root, "tmp", 7, True, self.processes)

    def test_current_journal_cannot_satisfy_temp_recency_guard(self):
        old = self.folder("old.tmp")
        private = self.root / "clean-events.fixture"
        private.mkdir()
        with mock.patch.dict(os.environ, CLEAN_EVENT_FILE=str(private / "events")):
            self.sweep(kind="tmp")
        self.assertTrue(old.exists())
        self.assertIn(b"no recent entries", (private / "events").read_bytes())

    def test_inaccessible_session_root_preserves_other_sweeps(self):
        claude = Path("/private/tmp") / f"claude-{os.getuid()}"
        is_dir = Path.is_dir

        def deny_session(path):
            if path == claude:
                raise PermissionError("unreadable root")
            return is_dir(path)
        with mock.patch.object(Path, "is_dir", deny_session), mock.patch.dict(
                os.environ, TMPDIR="", CLEAN_SCRATCH_ROOTS=str(self.root)), mock.patch(
                    "scratch.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"")), mock.patch(
                    "scratch.sweep") as sweep:
            scratch.scratch_areas(True, self.processes, 7, 3, 7)
        sweep.assert_called_once_with(self.root, "scratch", 7, True, self.processes)
        self.assertIn(b"inspection denied", self.events.read_bytes())

    def test_empty_cache_preview_never_invokes_npm_or_go(self):
        with mock.patch.dict(os.environ, {"GOCACHE": "", "NPM_CONFIG_CACHE": "", "npm_config_cache": ""}), \
             mock.patch("system_sweep.shutil.which", return_value="/usr/local/bin/installed"), \
             mock.patch("system_sweep.subprocess.check_output", side_effect=AssertionError("unexpected command")), \
             mock.patch("system_sweep.subprocess.run", side_effect=AssertionError("unexpected command")):
            system_sweep.go_cache(True)
            system_sweep.npm_caches(True, self.processes, 7)
        self.assertFalse(Path.home().exists())

    def test_unknown_handles_or_recency_keep_candidate(self):
        path = self.folder("unknown.aB3dE6")
        self.processes.busy.side_effect = OSError("lsof unavailable")
        self.sweep()
        self.assertTrue(path.exists())
        with mock.patch("scratch.inspect", side_effect=PermissionError()):
            self.sweep()
        self.assertTrue(path.exists())

    def test_temp_sanity_and_session_names(self):
        old = self.folder("test-suite-0001")
        self.sweep("tmp")
        self.assertTrue(old.exists())
        self.folder("test-suite-0002").touch()
        self.sweep("tmp")
        self.assertFalse(old.exists())
        session = self.folder("9fd34ad6-8752-48c5-ab04-7f9820213b36")
        pid = self.folder("process.pid")
        self.sweep("session", True)
        self.assertIn(str(session), self.capture.getvalue())
        self.sweep("session")
        self.assertFalse(session.exists())
        self.assertTrue(pid.exists())

    def test_snapshots_include_file_and_argv(self):
        scan = scratch.ProcessSnapshot()
        names = b"p123\0\nn" + os.fsencode(self.root / "held" / "file") + b"\0\n"
        with mock.patch("scratch.subprocess.run", return_value=subprocess.CompletedProcess([], 0, names, b"")), \
             mock.patch("scratch.subprocess.check_output", return_value=os.fsencode(self.root / "in argv")):
            self.assertEqual(scan.busy(self.root / "held"), "open handles")
            self.assertIn("process", scan.busy(self.root / "in argv"))
            self.assertFalse(scan.busy(self.root / "idle"))

    def test_npm_and_go_commands_and_sizes(self):
        npx = self.root / "_npx"
        npx.mkdir()
        old = npx / "a1234bc56789def0"
        old.mkdir()
        self.age(old)
        self.folder("_cacache")
        active = npx / "b1234bc56789def0"
        active.mkdir()
        self.age(active)
        self.processes.busy.side_effect = lambda p: "argv" if p == active else ""
        bin_dir = self.temp / "bin"
        bin_dir.mkdir()
        # Stub both tools. They may act only on paths created in this test.
        npm = bin_dir / "npm"
        npm.write_text('#!/bin/sh\ncase "$1" in\nconfig) echo "$CACHE_FIXTURE";;\n'
                       'cache) rm -f "$CACHE_FIXTURE/_cacache/data";;\nesac\n')
        go = bin_dir / "go"
        go.write_text('#!/bin/sh\ncase "$1" in\nenv) echo "$CACHE_FIXTURE/go";;\n'
                      'clean) rm -f "$CACHE_FIXTURE/go/data";;\nesac\n')
        npm.chmod(0o755)
        go.chmod(0o755)
        go_data = self.folder("go") / "data"
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:/bin:/usr/bin", "CACHE_FIXTURE": str(self.root),
                                        "npm_config_cache": str(self.root), "GOCACHE": str(go_data.parent)}):
            system_sweep.npm_caches(True, self.processes, 7)
            system_sweep.go_cache(True)
            self.assertTrue(go_data.exists())
            self.assertTrue(old.exists())
            system_sweep.npm_caches(False, self.processes, 7)
            system_sweep.go_cache(False)
        self.assertTrue(active.exists())
        self.assertFalse(old.exists())
        self.assertFalse(go_data.exists())
        self.assertFalse((self.root / "_cacache/data").exists())
        self.assertIn("after", self.capture.getvalue())

    def test_sccache_limit_stop_and_shard_layout(self):
        key = "abcdef0123456789" * 4
        shard = self.root / "a/b"
        shard.mkdir(parents=True)
        obj = shard / key
        obj.write_bytes(b"compiled")
        unrelated = shard / "myfile"
        unrelated.touch()
        with mock.patch.dict(os.environ, {"SCCACHE_DIR": str(self.root)}), \
             mock.patch("system_sweep.shutil.which", return_value="/fake/sccache"), \
             mock.patch("system_sweep.subprocess.run") as run:
            system_sweep.compiler_cache(False, False, 1)
            system_sweep.compiler_cache(True, True, 1)
            run.assert_not_called()
            self.assertTrue(obj.exists())
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            system_sweep.compiler_cache(False, True, 1)
            run.assert_called_once()
            self.assertFalse(obj.exists())
            self.assertTrue(unrelated.exists())


class VersionedInstallTests(unittest.TestCase):
    """~/.loom/opt/<tool>-<version>: only fixture homes, never the real one."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / "home"
        self.opt = self.home / ".loom/opt"
        self.opt.mkdir(parents=True)
        self.events = self.home.parent / "events"
        empty_path = self.home.parent / "bin"
        empty_path.mkdir()
        env = mock.patch.dict(os.environ, {"CLEAN_EVENT_FILE": str(self.events), "HOME": str(self.home),
                                           "PATH": str(empty_path),
                                           "LOOM_CONFIG_DEFAULTS_FILE": str(self.home / "no-defaults.json"),
                                           "ELAN_HOME": str(self.home / ".elan"),
                                           "RUSTUP_HOME": str(self.home / ".rustup")})
        env.start()
        self.addCleanup(env.stop)
        self.processes = mock.Mock()
        self.processes.busy.return_value = ""
        self.capture = io.StringIO()
        output = contextlib.redirect_stdout(self.capture)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        for version in ("1.0.0", "1.1.0", "1.2.0", "1.3.0"):
            self.install("tool", version)
        self.config = self.home / ".loom/config.json"
        self.config.write_text('{"tool_bin": "/somewhere/tool-1.2.0/bin/tool"}')
        self.age()

    def install(self, tool, version):
        path = self.opt / f"{tool}-{version}"
        for sub in ("node_modules/dep", "xdg/bin", "xdg/cache", "xdg/data", "xdg/state"):
            (path / sub).mkdir(parents=True)
        (path / "package.json").write_text("{}")
        (path / "node_modules/dep/index.js").write_bytes(b"x" * 8192)
        (path / "xdg/cache/blob").write_bytes(b"c" * 8192)
        (path / "xdg/bin/tool").write_text("#!/bin/sh\n")
        (path / "xdg/data/sessions.db").write_text("history")
        (path / "xdg/state/state.json").write_text("{}")
        return path

    def age(self):
        for root, dirs, files in os.walk(self.home, topdown=False):
            for name in dirs + files:
                try:
                    os.utime(Path(root) / name, (1, 1), follow_symlinks=False)
                except FileNotFoundError:
                    pass  # git's background maintenance removes its lock file mid-walk

    def run_step(self, preview=False, aggressive=False, scoped=False, projects=()):
        self.events.write_bytes(b"")
        system_sweep.versioned_installs(preview, self.processes, aggressive, list(projects), scoped)
        return self.records()

    def records(self):
        fields = self.events.read_bytes().split(b"\0")[:-1]
        rows = [tuple(os.fsdecode(f) for f in fields[i:i + 4]) for i in range(0, len(fields), 4)]
        return {Path(path).name: (status, reason, int(size)) for status, path, reason, size in rows}

    def tree(self):
        state = {}
        for root, dirs, files in os.walk(self.home):
            for name in dirs + files:
                path = Path(root) / name
                st = path.lstat()
                data = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
                state[str(path)] = (st.st_mode, st.st_mtime_ns, data)
        return state

    def assert_install_removed_state_kept(self, path):
        self.assertEqual(sorted(p.name for p in path.iterdir()), ["xdg"])
        self.assertEqual(sorted(p.name for p in (path / "xdg").iterdir()), ["data", "state"])
        self.assertEqual((path / "xdg/data/sessions.db").read_text(), "history")

    def test_check_classifies_each_version_and_changes_nothing(self):
        before = self.tree()
        records = self.run_step(preview=True)
        self.assertEqual(self.tree(), before)
        self.assertEqual(records["tool-1.0.0"][0], "would_remove")
        self.assertGreater(records["tool-1.0.0"][2], 16384)
        self.assertEqual(records["tool-1.1.0"][:2], ("kept", "rollback copy (removed only with --aggressive)"))
        self.assertEqual(records["tool-1.2.0"][:2], ("kept", "referenced version"))
        self.assertIn("staged upgrade", records["tool-1.3.0"][1])
        aggressive = self.run_step(preview=True, aggressive=True)
        self.assertEqual(aggressive["tool-1.1.0"][0], "would_remove")
        self.assertEqual(aggressive["tool-1.3.0"][0], "kept")
        self.assertEqual(self.tree(), before)

    def test_live_run_removes_install_and_keeps_user_state(self):
        records = self.run_step()
        self.assertEqual(records["tool-1.0.0"][0], "removed")
        self.assertGreater(records["tool-1.0.0"][2], 16384)
        self.assert_install_removed_state_kept(self.opt / "tool-1.0.0")
        for version in ("1.1.0", "1.2.0", "1.3.0"):
            self.assertTrue((self.opt / f"tool-{version}/node_modules/dep/index.js").exists())
        # What removal leaves behind is reported as kept, not as removable
        # again, and its data and state survive any number of later runs.
        self.age()
        again = self.run_step(preview=True)
        self.assertEqual(again["tool-1.0.0"][:2], ("kept", "install already removed; xdg data and state kept"))
        self.assertGreater(again["tool-1.0.0"][2], 0)
        self.assertEqual(again["tool-1.1.0"][0], "kept")
        self.run_step(aggressive=True)
        self.assert_install_removed_state_kept(self.opt / "tool-1.0.0")
        self.assert_install_removed_state_kept(self.opt / "tool-1.1.0")
        self.assertTrue((self.opt / "tool-1.2.0/package.json").exists())
        self.assertTrue((self.opt / "tool-1.3.0/package.json").exists())

    def test_version_without_user_state_is_removed_entirely(self):
        bare = self.opt / "tool-0.9.0"
        (bare / "lib").mkdir(parents=True)
        (bare / "lib/a.js").write_text("a")
        self.age()
        self.run_step()
        self.assertFalse(bare.exists())

    def test_recent_file_inside_keeps_version(self):
        (self.opt / "tool-1.0.0/xdg/data/sessions.db").touch()
        records = self.run_step()
        self.assertEqual(records["tool-1.0.0"][:2], ("kept", "activity in the last 30 days"))
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    def test_busy_version_is_kept(self):
        self.processes.busy.side_effect = lambda path: "open handles" if path.name == "tool-1.0.0" else ""
        self.assertEqual(self.run_step()["tool-1.0.0"][:2], ("kept", "open handles"))
        self.processes.busy.side_effect = OSError("lsof unavailable")
        self.assertIn("process inspection unavailable", self.run_step()["tool-1.0.0"][1])
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    def test_running_command_line_naming_version_keeps_it(self):
        snapshot = scratch.ProcessSnapshot()
        other = b"n/dev/null\0\n"
        argv = os.fsencode(f"node {self.opt / 'tool-1.0.0'}/node_modules/dep/index.js serve\n")
        with mock.patch("scratch.subprocess.run", return_value=subprocess.CompletedProcess([], 0, other, b"")), \
             mock.patch("scratch.subprocess.check_output", return_value=argv):
            self.processes = snapshot
            records = self.run_step()
        self.assertEqual(records["tool-1.0.0"][:2], ("kept", "running process references path"))
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    def test_live_removal_rechecks_recency(self):
        def touch_during_plan(path):
            (path / "xdg/state/state.json").touch()
            self.processes.busy.side_effect = None
            return ""
        self.processes.busy.side_effect = touch_during_plan
        records = self.run_step()
        self.assertEqual(records["tool-1.0.0"][:2], ("kept", "activity in the last 30 days"))
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    def test_live_removal_rechecks_identity(self):
        def replace_during_plan(path):
            shutil.move(path, self.home / "moved")
            shutil.copytree(self.home / "moved", path, symlinks=True)
            self.processes.busy.side_effect = None
            return ""
        self.processes.busy.side_effect = replace_during_plan
        self.assertEqual(self.run_step()["tool-1.0.0"][:2], ("kept", "entry replaced during scan"))
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    @unittest.skipIf(os.getuid() == 0, "root reads mode 000 files")
    def test_unreadable_config_keeps_everything(self):
        self.config.chmod(0)
        self.addCleanup(self.config.chmod, 0o600)
        records = self.run_step()
        self.assertEqual(len(records), 4)
        for status, reason, _ in records.values():
            self.assertEqual(status, "kept")
            self.assertIn("Loom config unreadable", reason)
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    @unittest.skipIf(os.getuid() == 0, "root reads mode 000 directories")
    def test_unreadable_project_config_keeps_everything(self):
        project = self.home / "projects/a"
        (project / ".loom").mkdir(parents=True)
        (project / ".loom").chmod(0)
        self.addCleanup((project / ".loom").chmod, 0o700)
        records = self.run_step(projects=[project])
        self.assertTrue(all(status == "kept" for status, _, _ in records.values()))

    def test_project_config_reference_counts(self):
        project = self.home / "projects/a"
        (project / ".loom-local").mkdir(parents=True)
        (project / ".loom-local/local.json").write_text('{"tool_version": "1.0.0"}')
        records = self.run_step(preview=True, projects=[project])
        self.assertEqual(records["tool-1.0.0"][:2], ("kept", "referenced version"))

    def test_no_referenced_version_keeps_all(self):
        self.config.unlink()
        records = self.run_step(aggressive=True)
        for name in ("tool-1.0.0", "tool-1.1.0", "tool-1.2.0", "tool-1.3.0"):
            self.assertEqual(records[name][:2], ("kept", "no referenced version of tool found"))
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    def test_symlinked_and_misnamed_entries_are_kept(self):
        target = self.install("elsewhere", "0.1.0")
        shutil.move(target, self.home / "target")
        (self.opt / "tool-0.5.0").symlink_to(self.home / "target", target_is_directory=True)
        misnamed = self.opt / "tool-latest"
        misnamed.mkdir()
        self.age()
        records = self.run_step(aggressive=True)
        self.assertEqual(records["tool-0.5.0"][:2], ("kept", "not a real directory"))
        self.assertEqual(records["tool-latest"][:2], ("kept", "name is not <tool>-<version>"))
        self.assertTrue((self.home / "target/package.json").exists())
        self.assertTrue(misnamed.exists())

    def test_prefix_version_is_not_referenced_and_order_is_numeric(self):
        for version in ("1.2", "1.20", "1.9", "1.10"):
            self.install("opencode", version)
        self.config.write_text('{"bin": "/x/opencode-1.20/bin/opencode", "tool": "/x/tool-1.2.0/bin"}')
        self.age()
        records = self.run_step(preview=True, aggressive=True)
        self.assertEqual(records["opencode-1.20"][:2], ("kept", "referenced version"))
        self.assertEqual(records["opencode-1.2"][0], "would_remove")
        self.assertEqual(records["opencode-1.10"][0], "would_remove")
        self.assertEqual(system_report.version_order("1.10", "1.9"), 1)
        self.assertEqual(system_report.version_order("1.9.3", "1.10.0"), -1)
        self.assertIsNone(system_report.version_order("1.2", "1.2.0"))
        self.assertIsNone(system_report.version_order("1.2.0-rc1", "1.2.0"))
        self.assertIsNone(system_report.install_name("tool-v1.2"))
        # Without --aggressive the rollback copy is 1.10, not the lexically
        # higher 1.9.
        normal = self.run_step(preview=True)
        self.assertEqual(normal["opencode-1.10"][0], "kept")
        self.assertEqual(normal["opencode-1.9"][0], "would_remove")

    def test_scoped_run_skips_step(self):
        before = self.tree()
        records = self.run_step(scoped=True)
        self.assertEqual(records, {"versioned tool installs": ("skipped", "scoped run", 0)})
        self.assertEqual(self.tree(), before)

    def test_failure_part_way_is_reported(self):
        rmtree = shutil.rmtree

        def fail_on_cache(path, *args, **kwargs):
            if Path(path).name == "cache":
                raise PermissionError(13, "Permission denied", str(path))
            return rmtree(path, *args, **kwargs)
        with mock.patch("system_sweep.shutil.rmtree", side_effect=fail_on_cache), \
             self.assertRaises(RuntimeError):
            self.run_step()
        status, reason, size = self.records()["tool-1.0.0"]
        self.assertEqual(status, "failed")
        self.assertIn("removal incomplete after freeing", reason)
        self.assertTrue((self.opt / "tool-1.0.0/xdg/data/sessions.db").exists())
        self.assertGreater(size, 8192)
        self.assertFalse((self.opt / "tool-1.0.0/node_modules").exists())
        self.assertTrue((self.opt / "tool-1.0.0/xdg/cache/blob").exists())

    def test_report_states_sweep_reason(self):
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            system_report.tool_homes(self.home, [])
        self.assertIn("tool-1.1.0/xdg (no reference found in scanned Loom configs or active binary path; "
                      "system sweep keeps it: rollback copy", text.getvalue())
        self.assertIn("tool-1.0.0/xdg (no reference found in scanned Loom configs or active binary path; "
                      "system sweep removes the install", text.getvalue())

    def link_loom(self):
        """Make ~/.loom a symlink to ~/dotloom, as on a relocated volume."""
        real = self.home / "dotloom"
        (self.home / ".loom").rename(real)
        (self.home / ".loom").symlink_to(real, target_is_directory=True)
        return real / "opt"

    def snapshot(self, handles=(), commands=()):
        """A real ProcessSnapshot fed with lsof names and ps command lines."""
        names = b"".join(b"n" + os.fsencode(name) + b"\0\n" for name in ("/dev/null", *handles))
        argv = os.fsencode("".join(line + "\n" for line in ("sh", *commands)))
        run = mock.patch("scratch.subprocess.run", return_value=subprocess.CompletedProcess([], 0, names, b""))
        ps = mock.patch("scratch.subprocess.check_output", return_value=argv)
        run.start()
        ps.start()
        self.addCleanup(run.stop)
        self.addCleanup(ps.stop)
        self.processes = scratch.ProcessSnapshot()

    def test_open_handle_through_symlinked_loom_keeps_version(self):
        real = self.link_loom()
        # lsof reports the real path, never the ~/.loom spelling.
        self.snapshot(handles=[str(real / "tool-1.0.0/node_modules/dep/index.js")])
        records = self.run_step(aggressive=True)
        self.assertEqual(records["tool-1.0.0"][:2], ("kept", "open handles"))
        self.assertTrue((real / "tool-1.0.0/node_modules/dep/index.js").exists())
        self.assertEqual(records["tool-1.1.0"][0], "removed")

    def test_open_handle_through_symlinked_loom_is_rechecked_before_removal(self):
        real = self.link_loom()
        self.snapshot()
        opened = os.fsencode(f"n{real / 'tool-1.0.0/package.json'}\0\n")
        inspect = system_sweep.install_inspect

        def open_after_plan(path, *args, **kwargs):
            # The plan has run; a handle opens before the re-check refreshes.
            scratch.subprocess.run.return_value = subprocess.CompletedProcess([], 0, b"n/dev/null\0\n" + opened, b"")
            return inspect(path, *args, **kwargs)
        with mock.patch("system_sweep.install_inspect", side_effect=open_after_plan):
            records = self.run_step()
        self.assertEqual(records["tool-1.0.0"][:2], ("kept", "open handles"))
        self.assertTrue((real / "tool-1.0.0/package.json").exists())

    def test_command_line_naming_either_spelling_keeps_version(self):
        real = self.link_loom()
        for spelling in (self.opt, real):
            self.snapshot(commands=[f"node {spelling / 'tool-1.0.0'}/node_modules/dep/index.js serve"])
            records = self.run_step()
            self.assertEqual(records["tool-1.0.0"][:2], ("kept", "running process references path"))
            self.assertTrue((real / "tool-1.0.0/package.json").exists())

    def test_referenced_alias_protects_its_target(self):
        self.install("tool", "1.1.5")
        (self.opt / "tool-1.1").symlink_to("tool-1.1.5", target_is_directory=True)
        self.config.write_text('{"a": "/x/tool-1.2.0/bin", "b": "/x/tool-1.1/bin"}')
        self.age()
        records = self.run_step(preview=True, aggressive=True)
        self.assertEqual(records["tool-1.1"][:2], ("kept", "not a real directory"))
        self.assertEqual(records["tool-1.1.5"][:2], ("kept", "referenced through tool-1.1"))
        self.assertEqual(records["tool-1.0.0"][0], "would_remove")
        # An alias naming another tool keeps the target in the same way.
        (self.opt / "other-2.0").symlink_to("tool-1.0.0", target_is_directory=True)
        self.config.write_text('{"a": "/x/tool-1.2.0/bin", "b": "/x/other-2.0/bin"}')
        records = self.run_step(preview=True, aggressive=True)
        self.assertEqual(records["tool-1.0.0"][:2], ("kept", "referenced through other-2.0"))

    def assert_config_fails_closed(self, records, text=""):
        self.assertEqual(len(records), 4)
        for status, reason, _ in records.values():
            self.assertEqual(status, "kept")
            self.assertIn("Loom config unreadable", reason)
            self.assertIn(text, reason)
        self.assertTrue((self.opt / "tool-1.0.0/package.json").exists())

    def test_dangling_symlink_config_keeps_everything(self):
        os.environ["LOOM_TOOL_BIN"] = str(self.opt / "tool-1.2.0/bin/tool")
        self.config.unlink()
        self.config.symlink_to(self.home / "unmounted/dotfiles/config.json")
        self.assert_config_fails_closed(self.run_step(aggressive=True), "config.json")

    def test_directory_config_keeps_everything(self):
        os.environ["LOOM_TOOL_BIN"] = str(self.opt / "tool-1.2.0/bin/tool")
        self.config.unlink()
        self.config.mkdir()
        self.assert_config_fails_closed(self.run_step(aggressive=True), "not a regular file")

    def test_fifo_config_keeps_everything_without_blocking(self):
        self.config.unlink()
        os.mkfifo(self.config)
        self.assert_config_fails_closed(self.run_step(aggressive=True), "not a regular file")

    def test_socket_and_device_configs_keep_everything(self):
        os.environ["LOOM_TOOL_BIN"] = str(self.opt / "tool-1.2.0/bin/tool")
        self.config.unlink()
        self.config.symlink_to("/dev/null")
        self.assert_config_fails_closed(self.run_step(aggressive=True), "not a regular file")
        self.config.unlink()
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        short = Path(tempfile.mkdtemp(prefix="cfg", dir="/tmp"))
        self.addCleanup(shutil.rmtree, short)
        server.bind(str(short / "s"))
        self.config.symlink_to(short / "s")
        self.assert_config_fails_closed(self.run_step(aggressive=True))

    def test_non_utf8_config_keeps_everything(self):
        self.config.write_bytes(b'{"tool_bin": "/x/tool-1.2.0/bin/tool", "n": "\xff"}')
        self.assert_config_fails_closed(self.run_step(aggressive=True), "not UTF-8")

    def test_read_error_mid_file_keeps_everything(self):
        self.config.write_text('{"tool_bin": "/x/tool-1.2.0/bin/tool"}' + " " * (1 << 21))
        read = os.read
        calls = []

        def fail_after_first_chunk(fd, size):
            calls.append(fd)
            if len(calls) > 1:
                raise OSError(5, "Input/output error")
            return read(fd, size)
        with mock.patch("system_report.os.read", side_effect=fail_after_first_chunk):
            records = self.run_step(aggressive=True)
        self.assert_config_fails_closed(records, "Input/output error")

    @unittest.skipIf(os.getuid() == 0, "root searches mode 000 directories")
    def test_unreadable_config_parent_keeps_everything(self):
        os.environ["LOOM_TOOL_BIN"] = str(self.opt / "tool-1.2.0/bin/tool")
        parent = self.home / ".config/loom"
        parent.mkdir(parents=True)
        parent.chmod(0)
        self.addCleanup(parent.chmod, 0o700)
        self.assert_config_fails_closed(self.run_step(aggressive=True), "Permission denied")

    def test_absent_configs_still_count_as_absent(self):
        self.config.unlink()
        os.environ["LOOM_TOOL_BIN"] = str(self.opt / "tool-1.2.0/bin/tool")
        records = self.run_step(preview=True)
        self.assertEqual(records["tool-1.0.0"][0], "would_remove")
        self.assertEqual(records["tool-1.2.0"][:2], ("kept", "referenced version"))

    def test_other_tool_version_key_is_not_a_reference(self):
        for version in ("0.8.0", "0.9.0", "1.0.0"):
            self.install("code", version)
        self.config.write_text('opencode_version = "1.0.0"\nOPEN_CODE_VERSION=1.0.0\n'
                               '{"tool_version": "1.2.0"}')
        self.age()
        records = self.run_step(preview=True, aggressive=True)
        for version in ("0.8.0", "0.9.0", "1.0.0"):
            self.assertEqual(records[f"code-{version}"][:2], ("kept", "no referenced version of code found"))
        # The whole key still counts, including the LOOM_<TOOL>_VERSION form.
        self.config.write_text('{"tool_version": "1.2.0"}')
        os.environ["LOOM_CODE_VERSION"] = "1.0.0"
        records = self.run_step(preview=True, aggressive=True)
        self.assertEqual(records["code-1.0.0"][:2], ("kept", "referenced version"))
        self.assertEqual(records["code-0.8.0"][0], "would_remove")

    def test_directory_name_reference_needs_both_boundaries(self):
        for version in ("1.1.0", "1.2.0", "1.2.0.1", "1.2.0+b1"):
            self.install("opencode", version)
        self.config.write_text('{"a": "/x/xopencode-1.2.0/bin", "b": "/x/opencode-1.2.0.1/bin",'
                               ' "c": "/x/opencode-1.2.0+b1/bin", "tool": "/x/tool-1.2.0/bin"}')
        self.age()
        records = self.run_step(preview=True, aggressive=True)
        self.assertEqual(records["opencode-1.2.0.1"][:2], ("kept", "referenced version"))
        self.assertEqual(records["opencode-1.2.0+b1"][:2], ("kept", "referenced version"))
        self.assertNotEqual(records["opencode-1.2.0"][1], "referenced version")
        self.assertNotEqual(records["opencode-1.1.0"][1], "referenced version")
        self.assertTrue(system_report.runtime_referenced(Path("/r/code-1.0.0"), "/x/code-1.0.0/bin"))
        self.assertFalse(system_report.runtime_referenced(Path("/r/code-1.0.0"), "/x/opencode-1.0.0/bin"))
        self.assertFalse(system_report.runtime_referenced(Path("/r/code-1.0.0"), 'opencode_version: "1.0.0"'))
        self.assertFalse(system_report.runtime_referenced(Path("/r/code-1.0.0"), 'code_version: "1.0.0+b1"'))

    def reset_opt(self, installs):
        shutil.rmtree(self.opt)
        self.opt.mkdir()
        for name in installs:
            self.install(*name.rsplit("-", 1))

    def alias_records(self, installs, aliases, config, aggressive):
        """Classify a fresh ~/.loom/opt; return the records of real directories."""
        self.reset_opt(installs)
        for alias, target in aliases:
            (self.opt / alias).symlink_to(target, target_is_directory=True)
        self.config.write_text(config)
        self.age()
        records = self.run_step(preview=True, aggressive=aggressive)
        return {name: record for name, record in records.items() if not (self.opt / name).is_symlink()}

    def test_alias_never_hides_a_direct_reference(self):
        installs = [f"opencode-{v}" for v in ("0.3.0", "0.5.0", "0.7.0", "0.8.0", "1.0.0")]
        direct = '{"a": "/x/opencode-0.5.0/bin", "b": "/x/opencode-1.0.0/bin"'
        variants = ([("code-0.5", "opencode-0.5.0")],
                    [("code-0.5", "opencode-0.5.0"), ("opencode-0.5", "opencode-0.5.0")],
                    [("opencode-0.5", "opencode-0.5.0"), ("zcode-0.5", "opencode-0.5.0")])
        for aggressive in (False, True):
            baseline = self.alias_records(installs, [], direct + "}", aggressive)
            self.assertEqual(baseline["opencode-0.7.0"][0], "kept")
            self.assertEqual(baseline["opencode-0.8.0"][0], "kept")
            for aliases in variants:
                config = direct + "".join(f', "{alias}": "/x/{alias}/bin"' for alias, _ in aliases) + "}"
                with self.subTest(aggressive=aggressive, aliases=aliases):
                    self.assertEqual(self.alias_records(installs, aliases, config, aggressive), baseline)

    def test_alias_alone_is_not_a_referenced_version(self):
        installs = [f"tool-{v}" for v in ("0.9.0", "1.0.0", "1.1.5", "1.2.0")]
        for config in ('{"bin": "/x/tool-1.1/bin"}', 'tool_version = "1.1"'):
            for aggressive in (False, True):
                with self.subTest(config=config, aggressive=aggressive):
                    records = self.alias_records(installs, [("tool-1.1", "tool-1.1.5")], config, aggressive)
                    self.assertEqual(records["tool-1.1.5"][:2], ("kept", "referenced through tool-1.1"))
                    for version in ("0.9.0", "1.0.0", "1.2.0"):
                        self.assertEqual(records[f"tool-{version}"][:2],
                                         ("kept", "no referenced version of tool found"))
        text = io.StringIO()
        with contextlib.redirect_stdout(text):
            system_report.tool_homes(self.home, [])
        self.assertIn("tool-1.1.5/xdg (system sweep keeps it: referenced through tool-1.1)", text.getvalue())
        self.assertNotIn("tool-1.1.5/xdg (no reference found", text.getvalue())

    def test_adding_an_alias_never_makes_a_kept_version_removable(self):
        tools = [f"tool-{v}" for v in ("1.0.0", "1.1.0", "1.2.0", "1.3.0")]
        opencode = [f"opencode-{v}" for v in ("0.3.0", "0.5.0", "0.7.0", "1.0.0")]
        fixtures = ((tools, '{"a": "/x/tool-1.2.0/bin"}'),
                    (tools, '{}'),
                    (tools + opencode, '{"a": "/x/tool-1.3.0/bin", "b": "/x/opencode-0.5.0/bin"}'))
        for installs, config in fixtures:
            for aggressive in (False, True):
                baseline = self.alias_records(installs, [], config, aggressive)
                for target in installs:
                    tool, version = target.rsplit("-", 1)
                    for alias in (f"{tool}-{version}.99", "alias-9.9"):
                        with self.subTest(config=config, aggressive=aggressive, alias=alias, target=target):
                            records = self.alias_records(
                                installs, [(alias, target)],
                                config[:-1] + (", " if config != "{}" else "") + f'"z": "/x/{alias}/bin"}}',
                                aggressive)
                            self.assertEqual(records[target][0], "kept")
                            for name, (status, _, _) in baseline.items():
                                if status == "kept":
                                    self.assertEqual(records[name][0], "kept", name)


class SessionHistoryTests(unittest.TestCase):
    """[retention] codex_sessions_days on a fixture HOME only."""

    OLD = 40 * 86400

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.home = self.temp / "home"
        self.codex = self.home / ".codex"
        self.root = self.codex / "sessions"
        self.root.mkdir(parents=True)
        self.processes = mock.Mock()
        self.processes.busy.return_value = ""
        self.events = self.temp / "events"
        env = mock.patch.dict(os.environ, {"CLEAN_EVENT_FILE": str(self.events),
                                           "HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.capture = io.StringIO()
        output = contextlib.redirect_stdout(self.capture)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def file(self, rel, old=True, data="x" * 100):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        if old:
            stamp = time.time() - self.OLD
            os.utime(path, (stamp, stamp))
        return path

    def tree(self):
        result = set()
        for root, dirs, files in os.walk(self.home):
            for name in dirs + files:
                result.add(os.path.relpath(os.path.join(root, name), self.home))
        return result

    def recorded(self):
        if not self.events.exists():
            return []
        fields = self.events.read_bytes().split(b"\0")[:-1]
        return [tuple(os.fsdecode(f) for f in fields[i:i + 4]) for i in range(0, len(fields), 4)]

    def run_step(self, preview, days=30):
        system_sweep.session_history(preview, self.processes, days)

    def fixture(self):
        self.old = self.file("2025/01/02/rollout-2025-01-02T10-00-00-a.jsonl")
        self.old2 = self.file("2025/01/03/rollout-2025-01-03T10-00-00-b.jsonl.gz")
        self.new = self.file("2025/01/03/rollout-2025-01-03T11-00-00-c.jsonl", old=False)
        self.open = self.file("2025/02/01/rollout-2025-02-01T10-00-00-d.jsonl")
        self.other = self.file("2025/02/01/notes.jsonl")
        self.sqlite = self.file("2025/02/01/rollout-x.sqlite")
        self.index = self.file("session_index.jsonl")
        self.loose = self.file("rollout-loose.jsonl")  # outside the dated layout
        self.badday = self.file("2025/02/99/rollout-2025-02-99-e.jsonl")
        self.linked = self.file("2025/03/01/rollout-2025-03-01-f.jsonl")
        os.link(self.linked, self.temp / "elsewhere")
        outside = self.temp / "outside"
        outside.mkdir()
        target = outside / "rollout-2025-03-02-g.jsonl"
        target.write_text("outside")
        stamp = time.time() - self.OLD
        os.utime(target, (stamp, stamp))
        (self.root / "2025/03/02").mkdir(parents=True)
        (self.root / "2025/03/02/rollout-2025-03-02-g.jsonl").symlink_to(target)
        (self.root / "2025/03/03").symlink_to(outside, target_is_directory=True)
        for name in ("auth.json", "config.toml", "history.jsonl", "session_index.jsonl",
                     "thread_history_1.sqlite", "thread_history_1.sqlite-wal"):
            path = self.codex / name
            path.write_text("keep")
            os.utime(path, (stamp, stamp))
        self.processes.busy.side_effect = lambda path: "open handles" if Path(path) == self.open else ""
        self.target = target

    def test_check_mode_reports_and_changes_nothing(self):
        self.fixture()
        before = self.tree()
        self.run_step(preview=True)
        self.assertEqual(self.tree(), before)
        events = self.recorded()
        would = [e for e in events if e[0] == "would_remove"]
        self.assertEqual(len(would), 1)
        self.assertEqual(would[0][2], "2 rollout files older than 30 days")
        self.assertEqual(int(would[0][3]), sum(p.stat().st_blocks * 512 for p in (self.old, self.old2)))
        kept = {e[2] for e in events if e[0] == "kept"}
        self.assertIn("1 rollout files, recent", kept)
        self.assertIn("1 rollout files, open", kept)
        self.assertIn("1 rollout files, hard-linked elsewhere", kept)
        self.assertFalse(any(e[0] == "removed" for e in events))

    def test_clean_mode_removes_only_old_unopened_rollouts(self):
        self.fixture()
        before = self.tree()
        self.run_step(preview=False)
        gone = before - self.tree()
        self.assertEqual(gone, {".codex/sessions/2025/01/02",
                                ".codex/sessions/2025/01/02/rollout-2025-01-02T10-00-00-a.jsonl",
                                ".codex/sessions/2025/01/03/rollout-2025-01-03T10-00-00-b.jsonl.gz"})
        for path in (self.new, self.open, self.other, self.sqlite, self.index, self.loose,
                     self.badday, self.linked, self.target):
            self.assertTrue(path.exists(), path)
        self.assertTrue((self.root / "2025/03/02/rollout-2025-03-02-g.jsonl").is_symlink())
        self.assertTrue(self.root.is_dir())
        for name in ("auth.json", "config.toml", "history.jsonl", "session_index.jsonl",
                     "thread_history_1.sqlite", "thread_history_1.sqlite-wal"):
            self.assertEqual((self.codex / name).read_text(), "keep")
        removed = [e for e in self.recorded() if e[0] == "removed"]
        self.assertEqual(len(removed), 1)
        self.assertEqual(removed[0][2], "2 rollout files older than 30 days")
        self.assertGreater(int(removed[0][3]), 0)

    def test_emptied_date_directories_go_but_sessions_stays(self):
        self.file("2024/12/31/rollout-a.jsonl")
        self.file("2024/11/30/rollout-b.jsonl")
        (self.root / "2023/01/01").mkdir(parents=True)  # empty already: not ours to remove
        self.run_step(preview=False)
        self.assertEqual(sorted(os.listdir(self.root)), ["2023"])
        self.assertTrue((self.root / "2023/01/01").is_dir())
        # Everything emptied, root kept.
        self.file("2022/01/01/rollout-c.jsonl")
        (self.root / "2023/01/01").rmdir()
        (self.root / "2023/01").rmdir()
        (self.root / "2023").rmdir()
        self.run_step(preview=False)
        self.assertTrue(self.root.is_dir())
        self.assertEqual(os.listdir(self.root), [])

    def test_failed_snapshot_keeps_everything(self):
        self.fixture()
        before = self.tree()
        self.processes.busy.side_effect = OSError("incomplete lsof scan")
        self.run_step(preview=False)
        self.assertEqual(self.tree(), before)
        events = self.recorded()
        self.assertEqual([e[0] for e in events], ["kept"])
        self.assertIn("process snapshot unavailable: incomplete lsof scan", events[0][2])

    def test_snapshot_failing_midway_keeps_the_rest(self):
        self.file("2025/01/01/rollout-a.jsonl")
        self.file("2025/01/02/rollout-b.jsonl")
        calls = []

        def busy(path):
            calls.append(path)
            if len(calls) > 1:
                raise OSError("lsof timed out")
            return ""
        self.processes.busy.side_effect = busy
        self.run_step(preview=False)
        self.assertTrue((self.root / "2025/01/01/rollout-a.jsonl").exists())
        self.assertTrue((self.root / "2025/01/02/rollout-b.jsonl").exists())
        kept = [e for e in self.recorded() if e[0] == "kept"]
        self.assertIn("process snapshot unavailable: lsof timed out", kept[0][2])

    def test_symlinked_root_or_codex_is_refused(self):
        real = self.temp / "real-sessions"
        target = real / "2025/01/01/rollout-a.jsonl"
        target.parent.mkdir(parents=True)
        target.write_text("x")
        os.utime(target, (1, 1))
        self.root.rmdir()
        self.root.symlink_to(real, target_is_directory=True)
        self.run_step(preview=False)
        self.assertTrue(target.exists())
        self.assertEqual(self.recorded()[0][0], "skipped")
        self.processes.busy.assert_not_called()
        # ~/.codex itself a link: also refused.
        self.root.unlink()
        moved = self.temp / "codex-real"
        self.codex.rename(moved)
        (moved / "sessions").symlink_to(real, target_is_directory=True)
        self.codex.symlink_to(moved, target_is_directory=True)
        self.events.unlink()
        self.run_step(preview=False)
        self.assertTrue(target.exists())
        self.assertEqual(self.recorded()[0][0], "skipped")

    def test_missing_root_examines_nothing(self):
        self.root.rmdir()
        self.run_step(preview=False)
        self.assertEqual(self.recorded(), [])
        self.processes.busy.assert_not_called()

    def test_main_runs_the_step_only_when_asked(self):
        with mock.patch.object(system_sweep, "ProcessSnapshot", return_value=self.processes), \
             mock.patch.object(system_sweep, "npm_caches"), \
             mock.patch.object(system_sweep, "go_cache"), \
             mock.patch.object(system_sweep, "compiler_cache"), \
             mock.patch.object(system_sweep, "scratch_areas"), \
             mock.patch.object(system_sweep, "session_history") as step:
            with mock.patch.object(sys, "argv", ["system_sweep.py", "--mode", "clean"]):
                self.assertEqual(system_sweep.main(), 0)
            step.assert_not_called()
            self.assertNotIn("Session history", self.capture.getvalue())
            with mock.patch.object(sys, "argv", ["system_sweep.py", "--mode", "check",
                                                 "--codex-sessions-days", "30"]):
                self.assertEqual(system_sweep.main(), 0)
            step.assert_called_once_with(True, self.processes, 30)
            self.assertIn("Session history", self.capture.getvalue())
            for bad in ("3", "6", "abc", "7.5", "100000", "-30"):
                with self.subTest(bad=bad), \
                     mock.patch.object(sys, "argv", ["system_sweep.py", "--mode", "clean",
                                                     "--codex-sessions-days", bad]), \
                     contextlib.redirect_stderr(io.StringIO()), \
                     self.assertRaises(SystemExit):
                    system_sweep.main()
            self.assertEqual(step.call_count, 1)


class ToolchainTests(unittest.TestCase):
    """Stub elan, rustup and git log their arguments and act only on the
    fixture homes named by ELAN_HOME and RUSTUP_HOME."""
    HOST = "aarch64-apple-darwin"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.elan = self.temp / "elan"
        self.rustup = self.temp / "rustup"
        self.log = self.temp / "log"
        self.log.touch()
        self.events = self.temp / "events"
        bin_dir = self.temp / "bin"
        bin_dir.mkdir()
        stubs = {
            "elan": 'case "$*" in\n'
                    '"toolchain gc --json") printf %s "$GC_JSON"; exit "${GC_STATUS:-0}";;\n'
                    '"toolchain uninstall "*) [ -z "$FAIL_UNINSTALL" ] || exit 1\n'
                    '  rm -rf "$ELAN_HOME/toolchains/$(printf %s "$3" | sed "s#/#--#g; s#:#---#g")";;\n'
                    'esac\n',
            "rustup": 'case "$*" in\n'
                      '"toolchain uninstall "*) [ -z "$FAIL_UNINSTALL" ] || exit 1; rm -rf "$RUSTUP_HOME/toolchains/$3";;\n'
                      'esac\n',
            "git": 'case "$*" in\n'
                   '*"worktree list"*) [ -z "$GIT_FAIL" ] || exit 128\n'
                   '  printf "worktree %s\\n" "$3"; [ -z "$EXTRA_WORKTREE" ] || printf "worktree %s\\n" "$EXTRA_WORKTREE";;\n'
                   'esac\n',
        }
        for name, body in stubs.items():
            stub = bin_dir / name
            stub.write_text(f'#!/bin/sh\necho "{name} $* ELAN_HOME=$ELAN_HOME RUSTUP_HOME=$RUSTUP_HOME '
                            f'RUSTUP_TOOLCHAIN=$RUSTUP_TOOLCHAIN PWD=$PWD" >> "$LOG"\n' + body)
            stub.chmod(0o755)
        self.env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(self.temp / "home"),
                    "ELAN_HOME": str(self.elan), "RUSTUP_HOME": str(self.rustup), "LOG": str(self.log),
                    "CLEAN_EVENT_FILE": str(self.events), "GC_JSON": "", "RUSTUP_TOOLCHAIN": ""}
        env = mock.patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        for key in ("GC_STATUS", "FAIL_UNINSTALL", "GIT_FAIL", "EXTRA_WORKTREE", "ELAN_TOOLCHAIN"):
            os.environ.pop(key, None)
        cwd = os.getcwd()
        os.chdir(self.temp)
        self.addCleanup(os.chdir, cwd)
        self.processes = mock.Mock()
        self.processes.busy.return_value = ""
        self.capture = io.StringIO()
        output = contextlib.redirect_stdout(self.capture)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)
        self.project = self.temp / "workspace/app"
        (self.project / ".git").mkdir(parents=True)

    def toolchain(self, home, name, recent=False):
        path = home / "toolchains" / name
        (path / "bin").mkdir(parents=True)
        (path / "bin/tool").write_bytes(b"x" * 8192)
        if not recent:
            for p in (path / "bin/tool", path / "bin", path):
                os.utime(p, (1, 1))
        return path

    def rust(self, name, recent=False):
        return self.toolchain(self.rustup, f"{name}-{self.HOST}", recent)

    def settings(self, text='default_toolchain = "stable-aarch64-apple-darwin"\n'):
        self.rustup.mkdir(exist_ok=True)
        (self.rustup / "settings.toml").write_text(text)

    def run_step(self, preview=False, aggressive=True, projects=None, scoped=False):
        system_sweep.toolchains(preview, aggressive, [self.project] if projects is None else projects,
                                scoped, self.processes)

    def records(self):
        if not self.events.exists():
            return {}
        fields = [os.fsdecode(f) for f in self.events.read_bytes().split(b"\0")[:-1]]
        return {fields[i + 1]: (fields[i], fields[i + 2], int(fields[i + 3])) for i in range(0, len(fields), 4)}

    def calls(self, word):
        return [line for line in self.log.read_text().splitlines() if word in line]

    def rust_matrix(self):
        self.settings('default_toolchain = "stable-aarch64-apple-darwin"\n'
                      '[overrides]\n"/elsewhere" = "1.80.0-aarch64-apple-darwin"\n')
        (self.project / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.75"\n')
        worktree = self.temp / "outside/feature"
        worktree.mkdir(parents=True)
        (worktree / "rust-toolchain").write_text("nightly-2026-06-09\n")
        os.environ["EXTRA_WORKTREE"] = str(worktree)
        os.environ["RUSTUP_TOOLCHAIN"] = "1.81.0"
        target = self.temp / "sdk/rust"
        target.mkdir(parents=True)
        (self.rustup / "toolchains").mkdir(parents=True, exist_ok=True)
        (self.rustup / "toolchains/solana").symlink_to(target)
        expected = {
            self.rust("stable"): "default",
            self.rust("1.80.0"): "override for /elsewhere",
            self.rust("1.81.0"): "RUSTUP_TOOLCHAIN",
            self.rust("1.75.2"): f"pinned by {self.project / 'rust-toolchain.toml'}",
            self.rust("nightly-2026-06-09"): f"pinned by {worktree / 'rust-toolchain'}",
            self.rust("1.70.0", recent=True): "recently installed",
            self.rustup / "toolchains/solana": "custom (linked or non-standard name)",
            self.toolchain(self.rustup, "my-build"): "custom (linked or non-standard name)",
        }
        removable = [self.rust("nightly"), self.rust("1.60.0")]
        return expected, removable

    def test_rustup_keep_matrix_and_uninstall_arguments(self):
        expected, removable = self.rust_matrix()
        self.run_step(preview=False, aggressive=False)
        records = self.records()
        for path in removable:
            self.assertEqual(records[str(path)][:2], ("kept", "needs --aggressive"))
            self.assertGreater(records[str(path)][2], 0)
        self.assertIn("reclaimable with --aggressive", self.capture.getvalue())
        self.assertEqual(self.calls("uninstall"), [])
        self.events.unlink()
        self.run_step()
        records = self.records()
        for path, reason in expected.items():
            self.assertEqual(records[str(path)][:2], ("kept", reason), path)
            self.assertTrue(os.path.lexists(path))
        for path in removable:
            self.assertEqual(records[str(path)][0], "removed")
            self.assertGreater(records[str(path)][2], 0)
            self.assertFalse(path.exists())
        uninstalls = self.calls("uninstall")
        self.assertEqual(sorted(line.split()[3] for line in uninstalls),
                         sorted(path.name for path in removable))
        for line in uninstalls:
            self.assertIn("RUSTUP_TOOLCHAIN= ", line)
            self.assertIn("PWD=/", line)
            self.assertIn(f"RUSTUP_HOME={self.rustup} ", line)
        self.assertTrue((self.temp / "sdk/rust").is_dir())

    def test_check_runs_no_command_against_real_homes(self):
        _, removable = self.rust_matrix()
        self.toolchain(self.elan, "leanprover--lean4---v4.5.0")
        os.environ["GC_JSON"] = '{"unused_toolchains": ["leanprover/lean4:v4.5.0"]}'
        self.run_step(preview=True)
        records = self.records()
        for path in removable + [self.elan / "toolchains/leanprover--lean4---v4.5.0"]:
            self.assertEqual(records[str(path)][0], "would_remove")
            self.assertTrue(path.exists())
        self.assertEqual(self.calls("uninstall"), [])
        self.assertEqual([line for line in self.log.read_text().splitlines() if line.startswith("rustup ")], [])
        gc = self.calls("elan toolchain gc")
        self.assertEqual(len(gc), 1)
        self.assertNotIn(f"ELAN_HOME={self.elan} ", gc[0])
        self.assertIn("reclaimable", self.capture.getvalue())

    def test_channel_matching_table(self):
        def keeps(spec, name):
            return system_sweep.rust_matches(spec, self.rustup / "toolchains" / f"{name}-{self.HOST}")
        for spec, name, kept in (
                ("stable", "stable", True), ("stable", "beta", False), ("stable", "1.75.0", False),
                ("1.75", "1.75.0", True), ("1.75", "1.75.3", True), ("1.75", "1.75", True),
                ("1.75", "1.76.0", False), ("1.7", "1.75.0", False), ("1.75.0", "1.75.0", True),
                ("1.75.0", "1.75.1", False), ("nightly", "nightly", True),
                ("nightly", "nightly-2026-06-09", False), ("nightly-2026-06-09", "nightly-2026-06-09", True),
                ("nightly-2026-06-09", "nightly", False), ("nightly-2026-06-09", "nightly-2026-06-10", False),
                (f"stable-{self.HOST}", "stable", True), (f"nightly-2026-06-09-{self.HOST}", "nightly-2026-06-09", True)):
            self.assertEqual(keeps(spec, name), kept, (spec, name))
        forms = {"rust-toolchain.toml": '[toolchain]\nchannel = "1.75"\ncomponents = ["clippy"]\n',
                 "rust-toolchain": "nightly-2026-06-09\n"}
        for name, text in forms.items():
            (self.temp / name).write_text(text)
        self.assertEqual(system_sweep.rust_pin(self.temp / "rust-toolchain.toml"), "1.75")
        self.assertEqual(system_sweep.rust_pin(self.temp / "rust-toolchain"), "nightly-2026-06-09")
        (self.temp / "rust-toolchain").write_text('[toolchain]\nchannel = "beta"\n')
        self.assertEqual(system_sweep.rust_pin(self.temp / "rust-toolchain"), "beta")

    def test_pins_found_to_depth_four_skipping_build_trees(self):
        for rel in ("a/b/c/rust-toolchain", "a/b/c/d/rust-toolchain", "target/x/rust-toolchain",
                    "node_modules/rust-toolchain", "x/.git/rust-toolchain"):
            (self.project / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.project / rel).write_text("stable\n")
        files, unreadable = system_sweep.pin_files([self.project], system_sweep.RUST_PINS)
        self.assertEqual(files, [self.project / "a/b/c/rust-toolchain"])
        self.assertEqual(unreadable, [])

    def test_malformed_pin_keeps_every_rustup_toolchain(self):
        self.settings()
        bad = self.project / "tools/rust-toolchain.toml"
        bad.parent.mkdir()
        bad.write_text('[toolchain\nchannel = "1.75"\n')
        old = self.rust("1.60.0")
        lean = self.toolchain(self.elan, "leanprover--lean4---v4.5.0")
        os.environ["GC_JSON"] = '{"unused_toolchains": ["leanprover/lean4:v4.5.0"]}'
        self.run_step()
        records = self.records()
        self.assertEqual(records[str(old)][:2], ("kept", f"keep set incomplete: {bad}"))
        self.assertTrue(old.exists())
        self.assertEqual(records[str(lean)][0], "removed")
        self.assertEqual([line.split()[3] for line in self.calls("uninstall")], ["leanprover/lean4:v4.5.0"])

    def test_unreadable_settings_and_failed_worktree_list_fail_closed(self):
        old = self.rust("1.60.0")
        self.run_step()
        self.assertEqual(self.records()[str(old)][:2],
                         ("kept", f"keep set incomplete: {self.rustup / 'settings.toml'}"))
        self.events.unlink()
        self.settings()
        lean = self.toolchain(self.elan, "leanprover--lean4---v4.5.0")
        os.environ["GC_JSON"] = '{"unused_toolchains": ["leanprover/lean4:v4.5.0"]}'
        os.environ["GIT_FAIL"] = "1"
        self.run_step()
        records = self.records()
        for path in (old, lean):
            self.assertEqual(records[str(path)][:2],
                             ("kept", f"keep set incomplete: git worktree list in {self.project}"))
            self.assertTrue(path.exists())
        self.assertEqual(self.calls("uninstall"), [])

    def test_elan_candidates_minus_workspace_pins(self):
        self.settings()
        (self.project / "lean-toolchain").write_text("leanprover/lean4:v4.9.0\n")
        pinned = self.toolchain(self.elan, "leanprover--lean4---v4.9.0")
        unused = self.toolchain(self.elan, "leanprover--lean4---v4.5.0")
        in_use = self.toolchain(self.elan, "leanprover--lean4---v4.20.0")
        recent = self.toolchain(self.elan, "leanprover--lean4---v4.21.0", recent=True)
        (self.elan / "toolchains/local").symlink_to(self.temp)
        os.environ["GC_JSON"] = ('{"unused_toolchains": ["leanprover/lean4:v4.9.0", "leanprover/lean4:v4.5.0", '
                                 '"leanprover/lean4:v4.21.0", "local"]}')
        self.run_step()
        records = self.records()
        self.assertEqual(records[str(pinned)][:2], ("kept", f"pinned by {self.project / 'lean-toolchain'}"))
        self.assertEqual(records[str(in_use)][:2], ("kept", "in use (elan toolchain gc)"))
        self.assertEqual(records[str(recent)][:2], ("kept", "recently installed"))
        self.assertEqual(records[str(self.elan / "toolchains/local")][:2], ("kept", "custom (linked toolchain)"))
        self.assertEqual(records[str(unused)][0], "removed")
        self.assertFalse(unused.exists())
        self.assertEqual([line.split()[3] for line in self.calls("uninstall")], ["leanprover/lean4:v4.5.0"])
        self.assertIn("PWD=/", self.calls("uninstall")[0])

    def test_failed_mirror_query_keeps_every_elan_toolchain(self):
        unused = self.toolchain(self.elan, "leanprover--lean4---v4.5.0")
        os.environ["GC_JSON"] = "not json"
        self.run_step()
        self.assertEqual(self.records()[str(unused)][:2],
                         ("kept", f"keep set incomplete: elan toolchain gc --json (mirror of {self.elan})"))
        self.assertEqual(self.calls("uninstall"), [])

    def test_failed_uninstall_is_reported_and_directory_untouched(self):
        self.settings()
        old = self.rust("1.60.0")
        os.environ["FAIL_UNINSTALL"] = "1"
        self.run_step()
        self.assertEqual(self.records()[str(old)][0], "failed")
        self.assertTrue((old / "bin/tool").exists())

    def test_busy_toolchain_is_kept(self):
        self.settings()
        old = self.rust("1.60.0")
        self.processes.busy.side_effect = lambda path: "open handles" if path == old else ""
        self.run_step()
        self.assertEqual(self.records()[str(old)][:2], ("kept", "open handles"))
        self.assertEqual(self.calls("uninstall"), [])

    def test_scoped_run_skips_with_one_line(self):
        self.settings()
        old = self.rust("1.60.0")
        self.run_step(scoped=True)
        self.assertEqual(self.records(), {"toolchains": ("skipped", self.records()["toolchains"][1], 0)})
        self.assertEqual(self.log.read_text(), "")
        self.assertTrue(old.exists())

    def test_unscoped_run_without_projects_removes_nothing(self):
        self.settings()
        old = self.rust("1.60.0")
        self.run_step(projects=[])
        self.assertEqual(self.records()[str(old)][0], "kept")
        self.assertIn("keep set incomplete", self.records()[str(old)][1])
        self.assertEqual(self.calls("uninstall"), [])
        self.assertTrue(old.exists())

    def test_main_passes_project_and_scoped_to_the_step(self):
        cases = ((["--project", "/a", "--project", "/b"], [Path("/a"), Path("/b")], False),
                 (["--scoped", "--project", "/a"], [Path("/a")], True),
                 ([], [], False))
        for extra, projects, scoped in cases:
            with mock.patch.object(sys, "argv", ["system_sweep.py", "--mode", "check", *extra]), \
                 mock.patch.object(system_sweep, "toolchains") as step, \
                 mock.patch.object(system_sweep, "npm_caches"), mock.patch.object(system_sweep, "go_cache"), \
                 mock.patch.object(system_sweep, "compiler_cache"), mock.patch.object(system_sweep, "scratch_areas"), \
                 mock.patch.object(system_sweep, "versioned_installs"):
                system_sweep.main()
            self.assertEqual(step.call_args[0][2:4], (projects, scoped))


if __name__ == "__main__":
    unittest.main()
