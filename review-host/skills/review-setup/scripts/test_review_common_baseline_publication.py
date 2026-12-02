import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from review_common import ReviewError, SourcePool


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout.strip()


class BaselinePublicationRecoveryTests(unittest.TestCase):
    """A publisher interrupted mid-protocol must not block every later publication."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        origin = root / "origin"
        origin.mkdir()
        _git(origin, "init", "-q")
        self.commits = []
        for index in range(3):
            _git(origin, "commit", "-q", "--allow-empty", "-m", str(index))
            self.commits.append(_git(origin, "rev-parse", "HEAD"))
        store = root / "common" / "review-setup" / "source-stores" / "zoran.git"
        _git(root, "clone", "-q", "--bare", str(origin), str(store))
        # The protocol needs only the paths and identity a validated SourcePool derives.
        pool = object.__new__(SourcePool)
        pool.state = SimpleNamespace(identity="test-workspace")
        pool.module = {"name": "Zoran", "path": "repos/Zoran", "url": "https://example.invalid/Zoran"}
        pool.repo_key = "zoran"
        pool.repo_name = "Zoran"
        pool.directory = root / "common" / "review-setup" / "pool"
        pool.store = store
        pool.state_path = pool.directory / "zoran.json"
        pool._baseline_cache = None
        self.pool = pool
        pool._publish_generation_transaction(self.commits[0])

    def _leave_intent(self, sha: str, phase: str) -> dict:
        """What a publisher that stopped after recording `phase` leaves behind."""
        intent = self.pool._new_publication_intent(sha, 1000)
        if phase != "prepared":
            self.pool._apply_publication_refs(intent)
        if phase == "state-applied":
            self.pool._write_state(intent["target_state"])
        return self.pool._write_publication_intent(intent, phase)

    def _assert_published(self, sha: str, **kept):
        self.assertIsNone(self.pool._load_publication_intent())
        self.assertEqual(sha, self.pool.cached_baseline_sha())
        state = self.pool._read_state()
        for key, value in kept.items():
            self.assertEqual(value, state[key])

    def test_prepared_intent_survives_a_write_outside_the_protocol(self):
        self._leave_intent(self.commits[1], "prepared")
        self.pool._write_state({"history_priming": {"status": "primed"}})

        self.pool._publish_generation_transaction(self.commits[2])

        self._assert_published(self.commits[2], history_priming={"status": "primed"})

    def test_applied_publication_whose_intent_still_says_prepared_rolls_forward(self):
        intent = self._leave_intent(self.commits[1], "prepared")
        self.pool._apply_publication_refs(intent)
        self.pool._write_state(intent["target_state"])
        self.pool._write_state({"maintenance_at": "2026-12-01T17:00:00Z"})

        self.pool._publish_generation_transaction(self.commits[1])

        self._assert_published(self.commits[1], maintenance_at="2026-12-01T17:00:00Z")

    def test_state_applied_intent_whose_state_write_was_lost_is_reapplied(self):
        old_state = self.pool._read_state()
        self._leave_intent(self.commits[1], "state-applied")
        self.pool._write_state({**old_state, "maintenance_at": "2026-12-01T17:00:00Z"})

        self.pool._publish_generation_transaction(self.commits[2])

        self._assert_published(self.commits[2], maintenance_at="2026-12-01T17:00:00Z")

    def test_a_baseline_the_intent_cannot_explain_still_refuses(self):
        self._leave_intent(self.commits[1], "prepared")
        self.pool._write_state({"baseline_sha": self.commits[2]})

        with self.assertRaisesRegex(ReviewError, "does not match prepared intent"):
            self.pool._publish_generation_transaction(self.commits[2])
        self.assertIsNotNone(self.pool._load_publication_intent())


if __name__ == "__main__":
    unittest.main()
