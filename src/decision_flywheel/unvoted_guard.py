"""Refuse a new version that answers differently from the live one on items nobody voted on.

The acceptance test compares versions on voted items only, and editors vote mostly where they disagreed with the live
decision. A version that moves toward one label scores well there and still reshapes everything unvoted. The guard
decides the same recent, unvoted items with both versions and measures how many answers change and how far each label's
share of the answers moves.
"""

from dataclasses import dataclass
from hashlib import sha256

from .models import Item

RECENT_ITEMS_CONSIDERED = 2000


@dataclass(frozen=True)
class UnvotedGuard:
    sample_size: int = 0
    maximum_label_share_shift: float | None = None
    maximum_flip_rate: float | None = None


def _number(environment, name, kind, default):
    text = environment.get(name, "").strip()
    return kind(text) if text else default


def unvoted_guard_from(environment):
    """``CYCLOTRON_RETRAIN_UNVOTED_SAMPLE`` (items per task, 0 for none), ``CYCLOTRON_RETRAIN_MAXIMUM_LABEL_SHARE_SHIFT``
    and ``CYCLOTRON_RETRAIN_MAXIMUM_FLIP_RATE`` (fractions from 0 to 1; unset measures without refusing)."""
    return UnvotedGuard(
        sample_size=max(0, _number(environment, "CYCLOTRON_RETRAIN_UNVOTED_SAMPLE", int, 0)),
        maximum_label_share_shift=_number(environment, "CYCLOTRON_RETRAIN_MAXIMUM_LABEL_SHARE_SHIFT", float, None),
        maximum_flip_rate=_number(environment, "CYCLOTRON_RETRAIN_MAXIMUM_FLIP_RATE", float, None),
    )


def choose_unvoted_items(list_items, voted_ids, size, seed, recent=RECENT_ITEMS_CONSIDERED):
    """``size`` of the newest items nobody voted on, chosen from each item's identity alone so a repeat picks the same ones."""
    unvoted = [row for row in list_items if row["id"] not in voted_ids][-recent:]
    ordered = sorted(unvoted, key=lambda row: sha256(f"{seed}:unvoted-sample:{row['id']}".encode()).hexdigest())
    return tuple(Item(row["id"], dict(row["values"])) for row in ordered[:size])


def compare_unvoted(before, after, guard):
    """How far ``after`` moved from ``before`` on the same items, and whether the guard allows it."""
    identifiers = sorted(before)
    total = len(identifiers)
    flipped = sum(1 for identifier in identifiers if before[identifier] != after[identifier])
    labels = sorted({*before.values(), *after.values()})
    share = {
        label: {
            "before": sum(1 for v in before.values() if v == label) / total,
            "after": sum(1 for v in after.values() if v == label) / total,
        }
        for label in labels
    }
    largest_shift = max((abs(row["after"] - row["before"]) for row in share.values()), default=0.0)
    flip_rate = flipped / total if total else 0.0
    reasons = []
    if guard.maximum_flip_rate is not None and flip_rate > guard.maximum_flip_rate:
        reasons.append(f"{flip_rate:.0%} of answers changed, over {guard.maximum_flip_rate:.0%}")
    if guard.maximum_label_share_shift is not None and largest_shift > guard.maximum_label_share_shift:
        reasons.append(f"a label's share moved {largest_shift:.0%}, over {guard.maximum_label_share_shift:.0%}")
    return {
        "sampled": total,
        "flipped": flipped,
        "flipRate": flip_rate,
        "labelShare": share,
        "largestShareShift": largest_shift,
        "accepted": not reasons,
        "reasons": reasons,
    }
