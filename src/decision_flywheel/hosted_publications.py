"""Publication projections over the existing original-session queue and S3 SDK.

Prediction and accepted-human priming use distinct, validated payloads. Targets are trusted application
configuration, not membership grants. The BFF never opens a model or engine.
"""

import asyncio
import json
from dataclasses import dataclass, field
from hashlib import sha256
from types import SimpleNamespace

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import decision_phases
from .application_runtime import RuntimeCommand
from .batch_storage import BatchInProgress
from .command_refusal import CommandRefused
from .decision_kinds import WRITTEN, is_decision
from .embedded_cyclotron import ClassifierSpec, Cyclotron, CyclotronDefinition
from .hosted_command_worker import AuthorizedModel, HeldEngine, no_job_guard
from .iteration_transfer import IterationStale, adopt_iteration
from .journal import encode, uuid
from .machine_access import MachineActor
from .optimizer_agent import DisabledOptimizer
from .priming_context import catalog_priming, decode_priming
from .prospectus_accounts import AccountAccessDenied, ProspectusUnavailable, VerifiedAccountSession
from .provider_failures import account_level, status_of
from .publication_lab import (
    CONTRACT,
    DECISION_CONTRACT,
    PublicationActor,
    PublicationBinding,
    PublicationLab,
    criteria_fingerprint,
    in_contract,
)
from .s3_embedded_storage import S3CyclotronStores
from .s3_runtime_storage import RuntimeOwnershipError
from .s3_transient import failure_codes
from .standing_publications import validate_item
from .storage_errors import ReservationUncertain, StorageConflict, StorageUncertain
from .storage_payloads import PayloadRef

STORAGE_FAILED = "storage failed while recording this decision, so none was returned; send the item again"
ADOPTION_FAILED = "the iteration could not be adopted, so the live versions did not change"
# A decision whose provider call failed is tried again when the same item is sent again, up to this many
# attempts in all. A success is kept and never paid for twice; the limit stops an item that always fails.
FAILED_DECISION_ATTEMPTS = 3
STATUS_SECONDS = 120
STATUS_STALLED = (
    "the engine's status could not be read in time after the decision was made, so the receipt was not completed; "
    "send the item again and the recorded decision is returned"
)
PROVIDER_FAILED = "the decision model call failed, so no decision was returned; send the item again to retry it"
ENGINE_BUSY = (
    "another worker still owns this decision engine and did not let go before this decision ran out of time; "
    "no provider call was made, so send the item again"
)


@dataclass(frozen=True)
class PublicationTarget:
    """One reviewed standing run (or a non-standing publication run) and the bindings it decides for."""

    account_id: str
    run_id: str
    bindings: tuple[PublicationBinding, ...]
    pending_outputs: tuple[str, ...] = ()
    model_identity: str | None = None
    # Standing runs accept streaming sources. Work is bounded per command; no lifetime or daily
    # quota is enforced here. Usage is still recorded in the shared request ledger.
    standing: bool = False

    def __post_init__(self):
        uuid(self.account_id)
        uuid(self.run_id)
        if self.model_identity is not None and (not isinstance(self.model_identity, str) or not self.model_identity.strip()):
            raise ValueError("configured model identity required")
        object.__setattr__(self, "bindings", tuple(self.bindings))
        object.__setattr__(self, "pending_outputs", tuple(self.pending_outputs))
        if (
            not self.bindings
            or any(not isinstance(b, PublicationBinding) for b in self.bindings)
            or len({b.publication_id for b in self.bindings}) != len(self.bindings)
        ):
            raise ValueError("distinct configured publication bindings required")
        outputs = [output for b in self.bindings for output in b.outputs]
        if len(set(outputs)) != len(outputs):
            raise ValueError("publication feedback outputs must be distinct")
        if len(set(self.pending_outputs)) != len(self.pending_outputs) or not set(self.pending_outputs) <= set(outputs):
            raise ValueError("pending outputs must name distinct declared publication outputs")
        if type(self.standing) is not bool:
            raise ValueError("standing must be a boolean")


# The neutral name; the publication name is kept until every caller has moved.
StandingRunConfig = PublicationTarget

STANDING_RUNS = "CYCLOTRON_STANDING_RUNS"
LEGACY_TARGETS = "CYCLOTRON_PUBLICATION_TARGETS"


def targets_from_environment(environment):
    """The reviewed standing runs, from ``CYCLOTRON_STANDING_RUNS`` (bindings named by ``bindingId``) or the
    older ``CYCLOTRON_PUBLICATION_TARGETS`` (``publicationId``). Setting both is refused: one would be ignored."""
    if STANDING_RUNS in environment and LEGACY_TARGETS in environment:
        raise ValueError(f"set {STANDING_RUNS} or {LEGACY_TARGETS}, not both")
    name = STANDING_RUNS if STANDING_RUNS in environment else LEGACY_TARGETS
    raw = environment.get(name)
    if raw is None:
        return None
    key = "bindingId" if name == STANDING_RUNS else "publicationId"
    try:
        values = json.loads(raw)
        if not isinstance(values, list) or not values:
            raise ValueError()
        result = []
        for target in values:
            if not {"accountId", "runId", "bindings"} <= set(target) or set(target) - {
                "accountId",
                "runId",
                "bindings",
                "pendingOutputs",
                "modelIdentity",
                "standing",
            }:
                raise ValueError()
            pending = target.get("pendingOutputs", [])
            if not isinstance(pending, list) or any(not isinstance(output, str) for output in pending):
                raise ValueError()
            bindings = []
            for row in target["bindings"]:
                if (
                    not isinstance(row, dict)
                    or not {key, "outputs", "revision"} <= set(row)
                    or set(row) - {key, "outputs", "revision", "priming", "contextField"}
                    or not isinstance(row["outputs"], list)
                ):
                    raise ValueError()
                priming = row.get("priming")
                if "priming" in row and (
                    not isinstance(priming, dict)
                    or set(priming) != {"listId"}
                    or not isinstance(priming["listId"], str)
                    or not priming["listId"].strip()
                ):
                    raise ValueError()
                bindings.append(
                    PublicationBinding(
                        row[key],
                        tuple(row["outputs"]),
                        row["revision"],
                        priming["listId"] if priming else None,
                        row.get("contextField"),
                    )
                )
            result.append(
                PublicationTarget(
                    target["accountId"],
                    target["runId"],
                    tuple(bindings),
                    tuple(pending),
                    target.get("modelIdentity"),
                    target.get("standing", False),
                )
            )
        return tuple(result)
    except (ValueError, TypeError, KeyError):
        raise ValueError("reviewed publication target configuration is invalid") from None


def configured_targets(runtime):
    targets = tuple(runtime.publication_targets() if callable(runtime.publication_targets) else runtime.publication_targets)
    if any(not isinstance(target, PublicationTarget) for target in targets):
        raise ValueError("validated publication targets required")
    keys = [(t.account_id, b.publication_id) for t in targets for b in t.bindings]
    if len(set(keys)) != len(keys):
        raise ValueError("a publication cannot select competing configured runs")
    return targets


def target_for(runtime, account, publication):
    for target in configured_targets(runtime):
        if target.account_id == account:
            for binding in target.bindings:
                if binding.publication_id == publication:
                    return target, binding
    raise AccountAccessDenied("publication is not configured for this account")


def envelope(target, binding, config):
    specs = {row["id"]: row["config"] for row in config["classifiers"]}
    pending = set(target.pending_outputs)
    if pending & set(specs):
        raise ValueError("pending publication criteria must not have a runnable classifier")
    if any(output not in specs and output not in pending for b in target.bindings for output in b.outputs):
        raise ValueError("publication binding names an unavailable run output")
    result = {
        "contractVersion": CONTRACT,
        "accountId": target.account_id,
        "publicationId": binding.publication_id,
        "bindingRevision": binding.revision,
        "features": {"frozenContext": False, "replayExport": False, "steering": False},
        "outputs": [
            {
                "id": output,
                "question": specs[output]["question"],
                "criteriaFingerprint": criteria_fingerprint(specs[output]["question"]),
                "classes": [row["label"] for row in specs[output]["classes"]],
                "positiveLabel": next((row["label"] for row in specs[output]["classes"] if row.get("role") == "positive"), None),
            }
            for output in binding.outputs
            if output not in pending
        ],
    }
    waiting = [output for output in binding.outputs if output in pending]
    if waiting:
        result.update(pendingOutputs=waiting, status="pending_criteria")
    return result


def read_iteration(host, account_id, reference):
    """The iteration record a queued adoption names, verified against its digest by the payload store."""
    payloads = host.journal(account_id, "optimizer", "retraining").payloads
    content = payloads.get(PayloadRef(payloads.scope, reference["digest"], reference["length"]))
    return json.loads(content)


def is_priming_command(kind, payload):
    """Host-owned data-only dispatch rule; never a caller-supplied live bypass."""
    return (
        is_decision(kind)
        and isinstance(payload, dict)
        and set(payload) == {"publication", "bindingRevision", "priming"}
        and isinstance(payload["priming"], dict)
        and set(payload["priming"]) == {"listId", "fingerprint"}
        and all(isinstance(payload[key], str) and payload[key] for key in ("publication", "bindingRevision"))
        and isinstance(payload["priming"]["listId"], str)
        and bool(payload["priming"]["listId"])
        and isinstance(payload["priming"]["fingerprint"], str)
        and len(payload["priming"]["fingerprint"]) == 64
    )


def is_adoption_command(kind, payload):
    """Host-owned data-only rule: make a stored iteration live. It reaches the queue only from the retraining task."""
    return (
        is_decision(kind)
        and isinstance(payload, dict)
        and set(payload) == {"publication", "bindingRevision", "iteration"}
        and all(isinstance(payload[key], str) and payload[key] for key in ("publication", "bindingRevision"))
        and isinstance(payload["iteration"], dict)
        and set(payload["iteration"]) == {"id", "digest", "length"}
    )


def is_shared_decision_command(kind, payload):
    """One decision for several publications of a standing target; the stored job payload shape."""
    return (
        is_decision(kind)
        and isinstance(payload, dict)
        and set(payload) in ({"bindings", "item"}, {"bindings", "item", "contractVersion"})
        and payload.get("contractVersion", DECISION_CONTRACT) == DECISION_CONTRACT
        and isinstance(payload["bindings"], dict)
        and bool(payload["bindings"])
        and all(isinstance(k, str) and isinstance(v, str) for k, v in payload["bindings"].items())
    )


class RunItemIds:
    """Membership in a run's items by id, so a firewall check reads only the ids it asks about."""

    def __init__(self, store, run_id):
        self.store, self.run_id = store, run_id

    def __contains__(self, item_id):
        return self.store.run_item(self.run_id, item_id) is not None


def priming_snapshot(store, target, binding, config, list_id):
    if not target.model_identity:
        raise ValueError("reviewed publication model identity required for priming")
    if not isinstance(list_id, str) or not list_id.strip():
        raise ValueError("accepted priming list required")
    classifiers = [row for row in config["classifiers"] if row["id"] in binding.outputs]
    for row in classifiers:
        if store.classifier(row["id"])["revision"] != row["revision"]:
            raise ValueError("classifier revision changed; review the publication binding")
    if list_id not in {row["id"] for row in store.item_lists()}:
        raise ValueError("unknown accepted priming list")
    examples = catalog_priming(store, list_id, classifiers, RunItemIds(store, target.run_id), storage=store)
    fingerprint = sha256(encode([target.model_identity, list_id, classifiers, examples])).hexdigest()
    return examples, fingerprint


@dataclass(frozen=True)
class BearerActor:
    """A caller whose authority is a bearer credential re-verified on every check.

    reauthorize is an async callable that raises when the account service no longer
    allows console:write for this person. The credential itself is never stored here.
    """

    account_id: str
    person_id: str
    reauthorize: object = field(repr=False, compare=False)


class _PrimingModel:
    def __init__(self, identity):
        self.model_identity = identity

    async def classify_many(self, *args, **kwargs):
        raise ValueError("priming-only operation cannot execute a provider")


class _GuardedJournal:
    """Fence native writes as well as console receipts with the original actor."""

    def __init__(self, journal, check):
        self.journal, self.check = journal, check
        self.namespace, self.boundary = journal.namespace, journal.boundary

    def exists(self):
        return self.journal.exists()

    def read(self):
        return self.journal.read()

    def __getattr__(self, name):
        return getattr(self.journal, name)

    def initialize(self, value):
        self.check()
        return self.journal.initialize(value)

    def commit(self, expected, value):
        self.check()
        return self.journal.commit(expected, value)


class PublicationCommandRuntime:
    # The worker's HeldEngine for this invocation, when it has one: a standing target's decision engine then
    # stays open for the invocation's next job with the same key. None opens and releases one per job.
    engines = None
    # The event-loop time by which a provider call must end (set by the worker for each decision); None: no limit.
    deadline = None

    def __init__(self, host, view, guard, check, actor):
        self.host, self.view, self.guard, self.check, self.actor = host, view, guard, check, actor

    def open_session(self, run_id, config, items, shown):
        # Opening a console command does not open provider/storage state yet. ``execute`` re-verifies
        # everything at its end, so the worker's receipt write (itself checked) needs no extra check.
        return SimpleNamespace(run_id=run_id, config=config, close=lambda: None, verified_at_end=True)

    def record_decided(self, run_id, config, registration, result, shared):
        """File what was decided under its item revision, the only way to find it later without reading the run.

        The decision is already paid for and durable, so a failure here must not fail it. A later decision of the same
        item revision keeps the first record. Losing authority still stops the job.
        """
        decisions = [row["decision"] for row in result["publications"].values()] if shared else [result["decision"]]
        classifiers = {
            cid: {"label": row["label"], "confidence": row.get("confidence")}
            for d in decisions
            for cid, row in d["classifiers"].items()
        }
        try:
            self.view.record_item_prediction(
                run_id, config["item_list_id"], registration["id"], registration["revision"], {"classifiers": classifiers}
            )
        except (ValueError, StorageConflict, StorageUncertain) as error:
            print(f"decision_record_skipped {type(error).__name__}")  # class only: no job content

    async def execute(self, session, kind, payload, shown, config, *, request_id=None):
        priming = is_priming_command(kind, payload)
        adopting = is_adoption_command(kind, payload)
        machine = isinstance(self.actor, MachineActor)
        shared = is_shared_decision_command(kind, payload)
        if adopting and not machine:
            raise AccountAccessDenied("only the retraining task may adopt an iteration")
        if (
            not priming
            and not adopting
            and not shared
            and (not is_decision(kind) or set(payload) != {"publication", "bindingRevision", "item"})
        ):
            raise ValueError("supported publication prediction command required")
        if shared and not machine:
            raise AccountAccessDenied("only machine callers may decide for several publications")
        publications = tuple(payload["bindings"]) if shared else (payload["publication"],)
        target = None
        for name in publications:
            found, binding = target_for(self.host, self.actor.account_id, name)
            target = target or found
            if found != target:
                raise AccountAccessDenied("publications must share one configured target")
            if machine and (priming or not found.standing):
                raise AccountAccessDenied("machine callers may only decide on standing targets")
            revision = payload["bindings"][name] if shared else payload["bindingRevision"]
            if found.run_id != session.run_id or binding.revision != revision:
                raise AccountAccessDenied("publication run or binding changed")
            if set(binding.outputs) & set(found.pending_outputs):
                raise ValueError("publication criteria are pending")
        publication = publications[0]
        target, binding = target_for(self.host, self.actor.account_id, publication)
        examples = None
        catalog = self.host.console(self.actor.account_id) if priming else None
        if adopting:
            pass
        elif priming:
            examples, fingerprint = priming_snapshot(catalog, target, binding, config, payload["priming"]["listId"])
            if fingerprint != payload["priming"]["fingerprint"]:
                raise ValueError("accepted priming snapshot changed")
        else:
            item = payload["item"]
            if not isinstance(item, dict) or set(item) != {"id", "values"}:
                raise ValueError("a frozen structured source revision is required")
            if not target.standing:
                frozen = next((row for row in self.view.items(session.run_id) if row["id"] == item["id"]), None)
                if frozen is None or frozen["values"] != item["values"]:
                    raise ValueError("source does not match the canonical run input")
        if config.get("priming_examples") or config.get("priming_list_id"):
            raise ValueError("baseline prediction cannot apply priming examples")
        if not config.get("cyclotron_id"):
            raise ValueError("one configured versioned shared cyclotron is required")

        def check_scope():
            self.check()
            for name in publications:
                if target_for(self.host, self.actor.account_id, name)[0] != target:
                    raise AccountAccessDenied("publication target changed")
            if target_for(self.host, self.actor.account_id, publication) != (target, binding):
                raise AccountAccessDenied("publication target changed")
            if priming:
                _, current = priming_snapshot(catalog, target, binding, config, payload["priming"]["listId"])
                if current != fingerprint:
                    raise ValueError("accepted priming snapshot changed")

        async def reauthorize():
            if machine:
                # Authority is the trusted target configuration re-checked in check_scope; there is no
                # human session or Prospectus membership behind a service principal.
                return
            if isinstance(self.actor, BearerActor):
                await self.actor.reauthorize()
                return
            original = await asyncio.to_thread(self.host.sessions.get_ref, self.actor.session_ref)
            if original is None:
                raise AccountAccessDenied("original session unavailable")
            # Existing Prospectus role policy: members/admins/owners decide;
            # AccountsClient independently rejects viewer console writes.
            await asyncio.to_thread(
                self.host.accounts.authorize, original.access_token, self.actor.account_id, self.actor.person_id, "console:write"
            )

        async def fresh():
            # The worker's check (authorization, command policy, claim fence) runs inside check_scope.
            await asyncio.to_thread(check_scope)
            await reauthorize()

        # The worker checked authorization and the claim fence just before this call and the scope was resolved
        # above; a person's own authority is re-verified here, before anything is opened, reserved or written.
        await reauthorize()
        specs, rubrics = [], {}
        for row in config["classifiers"]:
            definition = row["config"]
            positive = next((c["label"] for c in definition["classes"] if c.get("role") == "positive"), None)
            specs.append(
                ClassifierSpec(
                    row["id"],
                    tuple(c["label"] for c in definition["classes"]),
                    definition["question"],
                    input_field=definition.get("input_field", "text"),
                    positive_label=positive,
                )
            )
            rubrics[row["id"]] = definition.get("seed_rubric", "")
        envelope(target, binding, config)  # Validate all configured outputs before opening state.
        # The provider credential is resolved here, before any state is registered or any request is reserved.
        model, optimizer = (
            (_PrimingModel(target.model_identity), DisabledOptimizer())
            if priming or adopting
            else self.host.model_factory(config)
        )
        if target.model_identity is not None and model.model_identity != target.model_identity:
            raise ValueError("provider differs from reviewed publication model identity")
        if getattr(optimizer, "enabled", False):
            raise ValueError("baseline prediction requires optimizer disabled")
        registration = None
        if target.standing and not priming and not adopting:
            try:
                item_id, values = validate_item(item, [spec.input_field for spec in specs])
                decision_phases.phase("register_item")
                registration = await asyncio.to_thread(self.view.register_standing_item, session.run_id, item_id, values)
            except ValueError as exc:
                # Includes priming/evaluation overlap. Nothing was registered and no request was reserved.
                raise CommandRefused("source_refused", str(exc)) from None
            item = {"id": item_id, "values": values}
        name = "publication-" + sha256(config["cyclotron_id"].encode()).hexdigest()

        def journal(domain, key):
            # Reuse the existing worker's reviewed storage domains. No new IAM
            # prefix and no cloud SQLite or alternate authority is introduced.
            journal = self.host.journal(self.actor.account_id, "shared-batches" if domain == "shared" else domain, key)
            return _GuardedJournal(journal, check_scope) if priming else journal

        actor = PublicationActor(
            self.actor.account_id,
            self.actor.service_id if machine else self.actor.person_id,
            frozenset((name, cap) for name in publications for cap in ("decide", "read")),
        )
        definition = CyclotronDefinition(config["cyclotron_id"], tuple(specs), seed=config["seed"])

        async def work(engine, kept):
            active_bindings = tuple(b for b in target.bindings if not set(b.outputs) & set(target.pending_outputs))
            lab = PublicationLab(engine, account_id=self.actor.account_id, bindings=active_bindings)
            if adopting:
                try:
                    record = await asyncio.to_thread(read_iteration, self.host, self.actor.account_id, payload["iteration"])
                    adopted = await adopt_iteration(engine, record, execution_guard=fresh)
                except (IterationStale, ValueError, RuntimeError, StorageConflict, StorageUncertain) as error:
                    # A receipt keeps the run free: an adoption that cannot finish must not hold every decision.
                    print(f"iteration_adoption_failed {type(error).__name__}")  # class only: no job content
                    raise CommandRefused("reconciliation_required", ADOPTION_FAILED) from None
                result = {**envelope(target, binding, config), "operation": "adopt-iteration", **adopted, "id": record["id"]}
            elif priming:
                applied = await engine.add_priming_examples(
                    decode_priming(examples), added_by=self.actor.person_id, execution_guard=fresh
                )
                result = {
                    **envelope(target, binding, config),
                    "operation": "prime",
                    "sourceFingerprint": fingerprint,
                    "added": {cid: keys for cid, keys in applied["added"].items() if cid in binding.outputs},
                    "primedExamples": {cid: applied["primed_examples"][cid] for cid in binding.outputs},
                    "primingAdditions": [
                        {
                            "addedBy": row["added_by"],
                            "examples": {cid: ids for cid, ids in row["examples"].items() if cid in binding.outputs},
                        }
                        for row in engine.priming_additions()
                        if set(row["examples"]) & set(binding.outputs)
                    ],
                }
            else:
                try:
                    if shared:
                        decision, projections = await lab.decide_all(
                            actor, publications, {"bindings": payload["bindings"], "item": item}, execution_guard=fresh
                        )
                    else:
                        result = await lab.command(
                            actor,
                            publication,
                            "decide",
                            {"bindingRevision": binding.revision, "item": item},
                            execution_guard=fresh,
                        )
                except ReservationUncertain as error:
                    # No new paid call follows, and one already made is settled in the shared ledger. A terminal receipt
                    # keeps the run free; leaving the job running would block every other item until an operator
                    # reconciled it.
                    print(f"decision_reservation_failed codes={failure_codes(error)}")  # codes only: no job content
                    # The code callers already treat as a job that ended: drop it and send the item again, once.
                    raise CommandRefused("reconciliation_required", STORAGE_FAILED) from None
                except BatchInProgress:
                    # Raised while reserving the shared request, before any dispatch: another attempt at this exact
                    # decision never finished, and only an operator can say what became of it. A terminal receipt
                    # keeps the run free; leaving the job running would block every other item.
                    raise CommandRefused(
                        "source_refused",
                        "an earlier attempt at this exact decision never finished and needs operator reconciliation; "
                        "no provider call was made",
                    ) from None
                except RuntimeError as exc:
                    if "explicit retry required" in str(exc):
                        # Raised while reserving the shared request, before any dispatch: this exact decision has
                        # failed FAILED_DECISION_ATTEMPTS times, or an attempt was interrupted after a provider call
                        # may have been made, and only an operator may retry it. A terminal receipt keeps
                        # the run free; leaving the job running would block every other item.
                        raise CommandRefused(
                            "source_refused",
                            f"this exact decision failed {FAILED_DECISION_ATTEMPTS} times or was interrupted, and needs "
                            "an operator retry; no provider call was made",
                        ) from None
                    raise
                if shared:
                    if registration is not None:
                        projections = {name: {**row, "source": registration} for name, row in projections.items()}
                    result = {"decisionId": decision.decision_id, "publications": projections}
                elif registration is not None:
                    result = {**result, "source": registration}
            # Every snapshot is read under one guarded execution. An engine kept for the next job then publishes
            # what it holds in memory before the receipt, keeping ownership; one opened for this job alone
            # publishes it with its release, in one commit per output.
            decision_phases.phase("status_snapshot")
            try:
                # Waiting for the engine's lock and reading its status are awaited: one that never finishes fails here,
                # with the step named in the log, instead of holding the run's queue until the worker's watchdog.
                async with asyncio.timeout(STATUS_SECONDS):
                    async with engine.execution(execution_guard=fresh):
                        decision_phases.phase("execution_entered")
                        snapshots = {}
                        for name in publications if shared else [publication]:
                            snapshots[name] = await lab.command(actor, name, "status", {})
                            decision_phases.phase("status_read", output=name)
                        if not shared:
                            snapshots = snapshots[publication]
                        if kept:
                            engine.flush()
            except TimeoutError:
                print("decision_status_timeout")  # no job content
                raise CommandRefused("source_refused", STATUS_STALLED) from None
            return result, snapshots

        def open_engine():
            # The engine calls this model. Each job binds its own provider and guard to it while it runs;
            # between jobs it refuses every call.
            bound = DecisionModel(model, no_job_guard)
            engine = Cyclotron.open(
                None,
                definition,
                bound,
                optimizer,
                storage=S3CyclotronStores(
                    journal("workspace", name),
                    journal_for=journal,
                    owner_lifetime=getattr(self.host.config, "worker_timeout_seconds", None),
                ),
                seed_rubrics=rubrics,
                max_requests=None,
                failed_decision_attempts=FAILED_DECISION_ATTEMPTS,
                context_fields={output: b.context_field for b in target.bindings if b.context_field for output in b.outputs},
                isolated_requests=bool(config.get("isolated_requests")),
            )
            return SimpleNamespace(engine=engine, model=bound, close=engine.close)

        # Everything an open engine is built from or answers to. Any difference opens a new one.
        key = (self.actor, target, name, sha256(encode(config)).hexdigest(), type(model), model.model_identity, type(optimizer))
        # An adoption shares the invocation's holder: taking it under its own key releases a decision engine still held.
        holder = self.engines if self.engines is not None and target.standing and not priming else HeldEngine()
        try:
            decision_phases.phase("engine_open")
            try:
                held = await holder.take(key, open_engine, busy=(RuntimeOwnershipError,))
            except RuntimeOwnershipError:
                # Taken before anything is reserved: a live owner kept it past this job's deadline.
                raise CommandRefused("source_refused", ENGINE_BUSY) from None
            decision_phases.phase("engine_opened")
            held.model.model, held.model.guard, held.model.deadline = model, fresh, self.deadline
            try:
                result, snapshots = await work(held.engine, holder is self.engines)
            finally:
                held.model.guard, held.model.deadline = no_job_guard, None
        except BaseException:
            holder.discard()  # A job that fails never leaves the next one a half-used engine.
            raise
        if holder is not self.engines:
            holder.close()
        await fresh()
        if registration is not None:
            # Last, so a worker lost before this leaves a job an operator can still reconcile.
            decision_phases.phase("record_decided")
            await asyncio.to_thread(self.record_decided, session.run_id, config, registration, result, shared)
        if shared:
            return RuntimeCommand({"response": result, "statusSnapshots": snapshots})
        return RuntimeCommand({"response": result, "statusSnapshot": snapshots})


class DecisionModel(AuthorizedModel):
    """A failed provider call ends its decision with a receipt, so it cannot hold its run's queue.

    Only the call itself is covered: a refused guard (authority or claim lost) still fails closed. The shared
    request is settled failed on the way out, so repeating this exact decision makes no second provider call.
    """

    deadline = None  # event-loop time by which the call must end; reaching it fails the call like any other error

    async def classify_many(self, *args, **kwargs):
        await self.guard()
        decision_phases.phase("provider_call")
        try:
            async with asyncio.timeout_at(self.deadline):
                result = await self.model.classify_many(*args, **kwargs)
        except CommandRefused:
            raise
        except Exception as error:
            account = account_level(error)
            status = status_of(error)
            # Class and status only: no job content or credentials.
            print(
                f"decision_provider_failed {type(error).__name__}"
                + (f" status={status}" if status is not None else "")
                + f" account_level={str(account).lower()}"
            )
            refusal = CommandRefused("provider_failed", PROVIDER_FAILED)
            refusal.account_level = account  # The shared request records it, so it is not a strike against the decision.
            raise refusal from None
        decision_phases.phase("provider_returned")
        return result


REFUSAL_STATUS = {
    "provider_failed": 409,
    "provider_key_unavailable": 503,
    "provider_rejected": 422,
    "source_refused": 409,
}


def status_snapshot(store, target, binding, publication):
    """Newest verified completed worker snapshot for this binding, or None. ``jobs`` lists newest first."""
    # A lake-backed store lists jobs without fetching results and fetches only the one that matches.
    fetch = getattr(store, "job_result", None)
    # A store that reads jobs one at a time stops at the newest match instead of listing the whole run.
    newest = getattr(store, "iter_jobs", None)
    listing = (
        newest(target.run_id) if newest else store.jobs(target.run_id, results=False) if fetch else store.jobs(target.run_id)
    )
    for job in listing:
        payload = job["payload"]
        single = payload.get("publication") == publication and payload.get("bindingRevision") == binding.revision
        shared = is_shared_decision_command(job["kind"], payload) and payload["bindings"].get(publication) == binding.revision
        if is_decision(job["kind"]) and job["status"] == "completed" and (single or shared):
            result = fetch(job["id"]) if fetch else job["result"]
            return result["statusSnapshots"][publication] if shared else result["statusSnapshot"]
    return None


RETRY_SECONDS = 5


def queue_refusal(error, meta):
    """A command whose record may not exist: the caller retries the same request id after Retry-After. A busy run is never a reason."""
    headers = {"Retry-After": str(RETRY_SECONDS)}
    if isinstance(error, StorageConflict):
        raise HTTPException(409, "catalog changed; retry the same request id", headers=headers) from None
    if isinstance(error, StorageUncertain):
        raise HTTPException(503, "outcome uncertain; retry the same request id", headers=headers) from None
    raise HTTPException(503, "queue outcome unavailable; retry the same request id", headers=headers) from None


QUEUE_REFUSALS = (ProspectusUnavailable, StorageUncertain, StorageConflict)


def queue_fields(store, job):
    """Where an unfinished job stands: ``queued`` while it waits its turn, ``queuePosition`` jobs ahead of it."""
    try:
        state = store.queue_state(job["id"])
    except (AttributeError, ValueError):
        return {}
    return {"queued": state["queued"], "queuePosition": state["position"]}


def receipt_response(job, meta, queue=None, contract=CONTRACT):
    """Durable job state as a receipt in the caller's contract; refusals carry their public code, never details."""
    if job["status"] == "completed":
        return in_contract(contract, job["result"]["response"])
    meta = in_contract(contract, meta)
    if job["status"] in ("pending", "running"):
        return JSONResponse({**meta, "jobId": job["id"], "status": job["status"], **(queue or {})}, status_code=202)
    refusal = (job.get("result") or {}).get("refusal") if job["status"] == "failed" else None
    if isinstance(refusal, dict) and isinstance(refusal.get("code"), str):
        return JSONResponse(
            {**meta, "jobId": job["id"], "status": "failed", "code": refusal["code"], "message": refusal.get("message")},
            status_code=REFUSAL_STATUS.get(refusal["code"], 409),
        )
    return JSONResponse({**meta, "code": "reconciliation_required"}, status_code=409)


def install_publication_routes(app, runtime):
    async def access(request, publication, operation):
        account = request.headers.get("X-Cyclotron-Account")
        try:
            uuid(account)
        except (ValueError, TypeError):
            raise HTTPException(400, "explicit account pin required") from None
        session = await (runtime.gateway._csrf(request) if operation == "console:write" else runtime.gateway._require(request))
        await asyncio.to_thread(runtime.accounts.authorize, session.access_token, account, session.person_id, operation)
        target, binding = target_for(runtime, account, publication)
        store = runtime.console(account)
        run = await asyncio.to_thread(store.run, target.run_id)
        meta = envelope(target, binding, run["config"])
        return session, target, binding, store, meta

    # The lab's CDN forwards /api/* to this service but not /publications/*, so signed-in browsers on the
    # lab's public address use the /api/ paths; both run the same handler and checks. The binding paths
    # run them too, in the decision contract.
    @app.post("/publications/{publication}/operations")
    @app.post("/api/publications/{publication}/operations")
    async def operation(publication: str, request: Request):
        return await operate(publication, request, CONTRACT)

    @app.post("/api/bindings/{binding}/operations")
    async def binding_operation(binding: str, request: Request):
        return await operate(binding, request, DECISION_CONTRACT)

    def answer(contract, body, status_code=200):
        body = in_contract(contract, body)
        return body if status_code == 200 else JSONResponse(body, status_code=status_code)

    async def operate(publication, request, contract):
        content = await request.body()
        try:
            body = json.loads(content)
            if set(body) != {"contractVersion", "operation", "payload"} or body["contractVersion"] != contract:
                raise ValueError()
            payload = body["payload"]
            if not isinstance(payload, dict):
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, "publication contract required") from None
        if body["operation"] == "status":
            _, target, binding, store, meta = await access(request, publication, "console:read")
            if payload:
                raise HTTPException(400, "status takes an empty payload")
            if meta.get("pendingOutputs"):
                return answer(contract, meta)
            snapshot = await asyncio.to_thread(status_snapshot, store, target, binding, publication)
            if snapshot is None:
                raise HTTPException(503, "no verified publication status snapshot yet")
            return answer(contract, snapshot)
        priming = body["operation"] == "prime"
        if body["operation"] not in ("decide", "prime"):
            raise HTTPException(503, "only publication prediction is activated; feedback is not applied")
        if not priming and not runtime.config.allow_live:
            raise HTTPException(503, "live publication predictions are disabled")
        session, target, binding, store, meta = await access(request, publication, "console:write")
        if set(payload) != {"bindingRevision", "listId" if priming else "item"} or payload["bindingRevision"] != binding.revision:
            raise HTTPException(409, "publication binding changed")
        if meta.get("pendingOutputs"):
            raise HTTPException(409, "publication criteria are pending")
        if priming:
            try:
                _, fingerprint = await asyncio.to_thread(
                    priming_snapshot, store, target, binding, store.run(target.run_id)["config"], payload["listId"]
                )
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from None
            command = {
                "publication": publication,
                "bindingRevision": binding.revision,
                "priming": {"listId": payload["listId"], "fingerprint": fingerprint},
            }
        else:
            item = payload["item"]
            if not isinstance(item, dict) or set(item) != {"id", "values"}:
                raise HTTPException(400, "frozen structured source required")
            frozen = await asyncio.to_thread(store.run_item, target.run_id, item["id"])
            if frozen is None or frozen["values"] != item["values"]:
                raise HTTPException(409, "source does not match the canonical run input")
            command = {"publication": publication, **payload}
        identity = "publication:" + sha256(encode([target.account_id, target.run_id, command])).hexdigest()
        verified = VerifiedAccountSession(
            session.access_token, session.person_id, target.account_id, session_ref=session.session_ref
        )
        try:
            job = await runtime.workspace(target.account_id).service.submit_command(
                verified, target.run_id, identity, WRITTEN, command
            )
        except QUEUE_REFUSALS as error:
            return queue_refusal(error, meta)
        return answer(contract, {**meta, "jobId": job["id"], "status": job["status"]}, 202)

    @app.get("/publications/{publication}/commands/{job_id}")
    @app.get("/api/publications/{publication}/commands/{job_id}")
    async def receipt(publication: str, job_id: str, request: Request):
        return await poll(publication, job_id, request, CONTRACT)

    @app.get("/api/bindings/{binding}/commands/{job_id}")
    async def binding_receipt(binding: str, job_id: str, request: Request):
        return await poll(binding, job_id, request, DECISION_CONTRACT)

    async def poll(publication, job_id, request, contract):
        _, target, binding, store, meta = await access(request, publication, "console:read")
        try:
            uuid(job_id)
            job, actor = await asyncio.to_thread(store.command_envelope, job_id)
        except ValueError:
            raise HTTPException(404, "unknown publication command") from None
        if (
            job["run_id"] != target.run_id
            or not is_decision(job["kind"])
            or job["payload"].get("publication") != publication
            or job["payload"].get("bindingRevision") != binding.revision
        ):
            raise HTTPException(404, "unknown publication command")
        return receipt_response(job, meta, await asyncio.to_thread(queue_fields, store, job), contract)
