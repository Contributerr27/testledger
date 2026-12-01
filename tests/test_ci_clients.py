"""CI client tests run fully offline using stub HTTP sessions."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from testledger.ingest.azure_devops import AzureDevOpsClient
from testledger.ingest.azure_devops import fetch_builds as fetch_azdo_builds
from testledger.ingest.github_actions import GitHubActionsClient, fetch_runs
from testledger.ingest.jenkins import JenkinsClient, fetch_builds
from testledger.models import Outcome


class _Resp:
    def __init__(self, payload, status=200, raw: bytes | None = None):
        self._payload, self.status_code, self.content = payload, status, raw or b""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class _GHSession:
    headers: dict = {}

    def __init__(self, fixtures: Path):
        self.fixtures = fixtures
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.write(fixtures / "junit/surefire.xml", "TEST-results.xml")
            zf.write(fixtures / "cucumber/cucumber.json", "cucumber.json")
        self.zip = buf.getvalue()

    def get(self, url, params=None, timeout=None):
        if url.endswith("/runs"):
            if params.get("page", 1) > 1:
                return _Resp({"workflow_runs": []})
            return _Resp(json.loads((self.fixtures / "ci/gha_runs.json").read_text(encoding="utf-8")))
        if url.endswith("/artifacts"):
            return _Resp(
                {
                    "artifacts": [
                        {
                            "id": 1,
                            "name": "test-results",
                            "expired": False,
                            "archive_download_url": "https://x/zip",
                        }
                    ]
                }
            )
        if url.endswith("/zip"):
            return _Resp(None, raw=self.zip)
        raise AssertionError(url)


def test_github_actions_fetch_runs_detects_attempts(fixtures: Path):
    client = GitHubActionsClient("acme/shop", token="t", session=_GHSession(fixtures))
    runs = fetch_runs("acme/shop", workflow="ci.yml", since=datetime(2026, 9, 1, tzinfo=UTC), client=client)
    assert len(runs) == 2
    assert {r.attempt for r in runs} == {1, 2} and all(r.commit_sha == "abc1234def" for r in runs)
    assert all(r.source == "github-actions" for r in runs)
    assert all(r.job == "test-results" for r in runs)  # the artifact name
    assert len(runs[0].results) == 15  # 12 junit + 3 cucumber merged


class _JSession:
    headers: dict = {}
    auth = None

    def __init__(self, fixtures: Path):
        self.fixtures = fixtures

    def get(self, url, params=None, timeout=None):
        if url.endswith("/job/acme-main/api/json"):
            return _Resp(json.loads((self.fixtures / "ci/jenkins_job.json").read_text(encoding="utf-8")))
        if "/11/testReport" in url:
            return _Resp(
                json.loads((self.fixtures / "ci/jenkins_report_fail.json").read_text(encoding="utf-8"))
            )
        if "/12/testReport" in url:
            return _Resp(
                json.loads((self.fixtures / "ci/jenkins_report_pass.json").read_text(encoding="utf-8"))
            )
        return _Resp(None, status=404)


def test_jenkins_fetch_builds_counts_same_sha_as_rerun(fixtures: Path):
    client = JenkinsClient("https://ci.acme.com", session=_JSession(fixtures))
    runs = fetch_builds(
        "https://ci.acme.com", "acme-main", since=datetime(2026, 9, 1, tzinfo=UTC), client=client
    )
    assert [r.attempt for r in runs] == [1, 2]
    first, second = runs
    assert first.failed == 1 and second.failed == 0
    assert first.branch == "origin/main" and first.source == "jenkins"
    assert first.job == second.job == "acme-main"


class _AZSession:
    headers: dict = {}
    auth = None

    def __init__(self, fixtures: Path):
        self.fixtures = fixtures

    def get(self, url, params=None, timeout=None):
        params = params or {}
        if url.endswith("/_apis/build/builds"):
            assert params.get("api-version") == "7.1"
            # Only finished builds, in a defined order, so $top means "the latest N".
            assert params.get("statusFilter") == "completed"
            assert params.get("queryOrder") == "queueTimeDescending"
            return _Resp(json.loads((self.fixtures / "ci/azdo_builds.json").read_text(encoding="utf-8")))
        if url.endswith("/_apis/test/runs"):
            assert params.get("includeRunDetails") == "true"
            build_uri = params.get("buildUri", "")
            if build_uri.endswith("/101"):
                return _Resp(
                    json.loads((self.fixtures / "ci/azdo_runs_101.json").read_text(encoding="utf-8"))
                )
            if build_uri.endswith("/102"):
                return _Resp(
                    json.loads((self.fixtures / "ci/azdo_runs_102.json").read_text(encoding="utf-8"))
                )
            return _Resp({"value": []})
        for run_id in (5001, 5002, 5003, 5004, 5005):
            if url.endswith(f"/_apis/test/Runs/{run_id}/results"):
                return _Resp(
                    json.loads((self.fixtures / f"ci/azdo_results_{run_id}.json").read_text(encoding="utf-8"))
                )
        raise AssertionError(url)


def test_azure_devops_fetch_builds_maps_outcomes_and_attempts(fixtures: Path):
    client = AzureDevOpsClient("https://dev.azure.com/acme", "shop", session=_AZSession(fixtures))
    runs = fetch_azdo_builds(
        "https://dev.azure.com/acme",
        "shop",
        since=datetime(2026, 9, 1, tzinfo=UTC),
        client=client,
    )
    # Build 101 has the Unit job (attempt 1, then a retry = attempt 2), a different Integration
    # job (attempt 1, not a rerun of Unit) and a run still in progress (skipped).
    # Build 102 is a classic run without a pipelineReference: attempt 1.
    assert [(r.run_id, r.job, r.attempt) for r in runs] == [
        ("azdo-101-5001", "Test/Unit/Unit", 1),
        ("azdo-101-5004", "Test/Integration/Integration", 1),
        ("azdo-101-5002", "Test/Unit/Unit", 2),
        ("azdo-102-5003", "Test run 1", 1),
    ]
    first = runs[0]
    assert first.source == "azure-devops"
    assert first.commit_sha == "aaaaaaa1111" and first.branch == "refs/heads/main"
    by_id = {r.test_id: r for r in first.results}
    assert by_id["Shop.Tests.CartTest.adds_item"].outcome == Outcome.FAILED
    assert by_id["Shop.Tests.CartTest.adds_item"].duration_s == 1.5
    assert by_id["Shop.Tests.CartTest.adds_item"].message == "Expected 2 but was 1"
    assert by_id["Shop.Tests.CartTest.adds_item"].suite == "Shop.Tests.CartTest"
    assert by_id["Shop.Tests.CartTest.empties"].outcome == Outcome.PASSED
    assert by_id["Shop.Tests.CartTest.guest_checkout"].outcome == Outcome.SKIPPED
    assert first.failed == 1 and runs[2].failed == 0
    # The Integration job's pass is not a rerun of the Unit job's failure.
    assert runs[1].failed == 0 and runs[1].attempt == 1


class _StubAZ:
    """Hands back canned builds, test runs and results; no HTTP."""

    def __init__(self, builds, runs_by_build, results_by_run):
        self._b, self._r, self._res = builds, runs_by_build, results_by_run

    def builds(self, definition=None, since=None, max_builds=100):
        return self._b

    def test_runs(self, build_uri):
        return self._r[build_uri]

    def run_results(self, run_id):
        return self._res[run_id]


def _az_build(i: int, sha: str, start: str, definition: int = 12, branch: str = "refs/heads/main") -> dict:
    return {
        "id": i,
        "uri": f"vstfs:///Build/Build/{i}",
        "status": "completed",
        "sourceVersion": sha,
        "sourceBranch": branch,
        "definition": {"id": definition},
        "startTime": start,
    }


def _az_run(i: int, job: str, attempt: int, started: str, stage_attempt: int = 1) -> dict:
    return {
        "id": i,
        "state": "Completed",
        "startedDate": started,
        "pipelineReference": {
            "stageReference": {"stageName": "Test", "attempt": stage_attempt},
            "jobReference": {"jobName": job, "attempt": attempt},
        },
    }


_ONE = [{"automatedTestName": "A.t", "outcome": "Passed"}]
_SINCE = datetime(2026, 9, 1, tzinfo=UTC)


def _fetch(builds, runs, results=None):
    client = _StubAZ(builds, runs, results or {i: _ONE for i in range(1, 50)})
    return fetch_azdo_builds("https://x", "p", since=_SINCE, client=client)


def test_azure_devops_matrix_legs_are_separate_jobs_not_reruns():
    runs = _fetch(
        [_az_build(1, "s1", "2026-09-10T09:00:00Z")],
        {
            "vstfs:///Build/Build/1": [
                _az_run(1, "windows", 1, "2026-09-10T09:01:00Z"),
                _az_run(2, "linux", 1, "2026-09-10T09:02:00Z"),
            ]
        },
    )
    assert sorted((r.job, r.attempt) for r in runs) == [("Test/linux", 1), ("Test/windows", 1)]


def test_azure_devops_stage_attempt_is_the_fallback_and_job_retry_counts():
    ref = _az_run(2, "unit", 0, "2026-09-10T09:20:00Z", stage_attempt=2)
    ref["pipelineReference"]["jobReference"] = {"jobName": "unit"}  # no job attempt
    runs = _fetch(
        [_az_build(1, "s1", "2026-09-10T09:00:00Z")],
        {"vstfs:///Build/Build/1": [_az_run(1, "unit", 1, "2026-09-10T09:01:00Z"), ref]},
    )
    assert [r.attempt for r in runs] == [1, 2]


def test_azure_devops_two_publish_tasks_in_one_job_are_one_execution():
    runs = _fetch(
        [_az_build(1, "s1", "2026-09-10T09:00:00Z")],
        {
            "vstfs:///Build/Build/1": [
                _az_run(1, "unit", 1, "2026-09-10T09:01:00Z"),
                _az_run(2, "unit", 1, "2026-09-10T09:02:00Z"),
            ]
        },
        {1: _ONE, 2: [{"automatedTestName": "B.t", "outcome": "Passed"}]},
    )
    assert len(runs) == 1 and runs[0].attempt == 1 and len(runs[0].results) == 2


def test_azure_devops_same_named_classic_runs_in_one_build_are_each_attempt_1():
    classic = [
        {
            "id": 1,
            "name": "JUnit_TestResults_77",
            "state": "Completed",
            "startedDate": "2026-09-10T09:01:00Z",
        },
        {
            "id": 2,
            "name": "JUnit_TestResults_77",
            "state": "Completed",
            "startedDate": "2026-09-10T09:02:00Z",
        },
    ]
    runs = _fetch([_az_build(77, "s1", "2026-09-10T09:00:00Z")], {"vstfs:///Build/Build/77": classic})
    assert sorted((r.run_id, r.attempt) for r in runs) == [("azdo-77-1", 1), ("azdo-77-2", 1)]


def test_azure_devops_results_without_any_name_are_skipped():
    runs = _fetch(
        [_az_build(1, "s1", "2026-09-10T09:00:00Z")],
        {"vstfs:///Build/Build/1": [_az_run(1, "unit", 1, "2026-09-10T09:01:00Z")]},
        {1: [{"outcome": "Failed"}, {"testCase": None, "outcome": "Failed"}, *_ONE]},
    )
    assert [r.test_id for r in runs[0].results] == ["A.t"]


def test_azure_devops_other_pipeline_or_branch_on_same_sha_is_not_a_rerun():
    builds = [
        _az_build(1, "s1", "2026-09-10T09:00:00Z", definition=12),
        _az_build(2, "s1", "2026-09-10T10:00:00Z", definition=99),  # nightly pipeline
        _az_build(3, "s1", "2026-09-10T11:00:00Z", definition=12, branch="refs/heads/dev"),
        _az_build(4, "s1", "2026-09-10T12:00:00Z", definition=12),  # manual re-queue: a real rerun
    ]
    runs_by_build = {
        f"vstfs:///Build/Build/{i}": [_az_run(i, "unit", 1, f"2026-09-10T{8 + i:02d}:01:00Z")]
        for i in (1, 2, 3, 4)
    }
    runs = _fetch(builds, runs_by_build)
    assert {r.run_id.split("-")[1]: r.attempt for r in runs} == {"1": 1, "2": 1, "3": 1, "4": 2}


def test_azure_devops_unfinished_builds_and_runs_are_skipped():
    running = _az_build(1, "s1", "2026-09-10T09:00:00Z")
    running["status"] = "inProgress"
    runs = _fetch(
        [running, _az_build(2, "s2", "2026-09-10T10:00:00Z")],
        {
            "vstfs:///Build/Build/1": [_az_run(1, "unit", 1, "2026-09-10T09:01:00Z")],
            "vstfs:///Build/Build/2": [
                {**_az_run(2, "unit", 1, "2026-09-10T10:01:00Z"), "state": "InProgress"},
                _az_run(3, "unit", 1, "2026-09-10T10:02:00Z"),
            ],
        },
    )
    assert [r.run_id for r in runs] == ["azdo-2-3"]


def test_azure_devops_outcomes_and_test_id_fallbacks():
    runs = _fetch(
        [_az_build(1, "s1", "2026-09-10T09:00:00Z")],
        {"vstfs:///Build/Build/1": [_az_run(1, "unit", 1, "2026-09-10T09:01:00Z")]},
        {
            1: [
                {"automatedTestName": "A.warn", "outcome": "Warning"},
                {"automatedTestName": "A.abort", "outcome": "Aborted"},
                {"automatedTestName": "A.unspec", "outcome": "Unspecified"},
                {"automatedTestName": "A.none", "outcome": "None"},
                {"testCaseTitle": "Titled test", "outcome": "Passed"},
            ]
        },
    )
    out = {r.test_id: r.outcome for r in runs[0].results}
    assert out["A.warn"] == Outcome.PASSED
    assert out["A.abort"] == Outcome.SKIPPED
    assert out["A.unspec"] == Outcome.SKIPPED and out["A.none"] == Outcome.SKIPPED
    assert out["Titled test"] == Outcome.PASSED


def test_azure_devops_results_are_paged_with_skip():
    pages = []

    class _S:
        headers: dict = {}
        auth = None

        def get(self, url, params=None, timeout=None):
            pages.append((params["$top"], params["$skip"]))
            size = 1000 if params["$skip"] == 0 else 5
            return _Resp({"value": [{"automatedTestName": f"T.{params['$skip']}.{i}"} for i in range(size)]})

    client = AzureDevOpsClient("https://dev.azure.com/acme", "shop", session=_S())
    assert len(client.run_results(7)) == 1005
    assert pages == [(1000, 0), (1000, 1000)]


def test_azure_devops_client_sends_pat_as_basic_auth(fixtures: Path):
    session = _AZSession(fixtures)
    client = AzureDevOpsClient("https://dev.azure.com/acme", "shop", token="secret-pat", session=session)
    assert session.auth == ("", "secret-pat")
    assert client.base == "https://dev.azure.com/acme/shop"
