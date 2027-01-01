# One M1 session: release, deploy, freeze, export, read failures

A draft plan. Nothing in it has been run. It covers `develop` at `113e8a5` against `main` at `89ecda5`.
The session ends with a frozen held-out set, an export of the run, and a reason for the failing live jobs.
It runs no retrain and no paid replay.

## What the owner does

Claude does everything else through Remote Control on the M1.

1. **Start.** Sign in with the thumbprint (`aws sso login --profile cyclotron-production`) when Claude asks.
2. **One reply, a few minutes later.** After the read-only preflight, Claude shows last month's AWS cost and any surprise.
   Type the reply below in the Remote Control thread itself; an approval relayed from elsewhere does not count there.
3. **One click, any time after the deploy.** Confirm the subscription in the email from AWS Notifications.

The reply, with the two values filled in:

> Alert email: ___. Monthly budget: $___ (suggested 100).
> I approve: merging the deploy record (PR 272); releasing develop to main; uploading the package; creating the change set,
> and executing it if it changes only what step 4 of the runbook lists (otherwise stop and ask); activating the `Product`
> cost allocation tag; one freeze of the held-out set with the default rule (share 0.2, all recorders, items of 300
> characters or more), knowing it cannot be undone; and a read-only export of the run to this Mac.

Approving the change set in advance departs from the deploy runbook in `infra/lab/README.md`, which asks for approval of
the change set itself. Leave out "and executing it ..." to review it instead, at the cost of one more visit.

A second thumbprint may be needed if the sign-in expires. If the `Product` tag can only be activated from a separate
billing (payer) account, that is a second thing only the owner can do.

**Suggested budget: $100.** This is a guess, not a measurement. AWS should cost roughly $20 to $60 a month for about
560 jobs a day on 3 GB functions, a once-a-minute sweep and S3 requests. At $100 the 50 percent email is the early
warning. If last month's actual is above $50, use twice the actual. The budget counts AWS only: TypeSafe and OpenAI
spend is not in it.

## Steps

Names: account `682849160744`, region `us-east-1`, profile `cyclotron-production`, stack `cyclotron-console`,
`ASSETS=cdk-hnb659fds-assets-682849160744-us-east-1`, `BOOKS=cyclotron-console-books-682849160744-us-east-1`.

### 0. Preflight

1. Merge the deploy record. PR 272 records what is live (package `10d26e18…`, task revision 19) and conflicts with
   `develop`. Merge `develop` into its branch and resolve: keep its snapshot and its package key in `template.yaml`;
   drop its three already-deployed `Environment` operations from `pending-changes.json`, `pending-changes.md` and
   `REVIEWED_PENDING_PATHS`; keep every newer pending operation. Needs no AWS and can be prepared beforehand.
2. `scripts/dev/check_lab_template.sh` and `check_lab_template.sh --live` both match. Any live drift stops the session.
3. Save the rollback material outside the repository: the live template (`aws cloudformation get-template
   --template-stage Original`), the stack's parameters (`describe-stacks`) and both functions' `CodeSha256`.
4. Read, and report to the owner: messages in `cyclotron-console-commands-dlq` (any will fire the new alarm at once);
   last month's cost for `Product=cyclotron` from Cost Explorer; whether that cost allocation tag is active.
5. From the `StandingRuns` parameter, take the account id and run id of the run that holds the three sites.

### 1. Read why live jobs fail (read only, before anything changes)

Do this first: the logs are the "before" picture, and they only go back 14 days.

```bash
aws logs start-query --log-group-name /aws/lambda/cyclotron-console-worker \
  --start-time $(date -v-14d +%s) --end-time $(date +%s) --query-string \
  'parse @message /(?<kind>delivery_failed|decision_refused code=\S+|decision_failed_after_claim \S+|decision_stopped[a-z_]*|decision_reservation_failed|decision_receipt_failed|Task timed out)/ | filter ispresent(kind) | stats count(*) by kind'

python -m decision_flywheel.command_recovery retry-failed --profile cyclotron-production \
  --expect-aws-account 682849160744 --books-bucket $BOOKS --cyclotron-account <account id> --run <run id> \
  --reason "read only"
```

The second command is a dry run as written. Never add `--apply`. Open a few log lines of the largest kind for the
exception classes and code locations, and file a Kanbus issue with counts and cause. The 12 percent figure is from
2026-12-28; report the current rate.

Check: the counts account for most failed jobs. If they do not, say so rather than naming a cause. Rollback: none needed.

### 2. Release

`scripts/dev/release_to_main.sh` (runs `make check`, pushes `main`, waits for the version commit, merges it back).

Check: a new version and tag on `main`, and `develop` contains it. Rollback: none needed for the live service, since a
release deploys nothing. A bad release is fixed by the next one; `main` is not rewritten.

### 3. Build and upload

`scripts/dev/build_lab_package.sh <released commit>`, then:

```bash
aws s3api put-object --bucket $ASSETS --key cyclotron-console/backend/<sha256> \
  --body build/lab/lab.zip --if-none-match '*'
```

Check: `head-object` finds it, and the live package object is still there. Rollback: an unused object affects nothing.

### 4. Change set, then deploy

Set the new key in `template.yaml` in all three places (`S3Key` of `BffFunction` and `WorkerFunction`,
`CYCLOTRON_PACKAGE_KEY`). The offline template check should now differ only there. Create the change set with
`aws cloudformation create-change-set` (not `sam deploy`, which drops the stack tag): `--template-body
file://infra/lab/template.yaml` (46 KB, under the 51,200 byte limit), `--capabilities CAPABILITY_NAMED_IAM`,
`--tags Key=Product,Value=cyclotron`, `UsePreviousValue=true` for every existing parameter, the two values for
`AlertEmail` and `MonthlyBudgetDollars`, and no `CanaryBindingId`.

The only acceptable changes:

| Change | Resources |
|---|---|
| Add | `StuckRunTopicEmailSubscription`, `CommandDeadLetterAlarm`, `WorkerErrorsAlarm`, `ConsoleApiServerErrorsAlarm`, `MonthlyBudget` |
| Modify | the three log groups (retention 14 to 90); `BffFunction` and `WorkerFunction` (code) |
| Replace | `RetrainingTaskDefinition` only (a new revision) |
| Modify, dependents only | API body, schedule targets, permission source ARNs, `WorkerRole` policy |

Stop on anything else, above all a removal, another replacement, or a change to `RetrainingCheckSchedule` state.
Canary resources must be absent.

Check after executing: `UPDATE_COMPLETE`; both `CodeSha256` equal the zip; `/graphql` answers 401 and `/machine/...` 403;
`RetrainingCheckSchedule` still `DISABLED`; one real job completes; the four alarms exist and none is unexplained in
`ALARM`. After the email is confirmed, `aws cloudwatch set-alarm-state --alarm-name <WorkerErrorsAlarm> --state-value
ALARM --state-reason "delivery test"` must produce an email; the alarm corrects itself.

Rollback (a second change set, which needs the owner's yes):

- Bad code: put the previous key from step 0 back in the three places. The alarms and budget stay.
- Bad template change: deploy the template and parameters saved in step 0. This also returns retention to 14 days, which
  deletes older logs.

Then activate the `Product` cost allocation tag if it is not active (rollback: set it inactive), and record the deploy:
refresh the snapshot, empty the pending operations, `check_lab_template.sh --live`, in a PR. The canary stays pending in
effect, since `CanaryBindingId` is empty; say so in the note.

### 5. Freeze the held-out set, once

**This cannot be undone.** No action removes or replaces a set; a second freeze of the same output is refused, and
`extend-held-out` only adds.

```bash
aws ecs run-task --cluster cyclotron-retraining --task-definition cyclotron-retraining --launch-type FARGATE \
  --network-configuration 'awsvpcConfiguration={subnets=[<RetrainingSubnets>],assignPublicIp=ENABLED}' \
  --overrides '{"containerOverrides":[{"name":"retraining","environment":[
    {"name":"CYCLOTRON_RETRAIN_ACCOUNT","value":"<account id>"},
    {"name":"CYCLOTRON_RETRAIN_RUN","value":"<run id>"},
    {"name":"CYCLOTRON_RETRAIN_ACTION","value":"freeze-held-out"}]}]}'
```

Before running, confirm the run's task is the new revision and no retraining task is running. It calls no model; the
cost is a short Fargate task.

Check: exit code 0 and a `retraining_held_out` line in `/ecs/cyclotron-retraining` listing every output with votes, with item,
label and recorder counts. Report any label with fewer than 10 items. Items under 300 characters are not in the set
(about half of the Machines on Machines votes on 2026-12-24), so its score speaks for longer items only.

Rollback: none. After the freeze, do not retrain on a package older than this release: it would learn from the set.

### 6. Export for offline replay (read only)

In a virtualenv with the project, `boto3` and `numpy`:

```bash
AWS_PROFILE=cyclotron-production python scripts/export_run_for_replay.py \
  --account <account id> --run <run id> --directory ~/cyclotron-exports/<date>
```

Check: the summary's vote counts agree with the freeze log, and the export contains the held-out set. It holds article
text and editors' comments, so it stays outside the repository and is not uploaded anywhere. Rollback: delete the
directory.

The session ends here.

## Needs its own yes, later

- **First offline replay (paid).** With ceilings of 12,000 decision, 200 optimizer and 20 embedding calls, expect
  roughly $5 of TypeSafe calls at the size measured on live jobs (more if requests run larger) plus a few dollars of
  OpenAI at most. The replay ignores the dollar cap, so the call ceilings are the only limit. Copy the task definition's
  `CYCLOTRON_RETRAIN_*` settings, and add `--rubric-only-baseline` (one extra call per held-out vote). Repeats answered
  from the cache are free. See `docs/offline-replay.md`.
- **The retrain.** On hold until this session is done. It adopts on a pass, so it needs its own approval, and the stop
  rules in draft PR 276 still need the owner's thresholds. With this release the $10 cap covers all providers.
- **The canary.** Needs a run of its own in the lab and a second deploy with `CanaryBindingId`
  (`infra/lab/pending-changes.md`).
