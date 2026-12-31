# Standing runs: hosted decisions and priming

A **standing run** is a long-lived run that decides each item a caller sends and learns from the reviews that
come back. It decides for one or more **bindings**: named consumers of some of its outputs at a pinned revision
(a publication, a support inbox, a sales team). Nothing below is specific to one kind of caller; Papyrus is
the first, and [its section](#papyrus-the-first-caller) lists what is Papyrus's own.

## Contract, routes and configuration

Every operation is served under a neutral name and, until every caller has moved, under its older publication
name. Both run the same handler and checks, and each answers in the contract it was asked in.

| Neutral (decision contract) | Older (publication contract) |
|---|---|
| contract `cyclotron-decision/v1` | `cyclotron-publication/v1` |
| `POST /machine/bindings/{binding}/operations` | `POST /machine/publications/{publication}/operations` |
| `GET /machine/bindings/{binding}/commands/{jobId}` | `GET /machine/publications/{publication}/commands/{jobId}` |
| `POST /api/bindings/{binding}/operations`, `GET /api/bindings/{binding}/commands/{jobId}` | `/api/publications/…` and `/publications/…` |
| `POST /api/standing-runs/bootstrap` | `/api/publication-runs/bootstrap`, `/publication-runs/bootstrap` |
| env `CYCLOTRON_STANDING_RUNS`, stack parameter `StandingRuns`, binding key `bindingId` | env `CYCLOTRON_PUBLICATION_TARGETS`, binding key `publicationId` |
| response `bindingId`; a shared decision's projections under `decisions` | `publicationId`; projections under `publications` |
| feedback names `caller` and `reviewer` | feedback names `editor: {site, subject}` |
| doorbell lists `bindings` | doorbell lists `publications` |

`POST /machine/decisions` takes either contract and answers in it, and so do its receipt and its Decision Ready
doorbell. The same request id sent in the other contract is a different request (409 `request_conflict`), not
a replay. A binding route refuses the publication contract and a publication route refuses the decision
contract, so a caller always knows which shape comes back.

The loader reads `CYCLOTRON_STANDING_RUNS` or `CYCLOTRON_PUBLICATION_TARGETS` and refuses both at once. Each
takes its own binding key. The lab stack sets only `CYCLOTRON_STANDING_RUNS`.

Stored rows are never rewritten. New decision jobs are stored under kind `decision`, and those written earlier
keep kind `publication`; every reader accepts both, and a request id replayed across the two names the same
job. A run frozen by the bootstrap records it under `standing_bootstrap` (event kind `standing-bootstrap`) or,
if older, `publication_bootstrap`; both are read. Feedback events keep their stored shape (`publication-machine-feedback`, with
`editor: {site, subject}`) whichever contract the caller spoke.

The Python names follow: `Binding`, `CallerActor`, `DecisionLab`, `EmbeddedDecisionClient`,
`HTTPDecisionClient`, `create_decision_host`, `create_decision_app` (in `publication_lab`) and
`StandingRunConfig` (in `hosted_publications`) are the same classes as their publication names, which stay
until the old names retire.

## Papyrus, the first caller

Papyrus decides relevance for publications, so a Papyrus binding is a publication and its caller is a
Papyrus site. These parts are Papyrus's own and say so:

* **Review source.** A Papyrus editor's review arrives as feedback naming the site (`caller`) and the editor
  (`reviewer`); the publication contract's `editor: {site, subject}` maps onto the same fields.
* **Site credentials.** `VerifiedSiteCredential` and `prospectus_site_credentials.py` verify a credential that
  a Papyrus site forwards; Prospectus is the verifier.
* **Curation route.** `POST /api/lab/publication` belongs to Papyrus and keeps its path.

Papyrus still calls the publication routes and contract. Moving it to the neutral names is step 3 of
[the generalization](general-decision-engine.md); Cyclotron changes nothing for that step.

## How the hosted service is composed

This source change connects the existing publication SDK to the existing hosted
console BFF, durable command queue, original human session authorization, worker,
and native S3 Cyclotron stores. It creates no deployment resources or grants.
Live prediction remains disabled by default. A separate data-only operation applies accepted human priming through the native engine without constructing a provider or running an optimizer. Retrospective review and publishing are not activated by these routes. Training happens apart from them: see [Retraining](#retraining).

An operator supplies trusted publication targets: one existing account UUID, one
existing frozen run UUID, and distinct publication/output/revision bindings. The
run refers to one versioned Cyclotron containing all publication relevance
classifiers and a frozen source item list. Requests must match an existing source
revision exactly. A shared decision is computed across the whole classifier set;
each caller receives only its configured publication output projection. Subsequent
projections reuse native persisted decision state rather than running separate
publication models. Configured publication runs reject legacy console commands
that would operate on a different runtime or apply feedback.

The BFF requires its existing verified session cookie, same-origin CSRF protection
for writes, explicit account pin, and fresh Prospectus account authorization.
The queue contains references only. The worker checks the original session,
frozen run binding, execution fence, and configured publication binding again
before opening state and before provider dispatch. Native S3 ownership and CAS
remain authoritative. The shared batch journal maps to the existing
`shared-batches` storage domain; there is no new IAM prefix or local SQLite store.

`POST /publications/{publication}/operations` accepts the existing
`cyclotron-publication/v1` contract. `decide` returns HTTP 202 with a durable
`jobId`, never a fabricated prediction. The SDK polls the locally derived
same-origin `GET /publications/{publication}/commands/{jobId}` path with redirects
disabled and a bounded deadline. It never repeats the POST. Pending or uncertain
outcomes require reconciliation. Completed responses use the existing native
publication contract. `status` serves a verified completed worker snapshot;
before the first completion it returns 503. `prime` uses the same queue and receipt path described below. Other operations return 503.

## Explicit activation configuration

The existing required `CYCLOTRON_*` host configuration still applies. These
additional ordinary application settings are parsed without creating resources:

* `CYCLOTRON_ALLOW_LIVE`: exactly `true` or `false`, default `false`.
* `CYCLOTRON_STANDING_RUNS`: JSON list of
  `{"accountId":"<existing UUID>","runId":"<existing UUID>","bindings":[{"bindingId":"<name>","outputs":["<classifier>"],"revision":"<reviewed revision>"}]}`.
  The older `CYCLOTRON_PUBLICATION_TARGETS` takes the same list with `publicationId` in place of `bindingId`.
* `CYCLOTRON_PREDICTION_MODEL`: explicit reviewed Jev model identity.
  Frozen run provider and model must match it; automatic run priming is rejected and
  the optimizer is disabled. There is no request cap: hosted publication runs never pass a request limit to the engine. Existing provider credentials are resolved lazily
  inside the authorized worker, not at BFF construction.

No actual account, publication target, model, or budget is selected in this PR.
Nothing here changes infrastructure, deploys a Lambda, installs credentials,
grants account access, or submits real feedback.

## Remaining integration gates

The currently deployed lab artifact lacks these routes and has live providers
disabled. Its existing artifact publisher and a separately authorized deployment
must be confirmed. The signed-challenge login protocol is supported by the source and has been verified through normal Google sign-in. Successful sign-in does not establish a publication target: the selected account must contain the reviewed current classifier revisions, shared Cyclotron and frozen run before any native application. No target, principal or publication mapping is inferred from account display names. The deployed artifact also contains session/telemetry changes absent from current `main`; its owner must reconcile those changes before building a release so the source update preserves existing security behavior.

This composition uses the lab's existing cookie/CSRF authorization. Papyrus's
server-to-server Prospectus credential resolver and product registrations must be
verified against the deployed authority before connecting its clients. This PR
does not accept arbitrary bearer tokens or invent grants to bridge that gap.
Publication canonical corpora and integrated section-fit/selector bindings must
also be verified; Anth.us and Pilobolus currently have no verified live corpus.

The four-publication tests use explicitly synthetic sources, accounts, labels,
and a fake provider. They are evidence for composition, queue behavior, native
shared decisions, and access rejection, not evidence of live relevance quality.
Evaluation answers remain held out from their own baseline. Separately approved genuine human priming examples do not require a prior prediction; they must remain disjoint from operational/evaluation inputs. Native application, retrospective feedback, classification and optimizer training have separate receipts. The subsequent publication-integrated section fit and selector stage
remains Papyrus's responsibility.


## Accepted human priming without provider execution

The existing account-scoped GraphQL `primingCommand(file)` and `primingCommand(accept)` intake validates explicit human labels and optional reasons against selected classifier revisions. Both are pure data operations; on the console session path acceptance alone does not apply examples to an engine (the `prime` operation does). The bearer curation routes accept and then apply in one request (see `decision-contract.md`, "Bearer curation routes"). Unspecified labels stay outside that output's priming import. No prior prediction, synthetic decision or retrospective review is fabricated.

After acceptance, an authenticated same-origin request may submit:

```json
{"contractVersion":"cyclotron-publication/v1","operation":"prime","payload":{"bindingRevision":"<reviewed revision>","listId":"<accepted list>"}}
```

The target must declare an additional trusted `modelIdentity` naming the exact adapter identity the native classifier store will use later. This prevents pure-data initialization from binding the store to a placeholder provider identity. A subsequent live prediction adapter must match it. Missing identity, stale classifier revisions, pending criteria and operational/evaluation item overlap are refused before application.

The BFF freezes a fingerprint of the selected publication outputs' accepted catalog examples, explanations and classifier revisions. Only account/run/job references reach the queue. The worker re-reads that accepted snapshot and invokes native `add_priming_examples` with the original authenticated person as `added_by`. Browser-supplied labels, authority claims and provider objects are not execution inputs. Every native journal initialization/commit checks the original session and command fence; changed binding, revoked authority, changed catalog or uncertain ownership requires reconciliation.

`prime` works with `CYCLOTRON_ALLOW_LIVE=false`. It constructs no provider factory, uses a model that refuses dispatch and a disabled optimizer, and runs only the native data operation. The SDK requires a positive request ceiling on open; the refusing model makes that ceiling incapable of external dispatch. No live-call permission is inferred. Completed receipts expose only selected-output added IDs, `primedExamples` and addition audit, never sibling examples or private text. Same request identity returns the same durable job; a reopened native engine independently treats identical examples as no change. This is applied priming context, not a prediction, retrospective review or optimizer-training receipt.

## Outputs awaiting criteria

A target may declare `pendingOutputs` as a distinct subset of its declared binding outputs. Such an output must not yet have a runnable classifier. Status reports `pending_criteria` with no invented question or prediction; decide and prime refuse it. Active bindings still share the original engine and request. These declarations do not grant cross-account access or create publication/section routing identities. Owner-authorized sharing and a publication's internal section router are separate integration responsibilities.

## Data-only frozen-run bootstrap

An authenticated writer can POST `/publication-runs/bootstrap` before target
configuration exists, with the usual account header, session and same-origin
CSRF protection. The strict payload is:

```json
{"contractVersion":"cyclotron-publication/v1","requestId":"<new UUIDv4>","name":"<run name>","config":{"cyclotron_id":"<existing definition>","cyclotron_definition_revision":1,"item_list_id":"<existing source list>"}}
```

The server requires the current canonical definition and classifier revisions,
then reuses native run normalization inside one catalog transaction. It freezes
item revisions and fingerprints, records the original authenticated person, and
checks fresh original-session authority again at the S3 commit. No client-authored
frozen classifier, provider setting, priming list or account override is accepted.
The response contains the run UUID and frozen configuration fingerprint, without
private classifier text. The run uses the existing `live` data schema required
by command storage; that value grants no dispatch authority. Bootstrap does not
change host `allow_live`, enqueue work, open the native engine or construct a
provider/optimizer. Its structural request ceilings are fixed at one and are not
an authorization to execute.

A request UUID is scoped to the account and bound to the original person and
exact input fingerprint. Identical retries return the same frozen run, including
after catalog advancement or an uncertain successful write. Changed input/person
is refused. CAS conflicts and unknown outcomes require retrying that same request
identity; no second run or automatic provider work is created. Operators must
still verify the intended production owner and configure the resulting reviewed
run/output/model bindings before native priming.

## Standing runs (continuous sources)

A target may declare `"standing": true`. Standing targets have no lifetime request quota, per-day request quota or total unique-item quota. These retired fields are ignored if still present in an older trusted `CYCLOTRON_PUBLICATION_TARGETS` parameter so code and stack configuration can be rolled forward safely. The run id stays fixed. The frozen run is created once with the existing bootstrap (or `freeze_run`) from an operational item list that must hold at least one item; nothing in the run configuration is rewritten afterwards, so queued-actor workspace bindings stay valid.

When the worker handles `decide` for a standing target it first resolves the provider credential, then registers the source and only then reserves a provider request:

* A never-before-seen `{id, values}` is appended to the run's own operational list (as revision 1) and to the run's item table in one console CAS transaction that is fenced by the command claim. Identical values return the existing revision without a write. The same id with different values creates a new immutable revision (revision + 1) and moves the run's item pointer to it. Earlier revisions stay readable by `itemRevision`.
* The id and shape are checked, not their size: the id is printable characters without edge whitespace; `values` is a non-empty plain-JSON object with non-empty keys; every classifier input field (default `text`) is a non-empty string. There is no limit on id length, key count, key length, value size or input length. The classifier set comes from the frozen run, never from the caller.
* An id that already exists in any other item list of the account (priming or evaluation lists) is refused with `source_refused`, so operational and priming items stay disjoint. Unique items are admitted without a run-level count cap. Normal per-item shape validation and the console's physical record/byte budgets still apply (see Capacity).
* The shared decision, cache and fingerprint pinning are the existing engine behavior. An identical re-request (same content, any request id) is served from the persisted shared decision and makes no second model call. Successful responses for standing targets add `"source": {"id", "revision", "fingerprint"}`; use `source.revision` as `itemRevision` for feedback. Each entry in `outputs` carries `criteriaFingerprint`, the sha256 of its exact `question`: a vote recorded under one binding revision still applies under a later one only while the fingerprint is unchanged. For a decision stored before the field existed, compute it from that output's `question`.
* Registration happens before the request reservation. A later provider or storage failure can therefore leave a registered but undecided source; re-sending it is idempotent and the durable receipt remains available for retry/reconciliation.

### Usage and resource protections

Every standing-target provider attempt remains recorded atomically in the shared request ledger, including retries and failures; cached decisions do not create new provider attempts. No hosted publication run, standing or not, passes a request quota to the engine, and there are no lifetime, daily or item quotas. `requestCeiling` and `maxItems` are not target fields: a `CYCLOTRON_PUBLICATION_TARGETS` value that still contains either is rejected at startup as an invalid target configuration.

### Capacity

The console catalog and the shared-batch ledger are each a single S3 journal object with no record, byte or commit budget: there is no `max_records`, `max_bytes` or `max_commits`, and no `CYCLOTRON_MAX_BYTES`. Completed job results, raw replies and runtime events live in write-once record lakes beside the journals, also with no per-record byte budget and no skip or collision count. Usage is not reset or replenished by the calendar.

## Retraining

A standing run retrains itself in the cloud, from nothing but its editors' votes (`retraining.py`). The lab ships with the scheduled check disabled, so nothing starts by itself there, and until a retrained version is adopted its live decisions use the question text only (read from the live stores on 2026-12-28).

**When.** Every 15 minutes the worker reads the votes that arrived since it last looked (`retraining-check`). Each vote is worth what it can teach (`retrain_trigger.py`): nothing when it agrees with the live decision; more for a confident mistake; more again with an explanation. A site is due when that evidence meets its requirement, or when accuracy on its new votes is confidently below what its version claimed. A retrain that gained little raises the requirement and one that gained a lot lowers it. A changed vote counts again. Votes teach only their own site. A vote on an item decided before decisions were filed by item finds its decision in the run's job records: the check walks them once, across as many checks as it takes, and no task starts until the walk has finished.

**Learning.** A due run starts one Fargate task, because the job grows with votes and has no business inside a Lambda's time limit. It learns in a store on its own disk (`iteration_learning.py`), so the run keeps deciding throughout. Each due site gets every technique: GPT 6 Luna improves its rubric and decision elements, its votes become few-shot examples, and its classifier and calibration are fitted with the decision model. The decision model stays the run's own; Luna only learns.

**Acceptance.** A quarter of a site's votes, chosen by item identity, is hidden from the optimizer and the first fit. Old and new are compared on them (`iteration_acceptance.py`): below 200 votes a site accepts unless the new version is significantly worse (paired sign test, p < 0.05); from 200 it must be significantly better. An accepted site is then fitted on all its votes. Any other site with votes is checked on its own votes and can veto: a site's new elements change what its siblings see. Sibling classifiers are refitted for the same reason.

**The optimizer's input is bounded.** The optimizer sees the training votes in one request, and OpenAI refuses `gpt-6-luna` requests over 922,000 input tokens or a 10 MiB message. When the votes would not fit (`OpenAIOptimizer.briefing_chars`), the briefing keeps a reproducible subset: records in hash order of their ids, taken in turn from each label so a rare label survives, and says so in `evidence_selection` (policy, total, included, budget). Nothing is dropped from fitting or acceptance; only what the optimizer reads is sampled. A failed optimizer request prints `retraining_optimizer_failed` (error type, provider error code, status, model; never the message) to the task's log.

**A task cannot go quiet.** Every optimizer request is awaited through the asynchronous client, so the event loop stays free, under a wall-clock deadline of 20 minutes (`OPTIMIZER_DEADLINE_SECONDS`); the HTTP client's own timeout limits only each wait for bytes, so it does not end a request that is answered slowly or never. A request past its deadline fails like any other: `retraining_optimizer_failed` with error type `TimeoutError`. Each request also prints `retraining_optimizer_request` (characters sent) and `retraining_optimizer_response` (latency, usage), so a task that goes quiet shows which request it is waiting on. The whole task has a deadline of 4 hours (`RUN_SECONDS`), kept by a thread so that it holds even when the work is stuck in a call that never returns: at the deadline, or on any error, the task adds a `failed` entry with the error type to the run's history, prints `retraining_failed`, and (at the deadline) exits with status 1. The back-off is unchanged: `started` stays set, and the next start counts the failure.

**Going live.** The task stores the iteration, content-addressed, and queues one data-only job in the run's own queue (`iteration_transfer.py`). The worker adopts it with no model call: the record carries each fitted version and the answers it was fitted on. It takes its place in FIFO order and is refused if another iteration was adopted first; one that cannot finish ends with a failed receipt and the live versions unchanged, so it never holds the queue. A voted item that became an example can still be decided: the context leaves a target out of its own examples. Reading `retraining-<run>` in the optimizer domain shows the state: votes, requirement, current iteration and each round's report.

**Failure.** A task that dies leaves the live store untouched. The next check starts another, spaced further apart after each failure (15 minutes, doubling, never more than a day, so a fix that has been released is picked up within a day instead of waiting out the doubling). A hung model call fails the task after two minutes.

**OpenAI authentication.** The retraining task reaches OpenAI in exactly one of two modes, chosen by `OPENAI_AUTH_MODE` on its task definition (stack parameter `OpenAIAuthMode`). There is no fallback: a failure in the chosen mode raises an error that names the mode (`provider_auth_unavailable`, or `provider_key_unavailable` for a stored key), and the other mode is never tried.

* `stored_key` (the default): reads the secret `cyclotron/providers/openai-optimizer`, as before.
* `workload_identity`: no stored key. The OpenAI SDK (`openai>=2.54`) calls `get_token`, which asks the **regional** STS endpoint for `GetWebIdentityToken` (audience `https://api.openai.com/v1`, ES384, 300 seconds) for the task role, and OpenAI exchanges that token for a short-lived access token. It needs `OPENAI_IDENTITY_PROVIDER_ID` and `OPENAI_SERVICE_ACCOUNT_ID` (stack parameters `OpenAIIdentityProviderId`, `OpenAIServiceAccountId`; identifiers, not secrets) and optionally `OPENAI_AUDIENCE`. The task role holds `sts:GetWebIdentityToken` only for that audience and at most 300 seconds. Once per AWS account, `aws iam enable-outbound-web-identity-federation` must have run, and an OpenAI organization admin must create the workload identity provider (issuer from that command, audience above) and map the role ARN `arn:aws:iam::<account>:role/cyclotron-retraining-task` to a project service account.

To switch: deploy the stack with `OpenAIAuthMode=workload_identity` and the two ids in the same change set (`infra/lab/README.md`). To go back, deploy `OpenAIAuthMode=stored_key`. The task checks its configuration and mints one token before the optimizer starts, so a mistake fails the task at once.

## Machine access (service principals)

`POST /machine/publications/{publication}/operations` and `GET /machine/publications/{publication}/commands/{jobId}` exist alongside the unchanged human routes. They are meant for an API Gateway route with `AWS_IAM` authorization. The handler never trusts headers for identity: it reads `requestContext.authorizer.iam.userArn` from the gateway event, requires an assumed-role ARN, converts it to its role ARN and requires an exact match in `CYCLOTRON_MACHINE_PRINCIPALS` (a JSON list of exact `arn:aws:iam::<12 digits>:role/<name>` values; wildcards, paths, users and patterns are rejected at startup). Without that context every call returns 403.

Account and run come only from the matched target: `X-Cyclotron-Account` must equal a configured target's account and the publication must be a `standing` binding of it, otherwise 403. Callers cannot name a run. A machine can only `decide`, `status`, `report` and `feedback` for that target. It cannot prime, bootstrap, open or change settings, grant, read other targets or use human routes.

Request body (all operations): `{"contractVersion":"cyclotron-publication/v1","operation":"decide|status|report|feedback","requestId":"<at least 8 chars [A-Za-z0-9._:-]>","payload":{...}}`. `requestId` is required for `decide` and `feedback` and forbidden for `status` and `report`.

* `decide`: payload `{"bindingRevision","item":{"id","values"}}`. Returns 202 with the publication envelope plus `jobId` and `status`. The same `requestId` with the same content returns the same durable job; with different content 409 `request_conflict`. A busy run never refuses a `decide`: it is accepted and queued, and runs after the jobs ahead of it (one job per run at a time, in acceptance order). While it waits, its receipt is 202 with `queued: true` and `queuePosition` (jobs ahead). Only a 503 with `Retry-After` means the job may not have been recorded; retry the same `requestId`. Use a new `requestId` to retry after a terminal refusal. Live prediction disabled returns 503.
* A claimed decision always ends with a receipt: an error after the claim gives a failed `source_refused` receipt naming the error's class only, and a claim whose worker ended without any receipt is ended as failed by the scheduled sweep once it is older than the worker's timeout plus a clock margin. Either way the next item in the run is decided. Sending the same item again with a new `requestId` costs no second provider call when its shared request had already settled.
* **Strikes.** An item whose decision fails is tried again when it is sent again, until it has three strikes; then it needs an operator (`command_recovery retry-failed`). Only a failure about the decision counts as a strike: an unusable reply, a validation error, a refusal of the request itself (HTTP 400 or 422). A failure of the provider's account does not: payment required (402), bad or expired key (401, 403), quota or rate limit (429), any 5xx, a timeout or a lost connection. Those are recorded on the request (`account_level`), logged as `decision_provider_failed <class> status=<n> account_level=true` (class and status only), and the next send tries again. Nothing else stops them from repeating: a standing outage shows as that line on every decision, and the run's request budget still applies. A request that failed before strikes were kept counts every earlier attempt.
* Poll `GET .../commands/{jobId}`: 202 while pending or running; 200 with the native publication response when completed; refusals include 503 `provider_key_unavailable`, and 409 `source_refused` (also returned when an earlier attempt at the same item and context failed and the shared request needs an operator retry; no provider call is made and the job ends `failed` with this receipt), each with `code` and a non-secret `message`; any other terminal failure is 409 `reconciliation_required`.
* `status`: payload `{}`; returns the newest verified snapshot (200) or 503 before the first completed decision.
* `report`: payload `{}`, no `requestId`. Read-only, with no provider call; it answers 200 even before the first decision (`status` answers 503), and each section says why it is empty. `outputs` holds only this binding's outputs, each with `classifier` (revision, question, `criteriaFingerprint`, rubric, classes), `learning` (`state`, `reason`, `next`, `rounds`, `version`, `refits`, `lastChange`, `asOf`, `unavailableReason`), `agreementWithEditors` (`votes`, `compared`, `agreed`, plus `byClassifierRevision` and `byDay`), `heldOut` (`accuracy`, `reason`), `counts` (`labels`, `reviewedDecisions`, `primedExamples`, `decisionsAwaitingReview`) and `model` (`features`, `weights`, `reason`). Agreement is not accuracy, because editors choose what they vote on. Votes count once per item revision (the latest), only those recorded on this run. A vote is `compared` only when a decision was filed for its item revision; the worker files them from this release on, so earlier votes count but are not compared. `learning.state` is `waiting` until a retraining round has included the output, and `active` after that. `heldOut.accuracy` is still always null for standing runs. The read grows with the number of votes.
* `feedback`: payload `{"bindingRevision","itemId","itemRevision","output","label","comment"?,"editor":{"site","subject"}}`. Handled synchronously (no queue, provider or optimizer). It stores one catalog human label for that classifier revision and item revision, and a `publication-machine-feedback` run event holding the machine role, session name and asserted editor, in one transaction. Idempotent by `requestId`; reusing it with a different label or output is 409. `output` must belong to the binding (403), the item must have been submitted to this run (409) and the label must be one of the classifier's labels (409). Returns 200 `{status:"recorded", recordedAs:"human-label", asserted:{machine,editor}, ...}`.

**Authority claim.** A machine caller asserts, on behalf of its trusted Papyrus site service, that a named editor made this decision. Cyclotron verifies the caller's role but not the editor. The label is recorded like any human label, with the assertion stored as provenance, and is latest-wins per classifier revision and item revision like a console vote. It does not train or optimize anything by itself.

The queued authority is a `MachineActor` (kind `machine`) bound to the target's account and run and to the workspace binding. The worker re-checks, before opening state and before each side effect, that the principal is still configured, that the target is still a configured standing run and that the binding is unchanged. Revocation stops queued work.

### Which side holds which statement

HTTP APIs cannot carry a resource policy, so a principal in another AWS account cannot be authorized by this API alone. The caller therefore assumes a role in the Cyclotron account:

* Cyclotron account: `MachineInvokerRole` (trust: the single caller role ARN, parameter `MachineCallerRoleArn`; permission: `execute-api:Invoke` on the machine binding, publication and decision routes of this API only). `CYCLOTRON_MACHINE_PRINCIPALS` lists this invoker role ARN.
* Caller account: the caller role's identity policy allows `sts:AssumeRole` on that invoker role ARN only, then signs requests (service `execute-api`, region `us-east-1`) with the returned credentials and a fixed role session name that identifies the service.
* API Gateway: route `ANY /machine/{proxy+}` with `AWS_IAM`; the default proxy route is unchanged.

## Provider credential

The worker reads the provider key lazily at first provider use from AWS Secrets Manager secret `cyclotron/providers/openai` in the deployment account and region, as a plaintext string or `{"api_key": "..."}`. The value is cached for the warm container, handed to the Jev adapter as an explicit constructor argument (`JevAdapter.from_environment(api_key=...)`, no environment mutation, no dotenv), and never logged or placed in configuration. A missing, empty or unreadable secret fails the command before any state registration or request reservation with `provider_key_unavailable` (HTTP 503), and nothing is consumed. The worker role holds `secretsmanager:GetSecretValue` on only `arn:aws:secretsmanager:<region>:<account>:secret:cyclotron/providers/openai-??????`; the BFF role has no grant. Create the secret with the default Secrets Manager key (a customer-managed key would additionally need `kms:Decrypt` for the worker). Rotation takes effect on the next cold start.


## A binding's own context field (PPY-2a8d9a)

A binding may declare `"contextField": "<item field>"` in `StandingRuns` (for example `"context_<bindingId>"`). The item then carries that field in its `values` beside the common `text`, and only this binding's classifiers read it.

* **Scoped, not shared.** In the one combined request the field leaves the shared `state.target` and appears as `state.classifiers[<id>].context` for the classifiers of that binding; the decision question tells that classifier to treat it as evidence. No other binding's classifier sees it. An item may carry only the context fields of the bindings it is decided for (400 otherwise).
* **No context, same request.** An item without the field makes exactly the request it made before: same fingerprint, same cache.
* **Not part of identity.** The field is binding configuration, like the sibling policy: it is not in the classifier configuration or the definition fingerprint, so no store refuses to open and no stored configuration changes.
* **New binding revision.** Adding `contextField` changes what the binding accepts, so its `revision` moves in `StandingRuns` and the caller's `bindingRevision` moves with it (a caller on the old revision gets 409 `publication binding changed`).
* **Votes and retraining.** A vote stays valid while the criteria fingerprint (the sha256 of the output's exact `question`) is unchanged; the question is not touched, so every existing vote carries over. Stored items and examples have no context field, so retraining reads the same requests as before. Only decisions made on items that carry context differ.
