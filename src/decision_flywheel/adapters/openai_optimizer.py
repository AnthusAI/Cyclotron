"""Explicit opt-in OpenAI transport for the otherwise provider-neutral optimizer."""

from __future__ import annotations

import json

from ..optimizer_agent import OptimizerReply

# What OpenAI accepts for gpt-6-luna: 922,000 input tokens and a 10 MiB message string (both reported by the API in
# its 400 errors). The briefing is capped well inside both, assuming as little as two characters per token.
INPUT_TOKEN_LIMIT = 922_000
MESSAGE_CHAR_LIMIT = 10_485_760
CHARS_PER_TOKEN_FLOOR = 2
HEADROOM = 0.8  # for the system prompt and the reply
# The size of request this provider has been seen to accept from the hosted task, about 100,000 tokens. A request near
# the provider's own limit ended in a connection error before any HTTP status, so briefings stay far under it.
PROVEN_BRIEFING_CHARS = 400_000


def note_failure(error):
    """Say which kind of failure ended a request, in the task's log. The optimizer agent hides the error itself, and
    a Fargate task's own store is gone when it stops, so without this a rejected key looks like any other failure.
    Only the class, HTTP status and the provider's short error code are written: never the message or the key."""
    print(
        json.dumps(
            {
                "event": "optimizer_request_failed",
                "type": type(error).__name__,
                "status": getattr(error, "status_code", None),
                "code": getattr(error, "code", None),
            }
        ),
        flush=True,
    )


class OpenAIOptimizer:
    # The most characters of briefing this provider accepts; callers that build a briefing bound it to this.
    briefing_chars = min(
        int(min(INPUT_TOKEN_LIMIT * CHARS_PER_TOKEN_FLOOR, MESSAGE_CHAR_LIMIT) * HEADROOM), PROVEN_BRIEFING_CHARS
    )

    def __init__(self, client, *, model: str, max_calls: int = 10, async_client=None):
        if not isinstance(model, str) or not model.strip():
            raise ValueError("optimizer model must be explicit")
        if type(max_calls) is not int or max_calls < 1:
            raise ValueError("optimizer max_calls must be positive")
        self.client, self.model, self.max_calls, self.calls = client, model, max_calls, 0
        # With an async client the agent awaits acomplete, so the event loop stays free during the call.
        # A caller that only awaits (the retraining task) passes ``client=None``.
        self.async_client = async_client
        if async_client is not None:
            self.acomplete = self._acomplete

    @classmethod
    def from_environment(cls, *, model: str, max_calls: int = 10, asynchronous: bool = False):
        from dotenv import load_dotenv
        from openai import OpenAI

        load_dotenv(override=False)
        # No SDK retry can silently consume another paid attempt.
        async_client = None
        if asynchronous:
            from openai import AsyncOpenAI

            async_client = AsyncOpenAI(max_retries=0, timeout=60)
        return cls(OpenAI(max_retries=0, timeout=60), model=model, max_calls=max_calls, async_client=async_client)

    def _reserve(self):
        if self.calls >= self.max_calls:
            raise RuntimeError("optimizer call ceiling reached")
        self.calls += 1

    def __call__(self, messages):
        if self.client is None:
            raise TypeError("this optimizer was built with an asynchronous client only; await acomplete")
        self._reserve()
        try:
            response = self.client.chat.completions.create(
                model=self.model, messages=messages, response_format={"type": "json_object"}, store=False
            )
        except Exception as error:
            note_failure(error)
            raise
        return self._reply(response)

    async def _acomplete(self, messages):
        """The same request through the async client; one ceiling covers both forms."""
        self._reserve()
        try:
            response = await self.async_client.chat.completions.create(
                model=self.model, messages=messages, response_format={"type": "json_object"}, store=False
            )
        except Exception as error:
            note_failure(error)
            raise
        return self._reply(response)

    @staticmethod
    def _reply(response):
        message = response.choices[0].message
        tools = tuple(call.model_dump() for call in (message.tool_calls or ()))
        usage = response.usage.model_dump() if response.usage else {}
        return OptimizerReply(message.content or "", response.model, usage, tools)
