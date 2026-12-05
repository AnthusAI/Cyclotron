"""When an engine root's owner is provably dead, and the audited record of taking it over.

A worker invocation cannot outlive its function's timeout. An owner that acquired a root longer ago than that
timeout (plus a margin for the clocks of two hosts) belongs to an invocation the platform has already ended, so
the root is taken over instead of waited on. The takeover is one fenced commit: the fence moves, so anything
the dead invocation might still have in flight is refused, and the root's metadata records whose ownership
ended, how old it was and why. Its journal history keeps every such record.

The owners proven dead travel with the root, so the output runtimes they were left holding are taken over by
the next owner too (``S3RuntimeStores.acquire(dead_owners=...)``). Nothing here is used without a lifetime:
a store opened without one keeps the old rule, never taking over.
"""

import json

OWNERSHIP = "ownership"  # root metadata key: who owns the root, since when, and the owners proven dead
# Two Lambda hosts' clocks may disagree a little; an owner is dead only past its lifetime plus this much.
CLOCK_MARGIN_SECONDS = 60
TAKEOVER_REASON = "the owner acquired this root longer ago than a worker invocation can live"


def ownership(meta):
    """The ownership record in a root's metadata, or None when the root has none (written before this record)."""
    raw = meta.get(OWNERSHIP)
    if raw is None:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict) or not isinstance(value.get("deadOwners"), list):
        raise ValueError("invalid root ownership record")
    return value


def takeover(value, *, lifetime, now):
    """The audit record for taking over ``value``'s owner, or None while that owner may still be alive.

    ``value`` is a root control state. Only an owner the ownership record names, with a recorded acquisition
    time, can be proven dead; a root without that record waits for an operator (command_recovery release-engine).
    """
    held = value["owner"]
    record = ownership(value["data"]["meta"])
    if lifetime is None or held is None or record is None or record.get("owner") != held:
        return None
    acquired = record.get("acquiredAt")
    if isinstance(acquired, bool) or not isinstance(acquired, (int, float)):
        return None
    age = now - acquired
    if age <= lifetime + CLOCK_MARGIN_SECONDS:
        return None
    return {
        "priorOwner": held,
        "priorFence": value["fence"],
        "ageSeconds": round(age),
        "lifetimeSeconds": lifetime,
        "reason": TAKEOVER_REASON,
    }


def dead_owners(meta):
    record = ownership(meta)
    return tuple(record["deadOwners"]) if record is not None else ()


def acquired(meta, owner, *, now, taken=None):
    """Write the ownership record of ``owner`` acquiring the root now, carrying the owners proven dead."""
    dead = list(dead_owners(meta))
    if taken is not None and taken["priorOwner"] not in dead:
        dead.append(taken["priorOwner"])
    meta[OWNERSHIP] = json.dumps(
        {"owner": owner, "acquiredAt": now, "deadOwners": dead, "takeover": taken},
        sort_keys=True,
        separators=(",", ":"),
    )
    return tuple(dead)


def released_by_operator(meta, *, prior_owner, prior_fence, age_seconds, lifetime, operator, reason, at):
    """The ownership record an operator's release leaves: no owner, the released one among the dead."""
    dead = list(dead_owners(meta))
    if prior_owner not in dead:
        dead.append(prior_owner)
    audit = {
        "priorOwner": prior_owner,
        "priorFence": prior_fence,
        "ageSeconds": age_seconds,
        "lifetimeSeconds": lifetime,
        "reason": reason,
        "operator": operator,
        "at": at,
    }
    meta[OWNERSHIP] = json.dumps(
        {"owner": None, "acquiredAt": None, "deadOwners": dead, "takeover": audit},
        sort_keys=True,
        separators=(",", ":"),
    )
    return audit


def audit_line(kind, audit):
    """One log line for a takeover: ids, fences and ages only."""
    return json.dumps({"event": kind, **{k: audit[k] for k in ("priorOwner", "priorFence", "ageSeconds")}}, separators=(",", ":"))


def release_dead_root(journal, *, owner, fence, idle_seconds, lifetime, operator, reason, at, apply):
    """An operator's release of a root whose owner left no ownership record (roots acquired before it existed).

    ``idle_seconds`` is how long ago the root's head was last written (its S3 LastModified). The owner acquired
    the root at or before that write, so past the lifetime plus the clock margin it is dead. Refuses unless the
    recorded owner and fence are the ones the operator named. Returns the audit record; writes only when
    ``apply``, as one fenced commit that moves the fence and records the release.
    """
    from copy import deepcopy

    from .s3_embedded_storage import SCHEMA

    record = journal.read()
    value = record.value
    if not isinstance(value, dict) or value.get("schema") != SCHEMA:
        raise ValueError("not a current engine root")
    if value["owner"] is None:
        raise ValueError("the root has no owner")
    if (value["owner"], value["fence"]) != (owner, fence):
        raise ValueError("the root's owner or fence is not the one named")
    if lifetime is None or idle_seconds <= lifetime + CLOCK_MARGIN_SECONDS:
        raise ValueError("the owner may still be alive: the root was written too recently")
    changed = deepcopy(value)
    changed["owner"] = None
    changed["fence"] += 1
    audit = released_by_operator(
        changed["data"]["meta"],
        prior_owner=owner,
        prior_fence=fence,
        age_seconds=round(idle_seconds),
        lifetime=lifetime,
        operator=operator,
        reason=reason,
        at=at,
    )
    if apply:
        journal.commit(record, changed)
    return audit
