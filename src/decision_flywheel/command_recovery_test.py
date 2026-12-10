"""The operator reconcile command ends a wedged claimed command safely, audited, and never guesses."""

import json
from uuid import uuid4

import pytest

from .command_recovery import main, open_store, purge_matching
from .s3_console_storage import insert
from .s3_journal_test import ConditionalS3
from .storage_errors import CommandNotReady

ITEM = {"publication": "anth-us", "bindingRevision": "1", "item": {"id": "hn-1"}}
REASON = "wrong provider key; no prediction produced"


def wedged(client=None):
    client = client or ConditionalS3()
    s = open_store(client, "synthetic-bucket", "111111111111", "account-a")
    s.initialize()
    run = s.create_run("Live", "live", {})
    job = s.command(run["id"], "req-1", "publication", ITEM)
    owner = str(uuid4())
    claimed = s.claim_command(owner=owner, job_id=job["id"])
    return client, s, run, job, owner, claimed["claim_fence"]


def reconcile(s, job, owner, fence, **changes):
    args = dict(owner=owner, fence=fence, status="failed", reason=REASON, operator="arn:aws:iam::1:user/op", apply=True)
    return s.reconcile_command(job["id"], **{**args, **changes})


def test_dry_run_checks_everything_and_writes_nothing():
    _, s, run, job, owner, fence = wedged()
    before = s.journal.read().revision
    audit = reconcile(s, job, owner, fence, apply=False)["reconciliation"]
    assert audit["to"] == "failed" and audit["reason"] == REASON
    assert s.journal.read().revision == before and s.command_recovery(job["id"])["status"] == "running"


def test_apply_ends_the_job_with_an_audit_record_and_unblocks_the_run():
    _, s, run, job, owner, fence = wedged()
    queued = s.command(run["id"], "req-2", "publication", ITEM)  # accepted, never refused, but it cannot start yet
    assert queued["status"] == "pending"
    with pytest.raises(CommandNotReady):
        s.claim_command(owner=str(uuid4()), job_id=queued["id"])
    reconcile(s, job, owner, fence)
    assert s.queue_state(queued["id"])["ready"]
    done = next(j for j in s.jobs(run["id"]) if j["id"] == job["id"])
    audit = done["result"]["reconciliation"]
    assert done["status"] == "failed"
    assert audit["operator"] == "arn:aws:iam::1:user/op" and audit["reason"] == REASON and audit["at"]
    assert (audit["owner"], audit["fence"], audit["from"], audit["to"]) == (owner, fence, "running", "failed")
    assert s.command(run["id"], "req-2", "publication", ITEM)["status"] == "pending"


def test_a_different_owner_or_fence_is_refused():
    _, s, run, job, owner, fence = wedged()
    with pytest.raises(ValueError, match="owner and fence"):
        reconcile(s, job, str(uuid4()), fence)
    with pytest.raises(ValueError, match="owner and fence"):
        reconcile(s, job, owner, fence + 1)
    assert s.command_recovery(job["id"])["status"] == "running"


def test_only_a_running_job_can_be_reconciled_and_only_once():
    _, s, run, job, owner, fence = wedged()
    reconcile(s, job, owner, fence)
    with pytest.raises(ValueError, match="running"):
        reconcile(s, job, owner, fence)
    with pytest.raises(ValueError, match="unknown"):
        s.reconcile_command(str(uuid4()), owner=owner, fence=fence, status="failed", reason=REASON, operator="op")


def test_bad_target_or_missing_reason_is_refused():
    _, s, run, job, owner, fence = wedged()
    with pytest.raises(ValueError):
        reconcile(s, job, owner, fence, status="completed")
    with pytest.raises(ValueError):
        reconcile(s, job, owner, fence, reason="x")
    with pytest.raises(ValueError):
        reconcile(s, job, owner, fence, operator="")


@pytest.mark.parametrize("evidence", ["prediction", "retained", "event"])
def test_recorded_evidence_of_a_provider_outcome_refuses_even_a_dry_run(evidence):
    _, s, run, job, owner, fence = wedged()
    rows = {
        "prediction": ("web_items", dict(id="hn-1", run_id=run["id"], payload="{}", prediction="{}", reviewed=0)),
        "retained": ("item_predictions", dict(run_id=run["id"], list_id="l", item_id="hn-1", item_revision=1, payload="{}")),
        "event": ("web_events", dict(sequence=0, run_id=run["id"], source_id="s", payload=json.dumps({"job": job["id"]}))),
    }
    table, row = rows[evidence]
    if evidence == "retained":
        s.save_item_list("l", "L")
        s.upsert_list_items("l", [{"id": "hn-1", "occurred_at": "2026-01-01", "values": {"text": "x"}}])
    s._mutate(lambda value: insert(value, table, row))
    for apply in (False, True):
        with pytest.raises(ValueError, match="provider outcome may exist"):
            reconcile(s, job, owner, fence, apply=apply)
    assert s.command_recovery(job["id"])["status"] == "running"


def test_a_job_with_a_recorded_result_is_refused():
    _, s, run, job, owner, fence = wedged()

    def put(value):
        next(r for r in value["snapshot"]["tables"]["web_jobs"] if r["id"] == job["id"])["result"] = json.dumps({"response": 1})

    s._mutate(put)
    with pytest.raises(ValueError, match="recorded result"):
        reconcile(s, job, owner, fence)


class Queue:
    def __init__(self, jobs):
        self.messages = {f"h{i}": json.dumps({"jobId": j}) for i, j in enumerate(jobs)}
        self.held, self.deleted = set(), []

    def receive_message(self, QueueUrl, **kw):
        fresh = [h for h in self.messages if h not in self.held and h not in self.deleted][:10]
        self.held.update(fresh)
        return {"Messages": [{"ReceiptHandle": h, "Body": self.messages[h]} for h in fresh]}

    def change_message_visibility(self, QueueUrl, ReceiptHandle, VisibilityTimeout):
        self.held.discard(ReceiptHandle)

    def delete_message(self, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)


def test_dead_letter_purge_deletes_only_the_matching_message_and_only_when_applied():
    q = Queue(["other", "job-1", "another"])
    assert purge_matching(q, "url", "job-1", apply=False) == 1 and q.deleted == []
    q.held.clear()
    assert purge_matching(q, "url", "job-1", apply=True) == 1 and q.deleted == ["h1"]


class Session:
    def __init__(self, client, account="111111111111", queue=None):
        self.client_, self.account, self.queue = client, account, queue

    def client(self, name, **kw):
        if name == "sts":
            return type(
                "Sts", (), {"get_caller_identity": lambda _: {"Account": self.account, "Arn": "arn:aws:iam::1:user/op"}}
            )()
        return {"s3": self.client_, "sqs": self.queue}[name]


def cli(job, owner, fence, session, *extra):
    return main(
        [
            "reconcile",
            "--expect-aws-account",
            "111111111111",
            "--books-bucket",
            "synthetic-bucket",
            "--cyclotron-account",
            "account-a",
            "--job",
            job["id"],
            "--owner",
            owner,
            "--fence",
            str(fence),
            "--as",
            "failed",
            "--reason",
            REASON,
            "--dlq-url",
            "q",
            *extra,
        ],
        session=session,
    )


def test_cli_defaults_to_dry_run_then_applies_and_purges(capsys):
    client, s, run, job, owner, fence = wedged()
    queue = Queue([job["id"], "unrelated"])
    session = Session(client, queue=queue)
    assert cli(job, owner, fence, session) == 0
    assert "DRY RUN" in capsys.readouterr().out and queue.deleted == []
    assert s.command_recovery(job["id"])["status"] == "running"
    queue.held.clear()
    assert cli(job, owner, fence, session, "--apply") == 0
    assert "APPLIED" in capsys.readouterr().out and queue.deleted == ["h0"]
    assert s.command_recovery(job["id"])["status"] == "failed"


def test_cli_refuses_in_the_wrong_aws_account_and_on_a_fence_mismatch(capsys):
    client, s, run, job, owner, fence = wedged()
    assert cli(job, owner, fence, Session(client, account="999999999999"), "--apply") == 2
    assert cli(job, owner, fence + 1, Session(client, queue=Queue([])), "--apply") == 1
    assert s.command_recovery(job["id"])["status"] == "running"


def test_command_recovery_opens_a_catalog_larger_than_the_old_four_mib_journal_budget():
    from . import command_recovery

    assert not hasattr(command_recovery, "journal_budget")
    client, s, run, job, owner, fence = wedged()
    s.save_item_list("big", "Big")
    s.upsert_list_items("big", [{"id": "one", "occurred_at": "2026-01-01", "values": {"text": "x" * (5 * 1024 * 1024)}}])
    reopened = open_store(client, "synthetic-bucket", "111111111111", "account-a")
    assert reopened.journal.read().reference.length > 5 * 1024 * 1024
    assert reopened.command_recovery(job["id"])["status"] == "running"


SYNTHETIC_ACCOUNT = "1" * 12  # the synthetic S3 client's bucket owner


def stranded_engine(client, cyclotron_id):
    """An engine root a dead worker left owned, acquired before roots recorded when they were acquired."""
    from .command_recovery import engine_root
    from .s3_embedded_storage import S3EmbeddedStorage

    root = S3EmbeddedStorage(engine_root(client, "synthetic-bucket", "111111111111", "account-a", cyclotron_id))
    root.initialize()
    owner = str(uuid4())
    root.acquire(owner)
    record = root.journal.read()
    root.journal.commit(record, {**record.value, "data": {**record.value["data"], "meta": {}}})
    return root, owner, root.journal.read().value["fence"]


class Written:
    """Answers the root head's last write time, as S3's HeadObject does."""

    def __init__(self, client, at):
        self.client, self.at = client, at

    def __getattr__(self, name):
        return getattr(self.client, name)

    def head_object(self, **request):
        assert request["ExpectedBucketOwner"] == "111111111111"
        return {"LastModified": self.at}


class Lambda:
    def get_function_configuration(self, FunctionName):
        assert FunctionName == "cyclotron-console-worker"
        return {"Timeout": 900}


def release(client, run, owner, fence, *extra, at, now):
    from argparse import Namespace

    from .command_recovery import release_engine

    args = Namespace(
        books_bucket="synthetic-bucket",
        cyclotron_account="account-a",
        run=run["id"],
        owner=owner,
        fence=fence,
        reason=REASON,
        worker_function="cyclotron-console-worker",
        apply="--apply" in extra,
    )
    identity = {"Account": SYNTHETIC_ACCOUNT, "Arn": "arn:aws:iam::1:user/op"}
    store = open_store(client, "synthetic-bucket", "111111111111", "account-a")
    return release_engine(args, identity, Written(client, at), store, Lambda(), now=now)


def test_release_engine_frees_a_dead_owners_root_only_when_applied_and_records_who_why_and_how_old(capsys):
    from datetime import datetime, timedelta, timezone

    from .engine_ownership import OWNERSHIP

    client = ConditionalS3()
    s = open_store(client, "synthetic-bucket", "111111111111", "account-a")
    s.initialize()
    run = s.create_run("Live", "live", {"cyclotron_id": "cyc-1"})
    root, owner, fence = stranded_engine(client, "cyc-1")
    written = datetime(2026, 12, 5, 11, 29, 53, tzinfo=timezone.utc)
    now = written + timedelta(hours=2)
    assert release(client, run, owner, fence, at=written, now=now) == 0
    assert "DRY RUN" in capsys.readouterr().out and root.journal.read().value["owner"] == owner
    assert release(client, run, owner, fence, "--apply", at=written, now=now) == 0
    assert "APPLIED" in capsys.readouterr().out
    value = root.journal.read().value
    record = json.loads(value["data"]["meta"][OWNERSHIP])
    assert value["owner"] is None and value["fence"] == fence + 1
    assert record["deadOwners"] == [owner]
    assert record["takeover"] == {
        "priorOwner": owner,
        "priorFence": fence,
        "ageSeconds": 7200,
        "lifetimeSeconds": 900,
        "reason": REASON,
        "operator": "arn:aws:iam::1:user/op",
        "at": now.isoformat(),
    }


def test_release_engine_refuses_an_owner_that_may_be_alive_or_is_not_the_one_named(capsys):
    from datetime import datetime, timedelta, timezone

    client = ConditionalS3()
    s = open_store(client, "synthetic-bucket", "111111111111", "account-a")
    s.initialize()
    run = s.create_run("Live", "live", {"cyclotron_id": "cyc-1"})
    root, owner, fence = stranded_engine(client, "cyc-1")
    written = datetime(2026, 12, 5, 11, 29, 53, tzinfo=timezone.utc)
    assert release(client, run, owner, fence, "--apply", at=written, now=written + timedelta(seconds=959)) == 1
    assert release(client, run, str(uuid4()), fence, "--apply", at=written, now=written + timedelta(hours=2)) == 1
    assert release(client, run, owner, fence + 1, "--apply", at=written, now=written + timedelta(hours=2)) == 1
    assert root.journal.read().value["owner"] == owner


# cancel-queued ------------------------------------------------------------------------------------------------


class CancelSession(Session):
    def client(self, name, **kw):
        return Lambda() if name == "lambda" else super().client(name)


def cancel_cli(run, session, *extra):
    return main(
        [
            "cancel-queued",
            "--expect-aws-account", "111111111111",
            "--books-bucket", "synthetic-bucket",
            "--cyclotron-account", "account-a",
            "--run", run["id"],
            "--reason", "owner chose to drop the backlog",
            *extra,
        ],
        session=session,
    )  # fmt: skip


def backlog(count, *, running_for=None):
    client = ConditionalS3()
    s = open_store(client, "synthetic-bucket", "111111111111", "account-a")
    s.initialize()
    run = s.create_run("Live", "live", {})
    jobs = [s.command(run["id"], f"req-{n}", "publication", ITEM) for n in range(count)]
    if running_for is not None:
        from datetime import datetime, timedelta, timezone

        s.claim_command(owner=str(uuid4()), job_id=jobs[0]["id"])
        at = (datetime.now(timezone.utc) - timedelta(seconds=running_for)).isoformat()
        s._mutate(lambda value: value["claims"][jobs[0]["id"]].__setitem__("at", at))
    return client, s, run, jobs


def test_cancel_queued_dry_run_counts_and_writes_nothing(capsys):
    client, s, run, jobs = backlog(5)
    before = s.journal.read().revision
    assert cancel_cli(run, CancelSession(client)) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "5 waiting jobs" in out
    assert s.journal.read().revision == before and s.queue_counts(run["id"])["pending"] == 5


def test_cancel_queued_interrupts_every_waiting_job_in_batches_with_an_audit_and_leaves_no_ready_head():
    client, s, run, jobs = backlog(7)
    report = s.cancel_queued(run["id"], reason="owner chose to drop it", operator="arn:aws:iam::1:user/op", batch=3, apply=True)
    assert report["waiting"] == 7 and report["cancelled"] == 7
    rows = {j["id"]: j for j in s.jobs(run["id"])}
    assert {r["status"] for r in rows.values()} == {"interrupted"}
    audit = rows[jobs[3]["id"]]["result"]["cancellation"]
    assert (audit["by"], audit["operator"], audit["to"]) == ("cancel-queued", "arn:aws:iam::1:user/op", "interrupted")
    assert s.ready_heads() == [] and s.queue_head(run["id"]) is None and s.queue_counts(run["id"]) == {"pending": 0, "running": 0}
    assert s.cancel_queued(run["id"], reason="owner chose to drop it", operator="op", apply=True)["cancelled"] == 0
    # A job accepted afterwards is a normal waiting job again.
    later = s.command(run["id"], "req-later", "publication", ITEM)
    assert s.queue_state(later["id"])["ready"]


def test_cancel_queued_resumes_after_an_interruption():
    client, s, run, jobs = backlog(6)
    real, calls = s._mutate, []

    def interrupted(fn):
        calls.append(1)
        if len(calls) == 3:
            raise RuntimeError("the worker of this command died")
        return real(fn)

    s._mutate = interrupted
    with pytest.raises(RuntimeError):
        s.cancel_queued(run["id"], reason="owner chose to drop it", operator="op", batch=2, apply=True)
    s._mutate = real
    assert s.queue_counts(run["id"])["pending"] == 2
    assert s.cancel_queued(run["id"], reason="owner chose to drop it", operator="op", batch=2, apply=True)["cancelled"] == 2
    assert s.queue_counts(run["id"])["pending"] == 0


def test_cancel_queued_never_ends_a_running_job_and_refuses_while_one_runs():
    client, s, run, jobs = backlog(4, running_for=5)
    with pytest.raises(ValueError, match="running"):
        s.cancel_queued(run["id"], reason="owner chose to drop it", operator="op", apply=True)
    assert [j["status"] for j in reversed(s.jobs(run["id"]))] == ["running", "pending", "pending", "pending"]


def test_cancel_queued_can_end_a_dead_head_with_the_sweeps_rule_and_cancel_what_waits_behind_it(capsys):
    client, s, run, jobs = backlog(4, running_for=900 + 61)
    assert cancel_cli(run, CancelSession(client), "--end-dead-head", "--apply") == 0
    assert "ended the dead running job" in capsys.readouterr().out
    statuses = [j["status"] for j in reversed(s.jobs(run["id"]))]
    assert statuses == ["failed", "interrupted", "interrupted", "interrupted"]
    assert s.ready_heads() == [] and s.queue_counts(run["id"]) == {"pending": 0, "running": 0}


def test_cancel_queued_leaves_a_head_that_may_still_be_live():
    client, s, run, jobs = backlog(3, running_for=900 + 30)
    assert cancel_cli(run, CancelSession(client), "--end-dead-head", "--apply") == 1
    assert [j["status"] for j in reversed(s.jobs(run["id"]))] == ["running", "pending", "pending"]
