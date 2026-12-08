"""Public CLI, isolated homes and projects, with no live system cleanup."""
import fcntl
import json
import os
import pty
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "cleanup.sh"


class Fleet(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.project = self.root / "work spaces" / "first"
        self.other = self.project.parent / "sibling"
        self.nested = self.project / "nested"
        for p in (self.project, self.other, self.nested):
            p.mkdir(parents=True)
            f = p / "old file.pyc"
            f.write_bytes(b"stale" * 4000)
            os.utime(f, (1, 1))
        (self.nested / ".git").mkdir()
        self.env = dict(HOME=str(self.root), TMPDIR=str(self.root),
                        CLEAN_PROJECT_DIR=str(self.project.parent),
                        PATH=f"{self.bin}:/usr/bin:/bin", LC_ALL="C")
        self.link = self.bin / "clean"
        self.link.symlink_to(SCRIPT)
        self.logs = self.root / ".clean/logs"

    def cli(self, *args, **env):
        return subprocess.run([self.link, *args], env=dict(self.env, **env),
                              capture_output=True, text=True)

    def stub(self, cmd, body):
        script = self.bin / cmd
        script.write_text("#!/bin/sh\n" + body + "\n")
        script.chmod(0o755)

    def test_scoped_json_check_then_clean(self):
        args = ["--projects-only", "--json", "--project", str(self.project)]
        preview = self.cli(*args, "--check")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        data = json.loads(preview.stdout)
        self.assertEqual(data["bytes_freed"], 0)
        self.assertGreater(data["bytes_reclaimable"], 0)
        self.assertEqual(len(data["items"]), 1)
        self.assertTrue((self.project / "old file.pyc").exists())
        run = self.cli(*args)
        self.assertEqual(run.returncode, 0, run.stderr)
        actual = json.loads(run.stdout)
        self.assertEqual(actual["bytes_freed"], data["bytes_reclaimable"])
        self.assertEqual(actual["items"][0]["status"], "removed")
        self.assertFalse((self.project / "old file.pyc").exists())
        for p in (self.other, self.nested):
            self.assertTrue((p / "old file.pyc").exists())

    def test_environment_selection_and_invalid_inputs(self):
        run = self.cli("--projects-only", "--json", "--check",
                       CLEAN_PROJECTS=f"{self.other}:{self.project}")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(len(json.loads(run.stdout)["items"]), 2)
        for args, env in [
            (["--unknown"], {}), (["--project"], {}),
            (["--projects-only", "--worktrees-only"], {}),
            (["--projects-only"], {"CLEAN_PROJECTS": ""}),
            (["--projects-only"], {"CLEAN_TARGET_AGE_DAYS": "-1"}),
        ]:
            self.assertNotEqual(self.cli(*args, **env).returncode, 0)
        self.stub("uname", "echo Linux")
        refused = self.cli("--projects-only")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("requires macOS", refused.stderr)
        self.assertTrue((self.project / "old file.pyc").exists())

    def test_artifact_refreshed_after_discovery(self):
        item = self.project / "old file.pyc"
        self.stub("python3", 'case "$2" in */project-candidates.py)\n'
                  '    /usr/bin/python3 "$@" || exit 1\n'
                  '    exec touch "$REFRESH_ITEM";;\nesac\nexec /usr/bin/python3 "$@"')
        result = self.cli("--projects-only", "--project", self.project, "--json", REFRESH_ITEM=str(item))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(item.exists())
        event, = json.loads(result.stdout)["items"]
        self.assertEqual((event["status"], event["reason"]), ("kept", "recent stray .pyc"))

    def test_open_handles_checked_only_for_gradle_candidates(self):
        for project in (self.project, self.other):
            (project / "build").mkdir()
        (self.other / "build.gradle.kts").touch()
        self.stub("lsof", 'for arg do last=$arg; done\necho "$last" >> "$HOME/lsof-calls"\nexit 0')
        result = self.cli("--projects-only", "--check", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "lsof-calls").read_text().splitlines(), [str(self.other)])
        items = json.loads(result.stdout)["items"]
        self.assertTrue(any(event["path"] == str(self.other) and event["reason"] == "open handles"
                            for event in items))

    def test_native_cache_previews(self):
        cache = self.root / "brew-cache"
        cache.mkdir()
        self.stub("brew", '[ "$1" = --cache ] || exit 1\necho "$HOME/brew-cache"')
        self.stub("du", 'for arg do [ "$arg" != "$HOME/brew-cache" ] || exit 1; done\nexec /usr/bin/du "$@"')
        self.stub("pnpm", 'touch "$HOME/pnpm-was-invoked"')
        # The scratch scanner has its own fixture suite. Keep this system
        # preview from traversing the host's /private/tmp clones or sessions.
        self.stub("python3", 'case "$*" in *system_sweep.py*|*system_report.py*) exit 0;; esac\n'
                  'exec /usr/bin/python3 "$@"')
        self.stub("git", 'case "$*" in *"/private/tmp/"*) exit 1;; esac\nexec /usr/bin/git "$@"')
        preview = self.cli("--system-only", "--check", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        items = json.loads(preview.stdout)["items"]
        self.assertTrue(any(item["status"] == "would_remove" and item["path"] == str(cache)
                            for item in items))
        self.assertTrue(any(item["status"] == "would_remove" and "pnpm store prune" in item["reason"]
                            for item in items))
        self.assertFalse((self.root / "pnpm-was-invoked").exists())

    def test_terminal_banner_and_color(self):
        self.stub("gh", "exit 1")
        version = self.cli("--version").stdout.strip()
        command = [self.link, "--worktrees-only", "--project", self.project]
        plain = self.cli(*command[1:], TERM="xterm-256color")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(plain.stdout.splitlines()[0], f"{version}  ·  Disk cleanup")
        self.assertNotIn("\x1b", plain.stdout)

        for env, color in [({"TERM": "xterm-256color"}, True),
                           ({"TERM": "xterm-256color", "NO_COLOR": "1"}, False),
                           ({"TERM": "dumb"}, False)]:
            with self.subTest(env=env):
                master, slave = pty.openpty()
                with os.fdopen(master, "rb") as screen, os.fdopen(slave, "wb") as tty:
                    # JSON goes to stdout. Send progress to a real terminal.
                    result = subprocess.run([*command, "--json", "--check", "--aggressive"],
                                            env=dict(self.env, **env), stdout=subprocess.PIPE,
                                            stderr=tty, check=True)
                    self.assertTrue(json.loads(result.stdout)["check"])
                    line = screen.readline().decode().strip()
                    self.assertIn(version, line)
                    self.assertIn("Dry run (aggressive)", line)
                    self.assertEqual("\x1b[" in line, color)

    def test_step_failure(self):
        self.stub("rm", 'case "$*" in *".pyc") echo "fixture rm failure" >&2; exit 1;; esac\n'
                  'exec /bin/rm "$@"')
        result = self.cli("--projects-only", "--project", str(self.project), "--json")
        self.assertNotEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertEqual(data["items"][0]["status"], "failed")
        self.assertEqual(data["bytes_freed"], 0)
        log, = self.logs.glob("*.log")
        self.assertIn("fixture rm failure", result.stderr)
        transcript = log.read_text()
        self.assertIn(result.stdout, transcript)
        self.assertEqual(transcript.replace(result.stdout, "", 1), result.stderr)

    def test_recent_run_logs(self):
        self.cli("--help")
        self.cli("--version")
        self.assertFalse(self.logs.exists())
        self.stub("gh", "exit 1")
        args = ("--worktrees-only", "--project", str(self.project), "--check")
        first = self.cli(*args)
        self.assertEqual(first.returncode, 0, first.stderr)
        oldest, = self.logs.glob("*.log")
        self.assertEqual(oldest.read_text(), first.stdout)
        self.assertEqual(oldest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.logs.stat().st_mode & 0o777, 0o700)
        note = self.logs / "notes.log"
        note.write_text("keep")
        # An older run is still writing while several short runs finish.
        with oldest.open("ab") as active:
            fcntl.flock(active, fcntl.LOCK_EX)
            for _ in range(5):
                self.assertEqual(self.cli(*args).returncode, 0)
            self.assertEqual(len(list(self.logs.glob("run-*.log"))), 6)
            self.assertTrue(oldest.exists())
        self.assertEqual(self.cli(*args).returncode, 0)
        self.assertEqual(len(list(self.logs.glob("run-*.log"))), 5)
        self.assertFalse(oldest.exists())
        self.assertEqual(note.read_text(), "keep")

    def test_scheduled_run_has_one_complete_log(self):
        # Stop the scheduled cleanup at preflight, before it touches the host.
        self.stub("uname", "echo Linux")
        run = self.cli("schedule", "run")
        self.assertEqual(run.returncode, 2)
        log, = self.logs.glob("*.log")
        lines = log.read_text().splitlines()
        self.assertIn("Scheduled clean started", lines[0])
        self.assertIn("requires macOS", lines[1])
        self.assertIn("Scheduled clean finished", lines[2])
        self.assertIn("exit 2", lines[2])

    def test_cleanup_when_log_directory_is_unavailable(self):
        (self.root / ".clean").touch()
        self.stub("gh", "exit 1")
        result = self.cli("--worktrees-only", "--check", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not create run log", result.stderr)
        self.assertTrue(json.loads(result.stdout)["check"])

    def test_full_clone_other_refs_and_external_worktree_root(self):
        def git(repo, *args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                                   "-c", "user.email=f@example.test", *args],
                                  check=True, capture_output=True)
        self.stub("gh", 'case "$1" in issue) echo CLOSED;; esac')
        self.stub("lsof", "exit 1")
        git(self.project, "init", "-b", "main")
        managed = self.project / ".loom/worktrees"
        clone = managed / "issue-123"
        clone.mkdir(parents=True)
        git(clone, "init", "-b", "main")
        git(clone, "commit", "--allow-empty", "-m", "base")
        git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(clone, "switch", "-c", "private")
        git(clone, "commit", "--allow-empty", "-m", "unpublished")
        git(clone, "switch", "main")
        (self.project / ".claude").symlink_to(self.project / ".loom")
        # Simulate running in a Git hook for a different repository.
        result = self.cli("--worktrees-only", "--project", str(self.project), "--json",
                          GIT_DIR=str(self.project / ".git"), GIT_WORK_TREE=str(self.project))
        self.assertEqual(result.returncode, 0, result.stderr)
        reasons = {item["reason"] for item in json.loads(result.stdout)["items"]}
        self.assertIn("uncommitted/unpushed", reasons)
        self.assertIn("symlinked worktree root", reasons)
        git(clone, "rev-parse", "--verify", "private")

    def closed_issue_repo(self, gh='case "$1" in issue) echo CLOSED;; esac'):
        def git(repo, *args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                                   "-c", "user.email=f@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout
        self.stub("gh", gh)
        self.stub("lsof", "exit 1")
        remote = self.root / "remote.git"
        git(self.root, "init", "--bare", "-b", "main", str(remote))
        git(self.project, "init", "-b", "main")
        git(self.project, "commit", "--allow-empty", "-m", "base")
        git(self.project, "remote", "add", "origin", str(remote))
        (self.project / ".git/info/exclude").write_text(".env\n")

        def holder(n, wt, lock=None):
            branch = f"feature/issue-{n}"
            git(self.project, "branch", branch)
            git(self.project, "push", "-q", "origin", branch)
            git(self.project, "worktree", "add", "-q", str(wt), branch)
            if lock:
                git(self.project, "worktree", "lock", "--reason", lock, str(wt))
        return git, holder

    def test_tmp_worktree_gets_the_external_bar_and_frees_its_branch_in_preview(self):
        # The /tmp pass scans the literal /private/tmp, so the fixtures live
        # there. --check only: this run includes the system phase. The git
        # stub hides every other /private/tmp entry from the pass.
        git, holder = self.closed_issue_repo()
        tmp = Path(tempfile.mkdtemp(dir="/private/tmp", prefix="clean-fixture-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        clean, env_file = Path(f"{tmp}-a"), Path(f"{tmp}-b")
        for n, wt in ((201, clean), (202, env_file)):
            holder(n, wt)
            self.addCleanup(shutil.rmtree, wt, ignore_errors=True)
        (env_file / ".env").write_text("only copy")
        self.backdate(clean, env_file)
        self.stub("python3", 'case "$*" in *system_sweep.py*|*system_report.py*) exit 0;; esac\n'
                  'exec /usr/bin/python3 "$@"')
        self.stub("git", f'case "$*" in *"{tmp}"*) ;; *"/private/tmp/"*) exit 1;; esac\n'
                  'exec /usr/bin/git "$@"')
        result = self.cli("--check", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = {i["path"]: (i["status"], i["reason"]) for i in json.loads(result.stdout)["items"]}
        self.assertEqual(status[str(clean)], ("would_remove", "stale tmp worktree"))
        self.assertEqual(status[str(env_file)], ("kept", "ignored file not regenerable: .env"))
        self.assertEqual(status[f"{self.project}:feature/issue-201"], ("would_remove", "closed issue"))
        self.assertEqual(status[f"{self.project}:feature/issue-202"],
                         ("kept", f"checked out in worktree {env_file}"))
        self.assertTrue(clean.is_dir())
        self.assertEqual((env_file / ".env").read_text(), "only copy")

    @staticmethod
    def backdate(*tops):
        for top in tops:
            for root, dirs, files in os.walk(top):
                for name in dirs + files + ["."]:
                    os.utime(os.path.join(root, name), (1, 1), follow_symlinks=False)

    def run_both(self):
        """Run --check then a live run; yield (mode, items) after each."""
        for mode in (["--check"], []):
            result = self.cli(*mode, "--worktrees-only", "--project", str(self.project), "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            items = json.loads(result.stdout)["items"]
            self.assertEqual([i for i in items if i["status"] == "failed"], [])
            yield mode, items

    @staticmethod
    def locked(git, project, wt):
        return "locked" in git(project, "worktree", "list", "--porcelain").split(
            f"worktree {wt}\n", 1)[1].split("\n\n", 1)[0]

    def test_open_issue_worktree_keeps_closed_branch_it_holds(self):
        # Issue 5 is open; the branch it has checked out belongs to closed issue 7.
        git, holder = self.closed_issue_repo(
            'case "$1 $3" in "issue 5") echo OPEN;; issue*) echo CLOSED;; esac')
        wt = self.project / ".loom/worktrees/issue-5"
        holder(7, wt)
        (wt / ".env").write_text("SECRET=1")
        self.backdate(self.project / ".loom")
        for mode, items in self.run_both():
            mine = [(i["status"], i["path"], i["reason"]) for i in items
                    if i["path"] in (str(wt), f"{self.project}:feature/issue-7")]
            self.assertEqual(sorted(mine), sorted([
                ("kept", str(wt), "issue OPEN"),
                ("kept", f"{self.project}:feature/issue-7", f"checked out in worktree {wt}"),
            ]), mode)
            self.assertTrue((wt / ".env").exists())
            self.assertIn("feature/issue-7", git(self.project, "branch"))

    def test_worktree_pass_frees_closed_branches_in_same_run(self):
        git, holder = self.closed_issue_repo()
        loom, claude = self.project / ".loom/worktrees", self.project / ".claude/worktrees"
        live = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "lstart="],
                              capture_output=True, text=True, env={"LC_ALL": "C"}).stdout
        live = " ".join(live.split())
        other_second = live[:-7] + ("%02d" % ((int(live[-7:-5]) + 1) % 60)) + live[-5:]
        dead = "claude agent a (pid 999999 start Tue Oct 27 23:12:16 2026)"
        cases = {
            41: (loom / "issue-41", None),       # closed issue, clean
            42: (claude / "agent-42", None),     # stale agent worktree, clean
            43: (claude / "agent-43", None),     # dirty: kept once
            12: (claude / "wt12", dead),         # lock owner gone: unlocked, removed
            13: (claude / "wt13", f"claude agent b (pid {os.getpid()} start {live})"),
            14: (claude / "wt14", f"claude agent c (pid {os.getpid()} start lun. 30 nov. 10:00:00 2026)"),
            15: (claude / "wt15", f"claude agent d (pid {os.getpid()} start {other_second})"),
        }
        for n, (wt, lock) in cases.items():
            holder(n, wt, lock)
        (claude / "agent-43/notes.txt").write_text("work in progress")
        self.backdate(self.project / ".loom", self.project / ".claude")
        freed, held = (41, 42, 12, 15), (43, 13, 14)

        for mode, items in self.run_both():
            check = mode == ["--check"]
            status = {i["path"]: (i["status"], i["reason"]) for i in items}
            branches = git(self.project, "branch", "--format=%(refname:short)").split()
            for n in freed:
                wt = cases[n][0]
                self.assertEqual(status[str(wt)][0], "would_remove" if check else "removed")
                self.assertEqual(status[f"{self.project}:feature/issue-{n}"],
                                 ("would_remove" if check else "removed", "closed issue"))
                self.assertEqual(wt.exists(), check)
                self.assertEqual(f"feature/issue-{n}" in branches, check)
            if check:  # --check mutates nothing, dead-owner lock included
                self.assertTrue(self.locked(git, self.project, cases[12][0]))
            for n in held:
                wt = cases[n][0]
                self.assertTrue(wt.exists())
                self.assertIn(f"feature/issue-{n}", branches)
                self.assertEqual(status[f"{self.project}:feature/issue-{n}"],
                                 ("kept", f"checked out in worktree {wt}"))
            for n in (13, 14):  # live owner; localized start time is not proof of reuse
                self.assertTrue(self.locked(git, self.project, cases[n][0]))
                self.assertIn("locked by running process", status[str(cases[n][0])][1])
            dirty = [i for i in items if i["path"] == str(claude / "agent-43")]
            self.assertEqual(dirty, [dict(dirty[0], status="kept", reason="uncommitted/unpushed")])

    def test_closed_issue_branches_freed_by_external_and_nested_removal(self):
        git, holder = self.closed_issue_repo()
        scratch = self.root / "scratch"
        group = self.project / ".loom/worktrees/group"
        gone = self.project / ".claude/worktrees"
        dead = "claude agent a (pid 999999 start Tue Oct 27 23:12:16 2026)"
        holders = {
            7: scratch / "wt7",    # clean, holds an ignored .env: kept
            8: scratch / "wt8",    # locked by a dead owner: unlocked, removed
            9: scratch / "wt9",    # uncommitted work: kept
            10: scratch / "wt10",  # clean: removed
            11: group / "wt11",    # nested under a managed root, stale and clean
            16: gone / "wt16",     # its whole managed root was deleted: pruned
        }
        for n, wt in holders.items():
            holder(n, wt, dead if n == 8 else None)
        shutil.rmtree(gone)
        (scratch / "wt7/.env").write_text("SECRET=1")
        (scratch / "wt9/notes.txt").write_text("work in progress")
        self.backdate(scratch, self.project / ".loom")
        freed = {8: "external worktree", 10: "external worktree", 11: "worktree",
                 16: "prunable worktree record"}

        for mode, items in self.run_both():
            check = mode == ["--check"]
            status = {i["path"]: (i["status"], i["reason"]) for i in items}
            branches = git(self.project, "branch", "--format=%(refname:short)").split()
            for n, reason in freed.items():
                self.assertEqual(status[str(holders[n])],
                                 ("would_remove" if check else "removed", reason))
                self.assertEqual(status[f"{self.project}:feature/issue-{n}"],
                                 ("would_remove" if check else "removed", "closed issue"))
                self.assertEqual(f"feature/issue-{n}" in branches, check)
            self.assertEqual(status[str(holders[7])], ("kept", "ignored file not regenerable: .env"))
            self.assertEqual(status[str(holders[9])], ("kept", "uncommitted/unpushed"))
            for n in (7, 9):
                self.assertIn(f"feature/issue-{n}", branches)
                self.assertEqual(status[f"{self.project}:feature/issue-{n}"],
                                 ("kept", f"checked out in worktree {holders[n]}"))
            self.assertNotIn(str(group), status)  # holds a worktree; not residue
            self.assertTrue((scratch / "wt7/.env").exists())
            self.assertTrue((scratch / "wt9/notes.txt").exists())
            self.assertEqual((scratch / "wt8").exists(), check)
            if check:
                self.assertTrue(self.locked(git, self.project, scratch / "wt8"))
            self.assertEqual("wt16" in git(self.project, "worktree", "list", "--porcelain"), check)

    def test_symlinked_managed_root_keeps_closed_issue_holders(self):
        git, holder = self.closed_issue_repo()
        root = self.project / ".claude/worktrees"
        holder(21, root / "group/wt21")
        holder(22, root / "wt22")        # direct child of the root
        holder(23, root / "group/wt23")  # directory later lost: prunable
        # The root is later moved to another disk and symlinked back; git still
        # records the holders under <project>/.claude/worktrees.
        disk = self.root / "disk"
        disk.mkdir()
        root.rename(disk / "worktrees")
        root.symlink_to(disk / "worktrees")
        shutil.rmtree(disk / "worktrees/group/wt23")
        (disk / "worktrees/group/wt21/.env").write_text("SECRET=1")  # wt22: clean
        self.backdate(disk, self.project / ".claude")

        for mode, items in self.run_both():
            self.assertEqual([i for i in items if i["status"] in ("removed", "would_remove")], [])
            branches = git(self.project, "branch", "--format=%(refname:short)").split()
            reasons = {i["path"]: i["reason"] for i in items if i["status"] == "kept"}
            self.assertEqual(reasons[str(root)], "symlinked worktree root")
            for n, wt in ((21, "group/wt21"), (22, "wt22"), (23, "group/wt23")):
                self.assertIn(f"feature/issue-{n}", branches)
                if n != 23:
                    self.assertTrue((disk / "worktrees" / wt).exists())
                    self.assertEqual(reasons[str(root / wt)], "reached through a symlink or unresolvable")
                self.assertEqual(reasons[f"{self.project}:feature/issue-{n}"],
                                 f"checked out in worktree {root / wt}")
            self.assertIn("wt23", git(self.project, "worktree", "list", "--porcelain"))

    def test_failing_ps_keeps_live_lock_owner(self):
        git, holder = self.closed_issue_repo()
        live = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "lstart="],
                              capture_output=True, text=True, env={"LC_ALL": "C"}).stdout
        lock = f"claude agent a (pid {os.getpid()} start {' '.join(live.split())})"
        holders = {31: self.project / ".claude/worktrees/wt31",
                   32: self.project / ".loom/worktrees/wt32"}
        for n, wt in holders.items():
            holder(n, wt, lock)
        self.backdate(self.project / ".claude", self.project / ".loom")
        self.stub("ps", "exit 1")  # e.g. a sandbox that denies process listing

        result = self.cli("--worktrees-only", "--project", str(self.project), "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        items = json.loads(result.stdout)["items"]
        reasons = {i["path"]: i["reason"] for i in items if i["status"] == "kept"}
        branches = git(self.project, "branch", "--format=%(refname:short)").split()
        for n, wt in holders.items():
            self.assertTrue(wt.exists())
            self.assertTrue(self.locked(git, self.project, wt))
            self.assertIn(f"feature/issue-{n}", branches)
            self.assertIn("ps unavailable", reasons[str(wt)])

    def live_lock(self):
        live = subprocess.run(["ps", "-p", str(os.getpid()), "-o", "lstart="],
                              capture_output=True, text=True, env={"LC_ALL": "C"}).stdout
        return f"claude agent b (pid {os.getpid()} start {' '.join(live.split())})"

    def test_external_worktree_removal_bar(self):
        git, holder = self.closed_issue_repo()
        (self.project / ".git/info/exclude").write_text(".env\nbuild\nnode_modules/\ntarget\nsecret.txt\n")
        ext, r = self.root / "ext", self.root
        dead = "claude agent a (pid 999999 start Tue Oct 27 23:12:16 2026)"
        cases = {  # n: (worktree, lock, expected kept reason or None if removed)
            51: (r / "vol/tmp.AbC123/sub/wt51", None, None),
            52: (ext / "wt52", None, "ignored file not regenerable: .env"),
            53: (ext / "wt53", None, None),
            54: (ext / "wt54", None, "ignored file not regenerable: target"),
            63: (ext / "wt63", None, "ignored file not regenerable: build"),
            64: (r / "solo/wt64", None, None),  # solo/ empties but is a child of HOME
            65: (ext / "wt65", None, "contains another worktree"),
            66: (ext / "wt65/node_modules/wt66", None, "ignored file not regenerable: secret.txt"),
            55: (ext / "wt55", None, "uncommitted/unpushed"),
            56: (ext / "wt56", None, "uncommitted/unpushed"),
            57: (ext / "wt57", self.live_lock(), "locked by running process"),
            58: (ext / "wt58", dead, None),
            59: (ext / "wt59", None, "recent activity"),
            60: (r / "vol/keep.XYZ/wt60", None, None),
            61: (r / "vol/pair/wt61", None, None),
            62: (r / "vol/pair/wt62", "kept by hand", "missing"),
        }
        for n, (wt, lock, _) in cases.items():
            holder(n, wt, lock)
        (cases[52][0] / ".env").write_text("SECRET=1")
        # wt66 sits in wt65's ignored, regenerable node_modules/: removing
        # wt65 would take wt66 and its ignored file along.
        (cases[66][0] / "secret.txt").write_text("only copy")
        for d in ("node_modules/pkg", "crate/target/debug"):
            (cases[53][0] / d).mkdir(parents=True)
            (cases[53][0] / d / "f").write_text("artifact")
        (cases[54][0] / "target").write_text("a file named like an artifact directory")
        (cases[63][0] / "build").write_text("build/ is not on the allowlist")
        (cases[55][0] / "notes.txt").write_text("work in progress")
        git(cases[56][0], "-c", "user.name=F", "-c", "user.email=f@example.test",
            "commit", "--allow-empty", "-m", "unpushed")
        (r / "vol/keep.XYZ/notes").mkdir(parents=True)
        shutil.rmtree(cases[62][0])  # locked, so missing but not prunable
        self.backdate(r / "vol", r / "solo", ext)
        os.utime(cases[59][0])  # touched just now

        for mode, items in self.run_both():
            check = mode == ["--check"]
            status = {i["path"]: (i["status"], i["reason"]) for i in items}
            for n, (wt, _, kept) in cases.items():
                with self.subTest(mode=mode, n=n):
                    if kept is None:
                        self.assertEqual(status[str(wt)], ("would_remove" if check else "removed",
                                                           "external worktree"))
                        self.assertEqual(wt.exists(), check)
                    else:
                        self.assertEqual(status[str(wt)][0], "kept")
                        self.assertIn(kept, status[str(wt)][1])
                        self.assertEqual(wt.exists(), n != 62)
            self.assertTrue((cases[52][0] / ".env").exists())
            self.assertTrue((cases[54][0] / "target").exists())
            self.assertTrue((cases[66][0] / "secret.txt").exists())
            self.assertTrue(self.locked(git, self.project, cases[57][0]))
            if check:  # --check leaves the dead owner's lock in place
                self.assertTrue(self.locked(git, self.project, cases[58][0]))
            # Parents its removal emptied go, up to (not including) a direct
            # child of HOME, which here stands in for a volume root.
            self.assertEqual((r / "vol/tmp.AbC123").exists(), check)
            parents = sorted(i["path"] for i in items if i["reason"] == "empty worktree parent")
            self.assertEqual(parents, [] if check else [str(r / "vol/tmp.AbC123"),
                                                        str(r / "vol/tmp.AbC123/sub")])
            self.assertTrue((r / "vol").is_dir())
            self.assertTrue((r / "solo").is_dir())
            self.assertTrue((r / "vol/keep.XYZ/notes").is_dir())  # parent not emptied
            self.assertTrue((r / "vol/pair").is_dir())  # still the parent of registered wt62
            self.assertTrue(ext.is_dir())

    def test_loom_marker_does_not_keep_an_external_worktree(self):
        git, holder = self.closed_issue_repo()
        (self.project / ".git/info/exclude").write_text(".loom-managed\n.env\nnode_modules/\n")
        ext = self.root / "ext"
        marker = ("# Loom-managed worktree marker\n# Created by .loom/scripts/worktree.sh\n"
                  "# Issue: 400\n# Branch: feature/issue-400\n")

        def ign(path):
            return f"ignored file not regenerable: {path}"

        ok = [(ext / "wt400", "external worktree"), (ext / "wt401", "external worktree")]
        cases = {
            410: (ext / "wt410", ign(".loom-managed")),      # someone's own file
            411: (ext / "wt411", ign(".loom-managed")),      # header not on the first line
            412: (ext / "wt412", ign(".loom-managed")),      # a symlink
            413: (ext / "wt413", ign("sub/.loom-managed")),  # not at the root
            414: (ext / "wt414", ign(".env")),               # marker beside real data
            415: (ext / "wt415", ign(".loom-managed")),      # too large to be the marker
            416: (ext / "wt416", ign(".loom-managed/")),     # a directory
        }
        for n, wt in [(400, ok[0][0]), (401, ok[1][0])] + [(n, c[0]) for n, c in cases.items()]:
            holder(n, wt)
        (ok[0][0] / ".loom-managed").write_text(marker)
        (ok[1][0] / ".loom-managed").write_text("# Loom-managed worktree marker\n")
        (ok[1][0] / "node_modules/pkg").mkdir(parents=True)
        (ok[1][0] / "node_modules/pkg/f").write_text("artifact")
        (cases[410][0] / ".loom-managed").write_text("notes I keep here\n")
        (cases[411][0] / ".loom-managed").write_text("my notes\n# Loom-managed worktree marker\n")
        target = self.root / "outside.txt"
        target.write_text(marker)
        (cases[412][0] / ".loom-managed").symlink_to(target)
        (cases[413][0] / "sub").mkdir()
        (cases[413][0] / "sub/.loom-managed").write_text(marker)
        (cases[414][0] / ".loom-managed").write_text(marker)
        (cases[414][0] / ".env").write_text("only copy")
        (cases[415][0] / ".loom-managed").write_text(marker + "x" * 2000)
        (cases[416][0] / ".loom-managed").mkdir()
        (cases[416][0] / ".loom-managed/data").write_text("only copy")
        data = [cases[410][0] / ".loom-managed", cases[411][0] / ".loom-managed", target,
                cases[413][0] / "sub/.loom-managed", cases[414][0] / ".env",
                cases[415][0] / ".loom-managed", cases[416][0] / ".loom-managed/data"]
        self.backdate(ext)
        self.assert_kept_with_data(cases, data, removed=ok)

    def test_dependency_checkouts_keep_their_host_only_with_local_work(self):
        git, holder, commit = self.hidden_data_repo()
        with (self.project / ".git/info/exclude").open("a") as f:
            f.write(".lake/\n.build/\nvendor/\n")
        upstream = self.root / "dep.git"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(upstream))
        seed = self.root / "dep-seed"
        git(self.root, "clone", "-q", str(upstream), str(seed))
        (seed / "lib.lean").write_text("theorem t : True := trivial\n")
        git(seed, "add", "lib.lean")
        commit(seed, "release")
        git(seed, "push", "-q", "origin", "HEAD:main")
        # An upstream tag on no branch, as nightly and release tags often are.
        commit(seed, "nightly")
        git(seed, "tag", "nightly-1")
        git(seed, "push", "-q", "origin", "nightly-1")

        def dep(path, url="https://example.invalid/dep.git"):
            git(self.root, "clone", "-q", str(upstream), str(path))
            git(path, "remote", "set-url", "origin", url)  # as Lake records it
            for key, value in (("gc.auto", "0"), ("maintenance.auto", "false")):
                git(path, "config", key, value)
            return path

        managed, ext = self.project / ".loom/worktrees", self.root / "ext"
        removed = [(managed / "agent-300", "worktree"), (ext / "wt302", "external worktree")]
        holder(300, removed[0][0])
        d = dep(removed[0][0] / ".lake/packages/mathlib")
        (d / ".git/info/exclude").write_text(".lake/\n")
        dep(removed[0][0] / ".lake/packages/mathlib/.lake/packages/batteries")
        holder(302, removed[1][0])
        d = dep(removed[1][0] / "proofs/.lake/packages/mathlib")
        git(d, "checkout", "-q", "nightly-1")  # detached at the tag-only commit

        def nested(path, why=""):
            return f"nested repository: {path}{why}"

        wip = " (uncommitted/unpushed"
        cases = {
            310: (managed / "agent-310", nested(".lake/packages/mathlib", wip)),   # local commit
            311: (managed / "agent-311", nested(".lake/packages/mathlib", wip)),   # edited file
            312: (managed / "agent-312", nested(".lake/packages/mathlib", wip)),   # untracked file
            313: (managed / "agent-313", nested(".lake/packages/mathlib", wip)),   # stash
            314: (ext / "wt314", nested(".lake/packages/mathlib", wip)),           # local branch
            # SwiftPM: origin is a mirror inside the same .build directory.
            301: (managed / "agent-301", nested("ios/.build/checkouts/swift-log")),
            # A remote on this machine may lie inside the tree being removed.
            321: (managed / "agent-321", nested(".lake/packages/mathlib", " (remote origin is not a network URL)")),
            322: (managed / "agent-322", nested(".lake/packages/mathlib", " (remote origin is not a network URL)")),
            # Git reads a URL with "/" before its first ":" as a relative path.
            326: (managed / "agent-326", nested(".lake/packages/mathlib", " (remote origin is not a network URL)")),
            # core.worktree: git status would look at another directory.
            327: (managed / "agent-327", nested(".lake/packages/mathlib", " (not a clone of its own)")),
            323: (managed / "agent-323", nested(".lake/packages/mathlib", " (no remote)")),
            # .git is a file: refs and stash live elsewhere, here inside the host.
            324: (managed / "agent-324", nested(".lake/packages/mathlib", " (not a clone of its own)")),
            # A .git that git does not recognise would be judged as its host.
            325: (managed / "agent-325", nested(".lake/packages/mathlib", " (not a clone of its own)")),
            # The same tag-only clone anywhere else is an ordinary nested repo.
            320: (managed / "agent-320", nested("tools/mathlib")),
            # Not a dependency checkout: one level off, or another directory.
            315: (managed / "agent-315", nested(".lake/packages")),
            316: (managed / "agent-316", nested(".lake/build/mathlib")),
            317: (managed / "agent-317", nested("vendor/packages/mathlib")),
            # A dependency holding a repository that is not one.
            318: (managed / "agent-318", nested(".lake/packages/mathlib/scratch")),
            # A dependency whose .git cannot be read.
            319: (managed / "agent-319", nested(".lake/packages/broken", wip)),
        }
        for n, (wt, _) in cases.items():
            holder(n, wt)
        data = []
        d = dep(cases[310][0] / ".lake/packages/mathlib")
        (d / "local.lean").write_text("only copy")
        git(d, "add", "local.lean")
        commit(d, "local-only commit")
        d = dep(cases[311][0] / ".lake/packages/mathlib")
        (d / "lib.lean").write_text("edited, only copy")
        data.append(d / "lib.lean")
        d = dep(cases[312][0] / ".lake/packages/mathlib")
        (d / "notes.txt").write_text("only copy")
        data.append(d / "notes.txt")
        d = dep(cases[313][0] / ".lake/packages/mathlib")
        (d / "lib.lean").write_text("stashed, only copy")
        git(d, "-c", "user.name=F", "-c", "user.email=f@example.test", "stash", "-q")
        dep(cases[301][0] / "ios/.build/checkouts/swift-log")
        dep(cases[321][0] / ".lake/packages/mathlib", url=str(upstream))
        d = dep(cases[322][0] / ".lake/packages/mathlib")
        git(d, "remote", "set-url", "--push", "origin", f"file://{upstream}")
        d = dep(cases[326][0] / ".lake/packages/mathlib", url="mirrors@local/dep:v1.git")
        git(self.root, "init", "-q", "--bare", str(d / "mirrors@local/dep:v1.git"))
        (d / ".git/info/exclude").write_text("mirrors@local/\n")
        data.append(d / "mirrors@local/dep:v1.git/HEAD")
        d = dep(cases[327][0] / ".lake/packages/mathlib")
        git(self.root, "clone", "-q", str(upstream), str(self.root / "elsewhere"))
        git(d, "config", "core.worktree", str(self.root / "elsewhere"))
        (d / "lib.lean").write_text("edited, only copy")
        (d / "notes.txt").write_text("only copy")
        data += [d / "notes.txt", d / "lib.lean"]
        d = dep(cases[323][0] / ".lake/packages/mathlib")
        git(d, "tag", "kept-by-tag")
        git(d, "remote", "remove", "origin")
        d = cases[324][0] / ".lake/packages/mathlib"
        d.parent.mkdir(parents=True)
        (cases[324][0] / ".lake/store").mkdir()
        git(self.root, "clone", "-q", "--separate-git-dir",
            str(cases[324][0] / ".lake/store/mathlib.git"), str(upstream), str(d))
        git(d, "remote", "set-url", "origin", "https://example.invalid/dep.git")
        (d / "lib.lean").write_text("stashed, only copy")
        git(d, "-c", "user.name=F", "-c", "user.email=f@example.test", "stash", "-q")
        d = dep(cases[325][0] / ".lake/packages/mathlib")
        (d / "local.lean").write_text("only copy")
        git(d, "add", "local.lean")
        commit(d, "local-only commit")
        (d / ".git/HEAD").write_text("")
        data.append(d / ".git/objects")
        d = dep(cases[314][0] / ".lake/packages/mathlib")
        git(d, "checkout", "-q", "-b", "wip")
        (d / "wip.swift").write_text("only copy")
        git(d, "add", "wip.swift")
        commit(d, "local-only branch")
        git(d, "checkout", "-q", "main")
        with (self.project / ".git/info/exclude").open("a") as f:
            f.write("tools/\n")
        dep(cases[320][0] / "tools/mathlib")
        dep(cases[315][0] / ".lake/packages")
        dep(cases[316][0] / ".lake/build/mathlib")
        dep(cases[317][0] / "vendor/packages/mathlib")
        d = dep(cases[318][0] / ".lake/packages/mathlib")
        git(d, "init", "-q", str(d / "scratch"))
        (d / ".git/info/exclude").write_text("scratch/\n")
        (d / "scratch/only.txt").write_text("only copy")
        data.append(d / "scratch/only.txt")
        broken = cases[319][0] / ".lake/packages/broken"
        broken.mkdir(parents=True)
        (broken / ".git").write_text("gitdir: /nonexistent/clean-fixture\n")
        (broken / "only.txt").write_text("only copy")
        data.append(broken / "only.txt")
        self.backdate(self.project / ".loom", ext)
        self.assert_kept_with_data(cases, data, removed=removed)
        for n in (310, 313, 314):  # commits and stashes survive in the nested .git
            self.assertTrue((cases[n][0] / cases[n][1].split(": ")[1].split(" (")[0] / ".git").is_dir())

    def hidden_data_repo(self):
        """A repo whose main branch tracks ordinary folders named venv/target."""
        git, holder = self.closed_issue_repo()
        for f in ("src/venv/keep.txt", "docs/target/keep.txt"):
            (self.project / f).parent.mkdir(parents=True, exist_ok=True)
            (self.project / f).write_text("tracked\n")
        git(self.project, "add", "src", "docs")
        git(self.project, "commit", "-q", "-m", "tracked folders")
        git(self.project, "push", "-q", "origin", "main")
        (self.project / ".git/info/exclude").write_text(
            ".env\n*.key\nnotes.md\nnode_modules\ntarget/\n.venv/\n")
        # Global excludes (core.excludesFile defaults to ~/.config/git/ignore).
        (self.root / ".config/git").mkdir(parents=True)
        (self.root / ".config/git/ignore").write_text("global.txt\n")

        def commit(repo, msg):
            git(repo, "-c", "user.name=F", "-c", "user.email=f@example.test",
                "commit", "-q", "--allow-empty", "-m", msg)
        return git, holder, commit

    def nested_repo(self, path, commit):
        path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        # Background maintenance would touch the repo after backdate().
        for key, value in (("gc.auto", "0"), ("maintenance.auto", "false")):
            subprocess.run(["git", "-C", str(path), "config", key, value], check=True)
        (path / "local.txt").write_text("only copy")
        commit(path, "local-only commit")

    def assert_kept_with_data(self, cases, data, removed=(), held=()):
        """cases: n -> (worktree, expected fragment of the Kept reason)."""
        for mode, items in self.run_both():
            check = mode == ["--check"]
            status = {i["path"]: (i["status"], i["reason"]) for i in items}
            for n, (wt, kept) in cases.items():
                with self.subTest(mode=mode, n=n):
                    self.assertEqual(status[str(wt)][0], "kept", status[str(wt)])
                    self.assertIn(kept, status[str(wt)][1])
                    self.assertTrue(wt.is_dir())
            for path in data:
                self.assertTrue(path.exists() or path.is_symlink(), path)
            for wt, reason in removed:
                self.assertEqual(status[str(wt)], ("would_remove" if check else "removed", reason))
                self.assertEqual(wt.exists(), check)
            for n in held:  # closed-issue branches those worktrees still use
                self.assertEqual(status[f"{self.project}:feature/issue-{n}"],
                                 ("kept", f"checked out in worktree {cases[n][0]}"))

    def test_data_git_status_does_not_show_keeps_external_worktree(self):
        git, holder, commit = self.hidden_data_repo()
        ext = self.root / "ext"
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "data").write_text("behind a symlink")
        cases = {  # n: (worktree, Kept reason fragment that names the path)
            # B1: ignored files inside ordinary tracked folders named venv/target
            100: (ext / "wt100", "ignored file not regenerable: src/venv/.env"),
            101: (ext / "wt101", "ignored file not regenerable: docs/target/secret.key"),
            102: (ext / "wt102", "ignored file not regenerable: src/venv/notes.md"),
            103: (ext / "wt103", "ignored file not regenerable: src/venv/global.txt"),
            104: (ext / "wt104", "ignored file not regenerable: node_modules"),
            # B2: local edits that skip-worktree / assume-unchanged hide
            110: (ext / "wt110", "skip-worktree file: src/venv/keep.txt"),
            111: (ext / "wt111", "assume-unchanged file: docs/target/keep.txt"),
            # B3: nested repositories inside regenerable ignored directories
            120: (ext / "wt120", "nested repository: node_modules/pkg"),
            121: (ext / "wt121", "nested repository: .venv/src/editable"),
            # Audit: state outside the work tree that git status does not show
            130: (ext / "wt130", "rebase in progress: "),
            131: (ext / "wt131", "bisect in progress: "),
            132: (ext / "wt132", "per-worktree ref: refs/worktree/keep"),
            134: (ext / "wt134", "uncommitted/unpushed"),  # staged only
        }
        for n, (wt, _) in cases.items():
            holder(n, wt)
        data = []
        for n, f in ((100, "src/venv/.env"), (101, "docs/target/secret.key"),
                     (102, "src/venv/notes.md"), (103, "src/venv/global.txt")):
            (cases[n][0] / f).write_text("only copy")
            data.append(cases[n][0] / f)
        (cases[104][0] / "node_modules").symlink_to(outside, target_is_directory=True)
        data.append(outside / "data")
        git(cases[110][0], "update-index", "--skip-worktree", "src/venv/keep.txt")
        git(cases[111][0], "update-index", "--assume-unchanged", "docs/target/keep.txt")
        for n, f in ((110, "src/venv/keep.txt"), (111, "docs/target/keep.txt")):
            (cases[n][0] / f).write_text("local edit\n")
        self.nested_repo(cases[120][0] / "node_modules/pkg", commit)
        (cases[121][0] / ".venv/src/editable").mkdir(parents=True)
        (cases[121][0] / ".venv/src/editable/.git").write_text("gitdir: elsewhere\n")
        data += [cases[120][0] / "node_modules/pkg/local.txt", cases[121][0] / ".venv/src/editable/.git"]
        wt = cases[130][0]  # stopped at "edit": clean tree, HEAD on a remote
        subprocess.run(["git", "-C", str(wt), "rebase", "-q", "-i", "HEAD~1"], check=True,
                       capture_output=True, env=dict(os.environ, GIT_SEQUENCE_EDITOR="sed -i '' s/^pick/edit/"))
        git(cases[131][0], "bisect", "start")
        wt = cases[132][0]  # a commit only a per-worktree ref holds
        commit(wt, "only on refs/worktree/keep")
        git(wt, "update-ref", "refs/worktree/keep", "HEAD")
        git(wt, "reset", "-q", "--hard", "HEAD~1")
        cases[133] = (ext / "wt133", "is on no remote")  # detached HEAD on no ref
        git(self.project, "worktree", "add", "-q", "--detach", str(cases[133][0]), "main")
        commit(cases[133][0], "detached, on no ref")
        (cases[134][0] / "staged.txt").write_text("staged only")
        git(cases[134][0], "add", "staged.txt")
        data.append(cases[134][0] / "staged.txt")
        # Positive: only genuinely ignored artifact directories, no nested repo.
        ok = ext / "wt140"
        holder(140, ok)
        for d in ("node_modules/pkg", "crate/target/debug", ".venv/src/pkg"):
            (ok / d).mkdir(parents=True)
            (ok / d / "f").write_text("artifact")
        self.backdate(ext)
        # A rebase or bisect detaches HEAD, but the branch stays in use there.
        self.assert_kept_with_data(cases, data, removed=[(ok, "external worktree")], held=(130, 131))
        self.assertEqual(git(cases[110][0], "show", ":src/venv/keep.txt"), "tracked\n")
        self.assertEqual((cases[110][0] / "src/venv/keep.txt").read_text(), "local edit\n")

    def test_shared_bar_protects_managed_worktrees(self):
        git, holder, commit = self.hidden_data_repo()
        managed = self.project / ".loom/worktrees"
        cases = {150: (managed / "agent-150", "skip-worktree file: src/venv/keep.txt"),
                 151: (managed / "agent-151", "nested repository: node_modules/pkg")}
        for n, (wt, _) in cases.items():
            holder(n, wt)
        git(cases[150][0], "update-index", "--skip-worktree", "src/venv/keep.txt")
        (cases[150][0] / "src/venv/keep.txt").write_text("local edit\n")
        self.nested_repo(cases[151][0] / "node_modules/pkg", commit)
        self.backdate(self.project / ".loom")
        self.assert_kept_with_data(cases, [cases[150][0] / "src/venv/keep.txt",
                                           cases[151][0] / "node_modules/pkg/local.txt"])

    def test_unregistered_linked_workspace_child_is_reported_and_kept(self):
        git, holder = self.closed_issue_repo()
        sep = self.project.parent / "sepdir"
        git(self.root, "init", "-q", "--separate-git-dir", str(self.root / "sep.git"), str(sep))
        (sep / "old file.pyc").write_bytes(b"stale" * 4000)
        os.utime(sep / "old file.pyc", (1, 1))
        self.backdate(sep)
        projects = self.cli("--projects-only", "--check", "--json")
        self.assertEqual(projects.returncode, 0, projects.stderr)
        paths = [i["path"] for i in json.loads(projects.stdout)["items"]]
        self.assertIn(str(sep / "old file.pyc"), paths)  # still a project
        for mode in (["--check"], []):
            result = self.cli(*mode, "--worktrees-only", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            status = {i["path"]: (i["status"], i["reason"]) for i in json.loads(result.stdout)["items"]}
            self.assertEqual(status[str(sep)],
                             ("kept", "not a registered worktree of a workspace repository"))
            self.assertTrue((sep / ".git").is_file())

    def test_empty_parents_stop_at_every_workspace_dir(self):
        git, holder = self.closed_issue_repo()
        ws2 = self.root / "a/ws2"
        ws2.mkdir(parents=True)
        wt = ws2 / "wt160"  # a registered sibling worktree, alone in ws2
        holder(160, wt)
        self.backdate(wt)
        config = self.root / "config.toml"
        # ws2 first: the workspace dir listed last used to be the only one protected.
        config.write_text(f'[workspace]\ndirs = ["{ws2}", "{self.project.parent}"]\n')
        for mode in (["--check"], []):
            result = self.cli(*mode, "--worktrees-only", "--json", "--config", str(config),
                              CLEAN_PROJECT_DIR="")
            self.assertEqual(result.returncode, 0, result.stderr)
            status = {i["path"]: (i["status"], i["reason"]) for i in json.loads(result.stdout)["items"]}
            self.assertEqual(status[str(wt)], ("would_remove" if mode else "removed", "external worktree"))
            self.assertNotIn(str(ws2), status)
            self.assertTrue(ws2.is_dir())

    def test_only_an_ignored_allowlisted_directory_itself_is_regenerable(self):
        git, holder = self.closed_issue_repo()
        (self.project / ".gitignore").write_text(
            ".env\n*.key\nnode_modules/\ntarget/\na/venv/*\n!a/venv/notes.txt\n")
        (self.project / "x").mkdir()
        (self.project / "x/.gitignore").write_text(".*\n!.gitignore\n")
        git(self.project, "add", ".gitignore", "x/.gitignore")
        git(self.project, "commit", "-q", "-m", "ignore rules")
        git(self.project, "push", "-q", "origin", "main")
        git(self.project, "config", "extensions.worktreeConfig", "true")
        ext = self.root / "ext"
        whitelist = "*\n!*/\n!*.py\n!.gitignore\n"

        def ign(path):
            return f"ignored file not regenerable: {path}"

        cases = {  # n: (Kept reason, own .gitignore or None, files) for ext/wt<n>
            # B6: a broad pattern ignores files in venv/, never venv/ itself.
            170: (ign("venv/.env"), whitelist + "!*.md\n", ("venv/.env", "venv/creds.json")),
            171: (ign("tools/venv/deploy.key"), whitelist, ("tools/venv/deploy.key",)),
            172: (ign("venv/keep/my.key"), "venv/*\n!venv/keep/\n*.key\n", ("venv/keep/my.key",)),
            173: (ign("venv/my-notes"), "*-*\n", ("venv/prod-key", "venv/my-notes")),
            174: (ign("venv/prod-key"), None, ("venv/prod-key",)),  # *-* in core.excludesFile
            175: (ign("venv/backup2"), "*[0-9]\n", ("venv/backup2",)),
            # B4: venv/ and .venv/ are not ignored; only their files are.
            150: (ign("venv/.env"), None, ("venv/.env",)),
            151: (ign(".venv/prod.key"), None, (".venv/prod.key",)),
            152: (ign("a/b/venv/.env"), None, ("a/b/venv/.env",)),
            155: (ign("x/venv/.env"), None, ("x/venv/.env",)),  # ".*" in x/.gitignore
            # Contents ignored, but a negation leaves a file untracked.
            153: ("uncommitted/unpushed", None, (".venv/keep.txt", ".venv/lib/site.py")),
            154: ("uncommitted/unpushed", None, ("a/venv/notes.txt", "a/venv/pkg/f")),
            # Documented cost: ignored only from inside itself, or file by file.
            160: (ign(".venv/.gitignore"), None, (".venv/lib/site.py",)),
            161: (ign("src/__pycache__/a.pyc"), "*.pyc\n", ("src/__pycache__/a.pyc",)),
            # A symlink with an allowlisted name, and a nested repo in node_modules/.
            162: (ign("node_modules"), "node_modules\n", ()),
            163: ("nested repository: node_modules/pkg", None, ()),
            # B7: inside an ignored directory that holds a tracked file, git
            # reports a child directory no pattern names as its own record.
            176: (ign("config/venv/"), "config/\n", ("config/venv/prod.env",)),
            177: (ign("data/x/target/"), "data/\n", ("data/x/target/notes.txt",)),
        }
        data = []
        for n, (_, gitignore, files) in cases.items():
            wt = ext / f"wt{n}"
            holder(n, wt)
            if gitignore is not None:  # this branch's own rules, on its remote
                (wt / ".gitignore").write_text(gitignore)
                git(wt, "add", "-f", ".gitignore")
                for tracked in {176: ("config/example.yml",), 177: ("data/README", "data/x/keep")}.get(n, ()):
                    (wt / tracked).parent.mkdir(parents=True, exist_ok=True)
                    (wt / tracked).write_text("tracked inside an ignored directory")
                    git(wt, "add", "-f", tracked)
                git(wt, "commit", "-q", "-m", "own ignore rules")
                git(wt, "push", "-q", "origin", f"feature/issue-{n}")
            for f in files:
                (wt / f).parent.mkdir(parents=True, exist_ok=True)
                (wt / f).write_text("only copy")
                data.append(wt / f)
        (self.root / "excludes").write_text("*-*\n")
        git(ext / "wt174", "config", "--worktree", "core.excludesFile", str(self.root / "excludes"))
        (ext / "wt153/.venv/.gitignore").write_text("*\n!keep.txt\n")
        (ext / "wt160/.venv/.gitignore").write_text("*\n")  # as uv writes it
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "data").write_text("behind a symlink")
        (ext / "wt162/node_modules").symlink_to(outside, target_is_directory=True)
        data.append(outside / "data")
        nested = ext / "wt163/node_modules/pkg"
        nested.mkdir(parents=True)
        git(nested, "init", "-q")
        (nested / "local.txt").write_text("only copy")
        git(nested, "add", "local.txt")
        git(nested, "commit", "-q", "-m", "local-only commit")
        data.append(nested / "local.txt")
        # Positive: directories a pattern names, wherever they sit.
        ok = ext / "wt165"
        holder(165, ok)
        for d in ("node_modules/pkg", "target/debug", "crate/target/debug"):
            (ok / d).mkdir(parents=True)
            (ok / d / "f").write_text("artifact")
        self.backdate(ext)
        kept = {n: (ext / f"wt{n}", reason) for n, (reason, _, _) in cases.items()}
        self.assert_kept_with_data(kept, data, removed=[(ok, "external worktree")])

    def test_tool_caches_that_ignore_themselves_are_regenerable(self):
        git, holder = self.closed_issue_repo()
        (self.project / ".git/info/exclude").write_text(
            ".env\n.benchmarks/\ndist/\nbuild/\n.wrangler/\n.coverage\nbundle-stats.json\n")
        ext = self.root / "ext"
        tag = "Signature: 8a477f597d28d172789f06886806bc55\n# created by the tool\n"

        def ign(path):
            return f"ignored file not regenerable: {path}"

        def cache(wt, d, gitignore="# Automatically created by the tool\n*\n", cachedir=tag,
                  entries=("0.14.10/data",)):
            (wt / d).mkdir(parents=True, exist_ok=True)
            (wt / d / ".gitignore").write_text(gitignore)
            if cachedir is not None:
                (wt / d / "CACHEDIR.TAG").write_text(cachedir)
            for e in entries:
                (wt / d / e).parent.mkdir(parents=True, exist_ok=True)
                (wt / d / e).write_text("cache")

        removed = {n: ext / f"wt{n}" for n in (180, 181, 182, 183, 184, 185)}
        for n, wt in removed.items():
            holder(n, wt)
        # As each tool writes it (checked against mypy, ruff and pytest).
        cache(removed[180], ".mypy_cache", "# Automatically created by mypy\n*\n",
              entries=("3.14/a.data.json",))
        cache(removed[181], ".ruff_cache", "# Automatically created by ruff.\n*\n",
              "Signature: 8a477f597d28d172789f06886806bc55")  # ruff: no newline
        cache(removed[182], ".pytest_cache", "# Created by pytest automatically.\n*\n",
              entries=("README.md", "v/cache/nodeids"))
        for d in (".mypy_cache", ".ruff_cache", ".pytest_cache", "web/.ruff_cache"):
            cache(removed[183], d)
        cache(removed[184], "a/b/.mypy_cache", "\n# comment\n\n*\n# another\n")
        (removed[184] / ".benchmarks/Darwin-CPython-3.14").mkdir(parents=True)
        (removed[184] / ".benchmarks/Darwin-CPython-3.14/0001_run.json").write_text("{}")
        (removed[185] / ".benchmarks/x").mkdir(parents=True)
        (removed[185] / ".benchmarks/x/0001.json").write_text("{}")

        cases = {  # n: (Kept reason, own .gitignore or None, files) for ext/wt<n>
            190: ("uncommitted/unpushed", None, (".mypy_cache/keep.txt",)),  # "!keep.txt"
            191: (ign(".mypy_cache/.gitignore"), None, ()),   # another pattern
            192: (ign(".ruff_cache/.gitignore"), None, ()),   # no CACHEDIR.TAG
            193: (ign(".ruff_cache/.gitignore"), None, ()),   # empty CACHEDIR.TAG
            194: (ign(".ruff_cache/.gitignore"), None, ()),   # wrong signature
            195: ("uncommitted/unpushed", None, ()),  # a symlink to a cache is untracked
            196: (ign("cfg/.mypy_cache/"), "cfg/\n", ()),      # under an ignored dir
            197: (ign(".venv/.gitignore"), None, ()),         # not a cache name
            198: (ign("foo_cache/.gitignore"), None, ()),     # not a cache name
            199: (ign(".env"), None, (".env",)),              # real data beside it
            200: (ign(".mypy_cache/.gitignore"), None, ()),   # holds a tracked file
            # git does not read a symlinked .gitignore, so the cache is untracked.
            201: ("uncommitted/unpushed", None, ()),
            # Deliberately not regenerable: hand-made files, local state, reports.
            202: (ign("dist/"), None, ("dist/index.html",)),
            203: (ign("web/build/"), None, ("web/build/app.js",)),
            204: (ign(".wrangler/"), None, (".wrangler/state/v3/d1/db.sqlite",)),
            205: (ign(".coverage"), None, (".coverage",)),
            206: (ign("web/bundle-stats.json"), None, ("web/bundle-stats.json",)),
            # .benchmarks only as a directory a pattern names.
            207: (ign(".benchmarks"), ".benchmarks\n", (".benchmarks",)),
            208: (ign(".benchmarks/run.json"), "!.benchmarks/\n*.json\n", (".benchmarks/run.json",)),
        }
        data = []
        for n, (_, gitignore, files) in cases.items():
            wt = ext / f"wt{n}"
            holder(n, wt)
            if gitignore is not None:  # this branch's own rules, on its remote
                (wt / ".gitignore").write_text(gitignore)
                git(wt, "add", "-f", ".gitignore")
                if n == 196:
                    (wt / "cfg").mkdir()
                    (wt / "cfg/example.yml").write_text("tracked inside an ignored directory")
                    git(wt, "add", "-f", "cfg/example.yml")
                git(wt, "commit", "-q", "-m", "own ignore rules")
                git(wt, "push", "-q", "origin", f"feature/issue-{n}")
            for f in files:
                (wt / f).parent.mkdir(parents=True, exist_ok=True)
                (wt / f).write_text("only copy")
                data.append(wt / f)
        cache(ext / "wt190", ".mypy_cache", "*\n!keep.txt\n")
        cache(ext / "wt191", ".mypy_cache", "*\n*.key\n", entries=("deploy.key",))
        data.append(ext / "wt191/.mypy_cache/deploy.key")
        cache(ext / "wt192", ".ruff_cache", cachedir=None)
        cache(ext / "wt193", ".ruff_cache", cachedir="")
        cache(ext / "wt194", ".ruff_cache", cachedir="Signature: 0000\n")
        outside = self.root / "outside"
        cache(outside, ".mypy_cache", entries=("notes",))
        (ext / "wt195/.mypy_cache").symlink_to(outside / ".mypy_cache", target_is_directory=True)
        data.append(outside / ".mypy_cache/notes")
        cache(ext / "wt196", "cfg/.mypy_cache")
        cache(ext / "wt197", ".venv", "*\n", entries=("lib/site.py",))  # as uv writes it
        cache(ext / "wt198", "foo_cache", entries=("notes",))
        cache(ext / "wt199", ".pytest_cache")
        for n in (197, 198):
            data.append(ext / f"wt{n}" / {197: ".venv/lib/site.py", 198: "foo_cache/notes"}[n])
        cache(ext / "wt200", ".mypy_cache")
        (ext / "wt200/.mypy_cache/notes.txt").write_text("committed")
        git(ext / "wt200", "add", "-f", ".mypy_cache/notes.txt")
        git(ext / "wt200", "commit", "-q", "-m", "notes in a cache directory")
        git(ext / "wt200", "push", "-q", "origin", "feature/issue-200")
        cache(ext / "wt201", ".pytest_cache")
        (ext / "wt201/.pytest_cache/.gitignore").unlink()
        (outside / "gitignore").write_text("*\n")
        (ext / "wt201/.pytest_cache/.gitignore").symlink_to(outside / "gitignore")
        self.backdate(ext, outside)
        kept = {n: (ext / f"wt{n}", reason) for n, (reason, _, _) in cases.items()}
        self.assert_kept_with_data(kept, data,
                                   removed=[(wt, "external worktree") for wt in removed.values()])

    def test_prunable_records_are_proven_gone_before_pruning(self):
        git, holder = self.closed_issue_repo()

        def records():
            return git(self.project, "worktree", "list", "--porcelain")

        def run(*args):
            result = self.cli(*args, "--project", str(self.project), "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            return {i["path"]: (i["status"], i["reason"]) for i in json.loads(result.stdout)["items"]}

        gone = self.root / "gone/wt70"
        holder(70, gone)
        shutil.rmtree(gone)
        # Both prune sites preview the record (maintenance and worktree pass).
        for phase in ("--projects-only", "--worktrees-only"):
            self.assertEqual(run(phase, "--check")[str(gone)],
                             ("would_remove", "prunable worktree record"))
            self.assertIn(str(gone), records())
        self.assertEqual(run("--worktrees-only")[str(gone)], ("removed", "prunable worktree record"))
        self.assertNotIn(str(gone), records())

        # A record on an unmounted volume, one behind a dangling symlink (a
        # disk that is not attached) and one whose detached HEAD no ref holds
        # are never pruned, and they keep every other record in the repo too.
        volume = f"/Volumes/clean-fixture-{os.getpid()}-{os.urandom(4).hex()}/wt71"
        holder(71, self.root / "vol/wt71")
        (self.project / ".git/worktrees/wt71/gitdir").write_text(volume + "/.git\n")
        shutil.rmtree(self.root / "vol")
        disk = self.root / "disk"
        holder(73, disk / "wt73")
        disk.rename(self.root / "disk-elsewhere")
        disk.symlink_to(self.root / "unplugged")
        orphan = self.root / "orphan/wt74"
        git(self.project, "worktree", "add", "-q", "--detach", str(orphan))
        git(orphan, "-c", "user.name=F", "-c", "user.email=f@example.test",
            "commit", "--allow-empty", "-m", "only here")
        head = git(orphan, "rev-parse", "HEAD").strip()
        shutil.rmtree(orphan)
        plain = self.root / "gone/wt72"
        holder(72, plain)
        shutil.rmtree(plain)
        expected = {
            volume: "volume not mounted: " + volume.rsplit("/", 1)[0],
            str(disk / "wt73"): f"{disk} is a symlink or unreadable",
            str(orphan): f"HEAD {head} is on no branch, remote or tag",
        }
        for args in (["--projects-only", "--check"], ["--projects-only"],
                     ["--worktrees-only", "--check"], ["--worktrees-only"]):
            status = run(*args)
            for path, reason in expected.items():
                with self.subTest(args=args, path=path):
                    self.assertEqual(status[path], ("kept", f"prunable worktree record kept: {reason}"))
                    self.assertIn(path, records())
            self.assertEqual(status[str(plain)][0], "kept")
            self.assertIn("repository has an unverified record", status[str(plain)][1])
            self.assertIn(str(plain), records())
            if "--worktrees-only" in args:  # the held branch stays in both modes
                self.assertEqual(status[f"{self.project}:feature/issue-72"],
                                 ("kept", f"checked out in worktree {plain}"))

    def test_workspace_sibling_worktree_is_not_a_project(self):
        git, holder = self.closed_issue_repo()
        clean, dirty = self.project.parent / "first-wt-clean", self.project.parent / ".first-wt-dirty"
        holder(90, clean)
        holder(91, dirty)
        (dirty / "old file.pyc").write_bytes(b"stale" * 4000)
        self.backdate(clean, dirty)
        projects = self.cli("--projects-only", "--check", "--json")
        self.assertEqual(projects.returncode, 0, projects.stderr)
        paths = [i["path"] for i in json.loads(projects.stdout)["items"]]
        self.assertFalse([p for p in paths if p.startswith(str(clean)) or p.startswith(str(dirty))])
        for mode in (["--check"], []):
            result = self.cli(*mode, "--worktrees-only", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            status = {i["path"]: (i["status"], i["reason"]) for i in json.loads(result.stdout)["items"]}
            self.assertEqual(status[str(clean)], ("would_remove" if mode else "removed", "external worktree"))
            self.assertEqual(status[str(dirty)], ("kept", "uncommitted/unpushed"))
            self.assertEqual(clean.exists(), bool(mode))
            self.assertTrue(self.project.parent.is_dir())

    def test_without_github_only_issue_checks_are_skipped(self):
        git, holder = self.closed_issue_repo(gh="exit 1")
        stale, issue_ext = self.root / "ext/wt80", self.root / "ext/issue-81"
        issue_managed = self.project / ".loom/worktrees/issue-82"
        for n, wt in ((80, stale), (81, issue_ext), (82, issue_managed)):
            holder(n, wt)
        git(self.project, "branch", "feature/issue-83")
        git(self.project, "push", "-q", "origin", "feature/issue-83")
        self.backdate(self.root / "ext", self.project / ".loom")
        for mode, items in self.run_both():
            status = {i["path"]: (i["status"], i["reason"]) for i in items}
            self.assertEqual(items[0]["status"], "skipped")
            self.assertIn("GitHub", items[0]["reason"])
            self.assertEqual(status[str(stale)], ("would_remove" if mode else "removed", "external worktree"))
            for wt in (issue_ext, issue_managed):
                self.assertEqual(status[str(wt)], ("kept", "issue state unknown"))
                self.assertTrue(wt.exists())
            self.assertEqual(status[f"{self.project}:feature/issue-83"], ("kept", "issue state unknown"))
            self.assertIn("feature/issue-83", git(self.project, "branch"))

    def test_main_bare_and_detached_worktrees(self):
        git, holder = self.closed_issue_repo()
        detached = self.root / "ext/detached"
        git(self.project, "worktree", "add", "-q", "--detach", str(detached), "main")
        git(self.project, "push", "-q", "origin", "main")
        bare = self.project.parent / "bare"
        git(self.root, "clone", "-q", "--bare", str(self.root / "remote.git"), str(bare))
        bare_wt = self.root / "ext/bare-wt"
        git(bare, "worktree", "add", "-q", "--detach", str(bare_wt), "main")
        self.backdate(self.root / "ext", self.project)
        for mode in (["--check"], []):  # whole workspace, bare repo included
            result = self.cli(*mode, "--worktrees-only", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            status = {i["path"]: (i["status"], i["reason"]) for i in json.loads(result.stdout)["items"]}
            self.assertEqual(status[str(detached)], ("would_remove" if mode else "removed", "external worktree"))
            self.assertNotIn(str(self.project), status)
            self.assertNotIn(str(bare_wt), status)
            self.assertTrue((self.project / ".git").is_dir())
            self.assertTrue(bare_wt.exists())

    def test_offline_worktree_phase(self):
        self.stub("gh", "exit 1")
        result = self.cli("--worktrees-only", "--json", "--project", str(self.project))
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["items"][0]["status"], "skipped")
        self.assertIn("GitHub", data["items"][0]["reason"])
        self.assertTrue((self.project / "old file.pyc").exists())


    def tmp_pass_runs(self, tmp):
        """--check, then a live run, of the whole tool with the /tmp clone pass
        confined to fixtures named after `tmp`. Every other /private/tmp entry is
        hidden by the git stub, the system cache sweeps and reports are stubbed
        out, and every tool-native cache command is a no-op stub, so the live
        run changes nothing outside the fixture HOME, workspace and `tmp`."""
        self.stub("python3", 'case "$*" in *system_sweep.py*|*system_report.py*) exit 0;; esac\n'
                  'exec /usr/bin/python3 "$@"')
        self.stub("git", f'case "$*" in *"{tmp}"*) ;; *"/private/tmp/"*) exit 1;; esac\n'
                  'exec /usr/bin/git "$@"')
        for tool in ("brew", "pip", "uv", "pnpm", "bun"):
            self.stub(tool, "exit 0")
        self.stub("docker", "exit 1")
        for mode in (["--check"], []):
            result = self.cli(*mode, "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            items = json.loads(result.stdout)["items"]
            self.assertEqual([i for i in items if i["status"] == "failed"], [], mode)
            yield mode, {i["path"]: (i["status"], i["reason"]) for i in items}

    def test_tmp_full_clone_gets_the_ignored_file_check(self):
        git, holder = self.closed_issue_repo()
        git(self.project, "push", "-q", "origin", "main")
        tmp = Path(tempfile.mkdtemp(dir="/private/tmp", prefix="clean-fixture-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env_clone, deps_clone = Path(f"{tmp}-env"), Path(f"{tmp}-deps")
        for clone in (env_clone, deps_clone):
            self.addCleanup(shutil.rmtree, clone, ignore_errors=True)
            git(self.root, "clone", "-q", str(self.root / "remote.git"), str(clone))
            (clone / ".git/info/exclude").write_text(".env\nnode_modules/\n")
        (env_clone / ".env").write_text("only copy")
        (deps_clone / "node_modules/pkg").mkdir(parents=True)
        (deps_clone / "node_modules/pkg/index.js").write_text("module.exports = 1\n")
        self.backdate(env_clone, deps_clone)

        for mode, status in self.tmp_pass_runs(tmp):
            check = mode == ["--check"]
            self.assertEqual(status[str(env_clone)], ("kept", "ignored file not regenerable: .env"))
            self.assertEqual((env_clone / ".env").read_text(), "only copy")
            self.assertEqual(status[str(deps_clone)],
                             ("would_remove" if check else "removed", "stale tmp clone"))
            self.assertEqual(deps_clone.exists(), check)

    def test_tmp_worktree_locks_are_honored_in_check_and_live(self):
        git, holder = self.closed_issue_repo()
        tmp = Path(tempfile.mkdtemp(dir="/private/tmp", prefix="clean-fixture-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        dead = "claude agent a (pid 999999 start Tue Oct 27 23:12:16 2026)"
        cases = {  # n: (worktree, lock, kept reason or None if removed)
            211: (Path(f"{tmp}-plain"), "kept by hand", "locked: kept by hand"),
            212: (Path(f"{tmp}-live"), self.live_lock(), f"locked by running process {os.getpid()}"),
            213: (Path(f"{tmp}-dead"), dead, None),
        }
        for n, (wt, lock, _) in cases.items():
            self.addCleanup(shutil.rmtree, wt, ignore_errors=True)
            holder(n, wt, lock)
        # A worktree whose parent repository was deleted is kept as well.
        orphan_repo, orphan = self.root / "gone-repo", Path(f"{tmp}-orphan")
        self.addCleanup(shutil.rmtree, orphan, ignore_errors=True)
        git(self.root, "init", "-q", "-b", "main", str(orphan_repo))
        git(orphan_repo, "commit", "--allow-empty", "-m", "base")
        git(orphan_repo, "worktree", "add", "-q", "--detach", str(orphan), "main")
        shutil.rmtree(orphan_repo)
        self.backdate(*(wt for wt, _, _ in cases.values()), orphan)

        for mode, status in self.tmp_pass_runs(tmp):
            check = mode == ["--check"]
            branches = git(self.project, "branch", "--format=%(refname:short)").split()
            for n, (wt, _, reason) in cases.items():
                branch = f"{self.project}:feature/issue-{n}"
                if reason:
                    self.assertEqual(status[str(wt)], ("kept", reason), mode)
                    self.assertTrue(wt.is_dir())
                    self.assertTrue(self.locked(git, self.project, wt))
                    self.assertEqual(status[branch], ("kept", f"checked out in worktree {wt}"))
                    self.assertIn(f"feature/issue-{n}", branches)
                else:
                    self.assertEqual(status[str(wt)],
                                     ("would_remove" if check else "removed", "stale tmp worktree"))
                    self.assertEqual(status[branch],
                                     ("would_remove" if check else "removed", "closed issue"))
                    self.assertEqual(wt.exists(), check)
                    self.assertEqual(f"feature/issue-{n}" in branches, check)
                    if check:  # --check unlocks nothing
                        self.assertTrue(self.locked(git, self.project, wt))
            self.assertNotIn(status.get(str(orphan), ("kept",))[0], ("would_remove", "removed"))
            self.assertTrue(orphan.is_dir())

    # Home scratch directories (#28). Every fixture lives in the fixture HOME
    # and a fixture XDG_CACHE_HOME; the /tmp clone pass, the system sweeps and
    # every native cache command are stubbed out as in tmp_pass_runs.
    def scratch_runs(self, *args, **env):
        """--check, then a live run; yield (mode, {path: [(status, reason)]})."""
        self.stub("python3", 'case "$*" in *system_sweep.py*|*system_report.py*) exit 0;; esac\n'
                  'exec /usr/bin/python3 "$@"')
        self.stub("git", 'case "$*" in *"/private/tmp/"*) exit 1;; esac\nexec /usr/bin/git "$@"')
        for tool in ("brew", "pip", "uv", "pnpm", "bun"):
            self.stub(tool, "exit 0")
        self.stub("docker", "exit 1")
        self.stub("gh", "exit 1")
        if not (self.bin / "lsof").exists():
            self.stub("lsof", "exit 1")
        for mode in (["--check"], []):
            result = self.cli(*mode, *args, "--json", **env)
            self.assertEqual(result.returncode, 0, result.stderr)
            records = {}
            for i in json.loads(result.stdout)["items"]:
                records.setdefault(i["path"], []).append((i["status"], i["reason"]))
            yield mode, records, result

    def scratch_repo(self):
        """self.project as a repository pushed to remote.git; returns git()."""
        def git(repo, *args):
            return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                                   "-c", "user.email=f@example.test", *args],
                                  check=True, capture_output=True, text=True).stdout
        remote = self.root / "remote.git"
        git(self.root, "init", "-q", "--bare", "-b", "main", str(remote))
        git(self.project, "init", "-q", "-b", "main")
        (self.project / "README").write_text("fixture\n")
        git(self.project, "add", "README")
        git(self.project, "commit", "-q", "-m", "base")
        git(self.project, "remote", "add", "origin", str(remote))
        git(self.project, "push", "-q", "origin", "main")
        return git

    def scratch_worktree(self, git, wt, branch):
        git(self.project, "branch", branch)
        git(self.project, "push", "-q", "origin", branch)
        wt.parent.mkdir(parents=True, exist_ok=True)
        git(self.project, "worktree", "add", "-q", str(wt), branch)

    def scratch_clone(self, git, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        git(self.root, "clone", "-q", str(self.root / "remote.git"), str(dest))
        return dest

    def test_home_scratch_directories_check_then_clean(self):
        git = self.scratch_repo()
        h, cache = self.root, self.root / "xdg-cache"
        removed = {
            h / "loom-1-builder": None,                     # empty
            h / "loom-2-builder.AbCd1234": None,            # one clean, pushed clone
            h / "loom-3-doctor": None,                      # one clean linked worktree
            h / "agent-scratch-1": None,                    # scratch.home_globs
            cache / "loom-15-worktrees.Ab12Cd34": None,     # built-in cache shape
            cache / "tmp-wt.x": None,                       # scratch.cache_globs
        }
        kept = {
            h / "loom-4-judge": "uncommitted/unpushed: repo",
            h / "loom-5-builder": "uncommitted/unpushed: repo",
            h / "loom-6-builder": "uncommitted/unpushed: repo",
            h / "loom-7-builder": "ignored file not regenerable: .env: repo",
            h / "loom-8-builder": "nested repository: tests/fixture: repo",
            h / "loom-9-builder": "locked: keep me: wt",
            h / "loom-10-builder": "recent activity: repo/README",
            h / "loom-11-builder": "worktree of a missing repository: wt",
            h / "loom-12-builder": "uncommitted/unpushed: b",
            h / "loom-13-builder": "loose file: notes.log",
            h / "loom-19-builder": "bare repository: mirror.git",
            h / "loom-20-builder": "symlink: link",
        }
        for d in list(removed) + list(kept):
            d.mkdir(parents=True)
        self.scratch_clone(git, h / "loom-2-builder.AbCd1234/repo")
        wt3 = h / "loom-3-doctor/wt"
        self.scratch_worktree(git, wt3, "scratch-3")
        (self.scratch_clone(git, h / "loom-4-judge/repo") / "draft.txt").write_text("wip")
        repo5 = self.scratch_clone(git, h / "loom-5-builder/repo")
        git(repo5, "commit", "-q", "--allow-empty", "-m", "local only")
        repo6 = self.scratch_clone(git, h / "loom-6-builder/repo")
        (repo6 / "README").write_text("stashed\n")
        git(repo6, "stash", "-q")
        repo7 = self.scratch_clone(git, h / "loom-7-builder/repo")
        (repo7 / ".git/info/exclude").write_text(".env\n")
        (repo7 / ".env").write_text("only copy")
        repo8 = self.scratch_clone(git, h / "loom-8-builder/repo")
        (repo8 / ".git/info/exclude").write_text("tests/\n")
        git(self.root, "init", "-q", str(repo8 / "tests/fixture"))
        (repo8 / "tests/fixture/data.txt").write_text("dirty")
        wt9 = h / "loom-9-builder/wt"
        self.scratch_worktree(git, wt9, "scratch-9")
        git(self.project, "worktree", "lock", "--reason", "keep me", str(wt9))
        self.scratch_clone(git, h / "loom-10-builder/repo")
        gone = h / "gone-repo"
        git(self.root, "init", "-q", "-b", "main", str(gone))
        git(gone, "commit", "-q", "--allow-empty", "-m", "base")
        git(gone, "worktree", "add", "-q", "--detach", str(h / "loom-11-builder/wt"), "main")
        shutil.rmtree(gone)
        clean12 = self.scratch_clone(git, h / "loom-12-builder/a")
        (self.scratch_clone(git, h / "loom-12-builder/b") / "draft.txt").write_text("wip")
        self.scratch_clone(git, h / "loom-13-builder/repo")
        (h / "loom-13-builder/notes.log").write_text("agent log")
        git(self.root, "init", "-q", "--bare", str(h / "loom-19-builder/mirror.git"))
        (h / "loom-20-builder/link").symlink_to(h / "loom-1-builder")
        # Never candidates: other names (the shapes are anchored, ASCII and
        # case-sensitive), a symlink, a workspace dir, a denied name, a home
        # shape in the cache directory, ~/.cache while XDG_CACHE_HOME points
        # elsewhere.
        target = h / "elsewhere/target"
        others = [h / "loom-notes", h / "GitHub", h / "loom-16-Builder", h / "loom-16-builder.ab",
                  h / "xloom-16-builder", h / "loom-16-büilder",
                  cache / "loom-17-builder", h / ".cache/loom-18-worktrees.Ab12Cd34", target]
        for d in others:
            d.mkdir(parents=True)
        (h / "loom-14-builder").symlink_to(target)
        config = h / "clean.toml"
        config.write_text('[scratch]\nhome_globs = ["agent-scratch-*", "GitH*", "work*"]\n'
                          'cache_globs = ["tmp-wt.*"]\n')
        self.backdate(*removed, *kept, *others)
        os.utime(h / "loom-10-builder/repo/README")

        for mode, records, result in self.scratch_runs("--system-only", CLEAN_CONFIG=str(config),
                                                       XDG_CACHE_HOME=str(cache)):
            check = mode == ["--check"]
            for d in removed:
                self.assertEqual(records.get(str(d)), [("would_remove" if check else "removed",
                                                        "home scratch directory")], (mode, d))
                self.assertEqual(d.exists(), check)
            for d, reason in kept.items():
                self.assertEqual(records.get(str(d)), [("kept", reason)], (mode, d))
                self.assertTrue(d.is_dir())
            for d in others + [h / "loom-14-builder", self.project.parent]:
                self.assertNotIn(str(d), records)
                self.assertTrue(d.is_dir())
            # Nothing inside a scratch directory gets a record of its own.
            inside = [p for p in records if any(p.startswith(f"{d}/") for d in [*removed, *kept])]
            self.assertEqual(inside, [], mode)
            self.assertTrue(clean12.is_dir())
            self.assertEqual((repo7 / ".env").read_text(), "only copy")
            listed = git(self.project, "worktree", "list", "--porcelain")
            self.assertEqual(f"worktree {wt3}\n" in listed, check)
            self.assertIn(f"worktree {wt9}\n", listed)
            self.assertTrue(self.locked(git, self.project, wt9))
            self.assertIn("Home scratch directories (idle >7 days)", result.stderr)

    def test_home_scratch_stale_lock_released_only_in_a_live_run(self):
        git = self.scratch_repo()
        wt = self.root / "loom-21-builder/wt"
        self.scratch_worktree(git, wt, "scratch-21")
        git(self.project, "worktree", "lock", "--reason",
            "claude agent a (pid 999999 start Tue Oct 27 23:12:16 2026)", str(wt))
        self.backdate(wt.parent)
        for mode, records, _ in self.scratch_runs("--system-only"):
            check = mode == ["--check"]
            self.assertEqual(records.get(str(wt.parent)),
                             [("would_remove" if check else "removed", "home scratch directory")])
            self.assertEqual(wt.parent.exists(), check)
            if check:  # --check unlocks nothing
                self.assertTrue(self.locked(git, self.project, wt))
        self.assertNotIn(str(wt), git(self.project, "worktree", "list", "--porcelain"))

    def test_home_scratch_open_handles_and_threshold(self):
        busy, young = self.root / "loom-22-builder", self.root / "loom-23-builder"
        for d in (busy, young):
            (d / "sub").mkdir(parents=True)
        (busy / "sub/log").write_text("")
        self.backdate(busy, young)
        # Two days old: recent under the default of 7, idle under a setting of 1.
        two_days = __import__("time").time() - 2 * 86400
        os.utime(young / "sub", (two_days, two_days))
        self.stub("lsof", f'case "$*" in *"{busy}"*) printf "p1\\nn{busy}/sub/log\\n"; exit 0;; esac\n'
                  'exit 1')
        for mode, records, _ in self.scratch_runs("--system-only"):
            self.assertEqual(records.get(str(busy)), [("kept", "open handles: sub/log")], mode)
            self.assertEqual(records.get(str(young)), [("kept", "recent activity: sub")], mode)
        config = self.root / "clean.toml"
        config.write_text("[thresholds]\nhome_scratch_days = 1\n")
        for mode, records, result in self.scratch_runs("--system-only", CLEAN_CONFIG=str(config)):
            check = mode == ["--check"]
            self.assertEqual(records.get(str(young)),
                             [("would_remove" if check else "removed", "home scratch directory")])
            self.assertIn("Home scratch directories (idle >1 days)", result.stderr)
        self.assertTrue(busy.is_dir())

    def test_home_scratch_environment_does_not_configure_the_pass(self):
        young = self.root / "loom-24-builder"
        young.mkdir()
        two_days = __import__("time").time() - 2 * 86400
        os.utime(young, (two_days, two_days))
        other = self.root / "agent-scratch-2"
        other.mkdir()
        self.backdate(other)
        # Shell variables the loader fills must not be seeded from the environment.
        for mode, records, _ in self.scratch_runs(
                "--system-only", HOME_SCRATCH_DAYS="1", HOME_SCRATCH_GLOBS="agent-*",
                CACHE_SCRATCH_GLOBS="agent-*", XDG_CACHE_HOME=str(self.root)):
            self.assertEqual(records.get(str(young)), [("kept", "recent activity: .")], mode)
            self.assertNotIn(str(other), records)
        self.assertTrue(other.is_dir())

    def test_home_scratch_scoped_run_skips_the_step(self):
        scratch = self.root / "loom-25-builder"
        scratch.mkdir()
        self.backdate(scratch)
        for mode, records, result in self.scratch_runs("--system-only", "--project", str(self.project)):
            self.assertEqual(records.get(str(self.root)),
                             [("skipped", "home scratch directories omitted from scoped runs")])
            self.assertNotIn(str(scratch), records)
            self.assertEqual(result.stderr.count("home scratch directories (omitted from scoped runs)"), 1)
        self.assertTrue(scratch.is_dir())

    def test_home_scratch_worktree_is_left_to_this_pass(self):
        """A clean worktree of a workspace project inside a kept scratch
        directory is not removed by the worktree pass either."""
        git = self.scratch_repo()
        holder = self.root / "loom-26-builder"
        wt = holder / "wt"
        self.scratch_worktree(git, wt, "scratch-26")
        (self.scratch_clone(git, holder / "dirty") / "draft.txt").write_text("wip")
        self.backdate(holder)
        for mode, records, _ in self.scratch_runs():
            self.assertEqual(records.get(str(holder)), [("kept", "uncommitted/unpushed: dirty")], mode)
            self.assertNotIn(str(wt), records)
            self.assertTrue(wt.is_dir())
        self.assertIn(f"worktree {wt}\n", git(self.project, "worktree", "list", "--porcelain"))

    def test_home_scratch_mktemp_workspace_projects_fixtures_and_workspace_refs(self):
        """Covers #91, #92 and #93: workspace-project mktemp names + hyphenated
        slugs, disposable scratch logs/fixtures/internal worktrees inside mktemp
        dirs, and workspace-ref commit backup verification."""
        git = self.scratch_repo()
        h = self.root
        pname = self.project.name

        # Create a local backup tag in self.project that is NOT pushed to remote.git (#93).
        git(self.project, "checkout", "-q", "-b", "temp-backup")
        git(self.project, "commit", "-q", "--allow-empty", "-m", "workspace backup only")
        git(self.project, "tag", "doctor-backup/test-local")
        git(self.project, "checkout", "-q", "main")
        git(self.project, "branch", "-q", "-D", "temp-backup")

        # 1. Workspace-project mktemp dir with inherited tag, logs, symlink, bare fixture,
        #    dirty local git-init fixture, internal worktree, and ignored .loom/logs + dist/.
        mk_rich = h / f"{pname}-8025-root.z8d4Xiw0"
        mk_rich.mkdir(parents=True)
        # Clone directly from self.project (so it inherits doctor-backup/test-local),
        # then repoint origin to remote.git so doctor-backup/test-local is NOT on origin!
        git(self.root, "clone", "-q", str(self.project), str(mk_rich / "repo"))
        git(mk_rich / "repo", "remote", "set-url", "origin", str(self.root / "remote.git"))
        (mk_rich / "repo/.git/info/exclude").write_text(".loom/\nweb/dist/\n")
        (mk_rich / "repo/.loom/logs").mkdir(parents=True)
        (mk_rich / "repo/.loom/logs/run.log").write_text("ok\n")
        (mk_rich / "repo/web/dist").mkdir(parents=True)
        (mk_rich / "repo/web/dist/bundle.js").write_text("// built\n")
        # Internal linked worktree of mk_rich/repo
        git(mk_rich / "repo", "worktree", "add", "-q", "-b", "internal-wt",
            str(mk_rich / "worktrees/repo/issue-101"), "main")
        # Loose scratch files, symlink, bare fixture, dirty local fixture, local clone
        (mk_rich / "claim.log").write_text("claimed\n")
        (mk_rich / "link.log").symlink_to(mk_rich / "claim.log")
        git(self.root, "init", "-q", "--bare", str(mk_rich / "fixture-remote.git"))
        git(self.root, "init", "-q", str(mk_rich / "guard-fixture"))
        (mk_rich / "guard-fixture/dirty.txt").write_text("synthetic fixture\n")
        git(self.root, "clone", "-q", str(mk_rich / "repo"), str(mk_rich / "compose"))
        git(mk_rich / "compose", "commit", "-q", "--allow-empty", "-m", "throwaway compose")

        # 2. Hyphenated loom-* names (with and without mktemp suffix) (#91).
        mk_hyph = h / "loom-14856-independent-judge.ksgVwhHs"
        self.scratch_clone(git, mk_hyph / "repo")
        (mk_hyph / "fresh.json").write_text("{}\n")
        plain_hyph = h / "loom-14857-guide-judge"
        self.scratch_clone(git, plain_hyph / "repo")

        # 3. Non-numbered workspace-project slug with mktemp suffix (#91).
        mk_slug = h / f"{pname}-flow-doctor-ready.LTZ5I9Fx"
        self.scratch_clone(git, mk_slug / "repo")
        (mk_slug / "handback.md").write_text("done\n")

        # 3b. --shared mktemp clone whose alternate source was removed after making a
        #     local branch commit (so HEAD's commit+tree exist locally while ancestor/main
        #     objects live in the removed alternate), and every ref tip is backed up in
        #     self.project (#93).
        alt_src = h / "deleted-alt-source"
        self.scratch_clone(git, alt_src)
        mk_shared_ok = h / f"{pname}-6994-local-orphan.UMOfSb0J"
        mk_shared_ok.mkdir(parents=True)
        git(self.root, "clone", "-q", "--shared", str(alt_src), str(mk_shared_ok / "repo"))
        git(mk_shared_ok / "repo", "remote", "set-url", "origin", str(self.root / "remote.git"))
        git(mk_shared_ok / "repo", "checkout", "-q", "-b", "local/6994-orphan-repair")
        (mk_shared_ok / "repo/file").write_text("repaired\n")
        git(mk_shared_ok / "repo", "add", "file")
        git(mk_shared_ok / "repo", "commit", "-q", "-m", "backed in workspace")
        git(self.project, "fetch", "-q", str(mk_shared_ok / "repo"),
            "local/6994-orphan-repair:refs/heads/backed-6994")

        # 3c. Pure review --shared mktemp clone (no local commits of its own, so HEAD
        #     itself lives in the alternate) chained off a sibling mktemp candidate
        #     that sorts alphabetically BEFORE it and is removed earlier in the same
        #     live pass (#96).
        mk_shared_parent = h / "loom-14862-builder.Ehcpd2x4"
        self.scratch_clone(git, mk_shared_parent / "repo")
        mk_shared_judge = h / "loom-14863-judge.vt1ybdnG"
        mk_shared_judge.mkdir(parents=True)
        git(self.root, "clone", "-q", "--shared",
            str(mk_shared_parent / "repo"), str(mk_shared_judge / "repo"))
        git(mk_shared_judge / "repo", "remote", "set-url", "origin", str(self.root / "remote.git"))

        # 4. Kept cases:
        # 4a. Unpushed commit in mktemp external-backed clone that is NOT in self.project (#93).
        mk_unbacked = h / f"{pname}-8108-doctor.aJHB3h4r"
        self.scratch_clone(git, mk_unbacked / "repo")
        git(mk_unbacked / "repo", "commit", "-q", "--allow-empty", "-m", "exists nowhere else")
        (mk_unbacked / "notes.log").write_text("log\n")

        # 4a2. --shared mktemp clone whose alternate was removed AND holds an unbacked local commit.
        mk_shared_unbacked = h / f"{pname}-6995-shared-unbacked.Ab98Cd76"
        mk_shared_unbacked.mkdir(parents=True)
        git(self.root, "clone", "-q", "--shared", str(alt_src), str(mk_shared_unbacked / "repo"))
        git(mk_shared_unbacked / "repo", "remote", "set-url", "origin", str(self.root / "remote.git"))
        git(mk_shared_unbacked / "repo", "checkout", "-q", "-b", "local/6995-unbacked")
        (mk_shared_unbacked / "repo/file").write_text("unbacked\n")
        git(mk_shared_unbacked / "repo", "add", "file")
        git(mk_shared_unbacked / "repo", "commit", "-q", "-m", "shared unbacked")

        # 4a3. Pure --shared mktemp clone whose alternate was removed AND has uncommitted tracked edit (#96).
        mk_shared_dirty = h / "loom-14864-dirty-judge.Xy12Za34"
        mk_shared_dirty.mkdir(parents=True)
        git(self.root, "clone", "-q", "--shared", str(alt_src), str(mk_shared_dirty / "repo"))
        git(mk_shared_dirty / "repo", "remote", "set-url", "origin", str(self.root / "remote.git"))
        (mk_shared_dirty / "repo/file").write_text("dirty tracked edit\n")
        shutil.rmtree(alt_src)

        # 4b. Dirty internal worktree of external-backed clone inside mktemp dir (#92).
        mk_dirty_wt = h / "loom-14078-doctor.SFNZR2Zf"
        self.scratch_clone(git, mk_dirty_wt / "repo")
        git(mk_dirty_wt / "repo", "worktree", "add", "-q", "-b", "wt-dirty",
            str(mk_dirty_wt / "worktrees/issue-1"), "main")
        (mk_dirty_wt / "worktrees/issue-1/wip.txt").write_text("uncommitted")

        # 4c. Standalone git-init repo in mktemp dir with NO external-backed checkout (#92).
        mk_proto = h / f"{pname}-99-proto.AbCd1234"
        git(self.root, "init", "-q", "-b", "main", str(mk_proto / "proto"))
        git(mk_proto / "proto", "commit", "-q", "--allow-empty", "-m", "unbacked proto")

        # 5. Non-matching names: plain extension (.backup), all-digits suffix (.123456), non-mktemp non-loom.
        non_candidates = [
            h / f"{pname}-notes.backup",
            h / f"{pname}-notes.123456",
            h / f"{pname}-judge-test",
        ]
        for d in non_candidates:
            d.mkdir(parents=True)

        removed = [mk_rich, mk_hyph, plain_hyph, mk_slug, mk_shared_ok,
                   mk_shared_parent, mk_shared_judge]
        kept = {
            mk_unbacked: "uncommitted/unpushed: repo",
            mk_shared_unbacked: "uncommitted/unpushed: repo",
            mk_shared_dirty: "uncommitted/unpushed: repo",
            mk_dirty_wt: "uncommitted/unpushed: worktrees/issue-1",
            mk_proto: "uncommitted/unpushed: proto",
        }
        self.backdate(*removed, *kept, *non_candidates)

        for mode, records, _ in self.scratch_runs("--system-only"):
            check = mode == ["--check"]
            for d in removed:
                self.assertEqual(records.get(str(d)),
                                 [("would_remove" if check else "removed", "home scratch directory")],
                                 (mode, d))
                self.assertEqual(d.exists(), check, (mode, d))
            for d, reason in kept.items():
                self.assertEqual(records.get(str(d)), [("kept", reason)], (mode, d))
                self.assertTrue(d.is_dir())
            for d in non_candidates:
                self.assertNotIn(str(d), records, (mode, d))
                self.assertTrue(d.is_dir())


if __name__ == "__main__":
    unittest.main()
