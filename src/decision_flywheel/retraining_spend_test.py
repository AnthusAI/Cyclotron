"""Every paid call a retrain makes is counted by provider, and none is made that would pass the cap."""

import asyncio
from types import SimpleNamespace

import pytest

from .optimizer_agent import OptimizerReply
from .retraining_spend import (
    OPENAI_CHAT,
    OPENAI_EMBEDDINGS,
    TYPESAFE_DECISIONS,
    MeteredChatTransport,
    MeteredDecisionModel,
    SpendCapReached,
    SpendLedger,
    metered_embedding,
    price,
)


class Chat:
    def __init__(self, usage):
        self.usage, self.calls = usage, 0

    def __call__(self, messages):
        self.calls += 1
        return OptimizerReply("{}", "scripted", self.usage, ())


MESSAGES = [{"role": "user", "content": "x" * 400}]


def test_openai_calls_alone_can_reach_the_cap_and_the_call_that_would_pass_it_is_not_made():
    chat = Chat({"prompt_tokens": 100, "completion_tokens": 20_000})
    ledger = SpendLedger(0.025)
    transport = MeteredChatTransport(chat, ledger)
    transport(MESSAGES)
    transport(MESSAGES)
    with pytest.raises(SpendCapReached) as refused:
        transport(MESSAGES)
    assert chat.calls == 2
    assert refused.value.failure_details["spend"]["providers"][OPENAI_CHAT]["calls"] == 2


def test_output_tokens_are_counted_at_their_own_price():
    ledger = SpendLedger()
    MeteredChatTransport(Chat({"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}), ledger)(MESSAGES)
    totals = ledger.record()["providers"][OPENAI_CHAT]
    assert totals["outputTokens"] == 1_000_000
    assert totals["dollars"] == pytest.approx(0.60)


def test_once_refused_no_later_call_is_allowed_however_small():
    ledger = SpendLedger(price(TYPESAFE_DECISIONS, 1_000))
    with pytest.raises(SpendCapReached):
        ledger.reserve(TYPESAFE_DECISIONS, 2_000)
    with pytest.raises(SpendCapReached):
        ledger.reserve(OPENAI_EMBEDDINGS, 1)
    with pytest.raises(SpendCapReached):
        ledger.refuse_if_reached()


def test_calls_in_flight_count_against_the_cap():
    ledger = SpendLedger(price(TYPESAFE_DECISIONS, 1_500))
    ledger.reserve(TYPESAFE_DECISIONS, 1_000)
    with pytest.raises(SpendCapReached):
        ledger.reserve(TYPESAFE_DECISIONS, 1_000)


def test_a_failed_call_is_counted_at_its_estimate():
    class Failing:
        async def classify_many(self, *arguments, **keywords):
            raise TimeoutError()

    ledger = SpendLedger()
    with pytest.raises(TimeoutError):
        asyncio.run(MeteredDecisionModel(Failing(), ledger).classify_many())
    assert ledger.record()["providers"][TYPESAFE_DECISIONS]["inputTokens"] == 16384


def test_decisions_and_embeddings_are_counted_apart():
    class Model:
        async def classify_many(self, *arguments, **keywords):
            return SimpleNamespace(usage={"input_tokens": 500, "output_tokens": 7})

    async def embed(texts):
        return texts

    async def both(ledger):
        await MeteredDecisionModel(Model(), ledger).classify_many()
        await metered_embedding(embed, ledger)(["y" * 40])

    ledger = SpendLedger()
    asyncio.run(both(ledger))
    providers = ledger.record()["providers"]
    assert providers[TYPESAFE_DECISIONS]["inputTokens"] == 500 and providers[TYPESAFE_DECISIONS]["outputTokens"] == 7
    assert providers[OPENAI_EMBEDDINGS]["inputTokens"] == 10
