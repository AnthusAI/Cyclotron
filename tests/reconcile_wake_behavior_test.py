"""Executable Gherkin contract: a reconcile says truthfully what it did for the jobs queued behind."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from pytest_bdd import given, scenarios, then, when

from decision_flywheel.command_recovery import wake_next
from decision_flywheel.run_job_queue_test import PAYLOAD, store_with_run

scenarios("features/reconcile_wake.feature")


class Sqs:
    def __init__(self):
        self.sent = []

    def send_message(self, **kwargs):
        self.sent.append(kwargs)


@pytest.fixture
def lab():
    store, run = store_with_run()
    return SimpleNamespace(store=store, run=run, sqs=Sqs(), jobs=[], report=None)


def wedge(lab, queued):
    lab.jobs = [lab.store.command(lab.run["id"], f"req-{n}", "publication", PAYLOAD) for n in range(queued + 1)]
    lab.claim = lab.store.claim_command(owner=str(uuid4()), job_id=lab.jobs[0]["id"])


def reconcile(lab):
    lab.store.reconcile_command(
        lab.jobs[0]["id"],
        owner=lab.claim["claim_owner"],
        fence=lab.claim["claim_fence"],
        status="failed",
        reason="worker never finished",
        operator="operator",
        apply=True,
    )


@given("a run whose first job is wedged with a second job queued behind it")
def _(lab):
    wedge(lab, 1)


@given("a run whose only job is wedged")
def _(lab):
    wedge(lab, 0)


@when("the operator reconciles the wedged job and asks to wake the next one")
def _(lab):
    reconcile(lab)
    lab.report = wake_next(lab.sqs, "https://queue", lab.store, "account-a", lab.jobs[0]["id"])


@when("the operator reconciles the wedged job and a worker starts the second job first")
def _(lab):
    reconcile(lab)
    lab.store.claim_command(owner=str(uuid4()), job_id=lab.jobs[1]["id"])
    lab.report = wake_next(lab.sqs, "https://queue", lab.store, "account-a", lab.jobs[0]["id"])


@then("the second job is woken")
def _(lab):
    assert len(lab.sqs.sent) == 1 and lab.jobs[1]["id"] in lab.sqs.sent[0]["MessageBody"]


@then("nothing is woken")
def _(lab):
    assert lab.sqs.sent == []


@then("the operator is told it was woken")
def _(lab):
    assert lab.report == "woke the next queued job: " + lab.jobs[1]["id"]


@then("the operator is told the second job is already running")
def _(lab):
    assert lab.report == f"nothing to wake: job {lab.jobs[1]['id']} of this run is already running"


@then("the operator is told nothing is queued")
def _(lab):
    assert lab.report == "nothing to wake: no job is queued behind it"
