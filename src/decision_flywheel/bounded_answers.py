"""Ask the decision model about many items at once, a few at a time, in the order the items were given.

Scoring and fitting need the model's answer for every voted item. Asked one after another, a site with thousands of votes took
hours, and the retraining task was killed at its four-hour limit before any of them finished. The answers are the same ones, asked
concurrently within a bound, so the run is faster without any limit being raised.
"""

import asyncio
import json
import os
import time

CONCURRENCY = 12
MAXIMUM_CONCURRENCY = 64
CONCURRENCY_VARIABLE = "CYCLOTRON_DECISION_CONCURRENCY"
PROGRESS_EVERY = 100


def concurrency_from(environment):
    """The decision calls allowed in flight at once: ``CONCURRENCY`` unless the environment names another, within bounds."""
    text = environment.get(CONCURRENCY_VARIABLE, "").strip()
    if not text:
        return CONCURRENCY
    value = int(text)
    if not 1 <= value <= MAXIMUM_CONCURRENCY:
        raise ValueError(f"{CONCURRENCY_VARIABLE} must be between 1 and {MAXIMUM_CONCURRENCY}")
    return value


def announce_request_size(config, items, training, now, phase, questions):
    """Say once per phase how big each request is: the version's examples, how many fit, and the bytes sent."""
    compose = getattr(config, "compose", None)
    if compose is None or not items:
        return
    _, composition = compose(items[0], training, now=now)
    print(
        json.dumps(
            {
                "event": "retraining_phase",
                "phase": phase,
                "items": len(items),
                "questions": questions,
                "examplesConfigured": len(getattr(config, "example_ids", ())),
                "examplesShown": composition["examples_shown"],
                "requestBytes": composition["request_bytes"],
            }
        ),
        flush=True,
    )


async def answers_for(wheel, config, items, training, now, *, phase, concurrency=None):
    """``wheel._answers`` for each item, in order. The first failure is raised once the work in flight settles."""
    gate = asyncio.Semaphore(concurrency_from(os.environ) if concurrency is None else concurrency)
    questions = 1 + len(getattr(config, "tasks", ()))
    announce_request_size(config, items, training, now, phase, questions)
    started, done, seconds_in_calls = time.monotonic(), 0, 0.0

    async def one(item):
        nonlocal done, seconds_in_calls
        async with gate:
            call_started = time.monotonic()
            batch = await wheel._answers(config, item, training, now)
            seconds_in_calls += time.monotonic() - call_started
        done += 1
        if done % PROGRESS_EVERY == 0 or done == len(items):
            print(
                json.dumps(
                    {
                        "event": "retraining_progress",
                        "phase": phase,
                        "done": done,
                        "of": len(items),
                        "questions": questions,
                        "elapsedSeconds": round(time.monotonic() - started, 1),
                        "meanCallSeconds": round(seconds_in_calls / done, 2),
                    }
                ),
                flush=True,
            )
        return batch

    return await asyncio.gather(*(one(item) for item in items))
