"""Uploaded documents and their passages, keyed by claim: PostgreSQL, or the SQLite read cache.
The PDF bytes themselves are not kept: only their sha256, metadata and the
extracted passages. Nothing is written to disk under a user-supplied name."""
import json
from pathlib import Path

from db.sql import Sql
from evidence_rag.models import Document, Passage
from keys import seal, unseal

# File names and passage text are sealed at rest (keys.vault) when a master key is configured;
# retrieval decrypts a claim's passages in memory, where its keyword ranking runs as before.

EVIDENCE_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence_documents (
    document_id TEXT PRIMARY KEY, claim_id TEXT NOT NULL, attachment_id TEXT NOT NULL,
    filename TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL,
    page_count INTEGER NOT NULL, method TEXT NOT NULL, warnings TEXT NOT NULL,
    created_at TEXT NOT NULL, UNIQUE (claim_id, attachment_id, sha256));
CREATE TABLE IF NOT EXISTS evidence_passages (
    passage_id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES evidence_documents(document_id) ON DELETE CASCADE,
    claim_id TEXT NOT NULL, page INTEGER, start_offset INTEGER NOT NULL, end_offset INTEGER NOT NULL,
    text TEXT NOT NULL, ordinal INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS evidence_passages_claim_idx ON evidence_passages (claim_id);
CREATE INDEX IF NOT EXISTS evidence_documents_claim_idx ON evidence_documents (claim_id);
"""


class EvidenceStore:
    def __init__(self, target: Path | str):
        self.sql = Sql(target)
        self.sql.create_sqlite_tables(EVIDENCE_SQLITE_SCHEMA)

    @staticmethod
    def _document(row) -> Document:
        return Document(
            document_id=row[0], claim_id=row[1], attachment_id=row[2],
            filename=unseal(row[3], f"evidence/{row[0]}/filename"), sha256=row[4],
            size_bytes=row[5], page_count=row[6], method=row[7], warnings=json.loads(row[8]), created_at=row[9],
        )

    _DOCUMENT_COLUMNS = (
        "document_id, claim_id, attachment_id, filename, sha256, size_bytes, page_count, method, warnings, created_at"
    )

    def find(self, claim_id: str, attachment_id: str, sha256: str) -> Document | None:
        row = self.sql.query_one(
            f"SELECT {self._DOCUMENT_COLUMNS} FROM evidence_documents WHERE claim_id = ? AND attachment_id = ? AND sha256 = ?",
            (claim_id, attachment_id, sha256),
        )
        return self._document(row) if row else None

    def save(self, document: Document, passages: list[Passage]) -> tuple[Document, bool]:
        """Insert a document and its passages. Returns (document, created)."""
        with self.sql.transaction() as db:
            db.advisory_lock("evidence:" + document.document_id)
            existing = db.one(
                f"SELECT {self._DOCUMENT_COLUMNS} FROM evidence_documents WHERE claim_id = ? AND attachment_id = ? AND sha256 = ?",
                (document.claim_id, document.attachment_id, document.sha256),
            )
            if existing:
                return self._document(existing), False
            db.execute(
                f"INSERT INTO evidence_documents ({self._DOCUMENT_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (document.document_id, document.claim_id, document.attachment_id,
                 seal(document.filename, f"evidence/{document.document_id}/filename"),
                 document.sha256, document.size_bytes, document.page_count, document.method,
                 json.dumps(document.warnings), document.created_at),
            )
            db.executemany(
                "INSERT INTO evidence_passages (passage_id, document_id, claim_id, page, start_offset, end_offset, text, ordinal) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (passage_id) DO NOTHING",
                [(p.passage_id, document.document_id, document.claim_id, p.page, p.start, p.end,
                  seal(p.text, f"evidence/{p.passage_id}/text"), i)
                 for i, p in enumerate(passages)],
            )
        return document, True

    def list_documents(self, claim_id: str) -> list[Document]:
        rows = self.sql.query(
            f"SELECT {self._DOCUMENT_COLUMNS} FROM evidence_documents WHERE claim_id = ? ORDER BY created_at, document_id",
            (claim_id,),
        )
        return [self._document(row) for row in rows]

    def delete(self, claim_id: str, document_id: str) -> Document | None:
        with self.sql.transaction() as db:
            row = db.one(
                f"SELECT {self._DOCUMENT_COLUMNS} FROM evidence_documents WHERE claim_id = ? AND document_id = ?",
                (claim_id, document_id),
            )
            if not row:
                return None
            db.execute("DELETE FROM evidence_passages WHERE document_id = ?", (document_id,))
            db.execute("DELETE FROM evidence_documents WHERE document_id = ?", (document_id,))
        return self._document(row)

    def passages_for_claim(self, claim_id: str) -> list[Passage]:
        """Every passage of this claim's documents, and nothing from any other claim."""
        rows = self.sql.query(
            "SELECT p.passage_id, p.document_id, d.attachment_id, d.filename, p.page, p.start_offset, "
            "p.end_offset, p.text FROM evidence_passages p JOIN evidence_documents d ON d.document_id = p.document_id "
            "WHERE p.claim_id = ? AND d.claim_id = ? ORDER BY d.created_at, p.document_id, p.ordinal",
            (claim_id, claim_id),
        )
        return [
            Passage(passage_id=r[0], document_id=r[1], attachment_id=r[2],
                    filename=unseal(r[3], f"evidence/{r[1]}/filename"), page=r[4],
                    start=r[5], end=r[6], text=unseal(r[7], f"evidence/{r[0]}/text"))
            for r in rows
        ]
