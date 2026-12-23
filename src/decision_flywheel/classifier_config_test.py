"""Specs for the three independently adjustable decision request parts."""

import pytest

from .classifier_config import ClassifierConfig
from .models import DecisionTask, Item, LabeledItem

TASK = DecisionTask("inclusion", ("include", "exclude"), "Should this item be included?")
POOL = (
    LabeledItem(Item("yes", {"text": "Practical paper"}), "include"),
    LabeledItem(Item("no", {"text": "Other paper"}), "exclude"),
)


def test_the_initial_classifier_has_no_invented_rubric_or_examples():
    config = ClassifierConfig(TASK)
    request = config.request(Item("target", {"text": "New paper"}), POOL)
    assert request["state"] == {"target": {"text": "New paper"}, "rubric": "", "examples": []}
    assert list(request["questions"]) == ["decision"]


def test_a_papers_knowledge_base_subject_is_a_valid_feature_separate_from_its_inclusion_decision():
    parent = ClassifierConfig(TASK)
    proposal = {
        "rationale": "The human accepted papers about knowledge bases.",
        "rubric": "Prefer research about knowledge bases.",
        "tasks": [
            {"name": "about_knowledge_bases", "instructions": "Is this paper about knowledge bases?", "labels": ["yes", "no"]}
        ],
    }
    child = parent.apply(proposal, POOL)
    request = child.request(Item("new", {"text": "A paper about knowledge bases"}), POOL)
    assert request["questions"]["decision"]["options"] == ["include", "exclude"]
    feature = request["questions"]["about_knowledge_bases"]
    assert feature["instructions"].startswith("Is this paper about knowledge bases?")
    assert feature["options"] == ["yes", "no"]
    assert parent.tasks == ()


def test_a_proposal_changes_all_three_parts_and_preserves_the_parent_version():
    parent = ClassifierConfig(TASK)
    child = parent.apply(
        {
            "rationale": "Practical recent work",
            "rubric": "Practical work",
            "example_ids": ["yes", "no"],
            "tasks": [{"name": "practical", "instructions": "Is there an implementation?", "labels": ["yes", "no"]}],
        },
        POOL,
    )
    request = child.request(Item("new", {"text": "New paper"}), POOL)
    assert request["state"]["rubric"] == "Practical work"
    assert [row["label"] for row in request["state"]["examples"]] == ["include", "exclude"]
    assert request["questions"]["practical"]["options"] == ["yes", "no"]
    assert "state.rubric" in request["questions"]["decision"]["instructions"]
    assert child.parent_fingerprint == parent.fingerprint
    assert parent.rubric == ""


@pytest.mark.parametrize(
    "proposal",
    [
        {"weights": [1]},
        {"example_ids": ["unknown"]},
        {"provenance": {}},
        {"calibration": {"temperature": 1}},
        {"example_ids": ["yes", "yes"]},
        {"rubric": 123},
        {"dynamic_elements": ["execute_python"]},
        {"tasks": [{"name": "decision", "instructions": "x", "labels": ["y", "n"]}]},
    ],
)
def test_invalid_proposals_cannot_modify_the_active_classifier(proposal):
    parent = ClassifierConfig(TASK)
    with pytest.raises(ValueError):
        parent.apply(proposal, POOL)
    assert parent == ClassifierConfig(TASK)


def test_examples_matching_the_target_by_id_or_normalized_text_are_never_sent():
    config = ClassifierConfig(TASK, example_ids=("yes", "no"))
    request = config.request(Item("alias", {"text": " PRACTICAL  paper "}), POOL)
    assert [row["label"] for row in request["state"]["examples"]] == ["exclude"]


def test_dynamic_time_requires_an_explicit_aware_request_instant():
    from datetime import datetime, timezone

    config = ClassifierConfig(TASK).apply({"dynamic_elements": ["current_datetime"]}, POOL)
    with pytest.raises(ValueError, match="aware"):
        config.request(Item("new", {"text": "New"}), POOL)
    request = config.request(Item("new", {"text": "New"}), POOL, now=datetime(2026, 10, 5, tzinfo=timezone.utc))
    assert request["state"]["current_datetime"] == "2026-10-05T00:00:00Z"


def test_a_configuration_without_context_keeps_its_fingerprint_and_one_with_context_differs():
    import hashlib
    import json
    from dataclasses import asdict

    task = DecisionTask("decision", ("yes", "no"), "Relevant?")
    plain = ClassifierConfig(task, rubric="r")
    stored = {
        key: value for key, value in asdict(plain).items() if key != "context_field"
    }  # what every stored configuration was fingerprinted from before the field existed
    before = hashlib.sha256(json.dumps(stored, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    assert plain.fingerprint == before
    assert ClassifierConfig(task, rubric="r", context_field="context_a").fingerprint != before


def test_the_context_field_is_state_only_when_the_target_carries_it():
    task = DecisionTask("decision", ("yes", "no"), "Relevant?")
    config = ClassifierConfig(task, context_field="context_a")
    assert config.state({"text": "x", "context_a": "near a cluster"}, [])["context"] == "near a cluster"
    assert "context" not in config.state({"text": "x"}, [])
