"""The simplest alternative to a learned version: the decision model with the output's question and written rubric alone.

No examples, no decision elements and no fitted classifier take part. Each frozen held-out vote is decided once, and
the result stands beside what the live and the candidate version scored on the same votes.
"""

import asyncio
from collections import Counter

from .classifier_config import ClassifierConfig
from .models import Item
from .retraining_held_out import held_out_score

CONCURRENT_DECISIONS = 8


async def rubric_only_labels(model, answers, output, config, votes):
    """What the model answers for each vote's item, keeping every answer under its exact request."""
    free_slots = asyncio.Semaphore(CONCURRENT_DECISIONS)
    nothing_to_learn_from = {output: ()}

    async def decide(vote):
        target = Item(vote.item_id, dict(vote.values))
        request = answers.request_key(model.model_identity, config.request(target, ()))
        if request not in answers.answers:
            async with free_slots:
                batch = await model.classify_many({output: config}, target, nothing_to_learn_from)
            answers.keep(request, batch.answers[output]["decision"].label)
        return vote.item_id, answers.answers[request]

    return dict(await asyncio.gather(*map(decide, votes)))


def majority_score(votes):
    counts = Counter(vote.label for vote in votes)
    label = min(counts, key=lambda candidate: (-counts[candidate], candidate))
    return {"label": label, **held_out_score(votes, {vote.item_id: label for vote in votes})}


async def rubric_only_rows(model, answers, definition, rubrics, held_out):
    """For each output with a frozen set, its ``rubricOnly`` and ``majority`` rows."""
    rows = {}
    for spec in definition.classifiers:
        votes = held_out.get(spec.id)
        if not votes:
            continue
        rubric = rubrics.get(spec.id, "")
        labels = await rubric_only_labels(model, answers, spec.id, ClassifierConfig(spec.task, rubric=rubric), votes)
        rows[spec.id] = {
            "rubricOnly": {**held_out_score(votes, labels), "rubricCharacters": len(rubric)},
            "majority": majority_score(votes),
        }
    return rows
