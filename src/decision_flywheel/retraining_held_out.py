"""Votes set aside so that no retrain ever learns from them, and every retrain is measured on them.

A set belongs to one run and is kept per output in the run's retraining state. It names each item, the text revision it
was frozen at and the label it had then, so later retrains are scored on the same thing. Freezing and extending are
operator actions that make no model call. Who recorded a vote never matters unless the operator asks for it to: by
default a vote recorded by an agent is as eligible as one recorded by a person.
"""

import json
import os
from datetime import datetime, timezone
from hashlib import sha256

from .classification_metrics import wilson_interval
from .flywheel import _normalized_text
from .iteration_acceptance import NEAR_EMPTY_TEXT_CHARACTERS
from .models import Item
from .vote_examples import Vote

HELD_OUT_SHARE = 0.2
RECORDER_KINDS = ("person", "agent", "automatic", "unknown")
FREEZE_ACTION = "freeze-held-out"
EXTEND_ACTION = "extend-held-out"


class HeldOutSetAlreadyFrozen(RuntimeError):
    pass


class NoHeldOutSet(RuntimeError):
    pass


def recorder_kind(recorded_by):
    return recorded_by if recorded_by in RECORDER_KINDS else "unknown"


def held_item_ids(state, output):
    return frozenset(state.get("heldOut", {}).get(output, {}).get("items", {}))


def _text_key(values, task):
    return _normalized_text(Item("held-out", dict(values)), task)


def outside_held_out(rows, held_votes, task, identity):
    """The rows that are neither a held-out item nor a copy of one's text under another identity."""
    if not held_votes:
        return tuple(rows)
    held_ids = {vote.item_id for vote in held_votes}
    held_texts = {_text_key(vote.values, task) for vote in held_votes}
    kept = []
    for row in rows:
        item_id, values = identity(row)
        if item_id not in held_ids and _text_key(values, task) not in held_texts:
            kept.append(row)
    return tuple(kept)


def vote_identity(vote):
    return vote.item_id, vote.values


def example_identity(example):
    return example.item.id, example.item.values


def _item_values(store, list_id, item_id, revision):
    stored = store.item_revision(list_id, item_id, revision)
    return stored.get("values", stored)


def _newest_revision(store, list_id, item_id, voted_revision):
    latest_content = getattr(store, "latest_item_content", None)
    latest = latest_content(list_id, item_id) if latest_content else None
    return latest["revision"] if latest is not None and latest["revision"] > voted_revision else voted_revision


def held_out_votes(store, list_id, state):
    """Each output's frozen votes, with the text and the label they were frozen with."""
    return {
        output: tuple(
            Vote(
                output,
                item_id,
                _item_values(store, list_id, item_id, row["textRevision"]),
                row["label"],
                recorded_by=row["recordedBy"],
            )
            for item_id, row in held_set["items"].items()
        )
        for output, held_set in state.get("heldOut", {}).items()
    }


def _eligible_votes(store, list_id, output_votes, input_field, recorder_kinds, minimum_text_characters, candidates):
    eligible = {}
    for item_id in candidates:
        row = output_votes[item_id]
        kind = recorder_kind(row.get("recordedBy"))
        if kind not in recorder_kinds:
            continue
        text_revision = _newest_revision(store, list_id, item_id, row["revision"])
        text = str(_item_values(store, list_id, item_id, text_revision).get(input_field, "")).strip()
        if len(text) < minimum_text_characters:
            continue
        eligible[item_id] = {
            "revision": row["revision"],
            "textRevision": text_revision,
            "label": row["label"],
            "recordedBy": kind,
        }
    return eligible


def _chosen_by_seeded_hash(rows, seed, output, label, count):
    with_label = [item_id for item_id, row in rows.items() if row["label"] == label]
    ordered = sorted(with_label, key=lambda item_id: sha256(f"{seed}:held-out:{output}:{item_id}".encode()).hexdigest())
    return ordered[: max(0, count)]


def _grown_set(held_set, eligible, output):
    """``held_set`` with enough of the newly eligible votes to keep each label at the set's share."""
    considered = {**held_set["considered"], **{item_id: row["label"] for item_id, row in eligible.items()}}
    items = dict(held_set["items"])
    for label in sorted(set(considered.values())):
        wanted = round(held_set["rule"]["share"] * sum(seen == label for seen in considered.values()))
        already = sum(row["label"] == label for row in items.values())
        for item_id in _chosen_by_seeded_hash(eligible, held_set["rule"]["seed"], output, label, wanted - already):
            items[item_id] = eligible[item_id]
    return {**held_set, "items": items, "considered": considered}


def _summary(sets):
    return {
        output: {
            "items": len(held_set["items"]),
            "labels": {
                label: sum(row["label"] == label for row in held_set["items"].values())
                for label in sorted({row["label"] for row in held_set["items"].values()})
            },
            "recorders": {kind: sum(row["recordedBy"] == kind for row in held_set["items"].values()) for kind in RECORDER_KINDS},
        }
        for output, held_set in sets.items()
    }


def freeze_held_out_sets(
    store,
    list_id,
    state,
    definition,
    *,
    share=HELD_OUT_SHARE,
    recorder_kinds=RECORDER_KINDS,
    minimum_text_characters=NEAR_EMPTY_TEXT_CHARACTERS,
    outputs=None,
):
    """Set aside a share of each label of each output's current votes. Refuses an output that already has a set."""
    if not 0 < share < 1:
        raise ValueError("the held-out share must be between 0 and 1")
    if not recorder_kinds or set(recorder_kinds) - set(RECORDER_KINDS):
        raise ValueError(f"recorder kinds are chosen from {list(RECORDER_KINDS)}")
    specs = {spec.id: spec for spec in definition.classifiers}
    value = state.read().value
    chosen = [output for output in sorted(value["votes"]) if outputs is None or output in outputs]
    frozen = [output for output in chosen if output in value.get("heldOut", {})]
    if frozen:
        raise HeldOutSetAlreadyFrozen(f"{frozen} already have a held-out set; extend it to add later votes")
    sets = {}
    for output in chosen:
        rows = value["votes"][output]
        eligible = _eligible_votes(
            store, list_id, rows, specs[output].task.input_field, recorder_kinds, minimum_text_characters, rows
        )
        empty_set = {
            "frozenAt": datetime.now(timezone.utc).isoformat(),
            "rule": {
                "share": share,
                "seed": definition.seed,
                "recorderKinds": sorted(recorder_kinds),
                "minimumTextCharacters": minimum_text_characters,
            },
            "items": {},
            "considered": {},
        }
        sets[output] = _grown_set(empty_set, eligible, output)

    def store_sets(current):
        if set(sets) & set(current.get("heldOut", {})):
            raise HeldOutSetAlreadyFrozen("another freeze finished first")
        current["heldOut"] = {**current.get("heldOut", {}), **sets}

    state.change(store_sets)
    return _summary(sets)


def extend_held_out_sets(store, list_id, state, definition, *, outputs=None):
    """Add to each set from votes that arrived after it was frozen and that no retrain has learned from or judged."""
    specs = {spec.id: spec for spec in definition.classifiers}
    value = state.read().value
    sets = {output: held_set for output, held_set in value.get("heldOut", {}).items() if outputs is None or output in outputs}
    if not sets:
        raise NoHeldOutSet("there is no held-out set to extend; freeze one first")
    grown = {}
    for output, held_set in sets.items():
        rows = value["votes"].get(output, {})
        rule = held_set["rule"]
        later = [
            item_id for item_id in rows if item_id not in held_set["considered"] and item_id not in value["seen"].get(output, {})
        ]
        eligible = _eligible_votes(
            store,
            list_id,
            rows,
            specs[output].task.input_field,
            rule["recorderKinds"],
            rule["minimumTextCharacters"],
            later,
        )
        grown[output] = _grown_set(held_set, eligible, output)
    state.change(lambda current: current["heldOut"].update(grown))
    return _summary(grown)


def _agreement(votes, labels):
    agreed = sum(labels[vote.item_id] == vote.label for vote in votes)
    return {
        "n": len(votes),
        "agreed": agreed,
        "rate": agreed / len(votes) if votes else None,
        "interval": wilson_interval(agreed, len(votes)),
    }


def held_out_score(votes, labels):
    """Plain agreement with the frozen labels, with a 95% Wilson interval, overall and by who recorded the vote."""
    return {
        **_agreement(votes, labels),
        "byRecorder": {
            kind: _agreement([vote for vote in votes if recorder_kind(vote.recorded_by) == kind], labels)
            for kind in RECORDER_KINDS
        },
    }


def held_out_action_from(environment):
    action = environment.get("CYCLOTRON_RETRAIN_ACTION", "").strip()
    return action if action in (FREEZE_ACTION, EXTEND_ACTION) else None


def main_held_out(host, target, environment=None):
    """``CYCLOTRON_RETRAIN_ACTION=freeze-held-out`` or ``extend-held-out``: change the set instead of learning."""
    from .retraining import RetrainingState, definition_of, refresh_votes

    environment = os.environ if environment is None else environment
    action = held_out_action_from(environment)
    store = host.console(target.account_id)
    config = store.run(target.run_id)["config"]
    state = RetrainingState(host, target.account_id, target.run_id)
    state.change(lambda value: refresh_votes(store, target.run_id, config["item_list_id"], value))
    definition, _ = definition_of(config)
    named = lambda name: [part.strip() for part in environment.get(name, "").split(",") if part.strip()]
    arguments = {"outputs": named("CYCLOTRON_RETRAIN_OUTPUTS") or None}
    if action == FREEZE_ACTION:
        share = environment.get("CYCLOTRON_RETRAIN_HELD_OUT_SHARE", "").strip()
        kinds = named("CYCLOTRON_RETRAIN_HELD_OUT_RECORDERS")
        arguments["share"] = float(share) if share else HELD_OUT_SHARE
        arguments["recorder_kinds"] = tuple(kinds) or RECORDER_KINDS
        minimum = environment.get("CYCLOTRON_RETRAIN_HELD_OUT_MINIMUM_TEXT_CHARACTERS", "").strip()
        arguments["minimum_text_characters"] = int(minimum) if minimum else NEAR_EMPTY_TEXT_CHARACTERS
        change = freeze_held_out_sets
    else:
        change = extend_held_out_sets
    summary = change(store, config["item_list_id"], state, definition, **arguments)
    print(json.dumps({"event": "retraining_held_out", "action": action, "run": target.run_id, "outputs": summary}), flush=True)
    return summary
