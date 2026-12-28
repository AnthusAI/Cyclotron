import pytest

from .retraining import may_start
from .retraining_limits import (
    EstimatedCostOverTheCap,
    estimate_decision_cost,
    hours_since_the_last_task,
    maximum_dollars_from,
    minimum_hours_between_from,
    minimum_new_disagreements_from,
    refuse_when_over_the_cap,
    run_seconds_from,
)


def test_the_settings_default_to_changing_nothing_and_read_the_environment_when_set():
    assert minimum_new_disagreements_from({}) == 1 and minimum_hours_between_from({}) == 0 and maximum_dollars_from({}) is None
    assert run_seconds_from({}, 14400) == 14400
    environment = {
        "CYCLOTRON_RETRAIN_MINIMUM_NEW_DISAGREEMENTS": "10",
        "CYCLOTRON_RETRAIN_MINIMUM_HOURS_BETWEEN": "24",
        "CYCLOTRON_RETRAIN_MAXIMUM_DOLLARS": "10",
        "CYCLOTRON_RETRAIN_RUN_SECONDS": "5400",
    }
    assert minimum_new_disagreements_from(environment) == 10 and minimum_hours_between_from(environment) == 24.0
    assert maximum_dollars_from(environment) == 10.0 and run_seconds_from(environment, 14400) == 5400


def test_the_estimate_counts_a_due_output_five_times_over_and_a_sibling_twice_and_honours_the_vote_ceiling():
    votes = {"due": range(1000), "sibling": range(100)}
    assert estimate_decision_cost({"due"}, votes)["requests"] == 5000 + 200
    assert estimate_decision_cost({"due"}, votes, 400)["requests"] == 2000 + 200
    assert estimate_decision_cost({"due"}, {"due": range(1000)})["dollars"] == pytest.approx(5000 * 16384 * 0.042 / 1e6, abs=0.01)


def test_a_task_over_the_cost_cap_refuses_before_any_paid_call_and_one_without_a_cap_never_does():
    estimate = {"requests": 10000, "dollars": 6.88}
    refuse_when_over_the_cap(estimate, None)
    refuse_when_over_the_cap(estimate, 10.0)
    with pytest.raises(EstimatedCostOverTheCap, match="over the \\$5.0 cap"):
        refuse_when_over_the_cap(estimate, 5.0)


def test_a_new_task_waits_the_minimum_hours_after_the_last_one_ended(monkeypatch):
    state = {"pending": None, "started": None, "failures": 0, "history": [{"at": "2026-12-24T00:00:00+00:00"}]}
    ended = 1798070400.0
    assert hours_since_the_last_task(state, ended + 3600) == pytest.approx(1.0)
    assert hours_since_the_last_task({"history": []}, ended) is None
    monkeypatch.setenv("CYCLOTRON_RETRAIN_MINIMUM_HOURS_BETWEEN", "24")
    assert not may_start(state, ended + 23 * 3600)
    assert may_start(state, ended + 24 * 3600)
    monkeypatch.delenv("CYCLOTRON_RETRAIN_MINIMUM_HOURS_BETWEEN")
    assert may_start(state, ended + 60)


def test_optimizer_trials_are_on_unless_the_environment_turns_them_off():
    from .retraining_limits import optimizer_trials_from

    assert optimizer_trials_from({}) is True
    assert optimizer_trials_from({"CYCLOTRON_RETRAIN_OPTIMIZER_TRIALS": "1"}) is True
    for off in ("0", "false", "No", "off"):
        assert optimizer_trials_from({"CYCLOTRON_RETRAIN_OPTIMIZER_TRIALS": off}) is False


def test_without_optimizer_trials_a_due_output_counts_three_requests_a_vote_instead_of_five():
    votes = {"a": list(range(100)), "b": list(range(40))}
    assert estimate_decision_cost({"a"}, votes)["requests"] == 100 * 5 + 40 * 2
    assert estimate_decision_cost({"a"}, votes, optimizer_trials=False)["requests"] == 100 * 3 + 40 * 2
