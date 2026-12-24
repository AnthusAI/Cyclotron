import asyncio
import json
from types import SimpleNamespace

from .policy_elements import PolicyElement, propose_policy_elements

POLICY = (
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


def propose(elements, policy=POLICY, existing=()):
    return asyncio.run(propose_policy_elements(Transport(elements), policy, existing))


def test_a_rule_becomes_a_yes_no_element_that_quotes_its_source_sentence():
    accepted, refused = propose([element()])
    assert refused == []
    assert accepted == (PolicyElement("is-a-launch-announcement", element()["instructions"], LAUNCH_QUOTE, "exclude"),)
    assert accepted[0].as_task() == {
        "name": "is-a-launch-announcement",
        "labels": ["yes", "no"],
        "instructions": element()["instructions"],
    }


def test_an_element_that_quotes_a_rule_the_policy_does_not_state_is_refused():
    accepted, refused = propose([element(quote="We never cover sports.")])
    assert accepted == () and refused == [
        {"name": "is-a-launch-announcement", "reason": "the quote is not a sentence of the policy"}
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


def test_a_site_may_have_at_most_ten_elements_from_its_policy():
    rows = [
        element(name=f"launch-{n}", instructions=f"Is this story launch number {chr(97 + n)} for a product or model?")
        for n in range(12)
    ]
    accepted, refused = propose(rows)
    assert len(accepted) == 10 and [row["reason"] for row in refused] == ["more elements than a site may have"] * 2


def test_no_policy_means_no_call_and_no_elements():
    transport = Transport([element()])
    assert asyncio.run(propose_policy_elements(transport, "  ", ())) == ((), [])
    assert transport.messages == []


def test_a_rule_added_to_the_policy_reaches_the_next_proposal():
    transport = Transport([])
    asyncio.run(propose_policy_elements(transport, POLICY + " We never cover rumors.", ()))
    assert "We never cover rumors." in transport.messages[0][1]["content"]
