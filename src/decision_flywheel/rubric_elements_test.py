import asyncio
import json
from types import SimpleNamespace

from .rubric_elements import RubricElement, propose_rubric_elements

RUBRIC = (
    "We cover how information systems work and fail. We do not cover release announcements on their own: "
    "a launch post, a press release or a now available note. Prefer primary documentation."
)
LAUNCH_QUOTE = "We do not cover release announcements on their own: a launch post, a press release or a now available note."


class Transport:
    def __init__(self, elements):
        self.elements, self.messages = elements, []

    async def acomplete(self, messages):
        self.messages.append(messages)
        return SimpleNamespace(content=json.dumps({"elements": self.elements}))


def element(**changes):
    return {
        "name": "is-a-launch-announcement",
        "instructions": "Is this story a launch post or press release for a product, model or feature?",
        "quote": LAUNCH_QUOTE,
        "leans": "exclude",
        **changes,
    }


def propose(elements, rubric=RUBRIC, existing=()):
    return asyncio.run(propose_rubric_elements(Transport(elements), rubric, existing))


def test_a_rule_becomes_a_yes_no_element_that_quotes_its_source_sentence():
    accepted, refused = propose([element()])
    assert refused == []
    assert accepted == (RubricElement("is-a-launch-announcement", element()["instructions"], LAUNCH_QUOTE, "exclude"),)
    assert accepted[0].as_task() == {
        "name": "is-a-launch-announcement",
        "labels": ["yes", "no"],
        "instructions": element()["instructions"],
    }


def test_an_element_that_quotes_a_rule_the_rubric_does_not_state_is_refused():
    accepted, refused = propose([element(quote="We never cover sports.")])
    assert accepted == () and refused == [
        {"name": "is-a-launch-announcement", "reason": "the quote is not a sentence of the rubric"}
    ]


def test_vague_and_final_decision_elements_are_refused_with_their_reasons():
    rows = [
        element(name="Not Valid"),
        element(name="no-question", instructions="Whether this story is a launch announcement for a product."),
        element(name="asks-the-decision", instructions="Should this story be included in the publication?"),
        element(name="bad-direction", leans="maybe"),
    ]
    accepted, refused = propose(rows)
    assert accepted == ()
    assert [row["reason"] for row in refused] == [
        "the name is not lowercase words joined by hyphens",
        "the instructions are not a question of a sensible length",
        "the instructions ask for the final decision",
        "leans is not include, exclude or unsure",
    ]


def test_a_duplicate_of_a_proposed_or_live_element_is_refused():
    live = [SimpleNamespace(name="is-a-launch-announcement", instructions="Is it a launch?")]
    accepted, refused = propose([element()], existing=live)
    assert accepted == () and refused[0]["reason"] == "duplicates an element already proposed or live"
    accepted, refused = propose([element(), element(instructions="Is this a launch post or a press release for a model?")])
    assert len(accepted) == 1 and refused[0]["reason"] == "duplicates an element already proposed or live"


def test_a_site_may_have_as_many_elements_from_its_rubric_as_it_states_rules():
    rows = [
        element(name=f"launch-{n}", instructions=f"Is this story launch number {chr(97 + n)} for a product or model?")
        for n in range(12)
    ]
    accepted, refused = propose(rows)
    assert len(accepted) == 12 and refused == []


def test_no_rubric_means_no_call_and_no_elements():
    transport = Transport([element()])
    assert asyncio.run(propose_rubric_elements(transport, "  ", ())) == ((), [])
    assert transport.messages == []


def test_a_rule_added_to_the_rubric_reaches_the_next_proposal():
    transport = Transport([])
    asyncio.run(propose_rubric_elements(transport, RUBRIC + " We never cover rumors.", ()))
    assert "We never cover rumors." in transport.messages[0][1]["content"]


CAUSE = "standalone product announcements: items that announce a model but show nothing a reader can run"


def test_a_recurring_cause_of_error_is_offered_beside_the_rubric_and_an_element_may_quote_it():
    transport = Transport(
        [
            element(
                name="announces-without-evidence",
                quote=CAUSE,
                instructions="Does the item only announce a model and show nothing a reader can run?",
            )
        ]
    )
    accepted, refused = asyncio.run(propose_rubric_elements(transport, RUBRIC, (), (CAUSE,)))
    assert refused == [] and [e.name for e in accepted] == ["announces-without-evidence"]
    user_message = transport.messages[0][1]["content"]
    assert user_message.startswith(RUBRIC) and CAUSE in user_message


def test_a_quote_that_is_in_neither_the_rubric_nor_a_cause_is_still_refused():
    accepted, refused = asyncio.run(
        propose_rubric_elements(Transport([element(quote="A sentence nobody wrote.")]), RUBRIC, (), (CAUSE,))
    )
    assert accepted == () and refused[0]["reason"] == "the quote is not a sentence of the rubric"
