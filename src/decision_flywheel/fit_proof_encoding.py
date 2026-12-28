"""A fitted classifier's per-item fit proof, stored compactly in an iteration record and expanded exactly on adoption.

Each out-of-fold row names every item its prediction was fitted on, with their labels and the same items again for its
normalizers, so the proof grows with the square of the training set. Each row's fitting items are the training items
minus its own fold, in training order, so one list of the items it left out says the same. The encoding is used only
when every row follows that rule and expands to exactly what was stored; any other proof is stored as it is.
"""

from copy import deepcopy

LEFT_OUT = "fit_proof_left_out"
EXPANDED_FIELDS = ("fit_ids", "fit_labels", "normalization_fit_ids")


def _left_out_per_row(oof):
    item_ids, labels = oof["item_ids"], oof["labels"]
    label_of = dict(zip(item_ids, labels))
    left_out = []
    for fit_ids, fit_labels, normalization_ids in zip(oof["fit_ids"], oof["fit_labels"], oof["normalization_fit_ids"]):
        fitted = set(fit_ids)
        if len(fitted) != len(fit_ids) or not fitted <= label_of.keys():
            return None
        remaining = [item for item in item_ids if item in fitted]
        if list(fit_ids) != remaining or list(normalization_ids) != remaining:
            return None
        if list(fit_labels) != [label_of[item] for item in remaining]:
            return None
        left_out.append([index for index, item in enumerate(item_ids) if item not in fitted])
    return left_out


def compact_classifier(classifier):
    head = classifier.get("head")
    if not head or LEFT_OUT in head["out_of_fold"] or not all(name in head["out_of_fold"] for name in EXPANDED_FIELDS):
        return classifier
    left_out = _left_out_per_row(head["out_of_fold"])
    if left_out is None:
        return classifier
    compact = deepcopy(classifier)
    oof = compact["head"]["out_of_fold"]
    for name in EXPANDED_FIELDS:
        del oof[name]
    oof[LEFT_OUT] = left_out
    return compact


def expand_classifier(classifier):
    head = classifier.get("head")
    if not head or LEFT_OUT not in head["out_of_fold"]:
        return classifier
    expanded = deepcopy(classifier)
    oof = expanded["head"]["out_of_fold"]
    item_ids, labels = oof["item_ids"], oof["labels"]
    rows = [set(row) for row in oof.pop(LEFT_OUT)]
    oof["fit_ids"] = [[item for index, item in enumerate(item_ids) if index not in row] for row in rows]
    oof["fit_labels"] = [[labels[index] for index in range(len(item_ids)) if index not in row] for row in rows]
    oof["normalization_fit_ids"] = [list(row) for row in oof["fit_ids"]]
    return expanded
