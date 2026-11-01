"""Parse uploaded PDFs in a separate, limited process (review E7).

A PDF is untrusted input, and PDF parsers are a classic target: decompression bombs, deep
nesting, malformed structures that loop. Each upload is parsed in a child process of its own:

* a wall-clock limit (CLAIMGUARD_PDF_SECONDS, 60 by default): a parse that hangs is killed;
* on Linux, a memory limit (CLAIMGUARD_PDF_MEMORY_MB, 768 by default) and a CPU-time limit,
  so a bomb fails inside the child instead of exhausting the API's memory;
* no network: the child's sockets are disabled before any parsing starts.

The API keeps serving while a child works or dies; a child that crashes or is killed yields a
clean "this file could not be read" answer. CLAIMGUARD_PDF_ISOLATION=false parses in-process
(for debugging only).
"""

from __future__ import annotations

import multiprocessing
import os
import pickle
import socket

from evidence_rag.extract import ExtractionError, ExtractionResult, extract_pdf


def _no_network(*_args, **_kwargs):
    raise OSError("network access is disabled while parsing an uploaded file")


def _child(connection, data: bytes, max_pages: int, max_chars: int, memory_mb: int, cpu_seconds: int) -> None:
    try:
        import resource  # Linux / macOS only

        limit = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    except (ImportError, ValueError, OSError):
        pass  # Windows: the wall-clock limit below still applies
    socket.socket = _no_network  # type: ignore[misc,assignment]
    socket.create_connection = _no_network  # type: ignore[assignment]
    try:
        result = extract_pdf(data, max_pages=max_pages, max_chars=max_chars)
        connection.send(("ok", result))
    except ExtractionError as error:
        connection.send(("refused", (error.code, error.message)))
    except MemoryError:
        connection.send(("refused", ("document_too_complex", "The file is too complex to read safely.")))
    except Exception:
        connection.send(("refused", ("unreadable_document", "The file could not be read.")))
    finally:
        connection.close()


def extract_pdf_isolated(data: bytes, *, max_pages: int, max_chars: int) -> ExtractionResult:
    if os.getenv("CLAIMGUARD_PDF_ISOLATION", "").strip().lower() in {"0", "false", "no"}:
        return extract_pdf(data, max_pages=max_pages, max_chars=max_chars)
    seconds = float(os.getenv("CLAIMGUARD_PDF_SECONDS", "") or 60)
    memory_mb = int(os.getenv("CLAIMGUARD_PDF_MEMORY_MB", "") or 768)
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    worker = context.Process(target=_child, args=(send, data, max_pages, max_chars, memory_mb, int(seconds) + 1),
                             name="pdf-extraction", daemon=True)
    worker.start()
    send.close()
    try:
        if not receive.poll(seconds):
            raise ExtractionError("extraction_timeout", "Reading the file took too long; it may be malformed.")
        try:
            outcome, value = receive.recv()
        except (EOFError, pickle.UnpicklingError):
            raise ExtractionError("unreadable_document", "The file could not be read.") from None
    finally:
        if worker.is_alive():
            worker.kill()
        worker.join(5)
        receive.close()
    if outcome == "ok":
        return value
    code, message = value
    raise ExtractionError(code, message)
