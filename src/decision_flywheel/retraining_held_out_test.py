"""Frozen votes are chosen reproducibly, never reach learning, and every retrain is scored on them."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from .embedded_cyclotron_test import item
from .iteration_learning import learn_iteration
from .iteration_learning_test import Luna, Model, definition, plan, priming, votes
from .models import LabeledItem
from .optimizer_agent import OptimizerAgent
from .priming_context import encode_priming
from .retraining_held_out import (
    HeldOutSetAlreadyFrozen,
    NoHeldOutSet,
    extend_held_out_sets,
    freeze_held_out_sets,
    held_out_score,
    held_out_votes,
)
from .vote_examples import Vote

LONG_ENOUGH = " padding" * 40


class Store:
    def __init__(self):
        self.texts = {}

    def add(self, item_id, text):
        self.texts[item_id] = text

    def item_revision(self, list_id, item_id, revision):
        return {"values": {"text": self.texts[item_id]}}


class State:
    def __init__(self):
        self.value = {"votes": {"one": {}}, "seen": {}}

    def read(self):
        return SimpleNamespace(value=self.value)

    def change(self, apply):
        apply(self.value)
        return self.value


def voted(store, state, item_ids, *, recorded_by="person", text_suffix=LONG_ENOUGH):
    for number, item_id in enumerate(item_ids):
        store.add(item_id, f"story {item_id}{text_suffix}")
        state.value["votes"]["one"][item_id] = {
            "revision": 1,
            "label": "include" if number % 2 else "exclude",
            "recordedBy": recorded_by,
        }


def frozen_ids(state):
    return set(state.value["heldOut"]["one"]["items"])


def test_the_same_seed_freezes_the_same_share_of_each_label():
    chosen = []
    for _ in range(2):
        store, state = Store(), State()
        voted(store, state, [f"item-{n}" for n in range(40)])
        summary = freeze_held_out_sets(store, "list", state, definition(), share=0.25)
        assert summary["one"]["labels"] == {"exclude": 5, "include": 5}
        chosen.append(frozen_ids(state))
    assert chosen[0] == chosen[1]


def test_votes_recorded_by_agents_are_as_eligible_as_votes_recorded_by_people():
    store, state = Store(), State()
    voted(store, state, [f"person-{n}" for n in range(20)])
    voted(store, state, [f"agent-{n}" for n in range(20)], recorded_by="agent")
    summary = freeze_held_out_sets(store, "list", state, definition(), share=0.5)
    assert summary["one"]["recorders"]["person"] and summary["one"]["recorders"]["agent"]


def test_the_operator_can_limit_the_set_to_some_recorders():
    store, state = Store(), State()
    voted(store, state, [f"person-{n}" for n in range(20)])
    voted(store, state, [f"agent-{n}" for n in range(20)], recorded_by="agent")
    freeze_held_out_sets(store, "list", state, definition(), share=0.5, recorder_kinds=("person",))
    assert all(item_id.startswith("person-") for item_id in frozen_ids(state))


def test_items_with_little_text_are_never_frozen():
    store, state = Store(), State()
    voted(store, state, [f"short-{n}" for n in range(20)], text_suffix="")
    voted(store, state, [f"long-{n}" for n in range(20)])
    freeze_held_out_sets(store, "list", state, definition(), share=0.5)
    assert frozen_ids(state) and all(item_id.startswith("long-") for item_id in frozen_ids(state))


def test_freezing_twice_is_refused_and_only_extending_adds_later_votes():
    store, state = Store(), State()
    with pytest.raises(NoHeldOutSet):
        extend_held_out_sets(store, "list", state, definition())
    voted(store, state, [f"first-{n}" for n in range(20)])
    freeze_held_out_sets(store, "list", state, definition(), share=0.5)
    first = frozen_ids(state)
    with pytest.raises(HeldOutSetAlreadyFrozen):
        freeze_held_out_sets(store, "list", state, definition(), share=0.5)
    voted(store, state, [f"later-{n}" for n in range(20)])
    voted(store, state, [f"learned-{n}" for n in range(20)])
    state.value["seen"]["one"] = {f"learned-{n}": "include" for n in range(20)}
    extend_held_out_sets(store, "list", state, definition())
    added = frozen_ids(state) - first
    assert len(added) == 10 and all(item_id.startswith("later-") for item_id in added)


def test_a_frozen_vote_keeps_the_label_it_was_frozen_with():
    store, state = Store(), State()
    voted(store, state, [f"item-{n}" for n in range(20)])
    freeze_held_out_sets(store, "list", state, definition(), share=0.5)
    before = {vote.item_id: vote.label for vote in held_out_votes(store, "list", state.value)["one"]}
    for row in state.value["votes"]["one"].values():
        row["label"] = "include"
    assert {vote.item_id: vote.label for vote in held_out_votes(store, "list", state.value)["one"]} == before


def test_the_score_carries_a_count_an_interval_and_each_recorder_apart():
    rows = (Vote("one", "a", {}, "include", recorded_by="person"), Vote("one", "b", {}, "include", recorded_by="agent"))
    score = held_out_score(rows, {"a": "include", "b": "exclude"})
    assert (score["n"], score["agreed"], score["rate"]) == (2, 1, 0.5)
    assert score["interval"][0] < 0.5 < score["interval"][1]
    assert score["byRecorder"]["agent"]["agreed"] == 0 and score["byRecorder"]["unknown"]["n"] == 0


class Recording(Model):
    def __init__(self):
        super().__init__()
        self.examples_sent = []

    async def classify_many(self, configs, target, training, **kwargs):
        for identifier, config in configs.items():
            self.examples_sent.extend(row[1] for row in config.eligible_examples(target, training[identifier]))
        return await super().classify_many(configs, target, training, **kwargs)


class Reading(Luna):
    def __init__(self):
        self.messages = []

    def __call__(self, messages):
        self.messages.append(json.dumps(messages))
        return super().__call__(messages)


def frozen(count=8):
    return tuple(
        Vote("one", f"held-{n}", {"text": f"{'yes' if n % 2 else 'no'} frozen story {n}"}, "include" if n % 2 else "exclude")
        for n in range(count)
    )


@pytest.mark.parametrize("together", [False, True])
def test_a_frozen_vote_reaches_no_learning_or_refit_input_and_both_versions_are_scored_on_it(tmp_path, together):
    held = frozen()
    model, optimizer = Recording(), Reading()
    result = asyncio.run(
        learn_iteration(
            plan(
                votes={"one": votes(24) + held, "two": ()},
                held_out={"one": held},
                together=together,
                optimizer_trials=not together,
            ),
            model,
            OptimizerAgent(optimizer),
            tmp_path,
        )
    )
    assert model.examples_sent
    assert "frozen story" not in json.dumps(model.examples_sent)
    assert not any("frozen story" in message for message in optimizer.messages)
    assert not {vote.item_id for vote in held} & set(result["record"]["voted"])
    report = result["report"]["one"]
    assert report["votes"] == 24
    for side in ("incoming", "candidate"):
        assert report["heldOut"][side]["n"] == 8 and len(report["heldOut"][side]["interval"]) == 2
    assert report["heldOut"]["learnedBeforeFreezing"] == 0


def test_a_frozen_item_that_was_already_an_example_is_taken_out_of_the_new_version(tmp_path):
    held = frozen()
    tasks = {spec.id: spec.task for spec in definition().classifiers}
    earlier = encode_priming(
        {"one": [LabeledItem(item(v.item_id, v.values["text"]), v.label, "trusted", {}) for v in held]}, tasks
    )
    optimizer = Reading()
    result = asyncio.run(
        learn_iteration(
            plan(priming={**priming(), "one": priming()["one"] + earlier["one"]}, held_out={"one": held}),
            Model(),
            OptimizerAgent(optimizer),
            tmp_path,
        )
    )
    adopted_version = result["record"]["versions"]["one"]["classifier"]
    assert not {vote.item_id for vote in held} & set(adopted_version["config"]["example_ids"])
    assert "frozen story" not in json.dumps(result["record"]["examples"]["one"])
    assert not any("frozen story" in message for message in optimizer.messages)
    assert result["report"]["one"]["heldOut"]["learnedBeforeFreezing"] == 8
