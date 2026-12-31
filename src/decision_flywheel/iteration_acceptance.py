"""Whether a new iteration replaces the version going into the cycle, from one site's votes.

A young cyclotron has too few labels to prove anything, so an iteration is accepted unless it is significantly worse.
Once a site has enough votes, an iteration must show a significant improvement. Scores are paired on the same votes,
which must have been hidden from whatever produced the candidate.
"""

from collections import Counter
from collections.abc import Mapping, Sequence
from math import comb

from .vote_examples import RECORDER_KINDS, Vote, recorder_kind

SIGNIFICANCE = 0.05
STRICT_AFTER_VOTES = 200


def sign_test_p(first: int, second: int) -> float:
    """Two-sided exact sign test on the items where two paired versions differ."""
    differing = first + second
    if not differing:
        return 1.0
    tail = sum(comb(differing, count) for count in range(min(first, second) + 1))
    return min(1.0, 2 * tail / 2**differing)


def accept_iteration(
    votes: Sequence[Vote], incoming: Mapping[str, str], candidate: Mapping[str, str], *, total_votes: int
) -> dict:
    """The decision on ``candidate`` against ``incoming``, with the evidence and the rule that produced it."""
    if len({vote.output for vote in votes}) > 1:
        raise ValueError("votes count per site: compare one output's votes at a time")
    rows = [vote for vote in votes if vote.item_id in incoming and vote.item_id in candidate]
    candidate_right = sum(candidate[v.item_id] == v.label and incoming[v.item_id] != v.label for v in rows)
    incoming_right = sum(incoming[v.item_id] == v.label and candidate[v.item_id] != v.label for v in rows)
    p = sign_test_p(candidate_right, incoming_right)
    if total_votes < STRICT_AFTER_VOTES:
        phase = "accept-unless-significantly-worse"
        accepted = not (incoming_right > candidate_right and p < SIGNIFICANCE)
    else:
        phase = "require-improvement"
        accepted = candidate_right > incoming_right and p < SIGNIFICANCE
    return {
        "accepted": accepted,
        "phase": phase,
        "totalVotes": total_votes,
        "compared": len(rows),
        "candidateAgreed": sum(candidate[v.item_id] == v.label for v in rows),
        "incomingAgreed": sum(incoming[v.item_id] == v.label for v in rows),
        "candidateRight": candidate_right,
        "incomingRight": incoming_right,
        "p": p,
        "rule": {"test": "paired-sign-two-sided", "significance": SIGNIFICANCE, "strictAfterVotes": STRICT_AFTER_VOTES},
    }


def majority_baseline(votes: Sequence[Vote], incoming: Mapping[str, str], candidate: Mapping[str, str]) -> dict:
    """What always giving the votes' most common answer would score on the same votes, beside both versions."""
    rows = [vote for vote in votes if vote.item_id in incoming and vote.item_id in candidate]
    if not rows:
        return {"votes": 0}
    counts = Counter(vote.label for vote in rows)
    label, count = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[0]
    return {
        "votes": len(rows),
        "majorityLabel": label,
        "majorityRate": count / len(rows),
        "incomingRate": sum(incoming[v.item_id] == v.label for v in rows) / len(rows),
        "candidateRate": sum(candidate[v.item_id] == v.label for v in rows) / len(rows),
        "candidateBeatsMajority": sum(candidate[v.item_id] == v.label for v in rows) > count,
    }


NEAR_EMPTY_TEXT_CHARACTERS = 300
MINIMUM_COMPARED_VOTES_FOR_A_GROUP_RULE = 30


def agreement_by_content(
    votes: Sequence[Vote], incoming: Mapping[str, str], candidate: Mapping[str, str], input_field: str = "text"
) -> dict:
    """The same paired comparison for votes on items with little text and for the rest, so a gain on one group
    cannot hide a loss on the other. Only reported: acceptance is decided on all votes together."""
    groups = {"nearEmpty": [], "fuller": []}
    for vote in votes:
        groups[
            "nearEmpty" if len(str(vote.values.get(input_field, "")).strip()) < NEAR_EMPTY_TEXT_CHARACTERS else "fuller"
        ].append(vote)
    report = {}
    for name, group in groups.items():
        rows = [vote for vote in group if vote.item_id in incoming and vote.item_id in candidate]
        row = accept_iteration(group, incoming, candidate, total_votes=0)
        report[name] = {
            "votes": len(group),
            "incomingAgreed": sum(incoming[vote.item_id] == vote.label for vote in rows),
            **{key: row[key] for key in ("compared", "candidateAgreed", "candidateRight", "incomingRight", "p")},
            "significantlyWorse": row["incomingRight"] > row["candidateRight"] and row["p"] < SIGNIFICANCE,
        }
    return report


def agreement_by_recorder(votes: Sequence[Vote], incoming: Mapping[str, str], candidate: Mapping[str, str]) -> dict:
    """Both versions' agreement with the votes of each kind of recorder. Only reported: every vote counts the same."""
    report = {}
    for kind in RECORDER_KINDS:
        group = [vote for vote in votes if recorder_kind(vote.recorded_by) == kind]
        rows = [vote for vote in group if vote.item_id in incoming and vote.item_id in candidate]
        report[kind] = {
            "votes": len(group),
            "compared": len(rows),
            "incomingAgreed": sum(incoming[vote.item_id] == vote.label for vote in rows),
            "candidateAgreed": sum(candidate[vote.item_id] == vote.label for vote in rows),
        }
    return report


def refuse_when_a_group_lost(acceptance: dict, by_content: Mapping[str, dict]) -> dict:
    """An accepted iteration is refused when it is significantly worse on items with little text, or on the rest,
    provided that group has enough compared votes to say so."""
    lost = sorted(
        name
        for name, group in by_content.items()
        if group["compared"] >= MINIMUM_COMPARED_VOTES_FOR_A_GROUP_RULE and group["significantlyWorse"]
    )
    if not acceptance["accepted"] or not lost:
        return acceptance
    return {**acceptance, "accepted": False, "groupsLost": lost}
