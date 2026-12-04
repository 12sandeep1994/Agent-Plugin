import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from review_common import import_cache_history, shallow_fetch_args


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )


class ShallowFetchArgsTests(unittest.TestCase):
    def test_shallow_updating_fetches_compare_only_size_and_mtime(self):
        args = shallow_fetch_args("fetch", "--update-shallow")

        self.assertEqual(
            ["-c", "core.checkStat=minimal", "fetch", "--update-shallow"], args
        )

    def test_git_deepens_a_shallow_store_with_the_prefixed_arguments(self):
        with tempfile.TemporaryDirectory() as temp:
            origin = Path(temp, "origin")
            origin.mkdir()
            self.assertEqual(0, _git(origin, "init", "-q").returncode)
            for index in range(3):
                result = _git(origin, "commit", "-q", "--allow-empty", "-m", str(index))
                self.assertEqual(0, result.returncode, result.stderr)
            store = Path(temp, "store.git")
            clone = _git(
                Path(temp), "clone", "-q", "--bare", "--depth=1",
                origin.as_uri(), str(store),
            )
            self.assertEqual(0, clone.returncode, clone.stderr)

            deepened = _git(
                store,
                *shallow_fetch_args(
                    "-c", "protocol.file.allow=always", "fetch", "--no-tags",
                    "--update-shallow", "--deepen=1", "--", origin.as_uri(), "HEAD",
                ),
            )

            self.assertEqual(0, deepened.returncode, deepened.stderr)
            count = _git(store, "rev-list", "--count", "FETCH_HEAD").stdout.strip()
            self.assertEqual("2", count)


class ImportCacheHistoryTests(unittest.TestCase):
    """The acquisition cache's history reaches the store, deepening only when a plain fetch could not."""

    def _import(self, temp: Path, store_depth: int | None):
        origin = Path(temp, "origin")
        origin.mkdir()
        self.assertEqual(0, _git(origin, "init", "-q").returncode)
        for index in range(5):
            result = _git(origin, "commit", "-q", "--allow-empty", "-m", str(index))
            self.assertEqual(0, result.returncode, result.stderr)
        tip = _git(origin, "rev-parse", "HEAD").stdout.strip()
        cache = Path(temp, "cache.git")
        clone = _git(Path(temp), "clone", "-q", "--bare", "--depth=3", origin.as_uri(), str(cache))
        self.assertEqual(0, clone.returncode, clone.stderr)
        store = Path(temp, "store.git")
        if store_depth:
            made = _git(Path(temp), "clone", "-q", "--bare", f"--depth={store_depth}", origin.as_uri(), str(store))
        else:
            made = _git(Path(temp), "init", "-q", "--bare", str(store))
        self.assertEqual(0, made.returncode, made.stderr)
        fetches = []

        def fetch_store(args):
            fetches.append(args)
            return _git(store, *args)

        result = import_cache_history(
            fetch_store, lambda args: _git(store, *args), lambda args: _git(cache, *args),
            cache.as_uri(), [tip], depth=100000,
            local_args=shallow_fetch_args("-c", "protocol.file.allow=always", "fetch", "--no-tags",
                                          "--update-shallow"),
        )
        self.assertEqual(0, result.returncode, result.stderr)
        count = _git(store, "rev-list", "--count", tip).stdout.strip()
        return fetches, count

    def test_a_store_without_the_tip_gets_the_caches_history_in_one_fetch(self):
        with tempfile.TemporaryDirectory() as temp:
            fetches, count = self._import(Path(temp), store_depth=None)

        self.assertEqual("3", count, "the store holds all the history the cache has")
        self.assertEqual(1, len(fetches), "a deepen could add nothing, and would re-send the whole pack")
        self.assertFalse(any(arg.startswith("--deepen") for arg in fetches[0]))

    def test_a_store_holding_the_tip_shallower_than_the_cache_is_deepened(self):
        with tempfile.TemporaryDirectory() as temp:
            fetches, count = self._import(Path(temp), store_depth=1)

        self.assertEqual("3", count, "the store reaches the cache's boundary")
        self.assertEqual(2, len(fetches))
        self.assertIn("--deepen=100000", fetches[1])


if __name__ == "__main__":
    unittest.main()
