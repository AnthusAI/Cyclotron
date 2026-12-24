"""Put the versions of the current iteration's outputs back as they were, with no learning and no paid call.

The task reads the iteration the run decides with, builds the record that makes the versions it replaced live again,
stores it, and queues it like any adoption: in its place among the run's decisions, started by the scheduled sweep.
"""

import json
import os
from uuid import uuid4

from .iteration_transfer import reverting_record


class NothingAdopted(RuntimeError):
    pass


class AdoptionStillWaiting(RuntimeError):
    pass


def revert_current_iteration(runtime, target, *, principal, only_outputs=None):
    """Queue the reverting adoption of the iteration this run decides with. Returns what was queued."""
    from .hosted_publications import read_iteration
    from .retraining import RetrainingState, store_iteration, submit_adoption

    state = RetrainingState(runtime, target.account_id, target.run_id)
    value = state.read().value
    if value["pending"] is not None:
        raise AdoptionStillWaiting("an adoption is queued and has not settled; settle it first")
    if not value["current"]:
        raise NothingAdopted("this run has adopted no iteration, so there is nothing to put back")
    adopted = read_iteration(runtime, target.account_id, value["current"])
    record = reverting_record(adopted, identity=str(uuid4()), outputs=only_outputs)
    reference = store_iteration(runtime, target, record)
    outputs = sorted(record["versions"])
    summary = {"id": record["id"], "due": [], "revertedIteration": adopted["id"], "outputs": outputs, "adoption": "revert"}
    state.change(
        lambda held: held.update(
            started=None, failures=0, pending={"jobId": None, "iteration": reference, "learned": {}, "summary": summary}
        )
    )
    job = submit_adoption(runtime, target, reference, principal=principal)
    state.change(lambda held: held["pending"].update(jobId=job["id"]))
    print(json.dumps({"event": "retraining_revert_queued", "run": target.run_id, **summary, "job": job["id"]}), flush=True)
    return summary


def reverting_outputs_from(environment):
    """``CYCLOTRON_RETRAIN_REVERT_OUTPUTS``: a comma list of outputs to put back; every output the iteration changed when empty."""
    names = [name.strip() for name in environment.get("CYCLOTRON_RETRAIN_REVERT_OUTPUTS", "").split(",") if name.strip()]
    return names or None


def revert_requested(environment=None):
    """``CYCLOTRON_RETRAIN_ACTION=revert``: the task reverts instead of learning."""
    return (os.environ if environment is None else environment).get("CYCLOTRON_RETRAIN_ACTION", "").strip() == "revert"


def main_revert(host, target, environment=None):
    environment = os.environ if environment is None else environment
    return revert_current_iteration(
        host, target, principal=environment["CYCLOTRON_RETRAIN_ROLE_ARN"], only_outputs=reverting_outputs_from(environment)
    )
