"""Optional malware scan of uploaded documents with ClamAV (review E7).

With CLAIMGUARD_CLAMAV_HOST set (host or host:port, port 3310 by default), every uploaded PDF is
streamed to clamd (the INSTREAM command) before anything else reads it. An infected file is
refused; if the scanner cannot be reached the upload is refused too (fail closed), because an
unscanned file must not be accepted once scanning is configured. Without the setting no scan
runs: the PDF is still parsed only in its own limited process (evidence_rag.isolation).
"""

from __future__ import annotations

import os
import socket
import struct

HOST_ENV = "CLAIMGUARD_CLAMAV_HOST"
CHUNK = 64 * 1024


class ScanUnavailable(RuntimeError):
    """The scanner is configured but did not answer."""


def configured() -> bool:
    return bool(os.getenv(HOST_ENV, "").strip())


def scan(data: bytes, *, timeout: float = 30.0) -> str | None:
    """The signature name when clamd finds something, None when the file is clean."""
    host, _, port = os.getenv(HOST_ENV, "").strip().partition(":")
    try:
        with socket.create_connection((host, int(port or 3310)), timeout=timeout) as connection:
            connection.sendall(b"zINSTREAM\0")
            for start in range(0, len(data), CHUNK):
                chunk = data[start:start + CHUNK]
                connection.sendall(struct.pack("!I", len(chunk)) + chunk)
            connection.sendall(struct.pack("!I", 0))
            reply = b""
            while not reply.endswith(b"\0"):
                part = connection.recv(4096)
                if not part:
                    break
                reply += part
    except (OSError, ValueError) as error:
        raise ScanUnavailable(type(error).__name__) from error
    answer = reply.rstrip(b"\0").decode("utf-8", "replace")
    if answer.endswith("OK"):
        return None
    if answer.endswith("FOUND"):
        return answer.split(":", 1)[-1].removesuffix("FOUND").strip()[:100]
    raise ScanUnavailable(answer[:100] or "no answer")
