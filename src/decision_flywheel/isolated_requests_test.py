import asyncio
from dataclasses import replace

from .batched_classification import BatchedAnswers, batch_request
from .classifier_config import ClassifierConfig
from .models import DecisionResult, DecisionTask, Item, LabeledItem
from .request_composition import request_bytes
from .shared_decisions import SharedDecisions

LABELS = ("include", "exclude")
TARGET = Item("target", {"text": "A new model launches today"})


class RecordingModel:
    model_identity = "recording"

    def __init__(self):
        self.seen = []

    async def classify_many(self, configs, target, training, **keywords):
        self.seen.append({cid: config for cid, config in configs.items()})
        answers = {cid: {"decision": DecisionResult("include", {"include": 0.8, "exclude": 0.2})} for cid in configs}
        return BatchedAnswers(answers, "recording", {"input_tokens": 10, "output_tokens": 1}, 1.0)


def config_with(rubric, example_ids=(), tasks=()):
    return ClassifierConfig(DecisionTask("topic", LABELS, "Is it relevant?"), example_ids=example_ids, rubric=rubric, tasks=tasks)


def pool_of(count, prefix, size=400):
    return tuple(
        LabeledItem(
            Item(f"{prefix}-{n}", {"text": f"{prefix} text {n}", "title": f"{prefix} title {n}", "summary": "x" * size}),
            LABELS[n % 2],
        )
        for n in range(count)
    )


def three_outputs(rubric_of_first="rubric one"):
    pools = {"first": pool_of(6, "first"), "second": pool_of(6, "second"), "third": pool_of(6, "third")}
    configs = {
        "first": config_with(rubric_of_first, tuple(row.item.id for row in pools["first"])),
        "second": config_with("rubric two", tuple(row.item.id for row in pools["second"])),
        "third": config_with("rubric three", tuple(row.item.id for row in pools["third"])),
    }
    return configs, pools


def request_of(output, configs, pools):
    request, _ = batch_request({output: configs[output]}, TARGET, {output: pools[output]})
    return request


def test_changing_one_outputs_rubric_questions_or_examples_never_changes_another_outputs_request(tmp_path):
    before_configs, before_pools = three_outputs()
    changed_configs, changed_pools = three_outputs("a different rubric for the first output")
    changed_configs["first"] = replace(
        changed_configs["first"], tasks=(DecisionTask("launch", LABELS, "Is it a product launch?"),)
    )
    changed_pools["first"] = pool_of(3, "first-new")
    changed_configs["first"] = replace(changed_configs["first"], example_ids=tuple(r.item.id for r in changed_pools["first"]))

    def fingerprints(configs, pools, isolated):
        shared = SharedDecisions(
            tmp_path / f"{isolated}-{len(pools['first'])}.sqlite",
            RecordingModel(),
            max_requests=None,
            observer=lambda _: None,
            isolated_requests=isolated,
        )
        shared.bind_context(configs, pools)
        try:
            return {
                output: shared.adapter(output).request_fingerprint(configs[output], TARGET, pools[output])
                for output in ("second", "third")
            }
        finally:
            shared.close()

    assert fingerprints(before_configs, before_pools, True) == fingerprints(changed_configs, changed_pools, True)
    assert fingerprints(before_configs, before_pools, False) != fingerprints(changed_configs, changed_pools, False)


def test_an_isolated_decision_asks_the_model_once_per_output_with_only_that_outputs_config(tmp_path):
    configs, pools = three_outputs()
    model = RecordingModel()
    shared = SharedDecisions(tmp_path / "s.sqlite", model, max_requests=None, observer=lambda _: None, isolated_requests=True)
    payload, _ = asyncio.run(shared.prepare(configs, TARGET, pools))
    assert sorted(list(seen)[0] for seen in model.seen) == ["first", "second", "third"]
    assert all(len(seen) == 1 for seen in model.seen)
    assert set(payload["result"]["answers"]) == {"first", "second", "third"}
    assert payload["result"]["usage"] == {"input_tokens": 30, "output_tokens": 3}
    assert shared.requests == 3
    for output in configs:
        answers = asyncio.run(shared.adapter(output).classify(configs[output], TARGET, pools[output]))
        assert answers.answers["decision"].label == "include"
    shared.close()


def test_after_one_outputs_change_only_that_outputs_request_is_paid_for_again(tmp_path):
    configs, pools = three_outputs()
    model = RecordingModel()
    shared = SharedDecisions(tmp_path / "s.sqlite", model, max_requests=None, observer=lambda _: None, isolated_requests=True)
    asyncio.run(shared.prepare(configs, TARGET, pools))
    changed = {**configs, "first": replace(configs["first"], rubric="changed")}
    asyncio.run(shared.prepare(changed, TARGET, pools))
    assert shared.requests == 4
    shared.close()


def test_a_single_output_is_decided_the_same_either_way(tmp_path):
    configs, pools = three_outputs()
    only = {"first": configs["first"]}
    plain = SharedDecisions(tmp_path / "a.sqlite", RecordingModel(), max_requests=None, observer=lambda _: None)
    isolated = SharedDecisions(
        tmp_path / "b.sqlite", RecordingModel(), max_requests=None, observer=lambda _: None, isolated_requests=True
    )
    asyncio.run(plain.prepare(only, TARGET, {"first": pools["first"]}))
    asyncio.run(isolated.prepare(only, TARGET, {"first": pools["first"]}))
    assert plain.identity == isolated.identity
    plain.close()
    isolated.close()


def test_what_isolation_costs_per_decision_measured_on_requests_built_from_fake_data():
    from .request_composition import DECISION_REQUEST_BYTES

    sizes = {"machines": 1300, "shipped": 2600, "threat": 50, "anthus": 8}
    pools = {name: pool_of(count, name, size=600) for name, count in sizes.items()}
    configs = {name: config_with("a rubric of some length. " * 80, tuple(row.item.id for row in pools[name])) for name in sizes}
    joint, _ = batch_request(configs, TARGET, pools)
    separate = {name: batch_request({name: configs[name]}, TARGET, {name: pools[name]})[0] for name in sizes}
    joint_bytes = request_bytes(joint)
    separate_bytes = {name: request_bytes(request) for name, request in separate.items()}
    ratio = sum(separate_bytes.values()) / joint_bytes
    print({"jointBytes": joint_bytes, "separateBytes": separate_bytes, "totalRatio": round(ratio, 2)})
    assert joint_bytes <= DECISION_REQUEST_BYTES
    assert all(size <= DECISION_REQUEST_BYTES for size in separate_bytes.values())
    assert 1.0 < ratio < len(sizes) + 0.5
