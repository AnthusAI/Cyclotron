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
