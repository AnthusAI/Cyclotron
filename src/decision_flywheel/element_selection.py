"""Which of a version's decision elements earn their place, judged on answers already collected for the fit.

The incumbent's elements and the optimizer's proposed ones are tried together and judged one at a time: an element
stays only when adding it to the main decision improves cross-validated predictions of the editors' votes, with a
bootstrap lower bound above zero, and is not a copy of an element already kept.
"""

from dataclasses import dataclass

from .bounded_answers import answers_for
from .diagnosis import choose_elements
from .element_stats import cv_gain


@dataclass(frozen=True)
class ElementSelection:
    kept_names: tuple
    verdicts: dict

    @property
    def dropped_names(self):
        return tuple(name for name, verdict in self.verdicts.items() if not verdict["kept"])


def select_elements_from_answers(main_positive_probabilities, positive_votes, element_answer_probabilities):
    """``element_answer_probabilities`` maps each element name to one list of answer probabilities per story."""
    cross_validated_gains = {
        name: {"cv": cv_gain(main_positive_probabilities, answers, positive_votes, seed=0, repeats=3, bootstrap=300)}
        for name, answers in element_answer_probabilities.items()
    }
    first_answer_per_story = {name: [story[0] for story in answers] for name, answers in element_answer_probabilities.items()}
    kept, verdicts = choose_elements(cross_validated_gains, first_answer_per_story)
    return ElementSelection(tuple(kept), verdicts)


async def select_elements(wheel, config, pool, now):
    if len(config.task.labels) != 2 or not config.tasks:
        return ElementSelection(
            tuple(task.name for task in config.tasks),
            {task.name: {"kept": True, "reason": "not screened: needs a two-label decision"} for task in config.tasks},
        )
    positive_label = config.task.labels[0]
    batches = await answers_for(wheel, config, [row.item for row in pool], pool, now, phase="fit")
    features_per_story = [wheel._features(config, batch) for batch in batches]
    element_answer_probabilities = {
        task.name: [[features[f"{task.name}/{label}"] for label in task.labels[:-1]] for features in features_per_story]
        for task in config.tasks
    }
    return select_elements_from_answers(
        [features[f"decision/{positive_label}"] for features in features_per_story],
        [row.label == positive_label for row in pool],
        element_answer_probabilities,
    )
