"""Real-time updates: a WebSocket hub with an SSE fallback (docs/REALTIME.md)."""

import os


def server_options(http_limit: int | None = None) -> dict:
    """Uvicorn settings for live-update sockets. Uvicorn counts every open WebSocket or SSE stream
    against limit_concurrency, so the socket cap (CLAIMGUARD_REALTIME_MAX_SOCKETS) is added to the
    HTTP limit: open sockets can never crowd out ordinary requests."""
    # Uvicorn's own access log prints full URLs, and the SSE stream may carry a ticket in its query
    # string: the app's structured access log (claimguard.access, route groups only) replaces it.
    options = {"ws": "websockets", "ws_max_size": 4096, "ws_ping_interval": 25.0, "ws_ping_timeout": 20.0,
               "access_log": False}
    if http_limit is not None:
        options["limit_concurrency"] = http_limit + int(os.getenv("CLAIMGUARD_REALTIME_MAX_SOCKETS", "") or 200)
    return options
