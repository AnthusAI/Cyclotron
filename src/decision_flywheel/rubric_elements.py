"""A rubric turned into proposed decision elements.

An element is a yes/no question about the item, never the final decision. Each one must quote the rubric sentence it
comes from, so a proposal can be traced to its rule and a made-up rule can be refused. The element test decides
which proposed elements stay; this only proposes.
"""

import json
import re
from dataclasses import dataclass

ELEMENT_NAME_PATTERN = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
FINAL_DECISION_WORDS = re.compile(r"\b(relevant|relevance|should|include|exclude|worth)\b", re.IGNORECASE)
MINIMUM_INSTRUCTION_CHARACTERS = 20
MAXIMUM_INSTRUCTION_CHARACTERS = 400
EXPECTED_DIRECTIONS = ("include", "exclude", "unsure")

RUBRIC_ELEMENT_SYSTEM = (
    "You turn the written rubric of a classifier into decision elements for it. An element is one yes/no "
    "question about an item that a reader could answer from the item alone, such as whether it is a launch "
    "announcement. Never ask for the final decision, and never use the words relevant, should, include or exclude. "
    "For every element give: name (lowercase words joined by hyphens), instructions (the question, ending with a "
    "question mark), quote (one sentence copied exactly from the rubric that the element comes from) and leans "
    "(include, exclude or unsure: which way a yes answer is expected to push the decision). "
    "Propose an element for every rule the rubric states and for every recurring cause of error listed after it, "
    "and only for those. Copy the quote exactly from the rubric or from a listed cause. "
    'Reply with one JSON object: {"elements": [{"name": "...", "instructions": "...", "quote": "...", "leans": "..."}]}.'
)


@dataclass(frozen=True)
class RubricElement:
    name: str
    instructions: str
    quote: str
    leans: str

    def as_task(self):
        return {"name": self.name, "labels": ["yes", "no"], "instructions": self.instructions}


def _squeezed(text):
    return " ".join(str(text).split()).lower()


def refusal_reason(row, rubric, taken_names, taken_instructions):
    if not isinstance(row, dict):
        return "not an object"
    name, instructions = str(row.get("name", "")).strip(), str(row.get("instructions", "")).strip()
    quote, leans = str(row.get("quote", "")).strip(), str(row.get("leans", "")).strip()
    if not ELEMENT_NAME_PATTERN.fullmatch(name) or len(name) > 48:
        return "the name is not lowercase words joined by hyphens"
    if not instructions.endswith("?") or not (
        MINIMUM_INSTRUCTION_CHARACTERS <= len(instructions) <= MAXIMUM_INSTRUCTION_CHARACTERS
    ):
        return "the instructions are not a question of a sensible length"
    if FINAL_DECISION_WORDS.search(instructions):
        return "the instructions ask for the final decision"
    if not quote or _squeezed(quote) not in _squeezed(rubric):
        return "the quote is not a sentence of the rubric"
    if leans not in EXPECTED_DIRECTIONS:
        return "leans is not include, exclude or unsure"
    if name in taken_names or _squeezed(instructions) in taken_instructions:
        return "duplicates an element already proposed or live"
    return None


def causes_text(causes):
    return "\n".join(f"- {cause}" for cause in causes)


async def propose_rubric_elements(transport, rubric, existing_tasks=(), causes=()):
    """-> (accepted RubricElements, [{"name", "reason"}] refused).

    The rubric is an output's written rules, handed in by its application. ``causes`` are the recurring reasons the live
    decisions and the votes differ, each one sentence; an element may quote either source."""
    if not rubric or not str(rubric).strip():
        return (), []
    content = str(rubric)
    source = content
    if causes:
        listed = causes_text(causes)
        content += "\n\nRecurring causes of error:\n" + listed
        source += "\n" + listed
    messages = [{"role": "system", "content": RUBRIC_ELEMENT_SYSTEM}, {"role": "user", "content": content}]
    reply = await transport.acomplete(messages)
    rows = json.loads(reply.content).get("elements", [])
    taken_names = {task.name for task in existing_tasks}
    taken_instructions = {_squeezed(task.instructions) for task in existing_tasks}
    accepted, refused = [], []
    for row in rows:
        reason = refusal_reason(row, source, taken_names, taken_instructions)
        if reason is not None:
            refused.append({"name": str(row.get("name", "")) if isinstance(row, dict) else "", "reason": reason})
            continue
        element = RubricElement(row["name"].strip(), row["instructions"].strip(), row["quote"].strip(), row["leans"].strip())
        accepted.append(element)
        taken_names.add(element.name)
        taken_instructions.add(_squeezed(element.instructions))
    return tuple(accepted), refused
