"""The root cause step of a retrain: corpus-level topics of why the live decisions disagree with editors' votes.

Only votes whose live decision is on record take part, so a prediction always came before the label it is judged by.
Failure here never fails a retrain: the optimizer then works from the votes alone, as it did before.
"""

import json
import tempfile
from dataclasses import dataclass

from .iteration_learning import training_votes
from .retraining_spend import OPENAI_CHAT, OPENAI_EMBEDDINGS, MeteredChatTransport, metered_embedding, price
from .topic_root_cause import CallBudget, LabeledPrediction, k_means_topic_model, run_topic_analysis

EXPLANATION_SYSTEM = (
    "A classifier's decision about a story was compared with an editor's vote. In two sentences, say why the decision "
    "and the vote agree or differ, naming the features of the story involved. "
    'Reply with one JSON object: {"explanation": "..."}.'
)
LABEL_SYSTEM = 'Reply with one JSON object {"label": "..."}: a 3 to 6 word label for the common theme of these explanations.'
CAUSE_SYSTEM = (
    'Reply with one JSON object {"cause": "..."}: in two sentences, the root cause shared by these classifier errors. '
    "Say which of the classifier's rules was missed or misapplied, or that no rule covers it, and name the fact about the story "
    "that a new yes/no question could detect."
)


@dataclass(frozen=True)
class RootCauseSettings:
    maximum_per_quadrant: int = 100
    maximum_calls: int = 480
    maximum_embedding_calls: int = 20
    cutoff: float = 0.5
    seed: str = "retraining-root-cause"


def records_for_output(output_votes, state_votes, positive_label, input_field):
    """Votes with a live decision on record, as labeled predictions that are exactly right or exactly wrong."""
    records = []
    for vote in output_votes:
        decided = (state_votes.get(vote.item_id) or {}).get("decided")
        if not decided:
            continue
        records.append(
            LabeledPrediction(
                vote.item_id,
                str(vote.values.get(input_field, ""))[:4000],
                vote.label == positive_label,
                1.0 if decided["label"] == positive_label else 0.0,
                vote.comment,
                vote.recorded_by,
            )
        )
    return records


def _content(reply, field):
    return str(json.loads(reply.content)[field])


class OpenAIRootCause:
    """Explanations and topic wording through the optimizer's own OpenAI transport, so its call ceiling covers them."""

    def __init__(self, transport, embed, settings=RootCauseSettings()):
        self.transport, self.settings = transport, settings
        self._embed, self.embedding_budget = embed, CallBudget(settings.maximum_embedding_calls)
        self.chat_tokens = {"input": 0, "output": 0}
        self.rules = ""

    embedding_tokens = 0

    def keep_within(self, ledger):
        self.transport = MeteredChatTransport(self.transport, ledger)
        self._embed = metered_embedding(self._embed, ledger)

    async def embed(self, texts):
        self.embedding_budget.spend()
        self.embedding_tokens += sum(len(text) for text in texts) // 4
        return await self._embed(texts)

    def _noted(self, reply):
        usage = getattr(reply, "usage", None) or {}
        self.chat_tokens["input"] += usage.get("prompt_tokens", 0)
        self.chat_tokens["output"] += usage.get("completion_tokens", 0)
        return reply

    async def explainer(self, record, quadrant):
        rules = f"The classifier's rules:\n{self.rules}\n\n" if self.rules else ""
        prompt = (
            f"{rules}Quadrant: {quadrant}\nClassifier said relevant: {record.predicted_probability >= self.settings.cutoff}\n"
            f"Editor said relevant: {record.human_label}\nEditor's reason: {record.human_explanation}\n\nStory:\n{record.text}"
        )
        messages = [{"role": "system", "content": EXPLANATION_SYSTEM}, {"role": "user", "content": prompt}]
        return _content(self._noted(await self.transport.acomplete(messages)), "explanation")

    async def label(self, keywords, exemplars):
        messages = [{"role": "system", "content": LABEL_SYSTEM}, {"role": "user", "content": "\n".join(exemplars[:5])}]
        return _content(self._noted(await self.transport.acomplete(messages)), "label")

    async def explain_cause(self, topic_label, exemplars):
        messages = [
            {"role": "system", "content": CAUSE_SYSTEM},
            {
                "role": "user",
                "content": (f"The classifier's rules:\n{self.rules}\n\n" if self.rules else "")
                + f"Topic: {topic_label}\n"
                + "\n".join(exemplars),
            },
        ]
        return _content(self._noted(await self.transport.acomplete(messages)), "cause")

    async def analyze(self, output, records, rules=""):
        self.rules = rules
        budget = CallBudget(self.settings.maximum_calls)
        model = k_means_topic_model(self.embed, self.label, self.explain_cause, budget)
        with tempfile.TemporaryDirectory() as directory:
            report = await run_topic_analysis(
                records,
                self.settings.cutoff,
                self.settings.maximum_per_quadrant,
                f"{self.settings.seed}:{output}",
                self.explainer,
                model,
                budget,
                f"{directory}/explanations.jsonl",
            )
        report["embeddingCalls"] = self.embedding_budget.calls_made
        report["chatTokens"] = dict(self.chat_tokens)
        report["estimatedCostDollars"] = round(
            price(OPENAI_CHAT, self.chat_tokens["input"], self.chat_tokens["output"])
            + price(OPENAI_EMBEDDINGS, self.embedding_tokens),
            4,
        )
        return report


def optimizer_view(report):
    """What the prompt writer reads: the confusion matrix and topics, never individual explanations of other items."""
    return {
        "confusion": report["confusion"],
        "topics": [
            {key: topic[key] for key in ("quadrant", "label", "cause", "count", "exemplars")} for topic in report["topics"]
        ],
    }


async def root_causes_for_due_outputs(root_cause, due, votes, state_votes, specs, seed, maximum_votes=None, rules=None):
    """Each due output's topics for the prompt writer, and a record of what happened for every due output.

    The record says plainly when the step was skipped or failed and why, so it can never be skipped silently. Only the
    votes a site learns from are explained: the evaluation votes its new version is judged on never reach the prompt writer.
    """
    found, record = {}, {}
    for output in due:
        spec = specs[output]
        learnable = training_votes(votes.get(output, ()), spec.task, seed, maximum_votes)
        records = records_for_output(learnable, state_votes.get(output, {}), spec.positive_label, spec.input_field)
        if not records:
            record[output] = {"status": "skipped", "reason": "no voted item has a live decision on record"}
            continue
        try:
            report = await root_cause.analyze(output, records, (rules or {}).get(output, ""))
        except Exception as error:  # noqa: BLE001 - the retrain goes on without this step
            print(json.dumps({"event": "root_cause_failed", "output": output, "type": type(error).__name__}), flush=True)
            record[output] = {"status": "failed", "reason": type(error).__name__}
            continue
        found[output] = optimizer_view(report)
        record[output] = {
            "status": "ran",
            "confusion": report["confusion"],
            "explained": report["explained"],
            "chatCalls": report["calls_made"],
            "embeddingCalls": report["embeddingCalls"],
            "tokens": {**report["chatTokens"], "embedding": root_cause.embedding_tokens},
            "estimatedCostDollars": report["estimatedCostDollars"],
            "topics": [{key: topic[key] for key in ("quadrant", "label", "cause", "count")} for topic in report["topics"]],
        }
    for output, outcome in record.items():
        print(json.dumps({"event": "root_cause_outcome", "output": output, **outcome}), flush=True)
    return found, record
