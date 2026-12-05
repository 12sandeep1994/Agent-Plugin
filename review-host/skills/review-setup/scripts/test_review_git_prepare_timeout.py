"""Kit Git calls take no fixed limit, only the rest of the phase's exec budget; a large tree on a slow mount outlasted
300 s, and a cold warm-up `worktree add` on Blob did too."""
import ast
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import review_commit as commit
import review_git_prepare as prepare
import review_common as common
from review_common import WORKTREE_GIT_TIMEOUT, CommandNotStartedError, ReviewError


class WorktreeGitTimeoutTests(unittest.TestCase):
    def test_nested_reset_clean_and_checkout_get_the_worktree_limit(self):
        with patch.object(prepare, "worktree_rows", return_value=[]), \
                patch.object(prepare, "_find_worktree_row", return_value=object()), \
                patch.object(prepare, "_worktree_functional", return_value=True), \
                patch.object(prepare, "_clear_operation_markers"), \
                patch.object(prepare, "run_git") as run_git:
            prepare._prepare_nested(MagicMock(read_only=False), MagicMock(), Path("/nested"), "a" * 40)
        self.assertEqual(
            [call.args[1][0] for call in run_git.call_args_list],
            ["reset", "clean", "checkout", "reset", "clean"],
        )
        for call in run_git.call_args_list:
            self.assertEqual(call.kwargs.get("timeout"), prepare._WORKTREE_GIT_TIMEOUT)
        self.assertIsNone(prepare._WORKTREE_GIT_TIMEOUT)


class CommitReadTimeoutTests(unittest.TestCase):
    def test_source_fingerprint_whole_tree_reads_get_the_worktree_limit(self):
        def fake_read(repo, args, check=True, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

        with patch.object(commit, "run_git_read", side_effect=fake_read) as run_git_read, \
                patch.object(commit, "current_ref", return_value=None):
            commit.source_fingerprint(Path("/source"))
        commands = [call.args[1][:2] for call in run_git_read.call_args_list]
        for expected in (["diff", "--no-ext-diff"], ["ls-files", "--others"], ["status", "--porcelain=v1"]):
            self.assertIn(expected, commands)
        for call in run_git_read.call_args_list:
            self.assertEqual(call.kwargs.get("timeout"), WORKTREE_GIT_TIMEOUT)
        self.assertIsNone(WORKTREE_GIT_TIMEOUT)


class WholeTreeScanTimeoutTests(unittest.TestCase):
    def test_status_and_ignored_scans_get_the_worktree_limit(self):
        # Prepare's postconditions and reviewd's slot admission call these on the outer worktree.
        import review_common as common

        for name in ("run_git", "run_git_read"):
            with patch.object(common, name, return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as runner:
                read_only = name == "run_git_read"
                common.git_status(Path("/source"), read_only=read_only)
                common.git_ignored_paths(Path("/source"), read_only=read_only)
            self.assertEqual(runner.call_count, 2)
            for call in runner.call_args_list:
                self.assertEqual(call.kwargs.get("timeout"), WORKTREE_GIT_TIMEOUT)


class PhaseBudgetTests(unittest.TestCase):
    """Every kit Git call may use the rest of the phase (the 3500 s exec cap less a margin), never more."""

    def _spawned_timeout(self, **kwargs):
        with patch.object(common, "run_owned",
                          return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as owned:
            common.run_git(Path("/repo"), ["rev-parse", "HEAD"], read_only=True, **kwargs)
        return owned.call_args.kwargs["timeout"]

    def test_git_without_a_timeout_gets_the_rest_of_the_phase(self):
        for kwargs in ({}, {"timeout": WORKTREE_GIT_TIMEOUT}):
            before = common.phase_remaining()
            spawned = self._spawned_timeout(**kwargs)
            self.assertLessEqual(spawned, before)
            self.assertGreater(spawned, before - 5)
        self.assertGreater(common.phase_remaining(), 300)
        self.assertLessEqual(common.phase_remaining(), common.DEFAULT_PHASE_BUDGET - common.PHASE_MARGIN)

    def test_an_explicit_timeout_is_kept_but_never_runs_past_the_phase(self):
        self.assertEqual(self._spawned_timeout(timeout=20), 20)
        with patch.object(common, "_PHASE_DEADLINE", time.monotonic() + 50):
            self.assertLessEqual(self._spawned_timeout(timeout=3600), 50)

    def test_a_spent_phase_starts_no_git(self):
        with patch.object(common, "_PHASE_DEADLINE", time.monotonic() - 1), \
                patch.object(common, "run_owned") as owned:
            with self.assertRaises(CommandNotStartedError):
                common.run_git(Path("/repo"), ["status"])
            with self.assertRaises(ReviewError):
                with common.fetch_session():
                    pass
        owned.assert_not_called()

    def test_history_sessions_default_to_the_phase_not_300_seconds(self):
        with common.fetch_session() as session:
            self.assertGreater(session.timeout, 300)
            self.assertLessEqual(session.timeout, common.phase_remaining() + 1)
        with common.fetch_session(3600) as session:
            self.assertLessEqual(session.timeout, common.phase_remaining() + 1)
        with common.fetch_session(30) as session:
            self.assertEqual(session.timeout, 30)

    def _child_deadline(self, env):
        code = "import review_common as c; print(repr(c._PHASE_DEADLINE))"
        out = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent, env=env,
                             capture_output=True, text=True, check=True).stdout
        return float(out)

    def test_child_processes_share_the_parent_deadline_and_new_phases_start_fresh(self):
        self.assertEqual(os.environ[common.PHASE_DEADLINE_ENV], repr(common._PHASE_DEADLINE))
        self.assertEqual(self._child_deadline(dict(os.environ)), common._PHASE_DEADLINE)
        fresh = {k: v for k, v in os.environ.items() if k != common.PHASE_DEADLINE_ENV}
        fresh[common.PHASE_BUDGET_ENV] = "600"
        started = time.monotonic()
        deadline = self._child_deadline(fresh)
        self.assertGreaterEqual(deadline, started + 600 - common.PHASE_MARGIN)
        self.assertLessEqual(deadline, time.monotonic() + 600 - common.PHASE_MARGIN)
        # A deadline further out than any phase could have set is not trusted.
        fresh[common.PHASE_DEADLINE_ENV] = repr(time.monotonic() + 100000)
        self.assertLess(self._child_deadline(fresh), time.monotonic() + 600)

    def test_no_kit_git_call_sets_a_fixed_limit(self):
        """A literal timeout on a Git runner would cap that call below the phase budget again."""
        offenders = []
        for path in sorted(Path(__file__).parent.glob("*.py")):
            if path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id in {"run_git", "run_git_read", "fetch_session"}):
                    for keyword in node.keywords:
                        if keyword.arg == "timeout" and isinstance(keyword.value, ast.Constant):
                            offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [])

    def test_merge_sandbox_git_gets_the_rest_of_the_exec(self):
        import MergeSandbox as merge

        with patch.object(merge, "run", return_value=({"exitCode": 0, "stderr": ""}, "")) as run:
            merge.git(Path("/repo"), "status")
        self.assertGreater(run.call_args.args[2], 300)
        self.assertLessEqual(run.call_args.args[2], 3500 - 60)


class StaleRefLockTests(unittest.TestCase):
    def test_an_orphaned_prepare_ref_lock_is_removed_and_a_fresh_one_kept(self):
        import tempfile

        ref = "refs/review-setup/prepare/zoran-1"
        with tempfile.TemporaryDirectory() as store:
            lock = Path(store) / f"{ref}.lock"
            lock.parent.mkdir(parents=True)
            lock.write_text("0" * 40)
            prepare._clear_stale_ref_lock(Path(store), ref)
            self.assertTrue(lock.exists())
            old = time.time() - prepare._STALE_REF_LOCK_SECONDS - 1
            os.utime(lock, (old, old))
            prepare._clear_stale_ref_lock(Path(store), ref)
            self.assertFalse(lock.exists())
            prepare._clear_stale_ref_lock(Path(store), ref)


class PrepareBusyTests(unittest.TestCase):
    """A lock wait that times out before the slot is touched is retryable; one after Step 3 began is not."""

    def _prepare(self, destructive):
        def fake(*, stage, **kwargs):
            stage["destructive"] = destructive
            raise common.LockWaitTimeout("prepare-fetch lock busy")

        with patch.object(prepare, "_prepare", side_effect=fake):
            prepare.prepare(root=Path("/root"), resolved=MagicMock(), slot=0, auth=None)

    def test_a_lock_timeout_before_step_3_is_prepare_busy(self):
        with self.assertRaises(prepare.PrepareBusy) as raised:
            self._prepare(False)
        self.assertIn("prepare-fetch lock busy", str(raised.exception))

    def test_a_lock_timeout_after_step_3_began_stays_a_plain_timeout(self):
        with self.assertRaises(common.LockWaitTimeout) as raised:
            self._prepare(True)
        self.assertNotIsInstance(raised.exception, prepare.PrepareBusy)

    def test_a_held_lock_past_its_budget_raises_lock_wait_timeout(self):
        import fcntl
        import tempfile

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "source.lock"
            with open(path, "w") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                with common.lock_session(0.2):
                    with self.assertRaises(common.LockWaitTimeout):
                        with common._scoped_lock(path, kind="compatibility", resource="compatibility", scope="repo"):
                            pass


if __name__ == "__main__":
    unittest.main()
