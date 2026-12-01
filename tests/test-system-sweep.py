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

    def run_step(self, preview=False, aggressive=True, projects=None):
        system_sweep.toolchains(preview, aggressive, [self.project] if projects is None else projects,
                                self.processes)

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
        self.run_step(projects=[])
        self.assertEqual(self.records(), {"toolchains": ("skipped", self.records()["toolchains"][1], 0)})
        self.assertEqual(self.log.read_text(), "")
        self.assertTrue(old.exists())


if __name__ == "__main__":
    unittest.main()
