"""Which model endpoints the app may send claim data to (review E6).

OPENAI_BASE_URL decides where explanations, rule drafting and embeddings go. A mistyped or
injected value would send claim data to an unknown server, so the host must be on the
allowlist: CLAIMGUARD_AI_ALLOWED_HOSTS (comma-separated), by default NVIDIA's and OpenAI's
APIs and a model on this machine. Anything else is refused and the app uses its own,
deterministic text instead. The deployment guide adds the provider's no-retention terms.
"""

from __future__ import annotations

import logging
import os
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_HOSTS = "integrate.api.nvidia.com,api.openai.com,localhost,127.0.0.1"


class EndpointNotAllowed(RuntimeError):
    pass


def allowed_hosts() -> set[str]:
    configured = os.getenv("CLAIMGUARD_AI_ALLOWED_HOSTS", "").strip() or DEFAULT_ALLOWED_HOSTS
    return {host.strip().lower() for host in configured.split(",") if host.strip()}


def check_base_url(base_url: str | None) -> None:
    """Raise EndpointNotAllowed unless base_url (None means the client's default, OpenAI) is allowed.
    A remote host must also be reached over HTTPS."""
    if not base_url:
        host, scheme = "api.openai.com", "https"
    else:
        parts = urlsplit(base_url)
        host, scheme = (parts.hostname or "").lower(), parts.scheme.lower()
    if host not in allowed_hosts():
        logger.error("Model endpoint %s is not on CLAIMGUARD_AI_ALLOWED_HOSTS; no claim data is sent to it", host)
        raise EndpointNotAllowed(f"model endpoint {host!r} is not allowed")
    if scheme != "https" and host not in {"localhost", "127.0.0.1"}:
        raise EndpointNotAllowed(f"model endpoint {host!r} must use https")
