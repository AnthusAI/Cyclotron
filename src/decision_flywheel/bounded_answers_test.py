import asyncio

from .bounded_answers import answers_for


class _Wheel:
    def __init__(self):
        self.active = self.peak = 0

    async def _answers(self, config, item, training, now):
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.01)
        self.active -= 1
        return item


def test_answers_come_back_in_order_and_never_more_than_the_bound_at_once():
    wheel = _Wheel()
    items = list(range(40))
    got = asyncio.run(answers_for(wheel, None, items, (), None, phase="score", concurrency=5))
    assert got == items and wheel.peak == 5


def test_a_failure_is_raised():
    class Failing(_Wheel):
        async def _answers(self, config, item, training, now):
            if item == 3:
                raise RuntimeError("boom")
            return item

    try:
        asyncio.run(answers_for(Failing(), None, list(range(6)), (), None, phase="fit", concurrency=2))
    except RuntimeError as error:
        assert str(error) == "boom"
    else:
        raise AssertionError("the failure was swallowed")


def test_the_in_flight_bound_comes_from_the_environment_within_limits():
    import pytest

    from .bounded_answers import CONCURRENCY, concurrency_from

    assert concurrency_from({}) == CONCURRENCY
    assert concurrency_from({"CYCLOTRON_DECISION_CONCURRENCY": " 48 "}) == 48
    for bad in ("0", "65", "many"):
        with pytest.raises(ValueError):
            concurrency_from({"CYCLOTRON_DECISION_CONCURRENCY": bad})


def test_progress_lines_say_how_long_the_phase_has_taken_and_how_many_questions_each_call_asks(capsys):
    import json
    from types import SimpleNamespace

    config = SimpleNamespace(tasks=("a", "b"))
    asyncio.run(answers_for(_Wheel(), config, list(range(100)), (), None, phase="fit", concurrency=10))
    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line["phase"] == "fit" and line["done"] == line["of"] == 100 and line["questions"] == 3
    assert line["elapsedSeconds"] >= 0 and line["meanCallSeconds"] > 0


def test_each_phase_announces_how_big_its_requests_are(capsys):
    import json

    from .classifier_config import ClassifierConfig
    from .models import DecisionTask, Item, LabeledItem

    task = DecisionTask("decision", ("include", "exclude"), "Relevant?")
    pool = tuple(
        LabeledItem(Item(f"e{n}", {"text": f"story {n}", "title": "t" * 2000}), "include" if n % 2 else "exclude", "trusted")
        for n in range(100)
    )
    config = ClassifierConfig(task, example_ids=tuple(row.item.id for row in pool))
    asyncio.run(answers_for(_Wheel(), config, [Item("target", {"text": "x"})], pool, None, phase="fit", concurrency=2))
    announced = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"retraining_phase"' in line]
    assert announced[0]["examplesConfigured"] == 100
    assert 0 < announced[0]["examplesShown"] < 100
    assert announced[0]["requestBytes"] <= 65536


def test_the_worker_threads_hold_as_many_calls_as_are_allowed_in_flight():
    import threading
    import time

    from .bounded_answers import THREAD_HEADROOM, widen_default_executor

    def peak_in_threads(widen):
        active = peak = 0
        lock = threading.Lock()

        def call():
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1

        async def run():
            if widen:
                widen_default_executor(asyncio.get_running_loop(), 40)
            await asyncio.gather(*(asyncio.to_thread(call) for _ in range(80)))

        asyncio.run(run())
        return peak

    assert peak_in_threads(True) >= 40
    assert peak_in_threads(True) <= 40 + THREAD_HEADROOM
