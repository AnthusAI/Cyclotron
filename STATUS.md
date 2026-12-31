# Status

As of 2026-12-31. Every deploy record pull request updates this file.

## Live

The hosted lab (`cyclotron-console`, lab.cyclotron.anth.us), from the newest deploy record,
[PR 272](https://github.com/AnthusAI/Cyclotron/pull/272). That record is not merged yet, so
`infra/lab/pending-changes.md` and the template snapshot on `develop` still describe the deploy before it (22cb908).

| What | Value |
| --- | --- |
| Lab code | 89ecda5 (reports 0.40.0), deployed 2026-12-28 |
| Package sha256 | `10d26e18fdb4d175eb17d0f6f057acd69d8b911157a7745e8bcb917db854a133` |
| Change set | `retrain-together-89ecda5` |
| Retraining task definition | revision 19, outputs taught together, no optimizer trials, $10 cap |
| Retraining schedule | disabled |

## Broken or held

* No retrain has run on revision 19, and no version taught by people's votes has gone live.
* The approved joint run waits for a Threat Intelligence rubric and a plainer Shipped rubric.
* Until a retrained version is adopted, live decisions use the question text only, with neither rubrics nor votes
  (read from the live stores on 2026-12-28).
* About 12% of live decision jobs failed when read on 2026-12-28. The cause has not been looked into.
* Live, the one alarm has no subscriber, there is no AWS budget and the retraining cost cap counts TypeSafe input
  tokens only. The fixes below are not deployed.
* The pinned Kanbus (0.33.0) cannot read the board. 0.41.0 can.

## Merged, not deployed

* A frozen held-out set that no retrain learns from (PR 275). Nothing is frozen until the freeze task is run.
* A cost cap over every paid retrain call, and agreement reported by who recorded the vote (PR 280).
* Alarms, 90-day logs, a budget and a canary decision, as pending template changes
  (`infra/lab/pending-changes.md`).

## Next

* Deploy the above, then freeze the held-out set before any run it should score.

* Settle [the first retrain's prediction and stop rule](docs/first-retrain-prediction.md) before that run is scored.
* The follow-ups from the 2026-12-31 inversion review, tracked in Kanbus: offline replay against a rubric-only
  baseline, queue fault specs, the full gate on pull requests.
