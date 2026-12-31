# The first retrain: what we predict and when we stop

**DRAFT. Every number marked "proposed" is the owner's to choose, and none of this counts until it is chosen.**
It has to be settled before the first run that is scored by it.

## What is measured

Agreement between a version's decision and the recorded vote, on the frozen held-out set (a 0.2 share of each
label, items with 300 characters of text or more), with a 95% interval, for each output in the joint run: Machines on Machines, Shipped
and Threat Intelligence. Votes recorded by people and by agents both count, and each kind is also reported apart
(proposed).

Each version is compared on the same votes with the decision model given only the question and the written rubric,
and with always answering the most common label. Beating today's live version is not enough, because it has learned
nothing yet.

## The result, read once, after three real runs

A real run finishes and is scored on a set that was frozen before it. A failed run does not count. Runs one and two
are reported and decide nothing. An output can be judged only with at least 100 held-out votes of the kind above
(proposed). Threat Intelligence had about 50 votes in total in December 2026, so it is unlikely to qualify.

| Result for the version live after run three | Meaning |
| --- | --- |
| At least one output is 5 points or more above the rubric alone (paired sign test, p < 0.05) and above the most common label, and none is significantly below the rubric alone (proposed) | **The loop works.** |
| Anything else that is not significantly worse | **No clear change.** Do not say it learned. |
| Significantly below the rubric alone or the most common label | **Worse.** Revert. |

Machines on Machines would have about 125 held-out votes (estimated from its December 2026 vote counts). At that
size only a difference of roughly 10 to 14 points is likely to be detected, so a real gain of 5 points will
usually read as no clear change.

## If no output works after three runs

The public claim changes from "learns from your team's corrections" to "calibrates a decision model and routes the
unsure cases to people" (proposed). That claim has its own bar on the same held-out set: calibration error of 0.10
or less and lower than the raw model's, and the least confident 30% of decisions holding at least half of the
mistakes (both proposed).

## What we know now

One recorded 400-story comparison, `content/learn/which-decision-model.md` in the website repository
(Cyclotron-web).

* Against learning raising accuracy: Jev scored 80% in the first hundred stories and 78% in the last.
* For it: the two general language models rose from 52% to 82% and from 55% to 77%, up to the same level.
* For calibration and routing: calibration error in the last hundred was 0.07 for the cyclotron against 0.14 for
  raw Jev, and the least confident 30% of Jev's decisions held 61% of its mistakes.

That is one recording, with full story text and simulated reviewing. It is not the hosted outputs.
