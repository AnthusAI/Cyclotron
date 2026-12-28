"""A free rehearsal, with scripted models, of a retrain that teaches every site together and scores no optimizer trial.

It runs the learning, adopts the record in a live store, decides new items and checks what the live store really used,
then puts the replaced versions back and checks the live decisions went back with them.
"""

import asyncio

import pytest

from .embedded_cyclotron import Cyclotron
from .embedded_cyclotron_test import item
from .iteration_learning import learn_iteration
from .iteration_learning_test import (
    Luna,
    ModelThatSeesTheLaunchCue,
    definition,
    plan,
    priming,
    votes_with_a_hidden_launch_rule,
)
from .iteration_transfer import adopt_iteration, reverting_record
from .optimizer_agent import OptimizerAgent
from .priming_context import decode_priming
from .rubric_elements import RubricElement

RUBRICS = {"one": "Launch announcements are out of scope for one.", "two": "Launch announcements are out of scope for two."}
LAUNCH_ELEMENT_FOR = {
    output: RubricElement("is-launch", "Is the item a launch announcement?", RUBRICS[output], "exclude") for output in RUBRICS
}
LAUNCH_ITEM = "yes launch story fresh"


class WatchedModel(ModelThatSeesTheLaunchCue):
    def __init__(self):
        super().__init__()
        self.requests = []

    async def classify_many(self, configs, target, training, **kwargs):
        self.requests.append({cid: (config.rubric, tuple(task.name for task in config.tasks)) for cid, config in configs.items()})
        return await super().classify_many(configs, target, training, **kwargs)


def teaching_every_site_together(together=False, final_refit=True):
    return plan(
        votes={output: votes_with_a_hidden_launch_rule(160, output) for output in RUBRICS},
        due=tuple(RUBRICS),
        rubrics=dict(RUBRICS),
        rubric_elements={output: (element,) for output, element in LAUNCH_ELEMENT_FOR.items()},
        optimizer_trials=False,
        together=together,
        final_refit=final_refit,
    )


def last_prediction(live, output):
    return live.wheels[output].events_of(("prediction",))[-1]


@pytest.mark.parametrize("together,final_refit", [(False, True), (True, True), (True, False)])
def test_every_site_is_taught_without_a_trial_then_decides_with_what_it_learned_and_goes_back_after_a_revert(
    tmp_path, together, final_refit
):
    Luna.calls = 0
    result = asyncio.run(
        learn_iteration(
            teaching_every_site_together(together, final_refit), ModelThatSeesTheLaunchCue(), OptimizerAgent(Luna()), tmp_path
        )
    )
    assert Luna.calls == 0
    assert set(result["record"]["versions"]) == set(RUBRICS)
    for output in RUBRICS:
        report = result["report"][output]
        assert report["acceptance"]["accepted"] and report["optimizerTrials"] is False
        assert report["baseline"]["majorityLabel"] == "exclude"
        assert report["baseline"]["candidateBeatsMajority"]
        assert [row["name"] for row in report["rubricElements"]] == ["is-launch"]

    model = WatchedModel()
    live = Cyclotron.open(tmp_path / "live", definition(), model, priming_examples=decode_priming(priming()), max_requests=None)
    before = asyncio.run(live.decide(item("before-adoption", LAUNCH_ITEM)))
    assert {before.results[output].label for output in RUBRICS} == {"include"}
    assert all(not last_prediction(live, output)["fitted_head"] for output in RUBRICS)

    assert asyncio.run(adopt_iteration(live, result["record"]))["adopted"]
    after = asyncio.run(live.decide(item("after-adoption", LAUNCH_ITEM)))
    assert {after.results[output].label for output in RUBRICS} == {"exclude"}
    for output in RUBRICS:
        prediction = last_prediction(live, output)
        assert prediction["fitted_head"] and prediction["decision_model_label"] == "include" and prediction["label"] == "exclude"
        assert model.requests[-1][output] == (live.wheels[output].active.config.rubric, ("is-launch",))
        assert live.wheels[output].active.config.rubric == RUBRICS[output]

    reverting = reverting_record(result["record"], identity="back")
    assert asyncio.run(adopt_iteration(live, reverting))["adopted"]
    back = asyncio.run(live.decide(item("after-revert", LAUNCH_ITEM)))
    assert {back.results[output].label for output in RUBRICS} == {"include"}
    for output in RUBRICS:
        assert not last_prediction(live, output)["fitted_head"]
        assert model.requests[-1][output][1] == ()
    live.close()
