"""The ledger engine: books cost and value entries per test and issues verdicts.

Cost model (debits), per test over the analysis window
------------------------------------------------------
* **CI compute**      = Σ first-attempt duration × ci_minute_usd
* **Rerun compute**   = the minutes of every rerun (attempt > 1) × ci_minute_usd, charged to the
                        tests that failed on the previous attempt of the same SHA and split evenly
                        between them; a rerun with no known cause charges each test its own time
* **Triage time**     = flaky failures × triage_minutes × engineer_hourly / 60
* **Maintenance**     = lines changed in the test's file × maintenance_minutes_per_line × engineer_hourly / 60
                        (apportioned across tests sharing the file)

Value model (credits)
---------------------
* **Regression caught** = a genuine failure (failed on first attempt, and was
  NOT subsequently passed on a rerun of the same SHA) that was followed within
  ``thresholds.fix_window_days`` by a product-code commit matching the fix pattern,
  after which the test recovered (its next first-attempt execution in the same job
  passed). Each fix commit is worth ``regression_value_usd`` once, split evenly between the
  tests credited for it.
* **Risk coverage**     = optional flat value per stable test (default 0) for
  organisations that want to recognise a "safety net" value.

Flake detection
---------------
A flaky failure is: failed on attempt N and passed on attempt N+1 for the
same commit SHA in the same CI job. Nothing changed between the two runs, so this
is unambiguous. Different jobs of one SHA (a CI matrix) are separate executions,
never reruns of each other.
Flake rate = flaky commits / commits tested (first-attempt executions); reruns
are excluded from the denominator so they cannot dilute the signal they reveal.
(A future rule could also flag fail→pass across adjacent commits that touched
no related product code.)

Verdicts
--------
QUARANTINE  flake_rate ≥ quarantine threshold
RETIRE      enough executions, zero regressions caught, net < 0, cost ≥ retire_min_cost_usd
DEMOTE      regressions caught > 0 but UI layer and cost per catch ≥ ratio × service-layer median
FIX         regressions caught > 0 and (flake_rate ≥ fix threshold or avg duration ≥ slow threshold)
ASSET       roi ≥ asset threshold
HOLD        everything else, including insufficient data
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from statistics import median

from testledger.config import Config
from testledger.ingest.codeowners import CodeOwners
from testledger.models import (
    ChurnRecord,
    EntryKind,
    FixCommit,
    Layer,
    Ledger,
    LedgerEntry,
    Outcome,
    TestAccount,
    TestRun,
    Verdict,
)


def classify_layer(test_id: str, file: str | None, cfg: Config) -> Layer:
    hay = f"{test_id} {file or ''}".lower()
    for layer, needles in (
        (Layer.UI, cfg.layers.ui),
        (Layer.SERVICE, cfg.layers.service),
        (Layer.UNIT, cfg.layers.unit),
    ):
        if any(n.lower() in hay for n in needles):
            return layer
    return Layer.UNKNOWN


RunKey = tuple[str, str | None]
"""(commit SHA, job): runs sharing one are attempts of the same execution."""


def _attempts_by_key(runs: list[TestRun]) -> dict[RunKey, list[TestRun]]:
    """Runs with a SHA, grouped by (SHA, job) and ordered by attempt.

    Grouping by job keeps the entries of a CI matrix apart: a test that fails on
    Windows and passes on Linux for the same commit, both on attempt 1, ran twice in
    different environments. It was not rerun, so that is not a flake.
    """
    groups: dict[RunKey, list[TestRun]] = defaultdict(list)
    for r in runs:
        if r.commit_sha:
            groups[(r.commit_sha, r.job)].append(r)
    for group in groups.values():
        group.sort(key=lambda r: (r.attempt, r.started_at))
    return groups


def _detect_flakes(runs: list[TestRun]) -> dict[str, int]:
    """Count same-SHA, same-job fail→pass transitions per test."""
    flakes: dict[str, int] = defaultdict(int)
    for group in _attempts_by_key(runs).values():
        outcomes: dict[str, list[Outcome]] = defaultdict(list)
        for r in group:
            for res in r.results:
                outcomes[res.test_id].append(res.outcome)
        for test_id, seq in outcomes.items():
            for a, b in zip(seq, seq[1:], strict=False):
                if a.is_failure and b == Outcome.PASSED:
                    flakes[test_id] += 1
    return flakes


Timeline = dict[tuple[str, str | None], list[tuple[datetime, bool]]]
"""(test id, job) -> first-attempt executions in time order, as (started_at, failed genuinely)."""


def _first_attempt_timeline(runs: list[TestRun], flaky: set[tuple[RunKey, str]]) -> Timeline:
    """Each test's first-attempt passes and genuine failures, per CI job.

    A genuine failure is one that was not cleared by a rerun of the same SHA and job.
    Flaky failures and skips are left out: they say nothing about whether the test is red.
    """
    out: Timeline = defaultdict(list)
    for r in runs:
        if r.attempt != 1:
            continue
        key = (r.commit_sha or "", r.job)
        for res in r.results:
            if res.outcome == Outcome.PASSED:
                out[(res.test_id, r.job)].append((r.started_at.astimezone(UTC), False))
            elif res.outcome.is_failure and (key, res.test_id) not in flaky:
                out[(res.test_id, r.job)].append((r.started_at.astimezone(UTC), True))
    for executions in out.values():
        # At equal times a failure sorts first, so a tie never counts as a recovery.
        executions.sort(key=lambda e: (e[0], not e[1]))
    return out


def _genuine_failures(runs: list[TestRun], flaky: set[tuple[RunKey, str]]) -> dict[str, list[datetime]]:
    """Failures on first attempt that were not later cleared by a rerun of the same SHA and job."""
    out: dict[str, list[datetime]] = defaultdict(list)
    for r in runs:
        if r.attempt != 1:
            continue
        key = (r.commit_sha or "", r.job)
        for res in r.results:
            if res.outcome.is_failure and (key, res.test_id) not in flaky:
                out[res.test_id].append(r.started_at)
    return out


def _flaky_pairs(runs: list[TestRun]) -> set[tuple[RunKey, str]]:
    pairs: set[tuple[RunKey, str]] = set()
    for key, group in _attempts_by_key(runs).items():
        seen_fail: set[str] = set()
        for r in group:
            for res in r.results:
                if res.outcome.is_failure:
                    seen_fail.add(res.test_id)
                elif res.outcome == Outcome.PASSED and res.test_id in seen_fail:
                    pairs.add((key, res.test_id))
    return pairs


def _attribute_reruns(runs: list[TestRun]) -> dict[str, float]:
    """Rerun minutes per test, charged to the tests whose failure caused each rerun.

    A rerun of attempt N re-executes every test in it, but it exists because something
    failed on attempt N-1 of the same SHA and job. Its minutes are split evenly between
    those failing tests, so stable tests that only came along for the rerun pay nothing.
    When no cause is known (no SHA, or nothing failed on the earlier attempt), each
    test in the rerun is charged its own duration.
    """
    failed_on: dict[tuple[RunKey, int], set[str]] = defaultdict(set)
    for r in runs:
        if r.commit_sha:
            failed_on[((r.commit_sha, r.job), r.attempt)].update(
                res.test_id for res in r.results if res.outcome.is_failure
            )

    minutes: dict[str, float] = defaultdict(float)
    for r in runs:
        if r.attempt <= 1:
            continue
        executed = [res for res in r.results if res.outcome != Outcome.SKIPPED]
        culprits = failed_on.get(((r.commit_sha, r.job), r.attempt - 1)) if r.commit_sha else None
        if culprits:
            share = sum(res.duration_s for res in executed) / 60.0 / len(culprits)
            for test_id in culprits:
                minutes[test_id] += share
        else:
            for res in executed:
                minutes[res.test_id] += res.duration_s / 60.0
    return minutes


def _credit_regressions(
    timeline: Timeline, fixes: list[FixCommit], window: timedelta
) -> dict[str, list[str]]:
    """The fix commits (SHAs) each test is credited for.

    A genuine failure is matched to the earliest fix commit within ``window`` after it
    that this test has not already used and **after which the test recovered**: its next
    first-attempt execution in the same job passed. A test that stays red through a fix
    did not catch what that fix repaired, so the fix stays available to other tests, and
    a test that never passes again earns nothing. One fix credits a test at most once;
    several tests can be credited for the same fix, and the engine splits its value.
    """
    credited: dict[str, list[str]] = defaultdict(list)
    ordered = sorted(fixes, key=lambda f: f.timestamp.astimezone(UTC))
    used: dict[str, set[str]] = defaultdict(set)
    for (test_id, _job), executions in sorted(timeline.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        for t, failed in executions:
            if not failed:
                continue
            for fix in ordered:
                ft = fix.timestamp.astimezone(UTC)
                if fix.sha in used[test_id] or not t <= ft <= t + window:
                    continue
                after = next((was_failure for when, was_failure in executions if when > ft), None)
                if after is not False:  # still failing after the fix, or never ran again
                    continue
                credited[test_id].append(fix.sha)
                used[test_id].add(fix.sha)
                break
    return credited


def build_ledger(
    runs: list[TestRun],
    cfg: Config,
    *,
    churn: dict[str, ChurnRecord] | None = None,
    fixes: list[FixCommit] | None = None,
    ai_signals: dict[str, dict] | None = None,
    codeowners: CodeOwners | None = None,
    now: datetime | None = None,
) -> Ledger:
    churn = churn or {}
    fixes = fixes or []
    ai_signals = ai_signals or {}
    now = now or datetime.now(tz=UTC)
    window_start = now - timedelta(days=cfg.window_days)
    runs = [r for r in runs if r.started_at >= window_start]
    rates, th = cfg.rates, cfg.thresholds

    accounts: dict[str, TestAccount] = {}
    durations: dict[str, list[float]] = defaultdict(list)
    first_attempt_s: dict[str, float] = defaultdict(float)
    rerun_execs: dict[str, int] = defaultdict(int)
    file_members: dict[str, set[str]] = defaultdict(set)

    for r in runs:
        for res in r.results:
            acc = accounts.get(res.test_id)
            if acc is None:
                acc = TestAccount(
                    test_id=res.test_id,
                    name=res.name,
                    suite=res.suite,
                    file=res.file,
                    layer=classify_layer(res.test_id, res.file, cfg),
                )
                accounts[res.test_id] = acc
            if res.outcome == Outcome.SKIPPED:
                continue
            acc.executions += 1
            if res.outcome.is_failure:
                acc.failures += 1
            durations[res.test_id].append(res.duration_s)
            if r.attempt > 1:
                rerun_execs[res.test_id] += 1
            else:
                first_attempt_s[res.test_id] += res.duration_s
            if res.file:
                file_members[res.file].add(res.test_id)

    flakes = _detect_flakes(runs)
    rerun_minutes_by_test = _attribute_reruns(runs)
    flaky_pairs = _flaky_pairs(runs)
    timeline = _first_attempt_timeline(runs, flaky_pairs)
    credited = _credit_regressions(timeline, fixes, timedelta(days=cfg.thresholds.fix_window_days))
    # One fix commit is one defect kept out of production, worth regression_value_usd once
    # in total however many tests failed before it.
    tests_per_fix = Counter(sha for shas in credited.values() for sha in shas)

    for test_id, acc in accounts.items():
        d = durations.get(test_id, [])
        acc.avg_duration_s = round(sum(d) / len(d), 3) if d else 0.0
        acc.rerun_passes = flakes.get(test_id, 0)
        # Flake rate is per commit tested (first attempts), not per execution:
        # counting reruns in the denominator would dilute the very signal reruns reveal.
        first_attempts = acc.executions - rerun_execs.get(test_id, 0)
        acc.flake_rate = round(acc.rerun_passes / first_attempts, 3) if first_attempts > 0 else 0.0
        acc.credited_fixes = credited.get(test_id, [])
        acc.regressions_caught = len(acc.credited_fixes)

        # Reruns are booked once, as rerun compute charged to the tests that caused them.
        first_minutes = first_attempt_s.get(test_id, 0.0) / 60.0
        if first_minutes:
            acc.entries.append(
                LedgerEntry(
                    test_id=test_id,
                    kind=EntryKind.CI_COMPUTE,
                    amount_usd=round(first_minutes * rates.ci_minute_usd, 4),
                    quantity=round(first_minutes, 2),
                    unit="ci-minutes",
                )
            )
        rerun_minutes = rerun_minutes_by_test.get(test_id, 0.0)
        if rerun_minutes:
            acc.entries.append(
                LedgerEntry(
                    test_id=test_id,
                    kind=EntryKind.RERUN_COMPUTE,
                    amount_usd=round(rerun_minutes * rates.ci_minute_usd, 4),
                    quantity=round(rerun_minutes, 2),
                    unit="ci-minutes",
                )
            )
        if acc.rerun_passes:
            triage_hours = acc.rerun_passes * rates.triage_minutes_per_false_alarm / 60.0
            acc.entries.append(
                LedgerEntry(
                    test_id=test_id,
                    kind=EntryKind.TRIAGE_TIME,
                    amount_usd=round(triage_hours * rates.engineer_hourly_usd, 2),
                    quantity=acc.rerun_passes,
                    unit="false-alarms",
                )
            )
        if acc.file and acc.file in churn:
            rec = churn[acc.file]
            share = 1 / max(1, len(file_members.get(acc.file, {test_id})))
            acc.churn_commits = rec.commits
            acc.churn_lines = round(rec.lines_changed * share)
            maint_hours = acc.churn_lines * rates.maintenance_minutes_per_line / 60.0
            if maint_hours:
                acc.entries.append(
                    LedgerEntry(
                        test_id=test_id,
                        kind=EntryKind.MAINTENANCE,
                        amount_usd=round(maint_hours * rates.engineer_hourly_usd, 2),
                        quantity=acc.churn_lines,
                        unit="lines-changed",
                    )
                )
        if acc.credited_fixes:
            share = sum(1 / tests_per_fix[sha] for sha in acc.credited_fixes)
            acc.entries.append(
                LedgerEntry(
                    test_id=test_id,
                    kind=EntryKind.REGRESSION_CAUGHT,
                    amount_usd=round(share * rates.regression_value_usd, 2),
                    quantity=round(share, 4),
                    unit="regressions",
                    note="; ".join(
                        f"fix {sha[:10]} shared by {tests_per_fix[sha]} tests"
                        if tests_per_fix[sha] > 1
                        else f"fix {sha[:10]}"
                        for sha in acc.credited_fixes
                    ),
                )
            )
        if rates.risk_coverage_value_usd and acc.flake_rate < th.fix_flake_rate:
            acc.entries.append(
                LedgerEntry(
                    test_id=test_id,
                    kind=EntryKind.RISK_COVERAGE,
                    amount_usd=rates.risk_coverage_value_usd,
                    quantity=1,
                    unit="window",
                )
            )
        if codeowners is not None and acc.file:
            acc.owners = codeowners.owners_for(acc.file)
        sig = ai_signals.get(test_id) or (ai_signals.get(acc.file) if acc.file else None)
        if sig:
            acc.ai_generated = bool(sig.get("ai_generated", False))
            acc.mutation_score = sig.get("mutation_score")
            acc.assertion_density = sig.get("assertion_density")

    _assign_verdicts(accounts, cfg)

    notes = [
        f"Window: {cfg.window_days} days, {len(runs)} runs analysed.",
        f"Rates: engineer ${rates.engineer_hourly_usd}/h, CI ${rates.ci_minute_usd}/min, regression value ${rates.regression_value_usd}.",
        f"Fix commits detected: {len(fixes)}; test files with churn: {len(churn)}.",
    ]
    return Ledger(
        generated_at=now,
        window_start=window_start,
        window_end=now,
        runs_analysed=len(runs),
        accounts=accounts,
        notes=notes,
    )


def _assign_verdicts(accounts: dict[str, TestAccount], cfg: Config) -> None:
    th = cfg.thresholds
    service_cost_per_catch = [
        a.total_cost / a.regressions_caught
        for a in accounts.values()
        if a.layer in (Layer.SERVICE, Layer.UNIT) and a.regressions_caught > 0
    ]
    svc_median = median(service_cost_per_catch) if service_cost_per_catch else None

    for a in accounts.values():
        if a.executions < th.min_executions_for_verdict:
            a.verdict = Verdict.HOLD
            continue
        if a.flake_rate >= th.quarantine_flake_rate:
            a.verdict = Verdict.QUARANTINE
            continue
        if a.regressions_caught == 0:
            a.verdict = (
                Verdict.RETIRE if (a.net < 0 and a.total_cost >= th.retire_min_cost_usd) else Verdict.HOLD
            )
            continue
        if (
            a.layer == Layer.UI
            and svc_median
            and (a.total_cost / a.regressions_caught) >= th.demote_layer_cost_ratio * svc_median
        ):
            a.verdict = Verdict.DEMOTE
            continue
        if a.flake_rate >= th.fix_flake_rate or a.avg_duration_s >= th.slow_test_seconds:
            a.verdict = Verdict.FIX
            continue
        roi = a.roi
        # A test that caught a regression at (near-)zero cost is the best asset there is.
        if a.total_value > 0 and (roi is None or roi >= th.asset_roi):
            a.verdict = Verdict.ASSET
        else:
            a.verdict = Verdict.HOLD
