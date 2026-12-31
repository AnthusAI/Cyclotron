"""One ceiling over every paid call a retrain makes, checked before the call and counted by provider.

A call reserves its estimated cost before it is made, so calls in flight at once cannot pass the ceiling between them.
When the answer arrives the reservation is replaced by the cost of the tokens the provider reports. Once a call has
been refused, every later one is too: a step that shrugs off the failure cannot carry the run on.
"""

import inspect
import json
import threading

from .request_composition import DECISION_REQUEST_BYTES

BYTES_PER_TOKEN = 4

TYPESAFE_DECISIONS = "typesafe"
OPENAI_CHAT = "openai-chat"
OPENAI_EMBEDDINGS = "openai-embeddings"

DOLLARS_PER_MILLION_TOKENS = {
    TYPESAFE_DECISIONS: {"input": 0.042, "output": 0.0},
    OPENAI_CHAT: {"input": 0.10, "output": 0.50},
    OPENAI_EMBEDDINGS: {"input": 0.02, "output": 0.0},
}

OUTPUT_TOKENS_ALLOWED_FOR_A_DECISION = 1_000
OUTPUT_TOKENS_ALLOWED_FOR_A_CHAT_REPLY = 20_000


class SpendCapReached(RuntimeError):
    account_level = True

    def __init__(self, message, spend):
        super().__init__(message)
        self.failure_details = {"spend": spend}


def price(provider, input_tokens, output_tokens=0):
    rates = DOLLARS_PER_MILLION_TOKENS[provider]
    return (input_tokens * rates["input"] + output_tokens * rates["output"]) / 1_000_000


def _reported_tokens(usage, *names):
    for name in names:
        amount = (usage or {}).get(name)
        if isinstance(amount, (int, float)):
            return amount
    return None


class SpendLedger:
    def __init__(self, maximum_dollars=None):
        self.maximum_dollars = maximum_dollars
        self.reached = False
        self._lock = threading.Lock()
        self._providers = {}
        self._reserved_dollars = 0.0

    def _totals(self, provider):
        return self._providers.setdefault(provider, {"calls": 0, "inputTokens": 0, "outputTokens": 0, "dollars": 0.0})

    def spent_dollars(self):
        return sum(totals["dollars"] for totals in self._providers.values())

    def reserve(self, provider, input_tokens, output_tokens=0):
        """Hold the estimated cost of one call, or refuse the call."""
        estimate = price(provider, input_tokens, output_tokens)
        with self._lock:
            committed = self.spent_dollars() + self._reserved_dollars
            if self.reached or (self.maximum_dollars is not None and committed + estimate > self.maximum_dollars):
                self.reached = True
                raise self._refusal(provider)
            self._reserved_dollars += estimate
        return provider, input_tokens, output_tokens

    def settle(self, reservation, usage=None):
        """Count a call that was made. What the provider did not report, or a failed call, counts at the estimate."""
        provider, estimated_input, estimated_output = reservation
        input_tokens = _reported_tokens(usage, "input_tokens", "prompt_tokens")
        output_tokens = _reported_tokens(usage, "output_tokens", "completion_tokens")
        input_tokens = estimated_input if input_tokens is None else input_tokens
        output_tokens = estimated_output if output_tokens is None else output_tokens
        with self._lock:
            self._reserved_dollars -= price(provider, estimated_input, estimated_output)
            totals = self._totals(provider)
            totals["calls"] += 1
            totals["inputTokens"] += input_tokens
            totals["outputTokens"] += output_tokens
            totals["dollars"] += price(provider, input_tokens, output_tokens)

    def _refusal(self, provider):
        spend = self.record()
        print(json.dumps({"event": "retraining_spend_cap_reached", "provider": provider, **spend}), flush=True)
        return SpendCapReached(
            f"the next {provider} call would pass the ${self.maximum_dollars} cap after ${spend['estimatedDollars']}", spend
        )

    def refuse_if_reached(self):
        if self.reached:
            raise SpendCapReached(f"the ${self.maximum_dollars} cap was reached", self.record())

    def record(self):
        return {
            "maximumDollars": self.maximum_dollars,
            "estimatedDollars": round(self.spent_dollars(), 6),
            "providers": {
                provider: {**totals, "dollars": round(totals["dollars"], 6)} for provider, totals in self._providers.items()
            },
        }


class MeteredDecisionModel:
    """A decision model that asks the ledger before each provider call."""

    def __init__(self, model, ledger):
        self._model, self._ledger = model, ledger

    def __getattr__(self, name):
        return getattr(self._model, name)

    async def classify_many(self, *arguments, **keywords):
        return await self._metered(self._model.classify_many, arguments, keywords)

    async def classify(self, *arguments, **keywords):
        return await self._metered(self._model.classify, arguments, keywords)

    async def _metered(self, call, arguments, keywords):
        reservation = self._ledger.reserve(
            TYPESAFE_DECISIONS, DECISION_REQUEST_BYTES // BYTES_PER_TOKEN, OUTPUT_TOKENS_ALLOWED_FOR_A_DECISION
        )
        answered = None
        try:
            answered = await call(*arguments, **keywords)
            return answered
        finally:
            self._ledger.settle(reservation, getattr(answered, "usage", None))


def _asynchronous_form(transport):
    acomplete = getattr(transport, "acomplete", None)
    if inspect.iscoroutinefunction(acomplete):
        return acomplete
    if inspect.iscoroutinefunction(transport) or inspect.iscoroutinefunction(type(transport).__call__):
        return transport
    return None


class MeteredChatTransport:
    """An optimizer transport, synchronous or asynchronous, that asks the ledger before each request."""

    def __init__(self, transport, ledger):
        self._transport, self._ledger = transport, ledger
        self._asynchronous = _asynchronous_form(transport)
        if self._asynchronous is not None:
            self.acomplete = self._acomplete

    def __getattr__(self, name):
        return getattr(self._transport, name)

    def _reserve(self, messages):
        input_tokens = sum(len(str(message.get("content", ""))) for message in messages) // BYTES_PER_TOKEN
        return self._ledger.reserve(OPENAI_CHAT, input_tokens, OUTPUT_TOKENS_ALLOWED_FOR_A_CHAT_REPLY)

    def __call__(self, messages):
        reservation = self._reserve(messages)
        reply = None
        try:
            reply = self._transport(messages)
            return reply
        finally:
            self._ledger.settle(reservation, getattr(reply, "usage", None))

    async def _acomplete(self, messages):
        reservation = self._reserve(messages)
        reply = None
        try:
            reply = await self._asynchronous(messages)
            return reply
        finally:
            self._ledger.settle(reservation, getattr(reply, "usage", None))


def metered_embedding(embed, ledger):
    async def embed_within_the_cap(texts):
        reservation = ledger.reserve(OPENAI_EMBEDDINGS, sum(len(text) for text in texts) // BYTES_PER_TOKEN)
        try:
            return await embed(texts)
        finally:
            ledger.settle(reservation)

    return embed_within_the_cap
