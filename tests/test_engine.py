from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import NOW, make_run
from pydantic import ValidationError

from testledger.config import Config
from testledger.ledger import build_ledger
from testledger.models import ChurnRecord, EntryKind, FixCommit, Layer, Outcome, Verdict

P, F = Outcome.PASSED, Outcome.FAILED
UNIT = "com.acme.unit.CalcTest.adds"
UI = "com.acme.ui.CheckoutSeleniumTest.full_flow"


def test_same_sha_rerun_is_flake_and_books_triage(cfg):
    runs = [
        make_run("r1", "sha1", 1, 10, {UI: F, UNIT: P}, duration=60),
        make_run("r1b", "sha1", 2, 10, {UI: P, UNIT: P}, duration=60),
    ] + [make_run(f"r{i}", f"sha{i}", 1, i, {UI: P, UNIT: P}, duration=60) for i in range(2, 8)]
    ledger = build_ledger(runs, cfg, now=NOW)
    ui = ledger.accounts[UI]
    assert ui.rerun_passes == 1
    assert ui.flake_rate > 0
    kinds = {e.kind for e in ui.entries}
    assert (
        EntryKind.TRIAGE_TIME in kinds and EntryKind.RERUN_COMPUTE in kinds and EntryKind.CI_COMPUTE in kinds
    )
    assert ledger.accounts[UNIT].rerun_passes == 0


def _cost(acc, kind):
    return sum(e.amount_usd for e in acc.entries if e.kind == kind)


def test_rerun_minutes_are_booked_once(cfg):
    # 4 tests x 60 s on attempt 1, rerun of the whole job on attempt 2: 8 CI minutes in all.
    tests = {UI: F, UNIT: P, "t.a": P, "t.b": P}
    runs = [
        make_run("r1", "sha1", 1, 5, tests, duration=60),
        make_run("r1b", "sha1", 2, 5, dict.fromkeys(tests, P), duration=60),
    ]
    ledger = build_ledger(runs, cfg, now=NOW)
    compute = sum(
        _cost(a, EntryKind.CI_COMPUTE) + _cost(a, EntryKind.RERUN_COMPUTE) for a in ledger.accounts.values()
    )
    assert compute == pytest.approx(8 * cfg.rates.ci_minute_usd)


def test_rerun_is_charged_to_the_test_that_caused_it(cfg):
    tests = {UI: F, UNIT: P, "t.a": P, "t.b": P}
    runs = [
        make_run("r1", "sha1", 1, 5, tests, duration=60),
        make_run("r1b", "sha1", 2, 5, dict.fromkeys(tests, P), duration=60),
    ]
    ledger = build_ledger(runs, cfg, now=NOW)
    # The flaky test pays for the whole 4-minute rerun; the stable ones only came along.
    assert _cost(ledger.accounts[UI], EntryKind.RERUN_COMPUTE) == pytest.approx(4 * cfg.rates.ci_minute_usd)
    for stable in (UNIT, "t.a", "t.b"):
        assert _cost(ledger.accounts[stable], EntryKind.RERUN_COMPUTE) == 0
        assert _cost(ledger.accounts[stable], EntryKind.CI_COMPUTE) == pytest.approx(cfg.rates.ci_minute_usd)


def test_rerun_cost_is_split_between_tests_that_failed(cfg):
    tests = {UI: F, UNIT: F, "t.a": P, "t.b": P}
    runs = [
        make_run("r1", "sha1", 1, 5, tests, duration=60),
        make_run("r1b", "sha1", 2, 5, dict.fromkeys(tests, P), duration=60),
    ]
    ledger = build_ledger(runs, cfg, now=NOW)
    for culprit in (UI, UNIT):
        assert _cost(ledger.accounts[culprit], EntryKind.RERUN_COMPUTE) == pytest.approx(
            2 * cfg.rates.ci_minute_usd
        )


def test_rerun_with_no_failure_before_it_charges_each_test_its_own_time(cfg):
    # A manual rerun: nothing failed on attempt 1, so no test caused it.
    runs = [
        make_run("r1", "sha1", 1, 5, {UI: P, UNIT: P}, duration=60),
        make_run("r1b", "sha1", 2, 5, {UI: P, UNIT: P}, duration=60),
    ]
    ledger = build_ledger(runs, cfg, now=NOW)
    for test_id in (UI, UNIT):
        assert _cost(ledger.accounts[test_id], EntryKind.RERUN_COMPUTE) == pytest.approx(
            cfg.rates.ci_minute_usd
        )


def _matrix_history(failing_job_on_sha2: str) -> list:
    """Six commits, each tested on a windows and a linux job; one commit fails on one job."""
    runs = []
    for i in range(1, 7):
        for job in ("windows", "linux"):
            outcome = F if (i == 2 and job == failing_job_on_sha2) else P
            runs.append(make_run(f"{job}{i}", f"sha{i}", 1, 10 - i, {UNIT: outcome}, job=job))
    return runs


@pytest.mark.parametrize("failing_job", ["windows", "linux"])
def test_matrix_jobs_of_one_sha_are_not_reruns(cfg, failing_job):
    # A genuine failure on one OS for sha2 must not be cleared by the other OS passing.
    fixes = [FixCommit(sha="f1", timestamp=NOW - timedelta(days=7), message="fix: path handling")]
    ledger = build_ledger(_matrix_history(failing_job), cfg, fixes=fixes, now=NOW)
    acc = ledger.accounts[UNIT]
    assert acc.rerun_passes == 0 and acc.flake_rate == 0
    assert acc.regressions_caught == 1
    assert _cost(acc, EntryKind.RERUN_COMPUTE) == 0


def test_rerun_within_one_matrix_job_is_still_a_flake(cfg):
    runs = _matrix_history("windows") + [make_run("windows2b", "sha2", 2, 8, {UNIT: P}, job="windows")]
    ledger = build_ledger(runs, cfg, now=NOW)
    acc = ledger.accounts[UNIT]
    assert acc.rerun_passes == 1
    assert acc.flake_rate == pytest.approx(1 / 12, abs=1e-3)  # 1 flaky job run of 12 tested
    assert acc.regressions_caught == 0


def test_rerun_of_one_matrix_job_is_charged_to_failures_in_that_job(cfg):
    # windows fails UI and reruns; linux fails UNIT and is not rerun. Only UI caused the rerun.
    runs = [
        make_run("w1", "sha1", 1, 5, {UI: F, UNIT: P}, duration=60, job="windows"),
        make_run("l1", "sha1", 1, 5, {UI: P, UNIT: F}, duration=60, job="linux"),
        make_run("w1b", "sha1", 2, 5, {UI: P, UNIT: P}, duration=60, job="windows"),
    ]
    ledger = build_ledger(runs, cfg, now=NOW)
    assert _cost(ledger.accounts[UI], EntryKind.RERUN_COMPUTE) == pytest.approx(2 * cfg.rates.ci_minute_usd)
    assert _cost(ledger.accounts[UNIT], EntryKind.RERUN_COMPUTE) == 0


def test_genuine_failure_followed_by_fix_commit_is_credited(cfg):
    runs = [make_run("r1", "sha1", 1, 20, {UNIT: F})] + [
        make_run(f"r{i}", f"sha{i}", 1, i, {UNIT: P}) for i in range(2, 8)
    ]
    fixes = [FixCommit(sha="f1", timestamp=NOW - timedelta(days=19), message="fix: rounding bug")]
    ledger = build_ledger(runs, cfg, fixes=fixes, now=NOW)
    acc = ledger.accounts[UNIT]
    assert acc.regressions_caught == 1
    assert acc.total_value == cfg.rates.regression_value_usd
    assert acc.verdict == Verdict.ASSET


def test_fix_commit_outside_window_is_not_credited(cfg):
    runs = [make_run("r1", "sha1", 1, 20, {UNIT: F})] + [
        make_run(f"r{i}", f"sha{i}", 1, i, {UNIT: P}) for i in range(2, 8)
    ]
    fixes = [FixCommit(sha="f1", timestamp=NOW - timedelta(days=10), message="fix: unrelated")]
    ledger = build_ledger(runs, cfg, fixes=fixes, now=NOW)
    assert ledger.accounts[UNIT].regressions_caught == 0


def _fix_five_days_after_failure():
    runs = [make_run("r1", "sha1", 1, 20, {UNIT: F})] + [
        make_run(f"r{i}", f"sha{i}", 1, i, {UNIT: P}) for i in range(2, 8)
    ]
    return runs, [FixCommit(sha="f1", timestamp=NOW - timedelta(days=15), message="fix: calc")]


def test_fix_window_is_configurable():
    runs, fixes = _fix_five_days_after_failure()
    default = build_ledger(runs, Config(window_days=90), fixes=fixes, now=NOW)
    assert default.accounts[UNIT].regressions_caught == 0
    week = Config.model_validate({"window_days": 90, "thresholds": {"fix_window_days": 7}})
    ledger = build_ledger(runs, week, fixes=fixes, now=NOW)
    assert ledger.accounts[UNIT].regressions_caught == 1


@pytest.mark.parametrize("days", [0, -1])
def test_fix_window_must_be_positive(days):
    with pytest.raises(ValidationError, match="fix_window_days"):
        Config.model_validate({"thresholds": {"fix_window_days": days}})


def test_flaky_failure_is_not_credited_even_with_nearby_fix(cfg):
    runs = [
        make_run("r1", "sha1", 1, 20, {UNIT: F}),
        make_run("r1b", "sha1", 2, 20, {UNIT: P}),
    ] + [make_run(f"r{i}", f"sha{i}", 1, i, {UNIT: P}) for i in range(2, 8)]
    fixes = [FixCommit(sha="f1", timestamp=NOW - timedelta(days=19), message="fix: something")]
    ledger = build_ledger(runs, cfg, fixes=fixes, now=NOW)
    assert ledger.accounts[UNIT].regressions_caught == 0


def test_quarantine_verdict_for_high_flake(cfg):
    runs = []
    for i in range(1, 11):
        runs.append(make_run(f"r{i}", f"sha{i}", 1, i, {UI: F if i % 2 else P}, duration=30))
        if i % 2:
            runs.append(make_run(f"r{i}b", f"sha{i}", 2, i, {UI: P}, duration=30))
    ledger = build_ledger(runs, cfg, now=NOW)
    assert ledger.accounts[UI].verdict == Verdict.QUARANTINE


def test_retire_requires_min_cost_and_hold_otherwise():
    cfg = Config(window_days=90)
    cheap = [make_run(f"r{i}", f"sha{i}", 1, i, {UNIT: P}, duration=0.1) for i in range(1, 8)]
    ledger = build_ledger(cheap, cfg, now=NOW)
    assert ledger.accounts[UNIT].verdict == Verdict.HOLD
    churn = {
        "src/test/java/com/acme/ui/CheckoutSeleniumTest.java": ChurnRecord(
            file="src/test/java/com/acme/ui/CheckoutSeleniumTest.java", commits=6, lines_changed=400
        )
    }
    expensive = [
        make_run(
            f"r{i}",
            f"sha{i}",
            1,
            i,
            {UI: P},
            duration=120,
            file="src/test/java/com/acme/ui/CheckoutSeleniumTest.java",
        )
        for i in range(1, 8)
    ]
    ledger = build_ledger(expensive, cfg, churn=churn, now=NOW)
    acc = ledger.accounts[UI]
    assert acc.layer == Layer.UI
    assert acc.churn_lines == 400 and any(e.kind == EntryKind.MAINTENANCE for e in acc.entries)
    assert acc.verdict == Verdict.RETIRE


def test_demote_ui_test_that_is_far_costlier_per_catch_than_service_layer(cfg):
    svc = "com.acme.api.OrderServiceIT.creates_order"
    runs = [make_run("r1", "sha1", 1, 20, {svc: F, UI: F}, duration=1.0)]
    runs[0].results[1].duration_s = 300.0
    for i in range(2, 9):
        r = make_run(f"r{i}", f"sha{i}", 1, i, {svc: P, UI: P}, duration=1.0)
        r.results[1].duration_s = 300.0
        runs.append(r)
    fixes = [FixCommit(sha="f1", timestamp=NOW - timedelta(days=19), message="fix: order bug")]
    ledger = build_ledger(runs, cfg, fixes=fixes, now=NOW)
    assert ledger.accounts[svc].verdict == Verdict.ASSET
    assert ledger.accounts[UI].verdict == Verdict.DEMOTE


def test_insufficient_executions_is_hold(cfg):
    runs = [make_run("r1", "sha1", 1, 1, {UI: F}, duration=100)]
    ledger = build_ledger(runs, cfg, now=NOW)
    assert ledger.accounts[UI].verdict == Verdict.HOLD


def test_ai_signals_attach_to_account(cfg):
    f = "src/test/java/com/acme/ai/RecTest.java"
    runs = [
        make_run(f"r{i}", f"sha{i}", 1, i, {"com.acme.ai.RecTest.returns": P}, file=f) for i in range(1, 8)
    ]
    ledger = build_ledger(
        runs,
        cfg,
        ai_signals={f: {"ai_generated": True, "assertion_density": 0.0, "mutation_score": 0.2}},
        now=NOW,
    )
    acc = ledger.accounts["com.acme.ai.RecTest.returns"]
    assert acc.ai_generated and acc.mutation_score == 0.2 and acc.assertion_density == 0.0


def test_runs_outside_window_are_ignored(cfg):
    runs = [make_run("old", "shaold", 1, 200, {UNIT: F})] + [
        make_run(f"r{i}", f"sha{i}", 1, i, {UNIT: P}) for i in range(1, 6)
    ]
    ledger = build_ledger(runs, cfg, now=NOW)
    assert ledger.runs_analysed == 5 and ledger.accounts[UNIT].failures == 0


def test_flake_rate_is_per_commit_not_per_execution(cfg):
    # 10 commits; 4 of them fail then pass on a same-SHA rerun.
    # Executions = 14, but the honest flake rate is 4/10 commits = 0.40 (quarantine-grade).
    runs = []
    for i in range(1, 11):
        flaky = i <= 4
        runs.append(make_run(f"r{i}", f"sha{i}", 1, i, {UI: F if flaky else P}, duration=30))
        if flaky:
            runs.append(make_run(f"r{i}b", f"sha{i}", 2, i, {UI: P}, duration=30))
    acc = build_ledger(runs, cfg, now=NOW).accounts[UI]
    assert acc.executions == 14
    assert acc.flake_rate == 0.4
    assert acc.verdict == Verdict.QUARANTINE
