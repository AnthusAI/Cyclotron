import asyncio
import json

from . import iteration_learning_test as scenario
from .iteration_learning import learn_iteration
from .optimizer_agent import OptimizerAgent
from .retraining_progress import ProgressKeeper, ProgressStorage, completed_requests, pack, unpack


class MemoryStorage:
    def __init__(self):
        self.archive = None
        self.saves = 0

    def load(self):
        return self.archive

    def save(self, archive):
        self.archive, self.saves = archive, self.saves + 1


def learn(directory, earlier_requests=()):
    model = scenario.Model()
    result = asyncio.run(
        learn_iteration(scenario.plan(), model, OptimizerAgent(scenario.Luna()), directory, earlier_requests=earlier_requests)
    )
    return model, result


def test_a_second_task_that_loads_what_the_first_paid_for_asks_the_decision_model_nothing_again(tmp_path):
    first_model, first = learn(tmp_path / "first")
    saved = completed_requests(tmp_path / "first")
    assert first_model.calls > 0 and saved
    second_model, second = learn(tmp_path / "second", unpack(pack(saved)))
    assert second_model.calls == 0
    assert second["report"]["one"]["acceptance"]["accepted"] == first["report"]["one"]["acceptance"]["accepted"]


def test_a_partial_archive_saves_the_calls_it_holds_and_the_rest_are_asked_again(tmp_path):
    first_model, _ = learn(tmp_path / "first")
    saved = completed_requests(tmp_path / "first")
    second_model, _ = learn(tmp_path / "second", saved[: len(saved) // 2])
    assert 0 < second_model.calls < first_model.calls


def test_the_keeper_saves_only_when_there_is_something_new_and_hands_the_archive_back(tmp_path):
    learn(tmp_path / "work")
    storage = MemoryStorage()
    lines = []
    keeper = ProgressKeeper(storage, tmp_path / "work", every_seconds=3600, log=lambda text, flush=False: lines.append(text))
    assert keeper.earlier_requests() == []
    keeper.save_now()
    keeper.save_now()
    assert storage.saves == 1 and json.loads(lines[0])["event"] == "retraining_progress_saved"
    assert len(keeper.earlier_requests()) == len(completed_requests(tmp_path / "work"))


def test_a_failing_store_is_logged_and_never_stops_the_task(tmp_path):
    learn(tmp_path / "work")

    class Broken(MemoryStorage):
        def save(self, archive):
            raise OSError("down")

    lines = []
    ProgressKeeper(Broken(), tmp_path / "work", log=lambda text, flush=False: lines.append(text)).save_now()
    assert json.loads(lines[0]) == {"event": "retraining_progress_save_failed", "type": "OSError"}


def test_the_keeper_saves_on_leaving_the_task_and_the_s3_storage_reads_and_writes_one_object(tmp_path):
    learn(tmp_path / "work")

    class Client:
        class exceptions:
            NoSuchKey = KeyError

        objects = {}

        def put_object(self, **kwargs):
            self.objects[kwargs["Key"]] = kwargs["Body"]
            assert kwargs["ServerSideEncryption"] == "AES256"

        def get_object(self, Bucket, Key):
            body = self.objects[Key]
            return {"Body": type("Body", (), {"read": lambda self: body})()}

    client = Client()
    storage = ProgressStorage(client, "bucket", "retraining-progress/run/requests.jsonl.gz")
    assert storage.load() is None
    with ProgressKeeper(storage, tmp_path / "work", every_seconds=3600, log=lambda *a, **k: None):
        pass
    assert len(unpack(storage.load())) == len(completed_requests(tmp_path / "work"))
