"""Replay a retrain of an exported run on this machine, through the same code the hosted task runs.

Every paid answer is kept in a local cache under its exact request, so asking again costs nothing. Unless a ceiling
of paid calls is given, a request that is not in the cache stops the replay.
"""

import asyncio
import json
import os
import tempfile
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from .adapters.openai_optimizer import OpenAIOptimizer
from .decision_cache import CacheMiss
from .journal import encode
from .optimizer_agent import OptimizerAgent, OptimizerReply
from .retraining import (
    MODEL_CALL_SECONDS,
    OPTIMIZER_DEADLINE_SECONDS,
    OPTIMIZER_MODEL,
    STARTING_REQUIREMENT,
    Deadlined,
    definition_of,
    due_outputs,
    empty_state,
    final_refit_from,
    maximum_requests_from,
    maximum_votes_from,
    minimum_text_characters_from,
    optimizer_trials_from,
    outputs_restriction_from,
    primed_rubrics_of,
    retrain,
    sibling_rule_from,
    together_from,
    unvoted_guard_from,
)
from .retraining_held_out import held_out_votes
from .retraining_progress import ProgressKeeper
from .rubric_only_baseline import rubric_only_rows
from .run_export import EXPORT_SCHEMA, ITEMS_FILE, LIVE_FILE, RUN_FILE, STATE_FILE, MemoryJournal

REPORT_FILE = "report.json"
CANDIDATE_FILE = "candidate.json"
DECISION_CACHE_FILE = "decisions.jsonl.gz"
OPTIMIZER_CACHE_FILE = "optimizer.jsonl"
EMBEDDING_CACHE_FILE = "embeddings.jsonl"
RUBRIC_ONLY_CACHE_FILE = "rubric-only.jsonl"


class ReplayIncomplete(RuntimeError):
    """The replay needed a paid call it was not allowed to make, so its report would not be the retrain's."""


class LocalArchive:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        return self.path.read_bytes() if self.path.exists() else None

    def save(self, archive):
        partial = self.path.with_suffix(".partial")
        partial.write_bytes(archive)
        partial.replace(self.path)


class AnswerFile:
    """Answers appended one per line, so that whatever was paid for survives an interrupted replay."""

    def __init__(self, path):
        self.path = Path(path)
        self.answers = {}
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                row = json.loads(line)
                self.answers[row["request"]] = row["answer"]

    @staticmethod
    def request_key(*parts):
        return sha256(encode(list(parts))).hexdigest()

    def keep(self, request, answer):
        self.answers[request] = answer
        with self.path.open("a") as file:
            file.write(json.dumps({"request": request, "answer": answer}) + "\n")


class PaidCalls:
    def __init__(self, maximum):
        self.maximum, self.made, self.refused = maximum, 0, 0

    def spend(self, what):
        if self.made >= self.maximum:
            self.refused += 1
            raise CacheMiss(f"this {what} request is not cached and no more paid calls are allowed")
        self.made += 1


class CountedDecisionModel:
    """The decision model behind the request cache, so every call that reaches it is a paid one."""

    def __init__(self, model, paid):
        self._model, self.paid = model, paid

    def __getattr__(self, name):
        return getattr(self._model, name)

    async def classify_many(self, *args, **kwargs):
        self.paid.spend("decision")
        return await self._model.classify_many(*args, **kwargs)

    async def classify(self, *args, **kwargs):
        self.paid.spend("decision")
        return await self._model.classify(*args, **kwargs)


class CachedTransport:
    """The optimizer's language model, answering a repeated request from disk."""

    briefing_chars = OpenAIOptimizer.briefing_chars
    model = OPTIMIZER_MODEL

    def __init__(self, transport, answers, paid):
        self.transport, self.answers, self.paid = transport, answers, paid

    @property
    def calls(self):
        return self.paid.made

    async def acomplete(self, messages):
        request = self.answers.request_key(self.model, messages)
        if request not in self.answers.answers:
            self.paid.spend("optimizer")
            complete = getattr(self.transport, "acomplete", None)
            reply = await complete(messages) if complete else self.transport(messages)
            usage = dict(getattr(reply, "usage", None) or {})
            self.answers.keep(request, {**asdict(OptimizerReply(reply.content, self.model, usage)), "tool_calls": []})
        return OptimizerReply(**{**self.answers.answers[request], "tool_calls": ()})


def cached_embedding(embed, answers, paid):
    async def embed_from_cache_first(texts):
        import numpy

        request = answers.request_key("embedding", list(texts))
        if request not in answers.answers:
            paid.spend("embedding")
            answers.keep(request, numpy.asarray(await embed(texts)).tolist())
        return numpy.array(answers.answers[request])

    return embed_from_cache_first


class ExportedConsole:
    def __init__(self, run, items):
        self._config = run["config"]
        self._voted = {(row["itemId"], row["revision"]): row for row in items["voted"]}
        self._latest = {row["itemId"]: row["latest"] for row in items["voted"]}
        self._listed = items["listed"]

    def run(self, run_id):
        return {"config": self._config}

    def item_revision(self, list_id, item_id, revision):
        return self._voted[(item_id, revision)]["voted"]

    def latest_item_content(self, list_id, item_id):
        return self._latest.get(item_id)

    def snapshot_items(self, list_id):
        return self._listed


class CandidatePayloads:
    def __init__(self, path):
        self.path = Path(path)

    def put(self, data):
        self.path.write_bytes(data)
        return SimpleNamespace(digest=sha256(data).hexdigest(), length=len(data))


class ExportedRun:
    """An export standing in for the hosted runtime, for one report-only retrain."""

    def __init__(self, export_directory, candidate_path, *, keep_recorded_memory):
        documents = {
            name: json.loads((Path(export_directory) / name).read_text())
            for name in (RUN_FILE, STATE_FILE, ITEMS_FILE, LIVE_FILE)
        }
        run = documents[RUN_FILE]
        if run.get("schema") != EXPORT_SCHEMA:
            raise ValueError("this directory does not hold a run export this version can read")
        self.config, self.live = run["config"], documents[LIVE_FILE]
        self.target = SimpleNamespace(account_id=run["accountId"], run_id=run["runId"])
        state = {**empty_state(), **documents[STATE_FILE], "history": [], "pending": None, "started": None}
        if not keep_recorded_memory:
            state.update(seen={}, claimed={}, requirement={output: STARTING_REQUIREMENT for output in state["votes"]})
        self.state = state
        self._console = ExportedConsole(run, documents[ITEMS_FILE])
        self._state_journal = MemoryJournal(state)
        self._candidate_journal = MemoryJournal(payloads=CandidatePayloads(candidate_path))

    def console(self, account_id):
        return self._console

    def journal(self, account_id, domain, name):
        return self._state_journal if name.startswith("retraining-") else self._candidate_journal

    def read_live_store(self, runtime, account_id, config):
        return self.live["priming"], self.live["parent"], self.live["versions"]


def replay(
    export_directory,
    output_directory,
    cache_directory,
    *,
    model,
    optimizer_transport=None,
    embed=None,
    maximum_paid_decision_calls=0,
    maximum_paid_optimizer_calls=0,
    maximum_paid_embedding_calls=0,
    keep_recorded_memory=False,
    rubric_only_baseline=False,
):
    """Learn and judge from an export as the hosted task would, adopt nothing, and write the report it would write.

    The candidate is this checkout's code with the ``CYCLOTRON_RETRAIN_*`` settings in the environment.
    """
    output_directory, cache_directory = Path(output_directory), Path(cache_directory)
    output_directory.mkdir(parents=True, exist_ok=True)
    cache_directory.mkdir(parents=True, exist_ok=True)
    exported = ExportedRun(export_directory, output_directory / CANDIDATE_FILE, keep_recorded_memory=keep_recorded_memory)
    only_outputs = outputs_restriction_from(os.environ)
    decisions = due_outputs(exported.state)
    if not any(row["due"] and (only_outputs is None or name in only_outputs) for name, row in decisions.items()):
        reasons = {name: row["reason"] for name, row in decisions.items()}
        raise ValueError(f"no output is due, so there is nothing to replay: {reasons}")

    held_out = held_out_votes(exported.console(None), exported.config["item_list_id"], exported.state)
    if rubric_only_baseline and not any(held_out.values()):
        raise ValueError("the rubric-only baseline is scored on a frozen held-out set, and this export has none")

    decision_calls = PaidCalls(maximum_paid_decision_calls)
    optimizer_calls = PaidCalls(maximum_paid_optimizer_calls)
    embedding_calls = PaidCalls(maximum_paid_embedding_calls)
    transport = CachedTransport(optimizer_transport, AnswerFile(cache_directory / OPTIMIZER_CACHE_FILE), optimizer_calls)
    root_cause, root_cause_skipped_reason = _root_cause_step(
        transport, cached_embedding(embed, AnswerFile(cache_directory / EMBEDDING_CACHE_FILE), embedding_calls)
    )

    def refuse_when_a_request_was_not_cached():
        refused = {
            "decision": decision_calls.refused,
            "optimizer": optimizer_calls.refused,
            "embedding": embedding_calls.refused,
        }
        if any(refused.values()):
            raise ReplayIncomplete(f"requests were neither cached nor allowed to be paid for: {refused}")

    decision_model = Deadlined(CountedDecisionModel(model, decision_calls), MODEL_CALL_SECONDS)
    try:
        with tempfile.TemporaryDirectory() as directory:
            keeper = ProgressKeeper(LocalArchive(cache_directory / DECISION_CACHE_FILE), directory)
            retrain(
                exported,
                exported.target,
                model=decision_model,
                optimizer=OptimizerAgent(transport, call_seconds=OPTIMIZER_DEADLINE_SECONDS),
                transport=transport,
                principal=None,
                directory=directory,
                root_cause=root_cause,
                root_cause_skipped_reason=root_cause_skipped_reason,
                only_outputs=only_outputs,
                maximum_requests=maximum_requests_from(os.environ),
                maximum_votes_per_output=maximum_votes_from(os.environ),
                minimum_text_characters=minimum_text_characters_from(os.environ),
                unvoted_guard=unvoted_guard_from(os.environ),
                sibling_rule=sibling_rule_from(os.environ),
                optimizer_trials=optimizer_trials_from(os.environ),
                together=together_from(os.environ),
                final_refit=final_refit_from(os.environ),
                report_only=True,
                progress_keeper=keeper,
                read_live_store=exported.read_live_store,
            )
        baseline_rows = {}
        if rubric_only_baseline:
            definition, _ = definition_of(exported.config)
            baseline_rows = asyncio.run(
                rubric_only_rows(
                    decision_model,
                    AnswerFile(cache_directory / RUBRIC_ONLY_CACHE_FILE),
                    definition,
                    primed_rubrics_of(exported.config),
                    held_out,
                )
            )
    except Exception:
        refuse_when_a_request_was_not_cached()
        raise
    refuse_when_a_request_was_not_cached()
    report = exported.journal(None, None, "retraining-" + exported.target.run_id).read().value["history"][-1]
    for output, rows in baseline_rows.items():
        report["report"].setdefault(output, {}).setdefault("heldOut", {}).update(rows)
    paid_calls = {
        "decision": decision_calls.made,
        "optimizer": optimizer_calls.made,
        "embedding": embedding_calls.made,
    }
    report["replay"] = {"paidCalls": paid_calls}
    (output_directory / REPORT_FILE).write_text(json.dumps(report, indent=1))
    return {"report": report, "paidCalls": paid_calls}


def _root_cause_step(transport, embed):
    try:
        import numpy  # noqa: F401
    except ModuleNotFoundError:
        return None, "numpy is not installed"
    from .retraining_root_cause import OpenAIRootCause

    return OpenAIRootCause(transport, embed), None
