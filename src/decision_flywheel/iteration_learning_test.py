import asyncio
import json
from hashlib import sha256

from .adapters.optimizer_transport import validate_optimizer_transport  # noqa: F401
from .embedded_cyclotron import ClassifierSpec, Cyclotron, CyclotronDefinition
from .embedded_cyclotron_test import Model as DecisionOnlyModel
from .embedded_cyclotron_test import item
from .iteration_learning import IterationPlan, learn_iteration
from .iteration_transfer import adopt_iteration
from .journal import encode
from .models import DecisionResult, LabeledItem
from .optimizer_agent import OptimizerAgent, OptimizerReply
from .priming_context import decode_priming, encode_priming
from .vote_examples import Vote

CONTROL_UNDER_TEST_IS_TASKS = '\\"control_under_test\\":\\"tasks\\"'


class Model(DecisionOnlyModel):
    """The scripted decision model, which also answers every decision element it is asked, by the same text cue."""

    async def classify_many(self, configs, target, training, **kwargs):
        answered = await super().classify_many(configs, target, training, **kwargs)
        cued = "yes" in target.values["text"]
        for identifier, config in configs.items():
            for task in config.tasks:
                first, last = task.labels[0], task.labels[-1]
                answered.answers[identifier][task.name] = DecisionResult(
                    first if cued else last, {first: 0.9 if cued else 0.1, last: 0.1 if cued else 0.9}
                )
        return answered


class Luna:
    """A scripted optimizer: one improved rubric, then one new decision element."""

    calls = 0

    def __call__(self, messages):
        type(self).calls += 1
        text = json.dumps(messages)
        if CONTROL_UNDER_TEST_IS_TASKS in text:
            proposal = {
                "tasks": [{"name": "beat", "labels": ["yes", "no"], "instructions": "Is it on the beat?"}],
                "rationale": "a new element",
            }
        else:
            proposal = {"rubric": "Keep what the editors keep.", "rationale": "from the votes"}
        return OptimizerReply(json.dumps(proposal), "scripted", {}, ())


USELESS_ELEMENT_NAMES = ("is-long", "has-a-quote", "mentions-a-number")


class ModelThatSeesTheLaunchCue(Model):
    """Answers the launch element from the story's text and every other element by an arbitrary hash of it."""

    async def classify_many(self, configs, target, training, **kwargs):
        answered = await DecisionOnlyModel.classify_many(self, configs, target, training, **kwargs)
        text = target.values["text"]
        for identifier, config in configs.items():
            for task in config.tasks:
                cued = (
                    "launch" in text if task.name == "is-launch" else sha256(f"{task.name}{text}".encode()).digest()[0] % 2 == 0
                )
                answered.answers[identifier][task.name] = DecisionResult(
                    task.labels[0] if cued else task.labels[-1],
                    {task.labels[0]: 0.9 if cued else 0.1, task.labels[-1]: 0.1 if cued else 0.9},
                )
        return answered


class OptimizerThatProposesTheLaunchElementAndUselessOnes(Luna):
    def __call__(self, messages):
        reply = super().__call__(messages)
        proposal = json.loads(reply.content)
        if "tasks" in proposal:
            proposal["tasks"] = [
                {"name": name, "labels": ["yes", "no"], "instructions": f"{name}?"}
                for name in ("is-launch", *USELESS_ELEMENT_NAMES)
            ]
        return OptimizerReply(json.dumps(proposal), "scripted", {}, ())


def votes_with_a_hidden_launch_rule(count, output="one"):
    rows = []
    for n in range(count):
        looks_relevant, is_launch = n % 2 == 1, (n // 2) % 2 == 1
        text = f"{'yes' if looks_relevant else 'no'} {'launch' if is_launch else 'plain'} story {n} {output}"
        rows.append(
            Vote(output, f"{output}-{n}", {"text": text}, "include" if looks_relevant and not is_launch else "exclude", "")
        )
    return tuple(rows)


def definition():
    specs = tuple(
        ClassifierSpec(name, ("include", "exclude"), f"For {name}?", positive_label="include") for name in ("one", "two")
    )
    return CyclotronDefinition("shared", specs, seed="seed")


def votes(count, output="one"):
    return tuple(
        Vote(
            output,
            f"{output}-{n}",
            {"text": f"{'yes' if n % 2 else 'no'} story {n} {output}"},
            "include" if n % 2 else "exclude",
            "said why",
        )
        for n in range(count)
    )


def priming():
    rows = {
        name: [
            LabeledItem(
                item(f"{name}-p{n}", f"{'yes' if n % 2 else 'no'} primed {n}"), "include" if n % 2 else "exclude", "trusted", {}
            )
            for n in range(8)
        ]
        for name in ("one", "two")
    }
    tasks = {spec.id: spec.task for spec in definition().classifiers}
    return encode_priming(rows, tasks)


def plan(**changes):
    values = dict(
        identity="first",
        definition=definition(),
        rubrics={},
        priming=priming(),
        votes={"one": votes(24), "two": ()},
        due=("one",),
    )
    return IterationPlan(**{**values, **changes})


def test_a_due_site_gets_every_technique_and_the_live_store_can_adopt_the_result(tmp_path):
    result = asyncio.run(learn_iteration(plan(), Model(), OptimizerAgent(Luna()), tmp_path))
    record, report = result["record"], result["report"]["one"]
    assert report["acceptance"]["accepted"]
    assert report["rubric"] == "Keep what the editors keep."
    assert report["fittedClassifier"]
    live = Cyclotron.open(tmp_path / "live", definition(), Model(), priming_examples=decode_priming(priming()))
    assert asyncio.run(adopt_iteration(live, record))["adopted"]
    assert live.wheels["one"].active.head is not None
    assert live.wheels["one"].active.config.rubric == "Keep what the editors keep."
    assert len(live.wheels["one"].active.config.example_ids) == 32
    live.close()


def test_the_element_the_optimizer_proposes_is_in_the_finished_version_and_in_the_live_store_after_adoption(tmp_path):
    result = asyncio.run(learn_iteration(plan(), Model(), OptimizerAgent(Luna()), tmp_path))
    assert [element["name"] for element in result["report"]["one"]["elements"]] == ["beat"]
    live = Cyclotron.open(tmp_path / "live", definition(), Model(), priming_examples=decode_priming(priming()))
    assert asyncio.run(adopt_iteration(live, result["record"]))["adopted"]
    assert [task.name for task in live.wheels["one"].active.config.tasks] == ["beat"]
    live.close()


def test_a_site_that_is_not_due_keeps_its_version(tmp_path):
    result = asyncio.run(learn_iteration(plan(), Model(), OptimizerAgent(Luna()), tmp_path))
    assert set(result["record"]["versions"]) == {"one"}


def test_evaluation_votes_stored_as_examples_by_an_earlier_iteration_stay_hidden_from_the_optimizer(tmp_path):
    from .vote_examples import split_votes

    rows = votes(24)
    earlier = encode_priming(
        {"one": [LabeledItem(item(v.item_id, v.values["text"]), v.label, "trusted", {}) for v in rows]},
        {spec.id: spec.task for spec in definition().classifiers},
    )
    seen = []

    class Watching(Luna):
        def __call__(self, messages):
            seen.append(json.dumps(messages))
            return super().__call__(messages)

    merged = {**priming(), "one": priming()["one"] + earlier["one"]}
    result = asyncio.run(learn_iteration(plan(priming=merged), Model(), OptimizerAgent(Watching()), tmp_path))
    assert result["record"] is not None
    _, evaluation = split_votes(rows, "seed")
    assert evaluation and seen
    assert not any(v.values["text"] in text for v in evaluation for text in seen)


def test_one_text_voted_under_two_identities_counts_once(tmp_path):
    rows = votes(24) + (Vote("one", "one-copy", {"text": votes(24)[0].values["text"]}, "exclude", ""),)
    result = asyncio.run(learn_iteration(plan(votes={"one": rows, "two": ()}), Model(), OptimizerAgent(Luna()), tmp_path))
    assert result["report"]["one"]["votes"] == 24
    assert result["record"] is not None


def test_when_a_primed_store_accepts_two_sites_both_classifiers_survive_the_next_live_decision(tmp_path):
    from dataclasses import asdict

    both = {"one": votes(24), "two": votes(24, "two")}
    live = Cyclotron.open(tmp_path / "live", definition(), Model(), max_requests=None)
    asyncio.run(live.add_priming_examples(decode_priming(priming()), added_by="editor"))
    current = {cid: json.loads(encode(asdict(wheel.active))) for cid, wheel in live.wheels.items()}
    result = asyncio.run(
        learn_iteration(
            plan(votes=both, due=("one", "two"), live=current, priming=priming()),
            Model(),
            OptimizerAgent(Luna()),
            tmp_path / "learn",
        )
    )
    assert asyncio.run(adopt_iteration(live, result["record"]))["adopted"]
    versions = {cid: wheel.active.fingerprint for cid, wheel in live.wheels.items()}
    live.close()
    model = Model()
    reopened = Cyclotron.open(tmp_path / "live", definition(), model, max_requests=None)
    asyncio.run(reopened.decide(item("brand-new", "yes brand new")))
    assert model.calls == 1
    assert {cid: wheel.active.fingerprint for cid, wheel in reopened.wheels.items()} == versions
    assert all(wheel.active.head is not None for wheel in reopened.wheels.values())
    reopened.close()


def test_a_fitted_incoming_version_is_scored_with_its_classifier_not_its_raw_answers(tmp_path, monkeypatch):
    from dataclasses import asdict

    first = asyncio.run(learn_iteration(plan(), Model(), OptimizerAgent(Luna()), tmp_path / "one"))
    live = Cyclotron.open(tmp_path / "live", definition(), Model(), priming_examples=decode_priming(priming()), max_requests=None)
    asyncio.run(adopt_iteration(live, first["record"]))
    current = {cid: json.loads(encode(asdict(wheel.active))) for cid, wheel in live.wheels.items()}
    stored = json.loads(live.root_storage.meta("priming_examples")[0])
    live.close()
    predicted = []
    from . import head as head_module

    real = head_module.LearnedHead.predict

    def counted(self, *args, **kwargs):
        predicted.append(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(head_module.LearnedHead, "predict", counted)
    second = asyncio.run(
        learn_iteration(
            plan(identity="second", parent="first", live=current, priming=stored),
            Model(),
            OptimizerAgent(Luna()),
            tmp_path / "two",
        )
    )
    assert second["record"]["parent"] == "first"
    assert current["one"]["head"]["refitted_cyclotron_fingerprint"] in {h.refitted_cyclotron_fingerprint for h in predicted}


def test_a_ceiling_on_votes_keeps_the_same_ones_every_time_and_leaves_smaller_sets_alone():
    from .iteration_learning import usable_votes

    task = definition().classifiers[0].task
    rows = votes(300)
    first = usable_votes(rows, task, "seed", 100)
    assert len(first) == 100 and first == usable_votes(rows, task, "seed", 100)
    assert usable_votes(rows, task, "seed", 500) == usable_votes(rows, task, "seed")
    assert {vote.item_id for vote in first} != {vote.item_id for vote in usable_votes(rows, task, "other", 100)}


def test_a_ceiling_on_votes_shrinks_what_a_site_learns_from(tmp_path):
    result = asyncio.run(
        learn_iteration(
            plan(votes={"one": votes(120), "two": ()}, maximum_votes_per_output=40), Model(), OptimizerAgent(Luna()), tmp_path
        )
    )
    assert result["report"]["one"]["votes"] == 40


def test_when_two_outputs_are_adopted_the_first_is_judged_again_with_the_second_in_the_request(tmp_path):
    both = {"one": votes(24), "two": votes(24, "two")}
    result = asyncio.run(learn_iteration(plan(votes=both, due=("one", "two")), Model(), OptimizerAgent(Luna()), tmp_path))
    assert result["record"] is not None
    assert "jointCheck" in result["report"]["one"] and "jointCheck" not in result["report"]["two"]


def test_an_earlier_output_that_is_worse_with_the_later_one_live_refuses_the_whole_iteration(tmp_path, monkeypatch):
    from . import iteration_learning

    real = iteration_learning.accept_iteration

    def refuse_joint_checks(votes, incoming, candidate, *, total_votes):
        verdict = real(votes, incoming, candidate, total_votes=total_votes)
        return {**verdict, "accepted": False} if total_votes == 0 else verdict

    monkeypatch.setattr(iteration_learning, "accept_iteration", refuse_joint_checks)
    both = {"one": votes(24), "two": votes(24, "two")}
    result = asyncio.run(learn_iteration(plan(votes=both, due=("one", "two")), Model(), OptimizerAgent(Luna()), tmp_path))
    assert result["record"] is None
    assert "one" in result["reason"] and "two" not in result["reason"]


def test_only_the_element_that_detects_the_hidden_rule_stays_and_the_useless_ones_are_dropped(tmp_path):
    result = asyncio.run(
        learn_iteration(
            plan(votes={"one": votes_with_a_hidden_launch_rule(160), "two": ()}),
            ModelThatSeesTheLaunchCue(),
            OptimizerAgent(OptimizerThatProposesTheLaunchElementAndUselessOnes()),
            tmp_path,
        )
    )
    report = result["report"]["one"]
    assert [element["name"] for element in report["elements"]] == ["is-launch"]
    assert report["elementsAdded"] == ["is-launch"] and report["elementsRemoved"] == []
    assert report["elementVerdicts"]["is-launch"]["kept"]
    assert not any(report["elementVerdicts"][name]["kept"] for name in USELESS_ELEMENT_NAMES)
    assert all(report["elementVerdicts"][name]["reason"] for name in USELESS_ELEMENT_NAMES)
    assert report["acceptance"]["accepted"]


def test_an_element_that_adds_nothing_to_the_main_decision_is_dropped_with_its_reason_recorded():
    from .element_selection import select_elements_from_answers

    main = [0.8 if n % 2 else 0.2 for n in range(60)]
    votes_as_positive = [n % 2 == 1 for n in range(60)]
    noise = [[0.9 if sha256(f"noise{n}".encode()).digest()[0] % 2 else 0.1] for n in range(60)]
    selection = select_elements_from_answers(main, votes_as_positive, {"noise": noise})
    assert selection.kept_names == () and selection.dropped_names == ("noise",)
    assert "not above zero" in selection.verdicts["noise"]["reason"]


def test_an_element_proposed_from_the_rubric_is_tried_with_the_optimizers_and_kept_when_it_helps(tmp_path):
    from .rubric_elements import RubricElement

    from_the_rubric = RubricElement(
        "is-launch", "Is this story a launch post for a product, model or feature?", "quoted", "exclude"
    )
    result = asyncio.run(
        learn_iteration(
            plan(votes={"one": votes_with_a_hidden_launch_rule(160), "two": ()}, rubric_elements={"one": (from_the_rubric,)}),
            ModelThatSeesTheLaunchCue(),
            OptimizerAgent(Luna()),
            tmp_path,
        )
    )
    report = result["report"]["one"]
    assert report["rubricElements"] == [{"name": "is-launch", "leans": "exclude", "kept": True}]
    assert "is-launch" in [element["name"] for element in report["elements"]]
    assert report["acceptance"]["accepted"]
