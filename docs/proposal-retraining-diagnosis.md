# Proposal: root-cause analysis from the whole corpus, not vote by vote (for review, nothing built)

**Today.** A retraining task hands the optimizer a briefing built from the voted items and their written explanations, cut to a character budget (`staged_optimization.stage_briefing`, `FeedbackBriefing`). It then asks the decision model again about every voted item, once to score and again to fit. Root-cause diagnosis (`diagnosis.py`, hypothesis-portfolio Stage 2d) already exists: a confusion summary, disjoint error samples, independent diagnosis calls and a cause trial. It is opt-in, shadow-mode only, and not enabled by retraining. No topic model or corpus clustering exists in this repository; Papyrus has topic analyses of References by Section and period (`papyrus topics`).

**Proposal.**
1. Build the briefing from aggregates first: the confusion matrix per output and its error direction, then the topics (from the Papyrus topic analysis of that site's References) where the classifier's errors concentrate, with a count and two example explanations per topic.
2. Sample errors per topic and per error cell, instead of taking every vote, so one retrain reads dozens of items, not thousands.
3. Score only the held-out votes plus a bounded sample of training items for the fit; keep the full set for the final fit only when the candidate is accepted.
4. Log every model call and its token usage per phase, so a run's cost is readable afterwards.

**Open questions for Ryan.** Which topic source is agreed (the Papyrus topic analyses, or one built inside Cyclotron)? Is a sampled fit acceptable, or must the final fit see every label?
