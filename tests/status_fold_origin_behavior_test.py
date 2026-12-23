"""Executable Gherkin contract: a status fold saved under an earlier configuration shape still resumes."""

import hashlib
import json
from types import SimpleNamespace

import pytest
from pytest_bdd import given, scenarios, then, when

from decision_flywheel.classifier_config import ClassifierConfig
from decision_flywheel.cyclotron_status import _plain, initial_snapshot
from decision_flywheel.cyclotron_status_test import TASK, FakeModel
from decision_flywheel.flywheel import DecisionFlywheel

scenarios("features/status_fold_origin.feature")


def origin(labels, start):
    return hashlib.sha256(json.dumps([labels, start], sort_keys=True).encode()).hexdigest()


@pytest.fixture
def lab(tmp_path):
    return SimpleNamespace(path=tmp_path)


@given("a status fold saved when the configuration had no context field")
def saved(lab):
    wheel = DecisionFlywheel(lab.path / "wheel.sqlite", ClassifierConfig(TASK), FakeModel())
    lab.snapshot = initial_snapshot(wheel)
    wheel.close()
    legacy = json.loads(json.dumps(lab.snapshot, sort_keys=True))
    del legacy["config"]["context_field"]
    lab.saved_origin = origin(list(TASK.labels), legacy)


@when("the classifier's current snapshot is compared with the saved one")
def compare(lab):
    lab.current_origin = origin(list(TASK.labels), _plain(lab.snapshot))


@then("it is the same classifier, so the fold resumes from its cursor")
def same(lab):
    assert lab.current_origin == lab.saved_origin
