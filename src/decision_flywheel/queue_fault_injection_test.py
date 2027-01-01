"""A failure at any step between a decision's claim and its receipt never stops the queue.

Every hosted stall so far was one more way a claimed job could end without a receipt. Each step a decision job
logs is crossed with each kind of fault. The fault hits the first of two queued decisions, and whatever it
does, that job ends with a receipt and the job behind it starts.

A platform invocation is modelled as one delivery with a fixed time limit. Once it is over, a second, freshly
composed runtime runs the scheduled sweep, as production does every minute. For that runtime the worker timeout
is shrunk, so whatever the first invocation left claimed or owned is soon provably dead.
"""

import asyncio
import json
import re
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from . import account_sessions_test, decision_phases, engine_ownership, hosted_command_worker, s3_console_storage
from .hosted_machine_publications_test import body, client, fixture, new_item
from .s3_journal_test import S3Error

pytestmark = pytest.mark.slow

identity = account_sessions_test.identity

RECEIPT_WRITE_STEP = "receipt_write"

DECISION_STEPS = (
    "claimed",
    "register_item",
    "engine_open",
    "engine_opened",
    "derive_sync",
    "reserved",
    "provider_call",
    "provider_returned",
    "settled",
    "runtime_commit",
    "derive_page",
    "root_commit",
    "status_snapshot",
    "boundary_flush",
    "boundary_reread",
    "boundary_reread_done",
    "execution_entered",
    "status_read",
    "engine_flush",
    "record_decided",
    RECEIPT_WRITE_STEP,
    "receipt",
)

STEPS_ONLY_REACHED_AFTER_ANOTHER_FAILURE = {"derive_page_refused"}

WORKER_TIMEOUT_SECONDS = 900
UNHURRIED_SECONDS_LEFT = WORKER_TIMEOUT_SECONDS
SHRUNK_WORKER_TIMEOUT_SECONDS = 1

SHORT_INVOCATION_SECONDS = 4.0
SHORT_WRAP_UP_SECONDS = 2.0
SHORT_WATCHDOG_SECONDS = 1.0
SHORT_PROVIDER_SECONDS = 0.1
LONGEST_HANG_SECONDS = 60


class InjectedException(RuntimeError):
    pass


class TransientS3Outage:
    def __init__(self, s3, monkeypatch):
        self.armed = False
        for operation_name in ("get_object", "put_object"):
            monkeypatch.setattr(s3, operation_name, self._failing_once_when_armed(getattr(s3, operation_name)))

    def _failing_once_when_armed(self, operation):
        def call(**request):
            if self.armed:
                self.armed = False
                raise S3Error("SlowDown")
            return operation(**request)

        return call


class Faults:
    def __init__(self, s3, monkeypatch):
        self.s3_outage = TransientS3Outage(s3, monkeypatch)
        self.hang_released = threading.Event()

    def exception(self):
        raise InjectedException("injected")

    def transient_s3_error(self):
        self.s3_outage.armed = True

    def hang_past_the_worker_deadline(self):
        self.hang_released.wait(LONGEST_HANG_SECONDS)


FAULT_NAMES = ("exception", "transient_s3_error", "hang_past_the_worker_deadline")


def announce_the_receipt_write_as_a_step(store, monkeypatch):
    store_class = type(store)
    write_receipt = store_class.finish_command

    def announced_write(self, *args, **kwargs):
        decision_phases.phase(RECEIPT_WRITE_STEP)
        return write_receipt(self, *args, **kwargs)

    monkeypatch.setattr(store_class, "finish_command", announced_write)


def inject_once_when_job_reaches_step(monkeypatch, job_id, step, fault):
    reached = threading.Event()

    def log_line(line):
        record = json.loads(line)
        if record["jobId"] == job_id and record["phase"] == step and not reached.is_set():
            reached.set()
            fault()

    monkeypatch.setattr(decision_phases, "print", log_line, raising=False)
    return reached


async def post_two_decisions(app, config, account):
    async with client(app, config, account) as http:
        job_ids = []
        for number in (1, 2):
            payload = {"bindingRevision": "binding-one", "item": new_item(f"hn-{number}")}
            response = await http.post(
                "/machine/publications/alpha/operations", json=body("decide", payload, f"req-fault-{number:04d}")
            )
            assert response.status_code == 202, response.text
            job_ids.append(response.json()["jobId"])
        return job_ids


def shorten_the_worker_deadlines(monkeypatch):
    monkeypatch.setattr(hosted_command_worker, "WRAP_UP_SECONDS", SHORT_WRAP_UP_SECONDS)
    monkeypatch.setattr(hosted_command_worker, "WATCHDOG_SECONDS", SHORT_WATCHDOG_SECONDS)
    monkeypatch.setattr(hosted_command_worker, "PROVIDER_SETTLE_SECONDS", SHORT_PROVIDER_SECONDS)
    monkeypatch.setattr(hosted_command_worker, "PROVIDER_FLOOR_SECONDS", SHORT_PROVIDER_SECONDS)


def run_invocation(worker, message, seconds_allowed):
    """Returns when the delivery ends or the platform's limit passes, whichever is first."""
    ends_at = time.monotonic() + seconds_allowed

    def deliver():
        try:
            asyncio.run(worker.worker().process(message, lambda: ends_at - time.monotonic()))
        except Exception as error:  # noqa: BLE001 - a failed invocation is one of the outcomes under test
            print(f"invocation_failed {type(error).__name__}")

    invocation = threading.Thread(target=deliver, daemon=True)
    invocation.start()
    invocation.join(seconds_allowed)
    return invocation


def run_the_scheduled_sweep_after_the_invocation_is_dead(successor, job_left_running, monkeypatch):
    successor.config = replace(successor.config, worker_timeout_seconds=SHRUNK_WORKER_TIMEOUT_SECONDS)
    monkeypatch.setattr(engine_ownership, "CLOCK_MARGIN_SECONDS", 0)
    monkeypatch.setattr(s3_console_storage, "STUCK_HEAD_MINUTES", 0)
    monkeypatch.setattr(hosted_command_worker, "WRAP_UP_SECONDS", SHORT_WRAP_UP_SECONDS)
    if job_left_running:
        time.sleep(SHRUNK_WORKER_TIMEOUT_SECONDS)
    asyncio.run(successor.worker().sweep(lambda: UNHURRIED_SECONDS_LEFT))


def test_the_matrix_covers_every_step_a_decision_job_logs():
    logged_steps = set()
    for source in Path(__file__).parent.glob("*.py"):
        if not source.name.endswith("_test.py"):
            logged_steps.update(re.findall(r"\bphase\(\"(\w+)\"", source.read_text()))
    assert logged_steps - STEPS_ONLY_REACHED_AFTER_ANOTHER_FAILURE == set(DECISION_STEPS) - {RECEIPT_WRITE_STEP}


@pytest.mark.parametrize("fault_name", FAULT_NAMES)
@pytest.mark.parametrize("step", DECISION_STEPS)
def test_the_job_gets_a_receipt_and_the_next_job_completes(step, fault_name, identity, monkeypatch):
    (bff, worker, model, store, config, account, *_, sent, targets, app), wrapped = fixture(identity, monkeypatch)
    for runtime in (bff, worker):
        runtime.config = replace(runtime.config, worker_timeout_seconds=WORKER_TIMEOUT_SECONDS)
    first_job_id, second_job_id = asyncio.run(post_two_decisions(wrapped, config, account))
    faults = Faults(worker.s3, monkeypatch)
    announce_the_receipt_write_as_a_step(store, monkeypatch)
    reached = inject_once_when_job_reaches_step(monkeypatch, first_job_id, step, getattr(faults, fault_name))

    seconds_allowed = UNHURRIED_SECONDS_LEFT
    if fault_name == "hang_past_the_worker_deadline":
        shorten_the_worker_deadlines(monkeypatch)
        seconds_allowed = SHORT_INVOCATION_SECONDS
    invocation = run_invocation(worker, sent[0], seconds_allowed)
    try:
        assert reached.is_set(), f"a decision never reached the {step} step"
        job_left_running = store.command_recovery(first_job_id)["status"] == "running"
        run_the_scheduled_sweep_after_the_invocation_is_dead(bff, job_left_running, monkeypatch)

        jobs = {job["id"]: job for job in store.jobs(targets[0].run_id)}
        assert jobs[first_job_id]["status"] in ("completed", "failed") and jobs[first_job_id]["result"] is not None
        assert jobs[second_job_id]["status"] == "completed", jobs[second_job_id]["result"]
    finally:
        faults.hang_released.set()
        invocation.join(LONGEST_HANG_SECONDS)
