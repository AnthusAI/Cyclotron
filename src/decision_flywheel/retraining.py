"""Standing runs retrain themselves: notice when votes are worth it, learn in a Fargate task, adopt through the queue.

The worker's scheduled check reads only the votes that arrived since it last looked and starts a task when a site is
due. The task learns away from the live store, so decisions keep flowing, then queues one data-only job that makes the
result live. The state beside the run records what was learned from, so a vote counts once and a change counts again.
Nothing here depends on anything outside this account's cloud.
"""

import asyncio
import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from .bounded_answers import concurrency_from, widen_default_executor
from .decision_kinds import WRITTEN, is_decision
from .embedded_cyclotron import ClassifierSpec, CyclotronDefinition
from .iteration_learning import IterationPlan, learn_iteration
from .iteration_transfer import CURRENT_ITERATION
from .journal import encode
from .lab_decisions import runtime_reader
from .machine_access import MachineActor
from .optimizer_agent import OptimizerAgent
from .retrain_trigger import STARTING_REQUIREMENT, LiveDecision, next_requirement, retrain_due
from .retraining_held_out import (
    held_item_ids,
    held_out_action_from,
    held_out_votes,
    main_held_out,
    outside_held_out,
    vote_identity,
)
from .retraining_limits import (
    estimate_decision_cost,
    final_refit_from,
    hours_since_the_last_task,
    maximum_dollars_from,
    minimum_hours_between_from,
    minimum_new_disagreements_from,
    optimizer_trials_from,
    refuse_when_over_the_cap,
    report_only_from,
    run_seconds_from,
    together_from,
)
from .retraining_root_cause import root_causes_for_due_outputs
from .retraining_spend import MeteredChatTransport, MeteredDecisionModel, SpendLedger
from .rubric_elements import propose_rubric_elements
from .sibling_rule import sibling_rule_from
from .storage_errors import StorageConflict
from .unvoted_guard import choose_unvoted_items, unvoted_guard_from
from .vote_examples import Vote

CHECK_EVENT = "retraining-check"
OPTIMIZER_MODEL = "gpt-6-luna"
MODEL_CALL_SECONDS = 120
OPTIMIZER_CALL_SECONDS = 300  # The HTTP client's limit on each wait for the provider; it does not bound a whole call.
OPTIMIZER_DEADLINE_SECONDS = 1200  # One optimizer request, wall clock, however the provider or the network behaves.
RUN_SECONDS = 4 * 3600  # The whole task. Past it the task records a failure and exits, so none can sit silent for hours.
FAILURE_RECORD_SECONDS = 120  # What the deadline allows the failure's own recording before the process exits anyway.
RETRY_AFTER_SECONDS = 900
MAX_RETRY_AFTER_SECONDS = 86400  # A failing task is tried again at least daily, so a fix that lands is picked up within a day.
LOOKUP_SECONDS = 600  # Of a check's 900. The next check carries on from where this one stopped.
LOOKUP_SAVE_EVERY = 500
FEEDBACK = "publication-machine-feedback"


def empty_state():
    return {
        "schema": "cyclotron-retraining/v1",
        "cursor": 0,
        "votes": {},
        "lookup": None,
        "seen": {},
        "requirement": {},
        "claimed": {},
        "current": None,
        "pending": None,
        "started": None,
        "failures": 0,
        "history": [],
    }


def read_state(runtime, account_id, run_id):
    """The run's state for reading, or None before its first check. Creates nothing."""
    journal = runtime.journal(account_id, "optimizer", "retraining-" + run_id)
    return journal.read().value if journal.exists() else None


class RetrainingState:
    """One run's retraining state: a small journal in the optimizer domain, written with compare-and-set."""

    def __init__(self, runtime, account_id, run_id):
        self.journal = runtime.journal(account_id, "optimizer", "retraining-" + run_id)

    def read(self):
        if not self.journal.exists():
            self.journal.initialize(empty_state())
        return self.journal.read()

    def change(self, apply):
        record = self.read()
        value = json.loads(encode(record.value))
        apply(value)
        try:
            return self.journal.commit(record, value).value
        except StorageConflict:
            return self.change(apply)


def refresh_votes(store, run_id, list_id, state):
    """Bring the state up to the run's events: each voted item's current label, explanation and live decision."""
    touched, recorders, cursor = {}, {}, state["cursor"]
    while True:
        rows = store.events(run_id, after=cursor, limit=1000)
        if not rows:
            break
        for row in rows:
            cursor = max(cursor, row["sequence"])
            payload = row.get("payload") or {}
            if payload.get("kind") == FEEDBACK:
                touched[(payload["output"], payload["itemId"])] = payload["itemRevision"]
                recorders[(payload["output"], payload["itemId"])] = (payload.get("recordedBy") or {}).get("kind")
    state["cursor"] = cursor
    for (output, item_id), revision in touched.items():
        current = [row for row in store.item_labels(list_id, item_id, revision) if row["classifier_id"] == output]
        votes = state["votes"].setdefault(output, {})
        if not current:
            votes.pop(item_id, None)
            continue
        latest = max(current, key=lambda row: row["sequence"])
        known = votes.get(item_id, {})
        same_revision = known.get("revision") == revision
        decided = None
        for result in store.item_results(list_id, item_id, revision):  # newest run first
            decided = result["payload"]["classifiers"].get(output)
            if decided is not None:
                break
        votes[item_id] = {
            "revision": revision,
            "label": latest["label"],
            "comment": latest["comment"] or "",
            "recordedBy": recorders[(output, item_id)] if (output, item_id) in recorders else known.get("recordedBy"),
            "decided": decided or (known.get("decided") if same_revision else None),
            "lookedUp": same_revision and known.get("lookedUp", False),
        }
    return state


def job_decisions(response):
    """One finished decision job's item revision, when it recorded one, and each output's decision."""
    rows = list(response["publications"].values()) if response.get("publications") else [response]
    source = next((row["source"] for row in rows if row.get("source")), {})
    decisions = {
        output: {"label": decided["label"], "confidence": decided.get("confidence")}
        for row in rows
        for output, decided in (row.get("decision") or {}).get("classifiers", {}).items()
    }
    return source.get("revision"), decisions


def look_up_older_decisions(store, run_id, state, *, deadline=None, clock=time.monotonic):
    """Find the decisions behind votes on items decided before decisions were filed by item, in the run's job records.

    The walk goes from the newest job to the oldest, so an item's first decision is the one that stands, as it does
    when filed. Progress is saved along the way, and a check that runs out of time leaves the next one to carry on.
    """
    current = state.read().value
    lookup = current["lookup"]
    if lookup is None:
        items = sorted(
            {
                item_id
                for rows in current["votes"].values()
                for item_id, row in rows.items()
                if not row["decided"] and not row["lookedUp"]
            }
        )
        if not items:
            return
        lookup = {"items": items, "position": store.run_job_count(run_id)}
    wanted, position, found = set(lookup["items"]), lookup["position"], {}

    def save(finished):
        def apply(value):
            for output, rows in value["votes"].items():
                for item_id, row in rows.items():
                    if item_id not in wanted:
                        continue
                    decided = found.get((item_id, row["revision"]), {}).get(output) or found.get((item_id, None), {}).get(output)
                    row["decided"] = decided or row["decided"]
                    row["lookedUp"] = row["lookedUp"] or finished
            value["lookup"] = None if finished else {"items": lookup["items"], "position": position}

        state.change(apply)

    while position > 0 and (deadline is None or clock() < deadline):
        job = store.run_job_at(run_id, position, results=False)
        position -= 1
        item_id = (job["payload"].get("item") or {}).get("id")
        if item_id in wanted and job["status"] == "completed" and is_decision(job["kind"]):
            revision, decisions = job_decisions((store.job_result(job["id"]) or {}).get("response") or {})
            found.setdefault((item_id, revision), {}).update(decisions)
        if position % LOOKUP_SAVE_EVERY == 0:
            save(False)
    save(position == 0)


def due_outputs(state, minimum_disagreements=None):
    """Every output's trigger decision, from the votes in the state."""
    decisions = {}
    for output, all_rows in state["votes"].items():
        held = held_item_ids(state, output)
        rows = {item_id: row for item_id, row in all_rows.items() if item_id not in held}
        votes = [Vote(output, item_id, {}, row["label"], row["comment"]) for item_id, row in rows.items()]
        live = {
            item_id: LiveDecision(row["decided"]["label"], row["decided"].get("confidence"))
            for item_id, row in rows.items()
            if row["decided"]
        }
        decisions[output] = retrain_due(
            votes,
            live,
            seen=state["seen"].get(output, {}),
            requirement=state["requirement"].get(output, STARTING_REQUIREMENT),
            claimed_accuracy=state["claimed"].get(output),
            minimum_disagreements=minimum_new_disagreements_from(os.environ)
            if minimum_disagreements is None
            else minimum_disagreements,
        )
    return decisions


def settle_adoption(store, state, now):
    """Move a finished adoption into the state: what it learned from no longer counts as new, and the bar adapts."""
    pending = state["pending"]
    if pending is None or pending["jobId"] is None:
        return
    job = store.command_envelope(pending["jobId"])[0]
    if job["status"] not in ("completed", "failed", "interrupted"):
        return
    state["pending"] = None
    state["history"].append({**pending["summary"], "adoption": job["status"], "at": datetime.now(timezone.utc).isoformat()})
    if job["status"] != "completed":
        # Learning was paid for and did not land, so the next attempt waits like a failed task's.
        state["failures"] += 1
        state["started"] = now
        return
    state["current"] = pending["iteration"]
    for output, row in pending["learned"].items():
        state["seen"][output] = row["seen"]
        state["claimed"][output] = row["claimed"]
        gain = row["candidateRight"] - row["incomingRight"]
        state["requirement"][output] = next_requirement(state["requirement"].get(output, STARTING_REQUIREMENT), gain)


def may_start(state, now):
    """One task at a time, with nothing awaiting adoption, and a failed task's retry spaced further apart each time, up to a day.

    Without the day, eleven failures (the cause fixed in a later release) put the next try three weeks out and the run never retrained."""
    if state["pending"] is not None:
        return False
    hours_since = hours_since_the_last_task(state, now)
    if hours_since is not None and hours_since < minimum_hours_between_from(os.environ):
        return False
    wait = min(RETRY_AFTER_SECONDS * 2 ** min(state["failures"], 32), MAX_RETRY_AFTER_SECONDS)
    return state["started"] is None or now >= state["started"] + wait


def check_run(runtime, target, ecs, settings, *, now=None, deadline=None):
    """One standing run's scheduled check. Paid work happens only in the task it may start."""
    now = time.time() if now is None else now
    store = runtime.console(target.account_id)
    config = store.run(target.run_id)["config"]
    state = RetrainingState(runtime, target.account_id, target.run_id)
    held = state.read().value["pending"]
    if held is not None and held["jobId"] is None:
        # The task stopped between storing its result and queueing it. Queueing again finds the same job.
        job = submit_adoption(runtime, target, held["iteration"], principal=settings["principal"])
        state.change(lambda value: value["pending"].update(jobId=job["id"]))
    current = state.change(
        lambda value: (refresh_votes(store, target.run_id, config["item_list_id"], value), settle_adoption(store, value, now))
    )
    look_up_older_decisions(store, target.run_id, state, deadline=deadline)
    current = state.read().value
    decisions = due_outputs(current)
    due = sorted(output for output, row in decisions.items() if row["due"])
    if current["lookup"] is not None:  # The first retrain should see every older mistake, not the ones found so far.
        return {"due": due, "started": False, "outputs": decisions, "lookingUpOlderDecisions": True}
    if not due or not may_start(current, now):
        return {"due": due, "started": False, "outputs": decisions}
    running = ecs.list_tasks(cluster=settings["cluster"], startedBy=target.run_id, desiredStatus="RUNNING")["taskArns"]
    if running:
        return {"due": due, "started": False, "outputs": decisions}

    def started(value):
        if value["started"] is not None:
            value["failures"] += 1  # A task that finishes clears this; one still marked here never finished.
        value["started"] = now

    state.change(started)
    ecs.run_task(
        cluster=settings["cluster"],
        taskDefinition=settings["task_definition"],
        launchType="FARGATE",
        startedBy=target.run_id,
        networkConfiguration={"awsvpcConfiguration": {"subnets": settings["subnets"], "assignPublicIp": "ENABLED"}},
        overrides={
            "containerOverrides": [
                {
                    "name": "retraining",
                    "environment": [
                        {"name": "CYCLOTRON_RETRAIN_ACCOUNT", "value": target.account_id},
                        {"name": "CYCLOTRON_RETRAIN_RUN", "value": target.run_id},
                    ],
                }
            ]
        },
    )
    print(json.dumps({"event": "retraining_started", "run": target.run_id, "due": due}))
    return {"due": due, "started": True, "outputs": decisions}


def check_all(runtime, ecs, settings):
    from .hosted_publications import configured_targets

    deadline = time.monotonic() + LOOKUP_SECONDS
    return {
        target.run_id: check_run(runtime, target, ecs, settings, deadline=deadline)
        for target in configured_targets(runtime)
        if target.standing
    }


def settings_from_environment(environment):
    return {
        "cluster": environment["CYCLOTRON_RETRAIN_CLUSTER"],
        "task_definition": environment["CYCLOTRON_RETRAIN_TASK_DEFINITION"],
        "subnets": environment["CYCLOTRON_RETRAIN_SUBNETS"].split(","),
        "principal": environment["CYCLOTRON_RETRAIN_ROLE_ARN"],
    }


class Deadlined:
    """A decision model whose calls cannot hang: a dead connection fails the task instead of holding it open for hours."""

    def __init__(self, model, seconds):
        self._model, self._seconds, self.requests = model, seconds, 0

    def __getattr__(self, name):
        return getattr(self._model, name)

    async def classify_many(self, *args, **kwargs):
        return await self._within(self._model.classify_many, args, kwargs)

    async def classify(self, *args, **kwargs):
        return await self._within(self._model.classify, args, kwargs)

    async def _within(self, call, args, kwargs):
        self.requests += 1
        try:
            async with asyncio.timeout(self._seconds):
                return await call(*args, **kwargs)
        except Exception as error:
            # The engine records the type in a local store that the task discards, and re-raises without it.
            row = {"event": "retraining_decision_failed", "error_type": type(error).__name__}
            for name in ("status", "status_code"):
                value = getattr(error, name, None)
                if type(value) is int:
                    row[name] = value
            print(json.dumps(row), flush=True)
            raise


def definition_of(config):
    """The same definition the worker opens for this run."""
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
    return CyclotronDefinition(config["cyclotron_id"], tuple(specs), seed=config["seed"]), rubrics


def primed_rubrics_of(config):
    """Each output's rubric text as its application last handed it in: the starting rubric, or a hint once one was learned."""
    texts = {}
    for row in config["classifiers"]:
        text = row["config"].get("rubric_hint") or row["config"].get("seed_rubric")
        if str(text or "").strip():
            texts[row["id"]] = text
    return texts


def rubric_hints_of(config):
    """Each output's hint: rubric text handed in after a rubric had been learned, which replaces nothing."""
    return {
        row["id"]: row["config"]["rubric_hint"]
        for row in config["classifiers"]
        if str(row["config"].get("rubric_hint") or "").strip()
    }


MOST_CAUSES_OFFERED_FOR_ELEMENTS = 8


def causes_of_error_for(root_causes, output):
    """One sentence for each of an output's most common causes of error, or none when the step did not run for it."""
    topics = (root_causes or {}).get(output, {}).get("topics", [])
    ranked = sorted(topics, key=lambda topic: -topic["count"])[:MOST_CAUSES_OFFERED_FOR_ELEMENTS]
    return tuple(f"{topic['label']}: {topic['cause']}" for topic in ranked)


async def rubric_elements_for_due_outputs(root_cause, due, rubrics, live, root_causes=None):
    """Elements proposed from each due output's primed rubric and its causes of error, and a record of what was proposed or refused."""
    elements, record = {}, {}
    for output in due:
        rubric = rubrics.get(output)
        if not rubric:
            record[output] = {"status": "skipped", "reason": "no rubric handed in"}
            continue
        if root_cause is None:
            record[output] = {"status": "skipped", "reason": "no language model configured"}
            continue
        current = [SimpleNamespace(**task) for task in (live.get(output, {}).get("config", {}).get("tasks") or [])]
        try:
            accepted, refused = await propose_rubric_elements(
                root_cause.transport, rubric, current, causes_of_error_for(root_causes, output)
            )
        except Exception as error:
            print(json.dumps({"event": "rubric_elements_failed", "type": type(error).__name__}), flush=True)
            record[output] = {"status": "failed", "type": type(error).__name__}
            continue
        elements[output] = accepted
        record[output] = {"status": "proposed", "accepted": [e.name for e in accepted], "refused": refused}
    return elements, record


def rules_of(definition, rubrics, live, hints=None):
    """What each classifier's rules say, for the language model that explains its errors: the question and rubric."""
    rules = {}
    for spec in definition.classifiers:
        rubric = live.get(spec.id, {}).get("config", {}).get("rubric") or rubrics.get(spec.id, "")
        parts = [
            ("Question", spec.task.instructions),
            ("Rubric", rubric),
            ("Hint from the application", (hints or {}).get(spec.id, "")),
        ]
        rules[spec.id] = "\n\n".join(f"{name}: {text}" for name, text in parts if str(text).strip())
    return rules


def without_near_empty_items(votes, definition, minimum_text_characters):
    """The votes whose item holds at least the given amount of text, and how many each output lost.

    An item filed as a title and little else is judged on that title by the live version, while its editor judged the
    whole story: its vote then teaches the wrong thing. A minimum of zero leaves every vote in.
    """
    if not minimum_text_characters:
        return votes, {}
    input_fields = {spec.id: spec.task.input_field for spec in definition.classifiers}
    kept, skipped = {}, {}
    for output, rows in votes.items():
        field = input_fields.get(output, "text")
        kept[output] = tuple(row for row in rows if len(str(row.values.get(field, "")).strip()) >= minimum_text_characters)
        skipped[output] = len(rows) - len(kept[output])
    return kept, skipped


def live_store(runtime, account_id, config):
    """What the live store decides with, read without taking ownership: examples, current iteration, each output's version."""
    name = "publication-" + sha256(config["cyclotron_id"].encode()).hexdigest()
    meta = runtime.journal(account_id, "workspace", name).read().value["data"]["meta"]
    versions = {}
    for row in config["classifiers"]:
        stored = runtime_reader(runtime, account_id, config["cyclotron_id"], row["id"]).observed_state("active")
        if stored:
            versions[row["id"]] = json.loads(stored)
    return json.loads(meta.get("priming_examples") or "{}"), meta.get(CURRENT_ITERATION), versions


VOTE_LOAD_WORKERS = 16


def full_votes(store, list_id, state, workers=VOTE_LOAD_WORKERS, newer_text_counts=None):
    """Every voted item's content. One read per vote, so they are read several at a time: thousands of reads in turn took
    ten minutes of a retraining task before any decision was made."""
    wanted = [(output, item_id, row) for output, rows in state["votes"].items() for item_id, row in rows.items()]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        contents = list(pool.map(lambda entry: _values(store, list_id, entry[1], entry[2]["revision"]), wanted))
    votes = {output: [] for output in state["votes"]}
    for (output, item_id, row), (content, used_newer_text) in zip(wanted, contents):
        if newer_text_counts is not None and used_newer_text:
            newer_text_counts[output] = newer_text_counts.get(output, 0) + 1
        votes[output].append(Vote(output, item_id, content, row["label"], row["comment"], row.get("recordedBy")))
    return {output: tuple(rows) for output, rows in votes.items()}


def _values(store, list_id, item_id, revision):
    """A vote's item content, at the newest revision the item has, and whether that is newer than the one voted on.

    The vote stays attached to the revision it was cast on; only the text the retrain reads moves forward, so text
    captured after the vote is what the model is shown.
    """
    latest_content = getattr(store, "latest_item_content", None)
    latest = latest_content(list_id, item_id) if latest_content else None
    if latest is not None and latest["revision"] > revision:
        return latest["values"], True
    values = store.item_revision(list_id, item_id, revision)
    return values.get("values", values), False


def unvoted_items_for(store, config, votes, definition, guard):
    """The recent items nobody voted on that both versions decide, or none when the guard is off."""
    if guard is None or not guard.sample_size:
        return ()
    voted = {vote.item_id for rows in votes.values() for vote in rows}
    return choose_unvoted_items(store.snapshot_items(config["item_list_id"]), voted, guard.sample_size, definition.seed)


def learned_summary(result, votes):
    return {
        output: {
            "seen": {vote.item_id: vote.label for vote in votes[output]},
            "claimed": _accuracy(row["acceptance"]),
            "candidateRight": row["acceptance"]["candidateRight"],
            "incomingRight": row["acceptance"]["incomingRight"],
        }
        for output, row in result["report"].items()
        if row["acceptance"]["accepted"]
    }


def _accuracy(acceptance):
    compared = acceptance["compared"]
    return None if not compared else acceptance.get("candidateAgreed", 0) / compared


def store_iteration(runtime, target, record):
    """Keep the record, content-addressed, and return the reference a queued adoption names."""
    reference = runtime.journal(target.account_id, "optimizer", "retraining").payloads.put(encode(record))
    return {"id": record["id"], "digest": reference.digest, "length": reference.length}


def submit_adoption(runtime, target, iteration, *, principal):
    """Queue the job that makes an iteration live, in its place among the run's decisions. Repeating finds the same job.

    The scheduled sweep starts it when it reaches the head of the queue.
    """
    binding = target.bindings[0]
    actor = MachineActor(
        principal, "retraining", target.account_id, target.run_id, runtime.binding(target.account_id, target.run_id)
    )
    command = {"publication": binding.publication_id, "bindingRevision": binding.revision, "iteration": iteration}
    store = runtime.console(target.account_id)
    return store.enqueue_authorized_command(target.run_id, "retrain:" + iteration["id"], WRITTEN, command, actor)


def retrain(
    runtime,
    target,
    *,
    model,
    optimizer,
    principal,
    directory,
    transport=None,
    root_cause=None,
    root_cause_skipped_reason="not configured",
    only_outputs=None,
    maximum_requests=None,
    maximum_votes_per_output=None,
    minimum_text_characters=0,
    maximum_dollars=None,
    progress_keeper=None,
    unvoted_guard=None,
    report_only=False,
    sibling_rule=None,
    optimizer_trials=True,
    together=False,
    final_refit=True,
    read_live_store=live_store,
):
    """One task's whole job. Writes the result to the state, including when nothing was accepted."""
    store = runtime.console(target.account_id)
    config = store.run(target.run_id)["config"]
    if together and optimizer_trials:
        raise ValueError("teaching every output together needs the optimizer trials off")
    state = RetrainingState(runtime, target.account_id, target.run_id)
    current = state.read().value
    decisions = due_outputs(current)
    due = tuple(
        sorted(output for output, row in decisions.items() if row["due"] and (only_outputs is None or output in only_outputs))
    )
    definition, rubrics = definition_of(config)
    votes_with_newer_text = {}
    votes, near_empty_votes_skipped = without_near_empty_items(
        full_votes(store, config["item_list_id"], current, newer_text_counts=votes_with_newer_text),
        definition,
        minimum_text_characters,
    )
    held_out = held_out_votes(store, config["item_list_id"], current)
    tasks = {spec.id: spec.task for spec in definition.classifiers}
    voted = votes
    votes = {output: outside_held_out(rows, held_out.get(output), tasks[output], vote_identity) for output, rows in voted.items()}
    if near_empty_votes_skipped or held_out:
        due = tuple(output for output in due if votes.get(output))
    unvoted = unvoted_items_for(store, config, voted, definition, unvoted_guard)
    cost_estimate = estimate_decision_cost(
        due,
        votes,
        maximum_votes_per_output,
        len(unvoted),
        optimizer_trials,
        together,
        final_refit,
        {output: len(rows) for output, rows in held_out.items() if output in due},
    )
    print(
        json.dumps({"event": "retraining_estimate", "due": list(due), **cost_estimate, "maximumDollars": maximum_dollars}),
        flush=True,
    )
    refuse_when_over_the_cap(cost_estimate, maximum_dollars)
    ledger = SpendLedger(maximum_dollars)
    model_within_the_cap = MeteredDecisionModel(model, ledger)
    if optimizer is not None:
        optimizer.complete = MeteredChatTransport(optimizer.complete, ledger)
    if root_cause is not None:
        root_cause.keep_within(ledger)
    priming, parent, live = read_live_store(runtime, target.account_id, config)

    async def root_causes_then_learn():
        widen_default_executor(asyncio.get_running_loop(), concurrency_from(os.environ))
        # One event loop for both: the provider's asynchronous client keeps connections bound to the loop that opened
        # them, and a second asyncio.run would find them closed.
        if root_cause is None:
            root_causes = {}
            root_cause_record = {output: {"status": "skipped", "reason": root_cause_skipped_reason} for output in due}
        else:
            root_causes, root_cause_record = await root_causes_for_due_outputs(
                root_cause,
                due,
                votes,
                current["votes"],
                {s.id: s for s in definition.classifiers},
                definition.seed,
                maximum_votes_per_output,
                rules_of(definition, rubrics, live, rubric_hints_of(config)),
            )
        rubric_elements, rubric_record = await rubric_elements_for_due_outputs(
            root_cause, due, primed_rubrics_of(config), live, root_causes
        )
        plan = IterationPlan(
            identity=str(uuid4()),
            definition=definition,
            rubrics=rubrics,
            priming=priming,
            votes={spec.id: votes.get(spec.id, ()) for spec in definition.classifiers},
            due=due,
            parent=parent,
            live=live,
            root_causes=root_causes,
            rubric_elements=rubric_elements,
            maximum_votes_per_output=maximum_votes_per_output,
            unvoted=unvoted,
            unvoted_guard=unvoted_guard,
            sibling_rule=sibling_rule,
            optimizer_trials=optimizer_trials,
            together=together,
            final_refit=final_refit,
            held_out=held_out,
        )
        result = await learn_iteration(
            plan,
            model_within_the_cap,
            optimizer,
            directory,
            maximum_requests=maximum_requests,
            earlier_requests=progress_keeper.earlier_requests() if progress_keeper else (),
        )
        return plan, result, root_cause_record, rubric_record

    with progress_keeper or nullcontext():
        try:
            plan, result, root_cause_record, rubric_record = asyncio.run(root_causes_then_learn())
        finally:
            ledger.refuse_if_reached()
    summary = {
        "id": plan.identity,
        "due": list(due),
        "report": result["report"],
        "siblings": result.get("siblings", {}),
        "unvoted": result.get("unvoted", {}),
        "reason": result.get("reason"),
        "calls": {"decision": getattr(model, "requests", None), "optimizer": getattr(transport, "calls", None)},
        "rootCauses": root_cause_record,
        "rubricElements": rubric_record,
        "nearEmptyVotesSkipped": near_empty_votes_skipped,
        "votesReadAtNewerText": votes_with_newer_text,
        "estimate": cost_estimate,
        "spend": ledger.record(),
    }
    print(
        json.dumps(
            {
                "event": "retraining_learned",
                "run": target.run_id,
                "accepted": result["record"] is not None,
                "calls": summary["calls"],
            }
        ),
        flush=True,
    )
    if result["record"] is None:

        def refused(value):
            value["started"], value["failures"] = None, 0
            value["history"].append({**summary, "adoption": "not-accepted", "at": datetime.now(timezone.utc).isoformat()})
            for output in due:  # What was just judged waits for new evidence before it is judged again.
                value["seen"][output] = {vote.item_id: vote.label for vote in votes[output]}

        state.change(refused)
        return summary
    iteration = store_iteration(runtime, target, result["record"])
    if report_only:

        def reported(value):
            value["started"], value["failures"] = None, 0
            value["history"].append(
                {**summary, "adoption": "report-only", "candidate": iteration, "at": datetime.now(timezone.utc).isoformat()}
            )
            for output in due:
                value["seen"][output] = {vote.item_id: vote.label for vote in votes[output]}

        state.change(reported)
        return summary
    state.change(
        lambda value: value.update(
            started=None,
            failures=0,
            pending={"jobId": None, "iteration": iteration, "learned": learned_summary(result, votes), "summary": summary},
        )
    )
    job = submit_adoption(runtime, target, iteration, principal=principal)
    state.change(lambda value: value["pending"].update(jobId=job["id"]))
    return summary


def optimizer_transport(secrets_client_factory, sts_client_factory=None, environ=None):
    """The optimizer's OpenAI client, in the auth mode the task is configured for (OPENAI_AUTH_MODE).

    ``stored_key`` (the default) reads OpenAI's own secret, never the decision model's; ``workload_identity``
    exchanges a short-lived AWS web identity token. A failure in the chosen mode is raised, not retried in the other.
    """
    from openai import AsyncOpenAI

    from .adapters.openai_optimizer import OpenAIOptimizer
    from .provider_credentials import OPTIMIZER_SECRET_NAME, OpenAIAuth, build_openai_client

    # Only the asynchronous client: the task awaits the provider under a deadline, and a synchronous call would hold
    # the event loop, and with it every other deadline, until the provider answered.
    client = build_openai_client(
        OpenAIAuth.from_environment(os.environ if environ is None else environ),
        secrets_client_factory=secrets_client_factory,
        sts_client_factory=sts_client_factory,
        secret_name=OPTIMIZER_SECRET_NAME,
        openai_factory=AsyncOpenAI,
        max_retries=0,
        timeout=OPTIMIZER_CALL_SECONDS,
    )
    return OpenAIOptimizer(None, model=OPTIMIZER_MODEL, max_calls=1000, async_client=client)


def log_optimizer_event(event):
    """The task's log is the only durable place an optimizer request is visible: its local store is discarded.

    Each request is logged as it starts and as it ends, so a task that goes quiet shows which request it is waiting on.
    Never the message of a failure, nor any briefing text.
    """
    kind = event.get("kind")
    if kind == "optimizer-request":
        size = sum(len(message["content"]) for message in event["messages"])
        row = {"event": "retraining_optimizer_request", "chars": size, "requested_model": event.get("requested_model")}
    elif kind == "optimizer-response":
        row = {"event": "retraining_optimizer_response", "latency_ms": round(event["latency_ms"]), "usage": event["usage"]}
    elif kind == "optimizer-failed":
        keys = ("error_type", "error_code", "status_code", "requested_model")
        row = {"event": "retraining_optimizer_failed", **{k: event[k] for k in keys if k in event}}
    else:
        return
    print(json.dumps(row), flush=True)


def record_failure(runtime, target, failure):
    """Put a task's failure in the run's history, where the console reads it. The back-off is the state's own: ``started``
    stays set, so the next start counts this failure and waits."""
    entry = {"adoption": "failed", "error": failure, "at": datetime.now(timezone.utc).isoformat()}
    RetrainingState(runtime, target.account_id, target.run_id).change(lambda value: value["history"].append(entry))
    print(json.dumps({"event": "retraining_failed", "run": target.run_id, **failure}), flush=True)


def run_within(seconds, work, on_failure, *, leave=os._exit):
    """Run ``work`` so that it cannot end silently: an error, or ``seconds`` passing, is handed to ``on_failure``.

    The deadline is kept by a thread, so it holds when the work is stuck in a call that never returns, which no
    timeout inside the event loop can interrupt. Past it the process leaves with status 1, because the stuck call
    cannot be cancelled. An error ends the work with the error raised again, after it is recorded.
    """

    def expired():
        recorder = threading.Thread(target=on_failure, args=({"error_type": "RunDeadlineExceeded", "seconds": seconds},))
        recorder.daemon = True
        recorder.start()
        recorder.join(FAILURE_RECORD_SECONDS)
        leave(1)

    timer = threading.Timer(seconds, expired)
    timer.daemon = True
    timer.start()
    try:
        work()
    except BaseException as error:
        timer.cancel()
        on_failure({"error_type": type(error).__name__, **getattr(error, "failure_details", {})})
        raise
    timer.cancel()


def openai_root_cause(transport):
    """The root cause step, or None and the reason where the task's package has no numpy.

    Embeddings come from OpenAI, not a local model: a local model means torch and sentence-transformers, hundreds of
    megabytes in a package that is deliberately small. The step is capped at 20 embedding calls (see RootCauseSettings).
    """
    try:
        import numpy
    except ModuleNotFoundError:
        print(json.dumps({"event": "root_cause_unavailable", "reason": "numpy is not in the package"}), flush=True)
        return None, "numpy is not in the package"

    from .retraining_root_cause import OpenAIRootCause

    async def embed(texts):
        reply = await transport.async_client.embeddings.create(model="text-embedding-3-small", input=list(texts), dimensions=384)
        return numpy.array([row.embedding for row in reply.data])

    return OpenAIRootCause(transport, embed), None


def outputs_restriction_from(environment):
    """The comma separated outputs a manual run is limited to, or None for every due output."""
    named = [name.strip() for name in environment.get("CYCLOTRON_RETRAIN_OUTPUTS", "").split(",") if name.strip()]
    return frozenset(named) if named else None


def maximum_requests_from(environment):
    """The decision model call ceiling for a manual run, or None for no ceiling."""
    text = environment.get("CYCLOTRON_RETRAIN_MAXIMUM_REQUESTS", "").strip()
    return int(text) if text else None


def maximum_votes_from(environment):
    """The most votes one output's iteration uses, or None for all of them (``CYCLOTRON_RETRAIN_MAXIMUM_VOTES_PER_OUTPUT``)."""
    text = environment.get("CYCLOTRON_RETRAIN_MAXIMUM_VOTES_PER_OUTPUT", "").strip()
    if not text:
        return None
    value = int(text)
    if value < 40:
        raise ValueError("CYCLOTRON_RETRAIN_MAXIMUM_VOTES_PER_OUTPUT must be at least 40")
    return value


def progress_keeper_from(environment, host, directory, run_id):
    """Keeps a task's settled decision requests in ``CYCLOTRON_RETRAIN_PROGRESS_BUCKET``, or None when it is not set."""
    bucket = environment.get("CYCLOTRON_RETRAIN_PROGRESS_BUCKET", "").strip()
    if not bucket:
        return None
    from botocore.session import get_session

    from .retraining_progress import ProgressKeeper, ProgressStorage

    client = get_session().create_client("s3", region_name=host.config.region)
    prefix = environment.get("CYCLOTRON_RETRAIN_PROGRESS_PREFIX", "retraining-progress").strip("/")
    return ProgressKeeper(ProgressStorage(client, bucket, f"{prefix}/{run_id}/requests.jsonl.gz"), directory)


def minimum_text_characters_from(environment):
    """The least text a voted item must hold to be learned from (``CYCLOTRON_RETRAIN_MINIMUM_TEXT_CHARACTERS``), 0 for none."""
    text = environment.get("CYCLOTRON_RETRAIN_MINIMUM_TEXT_CHARACTERS", "").strip()
    return int(text) if text else 0


def main():
    """The Fargate task's entry point."""
    from .cloud_entry import runtime
    from .hosted_publications import configured_targets

    host = runtime()
    account, run = os.environ["CYCLOTRON_RETRAIN_ACCOUNT"], os.environ["CYCLOTRON_RETRAIN_RUN"]
    target = next(t for t in configured_targets(host) if t.account_id == account and t.run_id == run)
    from .retraining_revert import main_revert, revert_requested

    if revert_requested():
        main_revert(host, target)
        return
    if held_out_action_from(os.environ):
        main_held_out(host, target)
        return
    config = host.console(account).run(run)["config"]
    model, _ = host.model_factory(config)
    from botocore.session import get_session

    transport = optimizer_transport(
        lambda: get_session().create_client("secretsmanager", region_name=host.config.region),
        # The regional STS endpoint only, as the federation setup requires.
        lambda: get_session().create_client(
            "sts", region_name=host.config.region, endpoint_url=f"https://sts.{host.config.region}.amazonaws.com"
        ),
    )

    keepers = []

    def work():
        root_cause, skipped_reason = openai_root_cause(transport)
        with tempfile.TemporaryDirectory() as directory:
            keeper = progress_keeper_from(os.environ, host, directory, run)
            keepers.extend([keeper] if keeper else [])
            retrain(
                host,
                target,
                root_cause=root_cause,
                root_cause_skipped_reason=skipped_reason,
                model=Deadlined(model, MODEL_CALL_SECONDS),
                optimizer=OptimizerAgent(transport, observer=log_optimizer_event, call_seconds=OPTIMIZER_DEADLINE_SECONDS),
                transport=transport,
                principal=os.environ["CYCLOTRON_RETRAIN_ROLE_ARN"],
                directory=directory,
                only_outputs=outputs_restriction_from(os.environ),
                maximum_requests=maximum_requests_from(os.environ),
                maximum_votes_per_output=maximum_votes_from(os.environ),
                minimum_text_characters=minimum_text_characters_from(os.environ),
                maximum_dollars=maximum_dollars_from(os.environ),
                unvoted_guard=unvoted_guard_from(os.environ),
                report_only=report_only_from(os.environ),
                sibling_rule=sibling_rule_from(os.environ),
                optimizer_trials=optimizer_trials_from(os.environ),
                together=together_from(os.environ),
                final_refit=final_refit_from(os.environ),
                progress_keeper=keeper,
            )

    run_within(
        run_seconds_from(os.environ, RUN_SECONDS),
        work,
        lambda failure: ([keeper.save_now() for keeper in keepers], record_failure(host, target, failure)),
    )


if __name__ == "__main__":
    main()
