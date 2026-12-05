"""Complete per-invocation S3 storage for the existing console WorkspaceSession.

The caller owns an explicitly authorized, fenced command. A root whose owner is provably dead is taken over
(engine_ownership.py) only when the owners' lifetime is given. No local path, SQLite fallback or DynamoDB
authority is introduced.
"""

from hashlib import sha256
from uuid import uuid4

from .journal import encode
from .s3_batch_storage import S3BatchStorage, reply_lake_for
from .s3_embedded_storage import S3EmbeddedStorage
from .s3_runtime_storage import S3RuntimeStores, runtime_events_lake


class S3WorkspaceStores:
    def __init__(self, root_journal, *, journal_for, execution_guard=None, owner_lifetime=None):
        if not callable(journal_for):
            raise ValueError("fixed scoped journal factory required")
        self.root = S3EmbeddedStorage(root_journal, cache_owned=True, owner_lifetime=owner_lifetime)
        self.journal_for = journal_for
        self.execution_guard = execution_guard
        self.owner = str(uuid4())
        self.runtimes = {}
        self.shared = None
        self.name = sha256(root_journal.namespace.encode()).hexdigest()

    def _journal(self, domain, name):
        journal = self.journal_for(domain, name)
        original = self.root.journal
        if journal.boundary != original.boundary:
            raise ValueError("workspace storage scope mismatch")
        return journal

    def acquire(self, config):
        self.root.initialize()
        self.root.acquire(self.owner)
        try:
            if self.execution_guard is not None:
                self.execution_guard()
            raw = encode({k: v for k, v in config.items() if k not in ("max_requests", "max_optimizer_calls")}).decode()
            existing = self.root.meta("workspace-config")
            if existing is not None and existing != (raw,):
                raise ValueError("frozen workspace configuration changed")
            if existing is None:
                self.root.put_meta("workspace-config", raw)
            ledger = self._journal("shared-batches", self.name)
            # Raw provider replies are write-once records beside the ledger, not rows inside it.
            self.shared = S3BatchStorage(ledger, replies=reply_lake_for(ledger, self.name))
            self.shared.initialize()
        except BaseException:
            self.close()
            raise

    def runtime(self, identifier):
        if self.root.authority is None or self.shared is None:
            raise ValueError("workspace ownership required")
        if identifier not in self.runtimes:
            name = sha256((self.name + "\0" + identifier).encode()).hexdigest()
            journal = self._journal("runtime", name)
            runtime = S3RuntimeStores(journal, cache_owned=True, events_lake=runtime_events_lake(journal))
            runtime.initialize()
            self.runtimes[identifier] = runtime
            runtime.acquire(self.owner, dead_owners=self.root.dead_owners)
            if self.execution_guard is not None:
                self.execution_guard()
        return self.runtimes[identifier]

    def refresh(self):
        self.root.refresh()
        for runtime in self.runtimes.values():
            runtime.refresh()

    def close(self):
        errors = []
        for runtime in self.runtimes.values():
            try:
                runtime.close()
            except BaseException as error:
                errors.append(error)
        try:
            self.root.release()
        except BaseException as error:
            errors.append(error)
        if errors:
            raise errors[0]
