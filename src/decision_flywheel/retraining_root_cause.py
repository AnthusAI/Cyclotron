"""The root cause step of a retrain: corpus-level topics of why the live decisions disagree with editors' votes.

Only votes whose live decision is on record take part, so a prediction always came before the label it is judged by.
Failure here never fails a retrain: the optimizer then works from the votes alone, as it did before.
"""

import json
import tempfile
from dataclasses import dataclass

from .topic_root_cause import CallBudget, LabeledPrediction, biblicus_topic_model, run_topic_analysis

EXPLANATION_SYSTEM = (
    "A classifier's decision about a story was compared with an editor's vote. In two sentences, say why the decision "
    "and the vote agree or differ, naming the features of the story involved. "
    'Reply with one JSON object: {"explanation": "..."}.'
)
LABEL_SYSTEM = 'Reply with one JSON object {"label": "..."}: a 3 to 6 word label for the common theme of these explanations.'
CAUSE_SYSTEM = 'Reply with one JSON object {"cause": "..."}: in two sentences, the root cause shared by these classifier errors.'


@dataclass(frozen=True)
class RootCauseSettings:
    maximum_per_quadrant: int = 100
    maximum_calls: int = 480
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
            )
        )
    return records


def _content(reply, field):
    return str(json.loads(reply.content)[field])


class OpenAIRootCause:
    """Explanations and topic wording through the optimizer's own OpenAI transport, so its call ceiling covers them."""

    def __init__(self, transport, embed, settings=RootCauseSettings()):
        self.transport, self.embed, self.settings = transport, embed, settings

    async def explainer(self, record, quadrant):
        prompt = (
            f"Quadrant: {quadrant}\nClassifier said relevant: {record.predicted_probability >= self.settings.cutoff}\n"
            f"Editor said relevant: {record.human_label}\nEditor's reason: {record.human_explanation}\n\nStory:\n{record.text}"
        )
        messages = [{"role": "system", "content": EXPLANATION_SYSTEM}, {"role": "user", "content": prompt}]
        return _content(await self.transport.acomplete(messages), "explanation")

    def label(self, keywords, exemplars):
        messages = [{"role": "system", "content": LABEL_SYSTEM}, {"role": "user", "content": "\n".join(exemplars[:5])}]
        return _content(self.transport(messages), "label")

    def explain_cause(self, topic_label, exemplars):
        messages = [
            {"role": "system", "content": CAUSE_SYSTEM},
            {"role": "user", "content": f"Topic: {topic_label}\n" + "\n".join(exemplars)},
        ]
        return _content(self.transport(messages), "cause")

    async def analyze(self, output, records):
        budget = CallBudget(self.settings.maximum_calls)
        model = biblicus_topic_model(self.embed, self.label, self.explain_cause, budget)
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
        return report


def optimizer_view(report):
    """What the prompt writer reads: the confusion matrix and topics, never individual explanations of other items."""
    return {
        "confusion": report["confusion"],
        "topics": [
            {key: topic[key] for key in ("quadrant", "label", "cause", "count", "exemplars")} for topic in report["topics"]
        ],
    }


async def root_causes_for_due_outputs(root_cause, due, votes, state_votes, specs):
    """Each due output's topic report, or nothing for an output whose analysis failed."""
    found = {}
    for output in due:
        spec = specs[output]
        records = records_for_output(votes.get(output, ()), state_votes.get(output, {}), spec.positive_label, spec.input_field)
        if not records:
            continue
        try:
            found[output] = optimizer_view(await root_cause.analyze(output, records))
        except Exception as error:  # noqa: BLE001 - the retrain goes on without this step
            print(json.dumps({"event": "root_cause_failed", "output": output, "type": type(error).__name__}), flush=True)
    return found
