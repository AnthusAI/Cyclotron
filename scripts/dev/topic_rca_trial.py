"""Run the topic root cause trial over an exported JSONL of labeled predictions.

Each input line: item_id, text, human_label (bool), predicted_probability, human_explanation. Needs OPENAI_API_KEY.
"""

import argparse
import asyncio
import json
import time
from pathlib import Path

from decision_flywheel.topic_root_cause import (
    CallBudget,
    LabeledPrediction,
    biblicus_topic_model,
    report_as_json,
    run_topic_analysis,
)

EXPLANATION_INSTRUCTION = (
    "A relevance classifier made a prediction about a story and a human labeled it. In two sentences, explain why the "
    "classifier's prediction and the human's label {relation}. Name the specific features of the story involved."
)


def read_records(path):
    return [LabeledPrediction(**json.loads(line)) for line in Path(path).read_text().splitlines() if line.strip()]


def build_clients(model):
    from openai import AsyncOpenAI, OpenAI

    return AsyncOpenAI(max_retries=0, timeout=120), OpenAI(max_retries=0, timeout=120), model


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("records")
    parser.add_argument("--model", required=True)
    parser.add_argument("--cutoff", type=float, default=0.5)
    parser.add_argument("--per-quadrant", type=int, default=100)
    parser.add_argument("--max-calls", type=int, default=480)
    parser.add_argument("--seed", default="topic-rca-trial-1")
    parser.add_argument("--checkpoint", default="topic_rca_checkpoint.jsonl")
    parser.add_argument("--output", default="topic_rca_report.json")
    parser.add_argument("--call-log", default="topic_rca_calls.jsonl")
    parser.add_argument("--pooled", action="store_true", help="cluster all quadrants together")
    arguments = parser.parse_args()

    from biblicus.analysis.reinforcement_memory import sentence_transformer_embedder

    asynchronous, synchronous, model = build_clients(arguments.model)
    budget = CallBudget(arguments.max_calls)

    def log_call(kind, reply):
        usage = reply.usage
        cost = (usage.prompt_tokens * 0.10 + usage.completion_tokens * 0.50) / 1_000_000
        with open(arguments.call_log, "a") as handle:
            handle.write(
                json.dumps(
                    {
                        "kind": kind,
                        "input_tokens": usage.prompt_tokens,
                        "output_tokens": usage.completion_tokens,
                        "estimated_cost_dollars": cost,
                    }
                )
                + "\n"
            )

    async def explainer(record, quadrant):
        relation = "agree" if quadrant in ("true_positive", "true_negative") else "disagree"
        prompt = (
            EXPLANATION_INSTRUCTION.format(relation=relation)
            + f"\n\nClassifier probability of relevant: {record.predicted_probability:.2f}\n"
            + f"Human label relevant: {record.human_label}\nHuman reason: {record.human_explanation}\n\nStory:\n{record.text[:4000]}"
        )
        reply = await asynchronous.chat.completions.create(model=model, messages=[{"role": "user", "content": prompt}])
        log_call("explanation", reply)
        return reply.choices[0].message.content.strip()

    def ask(prompt):
        reply = synchronous.chat.completions.create(model=model, messages=[{"role": "user", "content": prompt}])
        log_call("topic", reply)
        return reply.choices[0].message.content.strip()

    def label(keywords, exemplars):
        return ask("Give a 3-6 word topic label for these explanations of classifier errors:\n" + "\n".join(exemplars[:5]))

    def explain_cause(topic_label, exemplars):
        return ask(
            f"Topic: {topic_label}\nIn two sentences, state the common root cause behind these classifier errors:\n"
            + "\n".join(exemplars)
        )

    topic_model = biblicus_topic_model(sentence_transformer_embedder(model_id="all-MiniLM-L6-v2"), label, explain_cause, budget)
    started = time.monotonic()
    report = asyncio.run(
        run_topic_analysis(
            read_records(arguments.records),
            arguments.cutoff,
            arguments.per_quadrant,
            arguments.seed,
            explainer,
            topic_model,
            budget,
            arguments.checkpoint,
            by_quadrant=not arguments.pooled,
        )
    )
    report["seconds"] = round(time.monotonic() - started, 1)
    Path(arguments.output).write_text(report_as_json(report))
    print(report_as_json(report))


if __name__ == "__main__":
    main()
