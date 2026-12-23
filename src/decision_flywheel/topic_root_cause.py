"""Root cause analysis from corpus-level topics of explained errors.

Each sampled prediction is explained once by a language model, in parallel under a hard call budget. The explanations are
embedded and clustered, so the optimizer reads a handful of topics with counts instead of thousands of rows.
"""

import asyncio
import inspect
import json
import random
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

QUADRANTS = ("true_positive", "false_positive", "false_negative", "true_negative")


class CallBudgetExhausted(RuntimeError):
    pass


@dataclass(frozen=True)
class LabeledPrediction:
    item_id: str
    text: str
    human_label: bool
    predicted_probability: float
    human_explanation: str = ""
    recorded_by: str | None = None


def quadrant_of(record, cutoff):
    predicted = record.predicted_probability >= cutoff
    if record.human_label:
        return "true_positive" if predicted else "false_negative"
    return "false_positive" if predicted else "true_negative"


def confusion_counts(records, cutoff):
    counts = Counter(quadrant_of(record, cutoff) for record in records)
    return {quadrant: counts.get(quadrant, 0) for quadrant in QUADRANTS}


def sample_per_quadrant(records, cutoff, maximum_per_quadrant, seed):
    sampled = {}
    for quadrant in QUADRANTS:
        members = sorted((r for r in records if quadrant_of(r, cutoff) == quadrant), key=lambda r: r.item_id)
        people = [r for r in members if r.recorded_by == "person"]
        others = [r for r in members if r.recorded_by != "person"]
        random.Random(f"{seed}:{quadrant}:people").shuffle(people)
        random.Random(f"{seed}:{quadrant}:others").shuffle(others)
        sampled[quadrant] = [*people, *others][:maximum_per_quadrant]
    return sampled


class CallBudget:
    def __init__(self, maximum_calls):
        self.maximum_calls = maximum_calls
        self.calls_made = 0

    def spend(self):
        if self.calls_made >= self.maximum_calls:
            raise CallBudgetExhausted(f"call budget of {self.maximum_calls} spent")
        self.calls_made += 1


def read_checkpoint(path):
    path = Path(path)
    if not path.exists():
        return {}
    rows = (json.loads(line) for line in path.read_text().splitlines() if line.strip())
    return {row["item_id"]: row for row in rows}


async def explain_errors(sampled, cutoff, explainer, budget, checkpoint_path, concurrency=8):
    """One explainer call per sampled prediction, skipping any already in the checkpoint file."""
    done = read_checkpoint(checkpoint_path)
    gate = asyncio.Semaphore(concurrency)
    write_lock = asyncio.Lock()

    async def explain_one(quadrant, record):
        if record.item_id in done:
            return done[record.item_id]
        async with gate:
            budget.spend()
            explanation = await explainer(record, quadrant)
        row = {"item_id": record.item_id, "quadrant": quadrant, "explanation": explanation}
        async with write_lock:
            with open(checkpoint_path, "a") as handle:
                handle.write(json.dumps(row) + "\n")
        return row

    jobs = [explain_one(quadrant, record) for quadrant, records in sampled.items() for record in records]
    outcomes = await asyncio.gather(*jobs, return_exceptions=True)
    rows = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    failures = [outcome for outcome in outcomes if not isinstance(outcome, dict)]
    return rows, failures


async def _resolved(value):
    return await value if inspect.isawaitable(value) else value


async def cluster_explanations(rows, topic_model, by_quadrant=True):
    """``topic_model`` takes explanation rows and returns topics: label, cause, member item ids.

    Clustering each quadrant on its own keeps an error topic from absorbing the opposite error.
    """
    if not by_quadrant:
        return await _resolved(topic_model(rows)) if rows else []
    topics = []
    for quadrant in QUADRANTS:
        members = [row for row in rows if row["quadrant"] == quadrant]
        found = await _resolved(topic_model(members)) if members else []
        topics.extend({**topic, "quadrant": quadrant} for topic in found)
    return topics


def summarize_topics(topics, rows, exemplars_per_topic=2):
    by_id = {row["item_id"]: row for row in rows}
    summary = []
    for topic in topics:
        members = [by_id[item_id] for item_id in topic["item_ids"] if item_id in by_id]
        summary.append(
            {
                "label": topic["label"],
                "cause": topic.get("cause"),
                "quadrant": topic.get("quadrant"),
                "count": topic.get("member_count", len(members)),
                "by_quadrant": dict(Counter(member["quadrant"] for member in members)),
                "exemplars": [member["explanation"] for member in members[:exemplars_per_topic]],
            }
        )
    return sorted(summary, key=lambda topic: -topic["count"])


async def run_topic_analysis(
    records, cutoff, maximum_per_quadrant, seed, explainer, topic_model, budget, checkpoint_path, by_quadrant=True
):
    sampled = sample_per_quadrant(records, cutoff, maximum_per_quadrant, seed)
    rows, failures = await explain_errors(sampled, cutoff, explainer, budget, checkpoint_path)
    topics = await cluster_explanations(rows, topic_model, by_quadrant)
    return {
        "confusion": confusion_counts(records, cutoff),
        "sampled": {quadrant: len(members) for quadrant, members in sampled.items()},
        "explained": len(rows),
        "failed": len(failures),
        "calls_made": budget.calls_made,
        "topics": summarize_topics(topics, rows),
    }


def counted_calls(budget, function):
    def call(*arguments):
        budget.spend()
        return function(*arguments)

    return call


def _unit_rows(matrix):
    import numpy

    norms = numpy.linalg.norm(matrix, axis=1, keepdims=True)
    return matrix / numpy.where(norms == 0, 1, norms)


def _spherical_k_means(vectors, cluster_count, seed, rounds=25):
    import numpy

    random = numpy.random.default_rng(seed)
    centers = [vectors[random.integers(len(vectors))]]
    while len(centers) < cluster_count:
        distance = numpy.clip(1 - numpy.max(vectors @ numpy.array(centers).T, axis=1), 0, None)
        total = distance.sum()
        weights = distance / total if total > 0 else None
        centers.append(vectors[random.choice(len(vectors), p=weights)])
    centers = numpy.array(centers)
    assignments = numpy.argmax(vectors @ centers.T, axis=1)
    for _ in range(rounds):
        for index in range(cluster_count):
            members = vectors[assignments == index]
            if len(members):
                centers[index] = _unit_rows(members.mean(axis=0, keepdims=True))[0]
        updated = numpy.argmax(vectors @ centers.T, axis=1)
        if (updated == assignments).all():
            break
        assignments = updated
    return assignments, centers


def k_means_topic_model(embed, label, explain_cause, budget, maximum_topics=8, minimum_topic_size=3, seed=0):
    """The returned model is a coroutine function; ``embed``, ``label`` and ``explain_cause`` may be plain or async.

    Topics from numpy alone: embed the explanations, cluster them on the unit sphere, then one label call and one
    cause call per topic. Clusters smaller than ``minimum_topic_size`` are left out as noise, as Biblicus does."""
    import numpy

    label, explain_cause = counted_calls(budget, label), counted_calls(budget, explain_cause)

    async def model(rows):
        if len(rows) < minimum_topic_size:
            return []
        texts = [row["explanation"] for row in rows]
        vectors = _unit_rows(numpy.asarray(await _resolved(embed(texts)), dtype=float))
        cluster_count = max(1, min(maximum_topics, len(rows) // (minimum_topic_size + 2)))
        assignments, centers = _spherical_k_means(vectors, cluster_count, seed)
        topics = []
        for index in range(cluster_count):
            members = numpy.flatnonzero(assignments == index)
            if len(members) < minimum_topic_size:
                continue
            closest = members[numpy.argsort(-(vectors[members] @ centers[index]))]
            exemplars = [texts[position] for position in closest]
            topic_label = await _resolved(label([], exemplars[:5]))
            topics.append(
                {
                    "label": topic_label,
                    "cause": await _resolved(explain_cause(topic_label, exemplars[:6])),
                    "item_ids": [rows[position]["item_id"] for position in closest],
                    "member_count": len(members),
                }
            )
        return topics

    return model


def biblicus_topic_model(embed, label, explain_cause, budget, group_id="root-cause", minimum_topic_size=3):
    """Adapts Biblicus ReinforcementMemory: its own clustering, one label call and one cause call per topic, no per-item cause calls. ``explain_cause`` takes the topic label and its exemplar explanations."""
    import tempfile

    from biblicus.analysis.reinforcement_memory import LocalVectorStore, ReinforcementMemory, TimestampedText

    def model(rows):
        with tempfile.TemporaryDirectory() as directory:
            memory = ReinforcementMemory(
                data_dir=directory,
                vector_store=LocalVectorStore(store_dir=directory),
                embed=embed,
                label=counted_calls(budget, label),
                min_topic_size=minimum_topic_size,
                max_exemplars=100000,
            )
            memory.ingest(
                [
                    TimestampedText(
                        id=row["item_id"], group_id=group_id, timestamp="2026-01-01T00:00:00Z", text=row["explanation"]
                    )
                    for row in rows
                ]
            )
            result = memory.analyze(group_id, min_topic_size=minimum_topic_size)
        return [
            {
                "label": topic.label,
                "cause": counted_calls(budget, explain_cause)(topic.label, [exemplar.text for exemplar in topic.exemplars[:6]]),
                "item_ids": [exemplar.text_id for exemplar in topic.exemplars],
                "member_count": topic.member_count,
            }
            for topic in result.topics
        ]

    return model


def report_as_json(report):
    return json.dumps(report, indent=2, default=asdict)
