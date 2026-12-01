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
                os.utime(Path(root) / name, (1, 1), follow_symlinks=False)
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


if __name__ == "__main__":
    unittest.main()
