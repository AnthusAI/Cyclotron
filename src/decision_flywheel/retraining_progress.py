"""Keep what a retrain has paid for, so a task that stops does not pay for it again.

Every answer the decision model gives is stored under a fingerprint of its exact request, so a later task that asks
the same request can reuse it. A task's own disk is lost when it stops, so the complete answers are copied to storage
as the task goes and when it is stopped, and loaded into the next task before it asks anything.
"""

import gzip
import json
import sqlite3
import threading
from pathlib import Path
from uuid import uuid4

SAVE_EVERY_SECONDS = 300
SHARED_STORE = Path("store") / "shared.sqlite3"


def completed_requests(directory):
    """Every settled decision request in the task's store, read without disturbing the task that is writing it."""
    path = Path(directory) / SHARED_STORE
    if not path.exists():
        return []
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        return connection.execute("SELECT key, payload FROM batches WHERE status = 'complete' AND payload IS NOT NULL").fetchall()
    finally:
        connection.close()


def pack(requests):
    return gzip.compress("\n".join(json.dumps(row) for row in requests).encode())


def unpack(archive):
    return [tuple(json.loads(line)) for line in gzip.decompress(archive).decode().splitlines() if line]


def restore_requests(engine, requests):
    """Settle each request in the engine's ledger, unless the ledger already holds it. Returns how many were added."""
    added = 0
    for fingerprint, payload in requests:
        if engine.shared.storage.get(fingerprint, payload=False) is None:
            owner = str(uuid4())
            engine.shared.storage.reserve(fingerprint, None, owner, claim=True)
            engine.shared.storage.settle(fingerprint, owner, "complete", payload)
            added += 1
    return added


class ProgressStorage:
    """One archive per standing run, in any object store with get and put."""

    def __init__(self, client, bucket, key):
        self.client, self.bucket, self.key = client, bucket, key

    def load(self):
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self.key)["Body"].read()
        except self.client.exceptions.NoSuchKey:
            return None

    def save(self, archive):
        self.client.put_object(Bucket=self.bucket, Key=self.key, Body=archive, ServerSideEncryption="AES256")


class ProgressKeeper:
    """Saves a task's settled requests every few minutes and on demand, and hands back what an earlier task saved."""

    def __init__(self, storage, directory, *, every_seconds=SAVE_EVERY_SECONDS, log=print):
        self.storage, self.directory, self.every_seconds, self.log = storage, directory, every_seconds, log
        self._stop = threading.Event()
        self._thread = None
        self._saved = 0

    def earlier_requests(self):
        archive = self.storage.load()
        return unpack(archive) if archive else []

    def save_now(self):
        try:
            requests = completed_requests(self.directory)
            if len(requests) > self._saved:
                self.storage.save(pack(requests))
                self._saved = len(requests)
                self.log(json.dumps({"event": "retraining_progress_saved", "requests": len(requests)}), flush=True)
        except Exception as error:
            self.log(json.dumps({"event": "retraining_progress_save_failed", "type": type(error).__name__}), flush=True)

    def __enter__(self):
        def keep_saving():
            while not self._stop.wait(self.every_seconds):
                self.save_now()

        self._thread = threading.Thread(target=keep_saving, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self.save_now()
