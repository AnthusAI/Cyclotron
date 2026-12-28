import pytest

from .iteration_acceptance import accept_iteration, majority_baseline
from .sibling_rule import SiblingRule, judge_site, parse_sibling_rule
from .vote_examples import Vote


def verdict(*, compared, incoming_right, candidate_right, incoming_agreed, candidate_agreed):
    from .iteration_acceptance import SIGNIFICANCE, sign_test_p

    p = sign_test_p(candidate_right, incoming_right)
    return {
        "accepted": not (incoming_right > candidate_right and p < SIGNIFICANCE),
        "compared": compared,
        "incomingRight": incoming_right,
        "candidateRight": candidate_right,
        "incomingAgreed": incoming_agreed,
        "candidateAgreed": candidate_agreed,
        "p": p,
    }


A_LARGE_SITE_A_LITTLE_WORSE = verdict(
    compared=2000, incoming_right=180, candidate_right=140, incoming_agreed=1400, candidate_agreed=1360
)
A_SMALL_SITE_WITH_NO_RIGHT_ANSWER_LEFT = verdict(
    compared=50, incoming_right=5, candidate_right=0, incoming_agreed=45, candidate_agreed=40
)


def test_the_default_rule_is_todays_and_a_rule_is_named_in_the_environment():
    assert parse_sibling_rule("") == SiblingRule()
    assert parse_sibling_rule("any-drop").kind == "any-drop"
    assert parse_sibling_rule("floor:2.5") == SiblingRule("floor", 2.5)
    assert parse_sibling_rule("floor:2.5").named() == "floor:2.5"
    for unknown in ("often", "floor:-1", "floor:"):
        with pytest.raises(ValueError):
            parse_sibling_rule(unknown)


def test_a_significant_loss_refuses_under_todays_rule_and_a_small_one_does_not():
    assert not judge_site(A_LARGE_SITE_A_LITTLE_WORSE, SiblingRule())["accepted"]
    assert judge_site(A_SMALL_SITE_WITH_NO_RIGHT_ANSWER_LEFT, SiblingRule())["accepted"]


def test_any_drop_refuses_a_small_site_that_the_significance_test_cannot_see():
    judged = judge_site(A_SMALL_SITE_WITH_NO_RIGHT_ANSWER_LEFT, SiblingRule("any-drop"))
    assert not judged["accepted"] and judged["siblingRule"] == "any-drop"


def test_a_floor_tolerates_a_loss_under_it_on_a_large_site_and_leaves_small_sites_to_todays_rule():
    assert judge_site(A_LARGE_SITE_A_LITTLE_WORSE, SiblingRule("floor", 2.0))["accepted"]
    refused = judge_site(A_LARGE_SITE_A_LITTLE_WORSE, SiblingRule("floor", 1.5))
    assert not refused["accepted"] and refused["pointsLost"] == 2.0
    assert judge_site(A_SMALL_SITE_WITH_NO_RIGHT_ANSWER_LEFT, SiblingRule("floor", 0.0))["accepted"]


def test_the_report_beside_two_versions_says_what_always_giving_the_common_answer_would_score():
    votes = [Vote("o", f"i{n}", {"text": "t"}, "include" if n < 7 else "exclude", "") for n in range(10)]
    incoming = {f"i{n}": "include" for n in range(10)}
    candidate = {f"i{n}": "include" if n < 8 else "exclude" for n in range(10)}
    baseline = majority_baseline(votes, incoming, candidate)
    assert baseline["majorityLabel"] == "include" and baseline["majorityRate"] == 0.7
    assert baseline["incomingRate"] == 0.7 and baseline["candidateRate"] == 0.9 and baseline["candidateBeatsMajority"]
    assert accept_iteration(votes, incoming, candidate, total_votes=0)["incomingAgreed"] == 7
