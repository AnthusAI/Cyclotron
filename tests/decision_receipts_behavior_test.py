"""Executable Gherkin contract: a decision always ends, so a standing run's queue never wedges."""

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from pytest_bdd import given, scenarios, then, when

from decision_flywheel import account_sessions_test, hosted_command_worker
from decision_flywheel.adapters.jev import JevAdapter, JevConfiguration
from decision_flywheel.engine_ownership import CLOCK_MARGIN_SECONDS, OWNERSHIP
from decision_flywheel.hosted_command_worker import PROVIDER_SETTLE_SECONDS, WRAP_UP_SECONDS
from decision_flywheel.hosted_machine_publications_test import body, client, fixture, new_item
from decision_flywheel.models import DecisionTask, Item
from decision_flywheel.s3_embedded_storage import S3CyclotronStores, S3EmbeddedStorage
from decision_flywheel.s3_runtime_storage import S3RuntimeStores

scenarios("features/decision_receipts.feature")

identity = account_sessions_test.identity
LIFETIME = 900
FLOOR = 0.5  # the provider's least time in these specs, so a near-deadline decision still starts
START = WRAP_UP_SECONDS + PROVIDER_SETTLE_SECONDS + FLOOR  # what must remain for a decision to be claimed


@pytest.fixture
def lab(identity, monkeypatch):
    (bff, worker, model, store, config, account, *_, sent, targets, app), wrapped = fixture(identity, monkeypatch)
    worker.config = replace(worker.config, worker_timeout_seconds=LIFETIME)
    monkeypatch.setattr(hosted_command_worker, "PROVIDER_FLOOR_SECONDS", FLOOR)
    return SimpleNamespace(
        worker=worker,
        model=model,
        store=store,
        config=config,
        account=account,
        sent=sent,
        wrapped=wrapped,
        run_id=targets[0].run_id,
        jobs=[],
        outcomes=[],
        dispatched=[],
        monkeypatch=monkeypatch,
    )


def run(lab, coroutine):
    async def go():
        async with client(lab.wrapped, lab.config, lab.account) as http:
            lab.http = http
            return await coroutine()

    return asyncio.run(go())


async def accept(lab, name, request_id=None):
    posted = await lab.http.post(
        "/machine/publications/alpha/operations",
        json=body("decide", {"bindingRevision": "binding-one", "item": new_item(name)}, request_id or "req-" + name),
    )
    assert posted.status_code == 202, posted.text
    lab.jobs.append(posted.json()["jobId"])
    return lab.sent.pop(0)


def ending_in(seconds):
    started = time.monotonic()
    return lambda: seconds - (time.monotonic() - started)


def status(lab, job_id):
    return next(j["status"] for j in lab.store.jobs(lab.run_id) if j["id"] == job_id)


async def receipt(lab, job_id):
    return await lab.http.get(f"/machine/publications/alpha/commands/{job_id}")


def counting_model(lab):
    real = lab.model.classify_many

    async def counted(*args, **kwargs):
        lab.dispatched.append(1)
        return await real(*args, **kwargs)

    lab.model.classify_many = counted


def engine_root(lab):
    cyclotron = lab.store.run(lab.run_id)["config"]["cyclotron_id"]
    from hashlib import sha256

    return lab.worker.journal(lab.account, "workspace", "publication-" + sha256(cyclotron.encode()).hexdigest())


def abandon_engines(lab, *, acquired_at):
    """The next engine is acquired at ``acquired_at`` and never released, as when the platform ends its worker."""
    init = S3EmbeddedStorage.__init__

    def stamped(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.clock = lambda: acquired_at

    saved = [(S3EmbeddedStorage, "__init__", init), (S3CyclotronStores, "release", S3CyclotronStores.release)]
    saved.append((S3RuntimeStores, "close", S3RuntimeStores.close))
    S3EmbeddedStorage.__init__ = stamped
    S3CyclotronStores.release = lambda self: []
    S3RuntimeStores.close = lambda self: None
    lab.restore = lambda: [setattr(owner, name, value) for owner, name, value in saved]


def restore_engines(lab):
    lab.restore()


# A decision that blocks the worker ------------------------------------------------------------------------


@given("a standing run with an item waiting to be decided")
def one_waiting(lab):
    counting_model(lab)
    lab.message = run(lab, lambda: accept(lab, "hn-1"))


@when("its decision blocks the worker until its time is nearly gone")
def blocks(lab, capsys):
    real = lab.model.classify_many
    lab.monkeypatch.setattr(hosted_command_worker, "WATCHDOG_SECONDS", START + 0.2)
    lab.seen = {}

    async def blocking(*args, **kwargs):
        time.sleep(1.0)  # synchronous: nothing else on the event loop runs meanwhile
        lab.seen["while_blocked"] = status(lab, lab.jobs[0])
        lab.model.classify_many = real
        raise RuntimeError("never answers")

    lab.model.classify_many = blocking
    limit = START + 0.4
    lab.outcomes.append(run(lab, lambda: lab.worker.worker().process(lab.message, ending_in(limit))))
    lab.log = capsys.readouterr().out


@then("the decision ends with a failed receipt before the worker's limit")
def failed_before_limit(lab):
    assert lab.seen["while_blocked"] == "failed"  # written while the event loop was still blocked
    assert lab.outcomes[0] == {"status": "failed", "jobId": lab.jobs[0], "code": "source_refused"}
    assert "decision_stopped_by_watchdog" in lab.log


@then("the log names each step the decision reached")
def phases_logged(lab):
    phases = [json.loads(line)["phase"] for line in lab.log.splitlines() if '"decision_phase"' in line]
    for step in ("claimed", "register_item", "engine_open", "engine_opened", "reserved", "provider_call"):
        assert step in phases
    assert "provider_returned" not in phases


@then("the next item sent is decided and the decision completes")
def next_completes(lab):
    lab.monkeypatch.setattr(hosted_command_worker, "WATCHDOG_SECONDS", WRAP_UP_SECONDS / 2)
    outcome = run(lab, lambda: _decide(lab, "hn-2"))
    assert outcome == {"status": "completed", "jobId": lab.jobs[-1]}
    assert len(lab.dispatched) == 1  # only the second decision reached the provider counter


@when("the engine's status read never finishes")
def status_never_finishes(lab, capsys):
    from decision_flywheel import hosted_publications
    from decision_flywheel.publication_lab import PublicationLab

    real = PublicationLab.command

    async def stalled(self, actor, publication, operation, payload, **kwargs):
        if operation == "status":
            await asyncio.sleep(60)
        return await real(self, actor, publication, operation, payload, **kwargs)

    lab.monkeypatch.setattr(PublicationLab, "command", stalled)
    lab.monkeypatch.setattr(hosted_publications, "STATUS_SECONDS", 0.2)
    lab.outcomes.append(run(lab, lambda: lab.worker.worker().process(lab.message, ending_in(LIFETIME))))
    lab.log = capsys.readouterr().out


@then("the decision ends with a failed receipt saying the status could not be read in time")
def status_failed(lab):
    assert lab.outcomes[0] == {"status": "failed", "jobId": lab.jobs[0], "code": "source_refused"}
    assert "send the item again" in json.dumps(run(lab, lambda: receipt(lab, lab.jobs[0])).json())


@then("the log names the status step")
def status_logged(lab):
    assert "decision_status_timeout" in lab.log
    phases = [json.loads(line)["phase"] for line in lab.log.splitlines() if '"decision_phase"' in line]
    assert "status_snapshot" in phases and "execution_entered" in phases and "status_read" not in phases


# An engine left owned by a dead worker ------------------------------------------------------------------------


@given("a standing run whose engine was left owned by a worker that died long ago")
def dead_owner(lab):
    abandon_engines(lab, acquired_at=time.time() - LIFETIME - CLOCK_MARGIN_SECONDS - 600)
    first = run(lab, lambda: _decide(lab, "hn-1"))
    assert first["status"] == "completed"
    restore_engines(lab)
    value = engine_root(lab).read().value
    lab.dead = (value["owner"], value["fence"])
    assert lab.dead[0] is not None


async def _decide(lab, name, remaining=None, request_id=None):
    message = await accept(lab, name, request_id)
    return await lab.worker.worker().process(message, remaining or ending_in(LIFETIME))


@when("the next decision is processed")
def next_decision(lab, capsys):
    lab.outcomes.append(run(lab, lambda: _decide(lab, "hn-2")))
    lab.log = capsys.readouterr().out


@then("the decision completes")
def completes(lab):
    assert lab.outcomes[-1] == {"status": "completed", "jobId": lab.jobs[-1]}


@then("the engine records whose ownership ended, how old it was and why")
def takeover_recorded(lab):
    record = json.loads(engine_root(lab).read().value["data"]["meta"][OWNERSHIP])
    taken = record["takeover"]
    assert (taken["priorOwner"], taken["priorFence"]) == lab.dead
    assert taken["ageSeconds"] > LIFETIME + CLOCK_MARGIN_SECONDS and taken["lifetimeSeconds"] == LIFETIME
    assert "longer ago than a worker invocation can live" in taken["reason"]
    assert lab.dead[0] in record["deadOwners"]


@then("the takeover is in the log")
def takeover_logged(lab):
    events = [json.loads(line) for line in lab.log.splitlines() if line.startswith('{"event":"engine_owner_taken_over"')]
    assert [(e["priorOwner"], e["priorFence"]) for e in events] == [lab.dead]
    assert '"event":"runtime_owner_taken_over"' in lab.log


# An engine owned by a worker that may be alive ----------------------------------------------------------------


@given("a standing run whose engine is owned by a worker that started a moment ago")
def live_owner(lab):
    abandon_engines(lab, acquired_at=time.time())
    run(lab, lambda: _decide(lab, "hn-1"))
    restore_engines(lab)
    counting_model(lab)
    lab.live = engine_root(lab).read().value["owner"]


@when("the next decision is processed with little time left")
def little_time(lab):
    remaining = ending_in(START + 0.3)
    lab.outcomes.append(run(lab, lambda: _decide(lab, "hn-2", remaining)))
    lab.receipt = run(lab, lambda: receipt(lab, lab.jobs[-1]))


@then("the decision ends with a failed receipt saying no provider call was made")
def engine_busy(lab):
    assert lab.outcomes[-1]["status"] == "failed"
    assert lab.receipt.status_code == 409 and "no provider call was made" in lab.receipt.json()["message"]
    assert lab.dispatched == []


@then("the engine is still owned by that worker")
def still_owned(lab):
    assert engine_root(lab).read().value["owner"] == lab.live


# A provider call's total deadline ---------------------------------------------------------------------------------


class TricklingProvider:
    """Answers each HTTP phase within its limit, but the whole reply takes far longer than the call may."""

    def system_one(self, **request):
        time.sleep(0.5)
        return SimpleNamespace(answers={}, model="jev", usage=None)


@given("a decision provider whose reply trickles in slower than the call's total deadline", target_fixture="adapter")
def trickling():
    return JevAdapter(TricklingProvider(), configuration=JevConfiguration(timeout_seconds=0.05, total_timeout_seconds=0.1))


@when("the provider is asked for a decision", target_fixture="asked")
def ask(adapter):
    task = DecisionTask("topic", ("yes", "no"), "Classify only the target.")
    started = time.monotonic()
    try:
        asyncio.run(adapter.decide(task, Item("target", {"text": "target text"}), []))
    except TimeoutError as error:
        return {"error": error, "seconds": time.monotonic() - started}
    return {"error": None}


@then("the call ends at the total deadline")
def ended_at_deadline(asked):
    assert isinstance(asked["error"], TimeoutError)


# A provider call near the decision's deadline -------------------------------------------------------------------


@given("a standing run whose provider never answers")
def never_answers(lab):
    async def silent(*args, **kwargs):
        lab.dispatched.append(1)
        await asyncio.Event().wait()

    lab.model.classify_many = silent


@when("a decision is processed with little time left")
def near_deadline(lab):
    lab.started = time.monotonic()
    remaining = ending_in(START + 0.3)
    lab.outcomes.append(run(lab, lambda: _decide(lab, "hn-1", remaining)))
    lab.elapsed = time.monotonic() - lab.started


@then("the decision ends with the provider's failed receipt before its deadline")
def provider_failed(lab):
    assert lab.outcomes[-1] == {"status": "failed", "jobId": lab.jobs[-1], "code": "provider_failed"}
    assert lab.elapsed < PROVIDER_SETTLE_SECONDS


@then("the same item sent again is tried again with a second provider call")
def tried_again(lab):
    counting = len(lab.dispatched)
    outcome = run(lab, lambda: _decide(lab, "hn-1", ending_in(START + 0.3), "req-hn-1-again"))
    assert len(lab.dispatched) == counting + 1  # the failed attempt is not a cached answer
    assert outcome == {"status": "failed", "jobId": lab.jobs[-1], "code": "provider_failed"}  # this provider never answers


# A decision without time for its provider call --------------------------------------------------------------------


@when("the worker has only its wrap-up and settle time left, and less than the provider's own limit")
def too_little_time(lab):
    remaining = ending_in(WRAP_UP_SECONDS + PROVIDER_SETTLE_SECONDS + FLOOR / 2)
    lab.outcomes.append(run(lab, lambda: lab.worker.worker().process(lab.message, remaining)))


@then("the decision is left queued and unclaimed for a fresh worker")
def left_queued(lab):
    assert lab.outcomes[-1] == {"status": "queued", "jobId": lab.jobs[0]}
    assert status(lab, lab.jobs[0]) == "pending"


@then("no provider call is made")
def no_provider_call(lab):
    assert lab.dispatched == []


# A decision that keeps failing ------------------------------------------------------------------------------------


@given("a standing run whose provider always fails")
def always_fails(lab):
    async def failing(*args, **kwargs):
        lab.dispatched.append(1)
        raise RuntimeError("provider unavailable")

    lab.model.classify_many = failing


@when("the same item is sent again after each failure, under a new request id each time")
def send_four_times(lab, capsys):
    for attempt in range(4):
        lab.outcomes.append(run(lab, lambda: _decide(lab, "hn-1", ending_in(LIFETIME), f"req-hn-1-{attempt}")))
        lab.dispatched_after = [*getattr(lab, "dispatched_after", []), len(lab.dispatched)]
    lab.receipt = run(lab, lambda: receipt(lab, lab.jobs[-1]))
    lab.log = capsys.readouterr().out


@then("each of the first three attempts makes one provider call and ends with the provider's failed receipt")
def three_attempts(lab):
    from decision_flywheel.hosted_publications import FAILED_DECISION_ATTEMPTS

    assert FAILED_DECISION_ATTEMPTS == 3
    assert lab.dispatched_after[:3] == [1, 2, 3]
    assert [o["code"] for o in lab.outcomes[:3]] == ["provider_failed"] * 3


@then("the fourth is refused without a provider call, saying it needs an operator retry")
def fourth_refused(lab):
    assert lab.dispatched_after[3] == 3
    assert lab.outcomes[3] == {"status": "failed", "jobId": lab.jobs[3], "code": "source_refused"}
    assert lab.receipt.status_code == 409 and "needs an operator retry" in lab.receipt.json()["message"]
    # Every refusal says why in the worker's log (the fixed code only), so a run of failed receipts is never unexplained.
    assert lab.log.count("decision_refused code=provider_failed") == 3
    assert lab.log.count("decision_refused code=source_refused") == 1
    assert "provider unavailable" not in lab.log


class PaymentRequired(Exception):
    status = 402


@given("a standing run whose provider account is out of funds")
def out_of_funds(lab):
    async def failing(*args, **kwargs):
        lab.dispatched.append(1)
        raise PaymentRequired("private text")

    lab.model.classify_many = failing


@then("every attempt makes one provider call and ends with the provider's failed receipt")
def every_attempt_calls(lab):
    assert lab.dispatched_after == [1, 2, 3, 4]
    assert [o["code"] for o in lab.outcomes] == ["provider_failed"] * 4


@then("no attempt is refused for needing an operator retry")
def never_locked(lab):
    assert "source_refused" not in lab.log and "operator retry" not in json.dumps(lab.receipt.json())


@then("the log names each failure's class and status without its text")
def log_names_failure(lab):
    assert lab.log.count("decision_provider_failed PaymentRequired status=402 account_level=true") == 4
    assert "private text" not in lab.log


# A completed decision -------------------------------------------------------------------------------------------


@given("a standing run with an item that was decided")
def decided_once(lab):
    counting_model(lab)
    first = run(lab, lambda: _decide(lab, "hn-1"))
    assert first["status"] == "completed" and len(lab.dispatched) == 1


@when("the same item is sent again under a new request id")
def same_item_again(lab):
    lab.outcomes.append(run(lab, lambda: _decide(lab, "hn-1", ending_in(LIFETIME), "req-hn-1-again")))


@then("the decision completes without a second provider call")
def not_paid_twice(lab):
    assert lab.outcomes[-1] == {"status": "completed", "jobId": lab.jobs[-1]}
    assert len(lab.dispatched) == 1


# An error after the claim ------------------------------------------------------------------------------------------


@given("a standing run where the worker hits an error right after claiming a decision")
def error_after_claim(lab):
    counting_model(lab)
    real = hosted_command_worker.HostedCommandWorker._run_claimed
    state = {"fail": True}

    async def broken(self, *args, **kwargs):
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("secret item text")
        return await real(self, *args, **kwargs)

    lab.monkeypatch.setattr(hosted_command_worker.HostedCommandWorker, "_run_claimed", broken)
    lab.message = run(lab, lambda: accept(lab, "hn-1"))


@when("that decision is processed", target_fixture="processed")
def process_it(lab, capsys):
    lab.outcomes.append(run(lab, lambda: lab.worker.worker().process(lab.message, ending_in(LIFETIME))))
    lab.log = capsys.readouterr().out


@then("the decision ends with one failed receipt that names the kind of error and nothing from the item")
def failed_receipt_names_class(lab):
    assert lab.outcomes[-1] == {"status": "failed", "jobId": lab.jobs[0], "code": "source_refused"}
    assert status(lab, lab.jobs[0]) == "failed"
    result = lab.store.job_position(lab.jobs[0])["job"]["result"]
    assert "RuntimeError" in result["refusal"]["message"] and "secret item text" not in json.dumps(result)
    assert "decision_failed_after_claim RuntimeError" in lab.log and "secret item text" not in lab.log


# The sweep ends a claim that outlived its worker ---------------------------------------------------------------


def claim_and_wait(lab, seconds_old):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    run(lab, lambda: accept(lab, "hn-1"))
    run(lab, lambda: accept(lab, "hn-2"))
    lab.claim = lab.store.claim_command(owner=str(uuid4()), job_id=lab.jobs[0])
    at = (datetime.now(timezone.utc) - timedelta(seconds=seconds_old)).isoformat()
    lab.store._mutate(lambda value: value["claims"][lab.jobs[0]].__setitem__("at", at))
    counting_model(lab)


@given("a standing run whose first decision was claimed by a worker that died long ago, with another item waiting")
def dead_claim(lab):
    claim_and_wait(lab, LIFETIME + CLOCK_MARGIN_SECONDS + 600)


@given("a standing run whose first decision was claimed by a worker a moment ago, with another item waiting")
def live_claim(lab):
    claim_and_wait(lab, 5)


@when("the sweep runs")
def sweep(lab, capsys):
    lab.monkeypatch.setattr(hosted_command_worker, "WATCHDOG_SECONDS", WRAP_UP_SECONDS / 2)
    run(lab, lambda: lab.worker.worker().sweep(ending_in(LIFETIME)))
    lab.log = capsys.readouterr().out


@then("the dead claim ends as failed, recording the prior owner, its age and that the sweep ended it")
def dead_claim_ended(lab):
    assert status(lab, lab.jobs[0]) == "failed"
    audit = lab.store.job_position(lab.jobs[0])["job"]["result"]["claimEnded"]
    assert (audit["priorOwner"], audit["priorFence"]) == (lab.claim["claim_owner"], lab.claim["claim_fence"])
    assert audit["ageSeconds"] > LIFETIME + CLOCK_MARGIN_SECONDS and audit["endedBy"] == "sweep"
    assert '"event":"job_claim_ended"' in lab.log


@then("the item that was waiting is decided and the decision completes")
def waiting_decided(lab):
    assert status(lab, lab.jobs[1]) == "completed" and len(lab.dispatched) == 1


@then("the claim is still running and the item behind it is still waiting")
def left_alone(lab):
    assert (status(lab, lab.jobs[0]), status(lab, lab.jobs[1])) == ("running", "pending")
    assert lab.dispatched == []
