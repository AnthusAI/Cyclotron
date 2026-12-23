"""Ask the decision model about many items at once, a few at a time, in the order the items were given.

Scoring and fitting need the model's answer for every voted item. Asked one after another, a site with thousands of votes took
hours, and the retraining task was killed at its four-hour limit before any of them finished. The answers are the same ones, asked
concurrently within a bound, so the run is faster without any limit being raised.
"""

import asyncio
import json

CONCURRENCY = 12
PROGRESS_EVERY = 100


async def answers_for(wheel, config, items, training, now, *, phase, concurrency=CONCURRENCY):
    """``wheel._answers`` for each item, in order. The first failure is raised once the work in flight settles."""
    gate = asyncio.Semaphore(concurrency)
    done = 0

    async def one(item):
        nonlocal done
        async with gate:
            batch = await wheel._answers(config, item, training, now)
        done += 1
        if done % PROGRESS_EVERY == 0 or done == len(items):
            print(json.dumps({"event": "retraining_progress", "phase": phase, "done": done, "of": len(items)}), flush=True)
        return batch

    return await asyncio.gather(*(one(item) for item in items))
