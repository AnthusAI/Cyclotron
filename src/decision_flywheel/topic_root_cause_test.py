import asyncio

import pytest

from .topic_root_cause import (
    CallBudget,
    CallBudgetExhausted,
    LabeledPrediction,
    biblicus_topic_model,
    confusion_counts,
    quadrant_of,
    run_topic_analysis,
    sample_per_quadrant,
)

CUTOFF = 0.5


def make_records():
    records = []
    for index in range(40):
        human_label = index % 2 == 0
        agrees = index % 4 != 0
        probability = 0.9 if human_label == agrees else 0.1
        records.append(LabeledPrediction(f"item-{index:02d}", f"story {index}", human_label, probability))
    return records


def test_quadrants_follow_human_label_and_cutoff():
    assert quadrant_of(LabeledPrediction("a", "t", True, 0.7), CUTOFF) == "true_positive"
    assert quadrant_of(LabeledPrediction("a", "t", True, 0.3), CUTOFF) == "false_negative"
    assert quadrant_of(LabeledPrediction("a", "t", False, 0.7), CUTOFF) == "false_positive"
    assert quadrant_of(LabeledPrediction("a", "t", False, 0.3), CUTOFF) == "true_negative"


def test_sampling_is_deterministic_and_capped_per_quadrant():
    records = make_records()
    first = sample_per_quadrant(records, CUTOFF, 3, "seed")
    second = sample_per_quadrant(list(reversed(records)), CUTOFF, 3, "seed")
    assert {q: [r.item_id for r in rows] for q, rows in first.items()} == {
        q: [r.item_id for r in rows] for q, rows in second.items()
    }
    assert all(len(rows) <= 3 for rows in first.values())
    assert sum(confusion_counts(records, CUTOFF).values()) == len(records)


async def fake_explainer(record, quadrant):
    return f"{quadrant}: the model misread {'sponsored' if record.human_label else 'vendor'} wording"


def fake_topic_model(rows):
    groups = {}
    for row in rows:
        groups.setdefault(row["explanation"].split(":")[0], []).append(row["item_id"])
    return [{"label": name, "cause": "wording", "item_ids": ids} for name, ids in groups.items()]


def test_analysis_reports_counts_and_stays_in_budget(tmp_path):
    budget = CallBudget(1000)
    report = asyncio.run(
        run_topic_analysis(make_records(), CUTOFF, 4, "seed", fake_explainer, fake_topic_model, budget, tmp_path / "ck.jsonl")
    )
    assert report["calls_made"] == report["explained"] == sum(report["sampled"].values())
    assert sum(topic["count"] for topic in report["topics"]) == report["explained"]


def test_budget_is_a_hard_cap_and_failures_are_reported(tmp_path):
    budget = CallBudget(5)
    report = asyncio.run(
        run_topic_analysis(make_records(), CUTOFF, 4, "seed", fake_explainer, fake_topic_model, budget, tmp_path / "ck.jsonl")
    )
    assert budget.calls_made == 5
    assert report["explained"] == 5
    assert report["failed"] > 0


def test_killed_run_resumes_without_repeating_calls(tmp_path):
    checkpoint = tmp_path / "ck.jsonl"
    first = CallBudget(6)
    asyncio.run(run_topic_analysis(make_records(), CUTOFF, 4, "seed", fake_explainer, fake_topic_model, first, checkpoint))
    second = CallBudget(1000)
    report = asyncio.run(
        run_topic_analysis(make_records(), CUTOFF, 4, "seed", fake_explainer, fake_topic_model, second, checkpoint)
    )
    assert second.calls_made == report["explained"] - 6


def test_budget_exhaustion_raises():
    budget = CallBudget(1)
    budget.spend()
    with pytest.raises(CallBudgetExhausted):
        budget.spend()


def test_biblicus_adapter_clusters_offline_with_counted_calls(tmp_path):
    pytest.importorskip("biblicus.analysis.reinforcement_memory")
    from biblicus.analysis.reinforcement_memory import hash_embedder

    budget = CallBudget(100)
    model = biblicus_topic_model(hash_embedder(), lambda keywords, exemplars: "topic", lambda *arguments: "cause", budget)
    rows = [
        {"item_id": f"a{i}", "quadrant": "false_positive", "explanation": f"sponsored press release wording {i}"}
        for i in range(8)
    ] + [{"item_id": f"b{i}", "quadrant": "false_negative", "explanation": f"opinion column tone mismatch {i}"} for i in range(8)]
    topics = model(rows)
    assert topics
    assert budget.calls_made == 2 * len(topics)


def test_each_quadrant_is_clustered_on_its_own(tmp_path):
    quadrants_seen_by_topic_model = []

    def recording_topic_model(rows):
        quadrants_seen_by_topic_model.append({row["quadrant"] for row in rows})
        return fake_topic_model(rows)

    report = asyncio.run(
        run_topic_analysis(
            make_records(), CUTOFF, 4, "seed", fake_explainer, recording_topic_model, CallBudget(1000), tmp_path / "ck.jsonl"
        )
    )
    assert all(len(quadrants) == 1 for quadrants in quadrants_seen_by_topic_model)
    assert all(
        topic["quadrant"] in {"true_positive", "false_positive", "false_negative", "true_negative"} for topic in report["topics"]
    )


def test_k_means_topics_separate_two_themes_and_count_two_calls_per_topic():
    numpy = pytest.importorskip("numpy")
    from .topic_root_cause import k_means_topic_model

    budget = CallBudget(100)

    def embed(texts):
        return numpy.array(
            [[1.0, 0.05 * index] if "release" in text else [0.05 * index, 1.0] for index, text in enumerate(texts)]
        )

    rows = [{"item_id": f"r{i}", "explanation": f"standalone release notes {i}"} for i in range(10)] + [
        {"item_id": f"p{i}", "explanation": f"hobby project entry {i}"} for i in range(10)
    ]
    topics = asyncio.run(
        k_means_topic_model(embed, lambda keywords, exemplars: "topic", lambda label, exemplars: "cause", budget)(rows)
    )
    groups = [{item_id[0] for item_id in topic["item_ids"]} for topic in topics]
    assert all(len(group) == 1 for group in groups) and {"r", "p"} <= set().union(*groups)
    assert 15 <= sum(topic["member_count"] for topic in topics) <= 20
    assert budget.calls_made == 2 * len(topics)


def test_identical_embeddings_do_not_break_the_seeding_of_clusters():
    numpy = pytest.importorskip("numpy")
    from .topic_root_cause import k_means_topic_model

    rows = [{"item_id": f"r{i}", "explanation": "the same explanation"} for i in range(12)]
    topics = asyncio.run(
        k_means_topic_model(
            lambda texts: numpy.array([[0.1, 0.7, 0.3]] * len(texts)),
            lambda keywords, exemplars: "topic",
            lambda label, exemplars: "cause",
            CallBudget(50),
        )(rows)
    )
    assert sum(topic["member_count"] for topic in topics) == 12


def test_people_are_sampled_first_and_everyone_else_fills_the_rest():
    records = (
        [LabeledPrediction(f"agent-{i}", "t", True, 0.1, "", "agent") for i in range(6)]
        + [LabeledPrediction(f"unknown-{i}", "t", True, 0.1, "", None) for i in range(3)]
        + [LabeledPrediction(f"person-{i}", "t", True, 0.1, "", "person") for i in range(4)]
    )
    small = sample_per_quadrant(records, CUTOFF, 3, "seed")["false_negative"]
    assert {r.item_id.split("-")[0] for r in small} == {"person"}
    larger = sample_per_quadrant(records, CUTOFF, 9, "seed")["false_negative"]
    assert len(larger) == 9
    assert [r.item_id.split("-")[0] for r in larger[:4]] == ["person"] * 4
    assert {r.item_id.split("-")[0] for r in larger[4:]} <= {"agent", "unknown"}
