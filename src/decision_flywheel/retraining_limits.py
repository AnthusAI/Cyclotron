"""What a retrain may cost and how often it may start, each a setting with a default that changes nothing."""

from datetime import datetime

from .request_composition import DECISION_REQUEST_BYTES

DECISION_INPUT_DOLLARS_PER_MILLION_TOKENS = 0.042
BYTES_PER_TOKEN = 4
REQUESTS_PER_VOTE_FOR_A_DUE_OUTPUT = 5
REQUESTS_PER_VOTE_FOR_A_DUE_OUTPUT_WITHOUT_TRIALS = 3
REQUESTS_PER_VOTE_FOR_A_SIBLING = 2


class EstimatedCostOverTheCap(RuntimeError):
    pass


def estimate_decision_cost(due, votes_per_output, maximum_votes_per_output=None, unvoted_items=0, optimizer_trials=True):
    """The most the decision requests of one retrain can cost, from vote counts and the largest request size.

    A due output's votes are answered about five times over (scoring the live version, the optimizer's trials, the
    fits, scoring the candidate; three when the optimizer scores no trial), a sibling's twice. Each unvoted item is decided twice for every output (the live version
    and the new one). Every request is taken at its largest, so this is a ceiling."""
    requests = 0
    for output, votes in votes_per_output.items():
        used = len(votes) if maximum_votes_per_output is None else min(len(votes), maximum_votes_per_output)
        due_requests = (
            REQUESTS_PER_VOTE_FOR_A_DUE_OUTPUT if optimizer_trials else REQUESTS_PER_VOTE_FOR_A_DUE_OUTPUT_WITHOUT_TRIALS
        )
        requests += used * (due_requests if output in due else REQUESTS_PER_VOTE_FOR_A_SIBLING)
    requests += unvoted_items * len(votes_per_output) * 2
    tokens_per_request = DECISION_REQUEST_BYTES // BYTES_PER_TOKEN
    return {
        "requests": requests,
        "dollars": round(requests * tokens_per_request * DECISION_INPUT_DOLLARS_PER_MILLION_TOKENS / 1_000_000, 2),
    }


def refuse_when_over_the_cap(estimate, maximum_dollars):
    if maximum_dollars is not None and estimate["dollars"] > maximum_dollars:
        raise EstimatedCostOverTheCap(
            f"estimated ${estimate['dollars']} for {estimate['requests']} requests, over the ${maximum_dollars} cap"
        )


def _number(environment, name, kind, default):
    text = environment.get(name, "").strip()
    return kind(text) if text else default


def minimum_new_disagreements_from(environment):
    """``CYCLOTRON_RETRAIN_MINIMUM_NEW_DISAGREEMENTS``: the new votes against a live decision an output needs, 1 by default."""
    return max(1, _number(environment, "CYCLOTRON_RETRAIN_MINIMUM_NEW_DISAGREEMENTS", int, 1))


def minimum_hours_between_from(environment):
    """``CYCLOTRON_RETRAIN_MINIMUM_HOURS_BETWEEN``: the least time from one task's end to the next one's start, 0 by default."""
    return _number(environment, "CYCLOTRON_RETRAIN_MINIMUM_HOURS_BETWEEN", float, 0.0)


def run_seconds_from(environment, default):
    """``CYCLOTRON_RETRAIN_RUN_SECONDS``: how long a task may run before it records a failure and exits."""
    return _number(environment, "CYCLOTRON_RETRAIN_RUN_SECONDS", int, default)


def maximum_dollars_from(environment):
    """``CYCLOTRON_RETRAIN_MAXIMUM_DOLLARS``: the estimated decision cost above which a task refuses to start; None for no cap."""
    return _number(environment, "CYCLOTRON_RETRAIN_MAXIMUM_DOLLARS", float, None)


def report_only_from(environment):
    """``CYCLOTRON_RETRAIN_REPORT_ONLY``: when true, a task learns, saves the full result and the candidate, and adopts nothing."""
    return environment.get("CYCLOTRON_RETRAIN_REPORT_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def hours_since_the_last_task(state, now):
    """Hours from the end of the newest finished task in the history to ``now`` (epoch seconds), or None before any."""
    stamps = [datetime.fromisoformat(row["at"]).timestamp() for row in state.get("history", []) if row.get("at")]
    return (now - max(stamps)) / 3600 if stamps else None


def optimizer_trials_from(environment):
    """``CYCLOTRON_RETRAIN_OPTIMIZER_TRIALS``: on unless set to 0, false, no or off, which proposes without scoring trials."""
    return environment.get("CYCLOTRON_RETRAIN_OPTIMIZER_TRIALS", "").strip().lower() not in ("0", "false", "no", "off")
