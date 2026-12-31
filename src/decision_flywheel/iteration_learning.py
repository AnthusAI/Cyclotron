"""Learn one iteration of a shared cyclotron away from its live store, using every technique, for the sites that are due.

Each due site gets an improved rubric and decision elements from the optimizer, its votes as examples, a fitted
classifier and calibration. The votes split by item identity: the optimizer and the first fit never see the evaluation
votes, which decide acceptance. An accepted site is then fitted on all its votes. Any site with a fitted classifier is
refitted, because a sibling's new elements change what it sees. Sibling votes judge only that sibling.
"""

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from .bounded_answers import answers_for
from .candidate_fitting import fit_candidate
from .element_selection import select_elements
from .embedded_cyclotron import Cyclotron
from .flywheel import FittedClassifier, _normalized_text, _restore, development_assignment
from .iteration_acceptance import (
    accept_iteration,
    agreement_by_content,
    agreement_by_recorder,
    majority_baseline,
    refuse_when_a_group_lost,
)
from .iteration_transfer import iteration_record
from .models import Item
from .priming_context import decode_priming
from .retraining_held_out import example_identity, held_out_score, outside_held_out, vote_identity
from .sibling_rule import SiblingRule, judge_site
from .staged_optimization import optimize_stage
from .unvoted_guard import UnvotedGuard, compare_unvoted
from .vote_examples import labeled_examples, split_votes


@dataclass(frozen=True)
class IterationPlan:
    identity: str
    definition: object
    rubrics: dict
    priming: dict  # Accepted examples per output, encoded: the store's priming plus earlier iterations' votes.
    votes: dict  # Each output's current votes.
    due: tuple  # The outputs whose votes are worth learning from now.
    parent: str | None = None  # The id of the iteration the live store decides with, or None before the first.
    live: dict = field(default_factory=dict)  # Each output's live version as stored, so learning starts exactly there.
    root_causes: dict = field(default_factory=dict)  # Each due output's topics of why decisions and votes differ.
    rubric_elements: dict = field(default_factory=dict)  # Each output's elements proposed from its written rubric.
    maximum_votes_per_output: int | None = None  # A ceiling on the votes one site's iteration uses; None uses them all.
    unvoted: tuple = ()  # Recent items nobody voted on, decided by the live and the new versions to see what moves.
    unvoted_guard: object = None  # The limits on how far those answers may move; None measures without refusing.
    sibling_rule: object = None  # How much worse a site that was not taught may become; None is today's rule.
    optimizer_trials: bool = True  # False proposes from the rubric and the causes of error and scores no trial on development.
    together: bool = False  # True teaches every due site in one pass under one shared request, and adopts all of them or none.
    final_refit: bool = (
        True  # False adopts exactly the version that was scored, fitted on the examples without the evaluation votes.
    )
    held_out: dict = field(default_factory=dict)  # Each output's frozen votes: never learned from, only scored.


def _bind(engine, pools):
    engine.shared.bind_context({cid: wheel.active.config for cid, wheel in engine.wheels.items()}, pools)


async def _labels(wheel, version, rows, pool, now, *, phase="score"):
    """What ``version`` says about each voted row: its fitted classifier when it has one, else the decision answer."""
    batches = await answers_for(wheel, version.config, [row.item for row in rows], pool, now, phase=phase)
    return {
        row.item.id: (
            version.head.predict(wheel._features(version.config, batch)) if version.head else batch.answers["decision"].label
        )
        for row, batch in zip(rows, batches)
    }


def _one_per_text(votes, task):
    kept, texts = [], set()
    for vote in votes:
        text = _normalized_text(Item(vote.item_id, dict(vote.values)), task)
        if text not in texts:
            texts.add(text)
            kept.append(vote)
    return tuple(kept)


def usable_votes(votes, task, seed, maximum=None):
    """The votes a site's iteration uses: one per text, and at most ``maximum`` of them, chosen from each item's identity alone."""
    unique = _one_per_text(votes, task)
    if maximum is None or len(unique) <= maximum:
        return unique
    ordered = sorted(unique, key=lambda vote: sha256(f"{seed}:vote-limit:{vote.item_id}".encode()).hexdigest())
    return tuple(ordered[:maximum])


def training_votes(votes, task, seed, maximum=None):
    """The votes a site may learn from: those it uses, without the evaluation votes that its new version is judged on."""
    examples, _ = split_votes(usable_votes(votes, task, seed, maximum), seed)
    return examples


async def _score_held_out(wheel, version, held, pool, now, report_row, side):
    labels = await _labels(wheel, version, labeled_examples(held), pool, now, phase=f"held-out-{side}")
    report_row[side] = held_out_score(held, labels)


def _held_out_row(report, output):
    held = report.get(output, {}).get("heldOut")
    return {"heldOut": held} if held else {}


def _examples(primed, rows):
    """The accepted examples plus these votes, where a vote replaces an earlier example of the same item."""
    voted = {row.item.id for row in rows}
    return (*(row for row in primed if row.item.id not in voted), *rows)


async def _fit(wheel, config, pool):
    candidate, _ = await fit_candidate(
        wheel, config, pool, (), protected=(), propensities={row.item.id: 1.0 for row in pool}, validation_status="provisional"
    )
    return candidate


async def _learn_site(
    engine,
    pools,
    output,
    incoming,
    votes,
    seed,
    now,
    report,
    root_causes=None,
    maximum_votes=None,
    candidates=None,
    rubric_elements=(),
    optimizer_trials=True,
    start=None,
    held_out_votes=(),
):
    """One due site's whole iteration. Returns its votes if accepted, or None with the version left as it was.

    ``incoming`` is the live version, with its fitted classifier when it has one: that is what the new one must face.
    """
    wheel = engine.wheels[output]
    primed = pools[output]
    start = start or SimpleNamespace(config=incoming.config, pool=primed)
    # Earlier iterations stored these votes as examples. They come back out, or evaluation votes would be seen in
    # training; and one text voted twice under two identities counts once, since records must be disjoint by text.
    task = wheel.initial.task
    votes = usable_votes(votes, task, seed, maximum_votes)
    voted_texts = {_normalized_text(Item(vote.item_id, dict(vote.values)), task) for vote in votes}
    voted_ids = {vote.item_id for vote in votes}
    base = tuple(row for row in primed if row.item.id not in voted_ids and _normalized_text(row.item, task) not in voted_texts)
    examples, evaluation = split_votes(votes, seed)
    rows = labeled_examples(examples)
    scored = labeled_examples(evaluation)
    dev_seed = seed + ":optimizer-development"
    development = tuple(row for row in rows if development_assignment(dev_seed, row.item.id))
    held = {row.item.id for row in development}
    training = _examples(base, tuple(row for row in rows if row.item.id not in held))
    _bind(engine, pools)
    before = await _labels(wheel, incoming, scored, start.pool, now)
    allowed = {row.item.id for row in training}
    narrowed = replace(start.config, example_ids=tuple(key for key in start.config.example_ids if key in allowed))
    wheel._activate(FittedClassifier(narrowed, training_evidence=incoming.training_evidence))
    pools[output] = training
    _bind(engine, pools)
    wheel.root_cause_topics = root_causes
    wheel.set_optimizer_context(
        [row.context["human_feedback"] for row in (*training, *development) if row.context.get("human_feedback")],
        evaluation_context_exposed=False,
    )
    scoring = tuple(Item(row.item.id, dict(row.item.values)) for row in scored)
    stage = dict(protected=scoring, propensities={row.item.id: 1.0 for row in training}, min_development_per_class=1)
    rubric, elements = {}, {}
    if optimizer_trials:
        rubric = await optimize_stage(wheel, "rubric", training, development, **stage)
        _bind(engine, pools)
        elements = await optimize_stage(wheel, "questions", training, development, train_after_questions=False, **stage)
    proposal = {
        "rubric": (rubric.get("proposal") or {}).get("rubric", start.config.rubric),
        "tasks": (elements.get("proposal") or {}).get("tasks", [t.__dict__ for t in start.config.tasks]),
    }
    named_already = {task["name"] for task in proposal["tasks"]}
    proposal["tasks"] = [*proposal["tasks"], *(e.as_task() for e in rubric_elements if e.name not in named_already)]
    fit_pool = _examples(base, rows)
    config = start.config.apply({**proposal, "example_ids": [row.item.id for row in fit_pool]}, fit_pool)
    pools[output] = fit_pool
    engine.shared.bind_context({**{c: w.active.config for c, w in engine.wheels.items()}, output: config}, pools)
    element_selection = await select_elements(wheel, config, fit_pool, now)
    if element_selection.dropped_names:
        proposal["tasks"] = [task for task in proposal["tasks"] if task["name"] in element_selection.kept_names]
        config = start.config.apply({**proposal, "example_ids": [row.item.id for row in fit_pool]}, fit_pool)
        engine.shared.bind_context({**{c: w.active.config for c, w in engine.wheels.items()}, output: config}, pools)
    candidate = await _fit(wheel, config, fit_pool)
    after = await _labels(wheel, candidate, scored, fit_pool, now)
    agreement_by_content_groups = agreement_by_content(evaluation, before, after, task.input_field)
    acceptance = refuse_when_a_group_lost(
        accept_iteration(evaluation, before, after, total_votes=len(votes)), agreement_by_content_groups
    )
    report[output] = {
        **_held_out_row(report, output),
        "acceptance": acceptance,
        "rubric": proposal["rubric"],
        "elements": proposal["tasks"],
        "elementVerdicts": element_selection.verdicts,
        "elementsAdded": [
            task["name"] for task in proposal["tasks"] if task["name"] not in {t.name for t in incoming.config.tasks}
        ],
        "elementsRemoved": [
            task.name for task in incoming.config.tasks if task.name not in {t["name"] for t in proposal["tasks"]}
        ],
        "agreementByContent": agreement_by_content_groups,
        "agreementByRecorder": agreement_by_recorder(evaluation, before, after),
        "baseline": majority_baseline(evaluation, before, after),
        "optimizerTrials": optimizer_trials,
        "rubricElements": [
            {"name": e.name, "leans": e.leans, "kept": element_selection.verdicts.get(e.name, {}).get("kept", False)}
            for e in rubric_elements
        ],
        "rationale": {
            "rubric": (rubric.get("proposal") or {}).get("rationale"),
            "elements": (elements.get("proposal") or {}).get("rationale"),
        },
        "votes": len(votes),
        "examples": len(fit_pool),
    }
    if candidates is not None:
        candidates[output] = {"config": config, "pool": fit_pool, "evaluation": evaluation, "before": before, "votes": len(votes)}
    if not acceptance["accepted"]:
        if held_out_votes:
            await _score_held_out(wheel, candidate, held_out_votes, fit_pool, now, report[output]["heldOut"], "candidate")
        pools[output] = primed
        wheel._activate(FittedClassifier(start.config, training_evidence=incoming.training_evidence))
        return None
    everything = _examples(base, labeled_examples(votes))
    pools[output] = everything
    config = start.config.apply({**proposal, "example_ids": [row.item.id for row in everything]}, everything)
    engine.shared.bind_context({**{c: w.active.config for c, w in engine.wheels.items()}, output: config}, pools)
    final = await _fit(wheel, config, everything)
    report[output]["version"] = final.fingerprint
    report[output]["fittedClassifier"] = final.head is not None
    wheel._activate(final)
    if held_out_votes:
        _bind(engine, pools)
        await _score_held_out(wheel, final, held_out_votes, everything, now, report[output]["heldOut"], "candidate")
    return labeled_examples(votes)


async def _learn_sites_together(engine, pools, plan, learnable, incoming, starts, now, report):
    """Every due site's candidate is bound into the shared request at once, fitted once, and scored once.

    Without optimizer trials a site's proposal does not depend on how another site fares, so there is nothing to
    learn in turn: the candidates are judged in the very request they would be adopted in, and no earlier verdict
    needs a second look. All due sites are adopted or none is, because each was judged beside the others.
    Returns the adopted sites' votes, or ``(None, reason)``.
    """
    seed = plan.definition.seed
    taught = {}
    for output in plan.due:
        votes = learnable.get(output)
        if not votes:
            continue
        wheel, primed = engine.wheels[output], pools[output]
        task = wheel.initial.task
        votes = usable_votes(votes, task, seed, plan.maximum_votes_per_output)
        voted_texts = {_normalized_text(Item(vote.item_id, dict(vote.values)), task) for vote in votes}
        voted_ids = {vote.item_id for vote in votes}
        base = tuple(
            row for row in primed if row.item.id not in voted_ids and _normalized_text(row.item, task) not in voted_texts
        )
        examples, evaluation = split_votes(votes, seed)
        rows = labeled_examples(examples)
        held = {row.item.id for row in rows if development_assignment(seed + ":optimizer-development", row.item.id)}
        training = _examples(base, tuple(row for row in rows if row.item.id not in held))
        allowed = {row.item.id for row in training}
        narrowed = replace(
            starts[output].config, example_ids=tuple(key for key in starts[output].config.example_ids if key in allowed)
        )
        taught[output] = SimpleNamespace(
            votes=votes,
            base=base,
            rows=rows,
            evaluation=evaluation,
            scored=labeled_examples(evaluation),
            training=training,
            narrowed=narrowed,
            primed=primed,
        )
    if not taught:
        return {}, None
    for output, site in taught.items():
        engine.wheels[output]._activate(FittedClassifier(site.narrowed, training_evidence=incoming[output].training_evidence))
        pools[output] = site.training
    _bind(engine, pools)
    for output, site in taught.items():
        before_pool = starts[output].pool if plan.held_out.get(output) else site.training
        site.before = await _labels(engine.wheels[output], incoming[output], site.scored, before_pool, now)
    for output, site in taught.items():
        causes = plan.root_causes.get(output)
        engine.wheels[output].root_cause_topics = causes
        elements = [e.as_task() for e in plan.rubric_elements.get(output, ())]
        named_already = {task.name for task in incoming[output].config.tasks}
        proposal = {
            "rubric": starts[output].config.rubric,
            "tasks": [t.__dict__ for t in starts[output].config.tasks]
            + [task for task in elements if task["name"] not in named_already],
        }
        site.proposal = proposal
        site.fit_pool = _examples(site.base, site.rows)
        site.config = starts[output].config.apply(
            {**proposal, "example_ids": [row.item.id for row in site.fit_pool]}, site.fit_pool
        )
        pools[output] = site.fit_pool

    def bind_candidates():
        configs = {cid: wheel.active.config for cid, wheel in engine.wheels.items()}
        engine.shared.bind_context({**configs, **{output: site.config for output, site in taught.items()}}, pools)

    bind_candidates()
    for output, site in taught.items():
        site.selection = await select_elements(engine.wheels[output], site.config, site.fit_pool, now)
        if site.selection.dropped_names:
            site.proposal["tasks"] = [t for t in site.proposal["tasks"] if t["name"] in site.selection.kept_names]
            site.config = starts[output].config.apply(
                {**site.proposal, "example_ids": [row.item.id for row in site.fit_pool]}, site.fit_pool
            )
            bind_candidates()
    refused = {}
    for output, site in taught.items():
        site.candidate = await _fit(engine.wheels[output], site.config, site.fit_pool)
    for output, site in taught.items():
        task = engine.wheels[output].initial.task
        after = await _labels(engine.wheels[output], site.candidate, site.scored, site.fit_pool, now)
        groups = agreement_by_content(site.evaluation, site.before, after, task.input_field)
        acceptance = refuse_when_a_group_lost(
            accept_iteration(site.evaluation, site.before, after, total_votes=len(site.votes)), groups
        )
        report[output] = {
            **_held_out_row(report, output),
            "acceptance": acceptance,
            "rubric": site.proposal["rubric"],
            "elements": site.proposal["tasks"],
            "elementVerdicts": site.selection.verdicts,
            "elementsAdded": [
                t["name"] for t in site.proposal["tasks"] if t["name"] not in {x.name for x in incoming[output].config.tasks}
            ],
            "elementsRemoved": [
                x.name for x in incoming[output].config.tasks if x.name not in {t["name"] for t in site.proposal["tasks"]}
            ],
            "agreementByContent": groups,
            "agreementByRecorder": agreement_by_recorder(site.evaluation, site.before, after),
            "baseline": majority_baseline(site.evaluation, site.before, after),
            "optimizerTrials": False,
            "taughtTogether": sorted(taught),
            "rubricElements": [
                {"name": e.name, "leans": e.leans, "kept": site.selection.verdicts.get(e.name, {}).get("kept", False)}
                for e in plan.rubric_elements.get(output, ())
            ],
            "votes": len(site.votes),
            "examples": len(site.fit_pool),
        }
        if not acceptance["accepted"]:
            refused[output] = acceptance
    if refused:
        for output, site in taught.items():
            if plan.held_out.get(output):
                await _score_held_out(
                    engine.wheels[output],
                    site.candidate,
                    plan.held_out[output],
                    site.fit_pool,
                    now,
                    report[output]["heldOut"],
                    "candidate",
                )
        for output, site in taught.items():
            pools[output] = site.primed
            engine.wheels[output]._activate(
                FittedClassifier(starts[output].config, training_evidence=incoming[output].training_evidence)
            )
        return None, f"not accepted for {sorted(refused)}"
    adopted = {}
    if plan.final_refit:
        for output, site in taught.items():
            site.everything = _examples(site.base, labeled_examples(site.votes))
            pools[output] = site.everything
            site.config = starts[output].config.apply(
                {**site.proposal, "example_ids": [row.item.id for row in site.everything]}, site.everything
            )
        bind_candidates()
    for output, site in taught.items():
        wheel = engine.wheels[output]
        if plan.final_refit:
            site.candidate = await _fit(wheel, site.config, site.everything)
            adopted[output] = labeled_examples(site.votes)
        else:
            adopted[output] = site.rows
        report[output]["version"] = site.candidate.fingerprint
        report[output]["fittedClassifier"] = site.candidate.head is not None
        report[output]["finalRefit"] = plan.final_refit
        wheel._activate(site.candidate)
    _bind(engine, pools)
    for output, site in taught.items():
        if plan.held_out.get(output):
            final_pool = site.everything if plan.final_refit else site.fit_pool
            await _score_held_out(
                engine.wheels[output],
                site.candidate,
                plan.held_out[output],
                final_pool,
                now,
                report[output]["heldOut"],
                "candidate",
            )
    return adopted, None


async def _recheck_earlier_outputs(engine, pools, adopted, candidates, now, report, sibling_rule):
    """Outputs adopted before the last one were judged without it. Judge each again, with the later versions in the request.

    Outputs share one decision request, so a later output's new rubric, questions and examples change what an earlier one
    is asked. The earlier output's candidate is fitted again in that request and must still not be significantly worse than
    the version it replaces on its own evaluation votes.
    """
    worse = {}
    for output in list(adopted)[:-1]:
        info, wheel = candidates[output], engine.wheels[output]
        final_pool = pools[output]
        pools[output] = info["pool"]
        engine.shared.bind_context({**{c: w.active.config for c, w in engine.wheels.items()}, output: info["config"]}, pools)
        try:
            again = await _fit(wheel, info["config"], info["pool"])
            after = await _labels(wheel, again, labeled_examples(info["evaluation"]), info["pool"], now)
        finally:
            pools[output] = final_pool
            _bind(engine, pools)
        verdict = judge_site(accept_iteration(info["evaluation"], info["before"], after, total_votes=0), sibling_rule)
        report[output]["jointCheck"] = verdict
        if not verdict["accepted"]:
            worse[output] = verdict
    return worse


async def _refit_stale(engine, pools, fitted):
    """Refit every classifier whose context moved: a site's new elements change what its siblings are shown."""
    _bind(engine, pools)
    for cid in sorted(fitted):
        wheel = engine.wheels[cid]
        head = wheel.active.head
        if head is None or head.provenance.source_model_provenance != wheel.model_context(wheel.active.config, pools[cid]):
            wheel._activate(await _fit(wheel, wheel.active.config, pools[cid]))


def _set_held_out_aside(engine, pools, plan, incoming):
    """Take every output's held-out items out of its examples. Returns what each output had, for scoring the live version."""
    starts = {}
    for cid, wheel in engine.wheels.items():
        pool, config = pools[cid], incoming[cid].config
        pools[cid] = outside_held_out(pool, plan.held_out.get(cid), wheel.initial.task, example_identity)
        kept = {row.item.id for row in pools[cid]}
        if any(key not in kept for key in config.example_ids):
            config = replace(config, example_ids=tuple(key for key in config.example_ids if key in kept))
            wheel._activate(FittedClassifier(config, training_evidence=incoming[cid].training_evidence))
        starts[cid] = SimpleNamespace(config=config, pool=pool)
    return starts


async def learn_iteration(plan: IterationPlan, model, optimizer, directory, maximum_requests=None, earlier_requests=()) -> dict:
    """The adoptable record and what was learned. ``record`` is None when no site's new version was accepted."""
    primed = decode_priming(plan.priming)
    engine = Cyclotron.open(
        Path(directory) / "store",
        plan.definition,
        model,
        optimizer,
        seed_rubrics=plan.rubrics,
        priming_examples=primed,
        max_requests=maximum_requests,
    )
    report, adopted, siblings = {}, {}, {}
    sibling_rule = plan.sibling_rule or SiblingRule()
    now = datetime.now(timezone.utc)
    try:
        if earlier_requests:
            from .retraining_progress import restore_requests

            restore_requests(engine, earlier_requests)
        pools = {cid: tuple(primed.get(cid, ())) for cid in engine.wheels}
        incoming = {}
        async with engine.execution():
            for cid, wheel in engine.wheels.items():
                incoming[cid] = _restore(plan.live[cid]) if cid in plan.live else wheel.active
                wheel._activate(FittedClassifier(incoming[cid].config, training_evidence=incoming[cid].training_evidence))
            base = {cid: wheel.active.fingerprint for cid, wheel in engine.wheels.items()}
            fitted = {cid for cid, version in incoming.items() if version.head}
            _bind(engine, pools)
            for output in plan.due:
                held = plan.held_out.get(output)
                if held:
                    learned_already = set(incoming[output].config.example_ids) & {vote.item_id for vote in held}
                    report[output] = {"heldOut": {"learnedBeforeFreezing": len(learned_already), "candidate": None}}
                    await _score_held_out(
                        engine.wheels[output], incoming[output], held, pools[output], now, report[output]["heldOut"], "incoming"
                    )
            starts = _set_held_out_aside(engine, pools, plan, incoming)
            learnable = {
                output: outside_held_out(votes, plan.held_out.get(output), engine.wheels[output].initial.task, vote_identity)
                for output, votes in plan.votes.items()
            }
            _bind(engine, pools)
            before, sibling_votes, candidates = {}, {}, {}
            for output, votes in learnable.items():
                if output not in plan.due and votes:
                    votes = usable_votes(
                        votes, engine.wheels[output].initial.task, plan.definition.seed, plan.maximum_votes_per_output
                    )
                    sibling_votes[output] = votes
                    before[output] = await _labels(
                        engine.wheels[output], incoming[output], labeled_examples(votes), starts[output].pool, now
                    )
            unvoted_rows = [SimpleNamespace(item=item) for item in plan.unvoted]
            unvoted_before = {
                output: await _labels(wheel, incoming[output], unvoted_rows, starts[output].pool, now, phase="unvoted-before")
                for output, wheel in engine.wheels.items()
                if unvoted_rows
            }
            if plan.together:
                adopted, reason = await _learn_sites_together(engine, pools, plan, learnable, incoming, starts, now, report)
                if adopted is None:
                    return {"record": None, "report": report, "reason": reason}
            else:
                for output in plan.due:
                    rows = await _learn_site(
                        engine,
                        pools,
                        output,
                        incoming[output],
                        learnable[output],
                        plan.definition.seed,
                        now,
                        report,
                        plan.root_causes.get(output),
                        plan.maximum_votes_per_output,
                        candidates,
                        plan.rubric_elements.get(output, ()),
                        plan.optimizer_trials,
                        starts[output],
                        plan.held_out.get(output, ()),
                    )
                    if rows is not None:
                        adopted[output] = rows
                if not adopted:
                    return {"record": None, "report": report}
                worse_together = await _recheck_earlier_outputs(engine, pools, adopted, candidates, now, report, sibling_rule)
                if worse_together:
                    return {
                        "record": None,
                        "report": report,
                        "reason": f"significantly worse once the other new versions are live for {sorted(worse_together)}",
                    }
            if not adopted:
                return {"record": None, "report": report}
            await _refit_stale(engine, pools, fitted | set(adopted))
            _bind(engine, pools)
            for output, labels in before.items():
                wheel = engine.wheels[output]
                votes = sibling_votes[output]
                after = await _labels(wheel, wheel.active, labeled_examples(votes), pools[output], now)
                siblings[output] = judge_site(accept_iteration(votes, labels, after, total_votes=0), sibling_rule)
            harmed = sorted(output for output, row in siblings.items() if not row["accepted"])
            if harmed:
                return {"record": None, "report": report, "siblings": siblings, "reason": f"significantly worse for {harmed}"}
            unvoted = {}
            for output, labels_before in unvoted_before.items():
                wheel = engine.wheels[output]
                if wheel.active.fingerprint != base[output]:
                    labels_after = await _labels(wheel, wheel.active, unvoted_rows, pools[output], now, phase="unvoted-after")
                    unvoted[output] = compare_unvoted(labels_before, labels_after, plan.unvoted_guard or UnvotedGuard())
            moved = sorted(output for output, row in unvoted.items() if not row["accepted"])
            if moved:
                return {
                    "record": None,
                    "report": report,
                    "siblings": siblings,
                    "unvoted": unvoted,
                    "reason": f"answers on items nobody voted on moved too much for {moved}",
                }
            record = iteration_record(
                engine,
                identity=plan.identity,
                parent=plan.parent,
                base=base,
                examples={output: pools[output] for output in adopted},
                voted=[row.item.id for rows in adopted.values() for row in rows],
                acceptance={output: report[output]["acceptance"] for output in adopted},
                previous_versions=incoming,
                previous_examples={cid: plan.priming.get(cid, []) for cid in engine.wheels},
            )
    finally:
        engine.close()
    return {"record": record, "report": report, "siblings": siblings, "unvoted": unvoted}
