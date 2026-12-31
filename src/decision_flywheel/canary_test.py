import asyncio
import json

import pytest

from . import account_sessions_test
from .canary import canary_target, submit_canary_decision
from .hosted_publications import PublicationBinding, PublicationTarget
from .hosted_publications_test import setup
from .machine_access import MachineActor

ROLE = "arn:aws:iam::222222222222:role/synthetic-invoker"
identity = account_sessions_test.identity


class RecordedDoorbell:
    def __init__(self):
        self.rung = []

    def notify(self, job, actor, status):
        self.rung.append(job["id"])


def canary_fixture(identity, monkeypatch):
    bff, worker, model, store, config, account, *_, sent, targets, _app = setup(identity, monkeypatch)
    store.save_classifier(
        "canary",
        "canary",
        {"question": "Synthetic canary?", "classes": [{"label": "include", "role": "positive"}, {"label": "exclude"}]},
    )
    store.save_cyclotron_definition("canary-router", "Canary router", [{"id": "canary", "revision": 1}], {})
    run = bff.workspace(account).service.create_run(
        "Canary", {"cyclotron_id": "canary-router", "item_list_id": "sources", "max_requests": 2}
    )
    binding = PublicationBinding("canary", ("canary",), "binding-one")
    targets.append(PublicationTarget(account, run["id"], (binding,), standing=True))
    bff.machine_principals = worker.machine_principals = (ROLE,)
    worker.decision_events = RecordedDoorbell()
    return worker, model, store, sent, targets, run["id"]


def receipt_metrics(output):
    return [json.loads(line) for line in output.splitlines() if '"CanaryReceipts"' in line]


def test_a_canary_decision_completes_through_the_worker_and_writes_one_receipt_metric(identity, monkeypatch, capsys):
    worker, model, store, sent, _targets, run_id = canary_fixture(identity, monkeypatch)

    async def go():
        job = await submit_canary_decision(worker, "canary", now=9000)
        while sent:
            await worker.worker().process(sent.pop(0))
        return job

    job = asyncio.run(go())
    finished, actor = store.command_envelope(job["id"])
    assert finished["status"] == "completed", finished
    assert isinstance(actor, MachineActor) and actor.run_id == run_id
    assert len(model.calls) == 1
    assert [metric["CanaryReceipts"] for metric in receipt_metrics(capsys.readouterr().out)] == [1]
    assert worker.decision_events.rung == []


def test_the_same_quarter_hour_is_one_canary_job_and_the_next_one_is_another(identity, monkeypatch):
    worker, *_ = canary_fixture(identity, monkeypatch)

    async def go():
        return [await submit_canary_decision(worker, "canary", now=moment) for moment in (9000, 9899, 9900)]

    first, repeated, later = asyncio.run(go())
    assert first["id"] == repeated["id"] != later["id"]


def test_the_canary_refuses_to_share_a_run_with_any_other_binding(identity, monkeypatch):
    *_, targets, _run_id = canary_fixture(identity, monkeypatch)
    with pytest.raises(ValueError, match="of its own"):
        canary_target(targets, "alpha")
    with pytest.raises(ValueError, match="of its own"):
        canary_target(targets, "absent")
