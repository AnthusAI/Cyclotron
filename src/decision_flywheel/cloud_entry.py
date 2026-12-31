"""Standard API Gateway v2 and SQS Lambda entry points; no work on import."""

import asyncio
import faulthandler
import json
import os
import sys
import time
import traceback

from .s3_transient import failure_codes

_cached_runtime = None
_cached_adapter = None


def runtime():
    global _cached_runtime
    if _cached_runtime is None:
        from botocore.config import Config
        from botocore.session import get_session

        from .hosted_runtime import HostedConfig, HostedRuntime

        config = HostedConfig.from_environment(os.environ)
        from .hosted_publications import targets_from_environment

        targets = targets_from_environment(os.environ)
        from .machine_access import principals_from_environment

        principals = principals_from_environment(os.environ)
        if os.environ.get("CYCLOTRON_RETRAIN_ROLE_ARN"):
            # Only the worker and the retraining task are told this role, so only they accept the jobs it queues.
            principals = (*(principals or ()), os.environ["CYCLOTRON_RETRAIN_ROLE_ARN"])
        if config.allow_live and targets is None:
            raise ValueError("live cloud execution requires reviewed publication targets")
        session = get_session()
        model_factory = None
        if config.allow_live:
            from .adapters.hosted_jev import HostedJevFactory
            from .provider_credentials import SecretsManagerKeySource

            # The client is built, and the secret read, only inside the first authorized provider use.
            key_source = SecretsManagerKeySource(
                lambda: session.create_client(
                    "secretsmanager",
                    region_name=config.region,
                    config=Config(retries={"total_max_attempts": 2}, connect_timeout=5, read_timeout=10),
                )
            )
            model_factory = HostedJevFactory.from_environment(os.environ, key_source)
        # Storage writes independent records in parallel (one-time conversions, a decision's keyed documents), up to
        # the client's connection pool; botocore's default of 10 would make them wait on each other.
        settings = Config(
            signature_version="s3v4",
            retries={"total_max_attempts": 1},
            connect_timeout=5,
            read_timeout=10,
            max_pool_connections=64,
        )
        s3 = session.create_client("s3", region_name=config.region, config=settings)
        kms = session.create_client(
            "kms", region_name=config.region, config=Config(retries={"total_max_attempts": 1}, connect_timeout=5, read_timeout=10)
        )
        sqs = session.create_client("sqs", region_name=config.region)
        from .decision_events import DecisionEventNotifier

        decision_events = DecisionEventNotifier.from_environment(
            os.environ,
            lambda: session.create_client(
                "events",
                region_name=config.region,
                config=Config(retries={"total_max_attempts": 2}, connect_timeout=2, read_timeout=3),
            ),
        )
        _cached_runtime = HostedRuntime(
            config,
            s3=s3,
            kms=kms,
            sqs=sqs,
            model_factory=model_factory,
            publication_targets=targets,
            machine_principals=principals,
            decision_events=decision_events,
        )
    return _cached_runtime


def bff_handler(event, context):
    from .prospectus_accounts import account_request_id

    global _cached_adapter
    if _cached_adapter is None:
        from mangum import Mangum

        # Clients belong to the warm function, not each request's ASGI lifespan.
        _cached_adapter = Mangum(runtime().app(), lifespan="off")
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = None
    if loop is None or loop.is_closed():
        asyncio.set_event_loop(asyncio.new_event_loop())
    correlation = account_request_id.set(getattr(context, "aws_request_id", None))
    try:
        return _cached_adapter(event, context)
    finally:
        account_request_id.reset(correlation)


def describe_failure(error, started, context=None):
    """One log line about a failed delivery: exception classes and code locations only.

    Never the message, arguments, payload, locals or source text: exception messages can carry provider or
    credential detail. Classes cover the cause chain; frames are `file:line function` for this package
    (relative path) and `package/file:line` for libraries, innermost last (at most eight).
    """
    classes, seen, current = [], set(), error
    while current is not None and id(current) not in seen and len(classes) < 6:
        seen.add(id(current))
        classes.append(f"{type(current).__module__}.{type(current).__qualname__}")
        current = current.__cause__ or current.__context__
    frames = []
    for frame in traceback.extract_tb(error.__traceback__)[-8:]:
        path = frame.filename.replace("\\", "/")
        short = path.split("decision_flywheel/", 1)[1] if "decision_flywheel/" in path else "/".join(path.split("/")[-2:])
        frames.append(f"{short}:{frame.lineno} {frame.name}")
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    return json.dumps(
        {
            "event": "delivery_failed",
            "errors": classes,
            "codes": failure_codes(error),
            "frames": frames,
            "elapsedMs": round((time.monotonic() - started) * 1000),
            "remainingMs": remaining() if callable(remaining) else None,
        },
        separators=(",", ":"),
    )


def retraining_check():
    """The scheduled look at each standing run's new votes. Paid work happens only in a task this may start."""
    from botocore.session import get_session

    from .retraining import check_all, settings_from_environment

    host = runtime()
    ecs = get_session().create_client("ecs", region_name=host.config.region)
    return {"retraining": check_all(host, ecs, settings_from_environment(os.environ))}


def canary_decision():
    from .canary import submit_canary_decision

    job = asyncio.run(submit_canary_decision(runtime(), os.environ["CYCLOTRON_CANARY_BINDING"]))
    return {"canary": job["id"]}


def is_schedule(event):
    return isinstance(event, dict) and event.get("source") == "aws.events" and event.get("detail-type") == "Scheduled Event"


# Seconds before the platform ends an invocation that every thread's stack (code locations only) goes to the log.
STACK_DUMP_SECONDS = 5


def worker_handler(event, context):
    if isinstance(event, dict) and event.get("operation") == "retraining-check":
        return retraining_check()
    if isinstance(event, dict) and event.get("operation") == "canary":
        return canary_decision()
    remaining = getattr(context, "get_remaining_time_in_millis", None)
    seconds = (lambda: remaining() / 1000) if callable(remaining) else None
    if seconds is not None:
        # An invocation the platform is about to end says where it is stuck, even when its event loop is blocked.
        faulthandler.dump_traceback_later(max(seconds() - STACK_DUMP_SECONDS, 1), exit=False, file=sys.__stderr__)
    try:
        return _worker(event, seconds, context)
    finally:
        faulthandler.cancel_dump_traceback_later()


def _worker(event, seconds, context):
    if is_schedule(event):
        # The once-a-minute sweep: a fresh invocation, outside any SQS chain, starts each run's waiting head.
        return {"sweep": asyncio.run(runtime().worker().sweep(seconds))}
    if not isinstance(event, dict) or not isinstance(event.get("Records"), list):
        raise ValueError("SQS batch required")

    started = time.monotonic()

    async def process():
        failures = []
        for record in event["Records"]:
            identifier = record.get("messageId")
            if not isinstance(identifier, str) or not identifier:
                raise ValueError("SQS delivery identity required")
            try:
                body = record.get("body")
                if not isinstance(body, str):
                    raise ValueError("queue reference body required")
                await runtime().worker().process(json.loads(body), seconds)
            except Exception as error:
                # No token, raw payload, private model error, message or source is logged: only exception
                # classes and code locations (describe_failure). Uncertain/running claims retry only into
                # fail-closed diagnosis and eventually the DLQ; they never grant another paid dispatch.
                print(describe_failure(error, started, context))
                failures.append({"itemIdentifier": identifier})
        return {"batchItemFailures": failures}

    return asyncio.run(process())
