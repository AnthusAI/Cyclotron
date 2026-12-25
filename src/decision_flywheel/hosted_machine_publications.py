"""Machine routes for standing publication targets (SigV4 service principals, no human session).

``POST /machine/bindings/{binding}/operations`` accepts ``decide``, ``status``, ``report``, ``feedback``, ``primeRubric`` and ``setItemText``.
``GET  /machine/bindings/{binding}/commands/{jobId}`` polls a queued ``decide``.
``POST /machine/decisions`` queues one ``decide`` answering several bindings of a standing target.
``GET  /machine/decisions/{jobId}`` polls it and returns every requested binding's projection.

The binding routes speak the decision contract (``cyclotron-decision/v1``). The publication routes
(``/machine/publications/{publication}/…``) run the same handlers in the publication contract, and
``/machine/decisions`` answers in whichever of the two its request named.

The caller identity comes only from the API Gateway IAM context. Account and run are derived from the
trusted target configuration; the account header must merely select a configured target. A machine
caller can never prime, bootstrap, grant, change settings or reach a non-standing target.
"""

import asyncio
import json
import re
from hashlib import sha256

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .classifier_report import classifier_report
from .decision_kinds import WRITTEN, is_decision
from .hosted_publications import (
    QUEUE_REFUSALS,
    configured_targets,
    envelope,
    is_shared_decision_command,
    queue_fields,
    queue_refusal,
    receipt_response,
    status_snapshot,
    target_for,
)
from .journal import uuid
from .lab_decisions import runtime_reader
from .machine_access import MachineActor, MachineDenied, verified_caller
from .prospectus_accounts import AccountAccessDenied
from .publication_lab import CONTRACT, CONTRACTS, DECISION_CONTRACT, in_contract
from .retraining import read_state
from .standing_publications import validate_item
from .storage_errors import StorageMissing, StorageUncertain

READS = ("status", "report")  # These take no request id and change nothing.
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{8,}")
FEEDBACK_KEYS = {"bindingRevision", "itemId", "itemRevision", "output", "label"}
# Who reviewed: the publication contract's ``editor: {site, subject}``, or the decision contract's caller and reviewer.
REVIEWER_KEYS = {CONTRACT: {"editor"}, DECISION_CONTRACT: {"caller", "reviewer"}}


def check_context_fields(values, target, requested):
    """An item may carry only the context fields of the bindings it is decided for: another publication's context would reach this decision's classifiers' siblings."""
    declared = {b.context_field for b in target.bindings if b.context_field}
    allowed = {b.context_field for b in target.bindings if b.context_field and b.publication_id in requested}
    if set(values) & (declared - allowed):
        raise ValueError("the item carries the context of a publication that is not in this request")


def _text(value, name, *, required=True):
    if not isinstance(value, str) or (required and not value.strip()):
        raise HTTPException(400, f"{name} must be text")
    return value


MAXIMUM_RUBRIC_CHARACTERS = 200_000


def rubric_was_learned(runtime, account, store, run_id, output):
    """Whether the output's live version holds a rubric that did not come from an application: one a retrain wrote.

    Nothing is learned before the first adoption. A live rubric that matches no text the application handed in, the last
    two included, counts as learned: the safe side, since a learned rubric is never replaced."""
    state = read_state(runtime, account, run_id)
    if not state or not state.get("current"):
        return False
    config = store.run(run_id)["config"]
    row = next(row["config"] for row in config["classifiers"] if row["id"] == output)
    try:
        stored = runtime_reader(runtime, account, config["cyclotron_id"], output).observed_state("active")
    except StorageMissing:
        return False
    if not stored:
        return False
    held = json.loads(stored).get("config", {}).get("rubric") or ""
    primed = {"", row.get("seed_rubric") or "", row.get("seed_rubric_replaced") or ""}
    return held not in primed


RECORDERS = ("person", "agent", "automatic")


def _recorded_by(value):
    """Who recorded a label: ``{"kind": "person" | "agent" | "automatic", "agent": optional name}``, and why it was ignored.

    Optional, and never a reason to refuse or drop a label: a missing or malformed value counts the label as recorded
    by an unknown recorder, and a malformed one is named in the response and the log. It only orders which votes are
    explained first.
    """
    if value is None:
        return None, None
    if isinstance(value, dict) and not set(value) - {"kind", "agent"} and value.get("kind") in RECORDERS:
        if "agent" not in value or isinstance(value["agent"], str):
            return value, None
    print(json.dumps({"event": "feedback_recorded_by_ignored", "reason": "malformed recordedBy"}), flush=True)
    return None, "recordedBy was ignored: expected {kind: person|agent|automatic, agent?: text}"


def install_machine_routes(app, runtime):
    def resolve(request, publication):
        try:
            role, session = verified_caller(request.scope, runtime.machine_principals)
        except MachineDenied:
            raise HTTPException(403, "machine access refused") from None
        try:
            account = uuid(request.headers.get("X-Cyclotron-Account"))
        except (ValueError, TypeError):
            raise HTTPException(400, "explicit account pin required") from None
        try:
            target, binding = target_for(runtime, account, publication)
        except AccountAccessDenied:
            raise HTTPException(403, "machine access refused") from None
        if not target.standing:
            raise HTTPException(403, "machine access refused")
        return role, session, account, target, binding

    @app.post("/machine/publications/{publication}/operations")
    async def operation(publication: str, request: Request):
        return await operate(publication, request, CONTRACT)

    @app.post("/machine/bindings/{binding}/operations")
    async def binding_operation(binding: str, request: Request):
        return await operate(binding, request, DECISION_CONTRACT)

    def answer(contract, body, status_code=200):
        body = in_contract(contract, body)
        return body if status_code == 200 else JSONResponse(body, status_code=status_code)

    async def operate(publication, request, contract):
        role, session, account, target, binding = resolve(request, publication)
        content = await request.body()
        try:
            body = json.loads(content)
            name = body["operation"]
            keys = {"contractVersion", "operation", "payload"}
            if name not in READS:
                keys.add("requestId")
            if (
                set(body) != keys
                or body["contractVersion"] != contract
                or name not in ("decide", "feedback", "primeRubric", "setItemText", *READS)
                or not isinstance(body["payload"], dict)
            ):
                raise ValueError()
            if name not in READS and (not isinstance(body["requestId"], str) or not REQUEST_ID.fullmatch(body["requestId"])):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise HTTPException(400, "publication contract with a machine request id required") from None
        payload = body["payload"]
        store = runtime.console(account)
        try:
            run = await asyncio.to_thread(store.run, target.run_id)
        except (ValueError, StorageMissing):
            raise HTTPException(409, "standing run unavailable") from None
        meta = envelope(target, binding, run["config"])
        if name in READS:
            if payload:
                raise HTTPException(400, f"{name} takes an empty payload")
            if meta.get("pendingOutputs"):
                return answer(contract, meta)
            snapshot = await asyncio.to_thread(status_snapshot, store, target, binding, publication)
            if name == "report":
                retraining = await asyncio.to_thread(read_state, runtime, account, target.run_id)
                report = await asyncio.to_thread(classifier_report, store, run, binding, snapshot, retraining)
                return answer(contract, {**meta, **report})
            if snapshot is None:
                raise HTTPException(503, "no verified publication status snapshot yet")
            return answer(contract, snapshot)
        if meta.get("pendingOutputs"):
            raise HTTPException(409, "publication criteria are pending")
        if name == "setItemText":
            return answer(contract, await set_item_text(account, target, binding, run, store, body["requestId"], payload))
        if name == "primeRubric":
            return answer(contract, await prime_rubric(account, target, binding, store, body["requestId"], payload))
        if name == "feedback":
            return answer(
                contract,
                await feedback(role, session, account, target, binding, run, store, body["requestId"], payload, contract),
            )
        if not runtime.config.allow_live:
            raise HTTPException(503, "live publication predictions are disabled")
        if set(payload) != {"bindingRevision", "item"} or payload["bindingRevision"] != binding.revision:
            raise HTTPException(409, "publication binding changed")
        try:
            inputs = [row["config"].get("input_field", "text") for row in run["config"]["classifiers"]]
            item_id, values = validate_item(payload["item"], inputs)
            check_context_fields(values, target, {publication})
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        command = {"publication": publication, "bindingRevision": binding.revision, "item": {"id": item_id, "values": values}}
        actor = MachineActor(
            role, session, account, target.run_id, await asyncio.to_thread(runtime.binding, account, target.run_id)
        )
        try:
            job = await runtime.workspace(account).service.submit_machine_command(
                actor, "machine:" + body["requestId"], WRITTEN, command
            )
        except AccountAccessDenied:
            raise HTTPException(403, "machine access refused") from None
        except QUEUE_REFUSALS as error:
            return queue_refusal(error, meta)
        except ValueError as exc:
            return answer(contract, {**meta, "code": "request_conflict", "message": str(exc)}, 409)
        return answer(contract, {**meta, "jobId": job["id"], "status": job["status"]}, 202)

    async def set_item_text(account, target, binding, run, store, request_id, payload):
        if set(payload) != {"itemId", "text"}:
            raise HTTPException(400, "setItemText payload is exactly itemId and text")
        item_id, text = _text(payload["itemId"], "item id"), _text(payload["text"], "text")
        fields = {row["config"].get("input_field", "text") for row in run["config"]["classifiers"]}
        if len(fields) != 1:
            raise HTTPException(409, "this run's outputs read different text fields")
        try:
            saved = await asyncio.to_thread(store.set_standing_item_text, target.run_id, item_id, fields.pop(), text)
        except StorageUncertain:
            raise HTTPException(503, "text outcome uncertain; retry the same request id") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {
            "contractVersion": CONTRACT,
            "accountId": account,
            "publicationId": binding.publication_id,
            "bindingRevision": binding.revision,
            "operation": "setItemText",
            "status": "saved" if saved["changed"] else "unchanged",
            "requestId": request_id,
            "itemId": item_id,
            "itemRevision": saved["revision"],
        }

    async def prime_rubric(account, target, binding, store, request_id, payload):
        if set(payload) != {"output", "rubric"}:
            raise HTTPException(400, "primeRubric payload is exactly output and rubric")
        output, rubric = _text(payload["output"], "output"), _text(payload["rubric"], "rubric")
        if len(rubric) > MAXIMUM_RUBRIC_CHARACTERS:
            raise HTTPException(400, "rubric is too long")
        if output not in binding.outputs:
            raise HTTPException(403, "output is not part of this publication binding")
        try:
            learned = await asyncio.to_thread(rubric_was_learned, runtime, account, store, target.run_id, output)
            saved = await asyncio.to_thread(store.set_classifier_seed_rubric, target.run_id, output, rubric, learned=learned)
        except StorageUncertain:
            raise HTTPException(503, "rubric outcome uncertain; retry the same request id") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {
            "contractVersion": CONTRACT,
            "accountId": account,
            "publicationId": binding.publication_id,
            "bindingRevision": binding.revision,
            "operation": "primeRubric",
            "status": "saved" if saved["changed"] else "unchanged",
            "outcome": saved["outcome"],
            "liveDecisionsChanged": False,
            "requestId": request_id,
            "output": output,
            "revision": saved["revision"],
        }

    async def feedback(role, session, account, target, binding, run, store, request_id, payload, contract):
        try:
            fields = FEEDBACK_KEYS | REVIEWER_KEYS[contract]
            optional = {"comment", "recordedBy"}
            if not (fields <= set(payload) <= fields | optional):
                raise HTTPException(400, "feedback payload fields are fixed")
            recorded_by, recorded_by_warning = _recorded_by(payload.get("recordedBy"))
            if payload["bindingRevision"] != binding.revision:
                raise HTTPException(409, "publication binding changed")
            if contract == DECISION_CONTRACT:
                site, subject = _text(payload["caller"], "caller"), _text(payload["reviewer"], "reviewer")
            else:
                editor = payload["editor"]
                if not isinstance(editor, dict) or set(editor) != {"site", "subject"}:
                    raise HTTPException(400, "asserted editor requires site and subject")
                site, subject = _text(editor["site"], "editor site"), _text(editor["subject"], "editor subject")
            item_id = _text(payload["itemId"], "item id")
            output, label = _text(payload["output"], "output"), _text(payload["label"], "label")
            comment = _text(payload.get("comment", ""), "comment", required=False)
            revision = payload["itemRevision"]
            if type(revision) is not int or revision < 1:
                raise HTTPException(400, "item revision must be a positive integer")
            if output not in binding.outputs:
                raise HTTPException(403, "output is not part of this publication binding")
            classifier = next((c for c in run["config"]["classifiers"] if c["id"] == output), None)
            if classifier is None:
                raise HTTPException(409, "publication output has no runnable classifier")
            event = {
                "kind": "publication-machine-feedback",
                "publicationId": binding.publication_id,
                "bindingRevision": binding.revision,
                "output": output,
                "itemId": item_id,
                "itemRevision": revision,
                "label": label,
                "comment": comment,
                "classifierId": output,
                "classifierRevision": classifier["revision"],
                "machine": {"principal": role, "session": session},
                # Stored under Papyrus's field names whichever contract the caller spoke; history keeps one shape.
                "editor": {"site": site, "subject": subject, "asserted": True},
                **({"recordedBy": recorded_by} if recorded_by else {}),
                "requestId": request_id,
            }
            identity = "machine-feedback:" + sha256(f"{target.run_id}:{request_id}".encode()).hexdigest()
            vote = await asyncio.to_thread(
                store.record_machine_feedback,
                target.run_id,
                output,
                classifier["revision"],
                item_id,
                revision,
                label,
                comment,
                identity,
                event,
            )
        except StorageUncertain:
            raise HTTPException(503, "feedback outcome uncertain; retry the same request id") from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {
            "contractVersion": CONTRACT,
            "accountId": account,
            "publicationId": binding.publication_id,
            "bindingRevision": binding.revision,
            "operation": "feedback",
            "status": "recorded",
            "requestId": request_id,
            "output": output,
            "itemId": item_id,
            "itemRevision": revision,
            "label": vote["label"],
            "recordedAs": "human-label",
            **({"warning": recorded_by_warning} if recorded_by_warning else {}),
            "asserted": {"machine": role, "caller": site, "reviewer": subject}
            if contract == DECISION_CONTRACT
            else {"machine": role, "editor": {"site": site, "subject": subject}},
        }

    @app.get("/machine/publications/{publication}/commands/{job_id}")
    async def receipt(publication: str, job_id: str, request: Request):
        return await poll(publication, job_id, request, CONTRACT)

    @app.get("/machine/bindings/{binding}/commands/{job_id}")
    async def binding_receipt(binding: str, job_id: str, request: Request):
        return await poll(binding, job_id, request, DECISION_CONTRACT)

    async def poll(publication, job_id, request, contract):
        _, _, account, target, binding = resolve(request, publication)
        store = runtime.console(account)
        try:
            uuid(job_id)
            job, actor = await asyncio.to_thread(store.command_envelope, job_id)
            run = await asyncio.to_thread(store.run, target.run_id)
        except (ValueError, StorageMissing):
            raise HTTPException(404, "unknown publication command") from None
        if (
            not isinstance(actor, MachineActor)
            or job["run_id"] != target.run_id
            or not is_decision(job["kind"])
            or job["payload"].get("publication") != publication
            or job["payload"].get("bindingRevision") != binding.revision
        ):
            raise HTTPException(404, "unknown publication command")
        return receipt_response(
            job, envelope(target, binding, run["config"]), await asyncio.to_thread(queue_fields, store, job), contract
        )

    def resolve_account(request):
        try:
            role, session = verified_caller(request.scope, runtime.machine_principals)
        except MachineDenied:
            raise HTTPException(403, "machine access refused") from None
        try:
            account = uuid(request.headers.get("X-Cyclotron-Account"))
        except (ValueError, TypeError):
            raise HTTPException(400, "explicit account pin required") from None
        return role, session, account

    def decisions_meta(account, target, bindings, contract):
        return {"contractVersion": contract, "accountId": account, "runId": target.run_id, "bindings": bindings}

    @app.post("/machine/decisions")
    async def decisions(request: Request):
        role, session, account = resolve_account(request)
        content = await request.body()
        try:
            body = json.loads(content)
            payload = body["payload"]
            if (
                set(body) != {"contractVersion", "requestId", "payload"}
                or body["contractVersion"] not in CONTRACTS
                or not isinstance(body["requestId"], str)
                or not REQUEST_ID.fullmatch(body["requestId"])
                or not isinstance(payload, dict)
                or set(payload) != {"bindings", "item"}
                or not isinstance(payload["bindings"], dict)
                or not payload["bindings"]
                or any(not isinstance(k, str) or not isinstance(v, str) for k, v in payload["bindings"].items())
            ):
                raise ValueError()
        except (ValueError, TypeError, KeyError):
            raise HTTPException(400, "publication contract with a machine request id required") from None
        bindings, contract = payload["bindings"], body["contractVersion"]
        standing = [t for t in configured_targets(runtime) if t.account_id == account and t.standing]
        if not standing:
            raise HTTPException(403, "machine access refused")
        target = next((t for t in standing if set(bindings) <= {b.publication_id for b in t.bindings}), None)
        if target is None:
            raise HTTPException(409, "publication binding changed")
        known = {b.publication_id: b for b in target.bindings}
        store = runtime.console(account)
        try:
            run = await asyncio.to_thread(store.run, target.run_id)
        except (ValueError, StorageMissing):
            raise HTTPException(409, "standing run unavailable") from None
        if any(known[name].revision != revision for name, revision in bindings.items()):
            raise HTTPException(409, "publication binding changed")
        meta = decisions_meta(account, target, bindings, contract)
        if any(set(known[name].outputs) & set(target.pending_outputs) for name in bindings):
            raise HTTPException(409, "publication criteria are pending")
        if not runtime.config.allow_live:
            raise HTTPException(503, "live publication predictions are disabled")
        for name in bindings:
            envelope(target, known[name], run["config"])
        try:
            inputs = [row["config"].get("input_field", "text") for row in run["config"]["classifiers"]]
            item_id, values = validate_item(payload["item"], inputs)
            check_context_fields(values, target, set(bindings))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        command = {"bindings": bindings, "item": {"id": item_id, "values": values}}
        if contract == DECISION_CONTRACT:
            command["contractVersion"] = contract  # The receipt and its doorbell answer in it.
        actor = MachineActor(
            role, session, account, target.run_id, await asyncio.to_thread(runtime.binding, account, target.run_id)
        )
        try:
            job = await runtime.workspace(account).service.submit_machine_command(
                actor, "machine:" + body["requestId"], WRITTEN, command
            )
        except AccountAccessDenied:
            raise HTTPException(403, "machine access refused") from None
        except QUEUE_REFUSALS as error:
            return queue_refusal(error, meta)
        except ValueError as exc:
            return answer(contract, {**meta, "code": "request_conflict", "message": str(exc)}, 409)
        return answer(contract, {**meta, "jobId": job["id"], "status": job["status"]}, 202)

    @app.get("/machine/decisions/{job_id}")
    async def decisions_receipt(job_id: str, request: Request):
        _, _, account = resolve_account(request)
        store = runtime.console(account)
        try:
            uuid(job_id)
            job, actor = await asyncio.to_thread(store.command_envelope, job_id)
        except (ValueError, StorageMissing):
            raise HTTPException(404, "unknown publication decision") from None
        payload = job["payload"]
        target = next((t for t in configured_targets(runtime) if t.account_id == account and t.run_id == job["run_id"]), None)
        if (
            target is None
            or not target.standing
            or not isinstance(actor, MachineActor)
            or not is_shared_decision_command(job["kind"], payload)
        ):
            raise HTTPException(404, "unknown publication decision")
        contract = payload.get("contractVersion", CONTRACT)
        meta = decisions_meta(account, target, payload["bindings"], contract)
        if job["status"] == "completed":
            return in_contract(
                contract,
                {
                    "contractVersion": CONTRACT,
                    "accountId": account,
                    "runId": target.run_id,
                    "jobId": job["id"],
                    **job["result"]["response"],
                },
            )
        return receipt_response(job, meta, await asyncio.to_thread(queue_fields, store, job), contract)
