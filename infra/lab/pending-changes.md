# Pending lab stack changes

Reviewed, committed, not yet deployed. `scripts/dev/check_lab_template.sh` and
`tests/lab_template_test.py` prove that `template.yaml` equals
`deployed-template.snapshot.json` plus exactly the add and remove operations in
`pending-changes.json`, and nothing else. A remove names an existing mapping key
(no value, no list items); replace and overwrite remain refused. After a deploy is executed, refresh the
snapshot (`aws cloudformation get-template --template-stage Original`), empty
`operations`, and empty this list.

Pending: a canary decision every 15 minutes (Kanbus ed3907e9). Not deployed. It needs the new worker code and it needs the alarms below.

`CanaryBindingId` defaults to empty, which creates nothing, so this can be deployed before the canary run exists. To turn the canary on:

1. In the lab, create a run of its own with one cheap yes/no classifier. No site's run or output is used, and nobody votes in it.
2. Add it to `StandingRuns` as a standing run whose only binding is the canary binding.
3. Deploy with `CanaryBindingId` set to that binding id, with `AllowLive` true.

The alarm fires when no canary decision has completed for 45 minutes. Each canary is a real provider call (96 a day, each with one short synthetic item) and one more stored job and item in the canary run.

Operations:

- `/Conditions/HasCanary`
- `/Parameters/CanaryBindingId`
- `/Resources/CanaryDecisionAlarm`
- `/Resources/CanaryDecisionPermission`
- `/Resources/CanaryDecisionSchedule`
- `/Resources/WorkerFunction/Properties/Environment/Variables/CYCLOTRON_CANARY_BINDING`

Also pending: alarms, 90-day logs and a monthly budget (Kanbus 9c2e441f). Not deployed. Nothing is replaced or deleted, and throttling and concurrency are unchanged.

The deployer must supply two parameter values that have no deployed value to reuse (`UsePreviousValue` cannot be used for them):

- `AlertEmail`: the address for alarm and budget email. It defaults to empty, which creates the alarms and the budget but notifies nobody.
- `MonthlyBudgetDollars`: the monthly limit in US dollars. It has no default.

What changes:

- The address is subscribed to `StuckRunTopic`. SNS sends a confirmation email, and nothing arrives until its link is clicked.
- Three new alarms on that topic: any visible message in `CommandDLQ` (it can fire right after the deploy if old messages are still there); worker function errors in 3 of 5 five-minute periods; more than 5 percent of API requests answering 5xx in 3 of 5 five-minute periods.
- A `cyclotron-monthly` cost budget over the `Product=cyclotron` tag, emailing at 50, 80 and 100 percent of actual spend. It counts only spend AWS can attribute to that tag, so `Product` must be active as a cost allocation tag in the billing console, and untagged resources are not counted. Check both before trusting it.
- The BFF, worker and retraining log groups keep 90 days instead of 14.

Operations (a retention change is a remove and an add of the same path):

- `/Conditions/HasAlertEmail`
- `/Parameters/AlertEmail`
- `/Parameters/MonthlyBudgetDollars`
- `/Resources/BffLogGroup/Properties/RetentionInDays`
- `/Resources/CommandDeadLetterAlarm`
- `/Resources/ConsoleApiServerErrorsAlarm`
- `/Resources/MonthlyBudget`
- `/Resources/RetrainingLogGroup/Properties/RetentionInDays`
- `/Resources/StuckRunTopicEmailSubscription`
- `/Resources/WorkerErrorsAlarm`
- `/Resources/WorkerLogGroup/Properties/RetentionInDays`

Also pending: three settings appended to `/Resources/RetrainingTaskDefinition/Properties/ContainerDefinitions/0/Environment/-` so that a retrain teaches every due output together in one shared request and adopts the version that was scored: `CYCLOTRON_RETRAIN_OPTIMIZER_TRIALS` 0, `CYCLOTRON_RETRAIN_TOGETHER` 1, `CYCLOTRON_RETRAIN_FINAL_REFIT` 0. Not deployed; the retraining check rule stays DISABLED. Before that: deployed on 2026-12-25 with change set `prime-rubric-22cb908` (reviewed, then executed; created with `aws cloudformation create-change-set`, every parameter `UsePreviousValue`, tag `Product=cyclotron`): lab code 22cb908 (still reports 0.40.0: the #266 commit title carries no feat/fix prefix, so no version commit followed), package sha256 `596ea84dd52dac6819bd74c7ab5bc9d5bd4a28b6aebddef1a92ddca915195859`, for #266 (a primed starting rubric replaces policy). Code only: the change set modified `BffFunction` and `WorkerFunction` code and replaced the retraining task definition with a new revision (task definition 18, same ten container settings as 17 with the new `CYCLOTRON_PACKAGE_KEY`), and flagged only dependents (API body, schedule targets, the two permissions' source ARNs) with no other resource replaced. `RetrainingCheckSchedule` State was not touched and stays DISABLED. Both functions' `CodeSha256` equal the package, `--live` matches, `/graphql` answers 401 and `/machine/...` 403. The snapshot was refreshed. Rollback: `c5fbd6d9b56f0b53197aca15401609fdc0006a2a5bb1de28b896318dca709222` (set `S3Key` of both functions and `CYCLOTRON_PACKAGE_KEY` back to it).

Before that: Deployed on 2026-12-24 (evening ET) with change set `retrain-limits-6499f81` (reviewed, then executed; created with `aws cloudformation create-change-set`, every parameter `UsePreviousValue`, tag `Product=cyclotron`): lab code 6499f81 (0.40.0), package sha256 `c5fbd6d9b56f0b53197aca15401609fdc0006a2a5bb1de28b896318dca709222`, for #254 to #262 (retraining limits and progress, the guard on answers for items nobody voted on, `setItemText`, voted items read at their newest text). The change set modified `BffFunction` and `WorkerFunction` code, replaced the retraining task definition with a new revision (task definition 17: `CYCLOTRON_PACKAGE_KEY` and nine new settings `CYCLOTRON_DECISION_CONCURRENCY`, `CYCLOTRON_RETRAIN_MAXIMUM_DOLLARS`, `_MAXIMUM_VOTES_PER_OUTPUT`, `_MINIMUM_HOURS_BETWEEN`, `_MINIMUM_NEW_DISAGREEMENTS`, `_RUN_SECONDS`, `_MAXIMUM_FLIP_RATE`, `_MAXIMUM_LABEL_SHARE_SHIFT`, `_UNVOTED_SAMPLE`), added `retraining-progress/*` read and write on the books bucket to `RetrainingTaskRole` (the resume-progress feature stays off: `CYCLOTRON_RETRAIN_PROGRESS_BUCKET` is not set), and set the `RetrainingCheckSchedule` State to DISABLED to match the live rule; it flagged only dependents (API body, schedule targets, permission source ARNs, `WorkerRole` policy). Both functions' `CodeSha256` equal the package, `--live` matches, `/graphql` answers 401 and `/machine/...` 403. The retraining check rule stays DISABLED. The limits `CYCLOTRON_RETRAIN_UNVOTED_SAMPLE` 300, `_MAXIMUM_LABEL_SHARE_SHIFT` 0.15 and `_MAXIMUM_FLIP_RATE` 0.35 are proposed values for Ryan to set. The snapshot was refreshed. Rollback: `d05e201dad297f291373d81703b91ec777943de3dbddf0809a14be0cc9125a47` (set `S3Key` of both functions and `CYCLOTRON_PACKAGE_KEY` back to it).

Before that: Deployed on 2026-12-24 with change set `retrain-fix-904eca1` (reviewed, then executed; same method and same eight flagged changes as `root-cause-310cec1`): lab code 904eca1 (0.39.6), package sha256 `d05e201dad297f291373d81703b91ec777943de3dbddf0809a14be0cc9125a47`, for #240 (the hosted retrain's closed event loop; topics replace most raw examples). Code only; no resource replaced. Both functions' `CodeSha256` equal the package, `--live` matches, `/graphql` answers 401 and `/machine/...` 403. The retraining check rule stays DISABLED. Rollback: `42d2048bf9ba2a5a1e9895679e3a4c376d7a3ffc92886aade334ce5d70b24a84`. Earlier: Deployed on 2026-12-23 at about 18:30 ET with change set `retrain-limit-029fae9` (reviewed, then executed; same method and same eight flagged changes as `root-cause-310cec1`): lab code 029fae9 (0.39.5), package sha256 `42d2048bf9ba2a5a1e9895679e3a4c376d7a3ffc92886aade334ce5d70b24a84`, for #238 (a manual retrain can be limited to named outputs with `CYCLOTRON_RETRAIN_OUTPUTS` and capped with `CYCLOTRON_RETRAIN_MAXIMUM_REQUESTS`). Code only; no resource replaced. Both functions' `CodeSha256` equal the package, `--live` matches, `/graphql` answers 401 and `/machine/...` 403. The retraining check rule stays DISABLED. Rollback: `7a5a04b90107ecc7557bb25f618b4208132d9b59986e71935468b0487aa9d680`. Earlier, deployed on 2026-12-23 at about 17:08 ET with change set `labels-747b9a5`: (reviewed, then executed; same method and same eight flagged changes as `root-cause-310cec1`): lab code 747b9a5 (still reports 0.39.4: the #234 commit titles carry no feat/fix prefix, so no version commit followed), package sha256 `7a5a04b90107ecc7557bb25f618b4208132d9b59986e71935468b0487aa9d680`, for #234 (agent-recorded labels count, optional `recordedBy`, people sampled first in root cause analysis). Code only; no resource replaced. Both functions' `CodeSha256` equal the package, `--live` matches, `/graphql` answers 401 and `/machine/...` 403. The retraining check rule is DISABLED live although `template.yaml` says `State: ENABLED` (it was disabled by hand outside the stack); this deploy left it DISABLED. Rollback: the previous package `b6e279581017d171f5d7d130525258c20d78d3903469b2c3f2d5c4da69123035`. Earlier, deployed on 2026-12-23 at about 16:14 ET with change set `root-cause-310cec1` (reviewed, then executed; created with `aws cloudformation create-change-set`, every parameter `UsePreviousValue`, tag `Product=cyclotron`): lab code 310cec1 (0.39.4), package sha256 `b6e279581017d171f5d7d130525258c20d78d3903469b2c3f2d5c4da69123035`, for #231 (concurrent scoring and fitting in retraining) and #232 (root cause step; numpy is in the package). Code only: the change set modified `BffFunction` and `WorkerFunction` code and replaced the retraining task definition with a new revision (`CYCLOTRON_PACKAGE_KEY`), and flagged only dependents of those (API body, schedule targets, permissions) with no resource replaced. Both functions' `CodeSha256` equal the package, `--live` matches, and the unauthenticated API answers 401 (`/graphql`) and 403 (`/machine/...`). The snapshot was refreshed. Rollback: the previous package `08ab00c09f9679899cea4849d06cdd7efdca905d47fbcc696de21c9125a1d50b` (set `S3Key` of both functions and `CYCLOTRON_PACKAGE_KEY` back to it). Earlier, deployed on 2026-12-14 at about 11:55 ET with change set `status-origin-7dadc88` (reviewed, then executed; same method as the earlier 2026-12-14 change sets): lab code 7dadc88 (0.39.2), package sha256 `08ab00c09f9679899cea4849d06cdd7efdca905d47fbcc696de21c9125a1d50b`. The status fold's origin ignores an unset `context_field`, so folds saved before #215 resume instead of replaying all events on every decision (#229); this was why live decisions wedged at `status_snapshot` after the 2026-12-13 17:12 deploy. The change set modified `BffFunction` and `WorkerFunction` code and replaced the retraining task definition with a new revision, with no resource replaced. The snapshot was refreshed. Earlier the same day: #219, #221, #223, #225 and #227 (`85c9453ea084bbf1c62866a42766c12aaa1565df0f449f0f995cfc05f326b329`). Rollback packages: that one, then f57d215 (`6162562b0afd89839df8c1cfb63a73358bb328f0da06792d3df2dfdd5147a3e7`).

Previously: deployed on 2026-12-13 at about 17:12 ET with change set `awscli-cloudformation-package-deploy-1797199887` (reviewed, then executed; created with `aws cloudformation deploy --no-execute-changeset --tags Product=cyclotron`, because `sam deploy` injects `Metadata: SamResourceId` into every resource and drops the stack's `Product=cyclotron` tag): lab code f57d215 (0.38.1), package sha256 `6162562b0afd89839df8c1cfb63a73358bb328f0da06792d3df2dfdd5147a3e7`. It carries the bounded optimizer briefing (#217, `retraining_optimizer_failed` logging), the binding `contextField` (#215) and the inert workload-identity parameters, statement and environment (#216, `OpenAIAuthMode` stays `stored_key`). The change set modified `BffFunction` and `WorkerFunction` code, replaced the retraining task definition with a new revision (container environment: `CYCLOTRON_PACKAGE_KEY` and the three OpenAI settings), added the `sts:GetWebIdentityToken` statement to `RetrainingTaskRole`, and flagged only dependents of those (API body, schedules' targets, permissions, `WorkerRole` policy) with no resource replaced. The snapshot was refreshed. The previous package (febb0e3, `0266f3f575cdf938f5159b683b272bb9da2c5a2533c21109e086b854c75ec6df`) stays in the assets bucket as the rollback.

Previously: a decision can no longer wedge its run, and retraining reads OpenAI's own key (lab code 0e778c9, package sha256 `2f99ef425c37243efea1feeeca9f4c6d474d828598f72fcb70100837b85f809a`), deployed on 2026-12-05 with change set `receipts-0e778c9` at about 13:33Z. The worker writes a failed receipt from a watchdog thread before its limit and takes over an engine root whose owner outlived any invocation; it learns its lifetime from the new `CYCLOTRON_WORKER_TIMEOUT_SECONDS` (`'900'`, equal to its `Timeout`). The stuck-run alarm went live: `StuckRunTopic` (SNS, no subscription in the stack), `StuckRunAlarm` on `Cyclotron/Lab` `StuckRunMinutes` above 20 for 2 one-minute periods or missing, and the `StuckRunTopicArn` output. One `RetrainingTaskRole` statement was appended: `secretsmanager:GetSecretValue` on `cyclotron/providers/openai-optimizer` only. The snapshot was refreshed.

Previously: standing runs retrain themselves in the cloud, and a failed storage write can no longer hold a run's queue (lab code f339e5b, package sha256 `23f3d0e6d2a108225e95a1f85c79a3a5e208847d035295dd7eef67be94608dfb`), deployed on 2026-11-06 with change set `retraining-f339e5b` at 13:08Z. It added the `RetrainingSubnets` and `RetrainingCentralEndpoint` parameters, the retraining cluster, log group, task definition, execution and task roles, the 15-minute check schedule and its invoke permission, three `WorkerRole` statements (`ecs:RunTask`, `ecs:ListTasks`, `iam:PassRole` to `ecs-tasks` only), four worker settings, and one read-only `BffRole` statement on `coordination/optimizer`. AWS created the `AWSServiceRoleForECS` service-linked role with the cluster. The snapshot was refreshed.

Previously: each CLI login is enrolled at Prospectus (cli-login 0.3.0; lab code 71d601f, package sha256 `12ad7b9fba857da79134ba3f01f5f438ad09a963f1742e30843e228fab17fe78`), deployed on 2026-10-30 with change set `cli-enroll-71d601f`. Code only; the snapshot was refreshed.

Previously: remote CLI sign-in (AnthusAI/cli-login 0.2.0; docs/cli-remote-login.md), deployed on 2026-10-30 in two change sets. `cli-login-10b3aac` (lab code 10b3aac, package sha256 `507b97fc02dfa514a2eb46da6e4b8bbc0915bef8c4a0958d67357855d841d07c`) added the `CliBrokerArn` and `CliBrokerEndpoint` parameters, set to the `cyclotron-cli-broker` stack's function and URL, the `HasCliBroker` condition, the BFF's two broker settings and one `lambda:InvokeFunction` statement on that broker. `cli-session-fix-9f3920b` (lab code 9f3920b, package sha256 `c7002ebd1715165669ee2f743c363e5218aed4999870d4186c79e4bc2451469b`) was code only: a CLI's session is created before it is read. The snapshot was refreshed.

Previously: new decision jobs and bootstrap records use the neutral kinds `decision` and `standing_bootstrap` (step 2 phase B; lab code e81d4b4, package sha256 `b078a563a4638fd2ce1c07cc59722c4f6448732ec046f9c768a916b8e1315b0a`), deployed on 2026-10-29 with change set `step2b-e81d4b4`. Code only; the snapshot was refreshed.

Previously: neutral names beside the old ones (step 2 of docs/general-decision-engine.md; lab code 87193a0, package sha256 `9195ea8f5602cd6fe6b1998b0fb1ec7371a384426a1dedfe88d3e459a6f4352e`), deployed on 2026-10-29 with change set `step2a-87193a0`. The stack parameter `PublicationTargets` became `StandingRuns` (passed explicitly, converted from the live value with `publicationId` renamed to `bindingId`), both functions read `CYCLOTRON_STANDING_RUNS`, and the machine invoker role gained the two `/machine/bindings/*` grants; the snapshot was refreshed.

Previously: the lab speaks of bindings and callers, not publications and newsrooms (step 1 of docs/general-decision-engine.md; lab code 5f5c781, package sha256 `c8f66bdd8690f828cd3468cc2f9bbec305cefded91f136d18d8bc407a5cf7562`), deployed on 2026-10-29 with change set `lab-bindings-5f5c781`. Code only; the snapshot was refreshed.

Previously: the Cyclotrons list shows which cyclotron each standing run decides with and folds the rest away; standing-runs names each run's pinned cyclotron definition (lab code 696a1c4, package sha256 `f81281d152bb34cc5e5c19a01d58da41ac5b36d18892b4cdaf4461156e6306ab`), deployed on 2026-10-29 with change set `tidy-cyclotrons-696a1c4`. Code only; the snapshot was refreshed. Earlier the same day, change set `distinctive-target-bec52c70` changed only the `PublicationTargets` parameter (adding the Distinctive Mark standing run bec52c70), so the template and snapshot were unchanged.

Previously: a run's jobs are its unfinished ones and its newest finished one, so the lab's run page loads for the standing run (lab code e34b22b, package sha256 `43bbe92432e311fc9a32833b906e3e34b0ea368fd4d590f8c795f655126b3078`), deployed on 2026-10-29 with change set `active-jobs-e34b22b` at 10:45Z. Code only; the snapshot was refreshed.

Previously: the lab's decisions list, item detail and health, with read-only access to the runtime journals for the BFF role (lab code 67c36ed, package sha256 `9b871015220620d062e6116523b1fde5da7c53b51d2b12e780902fbb4adcd4f9`), deployed on 2026-10-29 with change set `lab-decisions-67c36ed` at 01:15Z; the snapshot was refreshed. One statement was appended to `/Resources/BffRole/Properties/Policies/0/PolicyDocument/Statement/-`: `s3:GetObject` (no PutObject) on `*/console/coordination/runtime/*`, so the decision detail can read each output's runtime head and keyed documents; the worker remains the only role that can write a runtime.

Previously: a dropped S3 connection is classified and an uncertain keyed write is retried once (lab code 041c9d3, package sha256 `3f8b4752a51e5ad047483067e020b1f4938fdf7996b02b9dbc02c263cf5f3831`), deployed on 2026-10-28 with change set `dropped-conn-041c9d3` at 20:36Z. Code only; the snapshot was refreshed.

Previously: fewer S3 calls in sequence per decision (lab code c977e86, package sha256 `96954c94ccd0e70de286d549fe5328093004851349f9bf6b923526f6ec7d04c7`), deployed on 2026-10-28 with change set `serial-c977e86` at 19:54Z. Code only; the snapshot was refreshed.

Previously: constant-cost storage (lab code 8b825ed, package sha256 `8546da09724174429bc350c9f1da63b005d913f83c3fb47b8aa62df67513606d`), deployed on 2026-10-28 with change set `storage-8b825ed` at 16:10Z, after change set `books-list-8b825ed` at 16:08Z deployed list access on the books bucket for the BFF and worker roles. One statement is appended to
each role's policy: `s3:ListBucket` on the books bucket itself. Without it, S3 answers a GET of a key nobody
wrote with AccessDenied rather than NoSuchKey, so storage cannot tell a new key from a forbidden one; the
constant-cost storage looks records up by key and needs "not found" to mean exactly that. No prefix condition:
S3 decides 404 versus 403 from list permission on the bucket, which a prefix-conditioned grant may not satisfy.
The bucket holds only `<account>/console/` data that both roles already read, so listing reveals key names
only within data they can read. No other grant changes. The two operations append to
`/Resources/BffRole/Properties/Policies/0/PolicyDocument/Statement/-` and
`/Resources/WorkerRole/Properties/Policies/0/PolicyDocument/Statement/-`.

Previously: the whole decision request is fitted and a provider-rejected request fails its job (lab code fd94173, package sha256 `ea8d752478d86840ab7d60d41faa42c45efbb8bff2f9bf79f4bc99adc66a64ca`), deployed on 2026-10-28 with change set `fit-request-fd94173`. Code only; the snapshot was refreshed.

Previously: decisions stop reading event history (lab code bf345f0, package sha256 `adb15079ad5cf43edc29611804c64882bdb246419b673b0901ce5dd14b2bc08c`), deployed on 2026-10-28 with change set `no-history-bf345f0`. Code only; the snapshot was refreshed.

Previously: **3008 MB for both functions**, deployed on 2026-10-28 with change set `memory-3008`; the snapshot was refreshed. `/Resources/BffFunction/Properties/MemorySize` and
`/Resources/WorkerFunction/Properties/MemorySize` are removed, then added back as 3008 in place of 1024.
Lambda allots CPU in proportion to memory. At 1024 MB, an uncached catalog read took a median of 6.2 s,
against 0.87 s for the same read on a laptop, and a decision job does many such reads.

Previously: the worker timeout at Lambda's maximum (900 s) was deployed on 2026-10-28 with change sets `timeout-6f1493b` and `validate-9d44290`; the snapshot was refreshed. Before that:  `/Resources/WorkerFunction/Properties/Timeout`
is removed, then added back as 900 (Lambda's own maximum) in place of 180. On 2026-10-28 at 03:51Z a
worker invocation that drained two jobs was cut off mid-job by the 180 s timeout. The job kept its
running claim, and 107 jobs waited behind it until an operator reconciled it. The command queue's
VisibilityTimeout (1080 s) already exceeds 900 s.

Previously: Every arbitrary limit was removed and story values became content-addressed records (lab code eb4065b, package sha256 `6710747c8c7ce81a146f13192de4b60b8091125c2733192b2619255d13150b0a`), deployed on 2026-10-28 with change set `no-limits-eb4065b`. That removed the `JournalMaxBytes` parameter and `CYCLOTRON_MAX_BYTES` on both functions. The snapshot was refreshed.

Previously: **Pending: remove the journal byte budget.** The storage layer no longer has a per-document byte budget
(nor record, commit, skip or collision counts), so the parameter and the variable that fed it go:

- `/Parameters/JournalMaxBytes`: the per-document S3 journal byte budget (default 4 MiB, 1 to 64 MiB).
  Nothing reads it any more.
- `/Resources/BffFunction/Properties/Environment/Variables/CYCLOTRON_MAX_BYTES`: the BFF's copy of that
  budget. `HostedConfig` no longer reads `CYCLOTRON_MAX_BYTES`; a leftover value is ignored.
- `/Resources/WorkerFunction/Properties/Environment/Variables/CYCLOTRON_MAX_BYTES`: the worker's copy, as
  for the BFF.

Deploy the code first or together: the old code reads `CYCLOTRON_MAX_BYTES` only when it is set and
otherwise uses its built-in 4 MiB default, so removing the variable under old code would lower a raised
budget back to 4 MiB. The new code has no budget either way.

Before that, **no pending changes.** The stage throttle at the account quota was deployed on 2026-10-28 with change set `stage-account-quota`; the snapshot was refreshed. Before that: Dropping `DefaultRouteSettings` (deployed 2026-10-28,
change set `no-stage-throttle-91290b3`, lab code 91290b3, package sha256
`c8600ab9551d03ead13f05878c3bb4cc5e36acc7060d22c913b6dbebb0887735`) did not clear the stage: an API
Gateway v2 stage keeps its last throttle (5/s, burst 10) when the property is removed. Adding
`/Resources/ConsoleApiApiGatewayDefaultStage/Properties/DefaultRouteSettings` back at the account's own
API Gateway quota (`ThrottlingRateLimit` 10000, `ThrottlingBurstLimit` 5000, from Service Quotas) leaves
no stage-specific ceiling. The snapshot was refreshed after the first deploy.

Previously: the worker sweep (lab code 00e04dd, package sha256 `8bec7bd6680bcdb7a4cdda369832ac105ef299fb6bf504a9709761727985ee32`) was deployed on 2026-10-27 with change set `worker-sweep-00e04dd`, adding `WorkerSweepSchedule` (once a minute) and `WorkerSweepPermission`. The worker no longer writes to its own queue, so Lambda recursive-loop detection has nothing to stop. The worker role's `sqs:SendMessage` grant is unused; removing it needs list-item removal in the checker. The snapshot was refreshed.

Previously: the run job queue (lab code e82eee2, package sha256 `5c837f0b1d934ec54c03df1f9167dafe40ae69b5d0b0de9e3e647dc78e2abda0`) was deployed on 2026-10-27 with change set `run-queue-e82eee2`, adding `sqs:SendMessage` on the command queue for the worker. The snapshot was refreshed.

Previously: the request caps were removed on 2026-10-27: change set `targets-remove-ceilings` (PublicationTargets without `requestCeiling`/`maxItems`), then `no-ceilings-377c478` (lab code 377c478, package sha256 `6ca1b278be02e4c938e12b31e5295a5427eac2711d40954f8d1c09f53583c9fe`) removing `PredictionMaxRequests` and `CYCLOTRON_PREDICTION_MAX_REQUESTS`. The snapshot was refreshed.

Previously: The Decision Ready doorbell (lab code 8908a33, package sha256 `90e3ed86159c6c21141abf6b0c0ef6e4217bb49aa781dc177d7638e385509c1f`) was deployed on 2026-10-27 with change set `decision-doorbell-8908a33`, with `DecisionEventBusArn` empty: no grant and no events until it is set to Papyrus's bus ARN. The snapshot was refreshed.

Previously: the machine invoker's /machine/decisions grant was deployed on 2026-10-26 with change set `machine-decisions-invoke`; the snapshot was refreshed.

Earlier: **No pending changes.** The record-lake cutover was deployed on 2026-10-22 with change set `record-lake-v0-34-0` (v0.34.0, package sha256 `63b054b87abc5050891ae14fe9c7b8a330d9d5d2a997de5fe5ab8edd78da3a9e`): `*/records/*` create-only in the bucket policy and Get/Put on `*/console/records/*` for the BFF and worker roles. All five journals were converted with scripts/dev/convert_to_record_lake.py (4,385 records; control state 18,955,946 -> about 1,199,000 bytes), and the snapshot was refreshed from the deployed stack.
