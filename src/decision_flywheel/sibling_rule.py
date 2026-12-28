"""How a new version is judged on the sites it was not taught, when all of them share one decision request.

A site that is not retrained still sees every other site's new rubric, elements and examples in the request it is asked.
The rule says how much worse than the live version it may become before the whole new version is refused. It is a
setting: ``significantly-worse`` (today's rule, a paired two-sided sign test), ``any-drop`` (refuse when the new
version is right less often than the live one on the votes where they differ), or ``floor:<points>`` (refuse when a
site with enough compared votes loses more than that many points of agreement; smaller sites keep today's rule).
"""

from dataclasses import dataclass

SIGNIFICANTLY_WORSE = "significantly-worse"
ANY_DROP = "any-drop"
FLOOR = "floor"
VOTES_A_SITE_NEEDS_FOR_A_FLOOR = 200


@dataclass(frozen=True)
class SiblingRule:
    kind: str = SIGNIFICANTLY_WORSE
    floor_points: float = 0.0

    def named(self):
        return f"{FLOOR}:{self.floor_points:g}" if self.kind == FLOOR else self.kind


def parse_sibling_rule(text):
    cleaned = (text or "").strip().lower()
    if not cleaned or cleaned == SIGNIFICANTLY_WORSE:
        return SiblingRule()
    if cleaned == ANY_DROP:
        return SiblingRule(ANY_DROP)
    if cleaned.startswith(FLOOR + ":"):
        points = float(cleaned.split(":", 1)[1])
        if points < 0:
            raise ValueError("a floor is a number of points that is not negative")
        return SiblingRule(FLOOR, points)
    raise ValueError("the sibling rule is significantly-worse, any-drop or floor:<points>")


def sibling_rule_from(environment):
    """``CYCLOTRON_RETRAIN_SIBLING_RULE``: today's rule unless a rule is named."""
    return parse_sibling_rule(environment.get("CYCLOTRON_RETRAIN_SIBLING_RULE", ""))


def points_lost(verdict):
    compared = verdict["compared"]
    return 100.0 * (verdict["incomingAgreed"] - verdict["candidateAgreed"]) / compared if compared else 0.0


def judge_site(verdict, rule):
    """``verdict`` from ``accept_iteration`` for one site, judged by ``rule``."""
    if rule.kind == ANY_DROP:
        accepted = not verdict["incomingRight"] > verdict["candidateRight"]
    elif rule.kind == FLOOR and verdict["compared"] >= VOTES_A_SITE_NEEDS_FOR_A_FLOOR:
        accepted = points_lost(verdict) <= rule.floor_points
    else:
        accepted = verdict["accepted"]
    return {**verdict, "accepted": accepted, "siblingRule": rule.named(), "pointsLost": round(points_lost(verdict), 2)}
