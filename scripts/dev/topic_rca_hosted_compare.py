"""Cluster saved explanations the way the hosted retrain does (numpy k-means over OpenAI embeddings), with no new explanation calls.

Input is the checkpoint JSONL written by topic_rca_trial.py: item_id, quadrant, explanation. Needs OPENAI_API_KEY.
"""

import argparse
import json
from pathlib import Path

import numpy

from decision_flywheel.topic_root_cause import QUADRANTS, CallBudget, cluster_explanations, k_means_topic_model, summarize_topics


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("checkpoint")
    parser.add_argument("--model", required=True)
    parser.add_argument("--max-calls", type=int, default=100)
    parser.add_argument("--max-embedding-calls", type=int, default=8)
    parser.add_argument("--output", default="topic_rca_hosted_compare.json")
    arguments = parser.parse_args()

    from openai import OpenAI

    client = OpenAI(max_retries=0, timeout=120)
    rows = [json.loads(line) for line in Path(arguments.checkpoint).read_text().splitlines() if line.strip()]
    chat_budget, embedding_budget = CallBudget(arguments.max_calls), CallBudget(arguments.max_embedding_calls)
    tokens = {"input": 0, "output": 0, "embedding": 0}

    def ask(prompt):
        reply = client.chat.completions.create(model=arguments.model, messages=[{"role": "user", "content": prompt}])
        tokens["input"] += reply.usage.prompt_tokens
        tokens["output"] += reply.usage.completion_tokens
        return reply.choices[0].message.content.strip()

    def embed(texts):
        embedding_budget.spend()
        reply = client.embeddings.create(model="text-embedding-3-small", input=list(texts), dimensions=384)
        tokens["embedding"] += reply.usage.total_tokens
        return numpy.array([row.embedding for row in reply.data])

    def label(keywords, exemplars):
        return ask("Give a 3-6 word topic label for these explanations of classifier errors:\n" + "\n".join(exemplars[:5]))

    def explain_cause(topic_label, exemplars):
        return ask(
            f"Topic: {topic_label}\nIn two sentences, state the common root cause behind these classifier errors:\n"
            + "\n".join(exemplars)
        )

    topic_model = k_means_topic_model(embed, label, explain_cause, chat_budget)
    topics = cluster_explanations(rows, topic_model, by_quadrant=True)
    cost = (tokens["input"] * 0.10 + tokens["output"] * 0.50 + tokens["embedding"] * 0.02) / 1_000_000
    report = {
        "quadrant_sizes": {quadrant: sum(row["quadrant"] == quadrant for row in rows) for quadrant in QUADRANTS},
        "chat_calls": chat_budget.calls_made,
        "embedding_calls": embedding_budget.calls_made,
        "tokens": tokens,
        "estimated_cost_dollars": round(cost, 4),
        "topics": summarize_topics(topics, rows),
    }
    Path(arguments.output).write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
