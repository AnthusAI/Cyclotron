import asyncio

from .embedded_cyclotron import ClassifierSpec, CyclotronDefinition
from .embedded_cyclotron_test import Model
from .offline_replay import AnswerFile
from .rubric_only_baseline import rubric_only_rows
from .vote_examples import Vote

RUBRIC = "Keep launches out."


class RecordingModel(Model):
    def __init__(self):
        super().__init__()
        self.seen = []

    async def classify_many(self, configs, target, training, **kwargs):
        self.seen.extend(
            (config.rubric, config.tasks, config.example_ids, training[output], target.values["text"])
            for output, config in configs.items()
        )
        return await super().classify_many(configs, target, training, **kwargs)


def definition():
    return CyclotronDefinition("baseline", (ClassifierSpec("alpha", ("include", "exclude"), "Keep it?"),), seed="seed")


def held_out(*labelled_texts):
    return {"alpha": tuple(Vote("alpha", f"item-{n}", {"text": text}, label) for n, (text, label) in enumerate(labelled_texts))}


def test_each_held_out_vote_is_decided_from_the_question_and_rubric_alone(tmp_path):
    model = RecordingModel()
    votes = held_out(("yes one", "include"), ("no two", "include"), ("no three", "exclude"))

    rows = asyncio.run(rubric_only_rows(model, AnswerFile(tmp_path / "answers"), definition(), {"alpha": RUBRIC}, votes))["alpha"]

    assert sorted(model.seen) == [(RUBRIC, (), (), (), text) for text in ("no three", "no two", "yes one")]
    assert rows["rubricOnly"]["n"] == 3 and rows["rubricOnly"]["agreed"] == 2
    assert rows["majority"]["label"] == "include" and rows["majority"]["agreed"] == 2


def test_an_output_without_a_frozen_set_has_no_baseline_rows(tmp_path):
    model = RecordingModel()

    assert asyncio.run(rubric_only_rows(model, AnswerFile(tmp_path / "answers"), definition(), {}, {})) == {}
    assert model.seen == []
