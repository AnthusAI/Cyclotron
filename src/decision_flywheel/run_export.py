"""One standing run copied to a local directory, so that a retrain of it can be replayed without the hosted stores.

Exporting only reads. The retraining state is brought up to date in memory, exactly as the scheduled check would do
it, and the run's own state is left as it was.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

from .batch_storage import StorageScope
from .journal import encode
from .record_lake import S3RecordLake
from .retraining import (
    VOTE_LOAD_WORKERS,
    RetrainingState,
    empty_state,
    live_store,
    look_up_older_decisions,
    read_state,
    refresh_votes,
)
from .s3_console_storage import RESULTS_DOMAIN, RESULTS_KIND, S3ConsoleStorage
from .s3_journal import S3Journal
from .storage_errors import StorageConflict
from .storage_payloads import S3Payloads

EXPORT_SCHEMA = "cyclotron-run-export/v1"
RUN_FILE = "run.json"
STATE_FILE = "state.json"
ITEMS_FILE = "items.json"
LIVE_FILE = "live.json"
READING_OPERATIONS = ("get_object", "list_objects_v2", "head_object")


class MemoryJournal:
    """A journal that lives only as long as the process, with a place to keep content-addressed payloads."""

    def __init__(self, value=None, payloads=None):
        self._value, self._version, self.payloads = value, 0, payloads

    def exists(self):
        return self._value is not None

    def initialize(self, value):
        self._value = json.loads(encode(value))

    def read(self):
        return SimpleNamespace(value=json.loads(encode(self._value)), version=self._version)

    def commit(self, record, value):
        if record.version != self._version:
            raise StorageConflict("the journal changed since it was read")
        self._value, self._version = json.loads(encode(value)), self._version + 1
        return self.read()


class OneJournalRuntime:
    def __init__(self, journal):
        self._journal = journal

    def journal(self, account_id, domain, name):
        return self._journal


class ReadOnlyS3:
    """An S3 client that can read and list, and refuses everything else."""

    def __init__(self, client):
        self._client = client

    def __getattr__(self, name):
        if name in READING_OPERATIONS or name in ("meta", "exceptions"):
            return getattr(self._client, name)
        raise PermissionError(f"read-only S3 refuses {name}")


class ReadOnlyHostedStores:
    """The parts of the hosted runtime an export reads, over a client that cannot write."""

    def __init__(self, s3_client, bucket, aws_account):
        self._s3, self._bucket, self._aws_account = ReadOnlyS3(s3_client), bucket, aws_account

    def journal(self, account_id, domain, name):
        payloads = S3Payloads(self._s3, self._bucket, self._aws_account, StorageScope(account_id, "console"))
        return S3Journal(payloads, domain, name, create_only_initialization=True)

    def console(self, account_id):
        journal = self.journal(account_id, "console", "catalog")
        return S3ConsoleStorage(journal, results=S3RecordLake(journal.payloads, RESULTS_DOMAIN, RESULTS_KIND))


def current_retraining_state(runtime, store, account_id, run_id, item_list_id):
    held = read_state(runtime, account_id, run_id)
    value = json.loads(encode(held)) if held else empty_state()
    refresh_votes(store, run_id, item_list_id, value)
    in_memory = RetrainingState(OneJournalRuntime(MemoryJournal(value)), account_id, run_id)
    look_up_older_decisions(store, run_id, in_memory)
    return in_memory.read().value


def voted_and_held_out_revisions(state):
    voted = {(item_id, row["revision"]) for rows in state["votes"].values() for item_id, row in rows.items()}
    held_out = {
        (item_id, row["textRevision"])
        for held_set in state.get("heldOut", {}).values()
        for item_id, row in held_set["items"].items()
    }
    return sorted(voted | held_out)


def voted_item_contents(store, item_list_id, state, workers=VOTE_LOAD_WORKERS):
    latest_item_content = getattr(store, "latest_item_content", None)

    def read(entry):
        item_id, revision = entry
        return {
            "itemId": item_id,
            "revision": revision,
            "voted": store.item_revision(item_list_id, item_id, revision),
            "latest": latest_item_content(item_list_id, item_id) if latest_item_content else None,
        }

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(read, voted_and_held_out_revisions(state)))


def export_run(runtime, account_id, run_id, directory):
    """Write the run's votes, item texts, saved live decisions, rubrics and live versions to ``directory``."""
    store = runtime.console(account_id)
    config = store.run(run_id)["config"]
    item_list_id = config["item_list_id"]
    state = current_retraining_state(runtime, store, account_id, run_id, item_list_id)
    voted = voted_item_contents(store, item_list_id, state)
    priming, parent, versions = live_store(runtime, account_id, config)
    listed = [
        {"id": row["id"], "values": row["values"], "revision": row["revision"]} for row in store.snapshot_items(item_list_id)
    ]
    documents = {
        RUN_FILE: {
            "schema": EXPORT_SCHEMA,
            "accountId": account_id,
            "runId": run_id,
            "exportedAt": datetime.now(timezone.utc).isoformat(),
            "config": config,
        },
        STATE_FILE: state,
        ITEMS_FILE: {"voted": voted, "listed": listed},
        LIVE_FILE: {"priming": priming, "parent": parent, "versions": versions},
    }
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for name, document in documents.items():
        (directory / name).write_text(json.dumps(document, indent=1))
    return {
        "run": run_id,
        "votes": {output: len(rows) for output, rows in state["votes"].items()},
        "listedItems": len(listed),
        "liveVersions": sorted(versions),
        "sha256": {name: sha256((directory / name).read_bytes()).hexdigest() for name in documents},
    }
