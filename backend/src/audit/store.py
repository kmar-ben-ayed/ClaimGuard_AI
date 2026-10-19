import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import ContextManager, Iterator, Protocol

from sqlalchemy import Connection

from .models import AuditEntry


class AuditStoreProtocol(Protocol):
    shared: bool

    def writer_transaction(
        self,
        connection: Connection | None = None,
    ) -> ContextManager[None]: ...

    def get_last_entry(self) -> AuditEntry | None: ...

    def append_many(self, entries: list[AuditEntry]) -> None: ...

    def all_entries(self) -> list[AuditEntry]: ...


class AuditStore:
    shared = False

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)

    @contextmanager
    def writer_transaction(
        self,
        connection: Connection | None = None,
    ) -> Iterator[None]:
        yield

    def get_last_entry(self) -> AuditEntry | None:
        last = None
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                last = json.loads(line)
        return AuditEntry(**last) if last else None

    def append(self, entry: AuditEntry) -> None:
        self.append_many([entry])

    def append_many(self, entries: list[AuditEntry]) -> None:
        if not entries:
            return
        content = "".join(
            json.dumps(entry.as_dict(), sort_keys=True, separators=(",", ":")) + "\n"
            for entry in entries
        )
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())

    def all_entries(self) -> list[AuditEntry]:
        entries = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(AuditEntry(**json.loads(line)))
        return entries
