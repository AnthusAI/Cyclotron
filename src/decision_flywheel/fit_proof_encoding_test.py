import asyncio
import json

from .embedded_cyclotron import Cyclotron
from .fit_proof_encoding import LEFT_OUT, compact_classifier, expand_classifier
from .iteration_learning import learn_iteration
from .iteration_learning_test import Luna, ModelThatSeesTheLaunchCue, definition, plan, priming, votes_with_a_hidden_launch_rule
from .iteration_transfer import adopt_iteration
from .journal import encode
from .optimizer_agent import OptimizerAgent
from .priming_context import decode_priming
from .rubric_elements import RubricElement


def learned(tmp_path):
    taught = plan(
        votes={"one": votes_with_a_hidden_launch_rule(120, "one"), "two": ()},
        rubrics={"one": "Launch announcements are out of scope."},
        rubric_elements={
            "one": (
                RubricElement(
                    "is-launch", "Is the item a launch announcement?", "Launch announcements are out of scope.", "exclude"
                ),
            )
        },
        optimizer_trials=False,
    )
    return asyncio.run(learn_iteration(taught, ModelThatSeesTheLaunchCue(), OptimizerAgent(Luna()), tmp_path))


def test_a_fit_proof_is_stored_as_the_items_each_row_left_out_and_expands_to_exactly_what_it_was(tmp_path):
    result = learned(tmp_path)
    stored = result["record"]["versions"]["one"]["classifier"]
    assert LEFT_OUT in stored["head"]["out_of_fold"] and "fit_ids" not in stored["head"]["out_of_fold"]
    expanded = expand_classifier(stored)
    assert compact_classifier(expanded) == stored
    assert expand_classifier(compact_classifier(expanded)) == expanded
    assert len(encode(stored)) * 4 < len(encode(expanded))


def test_an_expanded_proof_is_the_same_classifier_and_the_live_store_adopts_the_compact_record(tmp_path):
    result = learned(tmp_path)
    live = Cyclotron.open(
        tmp_path / "live", definition(), ModelThatSeesTheLaunchCue(), priming_examples=decode_priming(priming())
    )
    adopted = asyncio.run(adopt_iteration(live, json.loads(encode(result["record"]))))
    assert adopted["adopted"]
    assert adopted["versions"]["one"] == result["report"]["one"]["version"] == live.wheels["one"].active.fingerprint
    live.close()


def test_a_proof_that_does_not_follow_the_rule_is_stored_as_it_is(tmp_path):
    stored = learned(tmp_path)["record"]["versions"]["one"]["classifier"]
    expanded = expand_classifier(stored)
    expanded["head"]["out_of_fold"]["fit_ids"][0] = list(reversed(expanded["head"]["out_of_fold"]["fit_ids"][0]))
    assert compact_classifier(expanded) is expanded


def test_a_classifier_without_a_head_is_left_alone():
    plain = {"config": {}, "head": None}
    assert compact_classifier(plain) is plain and expand_classifier(plain) is plain
