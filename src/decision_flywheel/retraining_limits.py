"""What a retrain may cost and how often it may start, each a setting with a default that changes nothing."""

from datetime import datetime
from math import ceil

from .request_composition import DECISION_REQUEST_BYTES
from .retraining_spend import BYTES_PER_TOKEN, TYPESAFE_DECISIONS, price

REQUESTS_PER_VOTE_FOR_A_DUE_OUTPUT_AT_LEAST = 1.25
REQUESTS_PER_VOTE_FOR_THE_FINAL_REFIT = 1.0
REQUESTS_PER_VOTE_FOR_OPTIMIZER_TRIALS = 2.5
REQUESTS_PER_VOTE_FOR_RECHECKING_ONE_OUTPUT_AGAINST_THE_NEXT = 2.0
REQUESTS_PER_VOTE_FOR_A_SIBLING = 2
REQUESTS_PER_UNVOTED_ITEM = 2
REQUESTS_PER_HELD_OUT_ITEM = 2


class EstimatedCostOverTheCap(RuntimeError):
    def __init__(self, message, estimate=None):
        super().__init__(message)
        self.failure_details = {"estimate": estimate}


def estimate_decision_cost(
    due,
    votes_per_output,
    maximum_votes_per_output=None,
    unvoted_items=0,
    optimizer_trials=True,
    together=False,
    final_refit=True,
    held_out_items=None,
):
    """The most the decision requests of one retrain can cost, from vote counts and the largest request size.

    The per-vote counts were measured by running the real learning path with a scripted model. A due output's votes
    are answered 1.25 times over (scoring the live version, choosing elements, scoring the candidate), one more time
    for the final refit, and 2.5 more when the optimizer scores trials. Taught in turn, every due output but one is
    answered 2 more times when it is checked again beside the later versions. A sibling's votes are answered twice.
    A frozen held-out item is decided twice, by the live version and by the candidate.
    An unvoted item is decided twice, the live version and the new one, in one request for every output.
    Every request is taken at its largest, so this is a ceiling."""
    due_requests_per_vote = REQUESTS_PER_VOTE_FOR_A_DUE_OUTPUT_AT_LEAST
    due_requests_per_vote += REQUESTS_PER_VOTE_FOR_THE_FINAL_REFIT if final_refit else 0
    due_requests_per_vote += REQUESTS_PER_VOTE_FOR_OPTIMIZER_TRIALS if optimizer_trials else 0
    used_by_due_output = {}
    requests = 0.0
    for output, votes in votes_per_output.items():
        used = len(votes) if maximum_votes_per_output is None else min(len(votes), maximum_votes_per_output)
        if output in due:
            used_by_due_output[output] = used
            requests += used * due_requests_per_vote
        else:
            requests += used * REQUESTS_PER_VOTE_FOR_A_SIBLING
    if not together and len(used_by_due_output) > 1:
        rechecked = sum(used_by_due_output.values()) - min(used_by_due_output.values())
        requests += rechecked * REQUESTS_PER_VOTE_FOR_RECHECKING_ONE_OUTPUT_AGAINST_THE_NEXT
    requests += unvoted_items * REQUESTS_PER_UNVOTED_ITEM
    requests += sum((held_out_items or {}).values()) * REQUESTS_PER_HELD_OUT_ITEM
    requests = ceil(requests)
    tokens_per_request = DECISION_REQUEST_BYTES // BYTES_PER_TOKEN
    return {
        "requests": requests,
        "dollars": round(price(TYPESAFE_DECISIONS, requests * tokens_per_request), 2),
    }


def refuse_when_over_the_cap(estimate, maximum_dollars):
    if maximum_dollars is not None and estimate["dollars"] > maximum_dollars:
        raise EstimatedCostOverTheCap(
            f"estimated ${estimate['dollars']} for {estimate['requests']} requests, over the ${maximum_dollars} cap",
            estimate,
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
    """``CYCLOTRON_RETRAIN_MAXIMUM_DOLLARS``: the most a task may spend on all providers together, by estimate; None for no cap."""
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


def final_refit_from(environment):
    """``CYCLOTRON_RETRAIN_FINAL_REFIT``: on unless set to 0, false, no or off, which adopts exactly the version that was scored."""
    return environment.get("CYCLOTRON_RETRAIN_FINAL_REFIT", "").strip().lower() not in ("0", "false", "no", "off")


def together_from(environment):
    """``CYCLOTRON_RETRAIN_TOGETHER``: when true, every due output is taught in one pass and adopted together or not at all."""
    return environment.get("CYCLOTRON_RETRAIN_TOGETHER", "").strip().lower() in ("1", "true", "yes", "on")
