import pytest

from .iteration_acceptance import STRICT_AFTER_VOTES, accept_iteration, sign_test_p
from .vote_examples import Vote


def votes(count, *, label="include"):
    return [Vote("site", f"item-{n}", {"text": f"story {n}"}, label) for n in range(count)]


def said(rows, *, right, wrong=0):
    """Labels that are right on the first ``right`` rows, wrong on the next ``wrong``, and right after that."""
    other = {"include": "exclude", "exclude": "include"}
    return {vote.item_id: other[vote.label] if right <= index < right + wrong else vote.label for index, vote in enumerate(rows)}


def test_the_sign_test_is_two_sided_and_certain_when_nothing_differs():
    assert sign_test_p(0, 0) == 1.0
    assert sign_test_p(2, 15) == pytest.approx(0.00235, abs=1e-4)
    assert sign_test_p(15, 2) == sign_test_p(2, 15)


def test_a_young_cyclotron_accepts_an_iteration_with_no_evidence_either_way():
    rows = votes(10)
    decision = accept_iteration(rows, said(rows, right=10), said(rows, right=10), total_votes=10)
    assert decision["accepted"]
    assert decision["phase"] == "accept-unless-significantly-worse"
    assert (decision["candidateRight"], decision["incomingRight"]) == (0, 0)


def test_a_young_cyclotron_accepts_an_iteration_that_is_worse_but_not_significantly():
    rows = votes(10)
    decision = accept_iteration(rows, said(rows, right=10), said(rows, right=8, wrong=2), total_votes=10)
    assert decision["accepted"]
    assert decision["incomingRight"] == 2


def test_a_young_cyclotron_refuses_an_iteration_that_is_significantly_worse():
    rows = votes(10)
    decision = accept_iteration(rows, said(rows, right=10), said(rows, right=2, wrong=8), total_votes=10)
    assert not decision["accepted"]
    assert decision["p"] < 0.05


def test_a_young_cyclotron_accepts_an_iteration_when_nothing_could_be_scored():
    decision = accept_iteration(votes(3), {}, {}, total_votes=3)
    assert decision["accepted"]
    assert decision["compared"] == 0


def test_a_mature_cyclotron_requires_a_measurable_improvement():
    rows = votes(10)
    decision = accept_iteration(rows, said(rows, right=10), said(rows, right=10), total_votes=STRICT_AFTER_VOTES)
    assert decision["phase"] == "require-improvement"
    assert not decision["accepted"]


def test_a_mature_cyclotron_refuses_a_gain_too_small_to_tell_from_chance():
    rows = votes(10)
    decision = accept_iteration(rows, said(rows, right=8, wrong=2), said(rows, right=10), total_votes=STRICT_AFTER_VOTES)
    assert decision["candidateRight"] == 2
    assert not decision["accepted"]


def test_a_mature_cyclotron_accepts_a_significant_improvement():
    rows = votes(10)
    decision = accept_iteration(rows, said(rows, right=2, wrong=8), said(rows, right=10), total_votes=STRICT_AFTER_VOTES)
    assert decision["accepted"]


def test_only_items_decided_both_ways_are_compared():
    rows = votes(4)
    incoming = said(rows, right=4)
    candidate = {key: label for key, label in incoming.items() if key != "item-0"}
    assert accept_iteration(rows, incoming, candidate, total_votes=4)["compared"] == 3


def test_one_sites_votes_never_mix_with_anothers():
    mixed = votes(1) + [Vote("other", "item-9", {"text": "x"}, "include")]
    with pytest.raises(ValueError, match="per site"):
        accept_iteration(mixed, {}, {}, total_votes=2)


def test_the_decision_records_the_rule_it_applied():
    rows = votes(2)
    decision = accept_iteration(rows, said(rows, right=2), said(rows, right=2), total_votes=2)
    assert decision["rule"] == {"test": "paired-sign-two-sided", "significance": 0.05, "strictAfterVotes": STRICT_AFTER_VOTES}
    assert decision["totalVotes"] == 2


def test_agreement_is_reported_apart_for_items_with_little_text_so_a_gain_on_one_group_cannot_hide_a_loss_on_the_other():
    from .iteration_acceptance import agreement_by_content

    short = [Vote("one", f"short-{n}", {"text": "a title"}, "include") for n in range(30)]
    long = [Vote("one", f"long-{n}", {"text": "a full story " * 40}, "exclude") for n in range(30)]
    incoming = {**{v.item_id: "exclude" for v in short}, **{v.item_id: "exclude" for v in long}}
    candidate = {**{v.item_id: "include" for v in short}, **{v.item_id: "include" for v in long}}
    report = agreement_by_content(short + long, incoming, candidate)
    assert report["nearEmpty"]["votes"] == 30 and report["nearEmpty"]["candidateRight"] == 30
    assert report["nearEmpty"]["significantlyWorse"] is False
    assert report["fuller"]["incomingRight"] == 30 and report["fuller"]["significantlyWorse"] is True
    assert report["fuller"]["incomingAgreed"] == 30


def test_an_accepted_iteration_is_refused_when_it_is_significantly_worse_on_a_group_with_enough_votes():
    from .iteration_acceptance import refuse_when_a_group_lost

    accepted = {"accepted": True}
    lost = {"nearEmpty": {"compared": 40, "significantlyWorse": True}, "fuller": {"compared": 40, "significantlyWorse": False}}
    assert refuse_when_a_group_lost(accepted, lost) == {"accepted": False, "groupsLost": ["nearEmpty"]}
    few = {"nearEmpty": {"compared": 29, "significantlyWorse": True}, "fuller": {"compared": 40, "significantlyWorse": False}}
    assert refuse_when_a_group_lost(accepted, few) == accepted
    assert refuse_when_a_group_lost({"accepted": False}, lost) == {"accepted": False}


def test_both_versions_are_reported_apart_for_each_kind_of_recorder():
    from .iteration_acceptance import agreement_by_recorder

    rows = [
        Vote("one", "a", {}, "include", recorded_by="person"),
        Vote("one", "b", {}, "include", recorded_by="agent"),
        Vote("one", "c", {}, "include"),
    ]
    report = agreement_by_recorder(rows, {"a": "include", "b": "exclude", "c": "exclude"}, dict.fromkeys("abc", "include"))
    assert report["person"] == {"votes": 1, "compared": 1, "incomingAgreed": 1, "candidateAgreed": 1}
    assert report["agent"] == {"votes": 1, "compared": 1, "incomingAgreed": 0, "candidateAgreed": 1}
    assert report["unknown"]["votes"] == 1 and report["automatic"]["votes"] == 0


def test_an_output_with_no_agent_votes_reports_none_for_agents():
    from .iteration_acceptance import agreement_by_recorder

    rows = [Vote("one", "a", {}, "include", recorded_by="person")]
    report = agreement_by_recorder(rows, {"a": "include"}, {"a": "include"})
    assert report["agent"] == {"votes": 0, "compared": 0, "incomingAgreed": 0, "candidateAgreed": 0}
