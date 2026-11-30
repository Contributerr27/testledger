"""Azure DevOps Pipelines ingester.

Azure DevOps keeps test results in *test runs* linked to builds. This client
reads builds through ``_apis/build/builds`` (optionally filtered by
``definitions`` and ``minTime``), finds the test runs of each build through
``_apis/test/runs?buildUri=…``, and pulls per-test results from
``_apis/test/Runs/{id}/results`` (all with ``api-version=7.1``).

One build usually publishes several test runs: one per ``PublishTestResults`` task, job,
stage or matrix leg. Each run carries a ``pipelineReference`` naming its stage, phase and job
and their attempt numbers. An *execution* is one (build, stage, phase, job, attempt); runs that
share one are merged, because they are parts of the same execution (two publish tasks in one
job). ``TestRun.job`` is ``stage/phase/job``, which stays the same when the stage or job is
retried, so the legs of a matrix are separate jobs and never reruns of each other. The attempt
comes from ``jobReference.attempt``, falling back to ``stageReference.attempt``. A later build of
the same pipeline definition and branch on the same SHA and job is a rerun too (attempt 2, 3, …).
A test run without a ``pipelineReference`` (classic pipelines) is its own execution, with the
run name as its job, and always counts as attempt 1 (two runs with the same default name in one
build are not reruns of each other, so the test run id is part of their group).

Authentication: a Personal Access Token read from the environment variable
named by ``sources.azure_devops.token_env`` (default ``AZURE_DEVOPS_TOKEN``),
sent as the password of an HTTP basic-auth pair (any user name works).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import requests

from testledger.models import Outcome, TestResult, TestRun

API_VERSION = "7.1"
RESULTS_PAGE = 1000  # Results - List allows at most $top=1000

_OUTCOME = {
    "PASSED": Outcome.PASSED,
    "FAILED": Outcome.FAILED,
    "ERROR": Outcome.ERROR,
    "TIMEOUT": Outcome.ERROR,
    "ABORTED": Outcome.SKIPPED,
    "NOTEXECUTED": Outcome.SKIPPED,
    "INCONCLUSIVE": Outcome.SKIPPED,
    "NOTIMPACTED": Outcome.SKIPPED,
    "BLOCKED": Outcome.SKIPPED,
    "WARNING": Outcome.PASSED,
}


class AzureDevOpsClient:
    def __init__(
        self,
        org_url: str,
        project: str,
        token: str | None = None,
        session: requests.Session | None = None,
    ):
        self.base = f"{org_url.rstrip('/')}/{project}"
        self.session = session or requests.Session()
        if token:
            # Azure DevOps PATs go in the basic-auth password; the user name is ignored.
            self.session.auth = ("", token)
        self.session.headers["User-Agent"] = "testledger"

    def builds(
        self,
        definition: str | int | None = None,
        since: datetime | None = None,
        max_builds: int = 100,
    ) -> list[dict]:
        params: dict[str, str | int] = {
            "api-version": API_VERSION,
            "$top": max_builds,
            "queryOrder": "queueTimeDescending",
            "statusFilter": "completed",
        }
        if definition is not None:
            params["definitions"] = definition
        if since is not None:
            params["minTime"] = since.astimezone(UTC).isoformat()
        resp = self.session.get(f"{self.base}/_apis/build/builds", params=params, timeout=30)
        resp.raise_for_status()
        return resp.json().get("value", [])

    def test_runs(self, build_uri: str) -> list[dict]:
        # includeRunDetails=true asks for all run properties; pipelineReference is one of them.
        params: dict[str, str] = {
            "buildUri": build_uri,
            "includeRunDetails": "true",
            "api-version": API_VERSION,
        }
        resp = self.session.get(f"{self.base}/_apis/test/runs", params=params, timeout=30)
        resp.raise_for_status()
        return resp.json().get("value", [])

    def run_results(self, run_id: int) -> list[dict]:
        """All results of a run, paged with ``$skip`` (``$top`` is capped at 1000 by the API)."""
        out: list[dict] = []
        while True:
            params: dict[str, str | int] = {
                "api-version": API_VERSION,
                "$top": RESULTS_PAGE,
                "$skip": len(out),
            }
            resp = self.session.get(
                f"{self.base}/_apis/test/Runs/{run_id}/results", params=params, timeout=60
            )
            resp.raise_for_status()
            page = resp.json().get("value", [])
            out.extend(page)
            if len(page) < RESULTS_PAGE:
                return out


def _when(iso: str | None, fallback: datetime) -> datetime:
    if not iso:
        return fallback
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC)


def _name(case: dict) -> str:
    return (
        case.get("automatedTestName")
        or case.get("testCaseTitle")
        or (case.get("testCase") or {}).get("name")
        or ""
    )


def _result(case: dict) -> TestResult:
    test_id = _name(case)
    # Unknown outcomes (None, Unspecified, InProgress, Paused, NotApplicable) earn no pass value.
    outcome = _OUTCOME.get(str(case.get("outcome", "")).upper(), Outcome.SKIPPED)
    return TestResult(
        test_id=test_id,
        name=test_id.rsplit(".", 1)[-1],
        suite=test_id.rsplit(".", 1)[0] if "." in test_id else "",
        outcome=outcome,
        duration_s=float(case.get("durationInMs") or 0.0) / 1000.0,
        message=(case.get("errorMessage") or "")[:300] or None,
    )


def _job_of(tr: dict) -> tuple[str | None, int]:
    """``(stage/phase/job, attempt)`` of a test run, or ``(None, 1)`` without a pipelineReference."""
    ref = tr.get("pipelineReference") or {}
    stage, phase, job = (ref.get(k) or {} for k in ("stageReference", "phaseReference", "jobReference"))
    names = [n for n in (stage.get("stageName"), phase.get("phaseName"), job.get("jobName")) if n]
    attempt = job.get("attempt") or stage.get("attempt") or 1
    return ("/".join(names) or None, int(attempt)) if ref else (None, 1)


def fetch_builds(
    org_url: str,
    project: str,
    *,
    since: datetime,
    token_env: str = "AZURE_DEVOPS_TOKEN",
    definition: str | int | None = None,
    max_builds: int = 100,
    client: AzureDevOpsClient | None = None,
) -> list[TestRun]:
    client = client or AzureDevOpsClient(org_url, project, os.environ.get(token_env))
    # One TestRun per execution: (build, job, attempt). Runs that share one are merged.
    executions: dict[tuple, dict] = {}
    builds = sorted(
        client.builds(definition, since, max_builds),
        key=lambda b: b.get("startTime") or b.get("queueTime") or "",
    )
    for build in builds:
        if build.get("status") not in (None, "completed"):
            continue
        build_start = _when(
            build.get("startTime") or build.get("finishTime") or build.get("queueTime"), since
        )
        if build_start < since:
            continue
        for tr in client.test_runs(build["uri"]):
            if tr.get("state") not in (None, "Completed"):
                continue
            # A result with no name at all would merge unrelated tests into one account: skip it.
            results = [_result(c) for c in client.run_results(tr["id"]) if _name(c)]
            if not results:
                continue
            job, attempt = _job_of(tr)
            if job is None:
                # Classic pipeline: no stage/job info. Each test run is its own execution and
                # the run name stands in for the job, so runs never count as reruns of each other.
                job, key = tr.get("name") or f"run-{tr['id']}", (build["id"], "run", tr["id"])
                job_group: tuple = (job, tr["id"])
            else:
                key = (build["id"], job, attempt)
                job_group = (job,)
            started = _when(tr.get("startedDate") or tr.get("createdDate"), build_start)
            if key in executions:
                ex = executions[key]
                ex["run"].results.extend(results)
                ex["run"].started_at = min(ex["run"].started_at, started)
                continue
            executions[key] = {
                "build_start": build_start,
                "attempt": attempt,
                "group": (
                    (build.get("definition") or {}).get("id"),
                    build.get("sourceBranch"),
                    build.get("sourceVersion"),
                    job_group,
                ),
                "run": TestRun(
                    run_id=f"azdo-{build['id']}-{tr['id']}",
                    started_at=started,
                    commit_sha=build.get("sourceVersion"),
                    branch=build.get("sourceBranch"),
                    job=job,
                    source="azure-devops",
                    results=results,
                ),
            }
    # Attempts count upward within (definition, branch, SHA, job): retries of the stage or job
    # inside a build, then later builds of the same pipeline on the same commit. Other pipelines
    # or branches on the same SHA are not reruns, and neither is the reason a build was queued.
    groups: dict[tuple, list[dict]] = {}
    for ex in executions.values():
        groups.setdefault(ex["group"], []).append(ex)
    for group in groups.values():
        group.sort(key=lambda e: (e["build_start"], e["attempt"], e["run"].started_at))
        for n, ex in enumerate(group, start=1):
            ex["run"].attempt = n
    return sorted((e["run"] for e in executions.values()), key=lambda r: r.started_at)
