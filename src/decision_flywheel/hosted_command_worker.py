"""Ephemeral queue delivery into existing, explicitly S3-composed console runtime.

Messages identify canonical work; they contain no human authority. A worker
never takes over a claim that may still be live, and never repeats a paid request after uncertain delivery.
A claim whose invocation cannot still be running (older than the worker's timeout plus a clock margin, the
platform's hard limit) is ended as failed by the sweep, in one fenced and audited commit, so it cannot hold
its run's queue; ending it never repeats a paid call.
"""

import asyncio
import json
import threading
import time
from uuid import uuid4

from . import decision_phases, engine_ownership
from .canary import canary_receipt_metric, is_canary
from .command_refusal import CommandRefused
from .decision_kinds import is_decision
from .journal import uuid
from .prospectus_accounts import AccountAccessDenied
from .storage_errors import CommandNotReady

# How long before the platform ends this invocation a decision stops, and whether a new one starts. Closing the
# shared request, releasing the engine and writing the receipt are a handful of conditional writes.
WRAP_UP_SECONDS = 60

# The backstop when the event loop is too blocked for that deadline to fire (synchronous storage work runs on it):
# a thread of its own writes the decision's failed receipt this long before the platform ends the invocation.
WATCHDOG_SECONDS = WRAP_UP_SECONDS / 2

# How long before a decision's own deadline its provider call is stopped, so the shared request is settled
# failed (a handful of conditional writes) and the decision ends with the provider's failure receipt.
PROVIDER_SETTLE_SECONDS = 10

# The least time a decision's provider call is given: the decision model's own total limit (JevConfiguration's
# total_timeout_seconds). A decision is not claimed without this much room beyond its wrap-up and settle time: one
# started with less had a provider deadline already past, so its call failed at once with no answer.
PROVIDER_FLOOR_SECONDS = 120


def decision_start_seconds():
    """How much time must remain for a decision to be claimed (read at call time, so a spec can shorten it)."""
    return WRAP_UP_SECONDS + PROVIDER_SETTLE_SECONDS + PROVIDER_FLOOR_SECONDS


AFTER_CLAIM_ERROR = "the worker hit an error after claiming this decision ({kind}); no receipt came from the decision itself"
ORPHANED = "the worker invocation that claimed this job ended without writing a receipt"

OUT_OF_TIME = "the worker ran out of time before this decision finished; a provider call may have been made, so it needs operator reconciliation"


class CommandReconciliationRequired(RuntimeError):
    pass


class AuthorizedModel:
    def __init__(self, model, guard):
        self.model, self.guard = model, guard

    def __getattr__(self, name):
        return getattr(self.model, name)

    async def classify_many(self, *args, **kwargs):
        await self.guard()
        return await self.model.classify_many(*args, **kwargs)


def stuck_run_metric(stuck):
    """One log line CloudWatch reads as a metric (embedded metric format), so an alarm needs no write permission.

    Written on every sweep, zero included, so a missing value means the sweep itself stopped. Ids and counts only.
    """
    return json.dumps(
        {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {"Namespace": "Cyclotron/Lab", "Dimensions": [[]], "Metrics": [{"Name": "StuckRunMinutes", "Unit": "None"}]}
                ],
            },
            "StuckRunMinutes": stuck[0]["runningMinutes"] if stuck else 0,
            "stuckJobs": [row["id"] for row in stuck],
            "blockedJobs": sum(row["blockedJobs"] for row in stuck),
        }
    )


async def no_job_guard():
    raise PermissionError("no job holds this engine; its model refuses every call")


class HeldEngine:
    """An engine kept open across the jobs of one worker invocation while their key stays identical.

    The holder grants nothing: every job still runs its own guards before each engine call, paid model call
    and durable write. ``take`` returns the held engine for an equal key, otherwise closes the held one and
    opens another. A job that fails while using it ``discard``s it, so the next job opens fresh; the
    invocation ``close``s it when it ends (its last job, its time, or an error).

    ``wait_while`` (None: never wait) says whether an open that finds the engine owned by another worker may
    pause and try again. A worker that loses the claim of a run's next job releases its held engine at once,
    so an engine held for a moment by the worker that ran the job before is expected, not a crashed owner.
    """

    def __init__(self, *, wait_while=None, pause=0.1, sleep=asyncio.sleep):
        self.key = self.held = None
        self.wait_while, self.pause, self.sleep = wait_while, pause, sleep
        self.opened = 0  # engines opened by this holder: the measure of reuse

    async def take(self, key, open_engine, *, busy=()):
        if self.held is not None and self.key == key:
            return self.held
        self.close()
        while True:
            try:
                held = open_engine()
                break
            except busy:
                if self.wait_while is None or not self.wait_while():
                    raise
            await self.sleep(self.pause)
        self.key, self.held = key, held
        self.opened += 1
        return held

    def close(self):
        """Release the held engine; its release errors are raised."""
        held, self.key, self.held = self.held, None, None
        if held is not None:
            held.close()

    def discard(self):
        """Release the held engine after a failure; that failure, not a release error, is the one reported."""
        try:
            self.close()
        except Exception as error:  # noqa: BLE001 - class only: no job content or credentials
            print(f"held_engine_release_failed {type(error).__name__}")


class CommandEventSink:
    def __init__(self, view, run_id, check, *, batch_size=None):
        self.view, self.run_id, self.check = view, run_id, check
        self.pending = []
        self.set_batch_size(batch_size)

    def set_batch_size(self, value):
        """``None`` (the default) appends a command's events together when it flushes; a number flushes that often."""
        if (value is not None and (type(value) is not int or value < 1)) or self.pending:
            raise ValueError("a positive batch size or None, and an empty event buffer, required")
        self.batch_size = value

    def ingest(self, source_id, event):
        self.pending.append((source_id, event))
        if self.batch_size is not None and len(self.pending) >= self.batch_size:
            self.flush()

    def flush(self):
        if not self.pending:
            return
        self.check()
        self.view.append_batch(self.run_id, list(self.pending))
        self.pending.clear()


class _Effects:
    """Fresh human permission immediately before console business-state writes."""

    WRITES = {
        "set_status",
        "complete_run",
        "append_batch",
        "append_event",
        "update_item",
        "record_item_prediction",
        "checkpoint_cyclotron",
        "label_item",
        "retract_item_label",
        "finish_command",
        "register_standing_item",
    }

    def __init__(self, view, check):
        self._view, self._check = view, check

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        target = getattr(self._view, name)
        if name not in self.WRITES:
            return target

        def effect(*args, **kwargs):
            self._check()
            return target(*args, **kwargs)

        return effect


class HostedCommandWorker:
    def __init__(
        self,
        store_for_account,
        authorization,
        runtime_for_command,
        *,
        allow_live=False,
        publication_runtime_for_command=None,
        command_policy=None,
        data_command=None,
        decision_events=None,
        clock=time.monotonic,
        worker_timeout_seconds=None,
    ):
        # The worker function's timeout: no invocation outlives it. None never ends another worker's claim.
        self.worker_timeout_seconds = worker_timeout_seconds
        self.decision_events = decision_events
        self.clock = clock
        self.longest_job_seconds = 0.0
        self.allow_live = allow_live
        self.publication_runtime_for_command = publication_runtime_for_command
        self.command_policy = command_policy
        self.data_command = data_command
        self.store_for_account, self.authorization, self.runtime_for_command = (
            store_for_account,
            authorization,
            runtime_for_command,
        )

    def _ring(self, job, actor, status):
        """Doorbell after the terminal state is durable; best effort, never raises."""
        if is_canary(actor):
            if status == "completed":
                print(canary_receipt_metric())
            return
        if self.decision_events is not None:
            self.decision_events.notify(job, actor, status)

    def _has_time(self, remaining):
        """Start another job only with room for twice the longest one this invocation has run.

        Job times vary (a slow model reply can take several times a quick one), so the last job alone is not a
        safe guide: a job cut off by the Lambda timeout keeps its running claim and holds its run's queue.
        """
        return remaining is None or remaining() > 2 * self.longest_job_seconds

    async def deliver(self, message, remaining=None):
        """Run the delivered job, then the jobs queued behind it in its run, while this invocation has time.

        The worker never writes to its own queue: AWS stops a worker -> SQS -> worker chain as a recursive
        loop and drops the deliveries. A job's one wake-up comes from the BFF that accepted it; the jobs behind
        a finished one run here, and the scheduled sweep starts any head left waiting when time runs out.

        The jobs drained here share one ``HeldEngine``: a publication engine opened by the first stays open
        for the next while nothing it was opened for has changed, and is released when this call ends.
        """
        # An engine owned by another worker is waited on only while this job could still make its provider call.
        wait_while = None if remaining is None else (lambda: self._has_time(remaining) and remaining() > decision_start_seconds())
        engines = HeldEngine(wait_while=wait_while)
        try:
            started = self.clock()
            result = await self.process(message, engines=engines, remaining=remaining)
            self.longest_job_seconds = max(self.longest_job_seconds, self.clock() - started)
            while result["status"] in ("completed", "failed") and self._has_time(remaining):
                store = await asyncio.to_thread(self.store_for_account, message["accountId"])
                head = await asyncio.to_thread(store.queue_head, message["runId"])
                if head is None:
                    break
                message = {"accountId": message["accountId"], "runId": message["runId"], "jobId": head["id"]}
                started = self.clock()
                result = await self.process(message, engines=engines, remaining=remaining)
                self.longest_job_seconds = max(self.longest_job_seconds, self.clock() - started)
        except BaseException:
            engines.discard()
            raise
        engines.close()
        return result

    async def sweep(self, account_id, remaining=None):
        """The scheduled safety net: start every run's waiting head in the account, then drain each run.

        A run whose head fails here is reported by class only and does not stop the other runs.
        """
        store = await asyncio.to_thread(self.store_for_account, account_id)
        stuck = await asyncio.to_thread(store.stuck_heads)
        print(stuck_run_metric(stuck))
        await self._end_orphans(store, stuck)
        outcomes = []
        for head in await asyncio.to_thread(store.ready_heads):
            if not self._has_time(remaining):
                break
            message = {"accountId": account_id, "runId": head["run_id"], "jobId": head["id"]}
            try:
                outcomes.append((await self.deliver(message, remaining))["status"])
            except Exception as error:
                print(f"queue_sweep_failed {type(error).__name__}")  # class only: no job content or credentials
                outcomes.append("error")
        return outcomes

    async def _end_orphans(self, store, stuck):
        """End each running claim whose invocation cannot still be alive, so its run's queue moves on.

        The claim is older than the worker's timeout plus the clock margin of ``engine_ownership``: the platform
        has already ended that invocation. Ending it as failed repeats no paid call. One that fails to end is
        reported by class only and does not stop the others.
        """
        if self.worker_timeout_seconds is None:
            return
        for row in stuck:
            try:
                audit = await asyncio.to_thread(
                    store.end_dead_claim,
                    row["id"],
                    owner=row["owner"],
                    fence=row["fence"],
                    lifetime=self.worker_timeout_seconds,
                    message=ORPHANED,
                )
                if audit is None:
                    continue
                print(engine_ownership.audit_line("job_claim_ended", audit))
                job, actor = await asyncio.to_thread(store.command_envelope, row["id"])
                self._ring(job, actor, "failed")
            except Exception as error:  # noqa: BLE001 - class only: no job content or credentials
                print(f"orphan_claim_end_failed {type(error).__name__}")

    async def process(self, message, *, engines=None, remaining=None):
        """Run one delivered job. ``engines`` (from ``deliver``) lets a publication job reuse an open engine.

        ``remaining`` (seconds left in this invocation; None: no platform limit) stops a decision in time for it to
        end with a receipt. A job the platform cut off would keep its running claim and hold its run's queue.

        Checks (authorization, command policy and the claim fence, read fresh each time) run before the
        claim, once the claim is confirmed, before each durable write, before any paid model call and at the
        end; a runtime that re-verifies at its own end (``session.verified_at_end``) is not checked again
        before the receipt, whose write is itself checked.
        """
        if not self.allow_live and self.data_command is None:
            raise ValueError("live worker requires separate operator authority")
        keys = {"accountId", "runId", "jobId"}
        if not isinstance(message, dict) or set(message) not in (keys, keys | {"attempt"}):
            raise ValueError("delivery contains references only")
        for key in keys:
            uuid(message[key])
        # Retired re-sends carried an attempt count; such a message still delivers its job.
        attempt = message.get("attempt", 0)
        if type(attempt) is not int or attempt < 0:
            raise ValueError("delivery attempt must be a non-negative count")
        store = await asyncio.to_thread(self.store_for_account, message["accountId"])
        job, actor = await asyncio.to_thread(store.command_envelope, message["jobId"])
        if actor.account_id != message["accountId"] or actor.run_id != message["runId"] or job["run_id"] != actor.run_id:
            raise AccountAccessDenied("delivery target does not match canonical actor")
        if not self.allow_live and not self.data_command(job["kind"], job["payload"]):
            raise ValueError("live worker requires separate operator authority")
        # One job per run at a time, in acceptance order. A job that is not at the head is neither claimed nor
        # failed, and its wake-up is settled: the job ahead runs it when it finishes, or the sweep starts it.
        # This is a read of queue order only, so it needs no authority.
        if job["status"] == "pending" and not (await asyncio.to_thread(store.queue_state, job["id"]))["ready"]:
            return {"status": "queued", "jobId": job["id"]}
        if job["status"] == "pending" and remaining is not None:
            # A decision needs room for its provider call too; anything else only for its wrap-up.
            needed = decision_start_seconds() if is_decision(job["kind"]) else WRAP_UP_SECONDS
            if remaining() <= needed:
                return {"status": "queued", "jobId": job["id"]}  # Unclaimed: the sweep starts it with a fresh invocation.
        guard = self.authorization.guard(actor)
        await guard()
        if self.command_policy is not None:
            self.command_policy(actor, job["kind"])
        if job["status"] in ("completed", "failed", "interrupted"):
            return {"status": job["status"], "jobId": job["id"]}
        if job["status"] != "pending":
            raise CommandReconciliationRequired("running command requires scoped reconciliation")
        owner = str(uuid4())
        try:
            claim = await asyncio.to_thread(store.claim_command, owner=owner, job_id=job["id"])
        except CommandNotReady:
            return {"status": "queued", "jobId": job["id"]}
        if claim is None:
            raise CommandReconciliationRequired("command already claimed; never infer a receipt")
        view = await asyncio.to_thread(store.for_command, job["id"], owner, claim["claim_fence"])
        current = await asyncio.to_thread(store.command_actor, job["id"], owner, claim["claim_fence"])
        if current != actor:
            raise CommandReconciliationRequired("canonical queued actor changed")

        def check():
            self.authorization.check(actor)
            if self.command_policy is not None:
                self.command_policy(actor, job["kind"])
            view.run(actor.run_id)  # Fresh execution fence as well as human permission.

        async def owned_guard():
            await asyncio.to_thread(check)

        await owned_guard()  # After confirmed execution ownership, before opening operation state.
        effects = _Effects(view, check)
        receipt, written = threading.Lock(), []

        def finish(status, result, *, by="job"):
            """Write this job's one receipt; False when the watchdog already wrote it."""
            with receipt:
                if written:
                    return False
                effects.finish_command(job["id"], status, result)
                written.append(by)
                decision_phases.phase("receipt", status=status)
                return True

        watchdog = None
        if remaining is not None and is_decision(job["kind"]):

            def out_of_time():
                try:
                    if finish("failed", {"refusal": {"code": "source_refused", "message": OUT_OF_TIME}}, by="watchdog"):
                        print("decision_stopped_by_watchdog")  # no job content
                        self._ring(job, actor, "failed")
                except Exception as error:  # noqa: BLE001 - class only: no job content or credentials
                    print(f"decision_watchdog_failed {type(error).__name__}")

            watchdog = threading.Timer(max(remaining() - WATCHDOG_SECONDS, 0), out_of_time)
            watchdog.daemon = True
            watchdog.start()
        try:
            with decision_phases.job(job["id"]):
                decision_phases.phase("claimed", fence=claim["claim_fence"])
                return await self._run_claimed(job, actor, effects, owned_guard, check, finish, engines, remaining)
        except Exception as error:
            if written:
                if written != ["watchdog"]:
                    raise  # The job wrote its own receipt; there is nothing to add.
                # The watchdog's receipt ended the job; what the job hit afterwards (its fence is gone) changes nothing.
                print(f"decision_after_watchdog {type(error).__name__}")  # class only: no job content
                return {"status": "failed", "jobId": job["id"], "code": "source_refused"}
            # Any other error after the claim still ends the job with one failed receipt, so it never stays
            # running and holds its run's queue. The message names the error's class only.
            refusal = {"code": "source_refused", "message": AFTER_CLAIM_ERROR.format(kind=type(error).__name__)}
            try:
                wrote = await asyncio.to_thread(finish, "failed", {"refusal": refusal})
            except Exception as finish_error:  # noqa: BLE001 - class only: no job content or credentials
                print(f"decision_receipt_failed {type(finish_error).__name__}")
                raise error from None  # The sweep ends a claim that outlives its invocation.
            if wrote:
                print(f"decision_failed_after_claim {type(error).__name__}")  # class only: no job content
                self._ring(job, actor, "failed")
            else:
                print(f"decision_after_watchdog {type(error).__name__}")
            return {"status": "failed", "jobId": job["id"], "code": "source_refused"}
        finally:
            if watchdog is not None:
                watchdog.cancel()

    async def _run_claimed(self, job, actor, effects, owned_guard, check, finish, engines, remaining):
        """The claimed job's work and receipt; ``finish`` writes the receipt unless the watchdog already did."""
        if is_decision(job["kind"]):
            if self.publication_runtime_for_command is None:
                raise ValueError("publication worker composition is unavailable")
            runtime = self.publication_runtime_for_command(effects, owned_guard, check, actor)
            if engines is not None:
                runtime.engines = engines
        else:
            runtime = self.runtime_for_command(effects, owned_guard, check)
        run = await asyncio.to_thread(effects.run, actor.run_id)
        # A publication decision needs only its own item, so it never reads the run's whole item list.
        items = [] if is_decision(job["kind"]) else await asyncio.to_thread(effects.items, actor.run_id)
        shown = await asyncio.to_thread(effects.current_item, actor.run_id)
        session = None
        try:
            session = await asyncio.to_thread(runtime.open_session, actor.run_id, run["config"], items, shown)
            try:
                # Only a decision stops: ending one is safe because its pending request refuses any repeat.
                limit = remaining() - WRAP_UP_SECONDS if remaining is not None and is_decision(job["kind"]) else None
                deadline = asyncio.timeout(limit)
                if limit is not None:
                    # A provider call ends before this deadline, so its request is settled failed, not left claimed.
                    runtime.deadline = asyncio.get_running_loop().time() + limit - PROVIDER_SETTLE_SECONDS
                async with deadline:
                    result = await runtime.execute(
                        session, job["kind"], job["payload"], shown, run["config"], request_id=job["request_id"]
                    )
            except TimeoutError:
                if not deadline.expired():
                    raise
                print(f"decision_stopped_for_time remainingMs={int(remaining() * 1000)}")  # no job content
                if await asyncio.to_thread(finish, "failed", {"refusal": {"code": "source_refused", "message": OUT_OF_TIME}}):
                    self._ring(job, actor, "failed")
                return {"status": "failed", "jobId": job["id"], "code": "source_refused"}
            except CommandRefused as refusal:
                # Refused before any provider dispatch: record a terminal, non-secret receipt (a checked write).
                print(f"decision_refused code={refusal.code}")  # the fixed code only: no job content or credentials
                if not await asyncio.to_thread(
                    finish, "failed", {"refusal": {"code": refusal.code, "message": refusal.public_message}}
                ):
                    return {"status": "failed", "jobId": job["id"], "code": "source_refused"}
                self._ring(job, actor, "failed")
                return {"status": "failed", "jobId": job["id"], "code": refusal.code}
            if not getattr(session, "verified_at_end", False):
                await owned_guard()  # Before closing operation state.
        finally:
            if session is not None:
                await asyncio.to_thread(session.close)
        # API updates are owned by WorkspaceSession, exactly as in the native runner.
        if result.updates:
            raise ValueError("console runtime returned unsupported external item updates")
        if not await asyncio.to_thread(finish, "completed", dict(result.result)):
            return {"status": "failed", "jobId": job["id"], "code": "source_refused"}  # The watchdog's receipt stands.
        self._ring(job, actor, "completed")
        return {"status": "completed", "jobId": job["id"]}
