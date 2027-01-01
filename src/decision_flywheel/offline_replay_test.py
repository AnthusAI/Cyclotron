"""A run exported from the real hosted stores replays on disk, and a repeat of it costs nothing."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from . import account_sessions_test
from .iteration_learning_test import Luna
from .offline_replay import REPORT_FILE, ReplayIncomplete, replay
from .retraining import read_state
from .retraining_held_out import FREEZE_ACTION, main_held_out
from .retraining_test import SameProvider, prepared, scripted_embedding
from .run_export import ReadOnlyHostedStores, ReadOnlyS3, export_run

identity = account_sessions_test.identity

REPLAY_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "replay_retrain.py"


class ScriptedOptimizer(Luna):
    """The scripted optimizer, also wording the root cause topics."""

    def __call__(self, messages):
        system = messages[0]["content"]
        for marker, field in (("agree or differ", "explanation"), ('{"label"', "label"), ('{"cause"', "cause")):
            if marker in system:
                type(self).calls += 1
                return self.reply(json.dumps({field: "scripted " + field}))
        return super().__call__(messages)

    @staticmethod
    def reply(content):
        from .optimizer_agent import OptimizerReply

        return OptimizerReply(content, "scripted", {}, ())


class CountingModel(SameProvider):
    def __init__(self):
        super().__init__()
        self.asked = 0

    async def classify_many(self, *args, **kwargs):
        self.asked += 1
        return await super().classify_many(*args, **kwargs)


def exported_run(identity, monkeypatch, tmp_path, *, held_out=False):
    worker, _, _, account, _, target, *_ = prepared(identity, monkeypatch, 24)
    monkeypatch.undo()
    if held_out:
        freezing = {"CYCLOTRON_RETRAIN_ACTION": FREEZE_ACTION, "CYCLOTRON_RETRAIN_HELD_OUT_MINIMUM_TEXT_CHARACTERS": "0"}
        main_held_out(worker, target, freezing)
    stores = ReadOnlyHostedStores(worker.s3, worker.config.books_bucket, worker.config.account)
    summary = export_run(stores, account, target.run_id, tmp_path / "export")
    return worker, account, target, summary


def paid_replay(tmp_path, model, name, **options):
    return replay(
        tmp_path / "export",
        tmp_path / name,
        tmp_path / "cache",
        model=model,
        optimizer_transport=ScriptedOptimizer(),
        embed=scripted_embedding,
        maximum_paid_decision_calls=10_000,
        maximum_paid_optimizer_calls=1_000,
        maximum_paid_embedding_calls=100,
        **options,
    )


def without_identity_and_cost(report):
    return {
        key: value
        for key, value in report.items()
        if key not in ("id", "at", "candidate", "calls", "rootCauses", "spend", "replay")
    }


def test_an_export_reads_the_run_without_changing_it(identity, monkeypatch, tmp_path):
    worker, account, target, summary = exported_run(identity, monkeypatch, tmp_path)
    assert summary["votes"] == {"alpha": 24}
    assert read_state(worker, account, target.run_id) is None
    state = json.loads((tmp_path / "export" / "state.json").read_text())
    assert all(row["decided"] for row in state["votes"]["alpha"].values())
    with pytest.raises(PermissionError):
        ReadOnlyS3(worker.s3).put_object(Bucket="books", Key="key", Body=b"")


def test_a_replay_writes_the_retrain_report_and_a_repeat_makes_no_model_call(identity, monkeypatch, tmp_path):
    exported_run(identity, monkeypatch, tmp_path)
    first_model, repeat_model = CountingModel(), CountingModel()
    first = paid_replay(tmp_path, first_model, "first")

    assert first["report"]["adoption"] == "report-only"
    assert first["report"]["report"]["alpha"]["acceptance"]["accepted"]
    assert first_model.asked == first["paidCalls"]["decision"] > 0
    assert first["paidCalls"]["optimizer"] > 0
    assert json.loads((tmp_path / "first" / REPORT_FILE).read_text()) == first["report"]

    repeat = replay(tmp_path / "export", tmp_path / "repeat", tmp_path / "cache", model=repeat_model)
    assert repeat_model.asked == 0
    assert repeat["paidCalls"] == {"decision": 0, "optimizer": 0, "embedding": 0}
    assert without_identity_and_cost(repeat["report"]) == without_identity_and_cost(first["report"])


def test_a_replay_scores_the_runs_frozen_held_out_set(identity, monkeypatch, tmp_path):
    exported_run(identity, monkeypatch, tmp_path, held_out=True)
    frozen = json.loads((tmp_path / "export" / "state.json").read_text())["heldOut"]["alpha"]["items"]
    held_report = paid_replay(tmp_path, CountingModel(), "held")["report"]["report"]["alpha"]["heldOut"]
    assert frozen and held_report["incoming"]["n"] == held_report["candidate"]["n"] == len(frozen)


def test_the_root_cause_step_and_its_embeddings_are_replayed_from_the_cache(identity, monkeypatch, tmp_path):
    pytest.importorskip("numpy")
    exported_run(identity, monkeypatch, tmp_path)
    first = paid_replay(tmp_path, CountingModel(), "first")
    repeat = replay(tmp_path / "export", tmp_path / "repeat", tmp_path / "cache", model=CountingModel())

    assert first["report"]["rootCauses"]["alpha"]["topics"]
    assert first["paidCalls"]["embedding"] > 0
    assert repeat["paidCalls"] == {"decision": 0, "optimizer": 0, "embedding": 0}
    assert repeat["report"]["rootCauses"]["alpha"]["status"] == "ran"


def test_the_rubric_only_baseline_stands_beside_the_learned_versions_on_the_held_out_votes(identity, monkeypatch, tmp_path):
    exported_run(identity, monkeypatch, tmp_path, held_out=True)
    model = CountingModel()
    first = paid_replay(tmp_path, model, "first", rubric_only_baseline=True)
    held_report = first["report"]["report"]["alpha"]["heldOut"]

    frozen = held_report["incoming"]["n"]
    assert held_report["rubricOnly"]["n"] == held_report["majority"]["n"] == frozen > 0
    low, high = held_report["rubricOnly"]["interval"]
    assert low <= held_report["rubricOnly"]["rate"] <= high
    assert model.asked == first["paidCalls"]["decision"]

    repeat_model = CountingModel()
    repeat = replay(
        tmp_path / "export",
        tmp_path / "repeat",
        tmp_path / "cache",
        model=repeat_model,
        rubric_only_baseline=True,
    )
    assert repeat_model.asked == 0
    assert repeat["report"]["report"]["alpha"]["heldOut"]["rubricOnly"] == held_report["rubricOnly"]


def test_the_rubric_only_baseline_needs_a_frozen_held_out_set(identity, monkeypatch, tmp_path):
    exported_run(identity, monkeypatch, tmp_path)
    model = CountingModel()
    with pytest.raises(ValueError, match="held-out"):
        paid_replay(tmp_path, model, "none", rubric_only_baseline=True)
    assert model.asked == 0


def test_a_replay_that_may_not_pay_stops_at_the_first_uncached_request_and_writes_no_report(identity, monkeypatch, tmp_path):
    exported_run(identity, monkeypatch, tmp_path)
    model = CountingModel()
    with pytest.raises(ReplayIncomplete):
        replay(tmp_path / "export", tmp_path / "refused", tmp_path / "cache", model=model)
    assert model.asked == 0
    assert not (tmp_path / "refused" / REPORT_FILE).exists()


def test_the_replay_command_explains_itself_without_any_credential():
    environment = {name: value for name, value in os.environ.items() if not name.endswith("_API_KEY")}
    shown = subprocess.run(
        [sys.executable, str(REPLAY_SCRIPT), "--help"], capture_output=True, text=True, env=environment, check=True
    )
    assert "--export" in shown.stdout
