# Offline replay: try a retrain candidate without a hosted run

A retrain can be rehearsed on a copy of a run's votes. The replay runs the same
learn-and-accept code as the hosted retrain task and writes the same report. It
adopts nothing.

A candidate is the code in your checkout together with any `CYCLOTRON_RETRAIN_*`
settings you pass.

## 1. Export the run

Run this where the AWS CLI is signed in. It only reads: the S3 client it builds
refuses every operation that writes.

```bash
AWS_PROFILE=cyclotron-production python scripts/export_run_for_replay.py \
    --account <account scope id> --run <run id> --directory <export directory>
```

The export holds the votes, item texts, saved live decisions, rubrics and live
versions, including article text and editors' comments. Keep it outside the
repository.

## 2. Replay it

```bash
python scripts/replay_retrain.py \
    --export <export directory> --output <report directory> --cache <cache directory> \
    --setting CYCLOTRON_RETRAIN_TOGETHER=1 --setting CYCLOTRON_RETRAIN_OPTIMIZER_TRIALS=0 \
    --maximum-paid-decision-calls 12000 --maximum-paid-optimizer-calls 200 --maximum-paid-embedding-calls 20
```

`report.json` is the entry the hosted task would add to the run's history, with
`adoption` set to `report-only`. `candidate.json` is the record it would have
adopted, when the candidate passed.

Without the `--setting` options the replay uses the code's defaults, which are
not necessarily what the deployed task uses. Copy the task definition's settings
to reproduce it.

## Is the machine better than a rubric alone?

Add `--rubric-only-baseline` to also decide each frozen held-out vote with the
decision model, the output's question and its written rubric only: no examples,
no decision elements and no fitted classifier. Each output's `heldOut` in the
report then has a `rubricOnly` row and a `majority` row (always answering the
most common label) beside `incoming` and `candidate`, each with a count, the
agreement and a 95% interval. The run needs a frozen held-out set before it is
exported. The baseline adds one decision call per held-out vote.

## What it costs

Every paid answer is kept in the cache directory under its exact request.
Repeating a replay makes no model call and needs no credential, and a changed
candidate pays only for the requests it changes. The ceilings of paid calls are
all zero unless given. A replay that needs a call it may not make stops and
writes no report. The first replay of a real export is a paid run, so it needs
the same approval as any other.

## Where it differs from the hosted task

- Every vote counts as new, so an output is taught whenever its votes disagree
  with its saved live decisions. `--keep-recorded-memory` counts only the votes
  the run has not yet learned from.
- The report's `spend` is what the retrain's cost meter counted, which includes
  optimizer and embedding answers that came from the cache. `replay.paidCalls`
  says what this replay actually paid for.
- The estimated cost cap and the task's time limit are not applied. The paid
  call ceilings take their place.
- A candidate that sends the current time to the model
  (`current_datetime`) asks new requests every time, so its repeats are not free.
