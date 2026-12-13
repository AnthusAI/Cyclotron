# Pending lab stack changes

Reviewed, committed, not yet deployed. `scripts/dev/check_lab_template.sh` and
`tests/lab_template_test.py` prove that `template.yaml` equals
`deployed-template.snapshot.json` plus exactly the add and remove operations in
`pending-changes.json`, and nothing else. A remove names an existing mapping key
(no value, no list items); replace and overwrite remain refused. After a deploy is executed, refresh the
snapshot (`aws cloudformation get-template --template-stage Original`), empty
`operations`, and empty this list.

Code only, for the retraining failure of 2026-12-12 and 12-13 (`optimizer request failed`): the optimizer briefing was uncapped, and the `shipped-relevance` output (2,613 votes, about 28M characters) exceeded OpenAI's 922,000-token and 10 MiB limits for `gpt-6-luna`, so every retrain failed with `context_length_exceeded` (HTTP 400). The briefing is now cut to the provider's budget with a recorded, reproducible selection, and the task log prints `retraining_optimizer_failed` with the error type and code. It needs no template operation; the deploy is the code package (`CYCLOTRON_PACKAGE_KEY` on the worker and the retraining task definition).

Pending for PPY-617f75 (OpenAI workload identity federation for the retraining task, alongside stored keys). Nothing changes until `OpenAIAuthMode` is set to `workload_identity`: the default is `stored_key`, the mode the task runs in today.

- `/Resources/RetrainingTaskRole/Properties/Policies/0/PolicyDocument/Statement/-`: `sts:GetWebIdentityToken` for the task role only, on `*`, under `ForAllValues:StringEquals sts:IdentityTokenAudience = https://api.openai.com/v1` and `NumericLessThanEquals sts:DurationSeconds = 300`. It is inert until `aws iam enable-outbound-web-identity-federation` has been run once in the account.
- `/Parameters/OpenAIAuthMode` (default `stored_key`, allowed `stored_key` or `workload_identity`), `/Parameters/OpenAIIdentityProviderId` and `/Parameters/OpenAIServiceAccountId` (default empty): the per-workload choice. They are identifiers, not secrets.
- `/Resources/RetrainingTaskDefinition/Properties/ContainerDefinitions/0/Environment/-` (three entries): `OPENAI_AUTH_MODE`, `OPENAI_IDENTITY_PROVIDER_ID`, `OPENAI_SERVICE_ACCOUNT_ID`, from those parameters.

The `cyclotron/providers/openai-optimizer` grant the deployed role already holds (deployed 2026-12-05) is in both the template and the snapshot, so there is no drift left to resolve there.

Before this: no pending template changes. Code plus a `StandingRuns` parameter change are pending for PPY-2a8d9a: per-binding `contextField` (docs/standing-runs.md). It needs no template operation; the deploy is the code package and a `StandingRuns` value with each context-reading binding's `contextField` added and its `revision` moved, in one change set.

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
