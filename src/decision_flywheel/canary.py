"""A synthetic decision on its own standing run, sent on a schedule to prove that decisions still complete.

It takes the same queue, worker and provider path as a caller's decision. Its run holds no votes, and its
receipts ring no doorbell. An alarm watches the metric written for each completed receipt.
"""

from __future__ import annotations

import asyncio
import json
import time

from .decision_kinds import WRITTEN
from .machine_access import MachineActor
from .standing_publications import validate_item

CANARY_EVENT = "canary"
CANARY_SESSION = "cyclotron-canary"
CANARY_INTERVAL_SECONDS = 900


def canary_target(targets, binding_id):
    matches = [
        target
        for target in targets
        if target.standing and any(binding.publication_id == binding_id for binding in target.bindings)
    ]
    if len(matches) != 1 or len(matches[0].bindings) != 1:
        raise ValueError("the canary needs a standing run of its own, with the canary binding as that run's only binding")
    return matches[0]


async def submit_canary_decision(runtime, binding_id, *, now=None):
    from .hosted_publications import configured_targets, envelope

    target = canary_target(configured_targets(runtime), binding_id)
    binding = target.bindings[0]
    if not runtime.machine_principals:
        raise ValueError("the canary needs a configured machine principal")
    slot = int((time.time() if now is None else now) // CANARY_INTERVAL_SECONDS)
    run = await asyncio.to_thread(runtime.console(target.account_id).run, target.run_id)
    envelope(target, binding, run["config"])
    input_fields = [row["config"].get("input_field", "text") for row in run["config"]["classifiers"]]
    text = f"Canary check {slot}. This synthetic item only tests that a decision still completes."
    item_id, values = validate_item({"id": f"canary-{slot}", "values": dict.fromkeys(input_fields, text)}, input_fields)
    actor = MachineActor(
        runtime.machine_principals[0],
        CANARY_SESSION,
        target.account_id,
        target.run_id,
        await asyncio.to_thread(runtime.binding, target.account_id, target.run_id),
    )
    command = {"bindings": {binding_id: binding.revision}, "item": {"id": item_id, "values": values}}
    return await runtime.workspace(target.account_id).service.submit_machine_command(
        actor, f"machine:canary-{slot}", WRITTEN, command
    )


def is_canary(actor):
    return isinstance(actor, MachineActor) and actor.session == CANARY_SESSION


def canary_receipt_metric():
    """One log line CloudWatch reads as a metric (embedded metric format)."""
    return json.dumps(
        {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {"Namespace": "Cyclotron/Lab", "Dimensions": [[]], "Metrics": [{"Name": "CanaryReceipts", "Unit": "Count"}]}
                ],
            },
            "CanaryReceipts": 1,
        }
    )
