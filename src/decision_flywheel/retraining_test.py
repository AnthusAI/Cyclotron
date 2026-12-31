"""A standing run retrains itself, over the real hosted API, queue, worker and S3 stores, with scripted models."""

import asyncio
import json
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from . import account_sessions_test
from .hosted_machine_publications_test import ROLE, body, client, decide, fixture
from .hosted_publications import PublicationCommandRuntime
from .iteration_learning_test import Luna, Model
from .optimizer_agent import OptimizerAgent
from .provider_credentials_test import KEY
from .retraining import (
    Deadlined,
    RetrainingState,
    check_run,
    job_decisions,
    look_up_older_decisions,
    may_start,
    optimizer_transport,
    record_failure,
    refresh_votes,
    retrain,
    run_within,
)

identity = account_sessions_test.identity
SETTINGS = {"cluster": "cluster", "task_definition": "task", "subnets": ["subnet-1"], "principal": ROLE}


OPENAI = SimpleNamespace(
    OpenAI=lambda **kwargs: SimpleNamespace(**kwargs), AsyncOpenAI=lambda **kwargs: SimpleNamespace(asynchronous=True, **kwargs)
)


class SameProvider(Model):
    """Learning asks the provider the live store asks, so the answers it fits on are answers the live store can check."""

    model_identity = "hosted-publication-offline-provider"


class Ecs:
    def __init__(self):
        self.started, self.running = [], []

    def list_tasks(self, **kwargs):
        return {"taskArns": list(self.running)}

    def run_task(self, **kwargs):
        self.started.append(kwargs)


async def voted_run(http, worker, sent, count, *, start=0, recorded_by=None):
    """Decide items numbered up to ``count`` and vote on each for the output ``alpha``."""
    for n in range(start, count):
        word = "yes" if n % 2 else "no"
        item = {"id": f"hn-{n}", "values": {"text": f"{word} story {n}"}}
        job, receipt = await decide(http, worker, sent, item)
        revision = receipt.json()["source"]["revision"]
        response = await http.post(
            "/machine/publications/alpha/operations",
            json=body(
                "feedback",
                {
                    "bindingRevision": "binding-one",
                    "itemId": item["id"],
                    "itemRevision": revision,
                    "output": "alpha",
                    "label": "include" if n % 2 else "exclude",
                    "comment": "said why",
                    "editor": {"site": "alpha", "subject": "editor"},
                    **({"recordedBy": recorded_by(n)} if recorded_by else {}),
                },
                "fb-" + uuid4().hex,
            ),
        )
        assert response.status_code == 200, response.text


def prepared(identity, monkeypatch, count, recorded_by=None):
    (bff, worker, model, store, config, account, *_, sent, targets, app), wrapped = fixture(identity, monkeypatch)
    targets[0] = replace(targets[0], model_identity=model.model_identity)

    async def go():
        async with client(wrapped, config, account) as http:
            await voted_run(http, worker, sent, count, recorded_by=recorded_by)

    asyncio.run(go())
    return worker, store, config, account, sent, targets[0], wrapped, model


def test_votes_that_agree_with_the_decisions_never_start_a_task(identity, monkeypatch):
    worker, *_, target, _, _ = prepared(identity, monkeypatch, 0)
    ecs = Ecs()
    assert check_run(worker, target, ecs, SETTINGS)["started"] is False
    assert ecs.started == []


def test_the_whole_loop_runs_in_the_cloud_from_votes_to_a_live_new_version(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    ecs = Ecs()
    first = check_run(worker, target, ecs, SETTINGS)
    assert first["started"] and first["due"] == ["alpha"]
    environment = ecs.started[0]["overrides"]["containerOverrides"][0]["environment"]
    assert {"name": "CYCLOTRON_RETRAIN_RUN", "value": target.run_id} in environment
    # The task runs apart from the hosted worker, on its own disk.
    monkeypatch.undo()
    summary = retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    assert summary["report"]["alpha"]["acceptance"]["accepted"]
    state = RetrainingState(worker, account, target.run_id).read().value
    assert state["pending"] and state["failures"] == 0
    # The run's queue carries the adoption, which pays for nothing.
    calls = len(model.calls)
    assert not sent  # The sweep starts it: nothing here needs the queue's send permission.
    asyncio.run(worker.worker().sweep())
    assert len(model.calls) == calls
    job = store.command_envelope(state["pending"]["jobId"])[0]
    assert job["status"] == "completed"

    settled = check_run(worker, target, ecs, SETTINGS)
    assert settled["started"] is False and settled["due"] == []
    state = RetrainingState(worker, account, target.run_id).read().value
    assert state["current"]["id"] == summary["id"]
    assert state["history"][-1]["adoption"] == "completed"

    # The next decision uses the new version without refitting it.
    async def next_decision():
        async with client(wrapped, config, account) as http:
            return await decide(http, worker, sent, {"id": "hn-new", "values": {"text": "yes a new story"}})

    _, receipt = asyncio.run(next_decision())
    assert receipt.status_code == 200, receipt.text
    assert len(model.calls) == calls + 1


def test_only_one_task_runs_at_a_time(identity, monkeypatch):
    worker, *_, target, _, _ = prepared(identity, monkeypatch, 24)
    ecs = Ecs()
    ecs.running = ["arn:task"]
    assert check_run(worker, target, ecs, SETTINGS)["started"] is False


def test_a_task_that_keeps_failing_is_retried_further_and_further_apart():
    state = {"pending": None, "started": 1000.0, "failures": 0}
    assert not may_start(state, 1000.0 + 899)
    assert may_start(state, 1000.0 + 900)
    assert not may_start({**state, "failures": 3}, 1000.0 + 900 * 7)
    assert may_start({**state, "failures": 3}, 1000.0 + 900 * 8)


def test_a_task_that_failed_many_times_is_still_retried_within_a_day():
    state = {"pending": None, "started": 1000.0, "failures": 11}  # Doubling alone would wait 21 days.
    assert not may_start(state, 1000.0 + 86399)
    assert may_start(state, 1000.0 + 86400)
    assert may_start({**state, "failures": 10_000}, 1000.0 + 86400)


def test_nothing_starts_while_an_adoption_is_waiting():
    assert not may_start({"pending": {"jobId": "x"}, "started": None, "failures": 0}, 1e9)


def test_the_optimizer_is_keyed_from_openais_own_secret_never_the_decision_models(monkeypatch):
    read = []
    monkeypatch.setitem(sys.modules, "openai", OPENAI)

    class Secrets:
        def get_secret_value(self, SecretId):
            read.append(SecretId)
            return {"SecretString": KEY}

    transport = optimizer_transport(lambda: Secrets(), environ={})
    assert read == ["cyclotron/providers/openai-optimizer"]
    assert transport.client is None and transport.async_client.api_key == KEY and transport.async_client.asynchronous
    assert hasattr(transport, "acomplete")  # the task awaits the provider, so a deadline can end the wait


def test_the_optimizer_can_be_configured_for_workload_identity_and_then_reads_no_secret(monkeypatch):
    monkeypatch.setitem(sys.modules, "openai", OPENAI)
    audiences = []

    class Sts:
        def get_web_identity_token(self, **kwargs):
            audiences.append(kwargs["Audience"])
            return {"WebIdentityToken": "a.b.c"}

    def secrets():
        raise AssertionError("workload identity must not read the stored key")

    environ = {
        "OPENAI_AUTH_MODE": "workload_identity",
        "OPENAI_IDENTITY_PROVIDER_ID": "idp_1",
        "OPENAI_SERVICE_ACCOUNT_ID": "sa_1",
    }
    transport = optimizer_transport(secrets, lambda: Sts(), environ=environ)
    assert transport.async_client.workload_identity["provider"]["get_token"]() == "a.b.c"
    assert audiences == [["https://api.openai.com/v1"]] * 2 and not hasattr(transport.async_client, "api_key")


def test_a_hung_model_call_fails_instead_of_holding_the_task_open():
    class Hung:
        async def classify_many(self, *args, **kwargs):
            await asyncio.sleep(60)

    with pytest.raises(TimeoutError):
        asyncio.run(Deadlined(Hung(), 0.01).classify_many())


def test_a_failed_decision_model_call_prints_its_kind_to_the_task_log_and_still_fails(capsys):
    class Rejected(Exception):
        status = 422

    class Model:
        async def classify_many(self, *args, **kwargs):
            raise Rejected("private text")

    with pytest.raises(Rejected):
        asyncio.run(Deadlined(Model(), 5).classify_many())
    assert json.loads(capsys.readouterr().out) == {
        "event": "retraining_decision_failed",
        "error_type": "Rejected",
        "status": 422,
    }


def test_a_second_round_grows_from_the_first_and_learns_only_when_new_votes_are_worth_it(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    ecs = Ecs()
    check_run(worker, target, ecs, SETTINGS)
    monkeypatch.undo()
    first = retrain(
        worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path / "1"
    )
    asyncio.run(worker.worker().sweep())
    assert check_run(worker, target, ecs, SETTINGS)["due"] == []

    async def more():
        async with client(wrapped, config, account) as http:
            await voted_run(http, worker, sent, 40, start=24)

    asyncio.run(more())
    second_check = check_run(worker, target, ecs, SETTINGS)
    assert second_check["due"] == ["alpha"]
    state = RetrainingState(worker, account, target.run_id)
    state.change(lambda value: value.update(started=None))
    second = retrain(
        worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path / "2"
    )
    asyncio.run(worker.worker().sweep())
    check_run(worker, target, ecs, SETTINGS)
    value = state.read().value
    assert value["current"]["id"] == second["id"] != first["id"]
    assert [row["adoption"] for row in value["history"]] == ["completed", "completed"]


def learned_and_queued(identity, monkeypatch, tmp_path):
    parts = prepared(identity, monkeypatch, 24)
    worker, _, _, _, _, target, *_ = parts
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    return parts


def test_a_voted_item_sent_again_after_adoption_is_decided_and_does_not_hold_the_queue(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = learned_and_queued(identity, monkeypatch, tmp_path)
    asyncio.run(worker.worker().sweep())

    async def resend():
        async with client(wrapped, config, account) as http:
            return await decide(http, worker, sent, {"id": "hn-1", "values": {"text": "yes story 1"}})

    _, receipt = asyncio.run(resend())
    assert receipt.status_code == 200, receipt.text
    assert not any(job["status"] == "running" for job in store.jobs(target.run_id))


def test_an_adoption_that_cannot_finish_ends_with_a_receipt_and_frees_the_run(identity, monkeypatch, tmp_path, capsys):
    worker, store, _, account, _, target, *_ = learned_and_queued(identity, monkeypatch, tmp_path)
    from . import hosted_publications

    def broken(*args, **kwargs):
        raise hosted_publications.IterationStale("another iteration was adopted")

    monkeypatch.setattr(hosted_publications, "read_iteration", broken)
    asyncio.run(worker.worker().sweep())
    assert not any(job["status"] == "running" for job in store.jobs(target.run_id))
    assert "iteration_adoption_failed IterationStale" in capsys.readouterr().out
    check_run(worker, target, Ecs(), SETTINGS, now=1e12)
    state = RetrainingState(worker, account, target.run_id).read().value
    assert state["pending"] is None and state["failures"] == 1 and state["started"] == 1e12


def test_a_task_lost_before_queueing_its_result_is_queued_by_the_next_check_once(identity, monkeypatch, tmp_path):
    worker, store, _, account, _, target, *_ = learned_and_queued(identity, monkeypatch, tmp_path)
    state = RetrainingState(worker, account, target.run_id)
    job = state.read().value["pending"]["jobId"]
    state.change(lambda value: value["pending"].update(jobId=None))
    check_run(worker, target, Ecs(), SETTINGS)
    assert state.read().value["pending"]["jobId"] == job
    assert sum(row["id"] == job for row in store.jobs(target.run_id)) == 1


def test_the_next_iteration_starts_from_the_live_store_even_if_the_state_is_behind(identity, monkeypatch, tmp_path):
    worker, store, _, account, _, target, *_ = learned_and_queued(identity, monkeypatch, tmp_path)
    asyncio.run(worker.worker().sweep())
    from .retraining import live_store

    state = RetrainingState(worker, account, target.run_id).read().value
    _, parent, live = live_store(worker, account, store.run(target.run_id)["config"])
    assert parent == state["pending"]["iteration"]["id"]
    assert live["alpha"]["head"] is not None


def test_votes_on_decisions_made_before_filing_by_item_still_start_a_task(identity, monkeypatch):
    monkeypatch.setattr(PublicationCommandRuntime, "record_decided", lambda *args: None)
    worker, _, _, account, _, target, _, _ = prepared(identity, monkeypatch, 24)
    ecs = Ecs()
    check = check_run(worker, target, ecs, SETTINGS)
    assert check["started"] and check["due"] == ["alpha"]
    rows = RetrainingState(worker, account, target.run_id).read().value["votes"]["alpha"]
    assert all(row["decided"] and row["lookedUp"] for row in rows.values())


def test_no_task_starts_until_the_lookup_of_older_decisions_has_finished(identity, monkeypatch):
    monkeypatch.setattr(PublicationCommandRuntime, "record_decided", lambda *args: None)
    worker, *_, target, _, _ = prepared(identity, monkeypatch, 24)
    ecs = Ecs()
    waiting = check_run(worker, target, ecs, SETTINGS, deadline=float("-inf"))
    assert waiting["lookingUpOlderDecisions"] and not waiting["started"] and ecs.started == []
    assert check_run(worker, target, ecs, SETTINGS)["started"]


def decision_job(item, label, *, revision=1):
    decision = {"classifiers": {"alpha": {"label": label, "confidence": 0.9}}}
    response = {"publications": {"alpha": {"decision": decision, "source": {"revision": revision}}}}
    return {"id": f"{item}-{label}", "status": "completed", "kind": "predict", "payload": {"item": {"id": item}}}, response


class Jobs:
    """A run's job records, oldest first, counting how often they are walked."""

    def __init__(self, *jobs):
        self.jobs, self.walks = [job for job, _ in jobs], 0
        self.responses = {job["id"]: {"response": response} for job, response in jobs}

    def run_job_count(self, run_id):
        self.walks += 1
        return len(self.jobs)

    def run_job_at(self, run_id, position, *, results):
        return self.jobs[position - 1]

    def job_result(self, job_id):
        return self.responses[job_id]


class Journal:
    def __init__(self, votes):
        self.value = {"votes": {"alpha": votes}, "lookup": None}

    def read(self):
        return SimpleNamespace(value=self.value)

    def change(self, apply):
        apply(self.value)


def awaiting(*items, revision=1):
    return {item: {"revision": revision, "label": "include", "decided": None, "lookedUp": False} for item in items}


def test_an_items_first_decision_is_the_one_that_stands(monkeypatch):
    monkeypatch.setattr("decision_flywheel.retraining.is_decision", lambda kind: True)
    state = Journal(awaiting("a"))
    look_up_older_decisions(Jobs(decision_job("a", "exclude"), decision_job("a", "include")), "run", state)
    assert state.value["votes"]["alpha"]["a"]["decided"]["label"] == "exclude"


def test_a_decision_of_another_revision_does_not_answer_for_the_vote(monkeypatch):
    monkeypatch.setattr("decision_flywheel.retraining.is_decision", lambda kind: True)
    state = Journal(awaiting("a", revision=2))
    look_up_older_decisions(Jobs(decision_job("a", "exclude", revision=1)), "run", state)
    row = state.value["votes"]["alpha"]["a"]
    assert row["decided"] is None and row["lookedUp"]


def test_an_item_with_no_decision_on_record_is_looked_up_only_once():
    jobs, state = Jobs(), Journal(awaiting("gone"))
    look_up_older_decisions(jobs, "run", state)
    look_up_older_decisions(jobs, "run", state)
    assert jobs.walks == 1


def test_a_lookup_that_runs_out_of_time_carries_on_where_it_stopped(monkeypatch):
    monkeypatch.setattr("decision_flywheel.retraining.is_decision", lambda kind: True)
    jobs, state = Jobs(decision_job("a", "exclude"), decision_job("b", "exclude")), Journal(awaiting("a", "b"))
    ticks = iter([0, 1])
    look_up_older_decisions(jobs, "run", state, deadline=1, clock=lambda: next(ticks))
    assert state.value["lookup"] == {"items": ["a", "b"], "position": 1}
    assert state.value["votes"]["alpha"]["b"]["decided"] and not state.value["votes"]["alpha"]["a"]["decided"]
    look_up_older_decisions(jobs, "run", state)
    assert state.value["lookup"] is None and jobs.walks == 1
    assert state.value["votes"]["alpha"]["a"]["decided"]


def test_a_changed_vote_keeps_the_decision_that_was_looked_up():
    class Store:
        def events(self, run_id, *, after, limit):
            row = {
                "sequence": 1,
                "payload": {"kind": "publication-machine-feedback", "output": "alpha", "itemId": "a", "itemRevision": 1},
            }
            return [row] if after == 0 else []

        def item_labels(self, list_id, item_id, revision):
            return [{"classifier_id": "alpha", "sequence": 2, "label": "exclude", "comment": None}]

        def item_results(self, list_id, item_id, revision):
            return []

    decided = {"label": "include", "confidence": 0.9}
    state = {"cursor": 0, "votes": {"alpha": {"a": {"revision": 1, "label": "include", "decided": decided, "lookedUp": True}}}}
    row = refresh_votes(Store(), "run", "list", state)["votes"]["alpha"]["a"]
    assert row["label"] == "exclude" and row["decided"] == decided and row["lookedUp"]


def test_a_single_publication_decision_is_read_like_a_shared_one():
    decision = {"classifiers": {"alpha": {"label": "include"}}}
    assert job_decisions({"decision": decision, "source": {"revision": 3}}) == (
        3,
        {"alpha": {"label": "include", "confidence": None}},
    )


class RecordingLuna(Luna):
    briefings_with_root_causes = 0
    briefings_asking_for_a_question_per_cause = 0

    def __call__(self, messages):
        if "one new yes/no question that detects that fact" in json.dumps(messages):
            type(self).briefings_asking_for_a_question_per_cause += 1
        if "root_cause_topics" in json.dumps(messages):
            type(self).briefings_with_root_causes += 1
        return super().__call__(messages)


class ScriptedRootCauseTransport:
    def __init__(self):
        self.calls = 0
        self.prompts = []

    async def acomplete(self, messages):
        self.calls += 1
        self.prompts.append(json.dumps(messages))
        system = messages[0]["content"]
        if "agree or differ" in system:
            return SimpleNamespace(content=json.dumps({"explanation": "the decision missed a hard to see feature"}))
        field = "label" if "label" in system else "cause"
        return SimpleNamespace(content=json.dumps({field: "scripted " + field}))


async def scripted_embedding(texts):
    import numpy

    return numpy.array([[len(text) % 7, len(text) % 5, 1.0] for text in texts])


def test_a_retrain_hands_the_prompt_writer_topics_of_why_decisions_and_votes_differ(identity, monkeypatch, tmp_path):
    pytest.importorskip("numpy")

    from .retraining_root_cause import OpenAIRootCause, RootCauseSettings

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    transport = ScriptedRootCauseTransport()
    root_cause = OpenAIRootCause(
        transport,
        scripted_embedding,
        RootCauseSettings(maximum_per_quadrant=5, maximum_calls=60),
    )
    RecordingLuna.briefings_with_root_causes = RecordingLuna.briefings_asking_for_a_question_per_cause = 0
    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(RecordingLuna()),
        principal=ROLE,
        directory=tmp_path,
        root_cause=root_cause,
    )
    ran = summary["rootCauses"]["alpha"]
    assert ran["status"] == "ran" and 0 < sum(ran["confusion"].values()) < 24
    assert 0 < ran["embeddingCalls"] <= 20 and ran["estimatedCostDollars"] >= 0
    assert 0 < transport.calls <= 60
    assert RecordingLuna.briefings_with_root_causes > 0
    assert RecordingLuna.briefings_asking_for_a_question_per_cause > 0
    assert ran["topics"] and all(set(topic) == {"quadrant", "label", "cause", "count"} for topic in ran["topics"])
    assert all(
        "The classifier's rules" in prompt and "Question: " in prompt
        for prompt in transport.prompts
        if "agree or differ" in prompt
    )


def test_a_failing_root_cause_step_does_not_fail_the_retrain(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()

    class Broken:
        def keep_within(self, ledger):
            pass

        async def analyze(self, output, records, rules=""):
            raise RuntimeError("provider down")

    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path,
        root_cause=Broken(),
    )
    assert summary["rootCauses"]["alpha"] == {"status": "failed", "reason": "RuntimeError"}
    assert summary["report"]["alpha"]["acceptance"]["accepted"]


def test_a_retrain_without_the_step_says_why_it_was_skipped(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path,
        root_cause_skipped_reason="numpy is not in the package",
    )
    assert summary["rootCauses"]["alpha"] == {"status": "skipped", "reason": "numpy is not in the package"}


def test_who_recorded_a_vote_is_kept_for_ordering_and_never_decides_whether_it_counts(identity, monkeypatch, tmp_path):
    kinds = {0: {"kind": "person"}, 1: {"kind": "agent", "agent": "Claude"}}
    worker, store, config, account, sent, target, wrapped, model = prepared(
        identity, monkeypatch, 24, recorded_by=lambda n: kinds.get(n)
    )
    check_run(worker, target, Ecs(), SETTINGS)
    state = RetrainingState(worker, account, target.run_id).read().value
    recorded = {item_id: row["recordedBy"] for item_id, row in state["votes"]["alpha"].items()}
    assert recorded["hn-0"] == "person" and recorded["hn-1"] == "agent" and recorded["hn-2"] is None
    assert len(recorded) == 24
    monkeypatch.undo()
    summary = retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    assert summary["report"]["alpha"]["votes"] == 24


def test_a_malformed_recorder_never_loses_the_label(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(
        identity, monkeypatch, 4, recorded_by=lambda n: {"kind": "robot"}
    )
    check_run(worker, target, Ecs(), SETTINGS)
    state = RetrainingState(worker, account, target.run_id).read().value
    assert len(state["votes"]["alpha"]) == 4
    assert {row["recordedBy"] for row in state["votes"]["alpha"].values()} == {None}


def test_the_openai_optimizer_declares_a_briefing_budget_inside_the_providers_limits():
    from .adapters.openai_optimizer import INPUT_TOKEN_LIMIT, MESSAGE_CHAR_LIMIT, OpenAIOptimizer

    budget = OpenAIOptimizer(object(), model="m").briefing_chars
    assert 0 < budget < MESSAGE_CHAR_LIMIT
    assert budget < INPUT_TOKEN_LIMIT * 2


def test_optimizer_requests_are_printed_to_the_task_log_without_their_text(capsys):
    from .retraining import log_optimizer_event

    log_optimizer_event({"kind": "optimizer-request", "messages": [{"content": "private"}], "requested_model": "gpt-6-luna"})
    log_optimizer_event({"kind": "optimizer-response", "latency_ms": 1234.6, "usage": {"total_tokens": 9}, "content": "private"})
    log_optimizer_event(
        {
            "kind": "optimizer-failed",
            "error_type": "BadRequestError",
            "error_code": "context_length_exceeded",
            "status_code": 400,
            "requested_model": "gpt-6-luna",
            "messages": ["private"],
        }
    )
    log_optimizer_event({"kind": "something-else", "content": "private"})
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert lines == [
        {"event": "retraining_optimizer_request", "chars": 7, "requested_model": "gpt-6-luna"},
        {"event": "retraining_optimizer_response", "latency_ms": 1235, "usage": {"total_tokens": 9}},
        {
            "event": "retraining_optimizer_failed",
            "error_type": "BadRequestError",
            "error_code": "context_length_exceeded",
            "status_code": 400,
            "requested_model": "gpt-6-luna",
        },
    ]


def test_a_hung_optimizer_ends_the_learning_with_a_failure_instead_of_holding_the_task(identity, monkeypatch, tmp_path):
    worker, *_, target, _, _ = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()

    class Hung:
        async def __call__(self, messages):
            await asyncio.sleep(60)

    with pytest.raises(RuntimeError, match="optimizer request failed"):
        retrain(
            worker,
            target,
            model=SameProvider(),
            optimizer=OptimizerAgent(Hung(), call_seconds=0.05),
            principal=ROLE,
            directory=tmp_path,
        )


def test_a_task_that_never_returns_records_a_failure_and_leaves_at_its_deadline():
    import threading

    recorded, left, finished = [], [], threading.Event()
    release = threading.Event()

    def leave(status):
        left.append(status)
        finished.set()
        release.set()

    def hung():
        release.wait(30)

    run_within(0.05, hung, recorded.append, leave=leave)
    assert finished.wait(5)
    assert recorded == [{"error_type": "RunDeadlineExceeded", "seconds": 0.05}] and left == [1]


def test_a_task_that_fails_records_the_failure_and_raises_it_again():
    recorded = []

    def broken():
        raise RuntimeError("optimizer request failed; see the recorded error type")

    with pytest.raises(RuntimeError):
        run_within(60, broken, recorded.append, leave=lambda status: pytest.fail("must not leave"))
    assert recorded == [{"error_type": "RuntimeError"}]


def test_a_task_that_finishes_in_time_records_nothing():
    recorded = []
    run_within(60, lambda: None, recorded.append, leave=lambda status: pytest.fail("must not leave"))
    assert recorded == []


def test_a_recorded_failure_reaches_the_runs_history_and_keeps_the_backoff(identity, monkeypatch, capsys):
    worker, _, _, account, _, target, *_ = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    before = RetrainingState(worker, account, target.run_id).read().value
    record_failure(worker, target, {"error_type": "TimeoutError"})
    after = RetrainingState(worker, account, target.run_id).read().value
    assert after["history"][-1]["adoption"] == "failed" and after["history"][-1]["error"] == {"error_type": "TimeoutError"}
    assert (after["started"], after["failures"], after["pending"]) == (before["started"], before["failures"], None)
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["event"] == "retraining_failed"


def test_a_manual_run_limited_to_other_outputs_learns_nothing_from_the_due_one(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    monkeypatch.undo()
    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path,
        only_outputs=frozenset({"some-other-output"}),
    )
    assert summary["due"] == []


def test_a_manual_run_names_its_outputs_and_call_ceiling_in_the_environment():
    from decision_flywheel.retraining import maximum_requests_from, outputs_restriction_from

    assert outputs_restriction_from({}) is None
    assert outputs_restriction_from({"CYCLOTRON_RETRAIN_OUTPUTS": " a, b ,"}) == frozenset({"a", "b"})
    assert maximum_requests_from({}) is None
    assert maximum_requests_from({"CYCLOTRON_RETRAIN_MAXIMUM_REQUESTS": "4000"}) == 4000


def test_every_root_cause_outcome_is_printed_to_the_task_log_so_a_failed_run_still_shows_it(capsys):
    from .retraining_root_cause import root_causes_for_due_outputs

    asyncio.run(
        root_causes_for_due_outputs(
            object(),
            ("alpha",),
            {},
            {},
            {"alpha": SimpleNamespace(positive_label="yes", input_field="text", task=SimpleNamespace(input_field="text"))},
            "seed",
        )
    )
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert printed == [
        {
            "event": "root_cause_outcome",
            "output": "alpha",
            "status": "skipped",
            "reason": "no voted item has a live decision on record",
        }
    ]


class LoopBoundTransport:
    """Like the provider's asynchronous client: connections belong to the event loop that opened them."""

    def __init__(self):
        self.opened_in = None

    def guard(self):
        running = asyncio.get_running_loop()
        if self.opened_in is None:
            self.opened_in = running
        if self.opened_in is not running:
            raise ConnectionError("Event loop is closed")


class LoopBoundRootCauseTransport(LoopBoundTransport, ScriptedRootCauseTransport):
    async def acomplete(self, messages):
        self.guard()
        return await ScriptedRootCauseTransport.acomplete(self, messages)


class LoopBoundLuna(LoopBoundTransport, Luna):
    async def acomplete(self, messages):
        self.guard()
        return self(messages)


def test_the_root_cause_step_and_the_prompt_writer_share_one_event_loop(identity, monkeypatch, tmp_path):
    pytest.importorskip("numpy")

    from .retraining_root_cause import OpenAIRootCause, RootCauseSettings

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    root_cause_transport = LoopBoundRootCauseTransport()
    optimizer_transport = LoopBoundLuna()
    shared_client = LoopBoundTransport()
    root_cause_transport.guard = optimizer_transport.guard = lambda: shared_client.guard()
    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(optimizer_transport),
        principal=ROLE,
        directory=tmp_path,
        root_cause=OpenAIRootCause(
            root_cause_transport, scripted_embedding, RootCauseSettings(maximum_per_quadrant=5, maximum_calls=60)
        ),
    )
    assert summary["rootCauses"]["alpha"]["status"] == "ran"
    assert summary["report"]["alpha"]["acceptance"]["accepted"]


def test_topics_of_why_decisions_differ_shrink_the_raw_evidence_in_the_briefing():
    from .staged_optimization import ROOT_CAUSE_BRIEFING_CHARS, briefing_budget

    provider = SimpleNamespace(briefing_chars=1_400_000)
    assert briefing_budget(SimpleNamespace(optimizer=provider, root_cause_topics={})) == 1_400_000
    assert briefing_budget(SimpleNamespace(optimizer=provider, root_cause_topics={"a": 1})) == ROOT_CAUSE_BRIEFING_CHARS
    assert briefing_budget(SimpleNamespace(optimizer=SimpleNamespace(), root_cause_topics={"a": 1})) == ROOT_CAUSE_BRIEFING_CHARS
    assert briefing_budget(SimpleNamespace(optimizer=SimpleNamespace(), root_cause_topics={})) is None


def test_votes_the_new_version_is_judged_on_never_reach_the_root_cause_step():
    from .models import DecisionTask
    from .retraining_root_cause import root_causes_for_due_outputs
    from .vote_examples import Vote, split_votes

    task = DecisionTask("alpha", ("include", "exclude"), "Relevant?")
    votes = tuple(
        Vote("alpha", f"item-{n}", {"text": f"story {n}"}, "include" if n % 2 else "exclude", "why") for n in range(200)
    )
    state = {vote.item_id: {"decided": {"label": "include", "confidence": 0.9}} for vote in votes}
    _, evaluation = split_votes(votes, "seed")
    assert evaluation
    seen = []

    class Recorder:
        async def analyze(self, output, records, rules=""):
            seen.extend(record.item_id for record in records)
            raise RuntimeError("stop here")

    spec = SimpleNamespace(positive_label="include", input_field="text", task=task)
    asyncio.run(root_causes_for_due_outputs(Recorder(), ("alpha",), {"alpha": votes}, {"alpha": state}, {"alpha": spec}, "seed"))
    held_out = {vote.item_id for vote in evaluation}
    assert seen and not held_out & set(seen)


def test_voted_items_are_read_several_at_a_time_and_come_back_in_order():
    import threading
    import time

    from .retraining import full_votes

    active, peak, lock = 0, 0, threading.Lock()

    class Store:
        def item_revision(self, list_id, item_id, revision):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.01)
            with lock:
                active -= 1
            return {"values": {"text": item_id}}

    state = {"votes": {"a": {f"a{n}": {"revision": 1, "label": "include", "comment": ""} for n in range(40)}, "b": {}}}
    votes = full_votes(Store(), "list", state)
    assert [vote.item_id for vote in votes["a"]] == [f"a{n}" for n in range(40)] and votes["b"] == ()
    assert votes["a"][3].values == {"text": "a3"} and peak > 1


def test_the_vote_ceiling_comes_from_the_environment_and_must_leave_enough_to_learn_from():
    from .retraining import maximum_votes_from

    assert maximum_votes_from({}) is None
    assert maximum_votes_from({"CYCLOTRON_RETRAIN_MAXIMUM_VOTES_PER_OUTPUT": "1000"}) == 1000
    with pytest.raises(ValueError):
        maximum_votes_from({"CYCLOTRON_RETRAIN_MAXIMUM_VOTES_PER_OUTPUT": "10"})


def test_the_rubric_an_application_primes_becomes_proposed_elements_and_an_output_without_one_is_skipped():
    from .retraining import primed_rubrics_of, rubric_elements_for_due_outputs
    from .rubric_elements_test import LAUNCH_QUOTE, RUBRIC, Transport, element

    config = {
        "classifiers": [
            {"id": "alpha", "config": {"seed_rubric": RUBRIC}},
            {"id": "beta", "config": {}},
        ]
    }
    assert primed_rubrics_of(config) == {"alpha": RUBRIC}
    transport = Transport([element()])
    elements, record = asyncio.run(
        rubric_elements_for_due_outputs(SimpleNamespace(transport=transport), ("alpha", "beta"), primed_rubrics_of(config), {})
    )
    assert [e.name for e in elements["alpha"]] == ["is-a-launch-announcement"] and elements["alpha"][0].quote == LAUNCH_QUOTE
    assert record["alpha"] == {"status": "proposed", "accepted": ["is-a-launch-announcement"], "refused": []}
    assert record["beta"] == {"status": "skipped", "reason": "no rubric handed in"}
    assert (
        asyncio.run(rubric_elements_for_due_outputs(None, ("alpha",), {"alpha": RUBRIC}, {}))[1]["alpha"]["status"] == "skipped"
    )


def test_votes_on_near_empty_items_are_left_out_only_when_a_minimum_is_set():
    from .embedded_cyclotron import ClassifierSpec, CyclotronDefinition
    from .retraining import minimum_text_characters_from, without_near_empty_items
    from .vote_examples import Vote

    definition = CyclotronDefinition(
        "shared", (ClassifierSpec("alpha", ("include", "exclude"), "Relevant?", positive_label="include"),)
    )
    votes = {
        "alpha": (
            Vote("alpha", "stub", {"text": "A title only"}, "include"),
            Vote("alpha", "story", {"text": "A real story " * 40}, "exclude"),
        )
    }
    assert without_near_empty_items(votes, definition, 0) == (votes, {})
    kept, skipped = without_near_empty_items(votes, definition, 300)
    assert [vote.item_id for vote in kept["alpha"]] == ["story"] and skipped == {"alpha": 1}
    assert minimum_text_characters_from({}) == 0
    assert minimum_text_characters_from({"CYCLOTRON_RETRAIN_MINIMUM_TEXT_CHARACTERS": "300"}) == 300


def test_a_retrain_whose_estimated_cost_is_over_the_cap_stops_before_any_decision_call(identity, monkeypatch, tmp_path, capsys):
    from .retraining_limits import EstimatedCostOverTheCap

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    calls_before = len(model.calls)
    provider = SameProvider()
    with pytest.raises(EstimatedCostOverTheCap):
        retrain(
            worker,
            target,
            model=provider,
            optimizer=OptimizerAgent(Luna()),
            principal=ROLE,
            directory=tmp_path,
            maximum_dollars=0.0001,
        )
    assert provider.calls == 0 and len(model.calls) == calls_before
    assert '"event": "retraining_estimate"' in capsys.readouterr().out


def test_a_retrain_that_keeps_its_progress_lets_the_next_one_skip_every_call_the_first_paid_for(identity, monkeypatch, tmp_path):
    from .retraining_progress import ProgressKeeper
    from .retraining_progress_test import MemoryStorage

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    storage = MemoryStorage()
    first_model = SameProvider()
    retrain(
        worker,
        target,
        model=first_model,
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path / "first",
        progress_keeper=ProgressKeeper(storage, tmp_path / "first", every_seconds=3600),
    )
    assert storage.archive is not None
    second_model = SameProvider()
    RetrainingState(worker, account, target.run_id).change(lambda value: value.update(pending=None))
    retrain(
        worker,
        target,
        model=second_model,
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path / "second",
        progress_keeper=ProgressKeeper(storage, tmp_path / "second", every_seconds=3600),
    )
    assert first_model.calls > 0 and second_model.calls == 0


def test_a_report_only_retrain_saves_the_result_and_the_candidate_and_adopts_nothing(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    ecs = Ecs()
    check_run(worker, target, ecs, SETTINGS)
    monkeypatch.undo()
    live_before = RetrainingState(worker, account, target.run_id).read().value["current"]
    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path,
        report_only=True,
    )
    assert summary["report"]["alpha"]["acceptance"]["accepted"]
    value = RetrainingState(worker, account, target.run_id).read().value
    assert value["pending"] is None
    assert value["current"] == live_before
    row = value["history"][-1]
    assert row["adoption"] == "report-only" and row["candidate"]["digest"] and row["at"]
    assert row["candidate"]["length"] > 0
    asyncio.run(worker.worker().sweep())
    assert check_run(worker, target, ecs, SETTINGS)["due"] == []


def test_report_only_is_a_setting_that_is_off_unless_named():
    from decision_flywheel.retraining_limits import report_only_from

    assert not report_only_from({})
    assert not report_only_from({"CYCLOTRON_RETRAIN_REPORT_ONLY": "no"})
    assert report_only_from({"CYCLOTRON_RETRAIN_REPORT_ONLY": " True "})


def test_a_run_that_adopted_nothing_still_carries_the_time_it_ended(identity, monkeypatch, tmp_path):
    import decision_flywheel.retraining as retraining_module

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()

    async def learned_nothing(*arguments, **keywords):
        return {"record": None, "report": {}, "reason": "no candidate beat the live version"}

    monkeypatch.setattr(retraining_module, "learn_iteration", learned_nothing)
    retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    row = RetrainingState(worker, account, target.run_id).read().value["history"][-1]
    assert row["adoption"] == "not-accepted" and row["at"]


def test_an_adopted_iteration_can_be_put_back_with_no_model_call_and_put_forward_again(identity, monkeypatch, tmp_path):
    from decision_flywheel.retraining import live_store
    from decision_flywheel.retraining_revert import revert_current_iteration

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    ecs = Ecs()
    check_run(worker, target, ecs, SETTINGS)
    monkeypatch.undo()
    run_config = store.run(target.run_id)["config"]
    priming_before, _, versions_before = live_store(worker, account, run_config)
    retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    asyncio.run(worker.worker().sweep())
    check_run(worker, target, ecs, SETTINGS)
    state = RetrainingState(worker, account, target.run_id)
    adopted_iteration = state.read().value["current"]
    priming_adopted, _, versions_adopted = live_store(worker, account, run_config)
    assert versions_adopted != versions_before

    calls = len(model.calls)
    reverted = revert_current_iteration(worker, target, principal=ROLE)
    assert reverted["revertedIteration"] == adopted_iteration["id"] and reverted["outputs"] == ["alpha"]
    asyncio.run(worker.worker().sweep())
    check_run(worker, target, ecs, SETTINGS)
    priming_reverted, _, versions_reverted = live_store(worker, account, run_config)
    from decision_flywheel.hosted_publications import read_iteration

    replaced = read_iteration(worker, account, adopted_iteration)["previous"]
    assert versions_before == {}
    assert versions_reverted["alpha"] == replaced["alpha"]
    assert versions_reverted["alpha"]["head"] is None
    assert versions_reverted != versions_adopted
    assert {cid: rows for cid, rows in priming_reverted.items() if rows} == priming_before
    assert state.read().value["current"]["id"] == reverted["id"]
    assert state.read().value["history"][-1]["adoption"] == "completed"
    assert len(model.calls) == calls

    forward = revert_current_iteration(worker, target, principal=ROLE)
    asyncio.run(worker.worker().sweep())
    check_run(worker, target, ecs, SETTINGS)
    priming_again, _, versions_again = live_store(worker, account, run_config)
    assert versions_again == versions_adopted
    assert priming_again == priming_adopted
    assert forward["revertedIteration"] == reverted["id"]
    assert len(model.calls) == calls


def test_a_revert_refuses_before_anything_is_adopted_and_while_an_adoption_waits(identity, monkeypatch, tmp_path):
    import pytest

    from decision_flywheel.retraining_revert import AdoptionStillWaiting, NothingAdopted, revert_current_iteration

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    with pytest.raises(NothingAdopted):
        revert_current_iteration(worker, target, principal=ROLE)
    retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    with pytest.raises(AdoptionStillWaiting):
        revert_current_iteration(worker, target, principal=ROLE)


def test_a_revert_names_only_outputs_the_iteration_changed():
    import pytest

    from decision_flywheel.iteration_transfer import NothingToPutBack, reverting_record

    adopted = {
        "id": "one",
        "versions": {"alpha": {"classifier": {"v": 2}}},
        "examples": {"alpha": ["new pool"]},
        "previous": {"alpha": {"v": 1}},
        "previousExamples": {"alpha": ["old pool"]},
    }
    record = reverting_record(adopted, identity="two", outputs=["alpha"])
    assert record["parent"] == "one" and record["versions"]["alpha"]["classifier"] == {"v": 1}
    assert record["examples"] == {"alpha": ["old pool"]} and record["previous"] == {"alpha": {"v": 2}}
    with pytest.raises(NothingToPutBack):
        reverting_record(adopted, identity="three", outputs=["beta"])
    with pytest.raises(NothingToPutBack):
        reverting_record({"id": "old", "versions": {}}, identity="four")


def test_a_task_started_to_revert_does_not_learn(monkeypatch):
    from decision_flywheel.retraining_revert import revert_requested, reverting_outputs_from

    assert not revert_requested({})
    assert revert_requested({"CYCLOTRON_RETRAIN_ACTION": " revert "})
    assert reverting_outputs_from({"CYCLOTRON_RETRAIN_REVERT_OUTPUTS": "alpha, beta,"}) == ["alpha", "beta"]
    assert reverting_outputs_from({}) is None


def unvoted_items_decided(identity_fixture, worker, sent, wrapped, config, account, count):
    async def go():
        async with client(wrapped, config, account) as http:
            for n in range(1000, 1000 + count):
                await decide(http, worker, sent, {"id": f"hn-{n}", "values": {"text": f"unvoted story {n}"}})

    asyncio.run(go())


def test_a_retrain_decides_recent_unvoted_items_with_both_versions_and_reports_how_far_the_answers_moved(
    identity, monkeypatch, tmp_path
):
    from decision_flywheel.unvoted_guard import UnvotedGuard

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    unvoted_items_decided(identity, worker, sent, wrapped, config, account, 12)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path,
        unvoted_guard=UnvotedGuard(sample_size=8),
    )
    measured = summary["unvoted"]["alpha"]
    assert measured["sampled"] == 8 and measured["accepted"]
    assert 0 <= measured["flipRate"] <= 1
    assert set(measured["labelShare"]) <= {"include", "exclude"}
    assert summary["estimate"]["requests"] > 0


def test_a_new_version_that_moves_unvoted_answers_too_far_is_refused_and_nothing_is_queued(identity, monkeypatch, tmp_path):
    from decision_flywheel.unvoted_guard import UnvotedGuard

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    unvoted_items_decided(identity, worker, sent, wrapped, config, account, 12)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    summary = retrain(
        worker,
        target,
        model=SameProvider(),
        optimizer=OptimizerAgent(Luna()),
        principal=ROLE,
        directory=tmp_path,
        unvoted_guard=UnvotedGuard(sample_size=8, maximum_flip_rate=-1.0),
    )
    value = RetrainingState(worker, account, target.run_id).read().value
    assert summary["unvoted"]["alpha"]["accepted"] is False and "changed" in summary["unvoted"]["alpha"]["reasons"][0]
    assert value["pending"] is None and value["history"][-1]["adoption"] == "not-accepted"
    assert "nobody voted on" in summary["reason"]


def test_the_unvoted_sample_skips_voted_items_and_repeats_for_the_same_seed():
    from decision_flywheel.unvoted_guard import UnvotedGuard, choose_unvoted_items, compare_unvoted, unvoted_guard_from

    rows = [{"id": f"i{n}", "values": {"text": str(n)}} for n in range(50)]
    first = choose_unvoted_items(rows, {"i3", "i4"}, 10, "seed")
    assert first == choose_unvoted_items(rows, {"i3", "i4"}, 10, "seed")
    assert len(first) == 10 and not {"i3", "i4"} & {item.id for item in first}
    assert {item.id for item in choose_unvoted_items(rows, set(), 5, "seed", recent=5)} <= {f"i{n}" for n in range(45, 50)}
    assert unvoted_guard_from({}) == UnvotedGuard()
    guard = unvoted_guard_from(
        {
            "CYCLOTRON_RETRAIN_UNVOTED_SAMPLE": "300",
            "CYCLOTRON_RETRAIN_MAXIMUM_LABEL_SHARE_SHIFT": "0.15",
            "CYCLOTRON_RETRAIN_MAXIMUM_FLIP_RATE": "0.35",
        }
    )
    assert guard == UnvotedGuard(300, 0.15, 0.35)
    before = {f"i{n}": "exclude" for n in range(10)}
    after = {**before, "i0": "include", "i1": "include", "i2": "include"}
    verdict = compare_unvoted(before, after, UnvotedGuard(300, 0.35, 0.35))
    assert verdict["flipped"] == 3 and verdict["flipRate"] == 0.3 and verdict["accepted"]
    assert verdict["labelShare"]["include"] == {"before": 0.0, "after": 0.3}
    wider = compare_unvoted(before, {**after, "i3": "include", "i4": "include"}, UnvotedGuard(300, 0.35, 0.35))
    assert not wider["accepted"] and len(wider["reasons"]) == 2


def test_a_retrain_reads_a_voted_items_newest_text_while_the_vote_stays_on_its_revision():
    from .retraining import full_votes

    class Store:
        def item_revision(self, list_id, item_id, revision):
            return {"values": {"text": "stub"}}

        def latest_item_content(self, list_id, item_id):
            return (
                {"revision": 2, "values": {"text": "the full text"}}
                if item_id == "grown"
                else {"revision": 1, "values": {"text": "stub"}}
            )

    state = {"votes": {"a": {name: {"revision": 1, "label": "include", "comment": ""} for name in ("grown", "same")}}}
    counts = {}
    votes = full_votes(Store(), "list", state, newer_text_counts=counts)
    assert {vote.item_id: vote.values["text"] for vote in votes["a"]} == {"grown": "the full text", "same": "stub"}
    assert counts == {"a": 1}


def test_a_task_started_to_freeze_sets_votes_aside_and_the_next_retrain_reports_on_them(identity, monkeypatch, tmp_path):
    from .retraining_held_out import main_held_out

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 40)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    state = RetrainingState(worker, account, target.run_id)
    state.change(lambda value: value.update(heldOut={}))
    environment = {
        "CYCLOTRON_RETRAIN_ACTION": "freeze-held-out",
        "CYCLOTRON_RETRAIN_HELD_OUT_SHARE": "0.25",
        "CYCLOTRON_RETRAIN_HELD_OUT_MINIMUM_TEXT_CHARACTERS": "0",
    }
    assert main_held_out(worker, target, environment)["alpha"]["items"] == 10
    summary = retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    held_report = summary["report"]["alpha"]["heldOut"]
    assert held_report["incoming"]["n"] == held_report["candidate"]["n"] == 10
    assert summary["report"]["alpha"]["votes"] == 30


def test_a_retrain_records_what_each_provider_was_estimated_to_cost(identity, monkeypatch, tmp_path):
    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    summary = retrain(worker, target, model=SameProvider(), optimizer=OptimizerAgent(Luna()), principal=ROLE, directory=tmp_path)
    providers = summary["spend"]["providers"]
    assert providers["typesafe"]["calls"] > 0 and providers["openai-chat"]["calls"] > 0


def test_a_retrain_that_reaches_the_cap_part_way_stops_saves_its_progress_and_spaces_the_next_one(
    identity, monkeypatch, tmp_path
):
    from .retraining_progress import ProgressKeeper
    from .retraining_progress_test import MemoryStorage
    from .retraining_spend import OUTPUT_TOKENS_ALLOWED_FOR_A_CHAT_REPLY, SpendCapReached

    worker, store, config, account, sent, target, wrapped, model = prepared(identity, monkeypatch, 24)
    check_run(worker, target, Ecs(), SETTINGS)
    monkeypatch.undo()
    monkeypatch.setattr("decision_flywheel.retraining.refuse_when_over_the_cap", lambda *arguments: None)
    storage = MemoryStorage()
    less_than_one_chat_reply = OUTPUT_TOKENS_ALLOWED_FOR_A_CHAT_REPLY * 0.5 / 1e6 / 2

    def stopped():
        retrain(
            worker,
            target,
            model=SameProvider(),
            optimizer=OptimizerAgent(Luna()),
            principal=ROLE,
            directory=tmp_path,
            maximum_dollars=less_than_one_chat_reply,
            progress_keeper=ProgressKeeper(storage, tmp_path, every_seconds=3600),
        )

    with pytest.raises(SpendCapReached):
        run_within(3600, stopped, lambda failure: record_failure(worker, target, failure))
    assert storage.archive is not None
    state = RetrainingState(worker, account, target.run_id).read().value
    assert state["pending"] is None
    assert state["history"][-1]["error"]["spend"]["estimatedDollars"] <= less_than_one_chat_reply
    monkeypatch.setenv("CYCLOTRON_RETRAIN_MINIMUM_HOURS_BETWEEN", "24")
    state["started"] = None
    assert not may_start(state, time.time() + 3600)
