"""Regression: one failed historical-PR lookup made review_setup exit 2 and stopped a review (local 6-lane run 1)."""
import io
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import review_ado
import review_common
import review_setup
from review_common import AdoClient, ReviewError, TransientProviderError

SNAPSHOT = {"repository": {"id": "repo", "project": {"id": "project"}}}
COMMIT = "a" * 40
ORG_URL = "https://dev.azure.com/example"


class FakeAdo:
    """Associates COMMIT with PR 7; the per-PR GET raises the queued errors before succeeding."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.gets = 0

    def request(self, method, path, body=None):
        if method == "POST":
            return {"results": [{COMMIT: [{"pullRequestId": 7}]}, {}]}
        self.gets += 1
        if self.errors:
            raise self.errors.pop(0)
        return {"pullRequestId": 7, "title": "Earlier change", "status": "completed"}


class HistoricalPullRequestTests(unittest.TestCase):
    def resolve(self, client):
        delays = []
        return review_ado._resolve_origin_prs(client, SNAPSHOT, [COMMIT], sleep=delays.append), delays

    def test_transient_failure_is_retried_and_the_metadata_kept(self):
        client = FakeAdo(TransientProviderError("timed out"), TransientProviderError("HTTP 503"))
        result, delays = self.resolve(client)
        self.assertEqual(3, client.gets)
        self.assertEqual([1.0, 2.0], delays)
        self.assertEqual("Earlier change", result["pull_requests"]["7"]["title"])
        self.assertEqual(([], [], True), (result["warnings"], result["notes"], result["complete"]))

    def test_persistent_transient_failure_is_a_non_blocking_note(self):
        client = FakeAdo(*[TransientProviderError("timed out")] * 3)
        result, _ = self.resolve(client)
        self.assertEqual(3, client.gets)
        self.assertEqual({"id": 7, "status": "metadata-unavailable"}, result["pull_requests"]["7"])
        self.assertEqual(["Historical PR 7 metadata is unavailable."], result["notes"])
        self.assertEqual([], result["warnings"])
        self.assertTrue(result["complete"])
        self.assertEqual([7], result["commits"][COMMIT]["pr_ids"])

    def test_non_transient_failure_is_not_retried(self):
        client = FakeAdo(ReviewError("ADO query failed (HTTP 404)"))
        result, delays = self.resolve(client)
        self.assertEqual((1, []), (client.gets, delays))
        self.assertEqual(["Historical PR 7 metadata is unavailable."], result["notes"])
        self.assertTrue(result["complete"])

    def test_markdown_lists_notes_separately_from_warnings(self):
        text = review_ado.render_context_markdown({"complete": True, "warnings": [], "notes": ["Historical PR 7 metadata is unavailable."]})
        self.assertIn("## Notes (non-blocking)", text)
        self.assertNotIn("## Warnings", text)


class CommitQueryLimitTests(unittest.TestCase):
    """Regression: Zoran PR 5968749 blamed over 500 commits, so setup exited 2 on every try and the PR was quarantined."""

    def test_the_limit_reviews_with_partial_history_instead_of_failing(self):
        commits = [COMMIT, "b" * 40, "c" * 40]
        result = review_ado._resolve_origin_prs(FakeAdo(), {**SNAPSHOT, "pr_number": 5968749}, commits, max_commits=2)
        self.assertEqual(([], True), (result["warnings"], result["complete"]))
        partial = result["partial_history"]
        self.assertEqual((5968749, 2, 3), (partial["pr"], partial["limit"], partial["commits"]))
        self.assertIn("Reviewing PR 5968749 with partial history: commit query limit 2 reached", partial["message"])
        self.assertEqual([partial["message"]], result["notes"])
        self.assertEqual("not-queried-limit", result["commits"]["c" * 40]["status"])

    def test_within_the_limit_history_is_not_partial(self):
        result = review_ado._resolve_origin_prs(FakeAdo(), SNAPSHOT, [COMMIT])
        self.assertIsNone(result["partial_history"])


class TransportClassificationTests(unittest.TestCase):
    def request(self, result):
        with patch.object(review_common.subprocess, "run", return_value=result):
            AdoClient(ORG_URL, retries=0).request("GET", "project/_apis/git/repositories/repo/pullRequests/7")

    def test_timeouts_connection_failures_and_throttling_are_transient(self):
        for result in (SimpleNamespace(returncode=28, stdout=b""), SimpleNamespace(returncode=7, stdout=b""),
                       SimpleNamespace(returncode=0, stdout=b"429"), SimpleNamespace(returncode=0, stdout=b"503")):
            with self.subTest(result=result), self.assertRaises(TransientProviderError):
                self.request(result)
        with patch.object(review_common.subprocess, "run", side_effect=subprocess.TimeoutExpired("curl", 35)):
            with self.assertRaises(TransientProviderError):
                AdoClient(ORG_URL, retries=0).request("GET", "project/_apis/git/repositories/repo/pullRequests/7")

    def test_other_client_errors_are_not_transient(self):
        for status in (b"403", b"404"):
            with self.subTest(status=status), self.assertRaises(ReviewError) as caught:
                self.request(SimpleNamespace(returncode=0, stdout=status))
            self.assertNotIsInstance(caught.exception, TransientProviderError)


class FakeProvider:
    def __init__(self, report):
        self.report = report

    def resolve(self, pr, repo_hint=None):
        return SimpleNamespace(repo="Nova", pr=pr, iteration=1, provider="ado")

    def git_auth(self):
        return None

    def collect_context(self, resolved, worktree):
        return self.report


class RouterExitCodeTests(unittest.TestCase):
    def route(self, report, stderr=None):
        prepared = SimpleNamespace(slot=0, worktree=Path("w"), merge_sha=COMMIT, prepared_at="now")
        with patch.object(review_setup, "prepare", return_value=prepared), redirect_stdout(io.StringIO()), redirect_stderr(stderr or io.StringIO()):
            return review_setup.route(provider=FakeProvider(report), pr=1, repo="Nova", slot=0, root=Path("."))

    def test_notes_alone_do_not_fail_setup(self):
        self.assertEqual(0, self.route({"complete": True, "warnings": [], "notes": ["Historical PR 7 metadata is unavailable."]}))

    def test_partial_history_does_not_fail_setup_and_is_logged(self):
        partial = review_common.partial_history(1, 2000, 2400)
        stderr = io.StringIO()
        self.assertEqual(0, self.route({"complete": True, "warnings": [], "notes": [partial["message"]],
                                        "partial_history": partial}, stderr))
        self.assertIn("WARNING: Reviewing PR 1 with partial history: commit query limit 2000 reached", stderr.getvalue())

    def test_warnings_still_return_2(self):
        report = {"complete": False, "warnings": ["A commit-to-PR query failed."], "notes": ["Historical PR 7 metadata is unavailable."]}
        self.assertEqual(2, self.route(report))


if __name__ == "__main__":
    unittest.main()
