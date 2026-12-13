"""Persistent single-control experiments over one shared incumbent per cycle."""

import json
from datetime import datetime, timezone

from .feature_bank import FeatureBank
from .flywheel import _hash, _json
from .hypothesis_ledger import HypothesisLedger
from .idea_screening import SCREENED_CONTROLS, candidate_set, optimizer_context, reserve_member, screen_round
from .optimizer_agent import FeedbackBriefing

CONTROLS = ("rubric", "example_ids", "tasks")


class ControlScheduler:
    def __init__(self, wheel):
        self.wheel = wheel
        self.storage = wheel.control_storage
        self.storage.ensure()
        wheel.learning_storage.ensure("controls")
        # Older bundled proposals remain ideas. Their old aggregate outcome is
        # not falsely presented as a test of any individual control.
        if not self.ideas():
            for old in wheel.hypotheses():
                for control in CONTROLS:
                    value = old["proposal"][control]
                    if not value:
                        continue
                    partial = {control: value}
                    idea_id = _hash({"control": control, "proposal": partial})
                    self.save(
                        {
                            "id": idea_id,
                            "control": control,
                            "proposal": partial,
                            "rationale": old["rationale"],
                            "attempts": [],
                            "last_cycle": 0,
                            "created_cycle": 0,
                            "source": "historical bundled hypothesis",
                            "bundled_attempts": old["attempts"],
                        }
                    )
        self.features = FeatureBank(storage=wheel.feature_storage)
        # Import old grouped questions without mislabeling the group's score as
        # an individual feature test. Old records remain available for audit.
        for idea in self.ideas():
            if idea["control"] == "tasks" and not idea.get("feature_id"):
                for question in idea["proposal"]["tasks"]:
                    self._admit(question, idea["rationale"], {}, idea.get("created_cycle", 0))

    def _admit(self, question, rationale, evidence, cycle):
        feature_id = self.features.register(question, rationale=rationale, evidence=evidence)
        idea_id = _hash({"control": "tasks", "feature_id": feature_id})
        if not any(idea["id"] == idea_id for idea in self.ideas()):
            self.save(
                {
                    "id": idea_id,
                    "control": "tasks",
                    "feature_id": feature_id,
                    "proposal": {"tasks": [question]},
                    "rationale": rationale,
                    "attempts": [],
                    "last_cycle": 0,
                    "created_cycle": cycle,
                    "source": "individual feature discovery",
                }
            )
            self.wheel._emit(
                {"kind": "feature-discovered", "feature_id": feature_id, "question": question, "rationale": rationale}
            )
        return idea_id

    def _proposal(self, idea):
        if not idea.get("feature_id"):
            return idea["proposal"]
        question = idea["proposal"]["tasks"][0]
        # One added question, or one wording revision, preserves every other
        # supporting question already deployed in the common incumbent.
        tasks = [
            {"name": t.name, "instructions": t.instructions, "labels": list(t.labels)}
            for t in self.wheel.active.config.tasks
            if t.name != question["name"]
        ]
        return {"tasks": [*tasks, question]}

    def ideas(self):
        return tuple(json.loads(payload) for payload in self.storage.payloads())

    def save(self, idea):
        self.storage.save(idea["id"], _json(idea))

    def admit_proposals(self, control, proposals, training, cycle, lineage=None):
        """Save each distinct, changing proposal as a control idea and announce it. ``lineage`` (optional, aligned
        with ``proposals``) holds {operator, parents, novelty} for each; it is stored on the idea and announced."""
        wheel = self.wheel
        for position, proposal in enumerate(proposals):
            mark = lineage[position] if lineage else None
            candidate = wheel.active.config.apply(proposal, training)
            if candidate.briefing_state()[control] == wheel.active.config.briefing_state()[control]:
                wheel._emit({"kind": "discovery-no-change", "control": control, "rationale": proposal.get("rationale", "")})
                continue
            partial = {control: proposal[control]}
            idea_id = _hash({"control": control, "proposal": partial})
            if not any(idea["id"] == idea_id for idea in self.ideas()):
                born = {}
                if wheel.idea_screening.enabled and wheel.idea_screening.mode == "shadow":
                    from .shadow_evaluation import ShadowEvaluator

                    # Forward-only evidence: this idea is judged only on stories after this one.
                    born = {"created_seq": ShadowEvaluator(wheel).seq()}
                if mark:
                    born.update(operator=mark["operator"], parents=list(mark["parents"]), novelty=mark["novelty"])
                    if mark.get("addresses"):
                        born["addresses"] = list(mark["addresses"])
                self.save(
                    {
                        "id": idea_id,
                        "control": control,
                        "proposal": partial,
                        "rationale": proposal.get("rationale", ""),
                        "attempts": [],
                        "last_cycle": 0,
                        "created_cycle": cycle,
                        "source": "multi-proposal discovery",
                        **born,
                    }
                )
                wheel._emit(
                    {
                        "kind": "hypothesis-discovered",
                        "idea_id": idea_id,
                        "control": control,
                        "proposal": partial,
                        "rationale": proposal.get("rationale", ""),
                    }
                )
                if mark:
                    wheel._emit(
                        {
                            "kind": "proposal-operator",
                            "idea_id": idea_id,
                            "operator": mark["operator"],
                            "parents": list(mark["parents"]),
                            "novelty": mark["novelty"],
                            **({"addresses": list(mark["addresses"])} if mark.get("addresses") else {}),
                        }
                    )

    async def _screen_control(
        self,
        control,
        training,
        development,
        protected,
        propensities,
        retry_interrupted,
        *,
        key,
        cycle,
        baseline,
        counts,
        results,
        discovered,
        completed,
        checkpoint,
        evaluation_time,
        winners,
    ):
        """Idea-screening round for one control: several proposals, one screen, one confirmation, then a
        fitted trial for the best cleared finalist (promotion stays the cycle's single best-eligible step)."""
        wheel, config = self.wheel, self.wheel.idea_screening
        ledger = HypothesisLedger(storage=wheel.hypothesis_storage)
        own = [idea for idea in self.ideas() if idea["control"] == control]
        salt = f"{wheel.initial.task.fingerprint}:idea-screening"
        reserve_ids = {r.item.id for r in development if reserve_member(salt, r.item.id, config.reserve_fraction)}
        if control not in discovered:
            from .proposal_operators import ask_round

            def build(extra):
                return FeedbackBriefing.build(
                    wheel.initial.task,
                    training,
                    current={
                        **wheel.active.config.briefing_state(),
                        "control_under_test": control,
                        **extra,
                    },
                    protected=tuple(row.item for row in development) + tuple(protected),
                    human_explanations=wheel.optimizer_context["human_explanations"],
                    max_chars=getattr(wheel.optimizer, "briefing_chars", None),
                )

            proposals, lineage = await ask_round(
                wheel, build, optimizer_context(wheel, ledger, own, reserve_ids), control, own, training, development, protected
            )
            self.admit_proposals(control, proposals, training, cycle, lineage)
            discovered.add(control)
            checkpoint()
        ideas = [idea for idea in self.ideas() if idea["control"] == control]

        def valid(idea):
            try:
                changed = wheel.active.config.apply(idea["proposal"], training).briefing_state()[control]
            except ValueError:
                wheel._emit(
                    {
                        "kind": "control-trial-deferred",
                        "idea_id": idea["id"],
                        "control": control,
                        "reason": "idea references currently ineligible examples",
                    }
                )
                return False
            return changed != wheel.active.config.briefing_state()[control]

        new = [idea for idea in ideas if idea.get("created_cycle") == cycle]
        # Ideas that never got a turn (over the candidate cap earlier, or imported) queue behind this cycle's.
        new += [idea for idea in ideas if idea not in new and not idea["last_cycle"] and not ledger.verdicts(idea["id"])]
        if config.mode == "shadow":
            from .shadow_evaluation import ShadowEvaluator

            # New ideas only enter the shadow set here; the review (and any promotion) runs once at the end of
            # the cycle so that every isolated trial keeps one shared incumbent.
            ShadowEvaluator(wheel).fill_slots(training)
            completed.add(control)
            checkpoint()
            return
        candidates = candidate_set(new, ledger, cycle, config, ideas, valid)
        now = evaluation_time
        report = await screen_round(
            wheel,
            control,
            candidates,
            ideas,
            training,
            development,
            protected=protected,
            cycle=cycle,
            now=now,
            config=config,
            proposal_of=lambda idea: idea["proposal"],
        )
        wheel._emit(
            {
                "kind": "idea-screening-completed",
                **{k: v for k, v in report.items() if k != "stages"},
                "stage_count": len(report["stages"]),
            }
        )
        if report["truncated"]:
            wheel._emit({"kind": "control-trial-deferred", "control": control, "reason": "session request budget"})
        by_id = {idea["id"]: idea for idea in ideas}
        for name in report["cleared"][: config.finalists]:
            idea = by_id[name]
            if wheel.max_requests - wheel.requests < len(training) + 2 * len(development):
                wheel._emit(
                    {"kind": "control-trial-deferred", "control": control, "idea_id": name, "reason": "session request budget"}
                )
                break
            wheel._emit(
                {
                    "kind": "control-trial-started",
                    "control": control,
                    "idea_id": name,
                    "feature_id": None,
                    "proposal": idea["proposal"],
                    "baseline_version": baseline,
                    "training_count": len(training),
                    "previous_attempts": len(idea["attempts"]),
                    "selection_reason": "idea cleared the reserve confirmation",
                }
            )
            result = await wheel.improve(
                training,
                development,
                protected=protected,
                propensities=propensities,
                candidate_proposal=idea["proposal"],
                apply_promotion=False,
                retry_interrupted=retry_interrupted,
                evaluation_time=evaluation_time,
            )
            idea["attempts"].append(
                {"feedback_fingerprint": key, "training_count": len(training), "by_label": counts, "result": result}
            )
            idea["last_cycle"] = cycle
            self.save(idea)
            results.append({"control": control, "idea_id": name, "feature_id": None, **result})
            checkpoint()
            wheel._emit({"kind": "control-trial-completed", "control": control, "idea_id": name, **result})
            if wheel.active.fingerprint != baseline:
                raise RuntimeError("isolated trials must retain one shared incumbent")
            if result.get("improved"):
                winners[result["trial_fingerprint"]] = (name, report["paired"][name])
                break
        for name in report["candidates"]:
            idea = by_id[name]
            if not any(a["feedback_fingerprint"] == key for a in idea["attempts"]):
                idea["last_cycle"] = cycle
                self.save(idea)
        completed.add(control)
        checkpoint()

    async def run(self, training, development, *, protected, propensities, retry_interrupted=False, max_feature_trials=3):
        if isinstance(max_feature_trials, bool) or not isinstance(max_feature_trials, int) or max_feature_trials < 1:
            raise ValueError("feature trial ceiling must be a positive integer")
        wheel = self.wheel
        wheel._validate_partitions(training, development, protected, propensities)
        wheel.reconcile_feedback(training, development=development)
        screening = wheel.screening_enabled()
        if screening:
            # The optimizer is shown development item ids (what each idea fixed or broke): record the exposure.
            wheel.set_optimizer_context(wheel.optimizer_context["human_explanations"], evaluation_context_exposed=True)
        evidence = {
            "training": wheel._evidence(training),
            "development": wheel._evidence(development),
            "optimizer_context": wheel.optimizer_context,
            "propensities": propensities,
            "protected": sorted(row.id for row in protected),
            "evaluation_weighting": wheel.evaluation_weighting,
            "training_class_weighting": wheel.training_class_weighting,
            "coverage": wheel.min_evaluation_per_class,
            "scheduler_version": "individual-features-v1",
            "max_feature_trials": max_feature_trials,
            **({"idea_screening": wheel.idea_screening.as_json()} if screening else {}),
        }
        key = _hash(evidence)
        saved = wheel.learning_storage.artifact("controls", key)
        if saved and saved[0] == "complete":
            return json.loads(saved[1])
        if saved and not retry_interrupted:
            result = {"promoted": False, "reason": "interrupted control cycle requires explicit retry authorization"}
            wheel._emit({"kind": "round-interrupted", **result})
            return result
        counts = {label: sum(row.label == label for row in training) for label in wheel.initial.task.labels}
        dev_counts = {label: sum(row.label == label for row in development) for label in wheel.initial.task.labels}
        if min(counts.values()) < 3 or min(dev_counts.values()) < wheel.min_evaluation_per_class:
            result = {
                "promoted": False,
                "reason": "waiting for training and development class coverage",
                "development_counts": dev_counts,
                "minimum_development_per_class": wheel.min_evaluation_per_class,
            }
            wheel._emit({"kind": "waiting-for-labels", "counts": counts, **result})
            return result
        baseline = wheel.active.fingerprint
        progress = json.loads(saved[1]) if saved and saved[1] else {}
        evaluation_time = (
            datetime.fromisoformat(progress["evaluation_time"]) if progress.get("evaluation_time") else datetime.now(timezone.utc)
        )
        if progress.get("baseline_version", baseline) != baseline:
            raise ValueError("interrupted cycle incumbent changed; do not reuse its comparisons")
        results = progress.get("trials", [])
        completed = set(progress.get("completed_controls", []))
        discovered = set(progress.get("discovered_controls", []))

        def checkpoint():
            wheel.learning_storage.begin(
                "controls",
                key,
                _json(
                    {
                        "baseline_version": baseline,
                        "trials": results,
                        "completed_controls": sorted(completed),
                        "discovered_controls": sorted(discovered),
                        "evaluation_time": evaluation_time.isoformat(),
                    }
                ),
            )

        checkpoint()
        cycle = wheel.learning_storage.count("controls")
        winners = {}
        try:
            for control in CONTROLS:
                if control in completed:
                    continue
                if screening and control in SCREENED_CONTROLS:
                    await self._screen_control(
                        control,
                        training,
                        development,
                        protected,
                        propensities,
                        retry_interrupted,
                        key=key,
                        cycle=cycle,
                        baseline=baseline,
                        counts=counts,
                        results=results,
                        discovered=discovered,
                        completed=completed,
                        checkpoint=checkpoint,
                        evaluation_time=evaluation_time,
                        winners=winners,
                    )
                    continue
                briefing = FeedbackBriefing.build(
                    wheel.initial.task,
                    training,
                    current={
                        **wheel.active.config.briefing_state(),
                        "control_under_test": control,
                        "prior_control_ideas": [idea for idea in self.ideas() if idea["control"] == control],
                    },
                    protected=tuple(row.item for row in development) + tuple(protected),
                    human_explanations=wheel.optimizer_context["human_explanations"],
                    max_chars=getattr(wheel.optimizer, "briefing_chars", None),
                )
                proposal = {control: wheel.active.config.briefing_state()[control]}
                if control not in discovered:
                    from .optimizer_agent import ask_optimizer

                    proposal = await ask_optimizer(wheel.optimizer, "propose", briefing)
                    if set(proposal) - {"rationale", control} or control not in proposal:
                        raise ValueError("discovery must propose exactly the requested control")
                # Validate before persisting. Empty/no-change proposals remain
                # visible explanations, not fabricated feature discoveries.
                candidate = wheel.active.config.apply(proposal, training)
                original = wheel.active.config.briefing_state()[control]
                changed = candidate.briefing_state()[control] != original
                if not changed:
                    wheel._emit({"kind": "discovery-no-change", "control": control, "rationale": proposal.get("rationale", "")})
                else:
                    partial = {control: proposal[control]}
                    idea_id = _hash({"control": control, "proposal": partial})
                    if control == "tasks":
                        for question in proposal[control]:
                            self._admit(question, proposal.get("rationale", ""), wheel._evidence(training), cycle)
                    elif not any(idea["id"] == idea_id for idea in self.ideas()):
                        self.save(
                            {
                                "id": idea_id,
                                "control": control,
                                "proposal": partial,
                                "rationale": proposal.get("rationale", ""),
                                "attempts": [],
                                "last_cycle": 0,
                                "created_cycle": cycle,
                                "source": "single-control discovery",
                            }
                        )
                        wheel._emit(
                            {
                                "kind": "hypothesis-discovered",
                                "idea_id": idea_id,
                                "control": control,
                                "proposal": partial,
                                "rationale": proposal.get("rationale", ""),
                            }
                        )
                discovered.add(control)
                checkpoint()
                candidates = [
                    idea
                    for idea in self.ideas()
                    if idea["control"] == control
                    and (control != "tasks" or idea.get("feature_id"))
                    and not any(attempt["feedback_fingerprint"] == key for attempt in idea["attempts"])
                ]
                valid = []
                for idea in candidates:
                    try:
                        candidate_config = wheel.active.config.apply(self._proposal(idea), training)
                        if candidate_config.briefing_state()[control] != wheel.active.config.briefing_state()[control]:
                            valid.append(idea)
                    except ValueError:
                        wheel._emit(
                            {
                                "kind": "control-trial-deferred",
                                "idea_id": idea["id"],
                                "control": control,
                                "reason": "idea references currently ineligible examples",
                            }
                        )
                candidates = valid
                if not candidates:
                    completed.add(control)
                    checkpoint()
                    continue
                # Every third cycle, overdue ideas outrank fresh discoveries.
                # No score threshold permanently eliminates an idea.
                candidates.sort(
                    key=lambda idea: (
                        0
                        if cycle - max(idea["last_cycle"], idea.get("created_cycle", 0)) >= 3
                        else 1
                        if not idea["attempts"]
                        else 2,
                        0 if idea["proposal"] == {control: proposal[control]} else 1,
                        idea["last_cycle"],
                        idea["id"],
                    )
                )
                remaining_trials = max_feature_trials - sum(r["control"] == "tasks" for r in results)
                selected = candidates[: max(0, remaining_trials)] if control == "tasks" else candidates[:1]
                for idea in selected:
                    if wheel.max_requests - wheel.requests < len(training) + 2 * len(development):
                        wheel._emit(
                            {
                                "kind": "control-trial-deferred",
                                "control": control,
                                "idea_id": idea["id"],
                                "reason": "session request budget",
                            }
                        )
                        if idea.get("feature_id"):
                            self.features.record(
                                idea["feature_id"], {"feedback_fingerprint": key, "reason": "session request budget"}, {}
                            )
                        continue
                    wheel._emit(
                        {
                            "kind": "control-trial-started",
                            "control": control,
                            "idea_id": idea["id"],
                            "feature_id": idea.get("feature_id"),
                            "proposal": self._proposal(idea),
                            "baseline_version": baseline,
                            "training_count": len(training),
                            "previous_attempts": len(idea["attempts"]),
                            "selection_reason": "retained idea" if idea["attempts"] else "untested idea",
                        }
                    )
                    result = await wheel.improve(
                        training,
                        development,
                        protected=protected,
                        propensities=propensities,
                        candidate_proposal=self._proposal(idea),
                        apply_promotion=False,
                        retry_interrupted=retry_interrupted,
                        evaluation_time=evaluation_time,
                    )
                    idea["attempts"].append(
                        {"feedback_fingerprint": key, "training_count": len(training), "by_label": counts, "result": result}
                    )
                    idea["last_cycle"] = cycle
                    self.save(idea)
                    if idea.get("feature_id"):
                        name = idea["proposal"]["tasks"][0]["name"]
                        self.features.record(
                            idea["feature_id"],
                            {"feedback_fingerprint": key, **result},
                            result.get("feature_diagnostics", {}).get(name, {}),
                        )
                    results.append({"control": control, "idea_id": idea["id"], "feature_id": idea.get("feature_id"), **result})
                    checkpoint()
                    wheel._emit({"kind": "control-trial-completed", "control": control, "idea_id": idea["id"], **result})
                    if wheel.active.fingerprint != baseline:
                        raise RuntimeError("isolated trials must retain one shared incumbent")
                completed.add(control)
                checkpoint()
            eligible = [result for result in results if result.get("improved")]
            # Best eligible trial follows the active selection policy (default accuracy: higher is better).
            if wheel.selection_policy:
                best = (
                    min(
                        eligible,
                        key=lambda result: (
                            tuple(-v for v in wheel.selection_policy.rank(result["candidate"])),
                            result["idea_id"],
                        ),
                    )
                    if eligible
                    else None
                )
            else:
                metric = "balanced_brier" if wheel.evaluation_weighting == "equal_class" else "brier"
                best = min(eligible, key=lambda result: (result["candidate"][metric], result["idea_id"])) if eligible else None
            if best:
                wheel.promote_trial(best["trial_fingerprint"], training, development)
                if best["trial_fingerprint"] in winners:
                    idea_id, stats = winners[best["trial_fingerprint"]]
                    HypothesisLedger(storage=wheel.hypothesis_storage).record_verdict(
                        idea_id,
                        "promoted",
                        f"cleared the reserve gate and improved the fitted development trial; fixed {stats['gained']} "
                        f"and broke {stats['lost']} reserve items (Holm-adjusted p={stats['p_adjusted']:.3f})",
                        stats,
                    )
            shadow_promoted = None
            if screening and wheel.idea_screening.mode == "shadow" and not best:
                from .shadow_evaluation import ShadowEvaluator

                shadow_promoted = await ShadowEvaluator(wheel).review(training, development, source="control-scheduler")
            result = {
                "promoted": best is not None or shadow_promoted is not None,
                "trials": results,
                "baseline_version": baseline,
                "selected_control": best["control"] if best else None,
                **({"shadow_promoted_idea": shadow_promoted} if shadow_promoted else {}),
                "reason": (
                    "best isolated candidate improved"
                    if best
                    else "an idea cleared forward shadow evaluation"
                    if shadow_promoted
                    else "no isolated candidate qualified"
                ),
            }
            wheel.learning_storage.complete("controls", key, _json(result))
            wheel._emit({"kind": "control-cycle-completed", **result})
            return result
        except Exception as error:
            wheel._emit(
                {
                    "kind": "round-failed",
                    "error_type": type(error).__name__,
                    "reason": "control cycle failed; retained ideas and completed feature cache preserved",
                }
            )
            return {"promoted": False, "reason": "control cycle failed", "error_type": type(error).__name__, "trials": results}
